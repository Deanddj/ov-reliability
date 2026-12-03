from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from netexfile import NAME, SMALL, index_line, write_netex
from test_api import OFFSET, api_settings, get, key, local
from test_queries import store as store_batch

from ov_reliability.api.app import create_app
from ov_reliability.api.queries import Reader, open_reader
from ov_reliability.api.timetables import PlanCache
from ov_reliability.days.job import compute_day
from ov_reliability.days.store import LineDay, delete_before, write_day
from ov_reliability.kv6.parse import Mutation, StopEvent, StopEventType
from ov_reliability.loader.batch import MarkerRow, SeenSpan
from ov_reliability.loader.partitions import ensure_partitions
from ov_reliability.stats.day import DayTrip, Pattern, PatternStop
from ov_reliability.stats.gaps import Gap
from ov_reliability.stats.summary import nearest_rank

DAY = date(2026, 10, 7)
# Thursday 8 October, 09:30 in Den Haag.
NOW = local(8, 9, 30)
TRAM3 = "/v1/lines/htm/tram/3/history"


@pytest.fixture
def api(tmp_path: Path, database: psycopg.Connection) -> TestClient:
    write_netex(tmp_path)
    (tmp_path / "index.jsonl").write_text(index_line(f"htm/{NAME}"))

    @contextmanager
    def connect() -> Iterator[Reader]:
        yield Reader(database)

    plans = PlanCache(tmp_path)
    return TestClient(create_app(api_settings(), connect, plans, lambda: NOW, time(9), 90))


def event(journey: int, stop: str, kind: StopEventType, at: datetime, delay: int) -> StopEvent:
    return StopEvent(key(journey), stop, 0, kind, at, delay, at)


def stored(
    journey: int, day: date = DAY, names: tuple[str, ...] = ("A", "B"), direction: str = "outbound"
) -> DayTrip:
    stops = tuple(PatternStop(i + 1, n, n, 60 * i, 60 * i) for i, n in enumerate(names))
    start = datetime(day.year, day.month, day.day, 8, 0, tzinfo=NOW.tzinfo)
    pattern = Pattern(direction, None, stops)
    return DayTrip(day, "3", journey, pattern, start, "ran", (30,) * len(names), None, None)


def write(
    conn: psycopg.Connection,
    *trips: DayTrip,
    day: date = DAY,
    code: str = "3",
    unplanned: int = 1,
    gaps: tuple[Gap, ...] = (),
) -> None:
    line = LineDay("tram", code, True, unplanned, gaps, (), trips)
    write_day(conn, "htm", day, [line], NOW)


def test_history_equals_trips(
    api: TestClient, database: psycopg.Connection, tmp_path: Path
) -> None:
    events = (
        event(3001, "1001", "DEPARTURE", local(7, 5, 32), 60),
        event(3001, "1002", "DEPARTURE", local(7, 5, 34), 90),
        event(3001, "1003", "ARRIVAL", local(7, 5, 38), -86465),
    )
    off = Mutation(key(3002), "CANCEL", None, None, local(7, 5, 0), local(7, 5, 0))
    ensure_partitions(database, [DAY])
    store_batch(
        database,
        events,
        (SeenSpan(key(3001), events[0].event_at, events[-1].event_at),),
        (off,),
        (MarkerRow(local(6, 0, 0), "started", {"topics": ["/RIG/"]}),),
        NOW,
    )
    lines = compute_day(api_settings(), "htm", DAY, Reader(database), PlanCache(tmp_path), NOW)
    write_day(database, "htm", DAY, lines, NOW)
    found = get(api, TRAM3, from_day="2026-10-07", to_day="2026-10-07")
    trips = get(
        api,
        "/v1/lines/htm/tram/3/trips",
        **{"from": "2026-10-07T00:00:00+02:00", "to": "2026-10-09T00:00:00+02:00"},
    )["trips"]
    of_day = [t for t in trips if t["operating_day"] == "2026-10-07" and t["planned"]]
    assert {d["direction"] for d in found["directions"]} == {t["direction"] for t in of_day}
    for block in found["directions"]:
        mine = [t for t in of_day if t["direction"] == block["direction"]]
        statuses = [t["status"] for t in mine]
        assert block["trips"]["total"] == len(mine)
        for status in ("ran", "cancelled", "missing", "unknown"):
            assert block["trips"][status] == statuses.count(status)
        departures = [d for t in mine for d in t["departures"]]
        delays = [d["delay_seconds"] for d in departures if d["delay_seconds"] is not None]
        assert block["departures"]["total"] == len(departures)
        assert block["departures"]["known"] == len(delays)
        assert block["departures"]["skipped"] == sum(d["cancelled"] for d in departures)
        for percent in (10, 50, 90):
            assert block["departures"][f"p{percent}"] == nearest_rank(delays, percent)
    assert found["unplanned"] == 0
    assert found["meta"]["line"]["planning_numbers"] == ["3", "53"]


def test_default_days_and_missing_ones(api: TestClient, database: psycopg.Connection) -> None:
    gap = Gap("collector", None, local(7, 8, 0), local(7, 8, 20), "stopped")
    write(database, stored(1), gaps=(gap,))
    body = get(api, TRAM3, limits="0,60")
    meta = body["meta"]
    # The latest day that is finished by the clock, and the 27 before it.
    assert (meta["from_day"], meta["to_day"]) == ("2026-09-10", "2026-10-07")
    assert meta["days"] == ["2026-10-07"]
    assert len(meta["days_not_computed"]) == 27
    assert meta["limits"] == [0, 60]
    assert OFFSET.match(meta["generated_at"])
    (stored_gap,) = meta["gaps"]["2026-10-07"]
    assert stored_gap["reason"] == "stopped"
    assert OFFSET.match(stored_gap["from"]) and OFFSET.match(stored_gap["to"])
    assert body["unplanned"] == 1
    (direction,) = body["directions"]
    assert direction["departures"]["counts"] == [0, 2, 0]
    assert direction["arrivals"] is None


def test_a_line_absent_from_a_computed_day_is_computed(
    api: TestClient, database: psycopg.Connection
) -> None:
    write(database, stored(1), day=DAY)
    other = replace(stored(1), operating_day=DAY - timedelta(days=1))
    write(database, other, day=DAY - timedelta(days=1), code="4")
    meta = get(api, TRAM3, from_day="2026-10-06", to_day="2026-10-07")["meta"]
    assert meta["days"] == ["2026-10-06", "2026-10-07"]
    assert meta["days_not_computed"] == []


def test_weekdays_filter_the_days_too(api: TestClient, database: psycopg.Connection) -> None:
    write(database, stored(1))
    body = get(api, TRAM3, weekdays="wed", from_day="2026-10-01", to_day="2026-10-07")
    assert body["meta"]["days"] == ["2026-10-07"]
    assert body["meta"]["days_not_computed"] == []
    assert body["unplanned"] == 1
    other = get(api, TRAM3, weekdays="thu", from_day="2026-10-01", to_day="2026-10-07")
    assert other["directions"] == [] and other["unplanned"] == 0
    assert other["meta"]["days_not_computed"] == ["2026-10-01"]


@pytest.mark.parametrize(
    "params", [{"direction": "outbound"}, {"between": "07:00-09:30"}, {"from_stop": "A"}]
)
def test_unplanned_trips_are_not_known_per_filter(
    api: TestClient, database: psycopg.Connection, params: dict[str, str]
) -> None:
    write(database, stored(1))
    assert get(api, TRAM3, **params)["unplanned"] is None


@pytest.mark.parametrize(
    ("params", "detail"),
    [
        ({"from_day": "2026-10-08", "to_day": "2026-10-07"}, "from_day is after to_day"),
        ({"from_day": "2026-07-09", "to_day": "2026-10-07"}, "longer than 90 days"),
        ({"to_day": "0001-01-01"}, "to_day is out of range"),
        ({"weekdays": "mon,maandag"}, "weekdays has 'maandag'"),
        ({"between": "7-9"}, "between is not like"),
        ({"between": "07:00-25:00"}, "between is not like"),
        ({"between": "07:00-07:00"}, "same time"),
        ({"to_stop": "B"}, "to_stop needs from_stop"),
        ({"limits": "60,60"}, "ascending"),
        ({"limits": "60,x"}, "not a list of seconds"),
        ({"limits": ",".join(map(str, range(11)))}, "more than 10"),
    ],
)
def test_bad_parameters(api: TestClient, params: dict[str, str], detail: str) -> None:
    response = api.get(TRAM3, params=params)
    assert response.status_code == 422
    assert detail in response.json()["detail"]


def test_ninety_days_are_allowed(api: TestClient, database: psycopg.Connection) -> None:
    write(database, stored(1))
    body = get(api, TRAM3, from_day="2026-07-10", to_day="2026-10-07")
    assert len(body["meta"]["days_not_computed"]) == 89


def test_not_found(api: TestClient, database: psycopg.Connection) -> None:
    assert api.get("/v1/lines/htm/bus/3/history").status_code == 404
    assert "no stored days" in api.get(TRAM3).json()["detail"]
    write(database, stored(1))
    response = api.get(TRAM3, params={"from_stop": "Nowhere"})
    assert response.status_code == 404 and "'Nowhere'" in response.json()["detail"]
    missing_to = api.get(TRAM3, params={"from_stop": "A", "to_stop": "Nowhere"})
    assert missing_to.status_code == 404
    # Without any trip in the range it can't be told which stops the line has.
    empty = {"from_day": "2026-09-01", "to_day": "2026-09-02", "from_stop": "Nowhere"}
    assert api.get(TRAM3, params=empty).status_code == 200


def test_a_nul_byte_is_no_line(schema_url: str, tmp_path: Path) -> None:
    everything = create_app(
        api_settings(lines=["htm/*/*"]),
        lambda: open_reader(schema_url),
        PlanCache(tmp_path),
        lambda: NOW,
        time(9),
        90,
    )
    client = TestClient(everything, raise_server_exceptions=False)
    for path in ("/v1/lines/htm/tram/%00/history", "/v1/lines/htm/x%00/3/history"):
        assert client.get(path).status_code == 404


def test_a_request_reads_one_snapshot(schema_url: str, database: psycopg.Connection) -> None:
    write(database, stored(1))
    with open_reader(schema_url) as reader:
        assert reader.computed_days("htm", DAY, DAY) == {DAY}
        delete_before(database, DAY + timedelta(days=1))
        assert len(reader.day_trips("htm", "tram", "3", DAY, DAY)) == 1
    with open_reader(schema_url) as reader:
        assert reader.computed_days("htm", DAY, DAY) == set()


def test_stops(api: TestClient, database: psycopg.Connection) -> None:
    assert get(api, "/v1/stops") == {"stops": []}
    old = DAY - timedelta(days=7)
    write(database, stored(1, old, ("Gone", "A")), day=old)
    for i in range(1, 7):
        write(database, day=DAY - timedelta(days=i))
    write(
        database,
        stored(1, names=("CS (perron A)", "B")),
        stored(2, names=("B", "CS (perron B)"), direction="inbound"),
    )
    lines = [
        {"mode": "tram", "code": "3", "direction": direction}
        for direction in ("inbound", "outbound")
    ]
    assert get(api, "/v1/stops") == {
        "stops": [
            {"operator": "htm", "name": "B", "lines": lines},
            {"operator": "htm", "name": "CS", "lines": lines},
        ]
    }


def test_departures_name_their_stop(api: TestClient, tmp_path: Path) -> None:
    write_netex(tmp_path, SMALL.replace("<Name>Alpha</Name>", "<Name>Alpha spoor 1</Name>"))
    params = {"from": "2026-10-07T05:00:00+02:00", "to": "2026-10-07T06:00:00+02:00"}
    departure = get(api, "/v1/lines/htm/tram/3/trips", **params)["trips"][0]["departures"][0]
    assert (departure["stop_name"], departure["stop"]) == ("Alpha spoor 1", "Alpha")
