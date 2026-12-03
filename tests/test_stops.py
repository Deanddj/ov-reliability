import pytest
from hypothesis import given
from hypothesis import strategies as st

from ov_reliability.stats.stops import merge_order, number_visits, stop_key, stop_name


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("Den Haag, Centraal Station (perron A)", "Den Haag, Centraal Station"),
        ("Station (A12)", "Station"),
        ("Zoetermeer, Seghwaert spoor 2", "Zoetermeer, Seghwaert"),
        ("Leidseplein (Marnixstraat)", "Leidseplein (Marnixstraat)"),
        ("Centrum-West (spoor 1)", "Centrum-West"),
        ("Rotterdam Centraal perron AA", "Rotterdam Centraal"),
        ("Utrecht, CS Jaarbeurszijde (D1)", "Utrecht, CS Jaarbeurszijde"),
        ("Zoetermeer  Centrum", "Zoetermeer Centrum"),
        ("Spoorlaan", "Spoorlaan"),
    ],
)
def test_stop_names_lose_their_platform(name: str, shown: str) -> None:
    assert stop_name(name) == shown


@pytest.mark.parametrize(
    ("runs", "order"),
    [
        ([], []),
        (["ABD", "BCD"], "ABCD"),
        (["CDE", "ABC"], "ABCDE"),
        # XY shares nothing with the longest run until DX connects them.
        (["ABCD", "XYZ", "DX"], "ABCDXYZ"),
    ],
)
def test_runs_are_merged_in_order_of_travel(runs: list[str], order: str) -> None:
    assert merge_order([list(run) for run in runs]) == list(order)


@given(st.lists(st.tuples(st.integers(0, 11), st.integers(0, 11)), max_size=8), st.integers(0, 10))
def test_overlapping_parts_of_a_route_give_the_route(
    parts: list[tuple[int, int]], cut: int
) -> None:
    route = "abcdefghijkl"
    runs = [route[: cut + 2], route[cut:]]
    runs += [route[min(a, b) : max(a, b) + 1] for a, b in parts]
    assert merge_order([list(run) for run in runs]) == list(route)


@given(st.lists(st.permutations("abcde").map(lambda run: run[:3]), max_size=6))
def test_every_stop_is_kept_once_and_the_order_is_fixed(runs: list[list[str]]) -> None:
    order = merge_order(runs)
    assert sorted(order) == sorted({name for run in runs for name in run})
    assert merge_order(runs[::-1]) == order


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("Centraal Station", "Centraal station (perron A)"),
        ("Lansingh Zuid", "Lansingh-Zuid"),
        ("Burg. Van Kempensingel", "Burg. van Kempensingel"),
    ],
)
def test_spellings_of_a_stop_have_one_key(one: str, other: str) -> None:
    assert stop_key(one) == stop_key(other)


def test_a_stop_for_alighting_is_another_stop() -> None:
    assert stop_key("Centraal Station Uitstaphalte") != stop_key("Centraal Station")


@given(st.text("abc", max_size=8), st.text("abc", max_size=8))
def test_numbered_visits_are_apart_and_keep_their_stop(run: str, longest: str) -> None:
    visits = number_visits(list(run), list(longest))
    assert [key for key, _ in visits] == list(run)
    assert len(set(visits)) == len(visits)


@given(st.text("abcd", max_size=8))
def test_the_longest_run_is_numbered_in_order(run: str) -> None:
    visits = number_visits(list(run), list(run))
    assert visits == [(key, run[:i].count(key)) for i, key in enumerate(run)]
