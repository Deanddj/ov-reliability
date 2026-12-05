"""Loading and validating config.toml."""

import re
import tomllib
from dataclasses import dataclass
from datetime import datetime, time
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

# The most delay bands a caller can ask for.
MAX_LIMITS = 10


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceConfig(_Section):
    endpoint: str = Field(min_length=1)
    topics: tuple[str, ...] = Field(min_length=1)

    @field_validator("topics")
    @classmethod
    def _check_topics(cls, topics: tuple[str, ...]) -> tuple[str, ...]:
        if any(not topic for topic in topics):
            raise ValueError("topics must not be empty")
        if len(set(topics)) != len(topics):
            raise ValueError("topics must be unique")
        return topics


class ArchiveConfig(_Section):
    directory: Path
    retention_days: int = Field(ge=1)
    flush_seconds: float = Field(ge=1)
    disk_warning_gb: float = Field(ge=0)


class MonitoringConfig(_Section):
    service_hours: tuple[time, time]
    topic_silence_minutes: int = Field(ge=1)
    restart_silence_minutes: int = Field(ge=1)
    watched_topics: tuple[str, ...] = Field(min_length=1)

    @field_validator("service_hours", mode="before")
    @classmethod
    def _parse_service_hours(cls, value: object) -> tuple[time, time]:
        return _parse_hours(value)


OPERATOR = re.compile(r"^[a-z0-9-]+$")


class TimetablesConfig(_Section):
    base_url: str
    operators: tuple[str, ...] = Field(min_length=1)
    directory: Path
    check_minutes: int = Field(ge=15)
    timeout_seconds: float = Field(ge=1)
    disk_warning_gb: float = Field(ge=0)

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, base_url: str) -> str:
        if not base_url.startswith("https://") or not base_url.endswith("/"):
            raise ValueError('base_url must start with "https://" and end with "/"')
        return base_url

    @field_validator("operators")
    @classmethod
    def _check_operators(cls, operators: tuple[str, ...]) -> tuple[str, ...]:
        # Operators become directory names, so only plain lower-case names are allowed.
        for operator in operators:
            if not OPERATOR.match(operator):
                raise ValueError(f"operator {operator!r} must match {OPERATOR.pattern}")
        if len(set(operators)) != len(operators):
            raise ValueError("operators must be unique")
        return operators


DATA_OWNER = re.compile(r"^[A-Z0-9]+$")
RECORDER = re.compile(r"^[a-z0-9-]+$")


class ArchiveSource(_Section):
    recorder: str
    directory: Path

    @field_validator("recorder")
    @classmethod
    def _check_recorder(cls, recorder: str) -> str:
        if not RECORDER.match(recorder):
            raise ValueError(f"recorder {recorder!r} must match {RECORDER.pattern}")
        return recorder


class LoaderConfig(_Section):
    data_owners: tuple[str, ...] = Field(min_length=1)
    window_days: int = Field(ge=1)
    poll_seconds: float = Field(ge=1)
    archives: tuple[ArchiveSource, ...] = Field(min_length=1)

    @field_validator("data_owners")
    @classmethod
    def _check_data_owners(cls, owners: tuple[str, ...]) -> tuple[str, ...]:
        # KV6 writes the owner in capitals; a lower-case entry would silently match nothing.
        for owner in owners:
            if not DATA_OWNER.match(owner):
                raise ValueError(f"data owner {owner!r} must match {DATA_OWNER.pattern}")
        if len(set(owners)) != len(owners):
            raise ValueError("data_owners must be unique")
        return owners

    @field_validator("archives")
    @classmethod
    def _check_archives(cls, archives: tuple[ArchiveSource, ...]) -> tuple[ArchiveSource, ...]:
        recorders = [archive.recorder for archive in archives]
        if len(set(recorders)) != len(recorders):
            raise ValueError("archive recorders must be unique")
        return archives


class DaysConfig(_Section):
    compute_after: time

    @field_validator("compute_after", mode="before")
    @classmethod
    def _parse_compute_after(cls, value: object) -> time:
        return _parse_hhmm(value)


MODE = re.compile(r"^[a-z]+$")
CODE = re.compile(r"^[^/\s*]+$")


@dataclass(frozen=True)
class LinePattern:
    """A line as "operator/mode/code"; mode and code may be "*" for any."""

    operator: str
    mode: str
    code: str

    @classmethod
    def parse(cls, value: object) -> "LinePattern":
        parts = value.split("/") if isinstance(value, str) else []
        if (
            len(parts) != 3
            or not OPERATOR.match(parts[0])
            or not (parts[1] == "*" or MODE.match(parts[1]))
            or not (parts[2] == "*" or CODE.match(parts[2]))
        ):
            raise ValueError(
                f'line {value!r} must be "operator/mode/code", "*" for any mode or code'
            )
        return cls(*parts)

    def __str__(self) -> str:
        return f"{self.operator}/{self.mode}/{self.code}"

    def matches(self, operator: str, mode: str, code: str) -> bool:
        return self.covers(LinePattern(operator, mode, code))

    def covers(self, other: "LinePattern") -> bool:
        """True when every line `other` matches is matched by this pattern."""
        return (
            self.operator == other.operator
            and self.mode in ("*", other.mode)
            and self.code in ("*", other.code)
        )

    def overlaps(self, other: "LinePattern") -> bool:
        return self.operator == other.operator and all(
            "*" in (mine, theirs) or mine == theirs
            for mine, theirs in ((self.mode, other.mode), (self.code, other.code))
        )


type LinePatterns = tuple[Annotated[LinePattern, BeforeValidator(LinePattern.parse)], ...]

NUMBER = re.compile(r"[^/\s]+")
PLANNING_NUMBER = re.compile(rf"^([a-z0-9-]+)/({NUMBER.pattern})$")


def town_slug(town: str) -> str:
    return "-".join(town.lower().split())


class RealtimeSource(_Section):
    lines: LinePatterns = Field(min_length=1)
    recorder: str
    topics: tuple[str, ...] = Field(min_length=1)
    # The journey numbers of this source can't be trusted to name the planned trip, so trips
    # are matched by their times as well (decision 096).
    match_by_time: bool = False

    @field_validator("recorder")
    @classmethod
    def _check_recorder(cls, recorder: str) -> str:
        if not RECORDER.match(recorder):
            raise ValueError(f"recorder {recorder!r} must match {RECORDER.pattern}")
        return recorder

    @field_validator("topics")
    @classmethod
    def _check_topics(cls, topics: tuple[str, ...]) -> tuple[str, ...]:
        if any(not topic for topic in topics):
            raise ValueError("topics must not be empty")
        if len(set(topics)) != len(topics):
            raise ValueError("topics must be unique")
        return topics


class OperatorSource(_Section):
    """An API operator: its display name, and which timetables it is read from.

    Without `timetables` it is read from its own code's; without `series`, from all of them.
    """

    name: str = Field(min_length=1)
    region: str = Field(min_length=1)
    timetables: str | None = Field(default=None, pattern=OPERATOR.pattern)
    series: tuple[str, ...] | None = Field(default=None, min_length=1)


# A fixed set: the website words each code, so a new one needs a change there too.
type Reason = Literal["event_service", "unreliable_vehicles", "partly_reported"]


class Limitation(_Section):
    """Lines whose data is known to be weak, and why."""

    reason: Reason
    lines: LinePatterns = Field(min_length=1)


class ApiConfig(_Section):
    default_range_minutes: int = Field(ge=1)
    max_range_days: int = Field(ge=1)
    missing_after_minutes: int = Field(ge=1)
    feed_gap_minutes: int = Field(ge=1)
    busiest_lines: int = Field(ge=1)
    # Delay bands, used when a caller of /history or /busiest gives none.
    default_limits: tuple[int, ...] = Field(max_length=MAX_LIMITS)
    lines: LinePatterns = Field(min_length=1)
    no_realtime: LinePatterns
    # Lines where only some trips report: their silent trips are unknown, never missing.
    partial_realtime: LinePatterns = ()
    # Kept as "operator/planning number" pairs (decision 069).
    ignore_planning_numbers: tuple[tuple[str, str], ...]
    # Planning numbers per operator and town, where towns share a public number.
    towns: dict[str, dict[str, tuple[str, ...]]] = Field(default_factory=dict)
    # Planning numbers that share their public number with others but are the same line.
    one_line: tuple[tuple[str, str], ...] = ()
    realtime: tuple[RealtimeSource, ...]
    operators: dict[str, OperatorSource]
    limitations: tuple[Limitation, ...] = ()

    @field_validator("default_limits")
    @classmethod
    def _check_limits(cls, limits: tuple[int, ...]) -> tuple[int, ...]:
        if any(a >= b for a, b in pairwise(limits)):
            raise ValueError("default_limits must be ascending")
        return limits

    @field_validator("operators")
    @classmethod
    def _check_operators(cls, operators: dict[str, OperatorSource]) -> dict[str, OperatorSource]:
        for name in operators:
            if not OPERATOR.match(name):
                raise ValueError(f"operator {name!r} must match {OPERATOR.pattern}")
        return operators

    @field_validator("ignore_planning_numbers", "one_line", mode="before")
    @classmethod
    def _parse_planning_numbers(
        cls, value: object, info: ValidationInfo
    ) -> tuple[tuple[str, str], ...]:
        if not isinstance(value, list | tuple):
            raise ValueError(f'{info.field_name} must be a list of "operator/planning number"')
        pairs = []
        for entry in value:
            match = PLANNING_NUMBER.match(entry) if isinstance(entry, str) else None
            if not match:
                raise ValueError(f'{info.field_name} entry {entry!r} must be "operator/number"')
            pairs.append((match[1], match[2]))
        return tuple(pairs)

    @model_validator(mode="after")
    def _check_lines(self) -> Self:
        sources = [pattern for source in self.realtime for pattern in source.lines]
        for i, pattern in enumerate(sources):
            for other in sources[i + 1 :]:
                # A line's gaps must come from exactly one recorder.
                if pattern.overlaps(other):
                    raise ValueError(f"realtime lines {pattern} and {other} overlap")
        for line in self.lines:
            live = any(source.covers(line) for source in sources)
            dead = any(pattern.covers(line) for pattern in self.no_realtime)
            if not live and not dead:
                raise ValueError(f"line {line} is in no [[api.realtime]] entry nor in no_realtime")
            if live and dead:
                raise ValueError(f"line {line} is in an [[api.realtime]] entry and in no_realtime")
        for partial in self.partial_realtime:
            if not any(served.covers(partial) for served in self.lines):
                raise ValueError(f"partly reported line {partial} is not served")
            # Served and outside no_realtime, so it is in an [[api.realtime]] entry.
            if any(pattern.overlaps(partial) for pattern in self.no_realtime):
                raise ValueError(f"line {partial} is partly reported and in no_realtime")
        return self

    @model_validator(mode="after")
    def _check_operator_names(self) -> Self:
        unnamed = sorted({line.operator for line in self.lines} - self.operators.keys())
        if unnamed:
            raise ValueError(f"served operators without an [api.operators] entry: {unnamed}")
        return self

    @model_validator(mode="after")
    def _check_limitations(self) -> Self:
        for limitation in self.limitations:
            for pattern in limitation.lines:
                if not any(served.covers(pattern) for served in self.lines):
                    raise ValueError(f"limitation line {pattern} is not served")
        return self

    @model_validator(mode="after")
    def _check_one_line(self) -> Self:
        served = {line.operator for line in self.lines}
        for operator, number in self.one_line:
            if operator not in served:
                raise ValueError(f"one_line entry of unserved operator {operator!r}")
            if number in self.ignored(operator):
                raise ValueError(f"{operator}/{number} is in one_line and ignored")
        return self

    @model_validator(mode="after")
    def _check_towns(self) -> Self:
        served = {line.operator for line in self.lines}
        for operator, towns in self.towns.items():
            if operator not in served:
                raise ValueError(f"towns of unserved operator {operator!r}")
            slugs: dict[str, str] = {}
            town_by_number: dict[str, str] = {}
            ignored = self.ignored(operator)
            for town, numbers in towns.items():
                slug = town_slug(town)
                # The slug ends up in line codes, and so in URLs.
                if not CODE.match(slug):
                    raise ValueError(f"{operator} town {town!r} cannot be part of a line code")
                if slug in slugs:
                    raise ValueError(
                        f"{operator} towns {slugs[slug]!r} and {town!r} have the same code"
                    )
                slugs[slug] = town
                for number in numbers:
                    if not NUMBER.fullmatch(number):
                        raise ValueError(
                            f"{operator} town {town!r}: {number!r} is not a planning number"
                        )
                    if self.is_one_line(operator, number):
                        raise ValueError(f"{operator}/{number} of town {town!r} is in one_line")
                    if number in ignored:
                        raise ValueError(f"{operator}/{number} of town {town!r} is ignored")
                    other = town_by_number.setdefault(number, town)
                    if other != town:
                        raise ValueError(
                            f"{operator}/{number} is under two towns: {other!r} and {town!r}"
                        )
        return self

    def limitations_for(self, operator: str, mode: str, code: str) -> list[Reason]:
        reasons: set[Reason] = {
            limitation.reason
            for limitation in self.limitations
            if any(pattern.matches(operator, mode, code) for pattern in limitation.lines)
        }
        if not self.silence_is_missing(operator, mode, code):
            reasons.add("partly_reported")
        return sorted(reasons)

    def silence_is_missing(self, operator: str, mode: str, code: str) -> bool:
        """Whether a trip the feed never reported counts as missing rather than unknown."""
        return not any(p.matches(operator, mode, code) for p in self.partial_realtime)

    def serves(self, operator: str, mode: str, code: str) -> bool:
        return any(pattern.matches(operator, mode, code) for pattern in self.lines)

    def realtime_for(self, operator: str, mode: str, code: str) -> RealtimeSource | None:
        """Where a line's real-time data comes from; None when it has none."""
        # no_realtime may carve lines out of a realtime entry, so it is asked first.
        if any(pattern.matches(operator, mode, code) for pattern in self.no_realtime):
            return None
        for source in self.realtime:
            if any(pattern.matches(operator, mode, code) for pattern in source.lines):
                return source
        return None

    def timetables_of(self, operator: str) -> tuple[str, frozenset[str] | None]:
        """The timetable operator an API operator is read from, and which series (None: all)."""
        source = self.operators[operator]
        series = None if source.series is None else frozenset(source.series)
        return source.timetables or operator, series

    def ignored(self, operator: str) -> set[str]:
        return {number for owner, number in self.ignore_planning_numbers if owner == operator}

    def town_of(self, operator: str, planning_number: str) -> str | None:
        for town, numbers in self.towns.get(operator, {}).items():
            if planning_number in numbers:
                return town
        return None

    def line_code(self, operator: str, planning_number: str, public_code: str) -> str:
        town = self.town_of(operator, planning_number)
        return public_code if town is None else f"{public_code}-{town_slug(town)}"

    def line_label(self, operator: str, code: str) -> tuple[str, str | None]:
        """The public number and town of a line code."""
        # Longest first: one town's slug may be the tail of another's.
        for town in sorted(self.towns.get(operator, {}), key=lambda t: -len(town_slug(t))):
            suffix = f"-{town_slug(town)}"
            if code.endswith(suffix):
                return code.removesuffix(suffix), town
        return code, None

    def is_one_line(self, operator: str, planning_number: str) -> bool:
        return (operator, planning_number) in self.one_line


class MonitorSource(_Section):
    recorder: str
    # Europe/Amsterdam, for a recorder whose source is quiet at night; absent: checked all day.
    service_hours: tuple[time, time] | None = None

    @field_validator("service_hours", mode="before")
    @classmethod
    def _parse_service_hours(cls, value: object) -> object:
        return None if value is None else _parse_hours(value)


class MonitorFeed(_Section):
    name: str = Field(pattern=OPERATOR.pattern)
    lines: LinePatterns = Field(min_length=1)


class MonitorConfig(_Section):
    ping_url: str = Field(pattern=r"^https://.*[^/]$")
    interval_minutes: int = Field(ge=1)
    timeout_seconds: float = Field(ge=1)
    data_minutes: int = Field(ge=1)
    feed_minutes: int = Field(ge=1)
    feed_hours: tuple[time, time]
    days_due: time
    days_back: int = Field(ge=1)
    timetables_hours: int = Field(ge=1)
    min_free_gb: float = Field(ge=0)
    website: tuple[str, ...] = Field(min_length=1)
    lines_url: str = Field(pattern=r"^https?://")
    data: tuple[MonitorSource, ...] = Field(min_length=1)
    feeds: tuple[MonitorFeed, ...] = Field(min_length=1)

    @field_validator("feed_hours", mode="before")
    @classmethod
    def _parse_feed_hours(cls, value: object) -> tuple[time, time]:
        return _parse_hours(value)

    @field_validator("days_due", mode="before")
    @classmethod
    def _parse_days_due(cls, value: object) -> time:
        return _parse_hhmm(value)


class Config(_Section):
    # Other services' sections are ignored here, so a mistake in one of them can't stop the
    # collector. Each service validates only the sections it uses.
    model_config = ConfigDict(extra="ignore", frozen=True)

    source: SourceConfig
    archive: ArchiveConfig
    monitoring: MonitoringConfig

    @model_validator(mode="after")
    def _check_watched_topics(self) -> Self:
        watched = self.monitoring.watched_topics
        if len(set(watched)) != len(watched):
            raise ValueError("watched_topics must be unique")
        for topic in watched:
            if topic not in self.source.topics:
                raise ValueError(f"watched topic {topic!r} is not in source.topics")
        return self


def load_config(path: Path) -> Config:
    return Config.model_validate(_read_toml(path))


def load_timetables_config(path: Path) -> TimetablesConfig:
    data = _read_toml(path)
    if "timetables" not in data:
        raise ValueError(f"{path} has no [timetables] section")
    return TimetablesConfig.model_validate(data["timetables"])


def load_loader_config(path: Path) -> LoaderConfig:
    data = _read_toml(path)
    if "loader" not in data:
        raise ValueError(f"{path} has no [loader] section")
    return LoaderConfig.model_validate(data["loader"])


def load_days_config(path: Path) -> DaysConfig:
    data = _read_toml(path)
    if "days" not in data:
        raise ValueError(f"{path} has no [days] section")
    return DaysConfig.model_validate(data["days"])


def load_api_config(path: Path) -> ApiConfig:
    data = _read_toml(path)
    for section in ("api", "timetables", "loader"):
        if section not in data:
            raise ValueError(f"{path} has no [{section}] section")
    api = ApiConfig.model_validate(data["api"])
    timetables = TimetablesConfig.model_validate(data["timetables"])
    loader = LoaderConfig.model_validate(data["loader"])
    # The plan comes from the archived timetables and the gaps from what the loader stores, so
    # a line outside them would answer "unknown" forever instead of failing here.
    for line in api.lines:
        if api.timetables_of(line.operator)[0] not in timetables.operators:
            raise ValueError(f"line {line}: operator not in [timetables] operators")
    recorders = {archive.recorder for archive in loader.archives}
    for source in api.realtime:
        if source.recorder not in recorders:
            raise ValueError(f"realtime recorder {source.recorder!r} is not in [[loader.archives]]")
    return api


def load_monitor_config(path: Path) -> MonitorConfig:
    data = _read_toml(path)
    if "monitor" not in data:
        raise ValueError(f"{path} has no [monitor] section")
    monitor = MonitorConfig.model_validate(data["monitor"])
    loader = load_loader_config(path)
    if sorted(s.recorder for s in monitor.data) != sorted(a.recorder for a in loader.archives):
        raise ValueError("[[monitor.data]] must name every recorder of [[loader.archives]] once")
    api = load_api_config(path)
    feeds = [pattern for feed in monitor.feeds for pattern in feed.lines]
    for line in api.lines:
        # A line outside every feed could freeze without an alert.
        if sum(pattern.covers(line) for pattern in feeds) != 1:
            raise ValueError(f"line {line} must be in exactly one [[monitor.feeds]] entry")
    for feed in monitor.feeds:
        if len({pattern.operator for pattern in feed.lines}) != 1:
            raise ValueError(f"feed {feed.name!r} must be of one operator")
        if len({_feed_source(api, pattern) for pattern in feed.lines}) != 1:
            raise ValueError(f"feed {feed.name!r} must have one real-time source")
    return monitor


def _feed_source(api: ApiConfig, line: LinePattern) -> RealtimeSource:
    for source in api.realtime:
        if any(pattern.covers(line) for pattern in source.lines):
            return source
    raise ValueError(f"feed line {line} is in no [[api.realtime]] entry")


def feed_recorder(api: ApiConfig, feed: MonitorFeed) -> str:
    return _feed_source(api, feed.lines[0]).recorder


def _read_toml(path: Path) -> dict[str, object]:
    with path.open("rb") as file:
        return tomllib.load(file)


def _parse_hours(value: object) -> tuple[time, time]:
    if not isinstance(value, list | tuple) or len(value) != 2:
        raise ValueError('service hours must be two "HH:MM" strings')
    start, end = value
    return _parse_hhmm(start), _parse_hhmm(end)


def _parse_hhmm(value: object) -> time:
    if not isinstance(value, str):
        raise ValueError(f'expected "HH:MM", got {value!r}')
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError:
        raise ValueError(f'expected "HH:MM", got {value!r}') from None
