# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Output prediction: the X/Y prediction a controlled marker's outputs send ahead of it.

A slow fixture aimed at the real position trails a walking performer. The prediction
is the marker's broadcast velocity times its horizon, so every output sends
where the marker will be that far ahead. Z is never predicted.

The prediction moves towards that target with a time constant, in length and direction,
and while the marker keeps its speed is never longer than it: a wobbling stick, a short
nudge or a turn never swings the sent point at once. Slowing down starts a return: the
prediction follows its target critically damped, from rest, until it has caught up, so after
a stop the sent point halts and eases back onto the marker instead of snapping, and walking
on or turning round during a return carries on from the speed it has. Below a walking pace
it fades out, so a marker at rest with a noisy source keeps still.
"""

from __future__ import annotations

import math

from openfollow.runtime.marker_velocity import MarkerVelocityState

# Ceiling on the speed a prediction is built from; a performer stays well under it.
PREDICTION_MAX_SPEED_MPS = 5.0
# No prediction this long after a repositioning (reset, OSC snap): the velocity it
# leaves behind decays over several frames and would throw the point past it.
PREDICTION_JUMP_HOLD_S = 0.5
# Time constant of a growing prediction.
PREDICTION_RISE_S = 0.25
# No prediction below the first speed, the full one from the second, linear between.
PREDICTION_FADE_MPS = (0.2, 0.5)
# Time constants after which a return from rest is within a tenth of where it started: (1 + x)e^-x = 0.1.
RETURN_TIME_CONSTANTS = 3.89
# A return this close to its target has caught up.
_RETURNED_M = 1e-4
_NO_PREDICTION: tuple[float, float] = (0.0, 0.0)


def prediction_offset(
    state: MarkerVelocityState, horizon_ms: int, dt: float, return_ms: int = 0
) -> tuple[float, float]:
    """Advance and return the X/Y shift *horizon_ms* ahead, *dt* seconds after the last call.

    *return_ms* is how long a prediction the marker has outrun by slowing down takes to come
    back to within a tenth; ``0`` takes it back at once.
    """
    if horizon_ms <= 0 or state.since_jump_s < PREDICTION_JUMP_HOLD_S:
        state.prediction = _NO_PREDICTION
        state.prediction_rate = _NO_PREDICTION
        state.prediction_returning = False
        return _NO_PREDICTION
    vx, vy = state.velocity[0], state.velocity[1]
    speed = math.hypot(vx, vy)
    low, full = PREDICTION_FADE_MPS
    fade = min(max((speed - low) / (full - low), 0.0), 1.0)
    scale = fade * min(speed, PREDICTION_MAX_SPEED_MPS) / speed * (horizon_ms / 1000.0) if fade else 0.0
    tx, ty = vx * scale, vy * scale
    px, py = state.prediction
    seconds = max(dt, 0.0)
    k = 1.0 - math.exp(-seconds / PREDICTION_RISE_S)
    nx, ny = px + (tx - px) * k, py + (ty - py) * k
    length, limit = math.hypot(nx, ny), math.hypot(tx, ty)
    if return_ms > 0 and (state.prediction_returning or length > limit):
        state.prediction, state.prediction_rate, state.prediction_returning = _returned(
            state, (tx, ty), seconds, return_ms
        )
        return state.prediction
    if length > limit:
        nx, ny = nx * limit / length, ny * limit / length
    state.prediction, state.prediction_rate, state.prediction_returning = (nx, ny), _NO_PREDICTION, False
    return state.prediction


def _returned(
    state: MarkerVelocityState, target: tuple[float, float], seconds: float, return_ms: int
) -> tuple[tuple[float, float], tuple[float, float], bool]:
    """One exact critically damped step towards *target*: the prediction, its rate, and whether it goes on."""
    omega = RETURN_TIME_CONSTANTS * 1000.0 / return_ms
    decay = math.exp(-omega * seconds)
    moved, rate = [], []
    for at, towards, velocity in zip(state.prediction, target, state.prediction_rate, strict=True):
        offset = at - towards
        push = velocity + omega * offset
        moved.append(towards + (offset + push * seconds) * decay)
        rate.append((velocity - omega * push * seconds) * decay)
    if math.dist(moved, target) < _RETURNED_M:
        return target, _NO_PREDICTION, False
    return (moved[0], moved[1]), (rate[0], rate[1]), True
