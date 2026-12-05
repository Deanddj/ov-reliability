from collections.abc import Collection
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from netexfile import NAME, SMALL, index_line, write_netex
from test_api import FakeStore, api_settings, client, get, key, local

from ov_reliability.api.timetables import PlanCache
from ov_reliability.collector.records import Marker
from ov_reliability.days.job import compute_day, pending
from ov_reliability.days.store import LineDay
from ov_reliability.kv6.parse import Mutation, StopEvent
from ov_reliability.stats.trips import Observations
from ov_reliability.timetables.netex import TimetableFile
from ov_reliability.timetables.plan import NoTimetableError

DAY = date(2026, 10, 7)
NEXT = date(2026, 10, 8)
# Thursday 8 October, 09:30 in Den Haag.
NOW = local(8, 9, 30)
STARTED = Marker(local(6, 0, 0), "started", {"topics": ["/RIG/"]})


@pytest.fixture
def timetables(tmp_path: Path) -> Path:
    write_netex(tmp_path)
    (tmp_path / "index.jsonl").write_text(index_line(f"htm/{NAME}"))
    return tmp_path


def loaded_store(**changes: Any) -> FakeStore:
    ran = StopEvent(key(3001), "1001", 0, "DEPARTURE", local(7, 6, 1), 60, local(7, 6, 1))
    off = Mutation(key(3002), "CANCEL", None, None, local(7, 5, 0), local(7, 5, 0))
    extra = StopEvent(key(99), "1001", 0, "DEPARTURE", local(7, 12, 0), 0, local(7, 12, 0))
    fields: dict[str, Any] = {
        "observed": {
            key(3001): Observations((ran,), (), (ran.event_at, ran.event_at)),
            key(3002): Observations((), (off,), None),
            key(99): Observations((extra,), (), (extra.event_at, extra.event_at)),
        },
        "recorder_markers": [STARTED],
        "loaded_until": {"collector": NOW},
    }
    return FakeStore(**(fields | changes))


def compute(timetables: Path, store: FakeStore, **changes: Any) -> dict[str, LineDay]:
    lines = compute_day(api_settings(**changes), "htm", DAY, store, PlanCache(timetables), NOW)
    return {line.code: line for line in lines}


# The feed freezes at 23:45: only with the next day's trips is the hole long enough to be a gap.
FROZEN = [(local(6, 0, 0), local(7, 23, 45))]


@pytest.mark.parametrize("spans", [[(local(6, 0, 0), NOW)], FROZEN])
def test_a_day_equals_its_trips(timetables: Path, spans: list[tuple[datetime, datetime]]) -> None:
    store = loaded_store(spans=spans)
    found = compute(timetables, store)
    assert set(found) == {"3", "4"}
    test_client = client(timetables, store, now=NOW)
    for code, line in found.items():
        body = get(
            test_client,
            f"/v1/lines/htm/tram/{code}/trips",
            **{"from": "2026-10-07T00:00:00+02:00", "to": "2026-10-09T00:00:00+02:00"},
        )
        of_day = [t for t in body["trips"] if t["operating_day"] == "2026-10-07"]
        wanted = {t["journey_number"]: t for t in of_day if t["planned"]}
        assert line.unplanned == len(of_day) - len(wanted)
        assert {trip.journey_number for trip in line.trips} == set(wanted)
        for trip in line.trips:
            other = wanted[trip.journey_number]
            assert trip.status == other["status"]
            delays = trip.departure_delays or (None,) * len(trip.pattern.stops)
            assert list(delays) == [d["delay_seconds"] for d in other["departures"]]
            cancelled = [d["cancelled"] for d in other["departures"]]
            assert [i in (trip.skipped or ()) for i in range(len(cancelled))] == cancelled
    statuses = {t.journey_number: t.status for t in found["3"].trips}
    assert statuses[3001] == "ran" and statuses[3002] == "cancelled"
    assert found["3"].unplanned == 1
    assert found["3"].realtime
    assert found["3"].timetable_files == (NAME,)


def test_a_feed_frozen_past_the_day_makes_its_last_trip_unknown(timetables: Path) -> None:
    store = loaded_store(spans=FROZEN)
    del store.observed[key(3002)]
    found = compute(timetables, store)
    statuses = {t.journey_number: t.status for t in found["3"].trips}
    assert statuses[3002] == "unknown"
    test_client = client(timetables, store, now=NOW)
    body = get(
        test_client,
        "/v1/lines/htm/tram/3/trips",
        **{"from": "2026-10-07T00:00:00+02:00", "to": "2026-10-09T00:00:00+02:00"},
    )
    of_day = [t for t in body["trips"] if t["operating_day"] == "2026-10-07" and t["planned"]]
    assert statuses == {t["journey_number"]: t["status"] for t in of_day}


def test_a_line_without_trips_still_has_a_row(timetables: Path) -> None:
    text = SMALL.replace("<PublicCode>4</PublicCode>", "<PublicCode>40</PublicCode>")
    text = text.replace('<LineRef ref="NL:T:Line:4"', '<LineRef ref="NL:T:Line:53"')
    write_netex(timetables, text)
    found = compute(timetables, loaded_store(), lines=["htm/tram/*"])
    assert found["40"].trips == ()
    assert found["40"].gaps == ()


def test_only_gaps_during_the_trips_are_kept(timetables: Path) -> None:
    lines = compute(timetables, loaded_store())
    first = min(trip.start for trip in lines["3"].trips)
    last = max(
        trip.start + timedelta(seconds=trip.pattern.stops[-1].arrival_s)
        for trip in lines["3"].trips
    )
    markers = [
        STARTED,
        Marker(first - timedelta(hours=1), "stopped", {}),
        Marker(first + timedelta(minutes=1), "started", {"topics": ["/RIG/"]}),
        Marker(last + timedelta(minutes=1), "stopped", {}),
        Marker(last + timedelta(minutes=9), "started", {"topics": ["/RIG/"]}),
    ]
    found = compute(timetables, loaded_store(recorder_markers=markers))
    assert [(g.start, g.end, g.reason) for g in found["3"].gaps] == [
        (first, first + timedelta(minutes=1), "stopped")
    ]


class Without:
    """Timetables that lack some days."""

    def __init__(self, directory: Path, *missing: date) -> None:
        self._plans = PlanCache(directory)
        self._missing = missing

    def timetables(
        self, operator: str, day: date, series: Collection[str] | None = None
    ) -> list[TimetableFile]:
        if day in self._missing:
            raise NoTimetableError(operator, day)
        return self._plans.timetables(operator, day, series)


def test_a_neighbour_without_a_timetable_is_left_out(timetables: Path) -> None:
    plans = Without(timetables, DAY - timedelta(days=1), NEXT)
    assert compute_day(api_settings(), "htm", DAY, loaded_store(), plans, NOW)
    with pytest.raises(NoTimetableError):
        compute_day(api_settings(), "htm", DAY, loaded_store(), Without(timetables, DAY), NOW)


def test_lines_of_one_source_share_the_reads(timetables: Path) -> None:
    store = loaded_store()
    compute(timetables, store)
    assert sum(call.startswith("sighted") for call in store.calls) == 1
    assert sum(call.startswith("markers") for call in store.calls) == 1
    assert sum(call.startswith("observations") for call in store.calls) == 2


def test_no_served_line_is_an_error(timetables: Path) -> None:
    with pytest.raises(ValueError, match="no served line"):
        compute(timetables, loaded_store(), lines=["htm/bus/*"])


def write_shared_number(timetables: Path) -> None:
    """Planning numbers A001 and E001 both run as bus 1, next to bus 4."""
    text = SMALL.replace(">tram</TransportMode>", ">bus</TransportMode>")
    for old, new in (("3", "A001"), ("53", "E001")):
        text = text.replace(f'"LinePlanningNumber">{old}<', f'"LinePlanningNumber">{new}<')
    write_netex(timetables, text.replace("<PublicCode>3<", "<PublicCode>1<"))


def test_compute_day_refuses_a_shared_number(timetables: Path) -> None:
    write_shared_number(timetables)
    store = loaded_store()
    with pytest.raises(ValueError, match="htm 2026-10-07: htm bus 1 is shared by A001, E001"):
        compute(timetables, store, lines=["htm/bus/*"])
    assert store.calls == []


def test_a_configured_split_is_a_line_per_town(timetables: Path) -> None:
    write_shared_number(timetables)
    towns = {"htm": {"Arnhem": ["A001"], "Ede": ["E001"]}}
    found = compute(timetables, loaded_store(), lines=["htm/bus/*"], towns=towns)
    assert set(found) == {"1-arnhem", "1-ede", "4"}


NINE = time(9)


def due(
    days: list[date],
    now: datetime,
    until: dict[str, datetime] | None = None,
    computed: set[tuple[str, date]] | None = None,
    first: date = date(2026, 9, 1),
) -> list[tuple[str, date]]:
    loaded = {"collector": now} if until is None else until
    return pending(days, computed or set(), api_settings(), loaded, NINE, first, now)


def test_pending_days_come_newest_first() -> None:
    now = local(8, 9, 0)
    days = [date(2026, 10, 5), NEXT, DAY, date(2026, 10, 6)]
    assert due(days, now) == [
        ("htm", DAY),
        ("htm", date(2026, 10, 6)),
        ("htm", date(2026, 10, 5)),
    ]
    assert due(days, now - timedelta(minutes=1)) == [
        ("htm", date(2026, 10, 6)),
        ("htm", date(2026, 10, 5)),
    ]
    assert due(days, now, computed={("htm", DAY)}, first=date(2026, 10, 6)) == [
        ("htm", date(2026, 10, 6))
    ]


@pytest.mark.parametrize("until", [{}, {"collector": local(8, 8, 59)}])
def test_a_day_waits_until_its_recorder_is_loaded(until: dict[str, datetime]) -> None:
    assert due([DAY], datetime(2026, 10, 8, 9, 0, tzinfo=UTC), until) == []
