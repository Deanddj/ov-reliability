from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest

from ov_reliability.days.store import LOCK_ID, LineDay, computed_days, delete_before, write_day
from ov_reliability.stats.day import DayTrip, Pattern, PatternStop
from ov_reliability.stats.gaps import Gap

DAY = date(2026, 12, 1)
START = datetime(2026, 12, 1, 7, 0, tzinfo=UTC)
COMPUTED = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
PATTERN = Pattern(
    "outbound",
    None,
    (PatternStop(1, "A", "Alpha", 0, 0), PatternStop(2, "B", "Beta", 120, 120)),
)
OTHER = Pattern("inbound", "Alpha", PATTERN.stops)
GAP = Gap("collector", None, START, START + timedelta(minutes=20), "stopped")


def trip(journey: int, pattern: Pattern = PATTERN, day: date = DAY, **changes: Any) -> DayTrip:
    row = DayTrip(day, "3", journey, pattern, START, "ran", (5, -86465), (None, -86465), None)
    return replace(row, **changes)


def line(*trips: DayTrip, code: str = "3") -> LineDay:
    return LineDay("tram", code, True, 2, (GAP,), ("file.xml.gz",), trips)


def count(conn: psycopg.Connection, table: str) -> int:
    row = conn.execute(f"SELECT count(*) FROM {table}".encode()).fetchone()
    assert row is not None
    return int(row[0])


def counts(conn: psycopg.Connection) -> list[int]:
    return [count(conn, table) for table in ("day_lines", "day_trips", "day_patterns")]


def test_a_day_is_written(database: psycopg.Connection) -> None:
    cancelled = trip(
        2, status="cancelled", departure_delays=None, arrival_delays=None, skipped=(0, 1)
    )
    write_day(database, "htm", DAY, [line(trip(1), cancelled), line(code="4")], COMPUTED)
    rows = database.execute(
        "SELECT operating_day, operator, mode, code, planning_number, journey_number, start,"
        " status, departure_delays, arrival_delays, skipped FROM day_trips ORDER BY journey_number"
    ).fetchall()
    assert rows == [
        (DAY, "htm", "tram", "3", "3", 1, START, "ran", [5, -86465], [None, -86465], None),
        (DAY, "htm", "tram", "3", "3", 2, START, "cancelled", None, None, [0, 1]),
    ]
    assert database.execute(
        "SELECT direction, destination, stops, content FROM day_patterns"
    ).fetchall() == [
        (
            "outbound",
            None,
            [[1, "A", "Alpha", 0, 0], [2, "B", "Beta", 120, 120]],
            PATTERN.content,
        )
    ]
    assert database.execute(
        "SELECT operating_day, operator, mode, code, realtime, unplanned, gaps, timetable_files,"
        " computed_at FROM day_lines ORDER BY code"
    ).fetchall() == [
        (
            DAY,
            "htm",
            "tram",
            code,
            True,
            2,
            [
                {
                    "recorder": "collector",
                    "topic": None,
                    "start": "2026-12-01T07:00:00+00:00",
                    "end": "2026-12-01T07:20:00+00:00",
                    "reason": "stopped",
                }
            ],
            ["file.xml.gz"],
            COMPUTED,
        )
        for code in ("3", "4")
    ]
    assert computed_days(database) == {("htm", DAY)}


def test_writing_a_day_again_replaces_it(database: psycopg.Connection) -> None:
    lines = [line(trip(1), trip(2), trip(3, OTHER))]
    write_day(database, "htm", DAY, lines, COMPUTED)
    before = counts(database)
    assert before == [1, 3, 2]
    write_day(database, "htm", DAY, lines, COMPUTED)
    assert counts(database) == before
    write_day(database, "htm", DAY, [line(trip(1))], COMPUTED)
    assert counts(database)[:2] == [1, 1]


def test_other_operators_and_days_stay(database: psycopg.Connection) -> None:
    next_day = DAY + timedelta(days=1)
    write_day(database, "htm", DAY, [line(trip(1))], COMPUTED)
    write_day(database, "gvb", DAY, [line(trip(1))], COMPUTED)
    write_day(database, "htm", next_day, [line(trip(1, day=next_day))], COMPUTED)
    write_day(database, "htm", DAY, [line()], COMPUTED)
    assert count(database, "day_trips") == 2
    assert computed_days(database) == {("htm", DAY), ("gvb", DAY), ("htm", next_day)}


def test_old_days_and_their_patterns_are_deleted(database: psycopg.Connection) -> None:
    next_day = DAY + timedelta(days=1)
    write_day(database, "htm", DAY, [line(trip(1), trip(2, OTHER))], COMPUTED)
    write_day(database, "htm", next_day, [line(trip(1, day=next_day))], COMPUTED)
    assert delete_before(database, DAY) == 0
    assert counts(database) == [2, 3, 2]
    assert delete_before(database, next_day) == 1
    assert counts(database) == [1, 1, 1]
    assert database.execute("SELECT content FROM day_patterns").fetchall() == [(PATTERN.content,)]


def test_writers_wait_for_each_other(database: psycopg.Connection, schema_url: str) -> None:
    write_day(database, "htm", DAY, [line(trip(1))], COMPUTED)
    with psycopg.connect(schema_url) as other:
        other.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
        database.execute("SET lock_timeout = '200ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            write_day(database, "htm", DAY, [], COMPUTED)
        with pytest.raises(psycopg.errors.LockNotAvailable):
            delete_before(database, DAY + timedelta(days=1))
    write_day(database, "htm", DAY, [line(trip(1))], COMPUTED)
    assert counts(database) == [1, 1, 1]
