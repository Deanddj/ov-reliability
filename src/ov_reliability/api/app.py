"""The HTTP endpoints: served lines, and per line its trips and their summary."""

from collections.abc import Callable, Collection
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Annotated, Literal, Protocol

from fastapi import FastAPI, HTTPException, Query

from ov_reliability.api import render
from ov_reliability.api.render import (
    LineOut,
    LinesResponse,
    Meta,
    MetaLine,
    RangeError,
    SummaryResponse,
    TripsResponse,
)
from ov_reliability.api.timetables import PlanCache
from ov_reliability.collector.records import Marker
from ov_reliability.config import ApiConfig
from ov_reliability.kv6.parse import TripKey
from ov_reliability.stats.align import align_observations
from ov_reliability.stats.feed import feed_gaps
from ov_reliability.stats.gaps import Gap, gaps
from ov_reliability.stats.summary import summarise
from ov_reliability.stats.trips import Observations, Trip, build_trips
from ov_reliability.timetables.netex import LOCAL, TimetableFile
from ov_reliability.timetables.plan import (
    LineName,
    NoTimetableError,
    PlannedTrip,
    line_numbers,
    planned_trips,
)


class Store(Protocol):
    """What the API reads from the database; `queries.Reader` in production."""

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


type Direction = Literal["inbound", "outbound"]

TIME_HELP = "ISO 8601 with a UTC offset; send '+' as %2B"


@dataclass(frozen=True)
class _Result:
    meta: Meta
    trips: list[Trip]


def create_app(
    settings: ApiConfig,
    connect: Callable[[], AbstractContextManager[Store]],
    plans: PlanCache,
    clock: Callable[[], datetime],
) -> FastAPI:
    app = FastAPI(
        title="ov-reliability",
        summary="Can I trust this line right now? Trips and delays of Dutch public transport.",
        version="1",
    )

    @app.get("/v1/lines")
    def lines() -> LinesResponse:
        today = clock().astimezone(LOCAL).date()
        found: list[LineOut] = []
        for operator in sorted({pattern.operator for pattern in settings.lines}):
            grouped: dict[tuple[str, str], dict[str, str]] = {}
            for timetable in _timetables(plans, settings.timetables_of(operator), today):
                for number, line in timetable.lines.items():
                    if number in settings.ignored(operator):
                        continue
                    if settings.serves(operator, line.mode, line.public_code):
                        names = grouped.setdefault((line.mode, line.public_code), {})
                        names[number] = line.name
            for (mode, code), names in grouped.items():
                numbers = sorted(names)
                found.append(
                    LineOut(
                        operator=operator,
                        mode=mode,
                        code=code,
                        name=names[numbers[0]],
                        planning_numbers=numbers,
                        realtime=settings.realtime_for(operator, mode, code) is not None,
                    )
                )
        found.sort(key=lambda line: (line.operator, line.mode, _code_order(line.code)))
        return LinesResponse(lines=found)

    @app.get("/v1/lines/{operator}/{mode}/{code}/trips")
    def trips(
        operator: str,
        mode: str,
        code: str,
        start: Annotated[str | None, Query(alias="from", description=TIME_HELP)] = None,
        end: Annotated[str | None, Query(alias="to", description=TIME_HELP)] = None,
        direction: Direction | None = None,
    ) -> TripsResponse:
        result = _request(operator, mode, code, start, end, direction)
        return TripsResponse(meta=result.meta, trips=[render.trip_out(t) for t in result.trips])

    @app.get("/v1/lines/{operator}/{mode}/{code}/summary")
    def summary(
        operator: str,
        mode: str,
        code: str,
        start: Annotated[str | None, Query(alias="from", description=TIME_HELP)] = None,
        end: Annotated[str | None, Query(alias="to", description=TIME_HELP)] = None,
        direction: Direction | None = None,
    ) -> SummaryResponse:
        result = _request(operator, mode, code, start, end, direction)
        directions = [render.direction_out(block) for block in summarise(result.trips)]
        return SummaryResponse(meta=result.meta, directions=directions)

    def _request(
        operator: str,
        mode: str,
        code: str,
        start: str | None,
        end: str | None,
        direction: Direction | None,
    ) -> _Result:
        if not settings.serves(operator, mode, code):
            raise HTTPException(404, f"line {operator}/{mode}/{code} is not served")
        now = clock()
        try:
            since, until = render.parse_range(
                start,
                end,
                now,
                timedelta(minutes=settings.default_range_minutes),
                timedelta(days=settings.max_range_days),
            )
        except RangeError as exc:
            raise HTTPException(422, str(exc)) from None
        timetables_of = settings.timetables_of(operator)
        line = LineName(timetables_of[0], mode, code)
        ignored = settings.ignored(operator)
        source = settings.realtime_for(operator, mode, code)
        planned: list[PlannedTrip] = []
        numbers: set[str] = set()
        feed_numbers: set[str] = set()
        files: dict[str, list[str]] = {}
        for day in render.operating_days(since, until):
            day_files = _timetables(plans, timetables_of, day)
            feed_numbers |= {
                number
                for timetable in day_files
                for number, info in timetable.lines.items()
                if source is not None
                and settings.realtime_for(operator, info.mode, info.public_code) == source
            }
            timetables = [t for t in day_files if line_numbers(t, line)]
            files[day.isoformat()] = [t.header.file_name for t in timetables]
            numbers |= {n for t in timetables for n in line_numbers(t, line)}
            planned += [
                trip
                for trip in planned_trips(timetables, line, day)
                if trip.planning_number not in ignored
            ]
        if not numbers - ignored:
            # `/v1/lines` lists today's lines; one the range's files lack has no trips there.
            today = now.astimezone(LOCAL).date()
            numbers |= {
                n for t in _timetables(plans, timetables_of, today) for n in line_numbers(t, line)
            }
        if not numbers - ignored:
            raise HTTPException(404, f"line {operator}/{mode}/{code} is not in the timetable")

        observations: dict[TripKey, Observations] = {}
        found_gaps: list[Gap] = []
        sighted: list[tuple[datetime, datetime]] = []
        feed_gap = timedelta(minutes=settings.feed_gap_minutes)
        until_by_recorder: dict[str, datetime] = {}
        if source is not None:
            # Gaps matter over each trip's whole window, which can start before the range.
            gaps_from = min([since, *(trip.start for trip in planned)])
            with connect() as store:
                # Ignored planning numbers are read too: if they run, they show as unplanned.
                days = render.operating_days(since, until)
                owner = line.operator.upper()
                observations = store.observations(owner, sorted(numbers), days)
                # The next day's first trips end a gap that runs past the last day.
                sighted = store.sighted(
                    owner, sorted(feed_numbers), [*days, max(days) + timedelta(days=1)], feed_gap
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
            source is not None,
            unplaced,
        )
        if direction is not None:
            found = [trip for trip in found if trip.direction == direction]
        in_range = [
            Gap(g.recorder, g.topic, max(g.start, since), min(g.end, until), g.reason)
            for g in found_gaps
            if g.start < until and g.end > since
        ]
        meta = Meta(
            line=MetaLine(
                operator=operator,
                mode=mode,
                code=code,
                planning_numbers=sorted(numbers - ignored),
                realtime=source is not None,
            ),
            from_=render.local(since),
            to=render.local(until),
            generated_at=render.local(now),
            timetable_files=files,
            data_until={recorder: render.local(at) for recorder, at in until_by_recorder.items()},
            recorder_gaps=[render.gap_out(gap) for gap in in_range],
        )
        return _Result(meta, found)

    return app


def _timetables(
    plans: PlanCache, source: tuple[str, frozenset[str] | None], day: date
) -> list[TimetableFile]:
    try:
        return plans.timetables(source[0], day, source[1])
    except NoTimetableError as exc:
        # Without a plan, "missing" and "not scheduled" can't be told apart.
        raise HTTPException(503, str(exc)) from None


def _code_order(code: str) -> tuple[int, str]:
    return (int(code), "") if code.isdigit() else (1 << 30, code)
