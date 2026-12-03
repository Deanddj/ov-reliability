"""Writing and deleting day results."""

from collections.abc import Sequence
from dataclasses import astuple, dataclass
from datetime import date, datetime

import psycopg
from psycopg.types.json import Jsonb

from ov_reliability.stats.day import DayTrip
from ov_reliability.stats.gaps import Gap

# One advisory lock id for every writer of day results, so a recompute and the service never
# write the same day, and no pattern is deleted while a day that needs it is being written.
LOCK_ID = 4_171_018


@dataclass(frozen=True)
class LineDay:
    mode: str
    code: str
    realtime: bool
    unplanned: int
    gaps: tuple[Gap, ...]
    timetable_files: tuple[str, ...]
    trips: tuple[DayTrip, ...]


def write_day(
    conn: psycopg.Connection,
    operator: str,
    day: date,
    lines: Sequence[LineDay],
    computed_at: datetime,
) -> None:
    """Store an operator's day in place of what was there, all of it or none."""
    patterns = {trip.pattern.content: trip.pattern for line in lines for trip in line.trips}
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
        for table in ("day_trips", "day_lines"):
            cur.execute(
                f"DELETE FROM {table} WHERE operator = %s AND operating_day = %s".encode(),
                (operator, day),
            )
        if patterns:
            cur.executemany(
                "INSERT INTO day_patterns (content, direction, destination, stops)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT (content) DO NOTHING",
                [
                    (content, p.direction, p.destination, Jsonb([astuple(s) for s in p.stops]))
                    for content, p in patterns.items()
                ],
            )
        ids: dict[str, int] = dict(
            cur.execute(
                "SELECT content, id FROM day_patterns WHERE content = ANY(%s)", (list(patterns),)
            ).fetchall()
        )
        with cur.copy(
            "COPY day_trips (operating_day, operator, mode, code, planning_number,"
            " journey_number, pattern, start, status, departure_delays, arrival_delays, skipped)"
            " FROM STDIN"
        ) as copy:
            for line in lines:
                for trip in line.trips:
                    copy.write_row(
                        (
                            day,
                            operator,
                            line.mode,
                            line.code,
                            trip.planning_number,
                            trip.journey_number,
                            ids[trip.pattern.content],
                            trip.start,
                            trip.status,
                            _array(trip.departure_delays),
                            _array(trip.arrival_delays),
                            _array(trip.skipped),
                        )
                    )
        cur.executemany(
            "INSERT INTO day_lines (operating_day, operator, mode, code, realtime, unplanned,"
            " gaps, timetable_files, computed_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    day,
                    operator,
                    line.mode,
                    line.code,
                    line.realtime,
                    line.unplanned,
                    Jsonb([_gap(gap) for gap in line.gaps]),
                    list(line.timetable_files),
                    computed_at,
                )
                for line in lines
            ],
        )


def computed_days(conn: psycopg.Connection) -> set[tuple[str, date]]:
    return set(conn.execute("SELECT DISTINCT operator, operating_day FROM day_lines"))


def delete_before(conn: psycopg.Connection, day: date) -> int:
    """Delete the results of earlier days and the patterns only they used."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
        conn.execute("DELETE FROM day_trips WHERE operating_day < %s", (day,))
        deleted = conn.execute("DELETE FROM day_lines WHERE operating_day < %s", (day,)).rowcount
        if deleted:
            conn.execute(
                "DELETE FROM day_patterns p"
                " WHERE NOT EXISTS (SELECT 1 FROM day_trips t WHERE t.pattern = p.id)"
            )
    return deleted


def _array(values: tuple[int | None, ...] | None) -> list[int | None] | None:
    return None if values is None else list(values)


def _gap(gap: Gap) -> dict[str, str | None]:
    return {
        "recorder": gap.recorder,
        "topic": gap.topic,
        "start": gap.start.isoformat(),
        "end": gap.end.isoformat(),
        "reason": gap.reason,
    }
