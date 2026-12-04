from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from netexfile import NAME, SMALL, branded, write_netex

from ov_reliability.timetables.netex import (
    LOCAL,
    Journey,
    Line,
    Stop,
    StopProfile,
    TimetableError,
    TimetableHeader,
    read_header,
    read_timetable,
)

WEEK = frozenset(date(2026, 10, 5) + timedelta(days=i) for i in range(7))
SUNDAY = frozenset({date(2026, 10, 11)})


def journeys(path: Path) -> dict[int, Journey]:
    return {journey.journey_number: journey for journey in read_timetable(path).journeys}


def test_header(tmp_path: Path) -> None:
    assert read_header(write_netex(tmp_path)) == TimetableHeader(
        operator="htm",
        series="Rail",
        file_name=NAME,
        published_at=datetime(2026, 10, 1, 9, 0, tzinfo=LOCAL),
        valid_from=date(2026, 10, 5),
        valid_to=date(2026, 10, 11),
    )


def test_timetable_header_matches_read_header(tmp_path: Path) -> None:
    path = write_netex(tmp_path)
    assert read_timetable(path).header == read_header(path)


def test_lines_by_planning_number(tmp_path: Path) -> None:
    assert read_timetable(write_netex(tmp_path)).lines == {
        "3": Line("3", "tram", "Zoetermeer - Loosduinen", None),
        "53": Line("3", "tram", "Zoetermeer - Den Haag Centraal", None),
        "4": Line("4", "tram", "Lansingerland - Uithof", None),
    }


def test_line_brand_is_the_branding_name(tmp_path: Path) -> None:
    text = branded(
        SMALL, {"3": "NL:T:Branding:C", "53": "NL:T:Branding:C"}, {"NL:T:Branding:C": "Connexxion"}
    )
    lines = read_timetable(write_netex(tmp_path, text)).lines
    assert lines["3"].brand == "Connexxion"
    assert lines["53"].brand == "Connexxion"
    assert lines["4"].brand is None


def test_a_brand_that_is_not_in_the_file_is_an_error(tmp_path: Path) -> None:
    text = branded(SMALL, {"3": "NL:T:Branding:X"}, {})
    with pytest.raises(TimetableError, match="Branding:X"):
        read_timetable(write_netex(tmp_path, text))


def test_journeys(tmp_path: Path) -> None:
    timetable = read_timetable(write_netex(tmp_path))
    found = {j.journey_number: j for j in timetable.journeys}
    assert found.keys() == {3001, 3002, 3003, 3004, 53001, 4001}
    # Day bits before and after the file's validity are dropped.
    assert found[3001] == Journey("3", 3001, found[3001].profile, 5 * 3600 + 31 * 60, 0, WEEK)
    assert found[3003] == Journey("3", 3003, found[3001].profile, 10 * 60, 1, SUNDAY)
    assert found[3004] == Journey("3", 3004, found[3002].profile, 2 * 3600 + 30 * 60, 0, SUNDAY)
    assert found[53001].planning_number == "53"
    assert len(timetable.profiles) == 4


def test_profile_walks_timing_points_and_waits(tmp_path: Path) -> None:
    timetable = read_timetable(write_netex(tmp_path))
    found = {j.journey_number: j for j in timetable.journeys}
    # Alpha -> timing point (run 90.5 s, wait 20 s) -> Beta (run 45 s, wait 60 s) -> Gamma (120 s).
    assert timetable.profiles[found[3001].profile] == StopProfile(
        direction="outbound",
        destination="Zoetermeer Centrum",
        stops=(
            Stop(1, "1001", "Alpha", 0, 0),
            Stop(2, "1002", "Beta", 156, 216),
            Stop(3, "1003", "Gamma", 336, 336),
        ),
    )
    assert timetable.profiles[found[3002].profile] == StopProfile(
        direction="inbound",
        destination="Den Haag Loosduinen",
        stops=(
            Stop(1, "1003", "Gamma", 0, 0),
            Stop(2, "1002", "Beta", 180, 180),
            Stop(3, "1001", "Alpha", 300, 300),
        ),
    )


def looped(*stops: int) -> str:
    """SMALL with line 4 passing these stops and a wait of 20 minutes at stop 1."""
    points = ""
    for index, stop in enumerate(stops, start=1):
        link = ""
        if index < len(stops):
            link = f'<OnwardTimingLinkRef ref="NL:T:TimingLink:{stop}-{stops[index]}" version="1"/>'
        points += (
            f'<StopPointInJourneyPattern id="NL:T:StopPointInJourneyPattern:4-{index}" version="1">'
            f'<ScheduledStopPointRef ref="NL:T:ScheduledStopPoint:{stop}" version="1"/>'
            f"{link}</StopPointInJourneyPattern>"
        )
    pattern = SMALL.index('<ServiceJourneyPattern id="NL:T:ServiceJourneyPattern:4"')
    start = SMALL.index("<pointsInSequence>", pattern) + len("<pointsInSequence>")
    text = SMALL[:start] + points + SMALL[SMALL.index("</pointsInSequence>", start) :]
    demand = text.index('<TimeDemandType id="NL:T:TimeDemandType:3"')
    end = text.index("</runTimes>", demand)
    times = (
        '<JourneyRunTime><TimingLinkRef ref="NL:T:TimingLink:2-1"/><RunTime>PT2M</RunTime>'
        "</JourneyRunTime></runTimes><waitTimes><JourneyWaitTime>"
        '<ScheduledStopPointRef ref="NL:T:ScheduledStopPoint:1"/><WaitTime>PT20M</WaitTime>'
        "</JourneyWaitTime></waitTimes>"
    )
    return text[:end] + times + text[end + len("</runTimes>") :]


def test_closing_layover_does_not_delay_the_start(tmp_path: Path) -> None:
    timetable = read_timetable(write_netex(tmp_path, looped(1, 2, 1)))
    found = {j.journey_number: j for j in timetable.journeys}
    assert timetable.profiles[found[4001].profile].stops == (
        Stop(1, "1001", "Alpha", 0, 0),
        Stop(2, "1002", "Beta", 300, 300),
        Stop(3, "1001", "Alpha", 420, 1620),
    )


def test_wait_at_a_repeated_point_before_the_end_is_ambiguous(tmp_path: Path) -> None:
    path = write_netex(tmp_path, looped(1, 2, 1, 2))
    with pytest.raises(TimetableError, match="ScheduledStopPoint:1 is passed more than once"):
        read_timetable(path)


def test_absent_direction_and_destination_are_none(tmp_path: Path) -> None:
    timetable = read_timetable(write_netex(tmp_path))
    found = {j.journey_number: j for j in timetable.journeys}
    profile = timetable.profiles[found[4001].profile]
    assert (profile.direction, profile.destination) == (None, None)


def test_file_without_journeys(tmp_path: Path) -> None:
    start, end = SMALL.index("<vehicleJourneys>"), SMALL.index("</vehicleJourneys>")
    text = SMALL[: start + len("<vehicleJourneys>")] + SMALL[end:]
    timetable = read_timetable(write_netex(tmp_path, text))
    assert timetable.journeys == ()
    assert timetable.profiles == ()


def test_days_come_from_every_available_condition(tmp_path: Path) -> None:
    # 3003 runs on Sunday and, by a second condition, on the days of "week" as well.
    text = _with_conditions(3003, "sunday", "week")
    assert journeys(write_netex(tmp_path, text))[3003].days == WEEK


def test_unavailable_condition_takes_its_days_away(tmp_path: Path) -> None:
    text = _unavailable("sunday", _with_conditions(3001, "week", "sunday"))
    found = journeys(write_netex(tmp_path, text))
    assert found[3001].days == WEEK - SUNDAY
    assert found[3003].days == frozenset()


def test_available_condition_can_say_so(tmp_path: Path) -> None:
    text = _unavailable("sunday").replace("IsAvailable>false", "IsAvailable>true")
    assert journeys(write_netex(tmp_path, text))[3003].days == SUNDAY


def test_unavailable_twin_of_a_diverted_journey_does_not_run(tmp_path: Path) -> None:
    # The diverted journey and the original it replaces carry the same number.
    text = _unavailable("sunday").replace(
        'type="JourneyNumber">3003<', 'type="JourneyNumber">3001<'
    )
    found = read_timetable(write_netex(tmp_path, text)).journeys
    assert [j.days for j in found if j.journey_number == 3001] == [WEEK, frozenset()]


def test_unknown_availability_is_an_error(tmp_path: Path) -> None:
    text = _unavailable("sunday").replace("IsAvailable>false", "IsAvailable>maybe")
    with pytest.raises(TimetableError, match="bad IsAvailable 'maybe'"):
        read_timetable(write_netex(tmp_path, text))


def test_same_journey_twice_on_a_day_is_an_error(tmp_path: Path) -> None:
    text = SMALL.replace('type="JourneyNumber">3003<', 'type="JourneyNumber">3001<')
    with pytest.raises(TimetableError, match="journey 3001 of 3 is planned twice on 2026-10-11"):
        read_timetable(write_netex(tmp_path, text))


def _with_conditions(journey: int, *names: str) -> str:
    start = SMALL.index(f'<ServiceJourney id="NL:T:ServiceJourney:{journey}"')
    end = SMALL.index("</validityConditions>", start)
    refs = "".join(
        f'<AvailabilityConditionRef ref="NL:T:AvailabilityCondition:{name}" version="1"/>'
        for name in names
    )
    block = SMALL.index("<validityConditions>", start) + len("<validityConditions>")
    return SMALL[:block] + refs + SMALL[end:]


def _unavailable(name: str, text: str = SMALL) -> str:
    start = text.index(f'<AvailabilityCondition id="NL:T:AvailabilityCondition:{name}"')
    bits = text.index("<ValidDayBits>", start)
    return text[:bits] + "<IsAvailable>false</IsAvailable>" + text[bits:]


def test_missing_to_date_is_open_ended(tmp_path: Path) -> None:
    text = SMALL.replace("<ToDate>2026-10-11T00:00:00</ToDate>", "", 1)
    path = write_netex(tmp_path, text)
    assert read_header(path).valid_to is None
    assert journeys(path)[3001].days == WEEK | {date(2026, 10, 12)}


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (
            'RouteRef ref="NL:T:Route:53"',
            'RouteRef ref="NL:T:Route:99"',
            "route NL:T:Route:99 does not exist",
        ),
        (
            'ref="NL:T:DestinationDisplay:2"',
            'ref="NL:T:DestinationDisplay:9"',
            "destination NL:T:DestinationDisplay:9 does not exist",
        ),
        (
            '<ScheduledStopPointRef ref="NL:T:ScheduledStopPoint:3" version="1"/>\n'
            "                </StopPointInJourneyPattern>",
            '<ScheduledStopPointRef ref="NL:T:ScheduledStopPoint:7" version="1"/>\n'
            "                </StopPointInJourneyPattern>",
            "stop NL:T:ScheduledStopPoint:7 does not exist",
        ),
        ("<RunTime>PT45S</RunTime>", "", "has no RunTime"),
        (
            '<TimingLinkRef ref="NL:T:TimingLink:T1-2"',
            '<TimingLinkRef ref="NL:T:TimingLink:T1-9"',
            "no run time for NL:T:TimingLink:T1-2",
        ),
        ('version="1" order="2"', 'version="1" order="5"', "order differs from document order"),
        ("<DepartureTime>23:50:00", "<DepartureTime>24:10:00", "bad DepartureTime"),
        ('"JourneyNumber">3001', '"JourneyNumber">', "is empty"),
        ('"LinePlanningNumber">53', '"LinePlanningNumber">', "is empty"),
        ("<PublicationTimestamp>2026-10-01T09:00:00</PublicationTimestamp>", "", "Timestamp"),
    ],
)
def test_content_errors(tmp_path: Path, old: str, new: str, reason: str) -> None:
    assert old in SMALL
    with pytest.raises(TimetableError, match=reason) as error:
        read_timetable(write_netex(tmp_path, SMALL.replace(old, new)))
    assert error.value.file == NAME


@pytest.mark.parametrize(
    ("name", "operator"),
    [
        ("timetable.xml.gz", "htm"),
        ("NeTEx_HTM.xml.gz", "htm"),
        (NAME, "ret"),
    ],
)
def test_bad_file_name(tmp_path: Path, name: str, operator: str) -> None:
    path = write_netex(tmp_path, name=name, operator=operator)
    with pytest.raises(TimetableError, match="not a NeTEx_<operator>_<series>"):
        read_header(path)
    with pytest.raises(TimetableError, match="not a NeTEx_<operator>_<series>"):
        read_timetable(path)


def test_damaged_file(tmp_path: Path) -> None:
    path = write_netex(tmp_path)
    path.write_bytes(path.read_bytes()[:-20])
    with pytest.raises(TimetableError, match="cannot read"):
        read_timetable(path)


def test_header_without_publication_timestamp(tmp_path: Path) -> None:
    text = SMALL.replace("<PublicationTimestamp>2026-10-01T09:00:00</PublicationTimestamp>", "")
    with pytest.raises(TimetableError, match="no PublicationTimestamp"):
        read_header(write_netex(tmp_path, text))


def test_pattern_without_stops(tmp_path: Path) -> None:
    start = SMALL.index('<ServiceJourneyPattern id="NL:T:ServiceJourneyPattern:4"')
    end = SMALL.index("</ServiceJourneyPattern>", start)
    pattern = (
        SMALL[start:end]
        .replace("StopPointInJourneyPattern", "TimingPointInJourneyPattern")
        .replace("ScheduledStopPointRef", "TimingPointRef")
    )
    with pytest.raises(TimetableError, match="ServiceJourneyPattern:4 has no stops"):
        read_timetable(write_netex(tmp_path, SMALL[:start] + pattern + SMALL[end:]))
