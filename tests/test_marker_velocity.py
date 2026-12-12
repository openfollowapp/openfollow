# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for :mod:`openfollow.runtime.marker_velocity`.

The estimator behind the PSN speed field: a per-sample position delta in m/s,
EMA-smoothed with a frame-rate-independent alpha, zero on the seeding frame,
clamped to the wire ceiling, and settling to exactly zero at rest.
"""

from __future__ import annotations

import math
import random

import pytest

from openfollow.runtime.frame_timing import NOMINAL_FRAME_DT, dt_steps, ema_factor
from openfollow.runtime.marker_velocity import (
    _MAX_REPORTED_SPEED_MPS,
    _MAX_SAMPLE_GAP_S,
    _MIN_SAMPLE_DT,
    _STILL_SPEED_MPS,
    _VELOCITY_ALPHA,
    MarkerVelocityState,
    estimate_marker_velocity,
)

pytestmark = pytest.mark.unit

_DT_60 = 1.0 / 60.0
_DT_30 = 1.0 / 30.0


def _drive(
    state: MarkerVelocityState,
    velocity: tuple[float, float, float],
    *,
    dt: float,
    frames: int,
    start: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> tuple[float, float, float]:
    """Seed at *start*, then move at *velocity* for *frames* steps of *dt*."""
    x, y, z = start
    out = estimate_marker_velocity(state, (x, y, z), dt)
    for _ in range(frames):
        x += velocity[0] * dt
        y += velocity[1] * dt
        z += velocity[2] * dt
        out = estimate_marker_velocity(state, (x, y, z), dt)
    return out


def test_first_frame_seeds_and_reports_zero() -> None:
    """The seed frame has no reference position, so it reports zero rather than
    reading the marker's own coordinates as a displacement from the origin. The
    start is one slow frame's travel from the origin, so a reference that
    silently defaulted there would publish an ordinary 0.6 m/s - not a spike the
    wire ceiling would have flattened anyway."""
    state = MarkerVelocityState()
    start = (0.6 * _DT_60, 0.0, 0.0)
    assert estimate_marker_velocity(state, start, _DT_60) == (0.0, 0.0, 0.0)
    # Measured from the seed, staying there is no motion.
    assert estimate_marker_velocity(state, start, _DT_60) == (0.0, 0.0, 0.0)


def test_stationary_marker_stays_exactly_zero() -> None:
    """A marker that does not move reports no velocity, not its speed setting."""
    state = MarkerVelocityState()
    for _ in range(30):
        assert estimate_marker_velocity(state, (2.0, -1.0, 1.6), _DT_60) == (0.0, 0.0, 0.0)


def _end(velocity: tuple[float, float, float], *, dt: float, frames: int) -> tuple[float, float, float]:
    """Where :func:`_drive` leaves the marker, summed the same way."""
    x = y = z = 0.0
    for _ in range(frames):
        x += velocity[0] * dt
        y += velocity[1] * dt
        z += velocity[2] * dt
    return (x, y, z)


def test_one_frame_of_motion_applies_the_per_frame_alpha() -> None:
    """At the nominal frame the rate is in m/s and the blend is exactly the alpha."""
    state = MarkerVelocityState()
    out = _drive(state, (1.0, 0.0, 0.0), dt=NOMINAL_FRAME_DT, frames=1)
    assert out == pytest.approx((_VELOCITY_ALPHA, 0.0, 0.0))


@pytest.mark.parametrize("axis", [0, 1, 2])
@pytest.mark.parametrize("sign", [1.0, -1.0])
def test_motion_along_one_axis_reports_that_axis_with_sign(axis: int, sign: float) -> None:
    velocity = [0.0, 0.0, 0.0]
    velocity[axis] = sign * 1.5
    state = MarkerVelocityState()
    out = _drive(state, (velocity[0], velocity[1], velocity[2]), dt=_DT_60, frames=60)
    assert out[axis] == pytest.approx(sign * 1.5, abs=1e-6)
    for other in range(3):
        if other != axis:
            assert out[other] == 0.0


def test_same_physical_motion_converges_identically_at_60_and_30_fps() -> None:
    """Half a second at 1 m/s lands on the same estimate whether it was sampled
    30 or 15 times, and neither has fully converged yet: the alpha is
    rescaled per frame, not just the steady state."""
    fast = _drive(MarkerVelocityState(), (1.0, 0.0, 0.0), dt=_DT_60, frames=30)
    slow = _drive(MarkerVelocityState(), (1.0, 0.0, 0.0), dt=_DT_30, frames=15)
    assert fast == pytest.approx(slow, abs=1e-9)
    assert 0.0 < fast[0] < 1.0


def test_a_drag_faster_than_the_ceiling_still_reports_motion() -> None:
    """A grabbed marker follows the cursor with no glide by default, so an
    ordinary flick crosses the stage far faster than the wire ceiling. It must
    read as fast motion in the right direction - reporting zero would say the
    marker is standing still while it visibly moves."""
    state = MarkerVelocityState()
    out = _drive(state, (-40.0, 0.0, 0.0), dt=_DT_60, frames=60)
    assert out[0] == pytest.approx(-_MAX_REPORTED_SPEED_MPS, abs=1e-6)
    assert out[1] == 0.0
    assert out[2] == 0.0


def test_the_ceiling_keeps_direction_across_axes() -> None:
    """Clamping scales the whole vector, so a diagonal move stays diagonal."""
    state = MarkerVelocityState()
    out = _drive(state, (30.0, -40.0, 0.0), dt=_DT_60, frames=60)
    assert math.hypot(*out) == pytest.approx(_MAX_REPORTED_SPEED_MPS, abs=1e-6)
    assert out[0] / out[1] == pytest.approx(30.0 / -40.0)


def test_a_reposition_is_bounded_not_extrapolated() -> None:
    """A reset / OSC snap moves the marker metres in one frame. As a rate that
    is hundreds of m/s, which a dead-reckoning console would extrapolate; the
    wire never sees more than the ceiling."""
    state = MarkerVelocityState()
    estimate_marker_velocity(state, (0.0, 0.0, 0.0), _DT_60)
    out = estimate_marker_velocity(state, (12.0, 0.0, 0.0), _DT_60)
    assert out[0] == pytest.approx(_VELOCITY_ALPHA * _MAX_REPORTED_SPEED_MPS)


def test_a_marker_that_stops_settles_to_exactly_zero() -> None:
    """The EMA only decays toward zero, so without the rest deadband a marker
    that stopped would keep a shrinking speed on the wire indefinitely."""
    state = MarkerVelocityState()
    moving = _drive(state, (1.5, 0.0, 0.0), dt=_DT_60, frames=60)
    assert moving[0] == pytest.approx(1.5, abs=1e-6)

    resting = _end((1.5, 0.0, 0.0), dt=_DT_60, frames=60)
    settled = None
    for frame in range(120):
        out = estimate_marker_velocity(state, resting, _DT_60)
        if out == (0.0, 0.0, 0.0):
            settled = frame
            break
    assert settled is not None, "a stopped marker never reached exactly zero"
    # Within a second of standing still, not a slow crawl toward it.
    assert settled < 60
    assert estimate_marker_velocity(state, resting, _DT_60) == (0.0, 0.0, 0.0)


def test_motion_below_the_rest_deadband_reads_as_still() -> None:
    """The deadband is well under any stage motion, so the only thing it can
    swallow is drift."""
    state = MarkerVelocityState()
    creep = _STILL_SPEED_MPS / 2.0
    assert _drive(state, (creep, 0.0, 0.0), dt=_DT_60, frames=200) == (0.0, 0.0, 0.0)


def test_a_stalled_frame_reports_the_rate_it_actually_travelled() -> None:
    """The velocity divides by real elapsed time. A frame that took 0.4 s moving
    1 m is 2.5 m/s - clamping the divisor to the motion step would call it 10."""
    state = MarkerVelocityState()
    estimate_marker_velocity(state, (0.0, 0.0, 0.0), 0.4)
    out = estimate_marker_velocity(state, (1.0, 0.0, 0.0), 0.4)
    alpha = ema_factor(_VELOCITY_ALPHA, dt_steps(0.4))
    assert out[0] == pytest.approx(alpha * 2.5)


def test_zero_dt_divides_by_the_floor_instead() -> None:
    """Two ticks in the same instant must not divide by zero."""
    state = MarkerVelocityState()
    estimate_marker_velocity(state, (0.0, 0.0, 0.0), 0.0)
    out = estimate_marker_velocity(state, (0.001, 0.0, 0.0), 0.0)
    alpha = ema_factor(_VELOCITY_ALPHA, dt_steps(0.0))
    assert out == pytest.approx((alpha * (0.001 / _MIN_SAMPLE_DT), 0.0, 0.0))


def test_returned_vector_matches_state() -> None:
    state = MarkerVelocityState()
    out = _drive(state, (0.0, 2.0, 0.0), dt=_DT_60, frames=5)
    assert out == state.velocity


def _written(speed: float, *, writer_hz: int, frame: int) -> float:
    """X at *frame* of a walk at *speed* m/s written at *writer_hz*."""
    return speed * math.floor(frame * _DT_60 * writer_hz + 1e-9) / writer_hz


def _stepped(state: MarkerVelocityState, speed: float, *, writer_hz: int, seconds: float) -> list[float]:
    """Walk at *speed* m/s along X, written at *writer_hz* and sampled at 60 fps."""
    return [
        estimate_marker_velocity(state, (_written(speed, writer_hz=writer_hz, frame=frame), 0.0, 0.0), _DT_60)[0]
        for frame in range(int(seconds * 60) + 1)
    ]


@pytest.mark.parametrize("writer_hz", [10, 15, 30])
def test_a_writer_slower_than_the_frame_clock_reads_steady(writer_hz: int) -> None:
    """Between a slow writer's samples the position stands still; the estimate
    holds instead of swinging between zero and a multiple of the real speed."""
    settled = _stepped(MarkerVelocityState(), 1.5, writer_hz=writer_hz, seconds=3.0)[-60:]
    assert min(settled) == pytest.approx(1.5, rel=0.02)
    assert max(settled) == pytest.approx(1.5, rel=0.02)


def test_a_slow_writer_that_stops_still_settles_to_zero() -> None:
    state = MarkerVelocityState()
    _stepped(state, 1.5, writer_hz=10, seconds=2.0)
    resting = (_written(1.5, writer_hz=10, frame=120), 0.0, 0.0)
    for _ in range(int(_MAX_SAMPLE_GAP_S * 60) + 60):
        out = estimate_marker_velocity(state, resting, _DT_60)
    assert out == (0.0, 0.0, 0.0)


def test_after_a_rest_the_speed_is_measured_from_the_third_sample() -> None:
    """When the motion began during a rest is unknown, so the first change only restarts the
    measurement, and the next may be the rest of the same snap; the third is divided by its own
    frame, never by the whole rest."""
    state = MarkerVelocityState()
    _drive(state, (1.0, 0.0, 0.0), dt=_DT_60, frames=60)
    resting = _end((1.0, 0.0, 0.0), dt=_DT_60, frames=60)
    for _ in range(300):
        estimate_marker_velocity(state, resting, _DT_60)
    for step in (1, 2):
        assert estimate_marker_velocity(state, (resting[0] + step * _DT_60, 0.0, 0.0), _DT_60) == (0.0, 0.0, 0.0)
    out = estimate_marker_velocity(state, (resting[0] + 3 * _DT_60, 0.0, 0.0), _DT_60)
    assert out[0] == pytest.approx(ema_factor(_VELOCITY_ALPHA, dt_steps(_DT_60)) * 1.0)


@pytest.mark.parametrize("lead_frames", [0, 60], ids=["cold start", "after a per-frame writer"])
@pytest.mark.parametrize("writer_hz", [10, 30])
def test_a_slow_writer_reads_its_real_speed_from_its_first_samples(lead_frames: int, writer_hz: int) -> None:
    """A slow writer's first sample, after a keyboard move or from rest, is divided by its own
    interval: dividing by the previous writer's frame reads several times the real speed."""
    state = MarkerVelocityState()
    x = 0.0
    estimate_marker_velocity(state, (x, 0.0, 0.0), _DT_60)
    for _ in range(lead_frames):
        x += 2.0 * _DT_60
        estimate_marker_velocity(state, (x, 0.0, 0.0), _DT_60)
    start = x
    speeds = [
        estimate_marker_velocity(state, (start + _written(2.0, writer_hz=writer_hz, frame=frame), 0.0, 0.0), _DT_60)[0]
        for frame in range(1, 121)
    ]
    assert max(speeds) <= 2.0 * 1.001
    assert min(speeds[-30:]) == pytest.approx(2.0, rel=0.02)


def test_a_lift_easing_z_every_frame_leaves_a_slow_xy_writer_steady() -> None:
    """A zone's lift moves Z every frame; X/Y from a 10 Hz writer still change only at its samples."""
    state = MarkerVelocityState()
    out = []
    for frame in range(121):
        pos = (_written(2.0, writer_hz=10, frame=frame), 0.0, 1.5 * frame * _DT_60)
        out.append(estimate_marker_velocity(state, pos, _DT_60))
    settled = out[-60:]
    assert min(v[0] for v in settled) == pytest.approx(2.0, rel=0.02)
    assert max(v[0] for v in settled) == pytest.approx(2.0, rel=0.02)
    assert settled[-1][2] == pytest.approx(1.5, rel=0.02)


def test_x_and_y_written_a_frame_apart_read_as_one_motion() -> None:
    """A sender writing ``/x`` and ``/y`` apart can land them in different frames; neither step is the speed alone."""
    state = MarkerVelocityState()
    x = y = 0.0
    speeds = []
    for frame in range(600):
        if frame % 6 == 0:
            x = 2.0 / math.sqrt(2) * (frame // 6) / 10
        if frame % 6 == 1:
            y = 2.0 / math.sqrt(2) * (frame // 6) / 10
        speeds.append(math.hypot(*estimate_marker_velocity(state, (x, y, 0.0), _DT_60)[:2]))
    assert 1.6 < min(speeds[-240:]) <= max(speeds[-240:]) < 2.1


def _noise_sd(frame_jitter: float) -> float:
    """Spread of the velocity of a marker held still by a noisy per-frame writer (a detection pin)."""
    rnd = random.Random(7)
    state = MarkerVelocityState()
    out = []
    for _ in range(1200):
        dt = _DT_60 * (1.0 + rnd.uniform(-frame_jitter, frame_jitter))
        out.append(estimate_marker_velocity(state, (rnd.gauss(0.0, 0.01), 0.0, 0.0), dt)[0])
    settled = out[120:]
    mean = sum(settled) / len(settled)
    return math.sqrt(sum((v - mean) ** 2 for v in settled) / len(settled))


@pytest.mark.parametrize("apart_frames", [3, 12])
def test_motion_right_after_a_snap_sent_axis_by_axis_reads_only_its_own_speed(apart_frames: int) -> None:
    """A preset fired as ``/x`` then ``/y``, then the keyboard at 1 m/s: the snap's halves are no speed."""
    state = MarkerVelocityState()
    pos = [0.0, 0.0, 0.0]
    fastest = 0.0
    for frame in range(240):
        if frame == 120:
            pos[0] = 3.0
        if frame == 120 + apart_frames:
            pos[1] = 2.0
        if frame > 120 + apart_frames:
            pos[0] += _DT_60
        fastest = max(fastest, math.hypot(*estimate_marker_velocity(state, (pos[0], pos[1], pos[2]), _DT_60)))
    assert fastest <= 1.0 + 1e-9


def test_uneven_frames_add_no_noise_to_a_per_frame_writer() -> None:
    assert _noise_sd(0.05) <= 1.05 * _noise_sd(0.0)


def test_a_late_sample_is_measured_over_its_real_interval() -> None:
    """Network jitter delays a 30 Hz writer's sample now and then, and the next one follows it at once;
    both still count, each over the time it took."""
    dt = 1.0 / 120.0
    # Sample k is due on frame 4k; every 6th arrives 3 frames late. The writer keeps its pace.
    arrivals = {4 * k + (3 if k % 6 == 0 else 0): 2.0 * k / 30 for k in range(1, 121)}
    state = MarkerVelocityState()
    x = 0.0
    out = []
    for frame in range(1, 481):
        x = arrivals.get(frame, x)
        out.append(estimate_marker_velocity(state, (x, 0.0, 0.0), dt)[0])
    settled = out[-240:]
    assert sum(settled) / len(settled) == pytest.approx(2.0, rel=0.05)
    assert min(settled) > 1.0
