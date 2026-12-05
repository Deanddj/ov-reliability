"""The archived timetables as the API reads them, with parsed files kept in memory."""

from collections.abc import Collection
from datetime import date
from functools import cache, lru_cache
from pathlib import Path
from threading import Lock

from ov_reliability.timetables.netex import TimetableFile, read_header, read_timetable
from ov_reliability.timetables.plan import load_timetables
from ov_reliability.timetables.store import INDEX_NAME

# All served operators needed 16 files on 2026-12-05, about 60 MB each parsed; 24 also hold the
# next set during a change of timetable and a few older ones for /trips (decisions 142, 166).
MAX_FILES = 24


class PlanCache:
    def __init__(self, directory: Path, max_files: int = MAX_FILES) -> None:
        self.directory = directory
        # Stored files never change, so a file's name is enough to know its content (decision 080).
        self._parsed = lru_cache(maxsize=max_files)(read_timetable)
        self._parsing: dict[Path, Lock] = {}
        self._parsing_lock = Lock()
        # Reading every header took most of a request once hundreds of files were archived.
        self._header = cache(read_header)

    def timetables(
        self, operator: str, day: date, series: Collection[str] | None = None
    ) -> list[TimetableFile]:
        return load_timetables(self.directory, operator, day, self._read, series, self._header)

    def _read(self, path: Path) -> TimetableFile:
        # A caller asking for a file that is being parsed waits for that parse instead of
        # starting its own: parsing one file takes 5-12 s of CPU.
        with self._parsing_lock:
            lock = self._parsing.setdefault(path, Lock())
        with lock:
            return self._parsed(path)

    def index_version(self) -> tuple[int, int]:
        """Changes when the archiver adds a file."""
        found = (self.directory / INDEX_NAME).stat()
        return found.st_size, found.st_mtime_ns
