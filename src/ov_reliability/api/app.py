"""The HTTP endpoints: served lines, and per line its trips and their summary."""

import logging
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Hashable, Iterable
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta
from functools import cache
from threading import Event, Lock, Thread
from time import monotonic
from typing import Annotated, Literal, Protocol

from fastapi import FastAPI, HTTPException, Query

from ov_reliability.api import render
from ov_reliability.api.queries import StoredLineDay
from ov_reliability.api.render import (
    BlockOut,
    BusiestLineOut,
    BusiestResponse,
    HistoryMeta,
    HistoryResponse,
    LineOut,
    LinesResponse,
    Meta,
    MetaLine,
    OperatorOut,
    OperatorsResponse,
    RangeError,
    StopLine,
    StopOut,
    StopsResponse,
    SummaryResponse,
    TripsResponse,
)
from ov_reliability.api.timetables import PlanCache
from ov_reliability.config import ApiConfig
from ov_reliability.days.finished import latest_finished
from ov_reliability.stats.day import DayTrip, Pattern
from ov_reliability.stats.gaps import Gap
from ov_reliability.stats.history import Filters, departures_block, history
from ov_reliability.stats.line import (
    Conflict,
    ConflictError,
    Store,
    find_conflicts,
    line_planning_numbers,
    line_trips,
    plan_line,
    served_lines,
    split_numbers,
)
from ov_reliability.stats.stops import stop_key, stop_name
from ov_reliability.stats.summary import summarise
from ov_reliability.stats.trips import Trip
from ov_reliability.timetables.netex import LOCAL, TimetableFile
from ov_reliability.timetables.plan import NoTimetableError


class ApiStore(Store, Protocol):
    """`queries.Reader` in production."""

    def computed_days(self, operator: str, first: date, last: date) -> set[date]: ...

    def has_line(self, operator: str, mode: str, code: str) -> bool: ...

    def line_days(
        self, operator: str, mode: str, code: str, first: date, last: date
    ) -> list[StoredLineDay]: ...

    def day_trips(
        self, operator: str, mode: str, code: str, first: date, last: date
    ) -> list[DayTrip]: ...

    def stop_patterns(self) -> list[tuple[str, str, str, Pattern]]: ...

    def ran_counts(self, first: date, last: date) -> list[tuple[str, str, str, int]]: ...

    def days_version(self, first: date, last: date) -> tuple[int, datetime | None]: ...


type Direction = Literal["inbound", "outbound"]

log = logging.getLogger("ov_reliability.api")

TIME_HELP = "ISO 8601 with a UTC offset; send '+' as %2B"
BUSIEST_DAYS = 28
# One line's history answer holds up to about 100 kB in memory.
KEPT_HISTORIES = 512
# How often the warm-up looks for a new day or a new timetable file.
WARM_EVERY = timedelta(minutes=1)


@dataclass(frozen=True)
class _Result:
    meta: Meta
    trips: list[Trip]


def create_app(
    settings: ApiConfig,
    connect: Callable[[], AbstractContextManager[ApiStore]],
    plans: PlanCache,
    clock: Callable[[], datetime],
    compute_after: time,
    window_days: int,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        stop = Event()
        Thread(target=warm_up, args=(stop,), name="warm-up", daemon=True).start()
        yield
        stop.set()

    app = FastAPI(
        title="ov-reliability",
        summary="Can I trust this line right now? Trips and delays of Dutch public transport.",
        version="1",
        lifespan=lifespan,
    )

    # Building these answers takes a CPU-bound second or more, and they only change with the
    # stored days or the archived timetables.
    kept_lines = _Kept[LinesResponse](1)
    kept_stops = _Kept[StopsResponse](1)
    kept_histories = _Kept[HistoryResponse](KEPT_HISTORIES)
    kept_refusals = _Kept[dict[tuple[str, str], str] | None](
        len({line.operator for line in settings.lines})
    )

    def today_now() -> date:
        return clock().astimezone(LOCAL).date()

    def timetable_key() -> tuple[date, tuple[int, int]]:
        """Changes with the day and when a timetable is archived."""
        return today_now(), plans.index_version()

    def refusals(operator: str) -> dict[tuple[str, str], str] | None:
        """(mode, code) of an operator that today's timetables say not to serve, with why.

        None when they can't be read: then nothing of the operator's stored days is shown.
        """
        key = (operator, *timetable_key())
        return kept_refusals.get(key, lambda: _refusals(operator, key[1]))

    def _refusals(operator: str, today: date) -> dict[tuple[str, str], str] | None:
        source, series = settings.timetables_of(operator)
        try:
            files = plans.timetables(source, today, series)
        except NoTimetableError:
            # Deliberately swallowed: without a file nothing is known to be in conflict, and
            # the stored days stay readable. /v1/lines and /trips report the missing file.
            return {}
        except Exception:
            # Not raised: that would fail the answers over all operators, and each request
            # would parse the file again. The outcome is kept until the day or index changes.
            log.exception("Cannot read the timetables of %s", operator)
            return None
        found = {
            (mode, public): f"line {operator}/{mode}/{public} is not in the timetable"
            for mode, public in split_numbers(settings, operator, files)
        }
        for conflict in find_conflicts(settings, operator, files):
            log.error("Not served: %s", conflict)
            # A clash of line codes is about that code only; else about the number and its towns.
            codes = (
                {conflict.line_code}
                if conflict.line_code is not None
                else {conflict.public_code}
                | {
                    settings.line_code(operator, number, conflict.public_code)
                    for number in conflict.planning_numbers
                }
            )
            for code in codes:
                found[conflict.mode, code] = _refusal(operator, code, conflict)
        return found

    def refuse(operator: str, mode: str, code: str) -> None:
        found = refusals(operator)
        if found is None:
            raise HTTPException(503, f"the timetables of {operator} cannot be read")
        if (mode, code) in found:
            raise HTTPException(404, found[mode, code])

    def shown_lines() -> Callable[[str, str, str], bool]:
        """For one build: whether a line of the stored days is still one that is shown."""
        refusals_of = cache(refusals)

        def shown(operator: str, mode: str, code: str) -> bool:
            if not settings.serves(operator, mode, code):
                return False
            found = refusals_of(operator)
            return found is not None and (mode, code) not in found

        return shown

    def line_order(operator: str, code: str) -> tuple[int, str, str]:
        """By public number, then town, so that the lines of a split number sit together."""
        public, town = settings.line_label(operator, code)
        if public.isdigit():
            return int(public), "", town or ""
        return 1 << 30, public, town or ""

    @app.get("/v1/operators")
    def operators() -> OperatorsResponse:
        served = {pattern.operator for pattern in settings.lines}
        found = [
            OperatorOut(operator=code, name=source.name, region=source.region)
            for code, source in settings.operators.items()
            if code in served
        ]
        return OperatorsResponse(operators=sorted(found, key=lambda o: (o.name, o.region)))

    @app.get("/v1/lines")
    def lines() -> LinesResponse:
        key = timetable_key()
        return kept_lines.get(key, lambda: _lines(key[0]))

    def warm_up(stop: Event) -> None:
        """Builds the slow answers before a visitor asks, so a visitor gets a kept one.

        Today's timetables, by building the /v1/lines answer: parsing them took 30 s on
        2026-12-04 (decision 142). After the stored days change: /v1/stops, /v1/busiest and the
        history of each of the busiest lines, as the home page asks for them (decision 159).
        The api keeps answering meanwhile.
        """
        done = None
        warmed = None
        while True:
            key = timetable_key()
            today = key[0]
            if key != done:
                started = monotonic()
                try:
                    lines()
                    log.info("Timetables of %s ready in %.1f s", today, monotonic() - started)
                except Exception:
                    # The thread must outlive a bad file; a visitor gets the same error loudly.
                    log.exception("Cannot read the timetables of %s", today)
                done = key
            try:
                with connect() as store:
                    version = (store.days_version(date.min, date.max), timetable_key())
                if version != warmed:
                    warmed = version
                    started = monotonic()
                    stops()
                    for line in busiest().lines:
                        line_history(line.operator, line.mode, line.code)
                    log.info("Stored days ready in %.1f s", monotonic() - started)
            except Exception:
                # As above: a visitor asking for the same answer gets the error.
                log.exception("Cannot build the answers of the stored days")
            if stop.wait(WARM_EVERY.total_seconds()):
                return

    def _lines(today: date) -> LinesResponse:
        found: list[LineOut] = []
        for operator in sorted({pattern.operator for pattern in settings.lines}):
            # Logs what is left out, once per load of the timetables. One operator's bad file
            # must not take the other operators' lines with it; the monitor reports a left-out
            # operator (decision 165).
            if refusals(operator) is None:
                continue
            source, series = settings.timetables_of(operator)
            try:
                files = plans.timetables(source, today, series)
            except NoTimetableError as exc:
                log.error("Left out of /v1/lines: %s", exc)
                continue
            grouped = served_lines(settings, operator, files)
            for (mode, code), by_number in grouped.items():
                numbers = sorted(by_number)
                first = by_number[numbers[0]]
                public_code, town = settings.line_label(operator, code)
                found.append(
                    LineOut(
                        operator=operator,
                        mode=mode,
                        code=code,
                        public_code=public_code,
                        town=town,
                        name=first.name,
                        brand=first.brand,
                        planning_numbers=numbers,
                        realtime=settings.realtime_for(operator, mode, code) is not None,
                    )
                )
        found.sort(
            key=lambda line: (line.operator, line.mode, line_order(line.operator, line.code))
        )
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

    @app.get("/v1/lines/{operator}/{mode}/{code}/history")
    def line_history(
        operator: str,
        mode: str,
        code: str,
        from_day: date | None = None,
        to_day: date | None = None,
        direction: Direction | None = None,
        weekdays: Annotated[str | None, Query(description="like mon,tue")] = None,
        between: Annotated[str | None, Query(description="local time, like 07:00-09:30")] = None,
        from_stop: str | None = None,
        to_stop: str | None = None,
        limits: Annotated[
            str | None,
            Query(description="seconds, like -60,60,180; the configured default if left out"),
        ] = None,
    ) -> HistoryResponse:
        # Postgres has no text with a NUL, and "*" in the settings matches any code.
        if not settings.serves(operator, mode, code) or "\0" in mode + code:
            raise HTTPException(404, f"line {operator}/{mode}/{code} is not served")
        now = clock()
        try:
            first, last = render.parse_days(
                from_day, to_day, latest_finished(now, compute_after), window_days
            )
            if to_stop is not None and from_stop is None:
                raise RangeError("to_stop needs from_stop")
            filters = Filters(
                render.parse_weekdays(weekdays),
                render.parse_between(between),
                direction,
                from_stop,
                to_stop,
                render.parse_limits(limits, settings.default_limits),
            )
        except RangeError as exc:
            raise HTTPException(422, str(exc)) from None
        refuse(operator, mode, code)
        with connect() as store:
            if not store.has_line(operator, mode, code):
                raise HTTPException(404, f"line {operator}/{mode}/{code} has no stored days")
            version = (store.days_version(first, last), timetable_key())
            key = (operator, mode, code, first, last, filters, version)
            return kept_histories.get(
                key, lambda: _history(store, operator, mode, code, first, last, filters, now)
            )

    def _history(
        store: ApiStore,
        operator: str,
        mode: str,
        code: str,
        first: date,
        last: date,
        filters: Filters,
        now: datetime,
    ) -> HistoryResponse:
        computed = store.computed_days(operator, first, last)
        line_days = store.line_days(operator, mode, code, first, last)
        trips = store.day_trips(operator, mode, code, first, last)
        public_code, town = settings.line_label(operator, code)
        _check_stops(trips, filters.from_stop, filters.to_stop)
        every = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        wanted = [
            day for day in every if filters.weekdays is None or day.weekday() in filters.weekdays
        ]
        counted = [day for day in line_days if day.operating_day in wanted]
        whole = filters.direction is None and filters.between is None and filters.from_stop is None
        return HistoryResponse(
            meta=HistoryMeta(
                line=MetaLine(
                    operator=operator,
                    mode=mode,
                    code=code,
                    public_code=public_code,
                    town=town,
                    planning_numbers=sorted({trip.planning_number for trip in trips}),
                    realtime=settings.realtime_for(operator, mode, code) is not None,
                    limitations=settings.limitations_for(operator, mode, code),
                ),
                from_day=first,
                to_day=last,
                days=[day for day in wanted if day in computed],
                days_not_computed=[day for day in wanted if day not in computed],
                gaps={
                    day.operating_day: [render.gap_out(gap) for gap in day.gaps]
                    for day in counted
                    if day.gaps
                },
                limits=list(filters.limits),
                generated_at=render.local(now),
            ),
            unplanned=sum(day.unplanned for day in counted) if whole else None,
            directions=[render.history_out(found) for found in history(trips, filters)],
        )

    # Reading all the lines takes seconds, and the answer only changes with the stored days.
    # One answer is kept: a caller's own limits replace it.
    kept: dict[tuple[object, ...], BusiestResponse] = {}
    computing = Lock()

    @app.get("/v1/busiest")
    def busiest(
        limits: Annotated[
            str | None,
            Query(description="seconds, like -60,60,180; the configured default if left out"),
        ] = None,
    ) -> BusiestResponse:
        try:
            wanted = render.parse_limits(limits, settings.default_limits)
        except RangeError as exc:
            raise HTTPException(422, str(exc)) from None
        last = latest_finished(clock(), compute_after)
        first = last - timedelta(days=BUSIEST_DAYS - 1)
        with computing, connect() as store:
            key = (last, wanted, store.days_version(first, last), timetable_key())
            if key not in kept:
                found = _busiest(store, first, last, wanted)
                kept.clear()
                kept[key] = found
            return kept[key]

    def _busiest(
        store: ApiStore, first: date, last: date, limits: tuple[int, ...]
    ) -> BusiestResponse:
        ranked: list[tuple[int, str, str, str]] = []
        shown = shown_lines()
        for operator, mode, code, ran in store.ran_counts(first, last):
            line = (operator, mode, code)
            if shown(*line) and settings.realtime_for(*line) is not None:
                ranked.append((ran, operator, mode, code))
        ranked.sort(key=lambda line: (-line[0], line[1], line[2], line_order(line[1], line[3])))
        lines: list[BusiestLineOut] = []
        for ran, operator, mode, code in ranked[: settings.busiest_lines]:
            trips = store.day_trips(operator, mode, code, first, last)
            block = BlockOut.model_validate(asdict(departures_block(trips, limits)))
            public_code, town = settings.line_label(operator, code)
            lines.append(
                BusiestLineOut(
                    operator=operator,
                    mode=mode,
                    code=code,
                    public_code=public_code,
                    town=town,
                    trips=ran,
                    departures=block,
                )
            )
        return BusiestResponse(from_day=first, to_day=last, limits=list(limits), lines=lines)

    @app.get("/v1/stops")
    def stops() -> StopsResponse:
        with connect() as store:
            # Any stored day may be among the latest that stop_patterns reads.
            key = (store.days_version(date.min, date.max), timetable_key())
            return kept_stops.get(key, lambda: _stops(store))

    def _stops(store: ApiStore) -> StopsResponse:
        patterns = store.stop_patterns()
        found: dict[tuple[str, str], set[tuple[str, str, str | None]]] = {}
        names: dict[tuple[str, str], str] = {}
        shown = shown_lines()
        for operator, mode, code, pattern in patterns:
            if not shown(operator, mode, code):
                continue
            for stop in pattern.stops:
                key = (operator, stop_key(stop.stop_name))
                name = stop_name(stop.stop_name)
                names[key] = min(names.get(key, name), name)
                found.setdefault(key, set()).add((mode, code, pattern.direction))
        return StopsResponse(
            stops=[
                StopOut(
                    operator=operator,
                    name=names[operator, key],
                    lines=[
                        stop_line(operator, mode, code, direction)
                        for mode, code, direction in sorted(
                            lines,
                            key=lambda line: (
                                line[0],
                                line_order(operator, line[1]),
                                line[2] or "",
                            ),
                        )
                    ],
                )
                for (operator, key), lines in sorted(
                    found.items(), key=lambda item: (item[0][0], names[item[0]])
                )
            ]
        )

    def stop_line(operator: str, mode: str, code: str, direction: str | None) -> StopLine:
        public_code, town = settings.line_label(operator, code)
        return StopLine(
            mode=mode, code=code, public_code=public_code, town=town, direction=direction
        )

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
        refuse(operator, mode, code)
        source = settings.realtime_for(operator, mode, code)
        ignored = settings.ignored(operator)
        days = render.operating_days(since, until)
        try:
            plan = plan_line(settings, plans, operator, mode, code, days)
        except NoTimetableError as exc:
            raise _no_timetable(exc) from None
        except ConflictError as exc:
            # An earlier day's files can be in conflict where today's are not.
            raise HTTPException(404, _refusal(operator, code, exc.conflict)) from None
        if not plan.numbers - ignored:
            # `/v1/lines` lists today's lines; one the range's files lack has no trips there.
            today = now.astimezone(LOCAL).date()
            current = {
                n
                for t in _timetables(plans, settings.timetables_of(operator), today)
                for n in line_planning_numbers(settings, t, operator, mode, code)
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
        public_code, town = settings.line_label(operator, code)
        meta = Meta(
            line=MetaLine(
                operator=operator,
                mode=mode,
                code=code,
                public_code=public_code,
                town=town,
                planning_numbers=sorted(plan.numbers - ignored),
                realtime=source is not None,
                limitations=settings.limitations_for(operator, mode, code),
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


class _Kept[T]:
    """The most recently used answers by key, at most `size` of them."""

    def __init__(self, size: int) -> None:
        self._size = size
        self._answers: OrderedDict[Hashable, T] = OrderedDict()
        # Computing happens outside the lock, so a kept answer is never stuck behind a slow one.
        self._lock = Lock()

    def get(self, key: Hashable, compute: Callable[[], T]) -> T:
        with self._lock:
            if key in self._answers:
                self._answers.move_to_end(key)
                return self._answers[key]
        found = compute()
        with self._lock:
            self._answers[key] = found
            while len(self._answers) > self._size:
                self._answers.popitem(last=False)
        return found


def _check_stops(trips: Iterable[DayTrip], *wanted: str | None) -> None:
    patterns = {id(trip.pattern): trip.pattern for trip in trips}
    if not patterns:
        return
    keys = {stop_key(s.stop_name) for pattern in patterns.values() for s in pattern.stops}
    for stop in wanted:
        if stop is not None and stop_key(stop) not in keys:
            raise HTTPException(404, f"the line has no stop {stop!r} in these days")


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


def _refusal(operator: str, code: str, conflict: Conflict) -> str:
    line = f"line {operator}/{conflict.mode}/{code}"
    if conflict.pattern is not None or conflict.line_code is not None:
        return f"{line} is not served: {conflict}"
    numbers = ", ".join(conflict.planning_numbers)
    return f"{line} is shared by {numbers}: not served until its towns are configured"
