"""Turning UTC records into responses: local times with an offset, and the requested range."""

import re
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ov_reliability.config import MAX_LIMITS, Reason
from ov_reliability.stats.gaps import Gap
from ov_reliability.stats.history import DirectionHistory
from ov_reliability.stats.stops import stop_name
from ov_reliability.stats.summary import DirectionSummary
from ov_reliability.stats.trips import Status, Trip
from ov_reliability.timetables.netex import LOCAL

_EARLIEST = datetime(1900, 1, 1, tzinfo=UTC)
_LATEST = datetime(9000, 1, 1, tzinfo=UTC)


class RangeError(ValueError):
    pass


def local(at: datetime) -> str:
    """The one place a time is turned into Europe/Amsterdam (decision 054)."""
    if at.tzinfo is None:
        raise ValueError(f"naive time {at} can't be rendered")
    return at.astimezone(LOCAL).isoformat(timespec="seconds")


def parse_range(
    start: str | None,
    end: str | None,
    now: datetime,
    default: timedelta,
    longest: timedelta,
) -> tuple[datetime, datetime]:
    """The requested [from, to); without `to` it ends now, without `from` it is `default` long."""
    to = _parse_time("to", end) if end is not None else now
    since = _parse_time("from", start) if start is not None else to - default
    if since > to:
        raise RangeError("from is after to")
    if to - since > longest:
        raise RangeError(f"the range is longer than {longest.days} days")
    return since, to


def _parse_time(name: str, value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        # A "+" in a query string arrives as a space.
        hint = " (send '+' as %2B)" if " " in value else ""
        raise RangeError(f"{name} is not an ISO 8601 time: {value!r}{hint}") from None
    if parsed.tzinfo is None:
        # Never guessed (decision 054).
        raise RangeError(f"{name} has no UTC offset: {value!r}")
    # Far enough from the ends of the calendar that the range and its days can be computed.
    if not _EARLIEST <= parsed <= _LATEST:
        raise RangeError(f"{name} is out of range: {value!r}")
    return parsed


_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_BETWEEN = re.compile(r"(\d\d:\d\d)-(\d\d:\d\d)")
_LIMIT = re.compile(r"[+-]?[0-9]{1,6}")


def parse_days(
    first: date | None, last: date | None, latest: date, longest: int
) -> tuple[date, date]:
    """The requested operating days, inclusive; by default the 28 up to `latest`."""
    to = last if last is not None else latest
    try:
        since = first if first is not None else to - timedelta(days=27)
    except OverflowError:
        raise RangeError("to_day is out of range") from None
    if since > to:
        raise RangeError("from_day is after to_day")
    if (to - since).days >= longest:
        raise RangeError(f"the range is longer than {longest} days")
    return since, to


def parse_weekdays(value: str | None) -> frozenset[int] | None:
    if value is None:
        return None
    names = value.split(",")
    for name in names:
        if name not in _WEEKDAYS:
            raise RangeError(f"weekdays has {name!r}; use {','.join(_WEEKDAYS)}")
    return frozenset(_WEEKDAYS.index(name) for name in names)


def parse_between(value: str | None) -> tuple[time, time] | None:
    if value is None:
        return None
    match = _BETWEEN.fullmatch(value)
    try:
        if match is None:
            raise ValueError
        start, end = time.fromisoformat(match[1]), time.fromisoformat(match[2])
    except ValueError:
        raise RangeError(f"between is not like 07:00-09:30: {value!r}") from None
    if start == end:
        raise RangeError("between starts and ends at the same time")
    return start, end


def parse_limits(value: str | None, default: tuple[int, ...]) -> tuple[int, ...]:
    if value is None:
        return default
    parts = value.split(",")
    if not all(_LIMIT.fullmatch(part) for part in parts):
        raise RangeError(f"limits is not a list of seconds: {value!r}")
    limits = tuple(int(part) for part in parts)
    if len(limits) > MAX_LIMITS:
        raise RangeError(f"limits has more than {MAX_LIMITS} values")
    if any(a >= b for a, b in pairwise(limits)):
        raise RangeError("limits must be ascending")
    return limits


def operating_days(start: datetime, end: datetime) -> list[date]:
    """The operating days that can have a departure in [start, end).

    A trip can run past midnight, so the day before the range starts is included.
    """
    first = start.astimezone(LOCAL).date() - timedelta(days=1)
    last = max(end - timedelta(microseconds=1), start).astimezone(LOCAL).date()
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, serialize_by_alias=True, validate_by_name=True)


class LineOut(_Model):
    operator: str
    mode: str
    code: str
    public_code: str = Field(description="The number riders see; `code` is the key")
    town: str | None = Field(
        description="Set when one public number is several lines in different towns"
    )
    name: str
    brand: str | None
    planning_numbers: list[str]
    realtime: bool


class OperatorOut(_Model):
    operator: str
    name: str
    region: str


class OperatorsResponse(_Model):
    operators: list[OperatorOut]


class LinesResponse(_Model):
    lines: list[LineOut]


class MetaLine(_Model):
    operator: str
    mode: str
    code: str
    public_code: str = Field(description="The number riders see; `code` is the key")
    town: str | None = Field(
        description="Set when one public number is several lines in different towns"
    )
    planning_numbers: list[str]
    realtime: bool
    limitations: list[Reason] = Field(description="Why this line's data is known to be weak")


class GapOut(_Model):
    recorder: str
    topic: str | None
    from_: str = Field(alias="from")
    to: str
    reason: str


class Meta(_Model):
    line: MetaLine
    from_: str = Field(alias="from")
    to: str
    generated_at: str
    timetable_files: dict[str, list[str]]
    data_until: dict[str, str]
    recorder_gaps: list[GapOut]


class DepartureOut(_Model):
    stop_code: str
    stop_name: str | None
    stop: str | None = Field(description="The stop's name without its platform")
    sequence: int | None
    planned: str | None
    actual: str | None
    delay_seconds: int | None
    event: Literal["DEPARTURE", "ARRIVAL"] | None
    cancelled: bool


class TripOut(_Model):
    operating_day: date
    planning_number: str
    journey_number: int
    planned: bool
    reinforcement: int
    direction: str | None
    destination: str | None
    planned_start: str | None
    status: Status
    departures: list[DepartureOut]


class TripsResponse(_Model):
    meta: Meta
    trips: list[TripOut]


class TripCountsOut(_Model):
    total: int
    ran: int
    cancelled: int
    missing: int
    unknown: int
    not_yet_due: int
    unplanned: int


class DepartureCountsOut(_Model):
    total: int
    known_delay: int
    unknown_delay: int
    cancelled: int


class PercentilesOut(_Model):
    p10: int | None
    p50: int | None
    p90: int | None


class DirectionOut(_Model):
    direction: str | None
    trips: TripCountsOut
    departures: DepartureCountsOut
    delay_seconds: PercentilesOut


class SummaryResponse(_Model):
    meta: Meta
    directions: list[DirectionOut]


class HistoryMeta(_Model):
    line: MetaLine
    from_day: date
    to_day: date
    days: list[date]
    days_not_computed: list[date]
    gaps: dict[date, list[GapOut]]
    limits: list[int]
    generated_at: str


class StatusCountsOut(_Model):
    total: int
    ran: int
    cancelled: int
    missing: int
    unknown: int


class BlockOut(_Model):
    total: int
    known: int
    unknown: int
    skipped: int
    p10: int | None
    p50: int | None
    p90: int | None
    counts: list[int]


class ArrivalBlockOut(BlockOut):
    from_departure: int


class StopBlockOut(_Model):
    name: str
    departures: BlockOut


class DayBlockOut(_Model):
    day: date
    trips: StatusCountsOut
    departures: BlockOut
    arrivals: ArrivalBlockOut | None


class DirectionHistoryOut(_Model):
    direction: str | None
    trips: StatusCountsOut
    departures: BlockOut
    arrivals: ArrivalBlockOut | None
    stops: list[StopBlockOut]
    days: list[DayBlockOut] = Field(description="The same trips, split by operating day")


class HistoryResponse(_Model):
    meta: HistoryMeta
    unplanned: int | None
    directions: list[DirectionHistoryOut]


class BusiestLineOut(_Model):
    operator: str
    mode: str
    code: str
    public_code: str = Field(description="The number riders see; `code` is the key")
    town: str | None = Field(
        description="Set when one public number is several lines in different towns"
    )
    trips: int
    departures: BlockOut


class BusiestResponse(_Model):
    from_day: date
    to_day: date
    limits: list[int]
    lines: list[BusiestLineOut]


class StopLine(_Model):
    mode: str
    code: str
    public_code: str = Field(description="The number riders see; `code` is the key")
    town: str | None = Field(
        description="Set when one public number is several lines in different towns"
    )
    direction: str | None


class StopOut(_Model):
    operator: str
    name: str
    lines: list[StopLine]


class StopsResponse(_Model):
    stops: list[StopOut]


def gap_out(gap: Gap) -> GapOut:
    return GapOut(
        recorder=gap.recorder,
        topic=gap.topic,
        from_=local(gap.start),
        to=local(gap.end),
        reason=gap.reason,
    )


def trip_out(trip: Trip) -> TripOut:
    return TripOut(
        operating_day=trip.operating_day,
        planning_number=trip.planning_number,
        journey_number=trip.journey_number,
        planned=trip.planned,
        reinforcement=trip.reinforcement,
        direction=trip.direction,
        destination=trip.destination,
        planned_start=_maybe_local(trip.planned_start),
        status=trip.status,
        departures=[
            DepartureOut(
                stop_code=d.stop_code,
                stop_name=d.stop_name,
                stop=stop_name(d.stop_name) if d.stop_name is not None else None,
                sequence=d.sequence,
                planned=_maybe_local(d.planned),
                actual=_maybe_local(d.actual),
                delay_seconds=d.delay_seconds,
                event=d.event,
                cancelled=d.cancelled,
            )
            for d in trip.departures
        ],
    )


def direction_out(summary: DirectionSummary) -> DirectionOut:
    return DirectionOut(
        direction=summary.direction,
        trips=TripCountsOut(**vars(summary.trips)),
        departures=DepartureCountsOut(**vars(summary.departures)),
        delay_seconds=PercentilesOut(**vars(summary.delay_seconds)),
    )


def history_out(found: DirectionHistory) -> DirectionHistoryOut:
    return DirectionHistoryOut.model_validate(asdict(found))


def _maybe_local(at: datetime | None) -> str | None:
    return local(at) if at is not None else None
