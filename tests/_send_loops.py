# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""A stop event that lets an output's send loop run a fixed number of frames, without sleeping."""

from __future__ import annotations

import threading
from collections.abc import Callable


class StopsAfter(threading.Event):
    """Set after *frames* waits; *between* runs once, after the first frame."""

    def __init__(self, frames: int, between: Callable[[], object]) -> None:
        super().__init__()
        self._left = frames
        self._between: Callable[[], object] | None = between

    def wait(self, timeout: float | None = None) -> bool:
        self._left -= 1
        if self._between is not None:
            self._between()
            self._between = None
        if self._left <= 0:
            self.set()
        return self.is_set()
