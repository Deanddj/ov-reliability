"""The HTTP endpoints: served lines, and per line its trips and their summary."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Annotated, Literal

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
from ov_reliability.config import ApiConfig
from ov_reliability.stats.gaps import Gap
from ov_reliability.stats.line import Store, line_trips, plan_line, served_lines
from ov_reliability.stats.summary import summarise
from ov_reliability.stats.trips import Trip
from ov_reliability.timetables.netex import LOCAL, TimetableFile
from ov_reliability.timetables.plan import (
    LineName,
    NoTimetableError,
    line_numbers,
)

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
            files = _timetables(plans, settings.timetables_of(operator), today)
            grouped = served_lines(settings, operator, files)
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
        source = settings.realtime_for(operator, mode, code)
        ignored = settings.ignored(operator)
        days = render.operating_days(since, until)
        try:
            plan = plan_line(settings, plans, operator, mode, code, days)
        except NoTimetableError as exc:
            raise _no_timetable(exc) from None
        if not plan.numbers - ignored:
            # `/v1/lines` lists today's lines; one the range's files lack has no trips there.
            today = now.astimezone(LOCAL).date()
            timetables_of = settings.timetables_of(operator)
            line = LineName(timetables_of[0], mode, code)
            current = {
                n for t in _timetables(plans, timetables_of, today) for n in line_numbers(t, line)
            }
            plan = replace(plan, numbers=plan.numbers | current)
        if not plan.numbers - ignored:
            raise HTTPException(404, f"line {operator}/{mode}/{code} is not in the timetable")
        result = line_trips(settings, plan, connect, since, until, now)
        found = result.trips
        if direction is not None:
            found = [trip for trip in found if trip.direction == direction]
        in_range = [
            Gap(g.recorder, g.topic, max(g.start, since), min(g.end, until), g.reason)
            for g in result.gaps
            if g.start < until and g.end > since
        ]
        meta = Meta(
            line=MetaLine(
                operator=operator,
                mode=mode,
                code=code,
                planning_numbers=sorted(plan.numbers - ignored),
                realtime=source is not None,
            ),
            from_=render.local(since),
            to=render.local(until),
            generated_at=render.local(now),
            timetable_files={
                day.isoformat(): list(names) for day, names in plan.timetable_files.items()
            },
            data_until={recorder: render.local(at) for recorder, at in result.data_until.items()},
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
        raise _no_timetable(exc) from None


def _no_timetable(exc: NoTimetableError) -> HTTPException:
    # Without a plan, "missing" and "not scheduled" can't be told apart.
    return HTTPException(503, str(exc))


def _code_order(code: str) -> tuple[int, str]:
    return (int(code), "") if code.isdigit() else (1 << 30, code)
