"""Periods in which a connected feed carried no trips, derived from what was seen."""

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

from ov_reliability.kv6.parse import TripKey
from ov_reliability.stats.gaps import Gap
from ov_reliability.stats.trips import Observations, is_cancelled
from ov_reliability.timetables.plan import PlannedTrip


def feed_gaps(
    recorder: str,
    planned: Iterable[PlannedTrip],
    observations: Mapping[TripKey, Observations],
    sighted: Iterable[tuple[datetime, datetime]],
    data_until: datetime,
    minimum: timedelta,
) -> list[Gap]:
    """The periods of at least `minimum` in which trips were due and the feed showed none.

    A frozen feed keeps sending messages, so it leaves no silence marker. `sighted` are the
    spans in which any trip of the feed was seen, not only those of the line in `planned`.
    """
    due = []
    for trip in planned:
        key = TripKey(
            trip.operating_day, trip.data_owner, trip.planning_number, trip.journey_number, 0
        )
        seen = observations.get(key, Observations())
        if seen.seen is None and not seen.events and not is_cancelled(seen):
            due.append((trip.start, trip.stops[-1].arrival))
    if not due:
        return []
    holes = []
    covered = min(start for start, _ in due)
    for start, end in sorted(sighted):
        holes.append((covered, start))
        covered = max(covered, end)
    holes.append((covered, data_until))
    found = []
    for hole_start, hole_end in holes:
        inside = [(s, e) for s, e in due if s < hole_end and e > hole_start]
        if not inside:
            continue
        start = max(hole_start, min(s for s, _ in inside))
        end = min(hole_end, max(e for _, e in inside))
        if end - start >= minimum:
            found.append(Gap(recorder, None, start, end, "no_trips_seen"))
    return found
