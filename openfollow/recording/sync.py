"""Puts a recording's files on the disk at a steady pace, off the main loop."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

# The most a power cut costs. The kernel alone may hold written data in memory for 30 s.
SYNC_S = 2.0


def sync_path(path: Path) -> None:
    """Flush *path* (a file or a folder) to its disk; a path that is gone or will not sync is passed over."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class FileSyncer:
    """Flushes the paths *paths* names every :data:`SYNC_S`, on a thread of its own.

    A disk that hangs holds only this thread. ``stop`` asks for one last pass over
    the paths last named and never waits for it.
    """

    def __init__(self, paths: Callable[[], Iterable[Path]]) -> None:
        self._paths = paths
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="RecordingSync")
        self._thread.start()

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def stop(self) -> None:
        self._stopped.set()

    def _run(self) -> None:
        last: tuple[Path, ...] = ()
        while True:
            stopped = self._stopped.wait(SYNC_S)
            last = tuple(self._paths()) or last
            for path in last:
                sync_path(path)
            if stopped:
                return
