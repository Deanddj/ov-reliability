import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from netexfile import NAME, index_line, write_netex
from test_api import api_settings, key, local
from test_queries import store

from ov_reliability.api.timetables import PlanCache
from ov_reliability.days import __main__ as entry
from ov_reliability.days.job import compute_day
from ov_reliability.days.store import computed_days
from ov_reliability.kv6.parse import StopEvent
from ov_reliability.loader.batch import MarkerRow, SeenSpan
from ov_reliability.loader.partitions import ensure_partitions

DAY = date(2026, 10, 7)
NOW = local(8, 9, 30)
REPO_CONFIG = (Path(__file__).parents[1] / "config.toml").read_text(encoding="utf-8")


@pytest.fixture
def timetables(tmp_path: Path) -> Path:
    directory = tmp_path / "timetables"
    write_netex(directory)
    (directory / "index.jsonl").write_text(index_line(f"htm/{NAME}"))
    return directory


def load(conn: psycopg.Connection) -> None:
    at = local(7, 6, 1)
    ensure_partitions(conn, [DAY, DAY + timedelta(days=1)])
    store(
        conn,
        (StopEvent(key(3001), "1001", 0, "DEPARTURE", at, 60, at),),
        (SeenSpan(key(3001), at, at),),
        marker_rows=(MarkerRow(local(6, 0, 0), "started", {"topics": ["/RIG/"]}),),
        until=NOW,
    )


class Service:
    def __init__(self, conn: psycopg.Connection, timetables: Path, **changes: Any) -> None:
        self.now = NOW
        self.passes = 0
        self.days = entry.Days(
            conn,
            api_settings(**changes),
            time(9),
            90,
            lambda: PlanCache(timetables),
            lambda: self.now,
        )

    def run(self, passes: int, minutes: int = 10) -> None:
        self.passes = 0

        def should_stop() -> bool:
            return self.passes >= passes

        def wait(seconds: float, stop: Callable[[], bool]) -> None:
            self.passes += 1
            self.now += timedelta(minutes=minutes)

        self.days.run(should_stop, wait)


def computed_at(conn: psycopg.Connection) -> set[datetime]:
    return {row[0] for row in conn.execute("SELECT DISTINCT computed_at FROM day_lines")}


def test_a_finished_day_is_computed_once(
    database: psycopg.Connection, timetables: Path, caplog: pytest.LogCaptureFixture
) -> None:
    load(database)
    service = Service(database, timetables)
    with caplog.at_level(logging.INFO):
        service.run(3)
    assert computed_days(database) == {("htm", DAY)}
    assert computed_at(database) == {NOW}
    assert "htm 2026-10-07: 2 lines, 4 trips" in caplog.text
    row = database.execute("SELECT status FROM day_trips WHERE journey_number = 3001").fetchone()
    assert row == ("ran",)


def test_a_failing_day_is_retried_hourly_and_stops_nothing(
    database: psycopg.Connection,
    timetables: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load(database)
    calls: list[str] = []
    real = compute_day

    def failing(settings: Any, operator: str, *rest: Any) -> Any:
        calls.append(operator)
        if operator == "gvb":
            raise ValueError("broken")
        return real(settings, operator, *rest)

    monkeypatch.setattr(entry, "compute_day", failing)
    service = Service(
        database, timetables, lines=["htm/tram/*", "gvb/ferry/*"], no_realtime=["gvb/ferry/*"]
    )
    service.run(6)
    assert calls == ["gvb", "htm"]
    assert computed_days(database) == {("htm", DAY)}
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "gvb 2026-10-07" in errors[0].getMessage()
    service.run(1)
    assert calls == ["gvb", "htm", "gvb"]


def test_a_lost_database_is_not_swallowed(
    database: psycopg.Connection, timetables: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load(database)

    def lost(*args: Any) -> Any:
        database.close()
        raise psycopg.OperationalError("gone")

    monkeypatch.setattr(entry, "compute_day", lost)
    with pytest.raises(psycopg.OperationalError):
        Service(database, timetables).run(1)


def test_a_failing_query_is_a_failing_day(
    database: psycopg.Connection, timetables: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load(database)

    def cancelled(*args: Any) -> Any:
        raise psycopg.errors.QueryCanceled("too slow")

    monkeypatch.setattr(entry, "compute_day", cancelled)
    Service(database, timetables).run(1)
    assert computed_days(database) == set()


def test_results_leave_with_the_window(database: psycopg.Connection, timetables: Path) -> None:
    load(database)
    service = Service(database, timetables)
    service.run(1)
    service.now += timedelta(days=100)
    service.run(1)
    assert computed_days(database) == set()


def test_recompute_replaces(database: psycopg.Connection, timetables: Path) -> None:
    load(database)
    service = Service(database, timetables)
    service.run(1)
    assert computed_at(database) == {NOW}
    again = service.now
    assert again > NOW
    assert service.days.recompute(DAY, DAY) == 0
    assert computed_at(database) == {again}
    assert service.days.recompute(date(2026, 1, 1), date(2026, 1, 2)) == 1


def test_recompute_names_the_days_it_leaves_out(
    database: psycopg.Connection, timetables: Path, caplog: pytest.LogCaptureFixture
) -> None:
    load(database)
    assert Service(database, timetables).days.recompute(DAY, DAY + timedelta(days=1)) == 1
    assert computed_days(database) == {("htm", DAY)}
    assert "htm 2026-10-08" in caplog.text


def test_recompute_reports_failure(
    database: psycopg.Connection, timetables: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load(database)

    def failing(*args: Any) -> Any:
        raise ValueError("broken")

    monkeypatch.setattr(entry, "compute_day", failing)
    assert Service(database, timetables).days.recompute(DAY, DAY) == 1


def configure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, url: str | None) -> None:
    path = tmp_path / "config.toml"
    text = REPO_CONFIG.replace("/data/timetables", f"{tmp_path}/timetables")
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OV_CONFIG", str(path))
    if url is None:
        monkeypatch.delenv("OV_DATABASE_URL", raising=False)
    else:
        monkeypatch.setenv("OV_DATABASE_URL", url)


def test_startup_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OV_CONFIG", str(tmp_path / "missing.toml"))
    assert entry.main([]) == 2
    configure(monkeypatch, tmp_path, None)
    assert entry.main([]) == 2
    assert "does not exist" in caplog.text
    (tmp_path / "timetables").mkdir()
    assert entry.main([]) == 2
    assert "OV_DATABASE_URL" in caplog.text
    assert entry.main(["recompute", "2026-10-08", "2026-10-07"]) == 2
    assert entry.main(["recompute", "yesterday", "2026-10-07"]) == 2
    assert entry.main(["other"]) == 2


def test_a_database_without_the_tables_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    schema_url: str,
    database: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (tmp_path / "timetables").mkdir()
    configure(monkeypatch, tmp_path, schema_url)
    database.execute("DELETE FROM schema_migrations WHERE version = 3")
    assert entry.main([]) == 1
    assert "migration 3" in caplog.text
