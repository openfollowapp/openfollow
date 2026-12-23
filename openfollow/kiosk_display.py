# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""What the kiosk session fell back to when Cage could not start on the display.

``packaging/debian/session.sh`` decides and hands its answer over in
``OPENFOLLOW_KIOSK_DISPLAY``; it is unset in a normal session and outside one.
"""

from __future__ import annotations

import functools
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

__all__ = ["KIOSK_DISPLAY_ENV", "KioskFallback", "current", "detect", "stats_entry"]

KIOSK_DISPLAY_ENV = "OPENFOLLOW_KIOSK_DISPLAY"


@dataclass(frozen=True)
class KioskFallback:
    # The session's word for it.
    reason: str
    # "error" without an Operator Screen, "caution" with one drawn on the CPU.
    level: str
    title: str
    step: str

    @property
    def screen(self) -> bool:
        """Whether an Operator Screen is on a display."""
        return self.level != "error"


_NO_SCREEN_STEP = (
    "The Operator Screen is off; markers and outputs keep running. "
    "Fix the graphics driver or the virtual machine's display, then restart the station."
)

_FALLBACKS = {
    fallback.reason: fallback
    for fallback in (
        KioskFallback(
            "software",
            "caution",
            "Operator Screen without 3D acceleration",
            "The picture can stutter. Turn on 3D acceleration or fix the graphics driver, then restart the station.",
        ),
        KioskFallback("no-device", "error", "No display: this station has no graphics device", _NO_SCREEN_STEP),
        KioskFallback("unusable", "error", "No display: the graphics device could not be used", _NO_SCREEN_STEP),
    )
}


def detect(environ: Mapping[str, str] = os.environ) -> KioskFallback | None:
    return _FALLBACKS.get(environ.get(KIOSK_DISPLAY_ENV, ""))


@functools.cache
def current() -> KioskFallback | None:
    """The running session's fallback, None on a normal display; it never changes while the app runs."""
    return detect()


def stats_entry() -> dict[str, Any] | None:
    """The ``system.kiosk_display`` entry of the runtime stats snapshot, None on a normal display."""
    fallback = current()
    if fallback is None:
        return None
    return {
        "reason": fallback.reason,
        "level": fallback.level,
        "title": fallback.title,
        "step": fallback.step,
        "screen": fallback.screen,
    }
