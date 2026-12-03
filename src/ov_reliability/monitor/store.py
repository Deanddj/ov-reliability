"""What the monitor reads from the database."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime

import psycopg

from ov_reliability.config import LinePattern


@contextmanager
def connect(url: str) -> Iterator[psycopg.Connection]:
    # A database that hangs must not hang the monitor.
    with psycopg.connect(url, autocommit=True, connect_timeout=10, tcp_user_timeout=60000) as conn:
        # Connection.read_only has no effect in autocommit mode.
        conn.execute("SET default_transaction_read_only = on")
        conn.execute("SET statement_timeout = '60s'")
        yield conn


def planning_numbers(conn: psycopg.Connection, lines: Sequence[LinePattern]) -> set[str]:
    """The planning numbers of these lines in the newest week of stored days."""
    numbers: set[str] = set()
    for line in lines:
        rows = conn.execute(
            """
            SELECT DISTINCT planning_number FROM day_trips
            WHERE operator = %(operator)s AND %(mode)s IN ('*', mode) AND %(code)s IN ('*', code)
              AND operating_day > (SELECT max(operating_day) FROM day_lines
                                   WHERE operator = %(operator)s) - 7
            """,
            {"operator": line.operator, "mode": line.mode, "code": line.code},
        )
        numbers.update(number for (number,) in rows)
    return numbers


def last_seen(
    conn: psycopg.Connection, owner: str, numbers: set[str], day: date
) -> datetime | None:
    row = conn.execute(
        "SELECT max(last_seen_at) FROM trips_seen"
        " WHERE operating_day = %s AND data_owner = %s AND planning_number = ANY(%s)",
        (day, owner, sorted(numbers)),
    ).fetchone()
    assert row is not None
    found: datetime | None = row[0]
    return found
