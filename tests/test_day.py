from datetime import date, datetime, timedelta

from hypothesis import given
from test_trips import (
    DAY,
    at,
    build,
    event,
    key,
    mutation,
    observed,
    planned_trip,
    scenarios,
)

from ov_reliability.kv6.parse import TripKey
from ov_reliability.stats.day import Pattern, PatternStop, day_trips
from ov_reliability.stats.gaps import Gap
from ov_reliability.stats.trips import Observations
from ov_reliability.timetables.plan import PlannedTrip


def test_a_trip_that_ran() -> None:
    plan = planned_trip()
    seen = observed(event("A", "DEPARTURE", 0, 5), event("B", "ARRIVAL", 2, 10))
    (row,), unplanned = day_trips([plan], build({key(): seen}, [plan]), DAY)
    assert unplanned == 0
    assert row.pattern == Pattern(
        "outbound",
        "Zoetermeer",
        (
            PatternStop(1, "A", "Stop A", 0, 0),
            PatternStop(2, "B", "Stop B", 120, 150),
            PatternStop(3, "C", "Stop C", 240, 240),
        ),
    )
    assert (row.operating_day, row.planning_number, row.journey_number) == (DAY, "3", 1)
    assert (row.start, row.status) == (plan.start, "ran")
    assert row.departure_delays == (5, None, None)
    assert row.arrival_delays == (None, 10, None)
    assert row.skipped is None


def test_a_cancelled_trip() -> None:
    seen = observed(mutations=[mutation("CANCEL", -30)])
    (row,), _ = day_trips([planned_trip()], build({key(): seen}), DAY)
    assert row.status == "cancelled"
    assert (row.departure_delays, row.arrival_delays) == (None, None)
    assert row.skipped == (0, 1, 2)


def test_other_days_are_left_out_and_unplanned_trips_are_counted() -> None:
    plan = planned_trip()
    extra = observed(event("A", "DEPARTURE", 5, journey=9))
    trips = build({key(9): extra}, [plan])
    rows, unplanned = day_trips([plan], trips, DAY)
    assert [row.journey_number for row in rows] == [1]
    assert unplanned == 1
    assert day_trips([plan], trips, DAY + timedelta(days=1)) == ([], 0)


def test_a_reinforcement_trip_is_counted_as_unplanned() -> None:
    plan = planned_trip()
    extra = observed(event("A", "DEPARTURE", 1))
    rows, unplanned = day_trips([plan], build({key(1, reinforcement=26): extra}, [plan]), DAY)
    assert [(row.journey_number, row.status) for row in rows] == [(1, "missing")]
    assert unplanned == 1


def test_equal_patterns_have_equal_content() -> None:
    (one, two, other), _ = day_trips(
        plans := [planned_trip(1), planned_trip(2, 30), planned_trip(3, 60, ("A", "C"))],
        build({}, plans),
        DAY,
    )
    assert one.pattern.content == two.pattern.content != other.pattern.content


@given(scenarios())
def test_the_row_gives_back_what_was_built(
    scenario: tuple[
        list[PlannedTrip], dict[TripKey, Observations], list[Gap], datetime | None, datetime
    ],
) -> None:
    plans, observations, gaps, data_until, now = scenario
    trips = build(observations, plans, gaps, data_until, now, at(-600), at(600))
    rows, unplanned = day_trips(plans, trips, DAY)
    found = {row.journey_number: row for row in rows}
    wanted = [trip for trip in trips if trip.planned]
    assert len(rows) == len(found) == len(wanted)
    assert unplanned == len(trips) - len(wanted)
    for trip in wanted:
        row = found[trip.journey_number]
        stops = row.pattern.stops
        assert row.status == trip.status
        planned = [d for d in trip.departures if d.sequence is not None]
        assert len(planned) == len(stops)
        for i, (stop, departure) in enumerate(zip(stops, planned, strict=True)):
            assert (stop.sequence, stop.stop_code) == (departure.sequence, departure.stop_code)
            delays = row.departure_delays or (None,) * len(stops)
            arrivals = row.arrival_delays or (None,) * len(stops)
            assert delays[i] == departure.delay_seconds
            assert arrivals[i] == departure.arrival_delay_seconds
            assert (i in (row.skipped or ())) == departure.cancelled
            seconds = stop.arrival_s if i == len(stops) - 1 else stop.departure_s
            assert row.start + timedelta(seconds=seconds) == departure.planned


def test_the_day_is_the_operating_day() -> None:
    rows, _ = day_trips([planned_trip()], build({}), date(2026, 10, 8))
    assert len(rows) == 1
