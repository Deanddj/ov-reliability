import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from test_queries import store

from ov_reliability.collector.silence import AMSTERDAM
from ov_reliability.config import LinePattern, load_api_config, load_monitor_config
from ov_reliability.days.store import LineDay, write_day
from ov_reliability.kv6.parse import TripKey
from ov_reliability.loader.batch import SeenSpan
from ov_reliability.loader.partitions import ensure_partitions
from ov_reliability.monitor import __main__ as entry
from ov_reliability.monitor.ping import HttpError
from ov_reliability.monitor.store import connect, planning_numbers
from ov_reliability.stats.day import DayTrip, Pattern, PatternStop

CONFIG = Path(__file__).parents[1] / "config.toml"
DAY = date(2026, 12, 3)
NOW = datetime(2026, 12, 3, 13, 0, tzinfo=AMSTERDAM)
# Per feed a line and the data owner and planning number its trips have.
FEEDS = {
    "htm": ("htm", "tram", "3", "HTM", "3"),
    "ret": ("ret", "tram", "4", "RET", "4"),
    "gvb": ("gvb", "bus", "15", "GVB", "15"),
    "gvb-metro": ("gvb", "metro", "52", "GVB", "52"),
    "uov-bus": ("uov", "bus", "7", "CXX", "U007"),
    "uov-tram": ("uov", "tram", "20", "CXX", "U020"),
    "cxx-aml": ("cxx-aml", "bus", "300", "CXX", "M300"),
    "cxx-anf": ("cxx-anf", "bus", "1", "CXX", "A001"),
    "cxx-gooi": ("cxx-gooi", "bus", "1", "CXX", "F001"),
    "cxx-hlm-ijm": ("cxx-hlm-ijm", "bus", "3", "CXX", "N003"),
    "cxx-hwgo": ("cxx-hwgo", "bus", "104", "CXX", "Z104"),
    "cxx-nhn": ("cxx-nhn", "bus", "3", "CXX", "H003"),
    "cxx-sre": ("cxx-sre", "bus", "2", "CXX", "L002"),
    "cxx-zld": ("cxx-zld", "bus", "132", "CXX", "Z132"),
    "ebs-hgl-str": ("ebs-hgl-str", "bus", "30", "EBS", "3030"),
    "ebs-vpr": ("ebs-vpr", "bus", "84", "EBS", "2084"),
    "ebs-zw": ("ebs-zw", "bus", "305", "EBS", "1305"),
    "ebs-ijv": ("ebs-ijv", "bus", "30", "EBS", "4030"),
}
CHECKS = {
    "data-collector", "data-collector-siri", "days", "disk", "timetables", "website",
    *(f"feed-{name}" for name in FEEDS),
}  # fmt: skip


def write_days(conn: psycopg.Connection, operator: str, day: date) -> None:
    pattern = Pattern("outbound", "End", (PatternStop(1, "A", "Stop", 0, 0),))
    lines = []
    for of, mode, code, _, number in FEEDS.values():
        if of == operator:
            trip = DayTrip(day, number, 1, pattern, NOW, "ran", (0,), (0,), None)
            lines.append(LineDay(mode, code, True, 0, (), (), (trip,)))
    write_day(conn, operator, day, lines, NOW)


def see(conn: psycopg.Connection, feed: str, at: datetime, day: date = DAY) -> None:
    _, _, _, owner, number = FEEDS[feed]
    store(conn, seen=(SeenSpan(TripKey(day, owner, number, 1, 0), at, at),), until=NOW)


class Round:
    """A monitor on a healthy database, whose outside world can be changed."""

    def __init__(self, conn: psycopg.Connection, timetables: Path) -> None:
        self.sent: dict[str, str | None] = {}
        self.broken_pages: set[str] = set()
        self.left_out: set[str] = set()
        self.report_fails = False
        self.database_down = False
        self.conn = conn
        ensure_partitions(conn, [DAY, DAY - timedelta(days=1)])
        for operator in {of for of, *_ in FEEDS.values()}:
            for back in range(1, 8):
                write_days(conn, operator, DAY - timedelta(days=back))
        for feed in FEEDS:
            see(conn, feed, NOW)
        store(conn, until=NOW, recorder="collector-siri")
        settings = load_monitor_config(CONFIG).model_copy(update={"min_free_gb": 0})
        self.lines_url = settings.lines_url
        self.served = {line.operator for line in load_api_config(CONFIG).lines}
        self.monitor = entry.Monitor(
            settings,
            load_api_config(CONFIG),
            timetables,
            self.connect,
            self.fetch,
            self.report,
            lambda: NOW,
        )

    @contextmanager
    def connect(self) -> Iterator[psycopg.Connection]:
        if self.database_down:
            raise psycopg.OperationalError("connection refused")
        yield self.conn

    def fetch(self, page: str) -> bytes:
        if page in self.broken_pages:
            raise HttpError("HTTPError: 521")
        if page == self.lines_url:
            shown = sorted(self.served - self.left_out)
            return json.dumps({"lines": [{"operator": of} for of in shown]}).encode()
        return b"<!doctype html>"

    def report(self, check: str, reason: str | None) -> None:
        if self.report_fails:
            raise HttpError("URLError")
        self.sent[check] = reason

    def failing(self) -> dict[str, str]:
        self.sent = {}
        self.monitor.round()
        return {check: reason for check, reason in self.sent.items() if reason is not None}


@pytest.fixture
def timetables(tmp_path: Path) -> Path:
    (tmp_path / "last_check").touch()
    os.utime(tmp_path / "last_check", (NOW.timestamp(), NOW.timestamp()))
    return tmp_path


@pytest.fixture
def subject(database: psycopg.Connection, timetables: Path) -> Round:
    return Round(database, timetables)


def test_healthy(subject: Round) -> None:
    assert subject.failing() == {}
    assert subject.sent.keys() == CHECKS


@pytest.mark.parametrize("feed", FEEDS)
def test_frozen_feed_is_reported_alone(subject: Round, feed: str) -> None:
    subject.conn.execute(
        "UPDATE trips_seen SET first_seen_at = %(at)s, last_seen_at = %(at)s"
        " WHERE planning_number = %(number)s",
        {"at": NOW - timedelta(minutes=31), "number": FEEDS[feed][4]},
    )
    # A frozen feed can go on about the trips of an earlier day.
    see(subject.conn, feed, NOW, DAY - timedelta(days=1))
    assert subject.failing().keys() == {f"feed-{feed}"}


def test_feed_without_planning_numbers_fails(subject: Round) -> None:
    subject.conn.execute("DELETE FROM day_trips WHERE mode = 'metro'")
    assert subject.failing() == {"feed-gvb-metro": "no planning numbers in the stored days"}


def test_stale_data_is_reported_without_its_feeds(subject: Round) -> None:
    subject.conn.execute(
        "UPDATE load_progress SET data_until = %s WHERE recorder = 'collector'",
        (NOW - timedelta(minutes=11),),
    )
    assert subject.failing().keys() == {"data-collector"}


def test_uncomputed_day(subject: Round) -> None:
    subject.conn.execute(
        "DELETE FROM day_lines WHERE operator = 'ret' AND operating_day = '2026-11-28'"
    )
    assert subject.failing() == {"days": "not computed: ret 2026-11-28"}


def test_timetable_check_missing(subject: Round, timetables: Path) -> None:
    (timetables / "last_check").unlink()
    assert subject.failing() == {"timetables": "no successful check yet"}


def test_operator_left_out_of_the_lines(subject: Round) -> None:
    subject.left_out = {"ret"}
    assert subject.failing() == {"timetables": "no lines of ret in /v1/lines"}


def test_lines_that_do_not_answer_are_left_to_the_website_check(subject: Round) -> None:
    subject.broken_pages = {subject.lines_url}
    assert subject.failing() == {}


def test_website_fails_only_twice_in_a_row(subject: Round) -> None:
    page = "https://ov.deanj.dev/"
    subject.broken_pages = {page}
    assert subject.failing() == {}
    assert subject.failing() == {"website": f"{page}: HTTPError: 521"}
    subject.broken_pages = set()
    assert subject.failing() == {}
    subject.broken_pages = {page}
    assert subject.failing() == {}


def test_unreachable_database_fails_the_data_and_leaves_the_rest_silent(subject: Round) -> None:
    subject.database_down = True
    assert subject.failing().keys() == {"data-collector", "data-collector-siri"}
    assert subject.sent.keys() == {
        "data-collector",
        "data-collector-siri",
        "disk",
        "timetables",
        "website",
    }


def test_check_that_breaks_is_silent_and_the_rest_go_on(
    subject: Round, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args: object) -> None:
        raise ValueError("unexpected")

    monkeypatch.setattr(entry, "check_disk", broken)
    assert subject.failing() == {}
    assert subject.sent.keys() == CHECKS - {"disk"}
    assert "disk could not be measured" in caplog.text


def test_failed_report_does_not_stop_the_round(
    subject: Round, caplog: pytest.LogCaptureFixture
) -> None:
    subject.report_fails = True
    assert subject.failing() == {}
    assert len([r for r in caplog.records if "could not be reported" in r.message]) == len(CHECKS)


def test_planning_numbers_cover_only_the_last_week(subject: Round) -> None:
    metro = [LinePattern("gvb", "metro", "*")]
    assert planning_numbers(subject.conn, metro) == {"52"}
    subject.conn.execute(
        "UPDATE day_trips SET operating_day = operating_day - 30 WHERE mode = 'metro'"
    )
    assert planning_numbers(subject.conn, metro) == set()


def test_connection_cannot_write(schema_url: str) -> None:
    with (
        connect(schema_url) as conn,
        pytest.raises(psycopg.errors.ReadOnlySqlTransaction),
    ):
        conn.execute("DELETE FROM day_lines")


@pytest.mark.parametrize("key", ["", "key/with/slashes"])
def test_bad_ping_key_is_an_error(
    key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.read_text().replace("/data/timetables", str(tmp_path)))
    monkeypatch.setenv("OV_CONFIG", str(path))
    monkeypatch.setenv("OV_DATABASE_URL", "postgresql://127.0.0.1:1/none")
    monkeypatch.setenv("HEALTHCHECKS_PING_KEY", key)
    assert entry.main() == 2
    assert "HEALTHCHECKS_PING_KEY" in caplog.text
