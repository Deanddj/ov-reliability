"""The rules of the checks: each returns None when healthy, or the reason it is not."""

import json
from collections.abc import Collection
from datetime import date, datetime, time, timedelta

from ov_reliability.collector.silence import AMSTERDAM, ServiceHours
from ov_reliability.days.finished import latest_finished


def check_data(
    until: datetime | None, now: datetime, limit: timedelta, hours: ServiceHours | None
) -> str | None:
    if until is None:
        return "nothing loaded yet"
    since = until
    if hours is not None:
        window = hours.window_start(now)
        if window is None:
            return None
        since = max(until, window)
    if now - since <= limit:
        return None
    return f"data until {_local(until)}, {_minutes(now - until)} minutes old"


def check_feed(
    last_seen: datetime | None,
    until: datetime | None,
    now: datetime,
    limit: timedelta,
    hours: ServiceHours,
) -> str | None:
    """`last_seen` is of trips of `feed_day` only: a frozen feed can repeat older ones."""
    window = hours.window_start(now)
    if window is None or until is None:
        return None
    since = window if last_seen is None else max(last_seen, window)
    # Up to `until`, so that a stopped recorder is reported by its own check only.
    if min(until, now) - since < limit:
        return None
    seen = "no trip of today seen" if last_seen is None else f"last trip seen {_local(last_seen)}"
    return f"{seen}, data until {_local(until)}"


def feed_day(now: datetime, hours: ServiceHours) -> date | None:
    window = hours.window_start(now)
    return None if window is None else window.date()


def check_days(
    computed: Collection[tuple[str, date]],
    operators: Collection[str],
    now: datetime,
    due: time,
    back: int,
) -> str | None:
    newest = latest_finished(now, due)
    missing = [
        f"{operator} {day}"
        for day in (newest - timedelta(days=i) for i in range(back))
        for operator in sorted(operators)
        if (operator, day) not in computed
    ]
    return "not computed: " + ", ".join(missing) if missing else None


def check_timetables(last_check: datetime | None, now: datetime, limit: timedelta) -> str | None:
    if last_check is None:
        return "no successful check yet"
    if now - last_check <= limit:
        return None
    return f"last successful check {_local(last_check)}"


def check_lines(body: bytes, served: Collection[str]) -> str | None:
    """`body` is a /v1/lines answer, which leaves out an operator it can't read (decision 165)."""
    shown = {line["operator"] for line in json.loads(body)["lines"]}
    missing = sorted(set(served) - shown)
    return f"no lines of {', '.join(missing)} in /v1/lines" if missing else None


def check_disk(free_gb: float, minimum_gb: float) -> str | None:
    return None if free_gb >= minimum_gb else f"{free_gb:.1f} GB free, below {minimum_gb:g} GB"


def _local(at: datetime) -> str:
    return f"{at.astimezone(AMSTERDAM):%Y-%m-%d %H:%M}"


def _minutes(span: timedelta) -> int:
    return int(span.total_seconds() // 60)
