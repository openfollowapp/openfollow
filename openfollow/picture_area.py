# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Where the video's picture sits on the Operator Screen.

The display keeps the picture's shape, so on a screen of another shape black bars lie beside or above it. The
camera is calibrated against the picture: everything drawn on the stage, and every pointer position read as a
place on it, goes through this area, never the whole canvas.
"""

from __future__ import annotations


def picture_area(shape: tuple[int, int] | None, width: int, height: int) -> tuple[int, int, int, int]:
    """The picture of ``shape`` centred in a ``width`` x ``height`` canvas, as (x, y, width, height) in whole units.

    The whole canvas without a picture, and where the bars would be no wider than the rounding.
    """
    if shape is None or shape[0] <= 0 or shape[1] <= 0 or width <= 0 or height <= 0:
        return 0, 0, width, height
    scale = min(width / shape[0], height / shape[1])
    w, h = max(1, round(shape[0] * scale)), max(1, round(shape[1] * scale))
    if width - w <= 1 and height - h <= 1:
        return 0, 0, width, height
    return (width - w) // 2, (height - h) // 2, w, h
