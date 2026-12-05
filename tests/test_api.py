import copy
import json
import logging
import re
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from time import monotonic, sleep
from typing import Any

import pytest
from conftest import FIXTURES, config_data
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from netexfile import NAME, SMALL, branded, index_line, write_netex
from test_line import timetable

from ov_reliability.api.app import create_app
from ov_reliability.api.queries import StoredLineDay
from ov_reliability.api.timetables import PlanCache
from ov_reliability.collector.records import Marker
from ov_reliability.config import ApiConfig
from ov_reliability.kv6.parse import Mutation, StopEvent, TripKey
from ov_reliability.stats import line as line_stats
from ov_reliability.stats.day import DayTrip, Pattern
from ov_reliability.stats.summary import summarise
from ov_reliability.stats.trips import Departure, Observations, Trip
from ov_reliability.timetables.netex import LOCAL, TimetableFile

# Wednesday 7 October, 08:00 in Den Haag.
NOW = datetime(2026, 10, 7, 8, 0, tzinfo=LOCAL).astimezone(UTC)
DAY = date(2026, 10, 7)
OFFSET = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
TIME_FIELDS = {"from", "to", "generated_at", "planned_start", "planned", "actual"}


def local(day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 10, day, hour, minute, second, tzinfo=LOCAL).astimezone(UTC)


def key(journey: int, planning_number: str = "3", reinforcement: int = 0) -> TripKey:
    return TripKey(DAY, "HTM", planning_number, journey, reinforcement)


@dataclass
class FakeStore:
    observed: dict[TripKey, Observations] = field(default_factory=dict)
    recorder_markers: list[Marker] = field(
        default_factory=lambda: [Marker(local(7, 0, 0), "started", {"topics": ["/RIG/"]})]
    )
    loaded_until: dict[str, datetime] = field(default_factory=lambda: {"collector": NOW})
    spans: list[tuple[datetime, datetime]] = field(
        default_factory=lambda: [(local(1, 0, 0), local(31, 0, 0))]
    )
    calls: list[str] = field(default_factory=list)

    def observations(
        self, owner: str, planning_numbers: Collection[str], days: Collection[date]
    ) -> dict[TripKey, Observations]:
        self.calls.append(f"observations {owner} {sorted(planning_numbers)} {sorted(days)}")
        return {
            k: v
            for k, v in self.observed.items()
            if k.data_owner == owner and k.planning_number in planning_numbers
        }

    def sighted(
        self,
        owner: str,
        planning_numbers: Collection[str],
        days: Collection[date],
        tolerance: timedelta,
    ) -> list[tuple[datetime, datetime]]:
        self.calls.append(f"sighted {owner} {sorted(planning_numbers)} {len(days)}")
        return self.spans

    def markers(self, recorder: str, start: datetime, end: datetime) -> list[Marker]:
        self.calls.append(f"markers {recorder}")
        return [m for m in self.recorder_markers if m.received_at <= end]

    def data_until(self) -> dict[str, datetime]:
        return self.loaded_until

    def computed_days(self, operator: str, first: date, last: date) -> set[date]:
        return set()

    def has_line(self, operator: str, mode: str, code: str) -> bool:
        return False

    def line_days(
        self, operator: str, mode: str, code: str, first: date, last: date
    ) -> list[StoredLineDay]:
        return []

    def day_trips(
        self, operator: str, mode: str, code: str, first: date, last: date
    ) -> list[DayTrip]:
        return []

    def stop_patterns(self) -> list[tuple[str, str, str, Pattern]]:
        return []

    def ran_counts(self, first: date, last: date) -> list[tuple[str, str, str, int]]:
        return []

    def days_version(self, first: date, last: date) -> tuple[int, datetime | None]:
        return (0, None)


def api_settings(**changes: Any) -> ApiConfig:
    data = copy.deepcopy(config_data(Path("/tmp/archive"))["api"])
    data["lines"] = ["htm/tram/3", "htm/tram/4"]
    data.update(changes)
    return ApiConfig.model_validate(data)


@pytest.fixture
def timetables(tmp_path: Path) -> Path:
    write_netex(tmp_path)
    (tmp_path / "index.jsonl").write_text(index_line(f"htm/{NAME}"))
    return tmp_path


def make_app(
    timetables: Path,
    store: FakeStore | None = None,
    now: datetime = NOW,
    **changes: Any,
) -> FastAPI:
    used = store or FakeStore()

    @contextmanager
    def connect() -> Iterator[FakeStore]:
        yield used

    plans = PlanCache(timetables)
    return create_app(api_settings(**changes), connect, plans, lambda: now, time(9), 90)


def client(
    timetables: Path, store: FakeStore | None = None, now: datetime = NOW, **changes: Any
) -> TestClient:
    return TestClient(make_app(timetables, store, now, **changes))


def get(test_client: TestClient, path: str, **params: str) -> Any:
    response = test_client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


ANF = {"A001": "1", "E001": "1", "X001": "1", "A002": "2", "A027": "27"}
ANF_SETTINGS: dict[str, Any] = {
    "lines": ["cxx-anf/*/*"],
    "no_realtime": ["cxx-anf/*/*"],
    "realtime": [],
    "one_line": [],
    "operators": {"cxx-anf": {"name": "Transdev", "region": "Arnhem"}},
    "towns": {"cxx-anf": {"Arnhem": ["A001"], "Ede": ["E001"], "Nijmegen": ["X001"]}},
}
SHARED = {"A001": "1", "E001": "1", "A027": "27"}


class FixedPlans(PlanCache):
    """Hand-made timetables in place of archived files; `on` replaces them for some days."""

    def __init__(self, numbers: dict[str, str]) -> None:
        super().__init__(Path("/nowhere"))
        self.numbers = numbers
        self.on: dict[date, dict[str, str]] = {}
        self.version = 1

    def timetables(
        self, operator: str, day: date, series: Collection[str] | None = None
    ) -> list[TimetableFile]:
        return [timetable(self.on.get(day, self.numbers))]

    def index_version(self) -> tuple[int, int]:
        return (self.version, 0)


def anf_client(
    plans: PlanCache, store: Any = None, now: datetime = NOW, **changes: Any
) -> TestClient:
    used = store or FakeStore()

    @contextmanager
    def connect() -> Iterator[Any]:
        yield used

    settings = api_settings(**{**ANF_SETTINGS, "ignore_planning_numbers": [], **changes})
    return TestClient(create_app(settings, connect, plans, lambda: now, time(9), 90))


def test_lines_split_by_town() -> None:
    lines = get(anf_client(FixedPlans(ANF)), "/v1/lines")["lines"]
    found = {line["code"]: (line["public_code"], line["town"]) for line in lines}
    assert found == {
        "1-arnhem": ("1", "Arnhem"),
        "1-ede": ("1", "Ede"),
        "1-nijmegen": ("1", "Nijmegen"),
        "2": ("2", None),
        "27": ("27", None),
    }


def test_split_lines_sort_together() -> None:
    lines = get(anf_client(FixedPlans(ANF)), "/v1/lines")["lines"]
    assert [line["code"] for line in lines] == ["1-arnhem", "1-ede", "1-nijmegen", "2", "27"]


@pytest.mark.parametrize("endpoint", ["trips", "summary"])
def test_merged_code_of_a_split_number_is_404(endpoint: str) -> None:
    response = anf_client(FixedPlans(ANF)).get(f"/v1/lines/cxx-anf/bus/1/{endpoint}")
    assert response.status_code == 404
    assert response.json()["detail"] == "line cxx-anf/bus/1 is not in the timetable"


def test_conflicting_number_is_left_out(caplog: pytest.LogCaptureFixture) -> None:
    test_client = anf_client(FixedPlans(SHARED), towns={})
    assert [line["code"] for line in get(test_client, "/v1/lines")["lines"]] == ["27"]
    get(test_client, "/v1/lines")
    for endpoint in ("trips", "summary", "history"):
        response = test_client.get(f"/v1/lines/cxx-anf/bus/1/{endpoint}")
        assert response.status_code == 404
        assert response.json()["detail"] == (
            "line cxx-anf/bus/1 is shared by A001, E001: not served until its towns are configured"
        )
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "cxx-anf bus 1 is shared by A001, E001" in errors[0].getMessage()


def test_partly_configured_number_is_404_under_its_town_code() -> None:
    towns = {"cxx-anf": {"Arnhem": ["A001"]}}
    response = anf_client(FixedPlans(SHARED), towns=towns).get(
        "/v1/lines/cxx-anf/bus/1-arnhem/trips"
    )
    assert response.status_code == 404
    assert "is shared by A001, E001" in response.json()["detail"]


def test_a_conflict_in_an_earlier_days_file_is_404() -> None:
    plans = FixedPlans({"A001": "1", "A027": "27"})
    plans.on[DAY - timedelta(days=1)] = SHARED
    test_client = anf_client(plans, towns={})
    response = test_client.get("/v1/lines/cxx-anf/bus/1/trips")
    assert response.status_code == 404
    assert "is shared by A001, E001" in response.json()["detail"]


def test_a_split_line_the_range_lacks_but_today_has_is_empty() -> None:
    plans = FixedPlans(ANF)
    for day in (DAY - timedelta(days=3), DAY - timedelta(days=2)):
        plans.on[day] = {"A027": "27"}
    params = {"from": "2026-10-05T10:00:00+02:00", "to": "2026-10-05T12:00:00+02:00"}
    body = get(anf_client(plans), "/v1/lines/cxx-anf/bus/1-ede/trips", **params)
    assert body["trips"] == []
    assert body["meta"]["line"]["planning_numbers"] == ["E001"]


def test_meta_line_has_public_code_and_town() -> None:
    line = get(anf_client(FixedPlans(ANF)), "/v1/lines/cxx-anf/bus/1-ede/trips")["meta"]["line"]
    assert (line["code"], line["public_code"], line["town"]) == ("1-ede", "1", "Ede")


def test_lines(timetables: Path) -> None:
    body = get(client(timetables), "/v1/lines")
    assert body == {
        "lines": [
            {
                "operator": "htm",
                "mode": "tram",
                "code": "3",
                "public_code": "3",
                "town": None,
                "name": "Zoetermeer - Loosduinen",
                "brand": None,
                "planning_numbers": ["3", "53"],
                "realtime": True,
            },
            {
                "operator": "htm",
                "mode": "tram",
                "code": "4",
                "public_code": "4",
                "town": None,
                "name": "Lansingerland - Uithof",
                "brand": None,
                "planning_numbers": ["4"],
                "realtime": True,
            },
        ]
    }


def test_lines_carry_the_brand(tmp_path: Path) -> None:
    # The brand of a line's first planning number, as its name.
    text = branded(SMALL, {"3": "NL:T:Branding:H"}, {"NL:T:Branding:H": "Hermes"})
    write_netex(tmp_path, text)
    (tmp_path / "index.jsonl").write_text(index_line(f"htm/{NAME}"))
    lines = get(client(tmp_path), "/v1/lines")["lines"]
    assert [(line["code"], line["brand"]) for line in lines] == [("3", "Hermes"), ("4", None)]


def test_an_operator_can_be_part_of_another(timetables: Path) -> None:
    # The same file under another series: read too, its planning numbers would clash.
    bus = "NeTEx_HTM_Bus_20261001_20261005_new.xml.gz"
    write_netex(timetables, name=bus)
    with (timetables / "index.jsonl").open("a") as index:
        index.write(index_line(f"htm/{bus}"))
    store = FakeStore()
    test_client = client(
        timetables,
        store,
        lines=["haag/tram/3"],
        operators={
            "haag": {"name": "HTM", "region": "Den Haag", "timetables": "htm", "series": ["Rail"]}
        },
        ignore_planning_numbers=["haag/53"],
        one_line=[],
        realtime=[{"lines": ["haag/*/*"], "recorder": "collector", "topics": ["/RIG/"]}],
    )
    lines = get(test_client, "/v1/lines")["lines"]
    assert [(line["operator"], line["code"], line["planning_numbers"]) for line in lines] == [
        ("haag", "3", ["3"])
    ]
    body = get(test_client, "/v1/lines/haag/tram/3/trips")
    assert set(map(tuple, body["meta"]["timetable_files"].values())) == {(NAME,)}
    assert body["meta"]["line"]["planning_numbers"] == ["3"]
    assert store.calls[0].startswith("observations HTM ['3', '53'] ")
    assert test_client.get("/v1/lines/htm/tram/3/trips").status_code == 404


def test_operators_lists_the_served_operators_with_names(timetables: Path) -> None:
    lines = ["htm/tram/3", "ret/*/*", "gvb/bus/1"]
    test_client = client(timetables, FakeStore(), lines=lines, no_realtime=lines[1:])
    assert get(test_client, "/v1/operators") == {
        "operators": [
            {"operator": "gvb", "name": "GVB", "region": "Amsterdam"},
            {"operator": "htm", "name": "HTM", "region": "Den Haag"},
            {"operator": "ret", "name": "RET", "region": "Rotterdam"},
        ]
    }


def test_lines_are_kept_until_the_day_or_the_index_changes(
    timetables: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    original = line_stats.served_lines

    def counting(settings: ApiConfig, operator: str, *args: Any) -> Any:
        calls.append(operator)
        return original(settings, operator, *args)

    monkeypatch.setattr("ov_reliability.api.app.served_lines", counting)
    now = [NOW]
    store = FakeStore()

    @contextmanager
    def connect() -> Iterator[FakeStore]:
        yield store

    app = create_app(api_settings(), connect, PlanCache(timetables), lambda: now[0], time(9), 90)
    test_client = TestClient(app)
    first = get(test_client, "/v1/lines")
    assert get(test_client, "/v1/lines") == first
    assert calls == ["htm"]
    now[0] = NOW + timedelta(days=1)
    get(test_client, "/v1/lines")
    assert calls == ["htm", "htm"]
    with (timetables / "index.jsonl").open("a") as index:
        index.write(index_line(f"htm/{NAME}"))
    get(test_client, "/v1/lines")
    assert calls == ["htm", "htm", "htm"]


def wait_for(condition: Callable[[], bool]) -> None:
    deadline = monotonic() + 5
    while not condition():
        assert monotonic() < deadline, "timed out"
        sleep(0.01)


def test_lines_are_built_at_startup_and_after_a_new_file(
    timetables: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[str] = []
    original = line_stats.served_lines

    def counting(settings: ApiConfig, operator: str, *args: Any) -> Any:
        calls.append(operator)
        return original(settings, operator, *args)

    monkeypatch.setattr("ov_reliability.api.app.served_lines", counting)
    monkeypatch.setattr("ov_reliability.api.app.WARM_EVERY", timedelta(milliseconds=10))
    caplog.set_level(logging.INFO, "ov_reliability.api")
    with TestClient(make_app(timetables)) as test_client:
        wait_for(lambda: calls == ["htm"])
        get(test_client, "/v1/lines")
        assert calls == ["htm"]
        with (timetables / "index.jsonl").open("a") as index:
            index.write(index_line(f"htm/{NAME}"))
        wait_for(lambda: calls == ["htm", "htm"])
    assert "Timetables of 2026-10-07 ready in" in caplog.text


HTM_AND_RET: dict[str, Any] = {
    "lines": ["htm/tram/*", "ret/*/*"],
    "realtime": [{"lines": ["htm/*/*", "ret/*/*"], "recorder": "collector", "topics": ["/R"]}],
}


def test_lines_leave_out_an_operator_whose_timetable_cannot_be_read(
    timetables: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = "NeTEx_RET_ALL_20261001_20261031_new.xml.gz"
    (timetables / "ret").mkdir()
    (timetables / "ret" / broken).write_bytes(b"not gzip")
    with (timetables / "index.jsonl").open("a") as index:
        index.write(index_line(f"ret/{broken}", "ret"))
    test_client = client(timetables, **HTM_AND_RET)
    for _ in range(2):
        body = get(test_client, "/v1/lines")
        assert {line["operator"] for line in body["lines"]} == {"htm"}
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == ["Cannot read the timetables of ret"]


def test_lines_leave_out_an_operator_without_a_timetable_for_today(
    timetables: Path, caplog: pytest.LogCaptureFixture
) -> None:
    body = get(client(timetables, **HTM_AND_RET), "/v1/lines")
    assert {line["operator"] for line in body["lines"]} == {"htm"}
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == ["Left out of /v1/lines: no timetable file of ret covers 2026-10-07"]


def test_warm_up_outlives_a_missing_timetable(
    timetables: Path, caplog: pytest.LogCaptureFixture
) -> None:
    later = datetime(2026, 12, 7, 8, 0, tzinfo=LOCAL)
    with TestClient(make_app(timetables, now=later)):
        wait_for(lambda: "no timetable file of htm covers 2026-12-07" in caplog.text)


def test_lines_leave_out_ignored_planning_numbers(timetables: Path) -> None:
    body = get(client(timetables, ignore_planning_numbers=["htm/53"], one_line=[]), "/v1/lines")
    assert body["lines"][0]["planning_numbers"] == ["3"]


def test_a_line_names_its_known_limitations(timetables: Path) -> None:
    limited = client(timetables, limitations=[{"reason": "event_service", "lines": ["htm/tram/3"]}])
    for endpoint in ("trips", "summary"):
        body = get(limited, f"/v1/lines/htm/tram/3/{endpoint}")
        assert body["meta"]["line"]["limitations"] == ["event_service"]


def test_trips_in_the_default_range(timetables: Path) -> None:
    store = FakeStore(
        observed={
            key(53001, "53"): Observations(
                events=(
                    StopEvent(
                        key(53001, "53"),
                        "1001",
                        0,
                        "DEPARTURE",
                        local(7, 7, 0, 40),
                        40,
                        local(7, 7, 0, 41),
                    ),
                ),
                seen=(local(7, 6, 59), local(7, 7, 5)),
            )
        }
    )
    body = get(client(timetables, store), "/v1/lines/htm/tram/3/trips")
    meta = body["meta"]
    assert meta["line"] == {
        "operator": "htm",
        "mode": "tram",
        "code": "3",
        "public_code": "3",
        "town": None,
        "planning_numbers": ["3", "53"],
        "realtime": True,
        "limitations": [],
    }
    assert (meta["from"], meta["to"], meta["generated_at"]) == (
        "2026-10-07T06:00:00+02:00",
        "2026-10-07T08:00:00+02:00",
        "2026-10-07T08:00:00+02:00",
    )
    assert meta["timetable_files"] == {"2026-10-06": [NAME], "2026-10-07": [NAME]}
    assert meta["data_until"] == {"collector": "2026-10-07T08:00:00+02:00"}
    assert meta["recorder_gaps"] == []
    [trip] = body["trips"]
    assert {k: v for k, v in trip.items() if k != "departures"} == {
        "operating_day": "2026-10-07",
        "planning_number": "53",
        "journey_number": 53001,
        "planned": True,
        "reinforcement": 0,
        "direction": "outbound",
        "destination": "Zoetermeer Centrum",
        "planned_start": "2026-10-07T07:00:00+02:00",
        "status": "ran",
    }
    assert trip["departures"][0] == {
        "stop_code": "1001",
        "stop_name": "Alpha",
        "stop": "Alpha",
        "sequence": 1,
        "planned": "2026-10-07T07:00:00+02:00",
        "actual": "2026-10-07T07:00:40+02:00",
        "delay_seconds": 40,
        "event": "DEPARTURE",
        "cancelled": False,
    }
    assert store.calls == [
        "observations HTM ['3', '53'] [datetime.date(2026, 10, 6), datetime.date(2026, 10, 7)]",
        "sighted HTM ['3', '4', '53'] 3",
        "markers collector",
    ]


def test_statuses_and_gaps(timetables: Path) -> None:
    store = FakeStore(
        observed={
            key(3001): Observations(
                mutations=(
                    Mutation(key(3001), "CANCEL", None, None, local(7, 5, 0), local(7, 5, 0)),
                )
            ),
        },
        recorder_markers=[
            Marker(local(7, 0, 0), "started", {"topics": ["/RIG/"]}),
            Marker(local(7, 7, 10), "disconnected", {}),
            Marker(local(7, 7, 12), "connected", {}),
        ],
    )
    body = get(
        client(timetables, store),
        "/v1/lines/htm/tram/3/trips",
        **{"from": "2026-10-07T05:00:00+02:00", "to": "2026-10-07T08:00:00+02:00"},
    )
    assert [(t["journey_number"], t["status"]) for t in body["trips"]] == [
        (3001, "cancelled"),
        (53001, "unknown"),
    ]
    assert body["meta"]["recorder_gaps"] == [
        {
            "recorder": "collector",
            "topic": None,
            "from": "2026-10-07T07:10:00+02:00",
            "to": "2026-10-07T07:12:00+02:00",
            "reason": "disconnected",
        }
    ]


def test_a_gap_before_the_range_still_counts_for_the_trip(timetables: Path) -> None:
    # Trip 53001 runs 07:00-07:05; its window reaches back before the range.
    store = FakeStore(
        recorder_markers=[
            Marker(local(7, 0, 0), "started", {"topics": ["/RIG/"]}),
            Marker(local(7, 6, 58), "disconnected", {}),
            Marker(local(7, 7, 1), "connected", {}),
        ]
    )
    body = get(
        client(timetables, store),
        "/v1/lines/htm/tram/3/trips",
        **{"from": "2026-10-07T07:04:00+02:00", "to": "2026-10-07T08:00:00+02:00"},
    )
    assert [(t["journey_number"], t["status"]) for t in body["trips"]] == [(53001, "unknown")]
    assert body["meta"]["recorder_gaps"] == []


def test_a_frozen_feed_gives_unknown(timetables: Path) -> None:
    # Trip 53001 runs 07:00-07:05 and no trip of the feed is seen from 06:50 to 08:00.
    store = FakeStore(spans=[(local(7, 5, 0), local(7, 6, 50))])
    path, params = "/v1/lines/htm/tram/3/trips", {"from": "2026-10-07T06:00:00+02:00"}
    body = get(client(timetables, store, feed_gap_minutes=5), path, **params)
    assert [(t["journey_number"], t["status"]) for t in body["trips"]] == [(53001, "unknown")]
    assert [g["reason"] for g in body["meta"]["recorder_gaps"]] == ["no_trips_seen"]
    body = get(client(timetables, store), path, **params)
    assert [(t["journey_number"], t["status"]) for t in body["trips"]] == [(53001, "missing")]
    assert body["meta"]["recorder_gaps"] == []


def test_no_realtime_carves_a_line_out_of_a_realtime_entry(timetables: Path) -> None:
    changes: dict[str, Any] = {"lines": ["htm/tram/*"], "no_realtime": ["htm/tram/4"]}
    lines = get(client(timetables, **changes), "/v1/lines")["lines"]
    assert [(line["code"], line["realtime"]) for line in lines] == [("3", True), ("4", False)]
    store = FakeStore()
    get(client(timetables, store, **changes), "/v1/lines/htm/tram/4/trips")
    assert store.calls == []


def test_missing_and_not_yet_due(timetables: Path) -> None:
    body = get(
        client(timetables, now=local(7, 7, 10)),
        "/v1/lines/htm/tram/3/trips",
        **{"from": "2026-10-07T06:50:00+02:00"},
    )
    assert [t["status"] for t in body["trips"]] == ["not_yet_due"]
    body = get(
        client(timetables, now=local(7, 7, 30)),
        "/v1/lines/htm/tram/3/trips",
        **{"from": "2026-10-07T06:50:00+02:00"},
    )
    assert [t["status"] for t in body["trips"]] == ["missing"]


def test_ignored_planning_number_runs_as_unplanned(timetables: Path) -> None:
    store = FakeStore(
        observed={key(53001, "53"): Observations(seen=(local(7, 7, 0), local(7, 7, 5)))}
    )
    body = get(
        client(timetables, store, ignore_planning_numbers=["htm/53"], one_line=[]),
        "/v1/lines/htm/tram/3/trips",
    )
    assert body["meta"]["line"]["planning_numbers"] == ["3"]
    assert [(t["journey_number"], t["planned"], t["status"]) for t in body["trips"]] == [
        (53001, False, "ran")
    ]
    assert "['3', '53']" in store.calls[0]


def test_a_reinforcement_trip_is_an_unplanned_trip_with_its_number(timetables: Path) -> None:
    store = FakeStore(
        observed={
            key(53001, "53", 26): Observations(seen=(local(7, 7, 0), local(7, 7, 5))),
        }
    )
    body = get(client(timetables, store), "/v1/lines/htm/tram/3/trips")
    found = [(t["journey_number"], t["planned"], t["reinforcement"]) for t in body["trips"]]
    assert found == [(53001, True, 0), (53001, False, 26)]
    assert all("reinforcement" in t for t in body["trips"])


def test_a_source_that_matches_by_time_pairs_a_trip_with_another_number(timetables: Path) -> None:
    # Journey 99999 is aimed at the time of planned journey 53001 (07:00 at stop 1001).
    other = StopEvent(
        key(99999, "53"), "1001", 0, "DEPARTURE", local(7, 7, 0, 40), 40, local(7, 7, 0, 41)
    )
    store = FakeStore(
        observed={key(99999, "53"): Observations((other,), (), (local(7, 7, 0, 40),) * 2)}
    )

    def trips(by_time: bool) -> list[tuple[int, bool, str]]:
        entries = config_data(Path("/tmp/archive"))["api"]["realtime"]
        realtime = [{**entry, "match_by_time": by_time} for entry in entries]
        body = get(client(timetables, store, realtime=realtime), "/v1/lines/htm/tram/3/trips")
        return [(t["journey_number"], t["planned"], t["status"]) for t in body["trips"]]

    assert trips(False) == [(53001, True, "missing"), (99999, False, "ran")]
    assert trips(True) == [(53001, True, "ran")]


def test_line_without_realtime_data(timetables: Path) -> None:
    store = FakeStore()
    realtime = copy.deepcopy(api_settings().model_dump()["realtime"])
    realtime[0]["lines"] = ["htm/tram/3"]
    changes = {"no_realtime": ["htm/tram/4"], "realtime": realtime}
    body = get(
        client(timetables, store, **changes),
        "/v1/lines/htm/tram/4/trips",
        **{"from": "2026-10-07T07:00:00+02:00", "to": "2026-10-07T09:00:00+02:00"},
    )
    assert store.calls == []
    assert body["meta"]["line"]["realtime"] is False
    assert body["meta"]["data_until"] == {}
    assert [(t["journey_number"], t["status"]) for t in body["trips"]] == [(4001, "not_yet_due")]
    lines = get(client(timetables, **changes), "/v1/lines")["lines"]
    assert [line["realtime"] for line in lines] == [True, False]


def test_direction_filter(timetables: Path) -> None:
    params = {"from": "2026-10-07T05:00:00+02:00", "to": "2026-10-08T00:00:00+02:00"}
    test_client = client(timetables)
    outbound = get(test_client, "/v1/lines/htm/tram/3/trips", direction="outbound", **params)
    inbound = get(test_client, "/v1/lines/htm/tram/3/trips", direction="inbound", **params)
    assert [t["journey_number"] for t in outbound["trips"]] == [3001, 53001]
    assert [t["journey_number"] for t in inbound["trips"]] == [3002]


def test_a_day_without_trips_is_empty(timetables: Path) -> None:
    body = get(
        client(timetables),
        "/v1/lines/htm/tram/4/trips",
        **{"from": "2026-10-07T10:00:00+02:00", "to": "2026-10-07T12:00:00+02:00"},
    )
    assert body["trips"] == []
    assert body["meta"]["line"]["planning_numbers"] == ["4"]


def test_a_line_the_range_lacks_but_today_has_is_empty(timetables: Path) -> None:
    older = "NeTEx_HTM_Rail_20260924_20260928_old.xml.gz"
    text = SMALL.replace("2026-10-05T", "2026-09-28T").replace("2026-10-11T", "2026-10-04T")
    text = text.replace("<PublicCode>4</PublicCode>", "<PublicCode>40</PublicCode>")
    write_netex(timetables, text, older)
    with (timetables / "index.jsonl").open("a") as index:
        index.write(index_line(f"htm/{older}"))
    store = FakeStore()
    test_client = client(timetables, store, lines=["htm/tram/*"])
    params = {"from": "2026-10-02T10:00:00+02:00", "to": "2026-10-02T12:00:00+02:00"}
    body = get(test_client, "/v1/lines/htm/tram/4/trips", **params)
    assert body["trips"] == []
    assert body["meta"]["line"]["planning_numbers"] == ["4"]
    assert set(map(tuple, body["meta"]["timetable_files"].values())) == {()}
    # It can still have run: today's planning numbers are looked for in those days.
    assert any(call.startswith("observations HTM ['4']") for call in store.calls)
    assert get(test_client, "/v1/lines/htm/tram/40/trips", **params)["trips"] == []
    response = test_client.get("/v1/lines/htm/tram/99/trips", params=params)
    assert response.status_code == 404


@pytest.mark.parametrize(
    ("path", "status", "detail"),
    [
        ("/v1/lines/htm/bus/3/trips", 404, "line htm/bus/3 is not served"),
        ("/v1/lines/ret/tram/3/summary", 404, "line ret/tram/3 is not served"),
        ("/v1/lines/htm/tram/99/trips", 404, "line htm/tram/99 is not in the timetable"),
        ("/v1/lines/htm/tram/3/trips?from=2026-10-07T06:00:00", 422, "from has no UTC offset"),
        (
            "/v1/lines/htm/tram/3/trips?to=2026-10-07T06:00:00+02:00",
            422,
            "to is not an ISO 8601 time: '2026-10-07T06:00:00 02:00' (send '+' as %2B)",
        ),
        ("/v1/lines/htm/tram/3/trips?to=yesterday", 422, "to is not an ISO 8601 time"),
        (
            "/v1/lines/htm/tram/3/trips?from=2026-10-07T07:00:00Z&to=2026-10-07T06:00:00Z",
            422,
            "from is after to",
        ),
        (
            "/v1/lines/htm/tram/3/summary?from=2026-09-30T00:00:00Z&to=2026-10-07T00:00:01Z",
            422,
            "the range is longer than 7 days",
        ),
        ("/v1/lines/htm/tram/3/trips?from=0001-01-01T00:00:00Z", 422, "from is out of range"),
        ("/v1/lines/htm/tram/3/trips?to=9999-12-31T23:59:59Z", 422, "to is out of range"),
        (
            "/v1/lines/htm/tram/3/trips?from=2026-10-12T06:00:00Z&to=2026-10-12T07:00:00Z",
            503,
            "no timetable file of htm covers 2026-10-12",
        ),
    ],
)
def test_errors(timetables: Path, path: str, status: int, detail: str) -> None:
    response = client(timetables, lines=["htm/tram/*"]).get(path)
    assert response.status_code == status
    assert response.json()["detail"].startswith(detail)


def test_unknown_direction_is_refused(timetables: Path) -> None:
    response = client(timetables).get("/v1/lines/htm/tram/3/trips?direction=north")
    assert response.status_code == 422


def _times(value: Any, name: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _times(v, k)
    elif isinstance(value, list):
        for item in value:
            yield from _times(item, name)
    elif name in TIME_FIELDS and isinstance(value, str):
        yield name, value


def _trip_of(body: dict[str, Any]) -> Trip:
    departures = tuple(
        Departure(
            d["stop_code"],
            d["stop_name"],
            d["sequence"],
            None,
            None,
            d["delay_seconds"],
            d["event"],
            d["cancelled"],
        )
        for d in body["departures"]
    )
    return Trip(
        date.fromisoformat(body["operating_day"]),
        body["planning_number"],
        body["journey_number"],
        body["planned"],
        body["direction"],
        body["destination"],
        None,
        body["status"],
        departures,
    )


def _observed(minutes: list[int]) -> dict[TripKey, Observations]:
    found: dict[TripKey, Observations] = {}
    for i, minute in enumerate(minutes):
        journey = (3001, 53001, 3002, 9999)[i % 4]
        number = "53" if journey == 53001 else "3"
        at = local(7, 5, 0) + timedelta(minutes=minute)
        trip = key(journey, number)
        event = StopEvent(trip, "1001", 0, "DEPARTURE", at, minute * 7 - 300, at)
        old = found.get(trip, Observations())
        found[trip] = Observations((*old.events, event), (), (at, at))
    return found


@settings(max_examples=40, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.integers(0, 60 * 24),
    st.integers(0, 60 * 30),
    st.lists(st.integers(0, 60 * 20), max_size=6),
    st.integers(-60, 60 * 24),
)
def test_responses_follow_the_contract(
    timetables: Path, start: int, length: int, minutes: list[int], now_minute: int
) -> None:
    since = local(6, 22, 0) + timedelta(minutes=start)
    params = {
        "from": since.isoformat(),
        "to": (since + timedelta(minutes=length)).isoformat(),
    }
    now = local(7, 0, 0) + timedelta(minutes=now_minute)
    test_client = client(timetables, FakeStore(observed=_observed(minutes)), now=now)
    trips = get(test_client, "/v1/lines/htm/tram/3/trips", **params)
    summary = get(test_client, "/v1/lines/htm/tram/3/summary", **params)
    assert summary["meta"] == trips["meta"]
    expected = summarise([_trip_of(trip) for trip in trips["trips"]])
    assert [block["direction"] for block in summary["directions"]] == [
        block.direction for block in expected
    ]
    for block, wanted in zip(summary["directions"], expected, strict=True):
        assert block["trips"] == vars(wanted.trips)
        assert block["departures"] == vars(wanted.departures)
        assert block["delay_seconds"] == vars(wanted.delay_seconds)
    for name, value in _times(trips):
        assert OFFSET.match(value), (name, value)
    start_at = datetime.fromisoformat(trips["meta"]["from"])
    end_at = datetime.fromisoformat(trips["meta"]["to"])
    for trip in trips["trips"]:
        for departure in trip["departures"]:
            if departure["planned"] is not None:
                assert start_at <= datetime.fromisoformat(departure["planned"]) < end_at


def test_openapi_snapshot(timetables: Path) -> None:
    # A change to the contract fails here until the snapshot is updated in the same change.
    found = make_app(timetables).openapi()
    assert found == json.loads((FIXTURES / "openapi.json").read_text(encoding="utf-8"))


def test_a_partly_reported_line_shows_reported_trips_and_never_missing(timetables: Path) -> None:
    body = get(client(timetables, partial_realtime=["htm/tram/3"]), "/v1/lines/htm/tram/3/trips")
    assert body["meta"]["line"]["realtime"] is True
    assert body["meta"]["line"]["limitations"] == ["partly_reported"]
    assert [(t["journey_number"], t["status"]) for t in body["trips"]] == [(53001, "unknown")]
    store = FakeStore(observed={key(53001, "53"): Observations(seen=(local(7, 7, 0),) * 2)})
    reported = client(timetables, store, partial_realtime=["htm/tram/3"])
    body = get(reported, "/v1/lines/htm/tram/3/trips")
    assert [(t["journey_number"], t["status"]) for t in body["trips"]] == [(53001, "ran")]
