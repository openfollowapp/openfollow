# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Hands memory the process freed back to the system.

glibc keeps what a thread frees in that thread's heap. A closed video pipeline
and a finished diagnostics bundle leave tens of MB in the heaps of threads that
have ended, and the next ones work on other heaps, so a station that loses its
source all night keeps growing unless the free pages are returned.
"""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

# Long enough for a stream of an unreachable source to close and for a bundle to reach the browser or a USB stick.
SETTLE_S = 30.0


def _load_trim() -> Callable[[int], int] | None:
    """glibc's ``malloc_trim``; ``None`` with another C library (macOS, musl)."""
    try:
        trim = ctypes.CDLL(None).malloc_trim
    except (OSError, AttributeError, TypeError):
        return None
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int
    return trim


class FreeMemory:
    """Returns free memory once what was announced has settled, on a thread of its own.

    Every ``give_back_soon`` is followed by a pass that starts at least *settle_s*
    after it; the calls of one outage share a pass.
    """

    def __init__(
        self,
        trim: Callable[[int], int] | None,
        *,
        settle_s: float = SETTLE_S,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._trim = trim
        self._settle_s = settle_s
        self._sleep = sleep
        self._asked = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def give_back_soon(self) -> None:
        """Never blocks or raises: the callers are the frame loop and the web threads."""
        if self._trim is None:
            return
        self._asked.set()
        with self._lock:
            if self._thread is not None:
                return
            thread = threading.Thread(target=self._run, args=(self._trim,), daemon=True, name="FreeMemory")
            try:
                thread.start()
            except RuntimeError:
                logger.warning("Free memory is not returned to the system: no thread for it.")
                return
            self._thread = thread

    def _run(self, trim: Callable[[int], int]) -> None:
        while True:
            self._asked.wait()
            self._asked.clear()
            self._sleep(self._settle_s)
            trim(0)


_free_memory = FreeMemory(_load_trim())


def give_back_soon() -> None:
    """Call after freeing something large: a video pipeline or a diagnostics bundle."""
    _free_memory.give_back_soon()
