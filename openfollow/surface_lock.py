# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Surface Lock: the station's own input devices do nothing; the network keeps working.

:class:`SurfaceLock` holds the state. The web UI, the API and OSC ask for a
change from their own threads (:meth:`SurfaceLock.request`); the frame loop takes
the latest request and applies it, so the lock, the screens it closes and the
config file change together. :class:`UnlockWatch` reads the unlock gestures
while locked.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable, Mapping
from typing import Any

# How long the mouse or 3D mouse buttons are held to unlock.
UNLOCK_HOLD_S = 3.0

# Where a change came from, for the log line.
SOURCE_MENU = "Settings menu"
SOURCE_WEB = "web UI"
SOURCE_API = "API"
SOURCE_OSC = "OSC"
SOURCE_CONFIG = "config file"
SOURCE_GAMEPAD = "gamepad A + B"
SOURCE_KEYBOARD = "keyboard A + B"
SOURCE_MOUSE = "mouse buttons held"
SOURCE_MOUSE3D = "3D mouse buttons held"


class SurfaceLock:
    """Whether the station's own input devices are locked.

    :attr:`locked` is what the frame loop applies; it changes only on the main
    loop, through :meth:`apply`. :meth:`request` may be called from any thread,
    latest wins; :attr:`wanted` is that request until the loop takes it.
    """

    def __init__(self, locked: bool = False, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._locked = bool(locked)
        self._request: tuple[bool, str] | None = None
        self.watch = UnlockWatch(clock)

    @property
    def locked(self) -> bool:
        return self._locked

    @property
    def wanted(self) -> bool:
        with self._lock:
            return self._request[0] if self._request is not None else self._locked

    def request(self, locked: bool, source: str) -> None:
        with self._lock:
            self._request = (bool(locked), source)

    def take_request(self) -> tuple[bool, str] | None:
        with self._lock:
            request, self._request = self._request, None
        return request

    def apply(self, locked: bool) -> bool:
        """Set the state on the main loop; True when it changed. Every change starts the unlock watch afresh."""
        changed = self._locked != bool(locked)
        self._locked = bool(locked)
        if changed:
            self.watch.reset()
        return changed


def is_surface_locked(app: Any) -> bool:
    """True while the app's surface is locked; False for an app without a lock."""
    lock = getattr(app, "_surface_lock", None)
    return bool(lock is not None and lock.locked)


class UnlockWatch:
    """The unlock gestures, read once a frame while locked.

    Each device reports how many of its two unlock inputs are held. A device
    counts only after it has had both released since the lock began, so the
    press that locked (or anything held across it) never unlocks. Pads and the
    keyboard unlock at once; the mouse and 3D mice after :data:`UNLOCK_HOLD_S`
    of holding both, and letting go starts the hold again.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._armed: set[Hashable] = set()
        self._held_since: dict[Hashable, float] = {}
        self._progress: float | None = None

    @property
    def progress(self) -> float | None:
        """How far the longest hold has run, 0 to 1; None when nothing is held."""
        return self._progress

    def reset(self) -> None:
        self._armed.clear()
        self._held_since.clear()
        self._progress = None

    def step(
        self,
        *,
        pads: Mapping[int, int],
        keyboard: int | None,
        mouse: int | None,
        pucks: Mapping[int, int],
    ) -> str | None:
        """Read one frame of held-input counts (0, 1 or 2); the source that unlocked, or None.

        ``None`` for the keyboard or the mouse means it is switched off; leave a
        pad or puck out for the same reason.
        """
        now = self._clock()
        instant: dict[Hashable, tuple[int, str]] = {("pad", i): (n, SOURCE_GAMEPAD) for i, n in pads.items()}
        held_long: dict[Hashable, tuple[int, str]] = {("puck", i): (n, SOURCE_MOUSE3D) for i, n in pucks.items()}
        if keyboard is not None:
            instant["keyboard"] = (keyboard, SOURCE_KEYBOARD)
        if mouse is not None:
            held_long["mouse"] = (mouse, SOURCE_MOUSE)
        present = set(instant) | set(held_long)
        self._armed &= present
        self._held_since = {key: since for key, since in self._held_since.items() if key in present}

        unlocked: str | None = None
        progress: float | None = None
        for key, (held, source) in (*instant.items(), *held_long.items()):
            if held <= 0:
                self._armed.add(key)
            if held < 2 or key not in self._armed:
                self._held_since.pop(key, None)
                continue
            if key in instant:
                unlocked = unlocked or source
                continue
            since = self._held_since.setdefault(key, now)
            fraction = min(1.0, (now - since) / UNLOCK_HOLD_S)
            progress = fraction if progress is None else max(progress, fraction)
            if fraction >= 1.0:
                unlocked = unlocked or source
        self._progress = progress
        return unlocked
