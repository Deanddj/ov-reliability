"""What riders see as one stop, and the order of a line's stops."""

import re
from collections.abc import Iterable, Sequence
from functools import lru_cache

_PLATFORM = re.compile(
    r"\s*\((?:spoor|perron)\s[^)]*\)$|\s*\([A-Z]\d{1,2}\)$|\s+(?:spoor|perron)\s+\w{1,3}$"
)


@lru_cache(maxsize=20_000)
def stop_name(name: str) -> str:
    """A stop's name without its platform, so the platforms of one stop are one stop."""
    return " ".join(_PLATFORM.sub("", name, count=1).split())


def merge_order(runs: Iterable[Sequence[str]]) -> list[str]:
    """The stops of all runs in order of travel."""
    waiting = sorted({tuple(dict.fromkeys(run)) for run in runs}, key=lambda run: (-len(run), run))
    order: list[str] = []
    while waiting:
        # A run that shares no stop with the others yet waits until one connects them.
        run = next((r for r in waiting if any(name in order for name in r)), waiting[0])
        waiting.remove(run)
        for i, name in enumerate(run):
            if name in order:
                continue
            if i > 0:
                order.insert(order.index(run[i - 1]) + 1, name)
                continue
            following = next((other for other in run if other in order), None)
            order.insert(len(order) if following is None else order.index(following), name)
    return order
