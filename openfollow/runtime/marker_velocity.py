# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Velocity estimate behind the speed each controlled marker broadcasts.

The PSN speed field is a velocity vector in the same frame as the position,
so a controlled marker publishes how it actually moves. The rate is taken per
new position sample, not per frame: a writer slower than the frame clock (an
OSC sender at 10-30 Hz, a stepped glide) leaves the position unchanged between
its samples, and a per-frame rate would alternate between zero and a multiple of
its real speed. The rate is then lightly smoothed.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from openfollow.psn.marker import Vec3
from openfollow.runtime.frame_timing import dt_steps, ema_factor

# Per nominal animate frame; ``ema_factor`` rescales it for the real ``dt``.
_VELOCITY_ALPHA = 0.3
# Divide by no less than this so two samples in the same instant can't divide by
# zero. Well under one frame, so it never shortens a real interval.
_MIN_SAMPLE_DT = 1.0 / 1000.0
# Ceiling on the rate that reaches the wire. A consumer dead-reckons a marker
# forward by at most one packet interval, so beyond this the extrapolation is
# further off than simply holding the last position - and a repositioning (reset,
# OSC snap, default-position change) covers metres in one frame, which as a rate
# is unbounded. Clamping keeps the direction and a usable magnitude for a fast
# drag, where zeroing would report a visibly moving marker as standing still.
_MAX_REPORTED_SPEED_MPS = 20.0
# Below this the marker is at rest: snap the decaying tail of the EMA to exactly
# zero so a marker that stops reads as stopped rather than asymptotically slow.
_STILL_SPEED_MPS = 0.005
# An unchanged position is a gap between samples while it lasts no longer than
# this multiple of the last sample interval, and never longer than the ceiling;
# past that the marker has stopped and the velocity decays. A change after such a
# pause only restarts the measurement (a new writer, a start, a snap): when its
# motion began is unknown, so no interval gives its rate.
_SAMPLE_GAP_FACTOR = 1.5
_MAX_SAMPLE_GAP_S = 0.25
# A sample whose X/Y rate passes this is a repositioning (reset, OSC snap), not
# motion: twice the fastest speed a prediction is built from.
REPOSITION_SPEED_MPS = 10.0
_ZERO: Vec3 = (0.0, 0.0, 0.0)


@dataclass
class SampleClock:
    """When one group of axes last changed, and the interval that change closed."""

    prev: tuple[float, ...] | None = None
    since_sample_s: float = 0.0
    sample_interval_s: float = 0.0


@dataclass
class MarkerVelocityState:
    """Per-marker estimator state: a sample clock for X/Y and one for Z, and the smoothed velocity.

    X/Y and Z are sampled apart, since different writers move them: a zone's lift eases Z every
    frame while an OSC sender writes X/Y at 10 Hz.
    """

    xy: SampleClock = field(default_factory=SampleClock)
    z: SampleClock = field(default_factory=SampleClock)
    velocity: Vec3 = _ZERO
    # Seconds since a sample's X/Y rate passed ``REPOSITION_SPEED_MPS``.
    since_jump_s: float = math.inf
    # The X/Y prediction last sent (``marker_prediction``), which grows from frame to frame.
    prediction: tuple[float, float] = (0.0, 0.0)


def _sample(clock: SampleClock, value: tuple[float, ...], seconds: float) -> tuple[tuple[float, ...], float] | None:
    """Advance *clock*: the rate and the interval it covers, a zero rate over ``0`` to decay, ``None`` to hold."""
    prev = clock.prev
    if prev is None:
        clock.prev = value
        return None
    gap = min(_SAMPLE_GAP_FACTOR * clock.sample_interval_s, _MAX_SAMPLE_GAP_S)
    pause = clock.since_sample_s
    elapsed = pause + seconds
    clock.since_sample_s = elapsed
    if value == prev:
        return None if elapsed <= gap else (tuple(0.0 for _ in value), 0.0)
    clock.prev = value
    clock.since_sample_s = 0.0
    clock.sample_interval_s = elapsed
    if pause > gap:
        return tuple(0.0 for _ in value), 0.0
    return tuple((now - before) / elapsed for now, before in zip(value, prev, strict=True)), elapsed


def _clamped(rate: tuple[float, ...]) -> tuple[float, ...]:
    magnitude = math.hypot(*rate)
    if magnitude <= _MAX_REPORTED_SPEED_MPS:
        return rate
    return tuple(r * _MAX_REPORTED_SPEED_MPS / magnitude for r in rate)


def _smoothed(
    current: tuple[float, ...], sample: tuple[tuple[float, ...], float] | None, dt: float
) -> tuple[float, ...]:
    if sample is None:
        return current
    rate, interval = sample
    rate = _clamped(rate)
    # A decay steps per frame; a sample per its interval. Either is a smoothing time constant, not a rate.
    alpha = ema_factor(_VELOCITY_ALPHA, dt_steps(interval if interval else dt))
    return tuple(v + alpha * (r - v) for v, r in zip(current, rate, strict=True))


def estimate_marker_velocity(state: MarkerVelocityState, pos: Vec3, dt: float) -> Vec3:
    """Advance *state* with this frame's position and return the velocity in m/s.

    Call once per frame per marker with the marker's current PSN-absolute
    position and the real seconds since the previous frame - a clamped step
    would divide a real displacement by a shorter interval and inflate the rate.
    The first call only seeds the reference and reports zero. Between a slow
    writer's samples the last velocity holds.
    """
    seconds = max(dt, _MIN_SAMPLE_DT)
    state.since_jump_s += seconds
    xy = _sample(state.xy, pos[:2], seconds)
    z = _sample(state.z, pos[2:], seconds)
    if xy is not None and math.hypot(*xy[0]) > REPOSITION_SPEED_MPS:
        state.since_jump_s = 0.0
    vx, vy = _smoothed(state.velocity[:2], xy, dt)
    (vz,) = _smoothed(state.velocity[2:], z, dt)
    # Each group is clamped apart, so the two together are clamped again.
    vx, vy, vz = _clamped((vx, vy, vz))
    state.velocity = _ZERO if math.hypot(vx, vy, vz) < _STILL_SPEED_MPS else (vx, vy, vz)
    return state.velocity
