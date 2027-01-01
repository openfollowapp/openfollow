# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What HDMI of the station shows during a run, for people who are signed in to the web interface."""

from __future__ import annotations

import threading
from pathlib import Path

from station_check import live


class Screen:
    def __init__(self, memory: Path | None) -> None:
        self._live = None if memory is None else live.Live(memory)
        self._lock = threading.Lock()  # making a PNG takes a while, and several may ask at once
        self._at, self._png = 0.0, b""

    def picture(self) -> bytes | None:
        """The newest one as a PNG; asking for it has the run write the next one."""
        if self._live is None:
            return None
        with self._lock:
            found = self._live.ask()
            if found is None:
                return None
            at, picture = found
            if at != self._at:
                self._at, self._png = at, picture.small_png()
            return self._png
