# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The capture card on the station's HDMI output, kept open for a whole run.

The card shows its own logo for a second or two after it was opened, so it is opened once, before the
station gets its test settings, and the newest picture is at hand the moment a check fails. The pictures are not
compressed: compressed ones could not be read without more than the standard library. For the evenness of a movement
the card is opened a second time, for all 60 pictures of a second, compressed: whether two are the same shows anyway.
"""

from __future__ import annotations

import contextlib
import hashlib
import struct
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO

from .picture import HEIGHT, SIZE, WIDTH, Picture

DEVICES = Path("/dev/v4l/by-id")
MAGIC = b"rdhV"  # v4l2-ctl puts it before each picture, with the length
FRESH_S = 2.0
DELAY_S = 1.0  # from a move of a marker to the first picture here that shows it: 0.77 s measured


LOGO_S = 3.0  # how long after opening the card may still show its own logo: 1.4 s measured
CLOSED_S = 1.0  # opened again at once, it hands on pictures of a wrong length


def find_device(devices: Path = DEVICES) -> str | None:
    found = sorted(str(path) for path in devices.glob("*-video-index0"))
    return found[0] if found else None


def command(device: str, pixels: str, rate: int) -> list[str]:
    """What writes the pictures of the card to its output, for ``read``."""
    size = f"--set-fmt-video=width={WIDTH},height={HEIGHT},pixelformat={pixels}"
    return ["v4l2-ctl", "-d", device, size, f"--set-parm={rate}", "--stream-mmap", "--stream-to-hdr=-"]


def read(stream: IO[bytes], keep: Callable[[bytes], None]) -> None:
    while len(header := stream.read(8)) == 8:
        magic, length = struct.unpack("!4sI", header)
        if magic != MAGIC:
            return
        keep(stream.read(length))


class Capture:
    def __init__(self, command: list[str], fluent: list[str]) -> None:
        self._newest: Picture | None = None
        self._arrived = threading.Condition()
        self._command, self._fluent = command, fluent
        self._start(command, self._keep)

    @classmethod
    def open(cls, device: str) -> Capture:
        return cls(command(device, "YUYV", 5), command(device, "MJPG", 60))

    def _start(self, command: list[str], keep: Callable[[bytes], None]) -> None:
        self._process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True
        )
        self._thread = threading.Thread(target=read, args=(self._process.stdout, keep), daemon=True)
        self._thread.start()

    def _keep(self, data: bytes) -> None:
        if len(data) == SIZE:  # the card also hands on pictures it has not got whole
            with self._arrived:
                self._newest = Picture(data, time.monotonic())
                self._arrived.notify_all()

    def fluent(self, during: Callable[[], None]) -> list[tuple[float, bytes]]:
        """Every picture the station shows while ``during`` runs: when it came, and a sum that tells it from others."""
        seen: list[tuple[float, bytes]] = []
        self.close()
        time.sleep(CLOSED_S)
        try:
            self._start(self._fluent, lambda data: seen.append((time.monotonic(), hashlib.sha256(data).digest())))
            time.sleep(LOGO_S)
            during()
        finally:
            self.close()
            time.sleep(CLOSED_S)
            self._start(self._command, self._keep)
            time.sleep(LOGO_S)
        return seen

    def newest(self) -> Picture | None:
        """The last picture; ``None`` when the card delivers none."""
        newest = self._newest
        return newest if newest is not None and time.monotonic() - newest.at <= FRESH_S else None

    def next(self, wait_s: float = 3.0) -> Picture | None:
        """A picture of what the station shows from now on."""
        after = time.monotonic() + DELAY_S
        with self._arrived:
            self._arrived.wait_for(lambda: self._newest is not None and self._newest.at >= after, wait_s)
            newest = self._newest
        return newest if newest is not None and newest.at >= after else None

    def save(self, path: Path) -> bool:
        """Write the newest picture; ``False`` when the card delivers none."""
        newest = self.newest()
        if newest is None:
            return False
        path.write_bytes(newest.png())
        return True

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._process.terminate()
        self._process.wait()
        self._thread.join()
