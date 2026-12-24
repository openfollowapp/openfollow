"""Puts a recording's files on the disk at a steady pace, off the main loop."""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

# The most a power cut costs. The kernel alone may hold written data in memory for 30 s.
SYNC_S = 2.0


def sync_path(path: Path) -> None:
    """Flush *path* (a file or a folder) to its disk; a path that is gone or will not sync is passed over."""
    try:
        # Non-blocking, so a pipe in a file's place cannot hold the thread at the open.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def discard(path: Path) -> None:
    """Remove a file nothing was written to; a disk gone read-only keeps it, and what is ending still ends."""
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


class FileSyncer:
    """Flushes the paths *paths* names at once, on every ``request`` and every :data:`SYNC_S`, on a thread of its own.

    A disk that hangs holds only this thread. ``stop`` asks for one last pass over
    the paths named as it is called, or else the ones last named, and never waits for it.
    """

    def __init__(self, paths: Callable[[], Iterable[Path]]) -> None:
        self._paths = paths
        self._final: tuple[Path, ...] = ()
        self._stopped = False
        # Set for the first pass.
        self._due = threading.Event()
        self._due.set()
        self._thread = threading.Thread(target=self._run, daemon=True, name="RecordingSync")
        self._thread.start()

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def request(self) -> None:
        """Flush now, without waiting for it: a file whose loss would cost more than the last seconds was written."""
        self._due.set()

    def stop(self) -> None:
        # Named here: the caller may let go of them before the thread wakes.
        self._final = tuple(self._paths())
        self._stopped = True
        self._due.set()

    def wait(self, timeout_s: float) -> None:
        """Wait up to *timeout_s* for the last pass a stop asked for."""
        self._thread.join(timeout_s)

    def _run(self) -> None:
        last: tuple[Path, ...] = ()
        while True:
            self._due.wait(SYNC_S)
            self._due.clear()
            stopped = self._stopped
            last = (self._final if stopped else tuple(self._paths())) or last
            for path in last:
                sync_path(path)
            if stopped:
                return
