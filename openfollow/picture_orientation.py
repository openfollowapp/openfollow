# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""A video input's picture orientation: a source correction applied before anything reads the picture."""

from __future__ import annotations

# (stored value, label, videoflip method)
PICTURE_ORIENTATIONS: tuple[tuple[str, str, str | None], ...] = (
    ("normal", "Normal", None),
    ("rotate_180", "Rotate 180°", "rotate-180"),
    ("mirror_horizontal", "Mirror horizontally", "horizontal-flip"),
    ("mirror_vertical", "Mirror vertically", "vertical-flip"),
)
ORIENTATION_VALUES = tuple(value for value, _label, _method in PICTURE_ORIENTATIONS)
DEFAULT_ORIENTATION = "normal"
# Which picture axes each orientation turns over: (left-right, top-bottom).
ORIENTATION_FLIPS: dict[str, tuple[bool, bool]] = {
    "normal": (False, False),
    "rotate_180": (True, True),
    "mirror_horizontal": (True, False),
    "mirror_vertical": (False, True),
}


def flip_method(orientation: str) -> str | None:
    """The ``videoflip`` method for ``orientation``; None for Normal or a value that is none of them."""
    return next((method for value, _label, method in PICTURE_ORIENTATIONS if value == orientation), None)


def flips_between(old: str, new: str) -> tuple[bool, bool]:
    """Which axes the corrected picture turns over when ``old`` becomes ``new``."""
    (old_h, old_v), (new_h, new_v) = (
        ORIENTATION_FLIPS.get(old, (False, False)),
        ORIENTATION_FLIPS.get(new, (False, False)),
    )
    return old_h != new_h, old_v != new_v
