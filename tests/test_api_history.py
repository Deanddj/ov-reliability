import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from netexfile import NAME, SMALL, index_line, write_netex
from test_api import (
    ANF,
    OFFSET,
    SHARED,
    FixedPlans,
    anf_client,
    api_settings,
    get,
    key,
    local,
    wait_for,
)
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
        (day,) = block["days"]
        assert day["day"] == "2026-10-07"
        assert day["trips"] == block["trips"]
        assert day["departures"]["known"] == len(delays)
        assert day["arrivals"] is None
    assert found["unplanned"] == 0
    assert found["meta"]["line"]["planning_numbers"] == ["3", "53"]


def test_history_names_a_lines_known_limitations(
    database: psycopg.Connection, tmp_path: Path
) -> None:
    write(database, stored(1))
    limitation = {"reason": "event_service", "lines": ["htm/tram/3"]}
    for changes, expected in (({"limitations": [limitation]}, ["event_service"]), ({}, [])):
        body = get(client_for(database, tmp_path, **changes), TRAM3)
        assert body["meta"]["line"]["limitations"] == expected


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
        stored(2, names=("B", "Cs (perron B)"), direction="inbound"),
    )
    lines = [
        {"mode": "tram", "code": "3", "public_code": "3", "town": None, "direction": direction}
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


def client_for(database: psycopg.Connection, timetables: Path, **changes: Any) -> TestClient:
    @contextmanager
    def connect() -> Iterator[Reader]:
        yield Reader(database)

    # An archive without any file, unless the test wrote one.
    (timetables / "index.jsonl").touch()
    app = create_app(
        api_settings(**changes), connect, PlanCache(timetables), lambda: NOW, time(9), 90
    )
    return TestClient(app)


def write_lines(
    conn: psycopg.Connection, day: date = DAY, operator: str = "htm", **lines: tuple[DayTrip, ...]
) -> None:
    """One operator-day, with lines named like tram_3."""
    stored_lines = []
    for name, trips in lines.items():
        mode, code = name.split("_")
        stored_lines.append(LineDay(mode, code, True, 0, (), (), trips))
    write_day(conn, operator, day, stored_lines, NOW)


def test_busiest_ranks_the_served_lines_by_trips_that_ran(
    database: psycopg.Connection, tmp_path: Path
) -> None:
    cancelled = replace(stored(9), status="cancelled", departure_delays=None)
    back = stored(2, names=("B", "A"), direction="inbound")
    write_lines(
        database,
        tram_3=(stored(1), replace(back, departure_delays=(90, None))),
        tram_4=(stored(3), cancelled, replace(cancelled, journey_number=10)),
        bus_9=(stored(4), stored(5), stored(6)),
    )
    body = get(client_for(database, tmp_path), "/v1/busiest", limits="60")
    assert (body["from_day"], body["to_day"]) == ("2026-09-10", "2026-10-07")
    assert body["limits"] == [60]
    assert [(line["code"], line["trips"]) for line in body["lines"]] == [("3", 2), ("4", 1)]
    assert [(line["public_code"], line["town"]) for line in body["lines"]] == [
        ("3", None),
        ("4", None),
    ]
    # Both directions together.
    departures = body["lines"][0]["departures"]
    assert departures["counts"] == [2, 1]
    assert (departures["total"], departures["known"], departures["unknown"]) == (4, 3, 1)


@pytest.mark.parametrize(
    ("changes", "codes"),
    [
        ({"busiest_lines": 1}, ["3"]),
        (
            {
                "no_realtime": ["htm/tram/3"],
                "realtime": [{"lines": ["htm/tram/4"], "recorder": "collector", "topics": ["/R"]}],
            },
            ["4"],
        ),
    ],
)
def test_busiest_follows_the_settings(
    database: psycopg.Connection, tmp_path: Path, changes: dict[str, Any], codes: list[str]
) -> None:
    write_lines(database, tram_3=(stored(1), stored(2)), tram_4=(stored(3),))
    body = get(client_for(database, tmp_path, **changes), "/v1/busiest")
    assert [line["code"] for line in body["lines"]] == codes


def test_busiest_ranks_across_operators(database: psycopg.Connection, tmp_path: Path) -> None:
    write_lines(database, tram_3=tuple(stored(n) for n in range(5)), tram_4=(stored(9),))
    write_lines(database, operator="ret", bus_7=tuple(stored(n) for n in range(3)))
    changes = {
        "busiest_lines": 2,
        "lines": ["htm/tram/3", "htm/tram/4", "ret/bus/7"],
        "realtime": [
            {"lines": ["htm/*/*"], "recorder": "collector", "topics": ["/RIG/"]},
            {"lines": ["ret/*/*"], "recorder": "collector", "topics": ["/RET/"]},
        ],
    }
    body = get(client_for(database, tmp_path, **changes), "/v1/busiest")
    assert [(line["operator"], line["code"], line["trips"]) for line in body["lines"]] == [
        ("htm", "3", 5),
        ("ret", "7", 3),
    ]


def test_busiest_is_kept_until_the_stored_days_change(
    database: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []
    read = Reader.day_trips

    def counting(self: Reader, *args: Any) -> list[DayTrip]:
        reads.append(args[2])
        return read(self, *args)

    monkeypatch.setattr(Reader, "day_trips", counting)
    api = client_for(database, tmp_path)
    write_lines(database, tram_3=(stored(1),))
    assert get(api, "/v1/busiest") == get(api, "/v1/busiest")
    assert reads == ["3"]
    write_lines(database, day=DAY - timedelta(days=1), tram_3=(stored(2),))
    assert get(api, "/v1/busiest")["lines"][0]["trips"] == 2
    assert reads == ["3", "3"]


def test_busiest_without_stored_days_is_empty(database: psycopg.Connection, tmp_path: Path) -> None:
    assert get(client_for(database, tmp_path), "/v1/busiest")["lines"] == []


def counted(monkeypatch: pytest.MonkeyPatch, method: str) -> list[tuple[Any, ...]]:
    """The arguments of each call to a Reader method."""
    calls: list[tuple[Any, ...]] = []
    original = getattr(Reader, method)

    def counting(self: Reader, *args: Any) -> Any:
        calls.append(args)
        return original(self, *args)

    monkeypatch.setattr(Reader, method, counting)
    return calls


def test_history_is_kept_until_the_stored_days_change(
    api: TestClient, database: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = counted(monkeypatch, "day_trips")
    write(database, stored(1))
    first = get(api, TRAM3)
    assert get(api, TRAM3) == first
    assert len(reads) == 1
    # Other filters are another answer.
    get(api, TRAM3, direction="outbound")
    assert len(reads) == 2
    write(database, stored(2, DAY - timedelta(days=1)), day=DAY - timedelta(days=1))
    assert get(api, TRAM3)["meta"]["days"] == ["2026-10-06", "2026-10-07"]
    assert len(reads) == 3


def test_history_errors_are_not_kept(api: TestClient, database: psycopg.Connection) -> None:
    write(database, stored(1))
    assert api.get(TRAM3, params={"from_stop": "Nowhere"}).status_code == 404
    assert api.get(TRAM3, params={"from_stop": "Nowhere"}).status_code == 404


def test_stops_are_kept_until_the_stored_days_change(
    api: TestClient, database: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = counted(monkeypatch, "stop_patterns")
    write(database, stored(1))
    first = get(api, "/v1/stops")
    assert get(api, "/v1/stops") == first
    assert len(reads) == 1
    earlier = DAY - timedelta(days=1)
    write(database, stored(2, earlier, ("A", "C")), day=earlier)
    assert [stop["name"] for stop in get(api, "/v1/stops")["stops"]] == ["A", "B", "C"]
    assert len(reads) == 2


def test_the_home_page_answers_are_built_before_a_visitor_asks(
    database: psycopg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    write_netex(tmp_path)
    (tmp_path / "index.jsonl").write_text(index_line(f"htm/{NAME}"))
    monkeypatch.setattr("ov_reliability.api.app.WARM_EVERY", timedelta(milliseconds=10))
    caplog.set_level(logging.INFO, "ov_reliability.api")
    write_lines(database, tram_3=(stored(1), stored(2)), tram_4=(stored(3),))
    patterns = counted(monkeypatch, "stop_patterns")
    trips = counted(monkeypatch, "day_trips")
    with client_for(database, tmp_path, default_limits=[-60, 60]) as api:
        wait_for(lambda: "Stored days ready in" in caplog.text)
        built = len(trips)
        assert len(patterns) == 1
        get(api, "/v1/stops")
        # The website asks with the configured limits.
        get(api, "/v1/busiest", limits="-60,60")
        get(api, TRAM3, limits="-60,60")
        get(api, "/v1/lines/htm/tram/4/history")
        assert len(patterns) == 1
        assert len(trips) == built
        write_lines(database, day=DAY - timedelta(days=1), tram_3=(stored(4),))
        wait_for(lambda: len(patterns) == 2)


def write_anf(conn: psycopg.Connection, *codes: str) -> None:
    lines = [LineDay("bus", code, False, 0, (), (), (stored(1),)) for code in codes]
    write_day(conn, "cxx-anf", DAY, lines, NOW)


def anf_answers(api: TestClient) -> tuple[list[Any], list[Any]]:
    """The lines of /v1/busiest and of one stop, as (code, public code, town)."""
    busiest = get(api, "/v1/busiest")["lines"]
    stops = get(api, "/v1/stops")["stops"]
    return (
        [(line["code"], line["public_code"], line["town"]) for line in busiest],
        [(line["code"], line["public_code"], line["town"]) for line in stops[0]["lines"]],
    )


# No line has real-time data in ANF_SETTINGS, and /v1/busiest lists only lines that have.
LIVE: dict[str, Any] = {
    "no_realtime": [],
    "realtime": [{"lines": ["cxx-anf/*/*"], "recorder": "collector", "topics": ["/CXX/"]}],
    "busiest_lines": 10,
}


def test_stored_split_lines_are_labelled_and_the_merged_code_is_gone(
    database: psycopg.Connection,
) -> None:
    # "1" was stored before the number was split.
    write_anf(database, "27", "1-nijmegen", "1", "2", "1-ede")
    api = anf_client(FixedPlans(ANF), Reader(database), NOW, **LIVE)
    expected = [
        ("1-ede", "1", "Ede"),
        ("1-nijmegen", "1", "Nijmegen"),
        ("2", "2", None),
        ("27", "27", None),
    ]
    assert anf_answers(api) == (expected, expected)
    meta = get(api, "/v1/lines/cxx-anf/bus/1-ede/history")["meta"]
    assert (meta["line"]["public_code"], meta["line"]["town"]) == ("1", "Ede")
    response = api.get("/v1/lines/cxx-anf/bus/1/history")
    assert response.status_code == 404
    assert response.json()["detail"] == "line cxx-anf/bus/1 is not in the timetable"


def test_kept_answers_follow_a_new_timetable(database: psycopg.Connection) -> None:
    write_anf(database, "1", "27")
    plans = FixedPlans({"A001": "1", "A027": "27"})
    api = anf_client(plans, Reader(database), NOW, towns={}, **LIVE)
    both = [("1", "1", None), ("27", "27", None)]
    assert anf_answers(api) == (both, both)
    assert api.get("/v1/lines/cxx-anf/bus/1/history").status_code == 200
    plans.numbers = SHARED
    plans.version = 2
    assert anf_answers(api) == (both[1:], both[1:])
    response = api.get("/v1/lines/cxx-anf/bus/1/history")
    assert response.status_code == 404
    assert "is shared by A001, E001" in response.json()["detail"]


def two_operators(database: psycopg.Connection, directory: Path) -> TestClient:
    """htm with a good timetable, ret with a file that can't be read; both have stored days."""
    write_netex(directory)
    broken = "NeTEx_RET_ALL_20261001_20261005_new.xml.gz"
    (directory / "ret").mkdir()
    (directory / "ret" / broken).write_bytes(b"not gzip")
    (directory / "index.jsonl").write_text(
        index_line(f"htm/{NAME}") + index_line(f"ret/{broken}", "ret")
    )
    write_lines(database, tram_3=(stored(1),))
    write_lines(database, operator="ret", bus_7=(stored(2), stored(3)))
    return client_for(
        database,
        directory,
        lines=["htm/tram/3", "ret/bus/7"],
        realtime=[{"lines": ["htm/*/*", "ret/*/*"], "recorder": "collector", "topics": ["/R"]}],
    )


def test_an_unreadable_timetable_leaves_out_only_its_operator(
    database: psycopg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    api = two_operators(database, tmp_path)
    reads: list[str] = []
    original = PlanCache.timetables

    def counting(self: PlanCache, operator: str, *args: Any) -> Any:
        reads.append(operator)
        return original(self, operator, *args)

    monkeypatch.setattr(PlanCache, "timetables", counting)
    for _ in range(2):
        assert [line["code"] for line in get(api, "/v1/busiest")["lines"]] == ["3"]
        assert {stop["operator"] for stop in get(api, "/v1/stops")["stops"]} == {"htm"}
        response = api.get("/v1/lines/ret/bus/7/history")
        assert response.status_code == 503
        assert response.json()["detail"] == "the timetables of ret cannot be read"
        assert api.get(TRAM3).status_code == 200
    # Other limits are another answer, built without reading the file again.
    get(api, "/v1/busiest", limits="60")
    assert reads.count("ret") == 1
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert [record.getMessage() for record in errors] == ["Cannot read the timetables of ret"]
    assert errors[0].exc_info is not None


def test_stops_reads_the_refusals_once_per_operator(
    database: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_netex(tmp_path)
    (tmp_path / "index.jsonl").write_text(index_line(f"htm/{NAME}"))
    write_lines(database, tram_3=(stored(1), stored(2, names=("B", "C"))), tram_4=(stored(3),))
    api = client_for(database, tmp_path, lines=["htm/tram/*"])
    calls: list[None] = []
    original = PlanCache.index_version

    def counting(self: PlanCache) -> tuple[int, int]:
        calls.append(None)
        return original(self)

    monkeypatch.setattr(PlanCache, "index_version", counting)
    get(api, "/v1/stops")
    # One for the answer's key and one for htm's refusals, however many rows there are.
    assert len(calls) == 2
