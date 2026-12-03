"""Entry point: python -m ov_reliability.days [recompute <from> <to>]."""

import logging
import os
import sys
import time as clock_time
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from importlib.metadata import version

import psycopg

from ov_reliability.api.queries import Reader
from ov_reliability.api.timetables import PlanCache
from ov_reliability.config import (
    ApiConfig,
    load_api_config,
    load_days_config,
    load_loader_config,
    load_timetables_config,
)
from ov_reliability.days.job import compute_day, pending
from ov_reliability.days.store import computed_days, delete_before, write_day
from ov_reliability.loader.batch import window_start
from ov_reliability.loader.partitions import existing_partitions
from ov_reliability.runtime import (
    EXIT_BAD_CONFIG,
    config_path,
    setup_logging,
    stop_on_signal,
    utc_now,
)
from ov_reliability.stats.line import Timetables
from ov_reliability.timetables.netex import LOCAL

log = logging.getLogger("ov_reliability.days")

EXIT_FATAL = 1
MIGRATION = 3
CHECK_SECONDS = 600.0
RETRY_AFTER = timedelta(hours=1)
USAGE = "Usage: python -m ov_reliability.days [recompute <from day> <to day>]"


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    try:
        chosen = _parse_args(sys.argv[1:] if argv is None else argv)
    except ValueError as exc:
        log.error("%s (%s)", USAGE, exc)
        return EXIT_BAD_CONFIG
    path = config_path()
    try:
        settings = load_api_config(path)
        compute_after = load_days_config(path).compute_after
        window_days = load_loader_config(path).window_days
        directory = load_timetables_config(path).directory
    except (OSError, ValueError) as exc:
        log.error("Cannot use configuration %s: %s", path, exc)
        return EXIT_BAD_CONFIG
    if not directory.is_dir():
        log.error("Timetable directory %s does not exist", directory)
        return EXIT_BAD_CONFIG
    url = os.environ.get("OV_DATABASE_URL")
    if not url:
        log.error("OV_DATABASE_URL is not set")
        return EXIT_BAD_CONFIG

    with psycopg.connect(url, autocommit=True) as conn:
        if not _is_migrated(conn):
            log.error("The loader has not applied migration %d yet", MIGRATION)
            return EXIT_FATAL
        days = Days(
            conn, settings, compute_after, window_days, lambda: PlanCache(directory), utc_now
        )
        if chosen is not None:
            return days.recompute(*chosen)
        log.info("Started version %s", version("ov-reliability"))
        days.run(stop_on_signal(), _wait)
        log.info("Stopped")
        return 0


class Days:
    def __init__(
        self,
        conn: psycopg.Connection,
        settings: ApiConfig,
        compute_after: time,
        window_days: int,
        open_plans: Callable[[], Timetables],
        clock: Callable[[], datetime],
    ) -> None:
        self._conn = conn
        self._settings = settings
        self._compute_after = compute_after
        self._window_days = window_days
        self._open_plans = open_plans
        self._clock = clock
        self._failed: dict[tuple[str, date], datetime] = {}

    def run(
        self,
        should_stop: Callable[[], bool],
        wait: Callable[[float, Callable[[], bool]], None],
    ) -> None:
        while not should_stop():
            deleted = delete_before(self._conn, self._first_day())
            if deleted:
                log.info("Deleted %d line-days older than the window", deleted)
            todo = self._pending(computed_days(self._conn))
            # Opened per pass, so no parsed timetable stays in memory between passes.
            plans = self._open_plans()
            for operator, day in todo:
                if should_stop():
                    return
                failed_at = self._failed.get((operator, day))
                if failed_at is None or self._clock() - failed_at >= RETRY_AFTER:
                    self._compute(operator, day, plans)
            del plans
            wait(CHECK_SECONDS, should_stop)

    def recompute(self, first: date, last: date) -> int:
        todo = [(o, d) for o, d in self._pending(set()) if first <= d <= last]
        wanted = {
            (pattern.operator, first + timedelta(days=i))
            for pattern in self._settings.lines
            for i in range((last - first).days + 1)
        }
        left_out = sorted(wanted.difference(todo))
        for operator, day in left_out:
            log.error("%s %s is left out: not finished, not loaded yet or no data", operator, day)
        plans = self._open_plans()
        done = [self._compute(operator, day, plans) for operator, day in todo]
        return EXIT_FATAL if left_out or not all(done) else 0

    def _compute(self, operator: str, day: date, plans: Timetables) -> bool:
        now = self._clock()
        began = clock_time.monotonic()
        try:
            lines = compute_day(self._settings, operator, day, Reader(self._conn), plans, now)
            write_day(self._conn, operator, day, lines, now)
        except Exception:
            if self._conn.closed:
                # A restart opens a new connection.
                raise
            # One broken day must not hold up the others; it stays absent and is retried.
            log.exception("%s %s could not be computed", operator, day)
            self._failed[(operator, day)] = now
            return False
        self._failed.pop((operator, day), None)
        log.info(
            "%s %s: %d lines, %d trips in %.0f s",
            operator,
            day,
            len(lines),
            sum(len(line.trips) for line in lines),
            clock_time.monotonic() - began,
        )
        return True

    def _first_day(self) -> date:
        return window_start(self._clock().astimezone(LOCAL).date(), self._window_days)

    def _pending(self, computed: set[tuple[str, date]]) -> list[tuple[str, date]]:
        return pending(
            existing_partitions(self._conn)["stop_events"],
            computed,
            self._settings,
            Reader(self._conn).data_until(),
            self._compute_after,
            self._first_day(),
            self._clock(),
        )


def _parse_args(args: list[str]) -> tuple[date, date] | None:
    if not args:
        return None
    if len(args) != 3 or args[0] != "recompute":
        raise ValueError("unknown arguments")
    first, last = date.fromisoformat(args[1]), date.fromisoformat(args[2])
    if first > last:
        raise ValueError("the first day is after the last")
    return first, last


def _is_migrated(conn: psycopg.Connection) -> bool:
    row = conn.execute("SELECT to_regclass('schema_migrations')").fetchone()
    if row is None or row[0] is None:
        return False
    return (
        conn.execute("SELECT 1 FROM schema_migrations WHERE version = %s", (MIGRATION,)).fetchone()
        is not None
    )


def _wait(seconds: float, should_stop: Callable[[], bool]) -> None:
    # Short steps, so a stop signal doesn't wait out the whole pause.
    end = clock_time.monotonic() + seconds
    while not should_stop() and clock_time.monotonic() < end:
        clock_time.sleep(0.5)


if __name__ == "__main__":
    sys.exit(main())
