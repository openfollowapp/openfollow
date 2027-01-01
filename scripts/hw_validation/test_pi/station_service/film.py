# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What HDMI of the station shows right now, picture by picture, for people who are signed in to the web interface.

The capture card hands on finished JPEGs. It is open only while somebody looks, and a run always gets it: the service
lets go of it as soon as one begins.
"""

from __future__ import annotations

import fcntl
import math
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

from station_check import capture

RATE = 30
IDLE_S = 5.0  # after the last question the card is closed
LOOK_S = 0.1  # how often it is looked whether a run wants the card
WAIT_S = 4.0  # for a new picture; the first one takes the time the card shows its own logo
LOGO_S = 1.5
STUCK_S = 10.0  # without a picture the card is opened anew
JPEG = b"\xff\xd8", b"\xff\xd9"  # how one begins and ends

A_RUN = "A run uses the capture card. What it sees is on the page Status."
NO_CARD = "The capture card is not there. Look at its USB cable."
NO_PICTURE = "The capture card delivers no picture. Look whether the station is on."


class Film:
    def __init__(self, lock: Path, run_goes_on: Callable[[], bool]) -> None:
        self._lock, self._run_goes_on = lock, run_goes_on
        self._arrived = threading.Condition()
        self._worker: threading.Thread | None = None
        self._asked = self._opened = self._last = -math.inf
        self._number, self._picture = 0, b""
        self.trouble = ""  # why there is none

    def next(self, after: int) -> tuple[int, bytes] | None:
        """The newest picture with its number, once it is another one than ``after``."""
        with self._arrived:
            self._asked = time.monotonic()
            if self._worker is None:
                self.trouble = ""
                self._worker = threading.Thread(target=self._work, daemon=True)
                self._worker.start()
            if not self._arrived.wait_for(lambda: self._worker is None or self._is_new(after), WAIT_S):
                self.trouble = NO_PICTURE
            return (self._number, self._picture) if self._is_new(after) else None

    def _is_new(self, after: int) -> bool:
        return bool(self._picture) and self._number != after

    def _work(self) -> None:
        trouble = NO_PICTURE
        try:
            trouble = self._show()
        finally:
            with self._arrived:
                self._worker, self._picture, self.trouble = None, b"", trouble
                self._arrived.notify_all()

    def _show(self) -> str:
        if self._run_goes_on():
            return A_RUN
        device = capture.find_device()
        if device is None:
            return NO_CARD
        with self._lock.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return A_RUN
            command = capture.command(device, "MJPG", RATE)
            try:
                card = subprocess.Popen(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
                )
            except OSError:
                return NO_PICTURE
            self._opened = self._last = time.monotonic()
            reader = threading.Thread(target=capture.read, args=(card.stdout, self._keep), daemon=True)
            reader.start()
            wanted, stuck = True, False
            while reader.is_alive() and wanted and not stuck and time.monotonic() - self._asked < IDLE_S:
                reader.join(LOOK_S)
                wanted, stuck = not self._run_goes_on(), time.monotonic() - self._last > STUCK_S
            ended = stuck or not reader.is_alive()
            card.terminate()
            card.wait()
            reader.join()
            time.sleep(capture.CLOSED_S)  # whoever opens the card next gets whole pictures
        if not wanted:
            return A_RUN
        return NO_PICTURE if ended else ""

    def _keep(self, data: bytes) -> None:
        whole = data.startswith(JPEG[0]) and data.endswith(JPEG[1])
        if whole and time.monotonic() - self._opened >= LOGO_S:
            with self._arrived:
                self._number, self._picture, self._last = self._number + 1, data, time.monotonic()
                self._arrived.notify_all()
