from collections.abc import Collection
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import config_data
from hypothesis import given
from hypothesis import strategies as st

from ov_reliability.config import ApiConfig, LinePattern
from ov_reliability.stats.line import (
    Conflict,
    find_conflicts,
    line_planning_numbers,
    plan_line,
    served_lines,
)
from ov_reliability.timetables.netex import (
    LOCAL,
    Journey,
    Line,
    Stop,
    StopProfile,
    TimetableFile,
    TimetableHeader,
)

DAY = date(2026, 10, 11)
ANF = {"A001": "1", "E001": "1", "X001": "1", "A027": "27"}
ANF_TOWNS = {"cxx-anf": {"Arnhem": ["A001"], "Ede": ["E001"], "Nijmegen": ["X001"]}}


def settings(**changes: Any) -> ApiConfig:
    names = ("htm", "uov", "cxx-anf")
    data = dict(config_data(Path("/tmp/archive"))["api"])
    data.update(
        lines=[f"{name}/*/*" for name in names],
        no_realtime=[f"{name}/*/*" for name in names],
        realtime=[],
        operators={name: {"name": name, "region": name} for name in names},
        # The shared test config names htm, which not every case serves.
        one_line=[],
    )
    data.update(changes)
    return ApiConfig.model_validate(data)


def timetable(numbers: dict[str, str], mode: str = "bus") -> TimetableFile:
    """One journey on DAY for every planning number, given with its public number."""
    header = TimetableHeader(
        "cxx", "ANF", "anf.xml.gz", datetime(2026, 10, 1, tzinfo=LOCAL), DAY, None
    )
    lines = {number: Line(public, mode, number, None) for number, public in numbers.items()}
    profile = StopProfile(None, None, (Stop(1, "1", "Arnhem, CS", 0, 0),))
    journeys = tuple(
        Journey(number, i, 0, 8 * 3600, 0, frozenset({DAY})) for i, number in enumerate(numbers)
    )
    return TimetableFile(header, lines, (profile,), journeys)


class Files:
    def __init__(self, *files: TimetableFile) -> None:
        self.files = list(files)

    def timetables(
        self, operator: str, day: date, series: Collection[str] | None = None
    ) -> list[TimetableFile]:
        return self.files


def numbers_by_line(api: ApiConfig, operator: str, file: TimetableFile) -> dict[Any, set[str]]:
    return {key: set(found) for key, found in served_lines(api, operator, [file]).items()}


def test_split_numbers_become_one_line_per_town() -> None:
    api = settings(towns=ANF_TOWNS)
    assert numbers_by_line(api, "cxx-anf", timetable(ANF)) == {
        ("bus", "1-arnhem"): {"A001"},
        ("bus", "1-ede"): {"E001"},
        ("bus", "1-nijmegen"): {"X001"},
        ("bus", "27"): {"A027"},
    }
    assert find_conflicts(api, "cxx-anf", [timetable(ANF)]) == []


def test_one_line_numbers_stay_merged() -> None:
    api = settings(one_line=["uov/U003", "uov/U103"])
    file = timetable({"U003": "3", "U103": "3"})
    assert numbers_by_line(api, "uov", file) == {("bus", "3"): {"U003", "U103"}}
    assert find_conflicts(api, "uov", [file]) == []


def test_unconfigured_shared_number_is_a_conflict() -> None:
    api = settings()
    file = timetable({"A001": "1", "E001": "1", "A027": "27"})
    found = find_conflicts(api, "cxx-anf", [file])
    assert found == [Conflict("cxx-anf", "bus", "1", ("A001", "E001"))]
    assert str(found[0]) == (
        "cxx-anf bus 1 is shared by A001, E001: give each a town in [api.towns] "
        "or list them in one_line"
    )
    assert numbers_by_line(api, "cxx-anf", file) == {("bus", "27"): {"A027"}}


def test_partly_configured_shared_number_is_a_conflict() -> None:
    api = settings(towns={"cxx-anf": {"Arnhem": ["A001"]}})
    file = timetable({"A001": "1", "E001": "1"})
    assert find_conflicts(api, "cxx-anf", [file]) == [
        Conflict("cxx-anf", "bus", "1", ("A001", "E001"))
    ]
    assert served_lines(api, "cxx-anf", [file]) == {}
    for code in ("1", "1-arnhem"):
        with pytest.raises(ValueError, match="cxx-anf bus 1 is shared by A001, E001"):
            plan_line(api, Files(file), "cxx-anf", "bus", code, [DAY])


def test_new_variant_of_a_one_line_number_is_a_conflict() -> None:
    api = settings(one_line=["htm/2", "htm/42"])
    file = timetable({"2": "2", "42": "2", "43": "2"}, mode="tram")
    assert find_conflicts(api, "htm", [file]) == [Conflict("htm", "tram", "2", ("2", "42", "43"))]
    assert served_lines(api, "htm", [file]) == {}


def test_ignored_numbers_do_not_conflict() -> None:
    api = settings(ignore_planning_numbers=["htm/53"])
    file = timetable({"3": "3", "53": "3"}, mode="tram")
    assert find_conflicts(api, "htm", [file]) == []
    assert numbers_by_line(api, "htm", file) == {("tram", "3"): {"3"}}


def test_unserved_shared_number_is_no_conflict() -> None:
    api = settings(lines=["cxx-anf/bus/27"])
    assert find_conflicts(api, "cxx-anf", [timetable({"A001": "1", "E001": "1"})]) == []


def test_two_public_numbers_with_one_line_code_are_a_conflict() -> None:
    api = settings(towns={"cxx-anf": {"Ede": ["E001"]}})
    file = timetable({"E001": "1", "R100": "1-ede", "A027": "27"})
    found = find_conflicts(api, "cxx-anf", [file])
    assert [str(conflict) for conflict in found] == [
        "cxx-anf bus line code 1-ede is made by different public numbers: E001, R100"
    ]
    assert numbers_by_line(api, "cxx-anf", file) == {("bus", "27"): {"A027"}}
    with pytest.raises(ValueError, match="line code 1-ede"):
        plan_line(api, Files(file), "cxx-anf", "bus", "1-ede", [DAY])


@pytest.mark.parametrize("key", ["lines", "no_realtime", "partial_realtime", "limitations"])
def test_pattern_naming_a_split_number_is_a_conflict(key: str) -> None:
    pattern = "cxx-anf/bus/4"
    changes: dict[str, Any] = {key: [pattern]}
    if key == "limitations":
        changes = {key: [{"reason": "event_service", "lines": [pattern]}]}
    elif key in ("no_realtime", "partial_realtime"):
        changes.setdefault("no_realtime", [])
        changes["realtime"] = [{"lines": ["cxx-anf/*/*"], "recorder": "c", "topics": ["/t"]}]
        changes["lines"] = ["cxx-anf/*/*"]
    elif key == "lines":
        changes["no_realtime"] = [pattern]
    api = settings(towns={"cxx-anf": {"Arnhem": ["A004"]}}, **changes)
    file = timetable({"A004": "4"})
    found = find_conflicts(api, "cxx-anf", [file])
    assert found == [Conflict("cxx-anf", "bus", "4", ("A004",), pattern=LinePattern.parse(pattern))]
    assert str(found[0]) == ("cxx-anf/bus/4 in the config names a split number: use its town codes")
    assert served_lines(api, "cxx-anf", [file]) == {}


def test_plan_line_takes_only_its_towns_trips() -> None:
    plan = plan_line(
        settings(towns=ANF_TOWNS), Files(timetable(ANF)), "cxx-anf", "bus", "1-ede", [DAY]
    )
    assert [trip.planning_number for trip in plan.planned] == ["E001"]
    assert plan.numbers == {"E001"}
    assert plan.timetable_files == {DAY: ("anf.xml.gz",)}


def test_line_planning_numbers_go_by_line_code() -> None:
    api = settings(towns=ANF_TOWNS)
    file = timetable(ANF)
    assert line_planning_numbers(api, file, "cxx-anf", "bus", "1-ede") == {"E001"}
    assert line_planning_numbers(api, file, "cxx-anf", "bus", "1") == set()
    assert line_planning_numbers(api, file, "cxx-anf", "tram", "27") == set()


def test_feed_numbers_keep_every_number_of_the_source() -> None:
    api = settings(
        towns=ANF_TOWNS,
        no_realtime=[],
        realtime=[{"lines": ["cxx-anf/*/*"], "recorder": "c", "topics": ["/t"]}],
        lines=["cxx-anf/*/*"],
        ignore_planning_numbers=["cxx-anf/A960"],
    )
    file = timetable({**ANF, "A960": "960"})
    plan = plan_line(api, Files(file), "cxx-anf", "bus", "1-ede", [DAY])
    assert plan.feed_numbers == {"A001", "E001", "X001", "A027", "A960"}


NUMBERS = ["1", "2", "3", "4", "5", "6"]


@given(
    publics=st.dictionaries(st.sampled_from(NUMBERS), st.sampled_from(["1", "2", "1-ede"])),
    towns=st.dictionaries(st.sampled_from(NUMBERS), st.sampled_from(["Ede", "Arnhem"])),
    one_line=st.sets(st.sampled_from(NUMBERS)),
    ignored=st.sets(st.sampled_from(NUMBERS)),
)
def test_every_served_number_is_in_exactly_one_line(
    publics: dict[str, str], towns: dict[str, str], one_line: set[str], ignored: set[str]
) -> None:
    grouped_towns: dict[str, list[str]] = {}
    for number, town in towns.items():
        if number not in ignored:
            grouped_towns.setdefault(town, []).append(number)
    api = settings(
        towns={"htm": grouped_towns},
        one_line=[f"htm/{number}" for number in one_line - ignored - towns.keys()],
        ignore_planning_numbers=[f"htm/{number}" for number in ignored],
    )
    file = timetable(publics)
    lines = served_lines(api, "htm", [file])
    conflicts = find_conflicts(api, "htm", [file])
    for number in publics.keys() - ignored:
        in_lines = sum(number in found for found in lines.values())
        in_conflicts = sum(number in conflict.planning_numbers for conflict in conflicts)
        assert in_lines + in_conflicts == 1
