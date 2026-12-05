"""Computing an operator's finished day with the rules of `/trips`."""

from collections.abc import Collection, Iterable, Mapping
from contextlib import nullcontext
from datetime import UTC, date, datetime, time, timedelta
from functools import cache

from ov_reliability.collector.records import Marker
from ov_reliability.config import ApiConfig
from ov_reliability.days.finished import finished_at
from ov_reliability.days.store import LineDay
from ov_reliability.kv6.parse import TripKey
from ov_reliability.stats.day import DayTrip, day_trips
from ov_reliability.stats.gaps import Gap
from ov_reliability.stats.line import (
    Store,
    Timetables,
    find_conflicts,
    line_trips,
    plan_line,
    served_lines,
)
from ov_reliability.stats.trips import Observations
from ov_reliability.timetables.netex import LOCAL, TimetableFile
from ov_reliability.timetables.plan import NoTimetableError

ONE_DAY = timedelta(days=1)


def pending(
    days_with_data: Iterable[date],
    computed: set[tuple[str, date]],
    settings: ApiConfig,
    data_until: Mapping[str, datetime],
    compute_after: time,
    first: date,
    now: datetime,
) -> list[tuple[str, date]]:
    """The operators' days that can be computed and aren't yet, newest first."""
    recorders: dict[str, set[str]] = {pattern.operator: set() for pattern in settings.lines}
    for source in settings.realtime:
        for pattern in source.lines:
            if pattern.operator in recorders:
                recorders[pattern.operator].add(source.recorder)
    found = []
    for day in sorted(days_with_data, reverse=True):
        finished = finished_at(day, compute_after)
        if day < first or finished > now:
            continue
        for operator in sorted(recorders):
            loaded = all(
                recorder in data_until and data_until[recorder] >= finished
                for recorder in recorders[operator]
            )
            if loaded and (operator, day) not in computed:
                found.append((operator, day))
    return found


def compute_day(
    settings: ApiConfig,
    operator: str,
    day: date,
    store: Store,
    plans: Timetables,
    now: datetime,
) -> list[LineDay]:
    once = _OnceStore(store)
    files = _OnceTimetables(plans)
    name, series = settings.timetables_of(operator)
    day_files = files.timetables(name, day, series)
    # served_lines leaves these numbers out, so the day would be stored without their lines.
    conflicts = find_conflicts(settings, operator, day_files)
    if conflicts:
        raise ValueError(f"{operator} {day}: " + "; ".join(map(str, conflicts)))
    lines = served_lines(settings, operator, day_files)
    if not lines:
        raise ValueError(f"{operator} has no served line on {day}")
    # A request for this day reads its neighbours too (decision 119).
    days = [
        d for d in (day - ONE_DAY, day, day + ONE_DAY) if _has_timetable(files, name, d, series)
    ]
    since = datetime.combine(day - ONE_DAY, time(), LOCAL).astimezone(UTC)
    until = datetime.combine(day + 3 * ONE_DAY, time(), LOCAL).astimezone(UTC)
    results = []
    for mode, code in sorted(lines):
        plan = plan_line(settings, files, operator, mode, code, days)
        found = line_trips(settings, plan, lambda: nullcontext(once), since, until, now)
        trips, unplanned = day_trips(plan.planned, found.trips, day)
        results.append(
            LineDay(
                mode,
                code,
                settings.realtime_for(operator, mode, code) is not None,
                unplanned,
                _gaps_during(trips, found.gaps),
                plan.timetable_files[day],
                tuple(trips),
            )
        )
    return results


def _has_timetable(
    files: Timetables, operator: str, day: date, series: Collection[str] | None
) -> bool:
    try:
        files.timetables(operator, day, series)
    except NoTimetableError:
        return False
    return True


def _gaps_during(trips: list[DayTrip], gaps: list[Gap]) -> tuple[Gap, ...]:
    if not trips:
        return ()
    start = min(trip.start for trip in trips)
    end = max(trip.start + timedelta(seconds=trip.pattern.stops[-1].arrival_s) for trip in trips)
    return tuple(
        Gap(g.recorder, g.topic, max(g.start, start), min(g.end, end), g.reason)
        for g in gaps
        if g.start < end and g.end > start
    )


class _OnceTimetables:
    """Every line of an operator asks for the same days."""

    def __init__(self, plans: Timetables) -> None:
        self._read = cache(plans.timetables)

    def timetables(
        self, operator: str, day: date, series: Collection[str] | None = None
    ) -> list[TimetableFile]:
        return self._read(operator, day, None if series is None else frozenset(series))


class _OnceStore:
    """Every line of a source asks for the same sightings and markers."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._sighted = cache(store.sighted)
        self._markers = cache(store.markers)
        self._data_until = cache(store.data_until)

    def observations(
        self, owner: str, planning_numbers: Collection[str], days: Collection[date]
    ) -> dict[TripKey, Observations]:
        return self._store.observations(owner, planning_numbers, days)

    def sighted(
        self,
        owner: str,
        planning_numbers: Collection[str],
        days: Collection[date],
        tolerance: timedelta,
    ) -> list[tuple[datetime, datetime]]:
        return self._sighted(owner, tuple(planning_numbers), tuple(days), tolerance)

    def markers(self, recorder: str, start: datetime, end: datetime) -> list[Marker]:
        return self._markers(recorder, start, end)

    def data_until(self) -> dict[str, datetime]:
        return self._data_until()
