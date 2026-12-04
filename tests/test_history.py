from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ov_reliability.stats.day import DayTrip, Pattern, PatternStop
from ov_reliability.stats.history import Block, DirectionHistory, Filters, history
from ov_reliability.timetables.netex import LOCAL

FRIDAY = date(2026, 10, 9)


def pattern(stops: str = "ABC", direction: str | None = "outbound") -> Pattern:
    return Pattern(
        direction,
        None,
        tuple(PatternStop(i + 1, name, name, 120 * i, 120 * i) for i, name in enumerate(stops)),
    )


def trip(
    departures: Sequence[int | None] | None = (0, 0, 0),
    stops: str = "ABC",
    at: datetime = datetime(2026, 10, 9, 12, 0, tzinfo=LOCAL),
    day: date = FRIDAY,
    **changes: Any,
) -> DayTrip:
    delays = None if departures is None else tuple(departures)
    # As the database gives it: in UTC.
    row = DayTrip(day, "3", 1, pattern(stops), at.astimezone(UTC), "ran", delays, None, None)
    return replace(row, **changes)


def only(trips: list[DayTrip], **filters: Any) -> DirectionHistory:
    (found,) = history(trips, Filters(**filters))
    return found


def test_bands_hold_their_limit_nearer_to_zero() -> None:
    delays = [-61, -60, 0, 60, 61]
    found = only([trip([d, None, None]) for d in delays], limits=(-60, 60))
    assert found.departures.counts == (1, 3, 1)
    zero = only([trip([d, None, None]) for d in (-1, 0, 1)], limits=(0,))
    assert zero.departures.counts == (1, 2)


def test_a_block_counts_every_position_once() -> None:
    trips = [
        trip((5, None, -86465)),
        trip(None, status="cancelled", skipped=(0, 1, 2)),
        trip(None, status="missing"),
        trip((None, 30, None), skipped=(0,)),
    ]
    found = only(trips)
    assert found.departures == Block(12, 3, 5, 4, -86465, 5, 30, (3,))
    assert vars(found.trips) == {
        "total": 4,
        "ran": 2,
        "cancelled": 1,
        "missing": 1,
        "unknown": 0,
    }
    assert found.arrivals is None
    assert [(s.name, s.departures.total) for s in found.stops] == [("A", 4), ("B", 4), ("C", 4)]


def test_the_weekday_is_that_of_the_operating_day() -> None:
    night = trip(at=datetime(2026, 10, 10, 0, 30, tzinfo=LOCAL))
    assert only([night], weekdays=frozenset({4})).trips.total == 1
    assert history([night], Filters(weekdays=frozenset({5}))) == []


def test_between_can_pass_midnight() -> None:
    night = trip(at=datetime(2026, 10, 10, 0, 30, tzinfo=LOCAL))
    noon = trip()
    late = (time(23), time(1))
    assert only([night, noon], between=late).trips.total == 1
    assert only([noon, night], between=(time(12), time(13))).trips.total == 1
    # The end is not part of it.
    assert history([noon], Filters(between=(time(11), time(12)))) == []


def test_between_is_local_time_across_the_clock_change() -> None:
    before = trip(at=datetime(2026, 10, 24, 8, 0, tzinfo=LOCAL))
    after = trip(at=datetime(2026, 10, 26, 8, 0, tzinfo=LOCAL))
    assert before.start.hour != after.start.hour
    assert only([before, after], between=(time(8), time(8, 1))).trips.total == 2


def test_between_applies_at_the_boarding_stop() -> None:
    assert only([trip()], from_stop="B", between=(time(12, 2), time(12, 3))).trips.total == 1
    assert history([trip()], Filters(from_stop="B", between=(time(12), time(12, 1)))) == []


def test_from_and_to() -> None:
    found = only([trip((10, 20, 30), arrival_delays=(None, None, 30))], from_stop="A", to_stop="C")
    assert (found.departures.p50, found.departures.total) == (10, 1)
    assert found.arrivals is not None
    assert (found.arrivals.p50, found.arrivals.total, found.arrivals.from_departure) == (30, 1, 0)
    assert [s.name for s in found.stops] == ["A", "B", "C"]
    assert history([trip()], Filters(from_stop="C", to_stop="A")) == []
    # Nobody boards at the end of the trip.
    assert history([trip()], Filters(from_stop="C")) == []


def test_a_departure_stands_in_for_an_arrival_except_at_the_last_stop() -> None:
    middle = only([trip((1, 20, None))], from_stop="A", to_stop="B").arrivals
    assert middle is not None
    assert (middle.known, middle.p50, middle.from_departure) == (1, 20, 1)
    last = only([trip((1, 20, 30))], from_stop="A", to_stop="C").arrivals
    assert last is not None
    assert (last.known, last.unknown, last.from_departure) == (0, 1, 0)
    skipped = only([trip((1, None, 3), skipped=(1,))], from_stop="A", to_stop="B").arrivals
    assert skipped is not None
    assert (skipped.skipped, skipped.from_departure) == (1, 0)


def test_a_loop_is_ridden_from_the_first_visit_to_the_next() -> None:
    loop = trip((1, 2, 3, 4), "ABCA", arrival_delays=(None, None, None, 4))
    found = only([loop], from_stop="A", to_stop="A")
    assert found.departures.p50 == 1
    assert found.arrivals is not None and found.arrivals.p50 == 4
    assert [(s.name, s.departures.p50) for s in found.stops] == [
        ("A", 1),
        ("B", 2),
        ("C", 3),
        ("A", 4),
    ]


def test_a_stop_passed_twice_is_boarded_the_last_time_before_the_destination() -> None:
    twice = trip((1, 2, 3, 4, 5), "ABACD", arrival_delays=(1, 2, 3, 4, 5))
    short = trip((7, 8, 9), "ACD", arrival_delays=(7, 8, 9))
    found = only([twice], from_stop="A", to_stop="D")
    assert (found.departures.p50, found.departures.total) == (3, 1)
    assert only([twice], from_stop="A").departures.p50 == 1
    # A shorter trip counts at the visit its own route matches.
    both = only([twice, short])
    assert [(s.name, s.departures.total) for s in both.stops] == [
        ("A", 1),
        ("B", 1),
        ("A", 2),
        ("C", 2),
        ("D", 2),
    ]


def test_platforms_in_a_row_are_one_stop() -> None:
    shape = pattern("ABCD")
    named = replace(
        shape,
        stops=(
            shape.stops[0],
            replace(shape.stops[1], stop_name="CS (C1)"),
            replace(shape.stops[2], stop_name="CS (C4)"),
            shape.stops[3],
        ),
    )
    ridden = trip((1, 20, 30, 4), pattern=named, arrival_delays=(1, 21, 31, 5))
    found = only([ridden])
    assert [(s.name, s.departures.p50) for s in found.stops] == [("A", 1), ("CS", 30), ("D", 4)]
    assert found.departures.total == 4
    assert only([ridden], from_stop="CS").departures.p50 == 30
    arrived = only([ridden], from_stop="A", to_stop="CS")
    assert arrived.arrivals is not None and arrived.arrivals.p50 == 21


def test_spellings_of_a_stop_are_one_stop() -> None:
    one, two = pattern("ABC"), pattern("ABC")
    named = [
        replace(p, stops=(replace(p.stops[0], stop_name=name), *p.stops[1:]))
        for p, name in ((one, "Lansingh Zuid"), (two, "Lansingh-Zuid"))
    ]
    found = only([trip(pattern=p) for p in named], from_stop="lansingh zuid")
    assert (found.stops[0].name, found.stops[0].departures.total) == ("Lansingh Zuid", 2)


def test_directions_are_apart_and_platforms_together() -> None:
    back = trip(pattern=pattern("CBA", "inbound"))
    lost = trip(pattern=pattern("AB", None), departures=(0, 0))
    found = history([lost, trip(), back], Filters())
    assert [d.direction for d in found] == ["inbound", "outbound", None]
    assert [d.direction for d in history([back, trip()], Filters(direction="inbound"))] == [
        "inbound"
    ]
    one, two = pattern("ABC"), pattern("ABC")
    named = [
        replace(p, stops=(replace(p.stops[0], stop_name=name), *p.stops[1:]))
        for p, name in ((one, "CS spoor 1"), (two, "CS spoor 2"))
    ]
    merged = only([trip(pattern=p) for p in named])
    assert [(s.name, s.departures.total) for s in merged.stops] == [("CS", 2), ("B", 2), ("C", 2)]


def test_days_split_the_direction() -> None:
    next_day = trip(
        (90, 0, 0), at=datetime(2026, 10, 10, 12, 0, tzinfo=LOCAL), day=FRIDAY + timedelta(days=1)
    )
    found = only([next_day, trip((10, 0, 0)), trip((20, 0, 0))], from_stop="A", limits=(60,))
    assert [d.day for d in found.days] == [FRIDAY, FRIDAY + timedelta(days=1)]
    friday, saturday = found.days
    assert (friday.trips.total, friday.departures.known) == (2, 2)
    assert (friday.departures.p50, friday.departures.p90) == (10, 20)
    assert friday.departures.counts == (2, 0)
    assert (saturday.trips.total, saturday.departures.known) == (1, 1)
    assert (saturday.departures.p50, saturday.departures.counts) == (90, (0, 1))
    assert friday.arrivals is None and saturday.arrivals is None


delays = st.none() | st.integers(-90000, 5000)
shapes = {name: pattern(name) for name in ("ABC", "BC", "ABCA", "CBA")}


@st.composite
def day_trip(draw: st.DrawFn) -> DayTrip:
    shape = shapes[draw(st.sampled_from(sorted(shapes)))]
    size = len(shape.stops)
    day = date(2026, 10, draw(st.integers(5, 18)))
    skipped = tuple(sorted(draw(st.sets(st.integers(0, size - 1)))))
    values = [None if i in skipped else draw(delays) for i in range(size)]
    return DayTrip(
        day,
        "3",
        draw(st.integers(1, 99)),
        shape,
        datetime(day.year, day.month, day.day, draw(st.integers(0, 23)), tzinfo=LOCAL),
        draw(st.sampled_from(["ran", "cancelled", "missing", "unknown"])),
        tuple(values) if any(v is not None for v in values) else None,
        tuple(draw(delays) for _ in range(size)),
        skipped or None,
    )


def _assert_splits(whole: Block, parts: Sequence[Block]) -> None:
    for name in ("total", "known", "unknown", "skipped"):
        assert sum(getattr(part, name) for part in parts) == getattr(whole, name)
    assert tuple(map(sum, zip(*(part.counts for part in parts), strict=True))) == whole.counts


@pytest.mark.parametrize("stops", [{}, {"from_stop": "A"}, {"from_stop": "A", "to_stop": "C"}])
@given(
    trips=st.lists(day_trip(), max_size=12),
    limits=st.lists(st.integers(-600, 600), unique=True, max_size=5).map(sorted),
)
def test_what_must_always_hold(
    stops: dict[str, Any], trips: list[DayTrip], limits: list[int]
) -> None:
    found = history(trips, Filters(limits=tuple(limits), **stops))
    for direction in found:
        blocks = [direction.departures, *(s.departures for s in direction.stops)]
        if direction.arrivals is not None:
            blocks.append(direction.arrivals)
        for block in blocks:
            assert len(block.counts) == len(limits) + 1
            assert sum(block.counts) == block.known
            assert block.known + block.unknown + block.skipped == block.total
        days = [d.day for d in direction.days]
        assert days == sorted(set(days))
        for name in ("total", "ran", "cancelled", "missing", "unknown"):
            summed = sum(getattr(d.trips, name) for d in direction.days)
            assert summed == getattr(direction.trips, name)
        _assert_splits(direction.departures, [d.departures for d in direction.days])
        if direction.arrivals is None:
            assert all(d.arrivals is None for d in direction.days)
        else:
            parts = [d.arrivals for d in direction.days if d.arrivals is not None]
            assert len(parts) == len(days)
            _assert_splits(direction.arrivals, parts)
            assert sum(p.from_departure for p in parts) == direction.arrivals.from_departure
    by_day = [
        part.trips.total
        for day in range(7)
        for part in history(trips, Filters(weekdays=frozenset({day}), **stops))
    ]
    assert sum(by_day) == sum(direction.trips.total for direction in found)
