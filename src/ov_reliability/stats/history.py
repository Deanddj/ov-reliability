"""Counts and delays over the stored trips of many days."""

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from itertools import pairwise

from ov_reliability.stats.day import DayTrip, Pattern
from ov_reliability.stats.stops import Visit, merge_order, number_visits, stop_key, stop_name
from ov_reliability.stats.summary import nearest_rank
from ov_reliability.timetables.netex import LOCAL


@dataclass(frozen=True)
class Filters:
    weekdays: frozenset[int] | None = None  # Monday is 0; of the operating day
    between: tuple[time, time] | None = None  # local; an end before the start passes midnight
    direction: str | None = None
    from_stop: str | None = None
    to_stop: str | None = None
    limits: tuple[int, ...] = ()


@dataclass(frozen=True)
class Block:
    total: int
    known: int
    unknown: int
    skipped: int
    p10: int | None
    p50: int | None
    p90: int | None
    counts: tuple[int, ...]  # one more than there are limits


@dataclass(frozen=True)
class ArrivalBlock(Block):
    from_departure: int


@dataclass(frozen=True)
class TripStatusCounts:
    total: int
    ran: int
    cancelled: int
    missing: int
    unknown: int


@dataclass(frozen=True)
class StopBlock:
    name: str
    departures: Block


@dataclass(frozen=True)
class DayBlock:
    """The direction's trips, departures and arrivals of one operating day."""

    day: date
    trips: TripStatusCounts
    departures: Block
    arrivals: ArrivalBlock | None


@dataclass(frozen=True)
class DirectionHistory:
    direction: str | None
    trips: TripStatusCounts
    departures: Block
    arrivals: ArrivalBlock | None
    stops: tuple[StopBlock, ...]
    days: tuple[DayBlock, ...]


def history(trips: Sequence[DayTrip], filters: Filters) -> list[DirectionHistory]:
    """One block per direction that has a counted trip."""
    # Trips share their pattern objects, and hashing a whole pattern per trip is slow.
    patterns = {id(trip.pattern): trip.pattern for trip in trips}
    calls = {key: _calls(pattern) for key, pattern in patterns.items()}
    longest: dict[str | None, tuple[str, ...]] = {}
    for key, pattern in patterns.items():
        run = tuple(call.key for call in calls[key])
        best = longest.get(pattern.direction, ())
        longest[pattern.direction] = min(best, run, key=lambda each: (-len(each), each))
    routes = {
        key: _route(pattern, calls[key], longest[pattern.direction], filters)
        for key, pattern in patterns.items()
    }
    counted: dict[str | None, list[tuple[DayTrip, _Route]]] = {}
    for trip in trips:
        route = routes[id(trip.pattern)]
        if route is not None and _is_counted(trip, route, filters):
            counted.setdefault(trip.pattern.direction, []).append((trip, route))
    order = sorted(counted, key=lambda direction: (direction is None, direction or ""))
    return [_direction(direction, counted[direction], filters) for direction in order]


def departures_block(trips: Sequence[DayTrip], limits: Sequence[int]) -> Block:
    """The departures at all stops of all trips, whatever their direction."""
    tally = _Tally()
    for trip in trips:
        tally.add_departures(trip)
    return tally.block(limits)


@dataclass(frozen=True)
class _Call:
    """A stop of a pattern. Platforms of one stop in a row are one call."""

    key: str
    name: str
    arrival: int  # position of its first platform
    departure: int  # position of its last platform


@dataclass(frozen=True)
class _Route:
    """Where a pattern's stops are."""

    visits: dict[Visit, _Call]
    board: int | None
    alight: int | None


def _calls(pattern: Pattern) -> list[_Call]:
    calls: list[_Call] = []
    for i, stop in enumerate(pattern.stops):
        key = stop_key(stop.stop_name)
        if calls and calls[-1].key == key:
            calls[-1] = replace(calls[-1], departure=i)
        else:
            calls.append(_Call(key, stop_name(stop.stop_name), i, i))
    return calls


def _route(
    pattern: Pattern, calls: Sequence[_Call], longest: Sequence[str], filters: Filters
) -> _Route | None:
    """None when the pattern doesn't pass the wanted stops in order."""
    if filters.direction is not None and pattern.direction != filters.direction:
        return None
    keys = [call.key for call in calls]
    board = alight = None
    if filters.from_stop is not None:
        wanted = stop_key(filters.from_stop)
        # Nobody boards at the end.
        first = next((i for i, key in enumerate(keys[:-1]) if key == wanted), None)
        if first is None:
            return None
        last = first
        if filters.to_stop is not None:
            target = stop_key(filters.to_stop)
            end = next((i for i in range(first + 1, len(keys)) if keys[i] == target), None)
            if end is None:
                return None
            # A vehicle that comes back to the stop is boarded there the last time.
            last = max(i for i in range(end) if keys[i] == wanted)
            alight = calls[end].arrival
        board = calls[last].departure
    visits = dict(zip(number_visits(keys, longest), calls, strict=True))
    return _Route(visits, board, alight)


def _is_counted(trip: DayTrip, route: _Route, filters: Filters) -> bool:
    if filters.weekdays is not None and trip.operating_day.weekday() not in filters.weekdays:
        return False
    if filters.between is None:
        return True
    start, end = filters.between
    at = _planned(trip, route.board).astimezone(LOCAL).time()
    return start <= at < end if start < end else at >= start or at < end


def _planned(trip: DayTrip, board: int | None) -> datetime:
    if board is None:
        return trip.start
    return trip.start + timedelta(seconds=trip.pattern.stops[board].departure_s)


@dataclass
class _Tally:
    delays: list[int] = field(default_factory=list)
    unknown: int = 0
    skipped: int = 0

    def add(self, delay: int | None, skipped: bool) -> None:
        if skipped:
            self.skipped += 1
        elif delay is None:
            self.unknown += 1
        else:
            self.delays.append(delay)

    def add_departures(self, trip: DayTrip) -> None:
        delays = trip.departure_delays or (None,) * len(trip.pattern.stops)
        skipped = trip.skipped or ()
        for i, delay in enumerate(delays):
            self.add(delay, i in skipped)

    def block(self, limits: Sequence[int]) -> Block:
        values = sorted(self.delays)
        # A limit belongs to the band nearer to zero: 60 is not more than 60, nor -60 earlier.
        edges = [bisect_right(values, n) if n > 0 else bisect_left(values, n) for n in limits]
        bounds = [0, *edges, len(values)]
        return Block(
            total=len(values) + self.unknown + self.skipped,
            known=len(values),
            unknown=self.unknown,
            skipped=self.skipped,
            p10=nearest_rank(values, 10),
            p50=nearest_rank(values, 50),
            p90=nearest_rank(values, 90),
            counts=tuple(b - a for a, b in pairwise(bounds)),
        )


def _measure(
    counted: list[tuple[DayTrip, _Route]], filters: Filters
) -> tuple[TripStatusCounts, Block, ArrivalBlock | None]:
    """The counts and delays of these trips, between the wanted stops."""
    departures = _Tally()
    arrivals = _Tally()
    from_departure = 0
    for trip, route in counted:
        count = len(trip.pattern.stops)
        delays = trip.departure_delays or (None,) * count
        skipped = trip.skipped or ()
        if route.board is None:
            departures.add_departures(trip)
        else:
            departures.add(delays[route.board], route.board in skipped)
        if route.alight is not None:
            i = route.alight
            arrival = trip.arrival_delays[i] if trip.arrival_delays else None
            # A vehicle that drives past reports no arrival; leaving it out would hide the early
            # ones. The last stop has no departure (decision 116).
            if arrival is None and i < count - 1 and i not in skipped and delays[i] is not None:
                arrival = delays[i]
                from_departure += 1
            arrivals.add(arrival, i in skipped)
    statuses = [trip.status for trip, _ in counted]
    return (
        TripStatusCounts(
            len(statuses),
            statuses.count("ran"),
            statuses.count("cancelled"),
            statuses.count("missing"),
            statuses.count("unknown"),
        ),
        departures.block(filters.limits),
        ArrivalBlock(**vars(arrivals.block(filters.limits)), from_departure=from_departure)
        if filters.to_stop is not None
        else None,
    )


def _direction(
    direction: str | None, counted: list[tuple[DayTrip, _Route]], filters: Filters
) -> DirectionHistory:
    stops: dict[Visit, _Tally] = {}
    names: dict[str, str] = {}
    by_day: dict[date, list[tuple[DayTrip, _Route]]] = {}
    for trip, route in counted:
        by_day.setdefault(trip.operating_day, []).append((trip, route))
        delays = trip.departure_delays or (None,) * len(trip.pattern.stops)
        skipped = trip.skipped or ()
        for visit, call in route.visits.items():
            stops.setdefault(visit, _Tally()).add(delays[call.departure], call.departure in skipped)
            names[call.key] = min(names.get(call.key, call.name), call.name)
    trips, departures, arrivals = _measure(counted, filters)
    return DirectionHistory(
        direction=direction,
        trips=trips,
        departures=departures,
        arrivals=arrivals,
        stops=tuple(
            StopBlock(names[visit[0]], stops[visit].block(filters.limits))
            for visit in merge_order({tuple(route.visits) for _, route in counted})
        ),
        days=tuple(DayBlock(day, *_measure(by_day[day], filters)) for day in sorted(by_day)),
    )
