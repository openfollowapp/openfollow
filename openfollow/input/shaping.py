# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Shared analog-axis shaping: deadzone + response curve.

The gamepad sticks and the 3D mouse axes shape raw deflection the same way, so
the math lives here once. Both feed a raw value in ``[-1, 1]`` through a centre
deadzone (rescaled to the full range above the band) and a response curve.
Two axes that steer together go through ``shape_pair``, which keeps the
direction of the push; shaped one by one, a curve bends every diagonal.
"""

from __future__ import annotations

import math


def apply_curve(value: float, curve: str) -> float:
    """Response curve for a normalised magnitude in ``[0, 1]``.

    - ``linear``:      ``y = x``
    - ``logarithmic``: ``y = log(1 + 9x) / log(10)`` (fine control near centre)
    - ``quadratic``:   ``y = x^2``
    - ``s-law``:       ``y = 3x^2 - 2x^3`` (smooth ease-in / ease-out)

    An unknown curve name falls through to linear.
    """
    if curve == "logarithmic":
        return math.log1p(9.0 * value) / math.log(10.0)
    if curve == "quadratic":
        return value * value
    if curve == "s-law":
        return 3.0 * value * value - 2.0 * value * value * value
    return value


def shape_axis(value: float, deadzone: float, curve: str) -> float:
    """Deadzone + response curve for a raw axis value in ``[-1, 1]``.

    Deflection inside the deadzone reads as zero; above it the magnitude is
    rescaled so the band's edge maps to 0 and full deflection to 1, then shaped
    by ``curve``. ``deadzone >= 1`` makes the whole axis inert (and guards the
    ``1 - deadzone`` divisor against a divide-by-zero).
    """
    if deadzone >= 1.0 or abs(value) < deadzone:
        return 0.0
    sign = 1.0 if value > 0 else -1.0
    scaled = (abs(value) - deadzone) / (1.0 - deadzone)
    return sign * apply_curve(scaled, curve)


def shape_pair(x: float, y: float, deadzone_x: float, deadzone_y: float, curve: str) -> tuple[float, float]:
    """Deadzone + response curve for two axes that steer together.

    The curve applies to the length of the deflection, at most 1, so the
    direction stays and a diagonal is as fast as a straight push. Nothing moves
    while both axes are inside the deadzone. Axes with different deadzones each
    keep their own band, which takes its share out of the direction.
    """
    if deadzone_x != deadzone_y:
        x, y = shape_axis(x, deadzone_x, "linear"), shape_axis(y, deadzone_y, "linear")
        deadzone_x = 0.0
    larger, length = max(abs(x), abs(y)), math.hypot(x, y)
    if larger == 0.0 or larger < deadzone_x or deadzone_x >= 1.0:
        return 0.0, 0.0
    edge = deadzone_x * length / larger  # how far out the square deadzone ends in this direction
    past = min(1.0, (length - edge) / (1.0 - edge)) if edge < 1.0 else 1.0
    scale = apply_curve(past, curve) / length
    return x * scale, y * scale
