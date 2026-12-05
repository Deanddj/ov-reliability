"""One line over some days: its plan, what was seen of it, its gaps and its trips."""

from collections.abc import Callable, Collection, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Protocol

from ov_reliability.collector.records import Marker
from ov_reliability.config import ApiConfig, LinePattern
from ov_reliability.kv6.parse import TripKey
from ov_reliability.stats.align import align_observations
from ov_reliability.stats.feed import feed_gaps
from ov_reliability.stats.gaps import Gap, gaps
from ov_reliability.stats.trips import Observations, Trip, build_trips
from ov_reliability.timetables.netex import Line, TimetableFile
from ov_reliability.timetables.plan import PlannedTrip, planned_trips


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


@dataclass(frozen=True)
class Conflict:
    """Planning numbers that can't be told apart into lines with this config."""

    operator: str
    mode: str
    public_code: str
    planning_numbers: tuple[str, ...]
    pattern: LinePattern | None = None  # a config entry naming a split number
    line_code: str | None = None  # a code that different public numbers end up with

    def __str__(self) -> str:
        if self.pattern is not None:
            return f"{self.pattern} in the config names a split number: use its town codes"
        numbers = ", ".join(self.planning_numbers)
        if self.line_code is not None:
            return (
                f"{self.operator} {self.mode} line code {self.line_code} is made by different "
                f"public numbers: {numbers}"
            )
        return (
            f"{self.operator} {self.mode} {self.public_code} is shared by {numbers}: "
            "give each a town in [api.towns] or list them in one_line"
        )


class ConflictError(ValueError):
    def __init__(self, conflict: Conflict) -> None:
        super().__init__(str(conflict))
        self.conflict = conflict


def line_planning_numbers(
    settings: ApiConfig, timetable: TimetableFile, operator: str, mode: str, code: str
) -> set[str]:
    """The planning numbers in a file of the line with this code, ignored ones included."""
    return {
        number
        for number, info in timetable.lines.items()
        if info.mode == mode and settings.line_code(operator, number, info.public_code) == code
    }


def plan_line(
    settings: ApiConfig,
    plans: Timetables,
    operator: str,
    mode: str,
    code: str,
    days: Sequence[date],
) -> LinePlan:
    timetables_of, series = settings.timetables_of(operator)
    ignored = settings.ignored(operator)
    source = settings.realtime_for(operator, mode, code)
    planned: list[PlannedTrip] = []
    numbers: set[str] = set()
    feed_numbers: set[str] = set()
    files: dict[date, tuple[str, ...]] = {}
    for day in days:
        day_files = plans.timetables(timetables_of, day, series)
        by_file = {
            t.header.file_name: line_planning_numbers(settings, t, operator, mode, code)
            for t in day_files
        }
        on_line = set().union(*by_file.values())
        for conflict in find_conflicts(settings, operator, day_files):
            if conflict.mode == mode and on_line & set(conflict.planning_numbers):
                raise ConflictError(conflict)
        feed_numbers |= {
            number
            for timetable in day_files
            for number, info in timetable.lines.items()
            if source is not None
            and settings.realtime_for(
                operator, info.mode, settings.line_code(operator, number, info.public_code)
            )
            == source
        }
        timetables = [t for t in day_files if by_file[t.header.file_name]]
        files[day] = tuple(t.header.file_name for t in timetables)
        numbers |= on_line
        planned += [
            trip
            for trip in planned_trips(
                timetables,
                timetables_of,
                lambda t: line_planning_numbers(settings, t, operator, mode, code),
                day,
            )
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


def find_conflicts(
    settings: ApiConfig, operator: str, files: Iterable[TimetableFile]
) -> list[Conflict]:
    """What in these files the config doesn't split into lines, sorted by mode and number."""
    ignored = settings.ignored(operator)
    shared: dict[tuple[str, str], set[str]] = {}
    for timetable in files:
        for number, line in timetable.lines.items():
            if number not in ignored:
                shared.setdefault((line.mode, line.public_code), set()).add(number)

    def served(mode: str, public_code: str, number: str) -> bool:
        return settings.serves(operator, mode, settings.line_code(operator, number, public_code))

    patterns = dict.fromkeys(
        [
            *settings.lines,
            *settings.no_realtime,
            *settings.partial_realtime,
            *(p for limitation in settings.limitations for p in limitation.lines),
        ]
    )
    found: list[Conflict] = []
    by_code: dict[tuple[str, str], set[tuple[str, str]]] = {}  # to (public number, number)
    for (mode, public_code), numbers in shared.items():
        ordered = tuple(sorted(numbers))
        towns = [settings.town_of(operator, number) for number in ordered]
        # The config alone doesn't know public numbers, so this can't be checked at startup.
        if any(towns):
            found += [
                Conflict(operator, mode, public_code, ordered, pattern=pattern)
                for pattern in patterns
                if pattern.operator == operator
                and pattern.mode in ("*", mode)
                and pattern.code == public_code
            ]
        if (
            len(ordered) > 1
            and any(served(mode, public_code, number) for number in ordered)
            and not all(towns)
            and not all(settings.is_one_line(operator, number) for number in ordered)
        ):
            found.append(Conflict(operator, mode, public_code, ordered))
        else:
            for number in ordered:
                code = settings.line_code(operator, number, public_code)
                by_code.setdefault((mode, code), set()).add((public_code, number))
    for (mode, code), members in by_code.items():
        public_codes = {public_code for public_code, _ in members}
        if len(public_codes) > 1 and settings.serves(operator, mode, code):
            numbers_of_code = tuple(sorted(number for _, number in members))
            found.append(
                Conflict(operator, mode, min(public_codes), numbers_of_code, line_code=code)
            )
    return sorted(found, key=lambda conflict: (conflict.mode, conflict.public_code))


def split_numbers(
    settings: ApiConfig, operator: str, files: Iterable[TimetableFile]
) -> set[tuple[str, str]]:
    """(mode, public number) of the numbers that in these files are only lines per town."""
    ignored = settings.ignored(operator)
    codes: set[tuple[str, str]] = set()
    towned: set[tuple[str, str]] = set()
    for timetable in files:
        for number, line in timetable.lines.items():
            if number in ignored:
                continue
            codes.add((line.mode, settings.line_code(operator, number, line.public_code)))
            if settings.town_of(operator, number) is not None:
                towned.add((line.mode, line.public_code))
    return towned - codes


def served_lines(
    settings: ApiConfig, operator: str, files: Iterable[TimetableFile]
) -> dict[tuple[str, str], dict[str, Line]]:
    """The served lines in these files: (mode, code) to planning number to line.

    Planning numbers in a conflict are left out rather than merged.
    """
    files = list(files)
    grouped: dict[tuple[str, str], dict[str, Line]] = {}
    left_out = settings.ignored(operator)
    for conflict in find_conflicts(settings, operator, files):
        left_out |= set(conflict.planning_numbers)
    for timetable in files:
        for number, line in timetable.lines.items():
            code = settings.line_code(operator, number, line.public_code)
            if number not in left_out and settings.serves(operator, line.mode, code):
                grouped.setdefault((line.mode, code), {})[number] = line
    return grouped
