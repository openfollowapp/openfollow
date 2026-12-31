# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The capture card on the station's HDMI output, kept open for a whole run.

The card shows its own logo for a second or two after it was opened, so it is opened once, before the
station gets its test settings, and the newest picture is at hand the moment a check fails.
"""

from __future__ import annotations

import contextlib
import subprocess
import threading
import time
from pathlib import Path

DEVICES = Path("/dev/v4l/by-id")
START, END = b"\xff\xd8\xff", b"\xff\xd9"
MAX_BUFFER = 16_000_000
FRESH_S = 2.0


def find_device(devices: Path = DEVICES) -> str | None:
    found = sorted(str(path) for path in devices.glob("*-video-index0"))
    return found[0] if found else None


class Capture:
    def __init__(self, command: list[str]) -> None:
        self._newest: tuple[float, bytes] | None = None
        self._process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True
        )
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    @classmethod
    def open(cls, device: str) -> Capture:
        size = "--set-fmt-video=width=1920,height=1080,pixelformat=MJPG"
        return cls(["v4l2-ctl", "-d", device, size, "--set-parm=10", "--stream-mmap", "--stream-to=-"])

    def _read(self) -> None:
        assert self._process.stdout is not None
        buffer = b""
        while chunk := self._process.stdout.read1(1 << 20):
            buffer += chunk
            while (start := buffer.find(START)) >= 0 and (end := buffer.find(END, start)) >= 0:
                self._newest = time.monotonic(), buffer[start : end + len(END)]
                buffer = buffer[end + len(END) :]
            buffer = buffer[-MAX_BUFFER:]

    def save(self, path: Path) -> bool:
        """Write the newest picture; ``False`` when the card delivers none."""
        newest = self._newest
        if newest is None or time.monotonic() - newest[0] > FRESH_S:
            return False
        path.write_bytes(newest[1])
        return True

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._process.terminate()
        self._process.wait()
        self._thread.join()
