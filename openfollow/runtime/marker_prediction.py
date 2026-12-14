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
so the sent point never changes speed in a step: at the rise's pace, and at the return time's
from when the marker has clearly slowed down until the prediction is back near its target,
so after a stop it halts and eases back onto the marker instead of snapping. The pace is
chosen on the target's length smoothed, so a noisy source does not bias the lead. Below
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
# The return time's pace takes over below this share of the prediction and hands back above the second.
RETURN_BELOW = 0.7
RETURN_UNTIL = 0.95
# Time constant of the target length the pace is chosen on, so jitter does not choose it.
_PACE_SMOOTHING_S = 0.08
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
        _rest(state)
        return _NO_PREDICTION
    vx, vy = state.velocity[0], state.velocity[1]
    speed = math.hypot(vx, vy)
    low, full = PREDICTION_FADE_MPS
    fade = min(max((speed - low) / (full - low), 0.0), 1.0)
    scale = fade * min(speed, PREDICTION_MAX_SPEED_MPS) / speed * (horizon_ms / 1000.0) if fade else 0.0
    tx, ty = vx * scale, vy * scale
    seconds = max(dt, 0.0)
    if return_ms > 0:
        target_length, length = math.hypot(tx, ty), state.prediction_target_length
        share = RETURN_UNTIL if state.prediction_returning else RETURN_BELOW
        bound = share * math.hypot(*state.prediction)
        returning = target_length + (length - target_length) * math.exp(-seconds / _PACE_SMOOTHING_S) < bound
        rise_s = 0.0
        if returning and not state.prediction_returning and length >= bound:
            # Take the rise's pace up to the instant the smoothed length crosses, so the frame rate cannot move it.
            rise_s = min(_PACE_SMOOTHING_S * math.log((length - target_length) / (bound - target_length)), seconds)
            state.prediction, state.prediction_rate = _followed(state, (tx, ty), rise_s, _RISE_OMEGA)
        omega = RETURN_TIME_CONSTANTS * 1000.0 / return_ms if returning else _RISE_OMEGA
        state.prediction, state.prediction_rate = _followed(state, (tx, ty), seconds - rise_s, omega)
        state.prediction_returning = returning
        state.prediction_target_length = target_length + (length - target_length) * math.exp(
            -seconds / _PACE_SMOOTHING_S
        )
        return state.prediction
    px, py = state.prediction
    k = 1.0 - math.exp(-seconds / PREDICTION_RISE_S)
    nx, ny = px + (tx - px) * k, py + (ty - py) * k
    length, limit = math.hypot(nx, ny), math.hypot(tx, ty)
    if length > limit:
        nx, ny = nx * limit / length, ny * limit / length
    state.prediction, state.prediction_rate = (nx, ny), _NO_PREDICTION
    state.prediction_target_length, state.prediction_returning = math.hypot(tx, ty), False
    return state.prediction


def _rest(state: MarkerVelocityState) -> None:
    state.prediction = state.prediction_rate = _NO_PREDICTION
    state.prediction_target_length, state.prediction_returning = 0.0, False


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
