from datetime import UTC, date, datetime, time, timedelta

from hypothesis import given
from hypothesis import strategies as st

from ov_reliability.days.finished import finished_at, latest_finished

NINE = time(9)


def test_a_day_is_finished_the_next_morning_in_local_time() -> None:
    assert finished_at(date(2026, 10, 23), NINE) == datetime(2026, 10, 24, 7, 0, tzinfo=UTC)
    # The clock goes back in the night after the 24th.
    assert finished_at(date(2026, 10, 24), NINE) == datetime(2026, 10, 25, 8, 0, tzinfo=UTC)


def test_the_latest_finished_day() -> None:
    nine = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)
    assert latest_finished(nine, NINE) == date(2026, 12, 2)
    assert latest_finished(nine - timedelta(minutes=1), NINE) == date(2026, 12, 1)


@given(
    st.datetimes(datetime(2026, 1, 1), datetime(2027, 12, 31), timezones=st.just(UTC)),
    st.times().map(lambda t: t.replace(microsecond=0)),
)
def test_the_latest_finished_day_is_the_last_one(now: datetime, after: time) -> None:
    day = latest_finished(now, after)
    assert finished_at(day, after) <= now < finished_at(day + timedelta(days=1), after)
