"""When an operating day is finished."""

from datetime import UTC, date, datetime, time, timedelta

from ov_reliability.timetables.netex import LOCAL


def finished_at(day: date, compute_after: time) -> datetime:
    return datetime.combine(day + timedelta(days=1), compute_after, LOCAL).astimezone(UTC)


def latest_finished(now: datetime, compute_after: time) -> date:
    day = now.astimezone(LOCAL).date() - timedelta(days=1)
    return day if finished_at(day, compute_after) <= now else day - timedelta(days=1)
