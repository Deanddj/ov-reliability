from datetime import UTC, date, datetime, time, timedelta

import pytest

from ov_reliability.collector.silence import AMSTERDAM, ServiceHours
from ov_reliability.monitor.checks import (
    check_data,
    check_days,
    check_disk,
    check_feed,
    check_lines,
    check_timetables,
    feed_day,
)

SECOND = timedelta(seconds=1)
TEN = timedelta(minutes=10)
HALF_HOUR = timedelta(minutes=30)
FEED_HOURS = ServiceHours(time(7, 30), time(23, 30))
SIRI_HOURS = ServiceHours(time(7, 30), time(0, 30))


def local(hour: int, minute: int = 0, second: int = 0, day: int = 3) -> datetime:
    return datetime(2026, 12, day, hour, minute, second, tzinfo=AMSTERDAM).astimezone(UTC)


def test_data_limit() -> None:
    now = local(3)
    assert check_data(now - TEN, now, TEN, None) is None
    assert check_data(now - TEN - SECOND, now, TEN, None) is not None
    assert check_data(None, now, TEN, None) == "nothing loaded yet"


def test_data_reason_names_the_time() -> None:
    reason = check_data(local(11), local(12), TEN, None)
    assert reason == "data until 2026-12-03 11:00, 60 minutes old"


@pytest.mark.parametrize(
    ("now", "healthy"),
    [
        (local(3), True),
        (local(7, 29), True),
        (local(7, 40), True),
        (local(7, 40, 1), False),
    ],
)
def test_data_outside_service_hours_is_not_stale(now: datetime, healthy: bool) -> None:
    assert (check_data(local(1), now, TEN, SIRI_HOURS) is None) == healthy


def feed(last_seen: datetime | None, now: datetime, until: datetime | None = None) -> str | None:
    return check_feed(last_seen, until or now, now, HALF_HOUR, FEED_HOURS)


def test_feed_limit() -> None:
    now = local(12)
    assert feed(now - HALF_HOUR + SECOND, now) is None
    assert feed(now - HALF_HOUR, now) is not None


def test_feed_counts_from_the_start_of_its_hours() -> None:
    assert feed(None, local(7, 59, 59)) is None
    assert feed(None, local(8)) == "no trip of today seen, data until 2026-12-03 08:00"
    assert feed(local(6), local(7, 59, 59)) is None
    assert feed(local(6), local(8)) is not None


@pytest.mark.parametrize("now", [local(7, 29), local(23, 30), local(3)])
def test_feed_outside_its_hours_is_healthy(now: datetime) -> None:
    assert feed(None, now) is None


def test_stopped_recorder_is_not_reported_as_a_frozen_feed() -> None:
    assert feed(local(11, 55), local(15), until=local(12)) is None
    assert check_feed(None, None, local(12), HALF_HOUR, FEED_HOURS) is None


def test_feed_on_the_clock_change_day() -> None:
    before = datetime(2026, 10, 25, 7, 59, 59, tzinfo=AMSTERDAM).astimezone(UTC)
    assert feed(None, before) is None
    assert feed(None, before + SECOND) is not None


def test_feed_day() -> None:
    assert feed_day(local(12), FEED_HOURS) == date(2026, 12, 3)
    assert feed_day(local(3), FEED_HOURS) is None


def test_days() -> None:
    computed = {(o, date(2026, 12, d)) for o in ("gvb", "htm") for d in (1, 2)}
    due = time(12)
    assert check_days(computed, {"gvb", "htm"}, local(12), due, 2) is None
    computed.remove(("htm", date(2026, 12, 2)))
    assert check_days(computed, {"gvb", "htm"}, local(11, 59, 59), due, 1) is None
    reason = check_days(computed, {"gvb", "htm"}, local(12), due, 2)
    assert reason == "not computed: htm 2026-12-02"


def test_timetables_limit() -> None:
    now, limit = local(12), timedelta(hours=6)
    assert check_timetables(now - limit, now, limit) is None
    assert check_timetables(now - limit - SECOND, now, limit) is not None
    assert check_timetables(None, now, limit) == "no successful check yet"


def test_lines_name_every_served_operator() -> None:
    body = b'{"lines": [{"operator": "htm"}, {"operator": "htm"}, {"operator": "gvb"}]}'
    assert check_lines(body, {"htm", "gvb"}) is None
    assert check_lines(body, {"htm", "gvb", "ret", "cxx-anf"}) == (
        "no lines of cxx-anf, ret in /v1/lines"
    )


def test_disk_limit() -> None:
    assert check_disk(20.0, 20) is None
    assert check_disk(19.9, 20) == "19.9 GB free, below 20 GB"
