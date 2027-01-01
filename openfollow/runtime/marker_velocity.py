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
# A writer's pace is the longest of its last few measured intervals, so one late
# sample and the early one after it don't set it. An unchanged position is a gap
# between samples while it lasts no longer than this multiple of the pace, and
# never longer than the ceiling; past that the marker has stopped and the
# velocity decays. A step after a longer pause than the restart multiple of the
# last few intervals, a restart's pause included, restarts the measurement.
_PACE_SAMPLES = 3
_SAMPLE_GAP_FACTOR = 2.5
_RESTART_FACTOR = 3.0
_MAX_SAMPLE_GAP_S = 0.25
# A sample whose X/Y rate passes this is a repositioning (reset, OSC snap), not
# motion: twice the fastest speed a prediction is built from.
REPOSITION_SPEED_MPS = 10.0
# A step this long, from rest (no interval to judge its speed by) or as a jump, is a repositioning to output
# smoothing: the reposition speed over the gap ceiling. A shorter jump is a fast drag, which it smooths.
REPOSITION_STEP_M = REPOSITION_SPEED_MPS * _MAX_SAMPLE_GAP_S
# The step after a restart this soon is the rest of one snap (an OSC sender's ``/x`` then ``/y``).
_SNAP_SPLIT_S = 0.1
_ZERO: Vec3 = (0.0, 0.0, 0.0)


@dataclass
class SampleClock:
    """When one group of axes last changed, the writer's last intervals, and the samples a rate spans."""

    prev: tuple[float, ...] | None = None
    since_sample_s: float = 0.0
    # The last few intervals, each with whether it was measured or a restart's pause.
    intervals: tuple[tuple[float, bool], ...] = ()
    # Each measured step since the last restart: the value it started from and its interval.
    window: tuple[tuple[tuple[float, ...], float], ...] = ()
    # Where the last restart started from, while the step after it may still be the rest of one snap.
    snap_from: tuple[float, ...] | None = None


@dataclass
class MarkerVelocityState:
    """Per-marker estimator state: a sample clock for X/Y and one for Z, and the smoothed velocity.

    X/Y and Z are sampled apart, since different writers move them: a zone's lift eases Z every
    frame while an OSC sender writes X/Y at 10 Hz.
    """

    xy: SampleClock = field(default_factory=SampleClock)
    z: SampleClock = field(default_factory=SampleClock)
    velocity: Vec3 = _ZERO
    # Seconds since an X/Y step faster than ``REPOSITION_SPEED_MPS``;
    # a restart, or the step after it, counts only while moving.
    since_jump_s: float = math.inf
    # Seconds since a jump or a restart longer than ``REPOSITION_STEP_M``: output smoothing sends it at once.
    since_reposition_s: float = math.inf
    # The X/Y prediction last sent (``marker_prediction``), which follows its target from frame to frame.
    prediction: tuple[float, float] = (0.0, 0.0)
    # How fast that prediction moves while it follows its target with a return time; zero without one.
    prediction_rate: tuple[float, float] = (0.0, 0.0)
    # Whether it last followed at a stick's rise, and the part of its rate left from that which still fades out.
    prediction_fast: bool = False
    prediction_coast: tuple[float, float] = (0.0, 0.0)
    # The target's length smoothed, which the follower's pace is chosen on, and whether it is returning.
    prediction_target_length: float = 0.0
    prediction_returning: bool = False
    # The return time the prediction last followed with, which brings it back once switched off.
    prediction_return_ms: int = 0
    # Whether a stick made the marker's last move (``marker_prediction.note_stick``).
    stick: bool = False
    # How long the marker has headed against its prediction (``turn_at_reversal``).
    reversal_s: float = 0.0
    # The headings the marker recently moved in, each with its age in seconds (``turn_at_reversal``).
    headings: tuple[tuple[float, float, float], ...] = ()
    # The output-smoothed sent point (``marker_smoothing``) and its velocity; ``None`` while smoothing is off.
    sent: Vec3 | None = None
    sent_rate: Vec3 = _ZERO
    # The smoothing it last followed with, and, once switched off, its offset from the target and the
    # offset's velocity while that fades out.
    smoothing_ms: int = 0
    fade: tuple[Vec3, Vec3] | None = None


_Sample = tuple[tuple[float, ...], float]


def _sample(clock: SampleClock, value: tuple[float, ...], seconds: float) -> tuple[_Sample | None, float, bool]:
    """Advance *clock*; return what to smooth towards, the step's speed, and whether it restarted the measurement.

    The sample is the rate and the time it is smoothed over, a zero rate over ``0`` once the marker has
    stopped, or ``None`` to hold the velocity. A step is judged against at least the writer's pace.
    """
    prev = clock.prev
    if prev is None:
        clock.prev = value
        return None, 0.0, False
    pace = max((interval for interval, measured in clock.intervals if measured), default=0.0)
    reach = max((interval for interval, _ in clock.intervals), default=0.0)
    elapsed = clock.since_sample_s + seconds
    clock.since_sample_s = elapsed
    if value == prev:
        stopped = elapsed > min(_SAMPLE_GAP_FACTOR * pace, _MAX_SAMPLE_GAP_S)
        return ((tuple(0.0 for _ in value), 0.0) if stopped else None), 0.0, False
    clock.prev = value
    clock.since_sample_s = 0.0
    step = math.dist(value, prev)
    if elapsed - seconds > _RESTART_FACTOR * reach:
        # After a stop, or from a new writer, when the step was taken is unknown: it gives no rate,
        # and its pause, at most the gap ceiling, keeps the writer's next steps from restarting too.
        clock.intervals = (*clock.intervals, (min(elapsed, _MAX_SAMPLE_GAP_S), False))[-_PACE_SAMPLES:]
        clock.window = ()
        clock.snap_from = prev
        return None, step / max(elapsed, pace), True
    if clock.intervals and not clock.intervals[-1][1]:
        # The step after a restart may be the rest of one snap (``/x`` then ``/y``): its pace counts, its rate not.
        clock.intervals = (*clock.intervals, (elapsed, True))[-_PACE_SAMPLES:]
        if elapsed > _SNAP_SPLIT_S:
            clock.snap_from = None
        return None, step / max(elapsed, pace), True
    clock.intervals = (*clock.intervals, (elapsed, True))[-_PACE_SAMPLES:]
    clock.window = (*clock.window, (prev, elapsed))[-_PACE_SAMPLES:]
    # Back to the first step that makes it a whole pace long, so the early sample after a late one
    # reads as the pace the two kept.
    span, start = 0.0, prev
    for begun, interval in reversed(clock.window):
        span, start = span + interval, begun
        if span >= pace:
            break
    rate = tuple((now - before) / span for now, before in zip(value, start, strict=True))
    # Smoothed per pace, not per span: the spans of consecutive steps overlap.
    return (rate, max(elapsed, pace)), step / max(elapsed, reach), False


def _clamped(rate: tuple[float, ...]) -> tuple[float, ...]:
    magnitude = math.hypot(*rate)
    if magnitude <= _MAX_REPORTED_SPEED_MPS:
        return rate
    return tuple(r * _MAX_REPORTED_SPEED_MPS / magnitude for r in rate)


def clamped_speed(velocity: Vec3) -> Vec3:
    """*velocity* with its magnitude capped at the ceiling a rate on the wire is held to."""
    vx, vy, vz = _clamped(velocity)
    return (vx, vy, vz)


def _smoothed(current: tuple[float, ...], sample: _Sample | None, dt: float) -> tuple[float, ...]:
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
    at_rest = not any(state.velocity[:2])
    state.since_jump_s += seconds
    state.since_reposition_s += seconds
    prev = state.xy.prev
    xy, step_speed, restarted = _sample(state.xy, pos[:2], seconds)
    z, _, _ = _sample(state.z, pos[2:], seconds)
    # From rest a restart leaves no velocity to throw the point, so only a moving marker's jump holds it.
    if step_speed > REPOSITION_SPEED_MPS and (not restarted or any(state.velocity[:2])):
        state.since_jump_s = 0.0
    # From rest any long step lands, moving only a jump; a restart's step and the rest of its snap are
    # also measured from where the restart started.
    snap_from = state.xy.snap_from if restarted else None
    if (snap_from is not None and math.dist(pos[:2], snap_from) > REPOSITION_STEP_M) or (
        (at_rest or step_speed > REPOSITION_SPEED_MPS)
        and prev is not None
        and math.dist(pos[:2], prev) > REPOSITION_STEP_M
    ):
        state.since_reposition_s = 0.0
    vx, vy = _smoothed(state.velocity[:2], xy, dt)
    (vz,) = _smoothed(state.velocity[2:], z, dt)
    # Each group is clamped apart, so the two together are clamped again.
    vx, vy, vz = _clamped((vx, vy, vz))
    state.velocity = _ZERO if math.hypot(vx, vy, vz) < _STILL_SPEED_MPS else (vx, vy, vz)
    return state.velocity
