# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Output smoothing: the point every output sends eases into a move instead of stepping its speed.

The sent point follows its target, the marker's position with its lift and prediction, critically
damped and solved exactly per frame: its velocity never steps, starting or stopping, and it never runs
past a target that stops. The setting is how long a move from rest takes to come within a tenth. At a
steady speed the point trails by about twice the time constant times that speed, which a matching
prediction makes up for. A reposition moves it at once.
"""

from __future__ import annotations

import math

from openfollow.runtime.marker_prediction import RETURN_TIME_CONSTANTS
from openfollow.runtime.marker_velocity import MarkerVelocityState

Vec3 = tuple[float, float, float]
_ZERO: Vec3 = (0.0, 0.0, 0.0)


def smoothed_sent_point(
    state: MarkerVelocityState, target: Vec3, smoothing_ms: int, dt: float
) -> tuple[Vec3, Vec3] | None:
    """Advance the sent point towards *target*, *dt* seconds after the last call; return it and its velocity.

    ``None`` while *smoothing_ms* is ``0``: the target is sent as it is.
    """
    if smoothing_ms <= 0:
        state.sent, state.sent_rate = None, _ZERO
        return None
    if state.sent is None or state.since_reposition_s == 0.0:
        state.sent, state.sent_rate = target, _ZERO
        return target, _ZERO
    omega = RETURN_TIME_CONSTANTS / (smoothing_ms / 1000.0)
    seconds = max(dt, 0.0)
    decay = math.exp(-omega * seconds)
    moved, rate = [], []
    for at, towards, velocity in zip(state.sent, target, state.sent_rate, strict=True):
        offset = at - towards
        push = velocity + omega * offset
        moved.append(towards + (offset + push * seconds) * decay)
        rate.append((velocity - omega * push * seconds) * decay)
    state.sent, state.sent_rate = (moved[0], moved[1], moved[2]), (rate[0], rate[1], rate[2])
    return state.sent, state.sent_rate
