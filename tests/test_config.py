import copy
import re
from datetime import time
from pathlib import Path
from typing import Any

import pytest
from conftest import config_data
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from ov_reliability.config import (
    ApiConfig,
    Config,
    LinePattern,
    LoaderConfig,
    TimetablesConfig,
    feed_recorder,
    load_api_config,
    load_config,
    load_days_config,
    load_loader_config,
    load_monitor_config,
    load_timetables_config,
)

REPO_ROOT = Path(__file__).parents[1]


def test_repository_config_is_valid() -> None:
    config = load_config(REPO_ROOT / "config.toml")
    assert config.archive.retention_days == 60
    assert config.monitoring.service_hours == (time(6, 0), time(0, 0))
    assert "/RIG/KV6posinfo" in config.source.topics
    timetables = load_timetables_config(REPO_ROOT / "config.toml")
    assert timetables.check_minutes == 60
    assert "htm" in timetables.operators
    loader = load_loader_config(REPO_ROOT / "config.toml")
    assert loader.data_owners == ("HTM", "GVB", "RET", "CXX", "EBS")
    assert [archive.recorder for archive in loader.archives] == ["collector", "collector-siri"]
    api = load_api_config(REPO_ROOT / "config.toml")
    assert api.lines == (
        LinePattern("htm", "*", "*"),
        LinePattern("gvb", "tram", "*"),
        LinePattern("gvb", "bus", "*"),
        LinePattern("gvb", "metro", "*"),
        LinePattern("ret", "*", "*"),
        LinePattern("uov", "bus", "*"),
        LinePattern("uov", "tram", "*"),
        LinePattern("cxx-aml", "*", "*"),
        LinePattern("cxx-anf", "*", "*"),
        LinePattern("cxx-gooi", "*", "*"),
        LinePattern("cxx-hlm-ijm", "*", "*"),
        LinePattern("cxx-hwgo", "*", "*"),
        LinePattern("cxx-nhn", "*", "*"),
        LinePattern("cxx-sre", "*", "*"),
        LinePattern("cxx-zld", "*", "*"),
        LinePattern("ebs-hgl-str", "*", "*"),
        LinePattern("ebs-vpr", "*", "*"),
        LinePattern("ebs-zw", "*", "*"),
        LinePattern("ebs-ijv", "*", "*"),
    )
    assert api.realtime_for("gvb", "bus", "461") is None
    assert api.realtime_for("ret", "bus", "701") is None
    assert api.timetables_of("uov") == ("cxx", frozenset({"UBI"}))
    assert api.timetables_of("htm") == ("htm", None)
    assert api.timetables_of("cxx-aml") == ("cxx", frozenset({"AML"}))
    # AML 149 and 164 publish nothing; AML Flex is on demand (decision 149).
    assert api.realtime_for("cxx-aml", "bus", "149") is None
    assert api.realtime_for("cxx-aml", "bus", "300") is not None
    assert api.ignored("cxx-aml") == {"M149", "M163", "M164"}
    # Decision 152: Haarlem 4 and 9 publish nothing; Gooi OV-op-Maat is on demand.
    assert api.realtime_for("cxx-hlm-ijm", "bus", "4") is None
    assert api.timetables_of("cxx-zld") == ("cxx", frozenset({"ZLD"}))
    assert api.ignored("cxx-gooi") == {"F506"}
    # Decision 154, 160: Arriva runs part of ANF 383 unreported; Texelhopper is on demand.
    assert not api.silence_is_missing("cxx-anf", "bus", "383")
    assert api.realtime_for("cxx-anf", "bus", "383") is not None
    assert api.realtime_for("cxx-anf", "bus", "1-ede") is not None
    # Decisions 161-163: ANF's shared numbers are a line per town; only 4 Ede is partly reported.
    assert api.line_code("cxx-anf", "E001", "1") == "1-ede"
    assert api.line_code("cxx-anf", "X007", "7") == "7-nijmegen"
    towns = api.towns["cxx-anf"]
    assert {town: len(numbers) for town, numbers in towns.items()} == {
        "Arnhem": 10,
        "Ede": 4,
        "Nijmegen": 10,
    }
    assert not api.ignored("cxx-anf") & {n for numbers in towns.values() for n in numbers}
    assert not api.silence_is_missing("cxx-anf", "bus", "4-ede")
    assert api.silence_is_missing("cxx-anf", "bus", "4-arnhem")
    assert api.silence_is_missing("cxx-anf", "bus", "4-nijmegen")
    assert "H928" in api.ignored("cxx-nhn")
    # Decision 158: silent EBS lines, on-demand hoppers.
    assert api.timetables_of("ebs-zw") == ("ebs", frozenset({"ZW"}))
    assert not api.silence_is_missing("ebs-zw", "bus", "67")
    assert api.realtime_for("ebs-zw", "bus", "414") is None
    assert api.realtime_for("ebs-zw", "bus", "305") is not None
    assert api.ignored("ebs-vpr") == {"2903"}
    # Decision 169: IJV's town lines, school lines without live data, partly reported lines.
    assert api.timetables_of("ebs-ijv") == ("ebs", frozenset({"IJV"}))
    assert api.line_code("ebs-ijv", "4001", "1") == "1-harderwijk"
    assert api.line_code("ebs-ijv", "4911", "11") == "11-lelystad"
    assert api.line_code("ebs-ijv", "4030", "30") == "30"
    assert sum(len(numbers) for numbers in api.towns["ebs-ijv"].values()) == 50
    assert api.realtime_for("ebs-ijv", "bus", "619") is None
    assert api.realtime_for("ebs-ijv", "bus", "671") is not None
    assert not api.silence_is_missing("ebs-ijv", "bus", "11-zwolle")
    assert api.silence_is_missing("ebs-ijv", "bus", "11-kampen")
    sneltram = api.realtime_for("uov", "tram", "20")
    assert sneltram is not None
    assert sneltram.topics == ("/IVU/KV6posinfo", "/CXX/KV17cvlinfo")
    metro = api.realtime_for("gvb", "metro", "52")
    assert metro is not None
    assert metro.recorder == "collector-siri"
    # Only the SIRI metro has journey numbers that can't identify a planned trip (decision 096).
    assert metro.match_by_time
    assert not sneltram.match_by_time
    assert ("htm", "54") in api.ignore_planning_numbers
    assert api.is_one_line("uov", "U103")
    assert api.is_one_line("htm", "96")
    assert not api.is_one_line("htm", "3")
    assert api.limitations_for("ret", "tram", "12") == ["event_service"]
    assert api.limitations_for("gvb", "tram", "5") == ["unreliable_vehicles"]


def test_days_section(tmp_path: Path) -> None:
    assert load_days_config(REPO_ROOT / "config.toml").compute_after == time(9)
    path = tmp_path / "config.toml"
    path.write_text('[days]\ncompute_after = "9 am"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="HH:MM"):
        load_days_config(path)
    path.write_text("[api]\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"no \[days\] section"):
        load_days_config(path)


def test_monitor_section() -> None:
    monitor = load_monitor_config(REPO_ROOT / "config.toml")
    api = load_api_config(REPO_ROOT / "config.toml")
    assert [(feed.name, feed_recorder(api, feed)) for feed in monitor.feeds] == [
        ("htm", "collector"),
        ("ret", "collector"),
        ("gvb", "collector"),
        ("gvb-metro", "collector-siri"),
        ("uov-bus", "collector"),
        ("uov-tram", "collector"),
        ("cxx-aml", "collector"),
        ("cxx-anf", "collector"),
        ("cxx-gooi", "collector"),
        ("cxx-hlm-ijm", "collector"),
        ("cxx-hwgo", "collector"),
        ("cxx-nhn", "collector"),
        ("cxx-sre", "collector"),
        ("cxx-zld", "collector"),
        ("ebs-hgl-str", "collector"),
        ("ebs-vpr", "collector"),
        ("ebs-zw", "collector"),
        ("ebs-ijv", "collector"),
    ]
    siri = load_config(REPO_ROOT / "config.siri.toml").monitoring.service_hours
    assert {s.recorder: s.service_hours for s in monitor.data} == {
        "collector": None,
        "collector-siri": siri,
    }


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (
            'lines = ["uov/tram/*"]\n\n[[monitor',
            'lines = ["uov/tram/20"]\n\n[[monitor',
            "exactly one",
        ),
        ('lines = ["uov/tram/*"]\n\n[[monitor', 'lines = ["uov/*/*"]\n\n[[monitor', "exactly one"),
        ('"gvb/bus/*"]\n\n[[monitor', '"gvb/bus/*", "htm/bus/1"]\n\n[[monitor', "one operator"),
        ('lines = ["gvb/metro/*"]\n\n[[monitor', 'lines = ["gvb/*/*"]\n\n[[monitor', "exactly one"),
        ('recorder = "collector-siri"\n# SIRI', 'recorder = "other"\n# SIRI', "every recorder"),
        ('days_due = "12:00"', 'days_due = "noon"', "HH:MM"),
        ('ping_url = "https', 'ping_url = "http', "ping_url"),
    ],
)
def test_invalid_monitor_sections_are_refused(
    tmp_path: Path, old: str, new: str, message: str
) -> None:
    text = (REPO_ROOT / "config.toml").read_text(encoding="utf-8")
    assert text.count(old) == 1
    path = tmp_path / "config.toml"
    path.write_text(text.replace(old, new), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_monitor_config(path)


def test_missing_monitor_section_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[api]\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"no \[monitor\] section"):
        load_monitor_config(path)


def test_siri_config_is_valid() -> None:
    config = load_config(REPO_ROOT / "config.siri.toml")
    assert config.source.endpoint.endswith(":7666")
    assert config.monitoring.watched_topics == ("/GVB/EstimatedTimetableDelivery",)
    assert config.monitoring.service_hours == (time(7, 30), time(0, 30))


def test_load_config_reads_toml(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
[source]
endpoint = "tcp://example:1"
topics = ["/RIG/KV6posinfo"]

[archive]
directory = "/data/archive"
retention_days = 7
flush_seconds = 5
disk_warning_gb = 10

[monitoring]
service_hours = ["06:00", "00:00"]
topic_silence_minutes = 15
restart_silence_minutes = 10
watched_topics = ["/RIG/KV6posinfo"]

[timetables]
base_url = "https://example.org/netex/"
operators = ["gvb", "htm"]
directory = "/data/timetables"
check_minutes = 60
timeout_seconds = 30
disk_warning_gb = 0
""",
        encoding="utf-8",
    )
    config = load_config(path)
    assert config.source.topics == ("/RIG/KV6posinfo",)
    assert config.archive.directory == Path("/data/archive")
    assert config.archive.retention_days == 7
    timetables = load_timetables_config(path)
    assert timetables.operators == ("gvb", "htm")
    assert timetables.directory == Path("/data/timetables")


def test_repo_config_watches_the_kv6_topics() -> None:
    config = load_config(REPO_ROOT / "config.toml")
    kv6 = {topic for topic in config.source.topics if topic.endswith("/KV6posinfo")}
    assert len(kv6) == 8
    assert set(config.monitoring.watched_topics) == kv6


@pytest.mark.parametrize(
    ("watched", "message"),
    [
        ([], "at least 1"),
        (["/RIG/KV6posinfo", "/RIG/KV6posinfo"], "unique"),
        (["/HTM/KV6posinfo"], "'/HTM/KV6posinfo' is not in source.topics"),
    ],
)
def test_invalid_watched_topics_are_rejected(watched: list[str], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Config.model_validate(_with(("monitoring", "watched_topics"), watched))


def test_missing_watched_topics_is_an_error() -> None:
    data = copy.deepcopy(config_data(Path("/tmp/archive")))
    del data["monitoring"]["watched_topics"]
    with pytest.raises(ValidationError, match="watched_topics"):
        Config.model_validate(data)


def _with(path: tuple[str, str], value: Any) -> dict[str, Any]:
    data = copy.deepcopy(config_data(Path("/tmp/archive")))
    data[path[0]][path[1]] = value
    return data


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("archive", "retention_days"), 0),
        (("archive", "flush_seconds"), 0),
        (("archive", "disk_warning_gb"), -1),
        (("source", "topics"), []),
        (("source", "topics"), ["/RIG/KV6posinfo", "/RIG/KV6posinfo"]),
        (("source", "topics"), [""]),
        (("source", "endpoint"), ""),
        (("monitoring", "service_hours"), ["6am", "00:00"]),
        (("monitoring", "service_hours"), ["06:00"]),
        (("monitoring", "topic_silence_minutes"), 0),
        (("monitoring", "restart_silence_minutes"), 0),
        (("archive", "unexpected"), 1),
    ],
)
def test_invalid_values_are_rejected(path: tuple[str, str], value: Any) -> None:
    with pytest.raises(ValidationError):
        Config.model_validate(_with(path, value))


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        load_config(tmp_path / "nope.toml")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("base_url", "http://example.org/netex/"),
        ("base_url", "https://example.org/netex"),
        ("operators", []),
        ("operators", ["gvb", "gvb"]),
        ("operators", ["GVB"]),
        ("operators", ["../gvb"]),
        ("check_minutes", 14),
        ("timeout_seconds", 0),
        ("disk_warning_gb", -1),
        ("unexpected", 1),
    ],
)
def test_invalid_timetables_values_are_rejected(key: str, value: Any) -> None:
    data = copy.deepcopy(config_data(Path("/tmp/archive"))["timetables"])
    data[key] = value
    with pytest.raises(ValidationError):
        TimetablesConfig.model_validate(data)


def test_bad_timetables_section_does_not_stop_the_collector() -> None:
    data = copy.deepcopy(config_data(Path("/tmp/archive")))
    data["timetables"]["operators"] = ["GVB"]
    Config.model_validate(data)


def test_missing_timetables_section_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[source]\nendpoint = "x"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="timetables"):
        load_timetables_config(path)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("data_owners", []),
        ("data_owners", ["htm"]),
        ("data_owners", ["HTM", "HTM"]),
        ("window_days", 0),
        ("poll_seconds", 0),
        ("archives", []),
        ("archives", [{"recorder": "Collector", "directory": "/data/archive"}]),
        (
            "archives",
            [
                {"recorder": "collector", "directory": "/data/a"},
                {"recorder": "collector", "directory": "/data/b"},
            ],
        ),
        ("unexpected", 1),
    ],
)
def test_invalid_loader_values_are_rejected(key: str, value: Any) -> None:
    data = copy.deepcopy(config_data(Path("/tmp/archive"))["loader"])
    data[key] = value
    with pytest.raises(ValidationError):
        LoaderConfig.model_validate(data)


def test_missing_loader_section_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[source]\nendpoint = "x"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="loader"):
        load_loader_config(path)


def _api(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = copy.deepcopy(config_data(Path("/tmp/archive"))["api"])
    data.update(changes)
    return data


def test_api_section_parses_patterns() -> None:
    api = ApiConfig.model_validate(_api(lines=["htm/tram/3", "htm/*/*"]))
    assert api.lines == (LinePattern("htm", "tram", "3"), LinePattern("htm", "*", "*"))
    assert str(api.lines[1]) == "htm/*/*"
    assert api.no_realtime == (LinePattern("gvb", "ferry", "*"),)
    assert api.realtime[0].lines == (LinePattern("htm", "*", "*"),)


def test_no_realtime_may_carve_out_of_a_realtime_entry() -> None:
    # Widening to all of HTM: the realtime entry covers htm/*/*, the ferries have none.
    ApiConfig.model_validate(_api(lines=["htm/*/*"], no_realtime=["htm/ferry/*"]))


BAD_PATTERNS = [
    "htm/tram",
    "htm/tram/3/4",
    "*/tram/3",
    "HTM/tram/3",
    "htm/Tram/3",
    "htm/tram/",
    "htm//3",
    "htm/tram/3 ",
    "htm/tram/3*",
    "",
]


@pytest.mark.parametrize("pattern", BAD_PATTERNS)
@pytest.mark.parametrize("key", ["lines", "no_realtime"])
def test_bad_line_patterns_are_refused(key: str, pattern: str) -> None:
    with pytest.raises(ValidationError, match="operator/mode/code"):
        ApiConfig.model_validate(_api(**{key: [pattern]}))


@pytest.mark.parametrize("pattern", BAD_PATTERNS)
def test_bad_realtime_patterns_are_refused(pattern: str) -> None:
    data = _api()
    data["realtime"][0]["lines"] = [pattern]
    with pytest.raises(ValidationError, match="operator/mode/code"):
        ApiConfig.model_validate(data)


@pytest.mark.parametrize("entry", ["htm", "htm/", "/54", "htm/5/4", "HTM/54", "htm/5 4", 54])
def test_bad_ignored_planning_numbers_are_refused(entry: object) -> None:
    with pytest.raises(ValidationError, match="operator/number"):
        ApiConfig.model_validate(_api(ignore_planning_numbers=[entry]))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("default_range_minutes", 0),
        ("max_range_days", 0),
        ("missing_after_minutes", 0),
        ("feed_gap_minutes", 0),
        ("busiest_lines", 0),
        ("default_limits", [60, -60]),
        ("default_limits", list(range(11))),
        ("lines", []),
        ("unexpected", 1),
    ],
)
def test_invalid_api_values_are_refused(key: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        ApiConfig.model_validate(_api(**{key: value}))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("lines", []),
        ("recorder", "Collector"),
        ("topics", []),
        ("topics", [""]),
        ("topics", ["/RIG/KV6posinfo", "/RIG/KV6posinfo"]),
    ],
)
def test_invalid_realtime_values_are_refused(key: str, value: Any) -> None:
    data = _api()
    data["realtime"][0][key] = value
    with pytest.raises(ValidationError):
        ApiConfig.model_validate(data)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            {"lines": ["ret/tram/3"]},
            "ret/tram/3 is in no [[api.realtime]] entry nor in no_realtime",
        ),
        ({"lines": ["gvb/*/*"]}, "gvb/*/* is in no [[api.realtime]] entry nor in no_realtime"),
        ({"no_realtime": ["htm/tram/*"]}, "htm/tram/3 is in an [[api.realtime]] entry and in"),
    ],
)
def test_every_line_has_exactly_one_kind_of_source(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=re.escape(message)):
        ApiConfig.model_validate(_api(**changes))


def test_a_line_without_realtime_data_is_served() -> None:
    ApiConfig.model_validate(_api(lines=["htm/tram/3", "gvb/ferry/902"]))


def test_limitations_are_found_per_line() -> None:
    api = ApiConfig.model_validate(
        _api(
            lines=["htm/*/*"],
            limitations=[
                {"reason": "unreliable_vehicles", "lines": ["htm/tram/3"]},
                {"reason": "event_service", "lines": ["htm/tram/*"]},
                {"reason": "event_service", "lines": ["htm/tram/3"]},
            ],
        )
    )
    assert api.limitations_for("htm", "tram", "3") == ["event_service", "unreliable_vehicles"]
    assert api.limitations_for("htm", "bus", "1") == []


def test_unknown_limitation_reason_is_refused() -> None:
    entry = {"reason": "weird", "lines": ["htm/tram/3"]}
    with pytest.raises(ValidationError, match="Input should be 'event_service'"):
        ApiConfig.model_validate(_api(lines=["htm/*/*"], limitations=[entry]))


def test_a_limitation_of_an_unserved_line_is_refused() -> None:
    entry = {"reason": "event_service", "lines": ["gvb/tram/5"]}
    with pytest.raises(ValidationError, match="gvb/tram/5 is not served"):
        ApiConfig.model_validate(_api(lines=["htm/*/*"], limitations=[entry]))


def test_a_partly_reported_line_has_realtime_and_names_it() -> None:
    api = ApiConfig.model_validate(_api(lines=["htm/*/*"], partial_realtime=["htm/bus/*"]))
    assert api.realtime_for("htm", "bus", "21") is not None
    assert not api.silence_is_missing("htm", "bus", "21")
    assert api.silence_is_missing("htm", "tram", "3")
    assert api.limitations_for("htm", "bus", "21") == ["partly_reported"]
    assert api.limitations_for("htm", "tram", "3") == []


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"partial_realtime": ["htm/bus/*"]}, "htm/bus/* is not served"),
        (
            {"lines": ["htm/*/*"], "no_realtime": ["htm/bus/*"], "partial_realtime": ["htm/bus/1"]},
            "htm/bus/1 is partly reported and in no_realtime",
        ),
    ],
)
def test_a_wrong_partly_reported_line_is_refused(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=re.escape(message)):
        ApiConfig.model_validate(_api(**changes))


def _with_towns(towns: dict[str, dict[str, list[str]]], **changes: Any) -> ApiConfig:
    operators = {
        "htm": {"name": "HTM", "region": "Den Haag"},
        "cxx-anf": {"name": "Transdev", "region": "Arnhem-Nijmegen"},
    }
    data = _api(
        lines=["htm/*/*", "cxx-anf/*/*"],
        no_realtime=["cxx-anf/*/*"],
        operators=operators,
        towns=towns,
        **changes,
    )
    return ApiConfig.model_validate(data)


TOWNS = {"cxx-anf": {"Arnhem": ["A001"], "Berg en Dal": ["X099"]}}


def test_line_code_adds_the_town() -> None:
    api = _with_towns(TOWNS)
    assert api.line_code("cxx-anf", "A001", "1") == "1-arnhem"
    assert api.line_code("cxx-anf", "X099", "9") == "9-berg-en-dal"
    assert api.line_code("cxx-anf", "A027", "27") == "27"
    assert api.line_code("htm", "A001", "1") == "1"
    assert api.town_of("cxx-anf", "X099") == "Berg en Dal"
    assert api.town_of("htm", "A001") is None


def test_line_label_reverses_line_code() -> None:
    api = _with_towns(TOWNS)
    assert api.line_label("cxx-anf", "1-arnhem") == ("1", "Arnhem")
    assert api.line_label("cxx-anf", "9-berg-en-dal") == ("9", "Berg en Dal")
    assert api.line_label("cxx-anf", "27") == ("27", None)
    assert api.line_label("cxx-anf", "1-ede") == ("1-ede", None)
    assert api.line_label("htm", "1-arnhem") == ("1-arnhem", None)


def test_line_label_takes_the_longest_town() -> None:
    api = _with_towns({"cxx-anf": {"Dal": ["A001"], "Berg en Dal": ["X099"]}})
    assert api.line_label("cxx-anf", "9-berg-en-dal") == ("9", "Berg en Dal")


def test_one_line_planning_numbers() -> None:
    api = ApiConfig.model_validate(_api(one_line=["htm/2"]))
    assert api.is_one_line("htm", "2")
    assert not api.is_one_line("htm", "3")
    assert not api.is_one_line("ret", "2")
    assert not ApiConfig.model_validate(_api()).is_one_line("htm", "2")


def test_bad_one_line_entries_are_refused() -> None:
    with pytest.raises(ValidationError, match=r"one_line.*operator/number"):
        ApiConfig.model_validate(_api(one_line=["htm"]))


def test_refuses_a_planning_number_under_two_towns() -> None:
    with pytest.raises(ValidationError, match="cxx-anf/A001 is under two towns"):
        _with_towns({"cxx-anf": {"Arnhem": ["A001"], "Ede": ["A001"]}})


def test_refuses_towns_of_an_unserved_operator() -> None:
    with pytest.raises(ValidationError, match="towns of unserved operator 'ret'"):
        _with_towns({"ret": {"Rotterdam": ["1"]}})


def test_refuses_a_town_for_an_ignored_planning_number() -> None:
    with pytest.raises(ValidationError, match="cxx-anf/A001 of town 'Arnhem' is ignored"):
        _with_towns(TOWNS, ignore_planning_numbers=["cxx-anf/A001"])


def test_refuses_two_towns_with_one_slug() -> None:
    with pytest.raises(ValidationError, match="cxx-anf towns 'Den Haag' and 'den haag'"):
        _with_towns({"cxx-anf": {"Den Haag": ["A001"], "den haag": ["A002"]}})


@pytest.mark.parametrize("town", ["Arnhem/Zuid", "A*", " "])
def test_refuses_a_town_that_cannot_be_part_of_a_code(town: str) -> None:
    with pytest.raises(ValidationError, match=re.escape(f"cxx-anf town {town!r}")):
        _with_towns({"cxx-anf": {town: ["A001"]}})


def test_refuses_a_planning_number_with_a_town_and_in_one_line() -> None:
    message = "cxx-anf/A001 of town 'Arnhem' is in one_line"
    with pytest.raises(ValidationError, match=message):
        _with_towns(TOWNS, one_line=["cxx-anf/A001"])


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ("ret/1", "one_line entry of unserved operator 'ret'"),
        ("htm/54", "htm/54 is in one_line and ignored"),
    ],
)
def test_refuses_a_one_line_entry_that_cannot_apply(entry: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _with_towns({}, one_line=[entry], ignore_planning_numbers=["htm/54"])


@pytest.mark.parametrize("number", ["cxx-anf/A001", "A001 ", "A001\n", "A 001", ""])
def test_refuses_a_town_number_that_is_not_a_plain_planning_number(number: str) -> None:
    message = f"cxx-anf town 'Arnhem': {number!r} is not a planning number"
    with pytest.raises(ValidationError, match=re.escape(message)):
        _with_towns({"cxx-anf": {"Arnhem": [number]}})


def test_overlapping_realtime_entries_are_refused() -> None:
    data = _api()
    data["realtime"].append(
        {"lines": ["htm/tram/*"], "recorder": "collector", "topics": ["/RIG/KV6posinfo"]}
    )
    with pytest.raises(ValidationError, match=re.escape("htm/*/* and htm/tram/* overlap")):
        ApiConfig.model_validate(data)


PARTS = st.sampled_from(["tram", "bus", "*"]), st.sampled_from(["3", "4", "*"])
PATTERNS = st.builds(LinePattern, st.sampled_from(["htm", "ret"]), *PARTS)
# "other" stands for every mode or code no pattern names.
LINES = [
    LinePattern(operator, mode, code)
    for operator in ("htm", "ret")
    for mode in ("tram", "bus", "other")
    for code in ("3", "4", "other")
]


@given(PATTERNS, PATTERNS)
def test_covers_and_overlaps_agree_with_the_lines_matched(a: LinePattern, b: LinePattern) -> None:
    in_a = {line for line in LINES if a.covers(line)}
    in_b = {line for line in LINES if b.covers(line)}
    assert a.covers(b) == (in_b <= in_a)
    assert a.overlaps(b) == bool(in_a & in_b) == b.overlaps(a)


def _repo_config_with(tmp_path: Path, *changes: tuple[str, str]) -> Path:
    text = (REPO_ROOT / "config.toml").read_text(encoding="utf-8")
    for old, new in changes:
        assert old in text
        text = text.replace(old, new, 1)
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_api_line_operator_must_have_timetables(tmp_path: Path) -> None:
    path = _repo_config_with(
        tmp_path,
        ('lines = [\n  "htm/*/*",', 'lines = [\n  "abc/bus/1", "htm/*/*",'),
        ("no_realtime = [\n", 'no_realtime = ["abc/*/*",\n'),
        ("[api.operators]\n", '[api.operators]\nabc = { name = "ABC", region = "Abc" }\n'),
    )
    with pytest.raises(ValueError, match=re.escape("abc/bus/1: operator not in [timetables]")):
        load_api_config(path)


def test_api_operator_part_must_have_timetables(tmp_path: Path) -> None:
    path = _repo_config_with(tmp_path, ('timetables = "cxx"', 'timetables = "abc"'))
    with pytest.raises(ValueError, match=re.escape("uov/bus/*: operator not in [timetables]")):
        load_api_config(path)


@pytest.mark.parametrize(
    "operators",
    [
        {"Uov": {"name": "U-OV", "region": "Utrecht", "timetables": "cxx", "series": ["UBI"]}},
        {"uov": {"name": "U-OV", "region": "Utrecht", "timetables": "cxx", "series": []}},
        {"uov": {"name": "U-OV", "region": "Utrecht", "timetables": "../cxx", "series": ["UBI"]}},
    ],
)
def test_bad_operators_are_rejected(operators: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ApiConfig.model_validate(_api(operators={**_api()["operators"], **operators}))


def test_every_served_operator_needs_a_name() -> None:
    with pytest.raises(ValidationError, match="gvb"):
        ApiConfig.model_validate(
            _api(
                lines=["htm/*/*", "gvb/*/*"],
                no_realtime=["gvb/*/*"],
                operators={"htm": {"name": "HTM", "region": "Den Haag"}},
            )
        )


def test_operator_defaults_to_its_own_timetables() -> None:
    api = ApiConfig.model_validate(
        _api(
            operators={
                "htm": {"name": "HTM", "region": "Den Haag"},
                "uov": {
                    "name": "U-OV",
                    "region": "Utrecht",
                    "timetables": "cxx",
                    "series": ["UBI"],
                },
            }
        )
    )
    assert api.timetables_of("htm") == ("htm", None)
    assert api.timetables_of("uov") == ("cxx", frozenset({"UBI"}))


@pytest.mark.parametrize("missing", ["name", "region"])
def test_operator_name_and_region_are_required(missing: str) -> None:
    entry = {"name": "HTM", "region": "Den Haag"}
    del entry[missing]
    with pytest.raises(ValidationError, match=missing):
        ApiConfig.model_validate(_api(operators={"htm": entry}))


def test_api_recorder_must_be_loaded(tmp_path: Path) -> None:
    path = _repo_config_with(tmp_path, ('recorder = "collector"\ntopics', 'recorder = "x"\ntopics'))
    with pytest.raises(ValueError, match=re.escape("recorder 'x' is not in [[loader.archives]]")):
        load_api_config(path)


@pytest.mark.parametrize("section", ["api", "timetables", "loader"])
def test_api_needs_its_sections(tmp_path: Path, section: str) -> None:
    kept = []
    skipping = False
    for line in (REPO_ROOT / "config.toml").read_text(encoding="utf-8").splitlines():
        if line.startswith("["):
            skipping = line.strip("[]").split(".")[0] == section
        if not skipping:
            kept.append(line)
    path = tmp_path / "config.toml"
    path.write_text("\n".join(kept), encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(f"no [{section}] section")):
        load_api_config(path)
