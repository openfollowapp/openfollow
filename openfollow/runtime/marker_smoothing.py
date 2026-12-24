# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Output smoothing: the point every output sends eases into a move instead of stepping its speed.

The sent point follows its target, the marker's position with its lift and prediction, critically
damped and solved exactly per frame: its velocity never steps, and once following it never runs past
a target that stops. The setting is how long a move from rest takes to come within a tenth. At a
steady speed the point trails by about twice the time constant times that speed, which a prediction
of about half the setting makes up for. A reposition lands at once; switched off, the lag fades out.
"""

from __future__ import annotations

import math

from openfollow.runtime.marker_prediction import RETURN_TIME_CONSTANTS
from openfollow.runtime.marker_velocity import MarkerVelocityState, clamped_speed

Vec3 = tuple[float, float, float]
_ZERO: Vec3 = (0.0, 0.0, 0.0)
# Closer and slower than this the point has arrived: it lands on the target rather than creeping on.
_SETTLED_M = 1e-4
_SETTLED_MPS = 0.005


def _follow(at: Vec3, rate: Vec3, towards: Vec3, omega: float, seconds: float) -> tuple[Vec3, Vec3]:
    """One exact step of the critically damped follower: where it is after *seconds*, and its velocity."""
    decay = math.exp(-omega * seconds)
    moved, moving = [], []
    for position, goal, speed in zip(at, towards, rate, strict=True):
        offset = position - goal
        push = speed + omega * offset
        moved.append(goal + (offset + push * seconds) * decay)
        moving.append((speed - omega * push * seconds) * decay)
    return (moved[0], moved[1], moved[2]), (moving[0], moving[1], moving[2])


def _travelled(start: Vec3, end: Vec3, seconds: float, rate: Vec3) -> Vec3:
    """The speed the point moved at over the frame, *rate* for one of no length.

    The follower takes its target as standing still for the frame, so its velocity at the end of one
    is below the speed of a point that keeps up with a moving target.
    """
    if seconds <= 0.0:
        return rate
    dx, dy, dz = _minus(end, start)
    return dx / seconds, dy / seconds, dz / seconds


def _settled(offset: Vec3, rate: Vec3) -> bool:
    return math.hypot(*offset) < _SETTLED_M and math.hypot(*rate) < _SETTLED_MPS


def _omega(smoothing_ms: int) -> float:
    return RETURN_TIME_CONSTANTS / (smoothing_ms / 1000.0)


def smoothed_sent_point(
    state: MarkerVelocityState, target: Vec3, smoothing_ms: int, dt: float, velocity: Vec3
) -> tuple[Vec3, Vec3] | None:
    """Advance the sent point towards *target*, *dt* seconds after the last call; return it and the speed to send.

    *velocity* is the marker's own estimate. ``None`` once the target is sent as it is: smoothing off, and
    what it left behind faded out.
    """
    seconds = max(dt, 0.0)
    if state.since_reposition_s == 0.0:
        state.fade = None
        if smoothing_ms <= 0:
            state.sent, state.sent_rate = None, _ZERO
            return None
        # It lands still, as it stays: the jump's speed in the velocity estimate is no motion.
        state.sent, state.sent_rate, state.smoothing_ms = target, _ZERO, smoothing_ms
        return target, _ZERO
    if smoothing_ms <= 0:
        return _fade_out(state, target, seconds, velocity)
    if state.sent is None:
        if state.fade is None:
            # Switched on, the point carries on at the marker's speed.
            state.sent, state.sent_rate = target, clamped_speed(velocity)
        else:
            # Switched back on while fading out, it carries on from where the fade had it.
            offset, offset_rate = _follow(*state.fade, _ZERO, _omega(state.smoothing_ms), seconds)
            state.fade = None
            state.sent, state.sent_rate = _plus(target, offset), _plus(clamped_speed(velocity), offset_rate)
        state.smoothing_ms = smoothing_ms
        return state.sent, clamped_speed(state.sent_rate)
    state.smoothing_ms = smoothing_ms
    sent, sent_rate = _follow(state.sent, state.sent_rate, target, _omega(smoothing_ms), seconds)
    if _settled(_minus(sent, target), sent_rate):
        state.sent, state.sent_rate = target, _ZERO
        return target, _ZERO
    speed = _travelled(state.sent, sent, seconds, sent_rate)
    state.sent, state.sent_rate = sent, sent_rate
    return sent, clamped_speed(speed)


def land_sent_point(state: MarkerVelocityState, target: Vec3, velocity: Vec3) -> None:
    """Put the sent point on *target* at once, at the marker's speed: a jump is sent as it is, not eased."""
    state.fade = None
    if state.sent is not None:
        state.sent, state.sent_rate = target, clamped_speed(velocity)


def _fade_out(state: MarkerVelocityState, target: Vec3, seconds: float, velocity: Vec3) -> tuple[Vec3, Vec3] | None:
    """Switched off, ease the point's offset from the target out at the last smoothing, so it never steps."""
    moving = clamped_speed(velocity)
    if state.sent is not None:
        # The follower's step for this frame, then its offset is carried with the target while it fades.
        sent, sent_rate = _follow(state.sent, state.sent_rate, target, _omega(state.smoothing_ms), seconds)
        speed = _travelled(state.sent, sent, seconds, sent_rate)
        state.fade = (_minus(sent, target), _minus(speed, moving))
        state.sent, state.sent_rate = None, _ZERO
    elif state.fade is not None:
        state.fade = _follow(*state.fade, _ZERO, _omega(state.smoothing_ms), seconds)
    if state.fade is None or _settled(*state.fade):
        state.fade = None
        return None
    offset, offset_rate = state.fade
    return _plus(target, offset), clamped_speed(_plus(moving, offset_rate))


def _plus(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _minus(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])
