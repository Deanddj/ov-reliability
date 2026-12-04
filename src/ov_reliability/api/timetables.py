"""The archived timetables as the API reads them, with parsed files kept in memory."""

from collections.abc import Collection
from datetime import date
from functools import cache, lru_cache
from pathlib import Path

from ov_reliability.timetables.netex import TimetableFile, read_header, read_timetable
from ov_reliability.timetables.plan import load_timetables
from ov_reliability.timetables.store import INDEX_NAME

# A parsed HTM file holds about 26 MB; eight files cover a week of requests across a change
# of timetable.
MAX_FILES = 8


class PlanCache:
    def __init__(self, directory: Path, max_files: int = MAX_FILES) -> None:
        self.directory = directory
        # Stored files never change, so a file's name is enough to know its content (decision 080).
        self._read = lru_cache(maxsize=max_files)(read_timetable)
        # Reading every header took most of a request once hundreds of files were archived.
        self._header = cache(read_header)

    def timetables(
        self, operator: str, day: date, series: Collection[str] | None = None
    ) -> list[TimetableFile]:
        return load_timetables(self.directory, operator, day, self._read, series, self._header)

    def index_version(self) -> tuple[int, int]:
        """Changes when the archiver adds a file."""
        found = (self.directory / INDEX_NAME).stat()
        return found.st_size, found.st_mtime_ns
