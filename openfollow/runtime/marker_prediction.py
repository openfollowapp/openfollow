# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Output prediction: the X/Y prediction a controlled marker's outputs send ahead of it.

A slow fixture aimed at the real position trails a walking performer. The prediction
is the marker's broadcast velocity times its horizon, so every output sends
where the marker will be that far ahead. Z is never predicted.

The prediction moves towards that target with a time constant, in length and direction,
and is never longer than it: a wobbling stick, a short nudge or a turn never swings the
sent point at once. With a return time it instead follows its target critically damped,
so the sent point never changes speed in a step: at the rise's pace while the target is
about as long or longer, and at the return time's once the marker has clearly slowed
down, so after a stop it halts and eases back onto the marker instead of snapping. Below
a walking pace it fades out, so a marker at rest with a noisy source keeps still.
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
# With a return time, growth is within a tenth of its way when the rise's lerp is.
_RISE_OMEGA = RETURN_TIME_CONSTANTS / (PREDICTION_RISE_S * math.log(10.0))
# The return time's pace takes over below this share of the prediction, so jitter is followed alike both ways.
RETURN_BELOW = 0.7
# A prediction returning to none this close to it is over.
_RETURNED_M = 1e-4
_NO_PREDICTION: tuple[float, float] = (0.0, 0.0)


def prediction_offset(
    state: MarkerVelocityState, horizon_ms: int, dt: float, return_ms: int = 0
) -> tuple[float, float]:
    """Advance and return the X/Y shift *horizon_ms* ahead, *dt* seconds after the last call.

    *return_ms* is how long a prediction the marker has outrun by slowing down takes to come
    back to within a tenth; ``0`` takes it back at once, the lerp alone.
    """
    if horizon_ms <= 0 or state.since_jump_s < PREDICTION_JUMP_HOLD_S:
        state.prediction = _NO_PREDICTION
        state.prediction_rate = _NO_PREDICTION
        return _NO_PREDICTION
    vx, vy = state.velocity[0], state.velocity[1]
    speed = math.hypot(vx, vy)
    low, full = PREDICTION_FADE_MPS
    fade = min(max((speed - low) / (full - low), 0.0), 1.0)
    scale = fade * min(speed, PREDICTION_MAX_SPEED_MPS) / speed * (horizon_ms / 1000.0) if fade else 0.0
    tx, ty = vx * scale, vy * scale
    seconds = max(dt, 0.0)
    if return_ms > 0:
        slowed = math.hypot(tx, ty) < RETURN_BELOW * math.hypot(*state.prediction)
        omega = RETURN_TIME_CONSTANTS * 1000.0 / return_ms if slowed else _RISE_OMEGA
        state.prediction, state.prediction_rate = _followed(state, (tx, ty), seconds, omega)
        return state.prediction
    px, py = state.prediction
    k = 1.0 - math.exp(-seconds / PREDICTION_RISE_S)
    nx, ny = px + (tx - px) * k, py + (ty - py) * k
    length, limit = math.hypot(nx, ny), math.hypot(tx, ty)
    if length > limit:
        nx, ny = nx * limit / length, ny * limit / length
    state.prediction, state.prediction_rate = (nx, ny), _NO_PREDICTION
    return state.prediction


def _followed(
    state: MarkerVelocityState, target: tuple[float, float], seconds: float, omega: float
) -> tuple[tuple[float, float], tuple[float, float]]:
    """One exact critically damped step of the prediction towards *target*, and its new rate."""
    decay = math.exp(-omega * seconds)
    moved, rate = [], []
    for at, towards, velocity in zip(state.prediction, target, state.prediction_rate, strict=True):
        offset = at - towards
        push = velocity + omega * offset
        moved.append(towards + (offset + push * seconds) * decay)
        rate.append((velocity - omega * push * seconds) * decay)
    if target == _NO_PREDICTION and math.hypot(*moved) < _RETURNED_M:
        return _NO_PREDICTION, _NO_PREDICTION
    return (moved[0], moved[1]), (rate[0], rate[1])
