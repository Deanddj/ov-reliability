"""Counts and delays over the stored trips of many days."""

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from itertools import pairwise

from ov_reliability.stats.day import DayTrip, Pattern
from ov_reliability.stats.stops import merge_order, stop_name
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
class DirectionHistory:
    direction: str | None
    trips: TripStatusCounts
    departures: Block
    arrivals: ArrivalBlock | None
    stops: tuple[StopBlock, ...]


def history(trips: Sequence[DayTrip], filters: Filters) -> list[DirectionHistory]:
    """One block per direction that has a counted trip."""
    # Trips share their pattern objects, and hashing a whole pattern per trip is slow.
    routes: dict[int, _Route | None] = {}
    counted: dict[str | None, list[tuple[DayTrip, _Route]]] = {}
    for trip in trips:
        pattern = trip.pattern
        if id(pattern) not in routes:
            routes[id(pattern)] = _route(pattern, filters)
        route = routes[id(pattern)]
        if route is not None and _is_counted(trip, route, filters):
            counted.setdefault(pattern.direction, []).append((trip, route))
    order = sorted(counted, key=lambda direction: (direction is None, direction or ""))
    return [_direction(direction, counted[direction], filters) for direction in order]


def departures_block(trips: Sequence[DayTrip], limits: Sequence[int]) -> Block:
    """The departures at all stops of all trips, whatever their direction."""
    tally = _Tally()
    for trip in trips:
        tally.add_departures(trip)
    return tally.block(limits)


@dataclass(frozen=True)
class _Route:
    """Where a pattern's stops are."""

    visits: dict[str, int]  # a stop's first position
    board: int | None
    alight: int | None


def _route(pattern: Pattern, filters: Filters) -> _Route | None:
    """None when the pattern doesn't pass the wanted stops in order."""
    if filters.direction is not None and pattern.direction != filters.direction:
        return None
    names = [stop_name(stop.stop_name) for stop in pattern.stops]
    visits: dict[str, int] = {}
    for i, name in enumerate(names):
        visits.setdefault(name, i)
    board = alight = None
    if filters.from_stop is not None:
        # Nobody boards at the end.
        board = visits.get(filters.from_stop)
        if board is None or board == len(names) - 1:
            return None
        if filters.to_stop is not None:
            later = (i for i in range(board + 1, len(names)) if names[i] == filters.to_stop)
            alight = next(later, None)
            if alight is None:
                return None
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


def _direction(
    direction: str | None, counted: list[tuple[DayTrip, _Route]], filters: Filters
) -> DirectionHistory:
    departures = _Tally()
    arrivals = _Tally()
    from_departure = 0
    stops: dict[str, _Tally] = {}
    for trip, route in counted:
        count = len(trip.pattern.stops)
        delays = trip.departure_delays or (None,) * count
        skipped = trip.skipped or ()
        if route.board is None:
            departures.add_departures(trip)
        else:
            departures.add(delays[route.board], route.board in skipped)
        for name, i in route.visits.items():
            if name not in stops:
                stops[name] = _Tally()
            stops[name].add(delays[i], i in skipped)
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
    return DirectionHistory(
        direction=direction,
        trips=TripStatusCounts(
            len(statuses),
            statuses.count("ran"),
            statuses.count("cancelled"),
            statuses.count("missing"),
            statuses.count("unknown"),
        ),
        departures=departures.block(filters.limits),
        arrivals=ArrivalBlock(**vars(arrivals.block(filters.limits)), from_departure=from_departure)
        if filters.to_stop is not None
        else None,
        stops=tuple(
            StopBlock(name, stops[name].block(filters.limits))
            for name in merge_order({tuple(route.visits) for _, route in counted})
        ),
    )
