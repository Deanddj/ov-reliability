"""Reading what the loader stored: observations, recorder markers and how far loading got."""

from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import psycopg

from ov_reliability.collector.records import Marker
from ov_reliability.kv6.parse import Mutation, StopEvent, TripKey
from ov_reliability.stats.day import DayTrip, Pattern, PatternStop
from ov_reliability.stats.gaps import Gap
from ov_reliability.stats.trips import Observations

_TRIP = "operating_day, data_owner, planning_number, journey_number, reinforcement"
_WHERE = "data_owner = %s AND planning_number = ANY(%s) AND operating_day = ANY(%s)"
# Every column here must be in stop_events' unique index, so the read never touches the table.
EVENTS_QUERY = (
    f"SELECT {_TRIP}, stop_code, passage, event, event_at, punctuality, received_at"
    f" FROM stop_events WHERE {_WHERE}"
)


_LINE_DAYS = "operator = %s AND mode = %s AND code = %s AND operating_day BETWEEN %s AND %s"


@dataclass(frozen=True)
class StoredLineDay:
    operating_day: date
    unplanned: int
    gaps: tuple[Gap, ...]


@contextmanager
def open_reader(url: str) -> Iterator["Reader"]:
    """A connection of its own (decision 080), reading one snapshot of the database."""
    with psycopg.connect(url) as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        yield Reader(conn)


class Reader:
    """Reads what the loader stored, over one connection."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def observations(
        self, owner: str, planning_numbers: Collection[str], days: Collection[date]
    ) -> dict[TripKey, Observations]:
        params = (owner, list(planning_numbers), list(days))
        events: dict[TripKey, list[StopEvent]] = {}
        for row in self._conn.execute(EVENTS_QUERY, params):
            key = TripKey(*row[:5])
            events.setdefault(key, []).append(StopEvent(key, *row[5:]))
        mutations: dict[TripKey, list[Mutation]] = {}
        for row in self._conn.execute(
            f"SELECT {_TRIP}, mutation, stop_code, passage, mutated_at, received_at"
            f" FROM journey_mutations WHERE {_WHERE}",
            params,
        ):
            key = TripKey(*row[:5])
            mutations.setdefault(key, []).append(Mutation(key, *row[5:]))
        seen: dict[TripKey, tuple[datetime, datetime]] = {
            TripKey(*row[:5]): (row[5], row[6])
            for row in self._conn.execute(
                f"SELECT {_TRIP}, first_seen_at, last_seen_at FROM trips_seen WHERE {_WHERE}",
                params,
            )
        }
        return {
            key: Observations(
                tuple(events.get(key, ())), tuple(mutations.get(key, ())), seen.get(key)
            )
            for key in events.keys() | mutations.keys() | seen.keys()
        }

    def sighted(
        self,
        owner: str,
        planning_numbers: Collection[str],
        days: Collection[date],
        tolerance: timedelta,
    ) -> list[tuple[datetime, datetime]]:
        """The spans in which any of these trips was seen; pauses up to `tolerance` are joined."""
        rows = self._conn.execute(
            f"""
            WITH seen AS (
                SELECT first_seen_at, last_seen_at, max(last_seen_at) OVER (
                    ORDER BY first_seen_at
                    ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS covered
                FROM trips_seen WHERE {_WHERE}
            ), spans AS (
                SELECT first_seen_at, last_seen_at,
                       count(*) FILTER (WHERE covered IS NULL OR first_seen_at - covered > %s)
                           OVER (ORDER BY first_seen_at ROWS UNBOUNDED PRECEDING) AS span
                FROM seen
            )
            SELECT min(first_seen_at), max(last_seen_at) FROM spans GROUP BY span ORDER BY 1
            """,
            (owner, list(planning_numbers), list(days), tolerance),
        )
        return [(start, end) for start, end in rows]

    def markers(self, recorder: str, start: datetime, end: datetime) -> list[Marker]:
        """The markers up to `end`, from the last `started` at or before `start` on.

        Starting at that `started` gives the gap rules the state at `start`: whether the
        recorder ran, and which disconnects and silences were already open.
        """
        rows = self._conn.execute(
            """
            SELECT at, event, details FROM recorder_markers
            WHERE recorder = %(recorder)s AND at <= %(end)s AND at >= COALESCE(
                (SELECT max(at) FROM recorder_markers
                 WHERE recorder = %(recorder)s AND event = 'started' AND at <= %(start)s),
                '-infinity')
            ORDER BY at, event
            """,
            {"recorder": recorder, "start": start, "end": end},
        )
        return [Marker(at, event, details) for at, event, details in rows]

    def data_until(self) -> dict[str, datetime]:
        """Per recorder, the receive time of the last record the loader stored (decision 077)."""
        rows = self._conn.execute(
            "SELECT recorder, data_until FROM load_progress WHERE data_until IS NOT NULL"
        )
        return {recorder: until for recorder, until in rows}

    def computed_days(self, operator: str, first: date, last: date) -> set[date]:
        rows = self._conn.execute(
            "SELECT DISTINCT operating_day FROM day_lines"
            " WHERE operator = %s AND operating_day BETWEEN %s AND %s",
            (operator, first, last),
        )
        return {day for (day,) in rows}

    def has_line(self, operator: str, mode: str, code: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM day_lines WHERE operator = %s AND mode = %s AND code = %s LIMIT 1",
            (operator, mode, code),
        ).fetchone()
        return row is not None

    def line_days(
        self, operator: str, mode: str, code: str, first: date, last: date
    ) -> list[StoredLineDay]:
        rows = self._conn.execute(
            f"SELECT operating_day, unplanned, gaps FROM day_lines WHERE {_LINE_DAYS}"
            " ORDER BY operating_day",
            (operator, mode, code, first, last),
        )
        return [StoredLineDay(day, unplanned, tuple(map(_gap, g))) for day, unplanned, g in rows]

    def day_trips(
        self, operator: str, mode: str, code: str, first: date, last: date
    ) -> list[DayTrip]:
        rows = self._conn.execute(
            "SELECT operating_day, planning_number, journey_number, pattern, start, status,"
            f" departure_delays, arrival_delays, skipped FROM day_trips WHERE {_LINE_DAYS}",
            (operator, mode, code, first, last),
        ).fetchall()
        patterns = self._patterns({row[3] for row in rows})
        return [
            DayTrip(
                day,
                planning_number,
                journey_number,
                patterns[pattern],
                start,
                status,
                _tuple(departures),
                _tuple(arrivals),
                _tuple(skipped),
            )
            for (
                day,
                planning_number,
                journey_number,
                pattern,
                start,
                status,
                departures,
                arrivals,
                skipped,
            ) in rows
        ]

    def stop_patterns(self, days: int = 7) -> list[tuple[str, str, str, Pattern]]:
        """Operator, mode, code and pattern of every trip of the latest computed days."""
        rows = self._conn.execute(
            "SELECT DISTINCT operator, mode, code, pattern FROM day_trips"
            " WHERE operating_day IN (SELECT DISTINCT operating_day FROM day_lines"
            " ORDER BY operating_day DESC LIMIT %s)",
            (days,),
        ).fetchall()
        patterns = self._patterns({row[3] for row in rows})
        return [(operator, mode, code, patterns[p]) for operator, mode, code, p in rows]

    def ran_counts(self, first: date, last: date) -> list[tuple[str, str, str, int]]:
        """Operator, mode, code and number of trips that ran, over these operating days."""
        rows = self._conn.execute(
            "SELECT operator, mode, code, count(*) FROM day_trips"
            " WHERE operating_day BETWEEN %s AND %s AND status = 'ran'"
            " GROUP BY operator, mode, code",
            (first, last),
        )
        return [(operator, mode, code, ran) for operator, mode, code, ran in rows]

    def days_version(self, first: date, last: date) -> tuple[int, datetime | None]:
        """Changes when a day of this range is stored, recomputed or deleted."""
        row = self._conn.execute(
            "SELECT count(*), max(computed_at) FROM day_lines"
            " WHERE operating_day BETWEEN %s AND %s",
            (first, last),
        ).fetchone()
        assert row is not None
        return row[0], row[1]

    def _patterns(self, ids: Collection[int]) -> dict[int, Pattern]:
        rows = self._conn.execute(
            "SELECT id, direction, destination, stops FROM day_patterns WHERE id = ANY(%s)",
            (list(ids),),
        )
        return {
            found: Pattern(direction, destination, tuple(PatternStop(*stop) for stop in stops))
            for found, direction, destination, stops in rows
        }


def _gap(stored: dict[str, str]) -> Gap:
    return Gap(
        stored["recorder"],
        stored["topic"],
        datetime.fromisoformat(stored["start"]),
        datetime.fromisoformat(stored["end"]),
        stored["reason"],
    )


def _tuple[T](values: list[T] | None) -> tuple[T, ...] | None:
    return None if values is None else tuple(values)
