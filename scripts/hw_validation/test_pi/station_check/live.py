# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What HDMI shows during a run, for somebody who looks at the web interface.

The run has the capture card, so the service asks it for a picture with a file in the memory of the test Pi, and the run
puts one beside it. It writes the picture as it came from the card: making a PNG of it would take time from the checks.
"""

from __future__ import annotations

import contextlib
import math
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from .capture import DELAY_S
from .picture import SIZE, Picture

ASKED_S = 15.0  # how long after the last question pictures are still written
EVERY_S = 3.0
FRESH_S = 15.0


def directory() -> Path | None:
    """Of this user and gone after a restart."""
    named = os.environ.get("XDG_RUNTIME_DIR")
    return Path(named) if named else None


def _age(path: Path) -> float:
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return float("inf")


class Live:
    def __init__(self, at: Path) -> None:
        self._asked, self._picture = at / "station-check.asked", at / "station-check.yuyv"
        self._lock = threading.Lock()
        self._since = math.inf  # pictures that were taken later may be shown

    def allow(self, allowed: bool) -> None:
        """Whether what the station shows from now on may be seen; not before somebody says so."""
        with self._lock:
            if not allowed:
                self._since = math.inf
                self._picture.unlink(missing_ok=True)
            elif self._since == math.inf:
                self._since = time.monotonic() + DELAY_S

    def ask(self) -> tuple[float, Picture] | None:
        """The newest picture and when it was written; the first one comes a few seconds after the first question."""
        self._asked.touch(mode=0o600)
        try:
            written, data = self._picture.stat().st_mtime, self._picture.read_bytes()
        except OSError:
            return None
        return (written, Picture(data)) if time.time() - written <= FRESH_S and len(data) == SIZE else None

    def _write(self, picture: Picture) -> None:
        whole = self._picture.with_suffix(".new")
        with open(os.open(whole, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as file:
            file.write(picture.data)
        whole.replace(self._picture)

    @contextlib.contextmanager
    def shown(self, newest: Callable[[], Picture | None], every_s: float | None = None) -> Iterator[None]:
        """While this lasts, pictures of ``newest`` are written when somebody asks for them."""
        over = threading.Event()

        def work() -> None:
            while not over.wait(EVERY_S if every_s is None else every_s):
                if _age(self._asked) <= ASKED_S and (picture := newest()) is not None:
                    with self._lock, contextlib.suppress(OSError):
                        if picture.at >= self._since:
                            self._write(picture)

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        try:
            yield
        finally:
            over.set()
            worker.join()
            self._picture.unlink(missing_ok=True)
