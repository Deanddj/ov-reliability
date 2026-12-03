"""What riders see as one stop, and the order of a line's stops."""

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from difflib import SequenceMatcher
from functools import lru_cache

type Visit = tuple[str, int]  # a stop's key, and which of the line's visits to it

_PLATFORM = re.compile(
    r"\s*\((?:spoor|perron)\s[^)]*\)$|\s*\([A-Z]\d{1,2}\)$|\s+(?:spoor|perron)\s+\w{1,3}$"
)


@lru_cache(maxsize=20_000)
def stop_name(name: str) -> str:
    """A stop's name without its platform, so the platforms of one stop are one stop."""
    return " ".join(_PLATFORM.sub("", name, count=1).split())


@lru_cache(maxsize=20_000)
def stop_key(name: str) -> str:
    """The same for spellings of one stop that differ in case, spaces or punctuation."""
    return "".join(c for c in stop_name(name).casefold() if c.isalnum())


def number_visits(run: Sequence[str], longest: Sequence[str]) -> list[Visit]:
    """Tell the visits to a stop apart, the same way as on the line's longest run."""
    numbers: dict[int, int] = {}
    seen: Counter[str] = Counter()
    for i, key in enumerate(longest):
        numbers[i] = seen[key]
        seen[key] += 1
    matched: dict[int, Visit] = {}
    for block in SequenceMatcher(None, longest, run, autojunk=False).get_matching_blocks():
        for k in range(block.size):
            matched[block.b + k] = (run[block.b + k], numbers[block.a + k])
    used = set(matched.values())
    found: list[Visit] = []
    for i, key in enumerate(run):
        visit = matched.get(i)
        if visit is None:
            visit = (key, next(n for n in range(len(run) + 1) if (key, n) not in used))
            used.add(visit)
        found.append(visit)
    return found


def merge_order[T: (str, Visit)](runs: Iterable[Sequence[T]]) -> list[T]:
    """The stops of all runs in order of travel."""
    waiting = sorted({tuple(dict.fromkeys(run)) for run in runs}, key=lambda run: (-len(run), run))
    order: list[T] = []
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
