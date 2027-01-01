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
a walking pace it fades out, so a marker at rest with a noisy source keeps still. Switched
off, a prediction comes back onto the marker over the return time it last had.

A marker steered by a stick (gamepad, 3D Mouse, touch remote) runs on ``STICK_PACE``: its speed changes
gradually and its deadzone keeps it still at rest, so its prediction builds up faster, fades out lower and
takes up the return time sooner.

At a reversal, when the marker turns back against its prediction, a profile can drop the
prediction at once or turn it ahead in the new direction instead of letting it come back. Turning
ahead also acts at a turn back that took long enough for the prediction to come back meanwhile.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from openfollow.runtime.marker_velocity import MarkerVelocityState

# Ceiling on the speed a prediction is built from; a performer stays well under it.
PREDICTION_MAX_SPEED_MPS = 5.0
# No prediction this long after a repositioning (reset, OSC snap): the velocity it
# leaves behind decays over several frames and would throw the point past it.
PREDICTION_JUMP_HOLD_S = 0.5
# Time constant of a growing prediction, unless a stick steers the marker.
PREDICTION_RISE_S = 0.25
# No prediction below the first speed, the full one from the second, linear between.
PREDICTION_FADE_MPS = (0.2, 0.5)
# Time constants after which a return from rest is within a tenth of where it started: (1 + x)e^-x = 0.1.
RETURN_TIME_CONSTANTS = 3.89
# The return time's pace takes over below this share of the prediction and hands back above the second.
RETURN_BELOW = 0.7
RETURN_UNTIL = 0.95
# Time constant of the target length the pace is chosen on, so jitter does not choose it.
_PACE_SMOOTHING_S = 0.08
# A shorter return would follow the velocity estimate's noise and step the sent point's speed.
_RETURN_MIN_S = 0.2
# A prediction returning to none this close to it is over.
_RETURNED_M = 1e-4
# Summed frame times land a hair past a limit they equal.
_AGE_TOLERANCE_S = 1e-6
_NO_PREDICTION: tuple[float, float] = (0.0, 0.0)
# A reversal: the heading more than this far round from a prediction at least this long, at a speed the
# prediction acts at, held this long so noise at a stop never throws the light.
REVERSAL_ANGLE_DEG = 120.0
REVERSAL_MIN_LEAD_M = 0.05
REVERSAL_HOLD_S = 0.05
# Turning ahead also counts a turn back within this long, however little of the prediction is left,
# with the marker at the speed a full prediction needs before and after; only the new heading is held.
REVERSAL_TURN_S = 0.25
_REVERSAL_COS = math.cos(math.radians(REVERSAL_ANGLE_DEG))


@dataclass(frozen=True)
class PredictionPace:
    """How fast a prediction grows, the speeds it fades in between, and when the return time takes over.

    A faster rise needs a smaller ``smoothing_s`` and a higher ``return_below``: a prediction that comes
    down with its target at the rise's pace never leaves it far enough behind for the return time to act.
    """

    rise_s: float
    fade_mps: tuple[float, float]
    smoothing_s: float
    return_below: float
    return_until: float
    return_min_s: float

    @property
    def rise_omega(self) -> float:
        """The follower's pace: with a return time, growth is within a tenth of its way when the rise's lerp is."""
        return RETURN_TIME_CONSTANTS / (self.rise_s * math.log(10.0))


DEFAULT_PACE = PredictionPace(
    PREDICTION_RISE_S, PREDICTION_FADE_MPS, _PACE_SMOOTHING_S, RETURN_BELOW, RETURN_UNTIL, _RETURN_MIN_S
)
STICK_PACE = PredictionPace(
    rise_s=0.05, fade_mps=(0.05, 0.15), smoothing_s=0.0, return_below=0.9, return_until=0.98, return_min_s=0.1
)

# Where a stick took a marker in one frame: its X/Y before and after.
StickMove = tuple[tuple[float, float], tuple[float, float]]


def note_stick(state: MarkerVelocityState, xy: tuple[float, float], move: StickMove | None) -> None:
    """Note whether a stick alone brought the marker to *xy*; a marker standing still keeps its last answer.

    Call before ``estimate_marker_velocity``, which moves the last frame's position on.
    """
    prev = state.xy.prev
    if prev is not None and xy != prev:
        state.stick = move == (prev, xy)


def _pace(state: MarkerVelocityState) -> PredictionPace:
    return STICK_PACE if state.stick else DEFAULT_PACE


def _prediction_target(velocity: tuple[float, ...], horizon_ms: int, pace: PredictionPace) -> tuple[float, float]:
    """Where the prediction heads for at *velocity*: the X/Y distance covered in *horizon_ms*, faded and capped."""
    vx, vy = velocity[0], velocity[1]
    speed = math.hypot(vx, vy)
    low, full = pace.fade_mps
    fade = min(max((speed - low) / (full - low), 0.0), 1.0)
    scale = fade * min(speed, PREDICTION_MAX_SPEED_MPS) / speed * (horizon_ms / 1000.0) if fade else 0.0
    return vx * scale, vy * scale


def _turned_back(state: MarkerVelocityState, dt: float) -> bool:
    """Note the marker's heading; whether it is a reversal of one it had within ``REVERSAL_TURN_S``."""
    if state.since_jump_s < PREDICTION_JUMP_HOLD_S:
        state.headings = ()
        return False
    # The hold runs on top, or a turn that took the whole time would age out before it is confirmed.
    limit = REVERSAL_TURN_S + state.reversal_s + _AGE_TOLERANCE_S
    aged = ((age + dt, hx, hy) for age, hx, hy in state.headings)
    state.headings = tuple(heading for heading in aged if heading[0] <= limit)
    vx, vy = state.velocity[0], state.velocity[1]
    speed = math.hypot(vx, vy)
    if speed < PREDICTION_FADE_MPS[1]:
        return False
    hx, hy = vx / speed, vy / speed
    turned = any(hx * ox + hy * oy < _REVERSAL_COS for _, ox, oy in state.headings)
    state.headings = (*state.headings, (0.0, hx, hy))
    return turned


def turn_at_reversal(state: MarkerVelocityState, reversal: str, horizon_ms: int, dt: float) -> bool:
    """At a reversal, drop the prediction (``marker``) or turn it ahead (``ahead``); return whether it jumped.

    ``glide`` leaves it to come back over the return time, as after a stop.
    """
    lx, ly = state.prediction
    vx, vy = state.velocity[0], state.velocity[1]
    lead, speed = math.hypot(lx, ly), math.hypot(vx, vy)
    acts = reversal in ("marker", "ahead") and horizon_ms > 0
    against = (
        acts
        and lead >= REVERSAL_MIN_LEAD_M
        and speed >= PREDICTION_FADE_MPS[0]
        and lx * vx + ly * vy < _REVERSAL_COS * lead * speed
    )
    if acts and reversal == "ahead":
        against = _turned_back(state, max(dt, 0.0)) or against
    else:
        state.headings = ()
    if not against:
        state.reversal_s = 0.0
        return False
    state.reversal_s += max(dt, 0.0)
    if state.reversal_s < REVERSAL_HOLD_S:
        return False
    state.reversal_s, state.headings = 0.0, ()
    turned = _prediction_target(state.velocity, horizon_ms, _pace(state)) if reversal == "ahead" else _NO_PREDICTION
    state.prediction, state.prediction_rate = turned, _NO_PREDICTION
    state.prediction_target_length, state.prediction_returning = math.hypot(*turned), False
    return True


def prediction_offset(
    state: MarkerVelocityState, horizon_ms: int, dt: float, return_ms: int = 0
) -> tuple[float, float]:
    """Advance and return the X/Y shift *horizon_ms* ahead, *dt* seconds after the last call.

    *return_ms* is how long a prediction the marker has outrun by slowing down takes to come
    back to within a tenth; ``0`` takes it back at once, the lerp alone.
    """
    if state.since_jump_s < PREDICTION_JUMP_HOLD_S:
        state.prediction = state.prediction_rate = _NO_PREDICTION
        return _NO_PREDICTION
    seconds = max(dt, 0.0)
    if horizon_ms <= 0:
        return _returned_to_none(state, seconds)
    state.prediction_return_ms = return_ms
    pace = _pace(state)
    tx, ty = _prediction_target(state.velocity, horizon_ms, pace)
    if return_ms > 0:
        target_length, length = math.hypot(tx, ty), state.prediction_target_length
        kept = math.exp(-seconds / pace.smoothing_s) if pace.smoothing_s else 0.0
        smoothed = target_length + (length - target_length) * kept
        rise_s = 0.0
        if state.prediction_returning:
            returning = smoothed < pace.return_until * math.hypot(*state.prediction)
        else:
            bound = pace.return_below * math.hypot(*state.prediction)
            returning = smoothed < bound
            if returning and length >= bound:
                # Take the rise's pace up to the instant the smoothed length crosses, so the frame rate barely moves it.
                rise_s = min(pace.smoothing_s * math.log((length - target_length) / (bound - target_length)), seconds)
                state.prediction, state.prediction_rate = _followed(state, (tx, ty), rise_s, pace.rise_omega)
        omega = RETURN_TIME_CONSTANTS / max(return_ms / 1000.0, pace.return_min_s) if returning else pace.rise_omega
        state.prediction, state.prediction_rate = _followed(state, (tx, ty), seconds - rise_s, omega)
        state.prediction_returning, state.prediction_target_length = returning, smoothed
        return state.prediction
    px, py = state.prediction
    k = 1.0 - math.exp(-seconds / pace.rise_s)
    nx, ny = px + (tx - px) * k, py + (ty - py) * k
    length, limit = math.hypot(nx, ny), math.hypot(tx, ty)
    if length > limit:
        nx, ny = nx * limit / length, ny * limit / length
    state.prediction, state.prediction_rate = (nx, ny), _NO_PREDICTION
    state.prediction_target_length, state.prediction_returning = math.hypot(tx, ty), False
    return state.prediction


def _returned_to_none(state: MarkerVelocityState, seconds: float) -> tuple[float, float]:
    """Switched off, bring the prediction back onto the marker over the return time it last had."""
    state.prediction_target_length, state.prediction_returning = 0.0, True
    if state.prediction == _NO_PREDICTION:
        state.prediction_rate = _NO_PREDICTION
        return _NO_PREDICTION
    if state.prediction_return_ms > 0:
        omega = RETURN_TIME_CONSTANTS / max(state.prediction_return_ms / 1000.0, _pace(state).return_min_s)
        state.prediction, state.prediction_rate = _followed(state, _NO_PREDICTION, seconds, omega)
        return state.prediction
    k = math.exp(-seconds / PREDICTION_RISE_S)
    px, py = state.prediction[0] * k, state.prediction[1] * k
    state.prediction = _NO_PREDICTION if math.hypot(px, py) < _RETURNED_M else (px, py)
    state.prediction_rate = _NO_PREDICTION
    return state.prediction


def _followed(
    state: MarkerVelocityState, target: tuple[float, float], seconds: float, omega: float
) -> tuple[tuple[float, float], tuple[float, float]]:
    """One exact critically damped step of the prediction towards *target*, and its new rate.

    A rate from a stick's rise is more than a slower pace can stop: what that pace cannot take fades
    out at the rise's pace beside it (``prediction_coast``), so the prediction never runs past its target.
    """
    brake = STICK_PACE.rise_omega
    if omega >= brake:
        state.prediction_fast, state.prediction_coast = True, _NO_PREDICTION
    elif state.prediction_rate == _NO_PREDICTION:
        # At rest, or set at once by a jump: nothing is left to coast.
        state.prediction_fast, state.prediction_coast = False, _NO_PREDICTION
    elif state.prediction_fast:
        state.prediction_fast = False
        state.prediction_coast = (
            _excess_rate(state.prediction[0] - target[0], state.prediction_rate[0], omega, brake),
            _excess_rate(state.prediction[1] - target[1], state.prediction_rate[1], omega, brake),
        )
    decay, fade = math.exp(-omega * seconds), math.exp(-brake * seconds)
    moved, rate = [], []
    for at, towards, velocity, coast in zip(
        state.prediction, target, state.prediction_rate, state.prediction_coast, strict=True
    ):
        # The slower pace follows from where the coasting part will have come to rest.
        offset = at + coast / brake - towards
        push = velocity - coast + omega * offset
        moved.append(towards + (offset + push * seconds) * decay - coast * fade / brake)
        rate.append((velocity - coast - omega * push * seconds) * decay + coast * fade)
    state.prediction_coast = state.prediction_coast[0] * fade, state.prediction_coast[1] * fade
    if target == _NO_PREDICTION and math.hypot(*moved) < _RETURNED_M:
        return _NO_PREDICTION, _NO_PREDICTION
    return (moved[0], moved[1]), (rate[0], rate[1])


def _excess_rate(offset: float, rate: float, omega: float, brake: float) -> float:
    """The part of *rate* a follower at *omega* cannot stop at its target, *offset* away, fading out at *brake*."""
    if offset * rate > 0.0:
        return rate
    if abs(rate) <= omega * abs(offset):
        return 0.0
    # Shared so that the rest just stops at the target from where the excess ends.
    kept = -omega * (brake * offset + rate) / (brake - omega)
    return rate - kept if kept * rate > 0.0 else rate
