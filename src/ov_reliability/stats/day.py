"""The compact form in which a finished day's trips are kept: a pattern, and delays by position."""

import hashlib
import json
from collections.abc import Iterable
from dataclasses import astuple, dataclass
from datetime import date, datetime
from functools import cached_property

from ov_reliability.stats.trips import Status, Trip
from ov_reliability.timetables.plan import PlannedTrip


@dataclass(frozen=True)
class PatternStop:
    sequence: int
    stop_code: str
    stop_name: str
    arrival_s: int  # seconds since the trip's start
    departure_s: int


@dataclass(frozen=True)
class Pattern:
    direction: str | None
    destination: str | None
    stops: tuple[PatternStop, ...]

    @cached_property
    def content(self) -> str:
        """The same for equal patterns, so each is stored once."""
        return hashlib.sha256(json.dumps(astuple(self)).encode()).hexdigest()


@dataclass(frozen=True)
class DayTrip:
    operating_day: date
    planning_number: str
    journey_number: int
    pattern: Pattern
    start: datetime
    status: Status
    # By position in the pattern; None when no delay is known at any stop.
    departure_delays: tuple[int | None, ...] | None
    arrival_delays: tuple[int | None, ...] | None
    # The positions that were cancelled; None when there are none.
    skipped: tuple[int, ...] | None


def day_trips(
    planned: Iterable[PlannedTrip], trips: Iterable[Trip], day: date
) -> tuple[list[DayTrip], int]:
    """The planned trips of an operating day, and how many unplanned ones it had.

    `trips` must come from a range that holds every departure of the day.
    """
    plans = {
        (plan.planning_number, plan.journey_number): plan
        for plan in planned
        if plan.operating_day == day
    }
    rows: list[DayTrip] = []
    unplanned = 0
    for trip in trips:
        if trip.operating_day != day:
            continue
        if not trip.planned:
            unplanned += 1
            continue
        plan = plans[(trip.planning_number, trip.journey_number)]
        pattern = _pattern(plan)
        # Stops outside the pattern (a diversion) have no position and no planned time.
        stops = [departure for departure in trip.departures if departure.sequence is not None]
        if [d.sequence for d in stops] != [stop.sequence for stop in pattern.stops]:
            raise ValueError(f"{plan.planning_number}/{plan.journey_number} on {day} lacks stops")
        rows.append(
            DayTrip(
                day,
                trip.planning_number,
                trip.journey_number,
                pattern,
                plan.start,
                trip.status,
                _known([d.delay_seconds for d in stops]),
                _known([d.arrival_delay_seconds for d in stops]),
                tuple(i for i, d in enumerate(stops) if d.cancelled) or None,
            )
        )
    return rows, unplanned


def _pattern(plan: PlannedTrip) -> Pattern:
    return Pattern(
        plan.direction,
        plan.destination,
        tuple(
            PatternStop(
                stop.sequence,
                stop.stop_code,
                stop.stop_name,
                int((stop.arrival - plan.start).total_seconds()),
                int((stop.departure - plan.start).total_seconds()),
            )
            for stop in plan.stops
        ),
    )


def _known(delays: list[int | None]) -> tuple[int | None, ...] | None:
    return None if all(delay is None for delay in delays) else tuple(delays)
