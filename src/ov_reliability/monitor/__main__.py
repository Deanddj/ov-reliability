"""Entry point: python -m ov_reliability.monitor."""

import logging
import os
import re
import shutil
import sys
import time as clock_time
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib.metadata import version
from pathlib import Path

import psycopg

from ov_reliability.api.queries import Reader
from ov_reliability.collector.silence import ServiceHours
from ov_reliability.config import (
    ApiConfig,
    MonitorConfig,
    MonitorFeed,
    feed_recorder,
    load_api_config,
    load_monitor_config,
    load_timetables_config,
)
from ov_reliability.days.store import computed_days
from ov_reliability.monitor.checks import (
    check_data,
    check_days,
    check_disk,
    check_feed,
    check_lines,
    check_timetables,
    feed_day,
)
from ov_reliability.monitor.ping import HttpError, Pinger, fetch
from ov_reliability.monitor.store import connect, last_seen, planning_numbers
from ov_reliability.runtime import (
    EXIT_BAD_CONFIG,
    config_path,
    setup_logging,
    stop_on_signal,
    utc_now,
)
from ov_reliability.timetables.archiver import LAST_CHECK_NAME

log = logging.getLogger("ov_reliability.monitor")

_PING_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def main() -> int:
    setup_logging()
    path = config_path()
    try:
        settings = load_monitor_config(path)
        api = load_api_config(path)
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
    key = os.environ.get("HEALTHCHECKS_PING_KEY", "")
    if not _PING_KEY.match(key):
        log.error("HEALTHCHECKS_PING_KEY is not set or not a ping key")
        return EXIT_BAD_CONFIG

    pinger = Pinger(settings.ping_url, key, settings.timeout_seconds)
    monitor = Monitor(
        settings,
        api,
        directory,
        lambda: connect(url),
        lambda page: fetch(page, settings.timeout_seconds),
        pinger.report,
        utc_now,
    )
    log.info("Started version %s", version("ov-reliability"))
    should_stop = stop_on_signal()
    while not should_stop():
        began = clock_time.monotonic()
        monitor.round()
        end = began + settings.interval_minutes * 60
        while not should_stop() and clock_time.monotonic() < end:
            clock_time.sleep(0.5)
    log.info("Stopped")
    return 0


class Monitor:
    def __init__(
        self,
        settings: MonitorConfig,
        api: ApiConfig,
        timetables: Path,
        connect: Callable[[], AbstractContextManager[psycopg.Connection]],
        fetch: Callable[[str], bytes],
        report: Callable[[str, str | None], None],
        clock: Callable[[], datetime],
    ) -> None:
        self._settings = settings
        self._api = api
        self._timetables = timetables
        self._connect = connect
        self._fetch = fetch
        self._report = report
        self._clock = clock
        self._website_failed = False

    def round(self) -> None:
        self._run("disk", self._disk)
        self._run("timetables", self._timetables_check)
        self._run("website", self._website)
        try:
            with self._connect() as conn:
                self._database(conn)
        except psycopg.Error as exc:
            reason = f"database: {type(exc).__name__}: {exc}"
            for source in self._settings.data:
                self._send(f"data-{source.recorder}", reason)

    def _database(self, conn: psycopg.Connection) -> None:
        until = Reader(conn).data_until()
        now = self._clock()
        for source in self._settings.data:
            hours = None if source.service_hours is None else ServiceHours(*source.service_hours)
            limit = timedelta(minutes=self._settings.data_minutes)
            self._send(
                f"data-{source.recorder}",
                check_data(until.get(source.recorder), now, limit, hours),
            )
        for feed in self._settings.feeds:
            self._run(f"feed-{feed.name}", partial(self._feed, conn, feed, until, now))
        self._run("days", partial(self._days, conn, now))

    def _feed(
        self,
        conn: psycopg.Connection,
        feed: MonitorFeed,
        until: dict[str, datetime],
        now: datetime,
    ) -> str | None:
        numbers = planning_numbers(conn, feed.lines)
        if not numbers:
            return "no planning numbers in the stored days"
        hours = ServiceHours(*self._settings.feed_hours)
        day = feed_day(now, hours)
        if day is None:
            return None
        owner = self._api.timetables_of(feed.lines[0].operator)[0].upper()
        return check_feed(
            last_seen(conn, owner, numbers, day),
            until.get(feed_recorder(self._api, feed)),
            now,
            timedelta(minutes=self._settings.feed_minutes),
            hours,
        )

    def _days(self, conn: psycopg.Connection, now: datetime) -> str | None:
        return check_days(
            computed_days(conn),
            {line.operator for line in self._api.lines},
            now,
            self._settings.days_due,
            self._settings.days_back,
        )

    def _disk(self) -> str | None:
        free_gb = shutil.disk_usage(self._timetables).free / 1e9
        return check_disk(free_gb, self._settings.min_free_gb)

    def _timetables_check(self) -> str | None:
        reasons = [reason for reason in (self._last_check(), self._lines()) if reason]
        return "; ".join(reasons) or None

    def _last_check(self) -> str | None:
        path = self._timetables / LAST_CHECK_NAME
        at = datetime.fromtimestamp(path.stat().st_mtime, UTC) if path.exists() else None
        limit = timedelta(hours=self._settings.timetables_hours)
        return check_timetables(at, self._clock(), limit)

    def _lines(self) -> str | None:
        try:
            body = self._fetch(self._settings.lines_url)
        except HttpError as exc:
            # The website check reports an api that doesn't answer; this one is about what it
            # answers.
            log.warning("Timetables: %s: %s", self._settings.lines_url, exc)
            return None
        return check_lines(body, {line.operator for line in self._api.lines})

    def _website(self) -> str | None:
        failures = []
        for page in self._settings.website:
            try:
                self._fetch(page)
            except HttpError as exc:
                failures.append(f"{page}: {exc}")
        # One failed request can be a deploy or a hiccup on the way.
        again, self._website_failed = self._website_failed, bool(failures)
        if failures:
            log.warning("Website: %s", "; ".join(failures))
        return "; ".join(failures) if failures and again else None

    def _run(self, check: str, measure: Callable[[], str | None]) -> None:
        try:
            reason = measure()
        except Exception:
            # Nothing is reported, so the silence raises this check; the others still run.
            log.exception("%s could not be measured", check)
            return
        self._send(check, reason)

    def _send(self, check: str, reason: str | None) -> None:
        if reason is not None:
            log.warning("%s: %s", check, reason)
        try:
            self._report(check, reason)
        except HttpError as exc:
            log.warning("%s could not be reported: %s", check, exc)


if __name__ == "__main__":
    sys.exit(main())
