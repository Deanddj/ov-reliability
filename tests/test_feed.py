from datetime import UTC, date, datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from ov_reliability.kv6.parse import Mutation, TripKey
from ov_reliability.stats.feed import feed_gaps
from ov_reliability.stats.gaps import Gap
from ov_reliability.stats.trips import Observations
from ov_reliability.timetables.plan import PlannedStop, PlannedTrip

DAY = date(2026, 11, 9)
T0 = datetime(2026, 11, 9, 8, 0, tzinfo=UTC)
MINIMUM = timedelta(minutes=30)


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def key(journey: int) -> TripKey:
    return TripKey(DAY, "CXX", "U020", journey, 0)


def planned(journey: int, start: int, minutes: int = 20) -> PlannedTrip:
    stops = (
        PlannedStop(1, "A", "Alpha", at(start), at(start)),
        PlannedStop(2, "B", "Beta", at(start + minutes), at(start + minutes)),
    )
    return PlannedTrip("CXX", "U020", "20", "tram", DAY, journey, None, None, stops)


def find(
    trips: list[PlannedTrip],
    sighted: list[tuple[int, int]],
    observations: dict[TripKey, Observations] | None = None,
    until: int = 600,
) -> list[Gap]:
    spans = [(at(a), at(b)) for a, b in sighted]
    return feed_gaps("collector", trips, observations or {}, spans, at(until), MINIMUM)


def gap(start: float, end: float) -> Gap:
    return Gap("collector", None, at(start), at(end), "no_trips_seen")


def test_due_trips_without_any_sighting() -> None:
    trips = [planned(1, 0), planned(2, 30), planned(3, 60)]
    assert find(trips, [(-60, -10), (300, 400)]) == [gap(0, 80)]
    assert find(trips, []) == [gap(0, 80)]


def test_other_trips_of_the_feed_were_seen() -> None:
    assert find([planned(1, 0), planned(2, 30)], [(-60, 400)]) == []


def test_a_gap_ends_at_the_next_sighting() -> None:
    trips = [planned(1, 0), planned(2, 60)]
    assert find(trips, [(-60, 10), (70, 400)]) == [gap(10, 70)]


def test_one_missing_first_trip_is_no_gap() -> None:
    assert find([planned(1, 0)], [(-400, -300), (5, 400)]) == []


def test_cancelled_and_seen_trips_are_not_due() -> None:
    cancel = Mutation(key(1), "CANCEL", None, None, at(-30), at(-30))
    observed = {
        key(1): Observations(mutations=(cancel,)),
        key(2): Observations(seen=(at(100), at(120))),
    }
    assert find([planned(1, 0, 60), planned(2, 100, 60)], [(100, 120)], observed) == []


def test_not_loaded_yet_is_no_gap() -> None:
    assert find([planned(1, 0, 60)], [(-60, -10)], until=20) == []
    assert find([planned(1, 0, 60)], [(-60, -10)], until=40) == [gap(0, 40)]


@given(
    st.lists(st.tuples(st.integers(0, 500), st.integers(1, 90)), max_size=8),
    st.lists(st.tuples(st.integers(-50, 550), st.integers(0, 200)), max_size=8),
    # What was seen is never later than how far the data is loaded.
    st.integers(750, 900),
)
def test_a_gap_is_long_enough_and_never_overlaps_a_sighting(
    trips: list[tuple[int, int]], spans: list[tuple[int, int]], until: int
) -> None:
    sighted = [(start, start + length) for start, length in spans]
    found = find([planned(i, *trip) for i, trip in enumerate(trips)], sighted, until=until)
    for item in found:
        assert item.end - item.start >= MINIMUM
        assert item.end <= at(until)
        assert all(item.end <= at(a) or item.start >= at(b) for a, b in sighted)
