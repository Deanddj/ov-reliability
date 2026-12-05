"""One line over some days: its plan, what was seen of it, its gaps and its trips."""

from collections.abc import Callable, Collection, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Protocol

from ov_reliability.collector.records import Marker
from ov_reliability.config import ApiConfig
from ov_reliability.kv6.parse import TripKey
from ov_reliability.stats.align import align_observations
from ov_reliability.stats.feed import feed_gaps
from ov_reliability.stats.gaps import Gap, gaps
from ov_reliability.stats.trips import Observations, Trip, build_trips
from ov_reliability.timetables.netex import Line, TimetableFile
from ov_reliability.timetables.plan import LineName, PlannedTrip, line_numbers, planned_trips


class Store(Protocol):
    """What is read from the database; `api.queries.Reader` in production."""

    def observations(
        self, owner: str, planning_numbers: Collection[str], days: Collection[date]
    ) -> dict[TripKey, Observations]: ...

    def sighted(
        self,
        owner: str,
        planning_numbers: Collection[str],
        days: Collection[date],
        tolerance: timedelta,
    ) -> list[tuple[datetime, datetime]]: ...

    def markers(self, recorder: str, start: datetime, end: datetime) -> list[Marker]: ...

    def data_until(self) -> dict[str, datetime]: ...


class Timetables(Protocol):
    def timetables(
        self, operator: str, day: date, series: Collection[str] | None = None
    ) -> list[TimetableFile]: ...


@dataclass(frozen=True)
class LinePlan:
    operator: str  # the API's operator, e.g. "uov"
    mode: str
    code: str
    days: tuple[date, ...]
    planned: tuple[PlannedTrip, ...]  # without ignored planning numbers
    numbers: frozenset[str]  # the line's planning numbers, ignored ones included
    feed_numbers: frozenset[str]  # those of every line with the same real-time source
    timetable_files: dict[date, tuple[str, ...]]


@dataclass(frozen=True)
class LineTrips:
    trips: list[Trip]
    gaps: list[Gap]
    data_until: dict[str, datetime]


def plan_line(
    settings: ApiConfig,
    plans: Timetables,
    operator: str,
    mode: str,
    code: str,
    days: Sequence[date],
) -> LinePlan:
    timetables_of, series = settings.timetables_of(operator)
    line = LineName(timetables_of, mode, code)
    ignored = settings.ignored(operator)
    source = settings.realtime_for(operator, mode, code)
    planned: list[PlannedTrip] = []
    numbers: set[str] = set()
    feed_numbers: set[str] = set()
    files: dict[date, tuple[str, ...]] = {}
    for day in days:
        day_files = plans.timetables(timetables_of, day, series)
        feed_numbers |= {
            number
            for timetable in day_files
            for number, info in timetable.lines.items()
            if source is not None
            and settings.realtime_for(operator, info.mode, info.public_code) == source
        }
        timetables = [t for t in day_files if line_numbers(t, line)]
        files[day] = tuple(t.header.file_name for t in timetables)
        numbers |= {n for t in timetables for n in line_numbers(t, line)}
        planned += [
            trip
            for trip in planned_trips(timetables, line, day)
            if trip.planning_number not in ignored
        ]
    return LinePlan(
        operator,
        mode,
        code,
        tuple(days),
        tuple(planned),
        frozenset(numbers),
        frozenset(feed_numbers),
        files,
    )


def line_trips(
    settings: ApiConfig,
    plan: LinePlan,
    connect: Callable[[], AbstractContextManager[Store]],
    since: datetime,
    until: datetime,
    now: datetime,
) -> LineTrips:
    """The line's trips with a departure in [since, until), and the gaps of its source."""
    source = settings.realtime_for(plan.operator, plan.mode, plan.code)
    planned = plan.planned
    observations: dict[TripKey, Observations] = {}
    found_gaps: list[Gap] = []
    sighted: list[tuple[datetime, datetime]] = []
    feed_gap = timedelta(minutes=settings.feed_gap_minutes)
    until_by_recorder: dict[str, datetime] = {}
    if source is not None:
        # Gaps matter over each trip's whole window, which can start before the range.
        gaps_from = min([since, *(trip.start for trip in planned)])
        owner = settings.timetables_of(plan.operator)[0].upper()
        with connect() as store:
            # Ignored planning numbers are read too: if they run, they show as unplanned.
            observations = store.observations(owner, sorted(plan.numbers), plan.days)
            # The next day's first trips end a gap that runs past the last day.
            sighted = store.sighted(
                owner,
                sorted(plan.feed_numbers),
                [*plan.days, max(plan.days) + timedelta(days=1)],
                feed_gap,
            )
            markers = store.markers(source.recorder, gaps_from, now)
            until_by_recorder = {
                recorder: at
                for recorder, at in store.data_until().items()
                if recorder == source.recorder
            }
        found_gaps = gaps(source.recorder, markers, source.topics, gaps_from, now)
    matched, unplaced = (
        align_observations(planned, observations)
        if source is not None and source.match_by_time
        else (observations, {})
    )
    if source is not None and source.recorder in until_by_recorder:
        found_gaps += feed_gaps(
            source.recorder,
            planned,
            matched,
            sighted,
            until_by_recorder[source.recorder],
            feed_gap,
        )
        found_gaps.sort(key=lambda gap: gap.start)
    found = build_trips(
        planned,
        matched,
        found_gaps,
        until_by_recorder.get(source.recorder) if source else None,
        now,
        since,
        until,
        timedelta(minutes=settings.missing_after_minutes),
        source is not None and settings.silence_is_missing(plan.operator, plan.mode, plan.code),
        unplaced,
    )
    return LineTrips(found, found_gaps, until_by_recorder)


def served_lines(
    settings: ApiConfig, operator: str, files: Iterable[TimetableFile]
) -> dict[tuple[str, str], dict[str, Line]]:
    """The served lines in these files: (mode, code) to planning number to line."""
    grouped: dict[tuple[str, str], dict[str, Line]] = {}
    ignored = settings.ignored(operator)
    for timetable in files:
        for number, line in timetable.lines.items():
            if number not in ignored and settings.serves(operator, line.mode, line.public_code):
                grouped.setdefault((line.mode, line.public_code), {})[number] = line
    return grouped
