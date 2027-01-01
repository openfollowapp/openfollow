# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Output prediction: the prediction itself, and every output sending it while the marker stays real."""

from __future__ import annotations

import math
import random
from collections.abc import Callable

import pytest
from conftest import PsnStepClock as _StepClock

from openfollow.configuration import MarkerConfig
from openfollow.otp.server import encode_otp_transform_packet
from openfollow.psn.marker import Marker
from openfollow.rttrpm.server import RttrpmServer
from openfollow.runtime.marker_prediction import (
    PREDICTION_FADE_MPS,
    PREDICTION_JUMP_HOLD_S,
    PREDICTION_MAX_SPEED_MPS,
    PREDICTION_RISE_S,
    REVERSAL_HOLD_S,
    REVERSAL_MIN_LEAD_M,
    note_stick,
    prediction_offset,
    turn_at_reversal,
)
from openfollow.runtime.marker_velocity import MarkerVelocityState, estimate_marker_velocity

pytestmark = pytest.mark.unit

_NOW_US = 4_000_000_000
_FRAME_DT = 1 / 60


def _state(vx: float, vy: float, vz: float = 0.0, *, since_jump_s: float = math.inf) -> MarkerVelocityState:
    return MarkerVelocityState(velocity=(vx, vy, vz), since_jump_s=since_jump_s)


def _settled(state: MarkerVelocityState, horizon_ms: int) -> tuple[float, float]:
    """The prediction once it has had far longer than its rise to grow."""
    return prediction_offset(state, horizon_ms, 100 * PREDICTION_RISE_S)


class TestPredictionOffset:
    @pytest.mark.parametrize("horizon_ms", [0, -5])
    def test_switched_off_the_prediction_glides_back_rather_than_jumps(self, horizon_ms: int) -> None:
        state = _state(1.0, 2.0)
        state.prediction = (0.5, 1.0)
        dx, dy = prediction_offset(state, horizon_ms, _FRAME_DT)
        assert 0.45 < dx < 0.5
        assert dy == pytest.approx(2 * dx)
        assert prediction_offset(state, horizon_ms, 100 * PREDICTION_RISE_S) == (0.0, 0.0)

    def test_a_marker_without_a_prediction_gets_none_switched_off(self) -> None:
        assert prediction_offset(_state(1.0, 2.0), 0, _FRAME_DT) == (0.0, 0.0)

    def test_a_still_marker_has_no_prediction(self) -> None:
        assert _settled(_state(0.0, 0.0), 1000) == (0.0, 0.0)

    def test_the_prediction_settles_at_velocity_times_horizon(self) -> None:
        assert _settled(_state(1.5, -0.5), 500) == pytest.approx((0.75, -0.25))

    def test_z_velocity_never_predicts(self) -> None:
        assert _settled(_state(0.0, 0.0, 3.0), 1000) == (0.0, 0.0)

    def test_a_speed_above_the_ceiling_is_capped_and_keeps_its_direction(self) -> None:
        dx, dy = _settled(_state(12.0, 16.0), 1000)
        assert math.hypot(dx, dy) == pytest.approx(PREDICTION_MAX_SPEED_MPS)
        assert dy / dx == pytest.approx(16.0 / 12.0)

    def test_the_ceiling_ignores_z(self) -> None:
        """A marker rising fast does not shrink the X/Y prediction."""
        assert _settled(_state(1.0, 0.0, 19.0), 1000) == pytest.approx((1.0, 0.0))

    @pytest.mark.parametrize("since_jump_s", [0.0, PREDICTION_JUMP_HOLD_S / 2, PREDICTION_JUMP_HOLD_S - 1e-6])
    def test_no_prediction_while_a_repositioning_settles(self, since_jump_s: float) -> None:
        state = _state(4.0, 0.0, since_jump_s=since_jump_s)
        state.prediction = (2.0, 0.0)
        assert _settled(state, 1000) == (0.0, 0.0)
        assert state.prediction == (0.0, 0.0)

    def test_the_prediction_returns_once_the_hold_is_over(self) -> None:
        assert _settled(_state(1.0, 0.0, since_jump_s=PREDICTION_JUMP_HOLD_S), 1000) == pytest.approx((1.0, 0.0))

    @pytest.mark.parametrize(
        ("speed", "share"),
        [(0.0, 0.0), (0.1, 0.0), (PREDICTION_FADE_MPS[0], 0.0), (0.35, 0.5), (PREDICTION_FADE_MPS[1], 1.0), (2.0, 1.0)],
    )
    def test_a_slow_marker_fades_its_prediction_out(self, speed: float, share: float) -> None:
        dx, dy = _settled(_state(0.0, speed), 1000)
        assert dx == 0.0
        assert dy == pytest.approx(share * speed)

    def test_the_prediction_grows_with_its_rise_time(self) -> None:
        state = _state(2.0, 0.0)
        dx, _ = prediction_offset(state, 500, PREDICTION_RISE_S)
        assert dx == pytest.approx(1.0 * (1.0 - math.exp(-1.0)))

    def test_a_short_nudge_never_builds_the_full_prediction(self) -> None:
        state = _state(1.0, 0.0)
        for _ in range(6):
            dx, _ = prediction_offset(state, 1000, _FRAME_DT)
        assert 0.0 < dx < 0.5

    def test_no_return_time_takes_the_prediction_back_at_once(self) -> None:
        state = _state(2.0, 0.0)
        _settled(state, 500)
        state.velocity = (1.0, 0.0, 0.0)
        assert prediction_offset(state, 500, _FRAME_DT, 0) == pytest.approx((0.5, 0.0))

    def test_a_turn_at_the_same_speed_swings_the_prediction_with_its_rise_time(self) -> None:
        """A new direction is no slowing down: the sent point must not jump across to it in one frame."""
        state = _state(2.0, 0.0)
        _settled(state, 500)
        state.velocity = (0.0, 2.0, 0.0)
        k = 1.0 - math.exp(-_FRAME_DT / PREDICTION_RISE_S)
        assert prediction_offset(state, 500, _FRAME_DT, 0) == pytest.approx((1.0 - k, k))

    def test_slowing_down_in_a_turn_without_return_time_is_never_longer_than_the_new_target(self) -> None:
        state = _state(2.0, 0.0)
        _settled(state, 500)
        state.velocity = (0.0, 1.0, 0.0)
        assert math.hypot(*prediction_offset(state, 500, _FRAME_DT, 0)) == pytest.approx(0.5)

    def test_a_long_stall_lands_on_the_target(self) -> None:
        assert prediction_offset(_state(1.0, 0.0), 1000, 10.0) == pytest.approx((1.0, 0.0))


class TestReturnTime:
    """After a stop the sent point halts and eases back over the return time instead of snapping back."""

    @staticmethod
    def _stopped(return_ms: int, *, lead: float = 1.0) -> MarkerVelocityState:
        """A marker settled at a *lead* m prediction that has just stopped dead."""
        state = _state(lead, 0.0)
        _settled(state, 1000)
        state.velocity = (0.0, 0.0, 0.0)
        return state

    @staticmethod
    def _after(
        state: MarkerVelocityState, seconds: float, return_ms: int, *, fps: int = 60, horizon_ms: int = 1000
    ) -> float:
        for _ in range(round(seconds * fps)):
            dx, _ = prediction_offset(state, horizon_ms, 1 / fps, return_ms)
        return dx

    def test_the_sent_point_halts_rather_than_turns_back_at_a_stop(self) -> None:
        """Each of the first frames moves back further than the one before: the return starts from rest."""
        state = self._stopped(400)
        leads = [1.0] + [prediction_offset(state, 1000, _FRAME_DT, 400)[0] for _ in range(4)]
        steps = [earlier - later for earlier, later in zip(leads, leads[1:], strict=False)]
        assert steps == sorted(steps)
        assert steps[0] < 0.02

    @pytest.mark.parametrize("return_ms", [200, 400, 2000])
    def test_a_stop_comes_back_to_within_a_tenth_in_about_the_return_time(self, return_ms: int) -> None:
        state, frames = self._stopped(return_ms), 0
        while prediction_offset(state, 1000, 0.001, return_ms)[0] > 0.1:
            frames += 1
        assert 0.8 * return_ms < frames < 1.35 * return_ms

    @pytest.mark.parametrize("return_ms", [1, 50, 100])
    def test_a_return_time_under_the_shortest_comes_back_as_the_shortest(self, return_ms: int) -> None:
        assert self._after(self._stopped(return_ms), 0.15, return_ms) == self._after(self._stopped(200), 0.15, 200)

    def test_a_spike_in_the_target_does_not_end_a_return(self) -> None:
        state = self._stopped(2000)
        self._after(state, 0.3, 2000)
        state.velocity = (1.0, 0.0, 0.0)
        prediction_offset(state, 1000, _FRAME_DT, 2000)
        assert state.prediction_returning

    def test_a_longer_return_time_comes_back_more_slowly(self) -> None:
        leads = [self._after(self._stopped(ms), 0.3, ms) for ms in (0, 200, 400, 1000, 2000)]
        assert leads == sorted(leads)
        assert leads[0] == 0.0

    @pytest.mark.parametrize("return_ms", [50, 100, 200, 400, 2000])
    def test_the_return_never_runs_past_the_marker(self, return_ms: int) -> None:
        state = self._stopped(return_ms)
        leads = [prediction_offset(state, 1000, _FRAME_DT, return_ms)[0] for _ in range(240)]
        assert all(later <= earlier for earlier, later in zip(leads, leads[1:], strict=False))
        assert min(leads) >= 0.0

    def test_the_return_ends_on_the_marker(self) -> None:
        state = self._stopped(400)
        assert self._after(state, 2.0, 400) == 0.0
        assert state.prediction_rate == (0.0, 0.0)

    @pytest.mark.parametrize("fps", [40, 120, 240])
    @pytest.mark.parametrize(("return_ms", "seconds"), [(400, 0.25), (2000, 1.0)])
    def test_the_return_is_the_same_at_any_frame_rate(self, fps: int, return_ms: int, seconds: float) -> None:
        reference = self._after(self._stopped(return_ms), seconds, return_ms, fps=60)
        assert self._after(self._stopped(return_ms), seconds, return_ms, fps=fps) == pytest.approx(reference, rel=0.02)

    def test_a_long_stall_lands_on_the_marker(self) -> None:
        assert prediction_offset(self._stopped(400), 1000, 10.0, 400) == (0.0, 0.0)

    def test_walking_on_during_a_return_carries_on_from_its_speed(self) -> None:
        """The return turns round smoothly rather than jumping to the rise's pace."""
        state = self._stopped(400)
        self._after(state, 0.2, 400)
        before = state.prediction[0]
        moving_back = prediction_offset(state, 1000, _FRAME_DT, 400)[0] - before
        state.velocity = (1.0, 0.0, 0.0)
        at = state.prediction[0]
        resumed = prediction_offset(state, 1000, _FRAME_DT, 400)[0] - at
        assert moving_back < resumed < 0.0

    @pytest.mark.parametrize("return_ms", [0, 400, 2000])
    def test_a_growing_prediction_keeps_the_rise_s_pace(self, return_ms: int) -> None:
        """The return time only slows a return: 90 % of a new lead takes the rise's time whatever it is set to."""
        state = _state(2.0, 0.0)
        frames = next(f for f in range(1, 200) if prediction_offset(state, 500, _FRAME_DT, return_ms)[0] >= 0.9)
        assert frames / 60 == pytest.approx(PREDICTION_RISE_S * math.log(10.0), abs=2 * _FRAME_DT)

    @pytest.mark.parametrize("return_ms", [400, 2000])
    def test_a_turn_with_a_return_time_starts_from_the_prediction_s_own_speed(self, return_ms: int) -> None:
        state = _state(2.0, 0.0)
        _settled(state, 500)
        state.velocity = (0.0, 2.0, 0.0)
        k = 1.0 - math.exp(-_FRAME_DT / PREDICTION_RISE_S)
        assert 0.0 < prediction_offset(state, 500, _FRAME_DT, return_ms)[1] < k / 4
        assert self._after(state, 2.0, return_ms, horizon_ms=500) == pytest.approx(0.0, abs=1e-3)
        assert state.prediction[1] == pytest.approx(1.0, abs=1e-3)

    @staticmethod
    def _circle_lag_deg(return_ms: int) -> float:
        """How far the prediction trails its target, in degrees, on a 2 m/s circle turning 1 rad/s."""
        state = _state(2.0, 0.0)
        for frame in range(600):
            angle = frame * _FRAME_DT
            state.velocity = (2.0 * math.cos(angle), 2.0 * math.sin(angle), 0.0)
            dx, dy = prediction_offset(state, 500, _FRAME_DT, return_ms)
        return math.degrees(math.remainder(angle - math.atan2(dy, dx), math.tau))

    def test_a_return_time_never_slows_a_curve(self) -> None:
        lags = [self._circle_lag_deg(ms) for ms in (0, 400, 2000)]
        assert lags[1] == pytest.approx(lags[2])
        assert lags[2] < lags[0] + 4.0

    def test_slowing_down_eases_to_the_shorter_lead(self) -> None:
        state = _state(2.0, 0.0)
        _settled(state, 500)
        state.velocity = (1.0, 0.0, 0.0)
        first = prediction_offset(state, 500, _FRAME_DT, 400)[0]
        assert 0.99 < first < 1.0
        assert self._after(state, 2.0, 400, horizon_ms=500) == pytest.approx(0.5, abs=1e-4)

    def test_halving_the_speed_returns_at_the_return_time_s_pace(self) -> None:
        state = _state(2.0, 0.0)
        _settled(state, 500)
        state.velocity = (1.0, 0.0, 0.0)
        assert self._after(state, 0.3, 2000, horizon_ms=500) > 0.73

    def test_a_small_slowdown_keeps_the_rise_s_pace(self) -> None:
        leads = []
        for return_ms in (400, 2000):
            state = _state(2.0, 0.0)
            _settled(state, 500)
            state.velocity = (1.6, 0.0, 0.0)
            leads.append(self._after(state, 0.3, return_ms, horizon_ms=500))
            assert not state.prediction_returning
        assert leads[0] == pytest.approx(leads[1])

    @pytest.mark.parametrize("since_jump_s", [0.0, PREDICTION_JUMP_HOLD_S / 2])
    def test_a_repositioning_drops_a_return_at_once(self, since_jump_s: float) -> None:
        state = self._stopped(2000)
        self._after(state, 0.1, 2000)
        state.since_jump_s = since_jump_s
        assert prediction_offset(state, 1000, _FRAME_DT, 2000) == (0.0, 0.0)
        assert state.prediction_rate == (0.0, 0.0)

    @pytest.mark.parametrize(("return_ms", "within"), [(150, True), (200, True), (2000, False)])
    def test_switched_off_it_comes_back_over_the_return_time_it_last_had(self, return_ms: int, within: bool) -> None:
        """Fast to Off moves the sent point back like a stop would, not in one frame."""
        state = _state(1.0, 0.0)
        prediction_offset(state, 500, 100 * PREDICTION_RISE_S, return_ms)
        # It starts from rest: the first frame moves it back less than a tenth.
        assert prediction_offset(state, 0, _FRAME_DT)[0] > 0.45
        # Within a tenth by the return time, which is never shorter than 200 ms.
        lead = self._after(state, 0.2 - _FRAME_DT, 0, horizon_ms=0)
        assert (lead <= 0.05 + 1e-9) is within
        assert self._after(state, 10.0, 0, horizon_ms=0) == 0.0


def _stop_return_speeds(return_ms: int) -> tuple[float, float]:
    """A marker walking at 1 m/s with 500 ms of prediction stops dead: the lead it built, and the fastest the
    sent point then moves back, per frame, measured through the velocity estimate."""
    state = MarkerVelocityState()
    x, sent = 0.0, []
    for frame in range(240):
        if frame < 120:
            x += 1.0 / 60
        estimate_marker_velocity(state, (x, 0.0, 0.0), 1 / 60)
        sent.append(x + prediction_offset(state, 500, 1 / 60, return_ms)[0])
    back = max((earlier - later) * 60 for earlier, later in zip(sent[119:], sent[120:], strict=False))
    return max(sent) - x, back


def _sent_speed_steps(profile: Callable[[int], float], horizon_ms: int, return_ms: int, *, noise_m: float = 0.0):
    """Walk a marker at *profile(frame)* m/s through the velocity estimate; the sent speeds and the leads."""
    noise = random.Random(7)
    state = MarkerVelocityState()
    x, sent, leads = 0.0, [], []
    for frame in range(1200):
        x += profile(frame) / 60
        estimate_marker_velocity(state, (x + noise.gauss(0.0, noise_m), 0.0, 0.0), 1 / 60)
        lead = prediction_offset(state, horizon_ms, 1 / 60, return_ms)[0]
        sent.append(x + lead)
        leads.append(lead)
    speeds = [(later - earlier) * 60 for earlier, later in zip(sent, sent[1:], strict=False)]
    return speeds, leads


def _largest_speed_step(speeds: list[float]) -> float:
    return max(abs(later - earlier) for earlier, later in zip(speeds[200:], speeds[201:], strict=False))


def test_a_longer_return_time_never_turns_round_more_harshly() -> None:
    """A marker that reverses at 1 m/s: the sent point's sharpest change of speed is the marker's own, not more."""
    steps = [
        _largest_speed_step(_sent_speed_steps(lambda frame: 1.0 if frame < 240 else -1.0, 1000, ms)[0])
        for ms in (400, 1000, 2000)
    ]
    assert steps == sorted(steps, reverse=True)
    assert steps[-1] < 2.4
    assert steps[0] < 3.0


def test_walking_on_after_a_short_stop_changes_speed_no_more_than_the_marker() -> None:
    speeds, _ = _sent_speed_steps(lambda frame: 0.0 if 240 <= frame < 252 else 1.0, 400, 400)
    assert _largest_speed_step(speeds) < 1.1


@pytest.mark.parametrize("return_ms", [400, 2000])
@pytest.mark.parametrize(("speed", "noise_m"), [(1.0, 0.005), (1.0, 0.01), (0.7, 0.02)])
def test_a_noisy_source_keeps_its_lead(return_ms: int, speed: float, noise_m: float) -> None:
    """Jitter must not ratchet the lead past velocity times prediction, nor drag it short."""
    _, leads = _sent_speed_steps(lambda frame: speed, 1000, return_ms, noise_m=noise_m)
    assert sum(leads[600:]) / len(leads[600:]) / speed == pytest.approx(1.0, abs=0.05)


@pytest.mark.parametrize("to_speed", [1.0, 0.6])
def test_slowing_down_eases_back_once(to_speed: float) -> None:
    """Once the sent point has started to pick up speed again after a slowdown it never slows a second time."""
    speeds, _ = _sent_speed_steps(lambda frame: 2.0 if frame < 240 else to_speed, 500, 2000)
    after = speeds[240:]
    fastest = lowest = min(after)
    for speed in after[after.index(lowest) :]:
        fastest = max(fastest, speed)
        assert speed > fastest - 0.02


@pytest.mark.parametrize("return_ms", [50, 100, 400])
def test_a_noisy_source_stopping_never_sends_the_point_far_behind_it(return_ms: int) -> None:
    """A tracker writing at 30 Hz with 1 cm of noise stops dead from 2 m/s."""
    worst = 0.0
    for seed in range(4):
        noise, state, x = random.Random(seed), MarkerVelocityState(), 0.0
        for frame in range(300):
            if frame < 120:
                x += 2.0 / 60
            if frame % 2 == 0:
                seen = (x + noise.gauss(0.0, 0.01), noise.gauss(0.0, 0.01), 0.0)
            estimate_marker_velocity(state, seen, 1 / 60)
            lead = prediction_offset(state, 500, 1 / 60, return_ms)[0]
            if frame >= 120:
                worst = min(worst, lead)
    assert worst > -0.07


def test_a_return_time_takes_the_snap_out_of_a_stop() -> None:
    lead_at_once, snap = _stop_return_speeds(0)
    lead_eased, eased = _stop_return_speeds(400)
    assert lead_eased == pytest.approx(lead_at_once, rel=1e-3)
    assert snap > 5.0
    assert eased < snap / 4


class TestReversal:
    """At a reversal a profile may jump the sent point onto the marker or ahead of it, rather than glide."""

    @staticmethod
    def _reversed(lead: float = 0.3, speed: float = 1.0, angle_deg: float = 180.0) -> MarkerVelocityState:
        """A marker whose prediction leads *lead* m along +X, now moving at *speed* *angle_deg* from it."""
        state = _state(speed * math.cos(math.radians(angle_deg)), speed * math.sin(math.radians(angle_deg)))
        state.prediction = (lead, 0.0)
        return state

    @staticmethod
    def _held(state: MarkerVelocityState, reversal: str, seconds: float, horizon_ms: int = 300) -> bool:
        jumped = False
        for _ in range(round(seconds * 60)):
            jumped = turn_at_reversal(state, reversal, horizon_ms, _FRAME_DT) or jumped
        return jumped

    def test_jump_to_marker_drops_the_prediction_once_the_reversal_has_held(self) -> None:
        state = self._reversed()
        assert not self._held(state, "marker", REVERSAL_HOLD_S - 2 * _FRAME_DT)
        assert state.prediction == (0.3, 0.0)
        assert self._held(state, "marker", 2 * _FRAME_DT)
        assert state.prediction == (0.0, 0.0)
        assert state.prediction_rate == (0.0, 0.0)
        assert not state.prediction_returning

    def test_jump_ahead_turns_the_full_prediction_into_the_new_heading(self) -> None:
        state = self._reversed()
        assert self._held(state, "ahead", REVERSAL_HOLD_S + _FRAME_DT)
        assert state.prediction == pytest.approx((-0.3, 0.0))
        assert state.prediction_target_length == pytest.approx(0.3)

    def test_glide_back_never_jumps(self) -> None:
        state = self._reversed()
        assert not self._held(state, "glide", 1.0)
        assert state.prediction == (0.3, 0.0)

    @pytest.mark.parametrize(
        "state_args",
        [
            # A corner, not a reversal.
            {"angle_deg": 110.0},
            # Too short a lead to be seen.
            {"lead": REVERSAL_MIN_LEAD_M / 2},
            # Turning on the spot.
            {"speed": PREDICTION_FADE_MPS[0] / 2},
        ],
    )
    def test_no_jump_short_of_a_clear_reversal(self, state_args: dict[str, float]) -> None:
        assert not self._held(self._reversed(**state_args), "ahead", 1.0)

    def test_no_jump_without_a_horizon(self) -> None:
        assert not self._held(self._reversed(), "ahead", 1.0, horizon_ms=0)

    def test_a_reversal_that_ends_before_the_hold_starts_over(self) -> None:
        state = self._reversed()
        self._held(state, "marker", REVERSAL_HOLD_S - 2 * _FRAME_DT)
        state.velocity = (1.0, 0.0, 0.0)
        self._held(state, "marker", _FRAME_DT)
        state.velocity = (-1.0, 0.0, 0.0)
        assert not self._held(state, "marker", REVERSAL_HOLD_S - 2 * _FRAME_DT)


class TestTurnBack:
    """Jump ahead also acts at a turn back the marker braked for, when its prediction is already gone."""

    @staticmethod
    def _turned(
        pause_s: float,
        *,
        reversal: str = "ahead",
        angle_deg: float = 180.0,
        speed: float = 1.0,
        fps: int = 60,
        since_jump_s: float = math.inf,
    ) -> tuple[bool, MarkerVelocityState]:
        """Move along +X, stand *pause_s* with no prediction left, then move on *angle_deg* round for 0.2 s."""
        state = _state(speed, 0.0, since_jump_s=since_jump_s)
        for _ in range(fps // 2):
            turn_at_reversal(state, reversal, 300, 1 / fps)
        state.velocity = (0.0, 0.0, 0.0)
        for _ in range(round(pause_s * fps) - 1):
            assert not turn_at_reversal(state, reversal, 300, 1 / fps)
        angle = math.radians(angle_deg)
        state.velocity = (speed * math.cos(angle), speed * math.sin(angle), 0.0)
        jumps = [turn_at_reversal(state, reversal, 300, 1 / fps) for _ in range(fps // 5)]
        assert sum(jumps) <= 1
        return any(jumps), state

    @pytest.mark.parametrize("fps", [30, 60])
    @pytest.mark.parametrize("pause_s", [0.1, 0.2, 0.23])
    def test_a_quick_turn_back_jumps_ahead_without_a_prediction_left(self, pause_s: float, fps: int) -> None:
        jumped, state = self._turned(pause_s, fps=fps)
        assert jumped
        assert state.prediction == pytest.approx((-0.3, 0.0))

    def test_a_turn_back_that_took_the_whole_time_is_still_confirmed(self) -> None:
        assert self._turned(0.25)[0]

    def test_a_turn_at_full_speed_jumps_ahead(self) -> None:
        state = _state(1.0, 0.0)
        jumped_at = []
        for degrees in range(0, 181, 16):
            state.velocity = (math.cos(math.radians(degrees)), math.sin(math.radians(degrees)), 0.0)
            if turn_at_reversal(state, "ahead", 300, _FRAME_DT):
                jumped_at.append(degrees)
        # Past 120 degrees at 128, then held for three frames.
        assert jumped_at == [160]

    @pytest.mark.parametrize(
        "turn",
        [
            # Slower than a turn back counts.
            {"pause_s": 0.28},
            # A corner.
            {"pause_s": 0.1, "angle_deg": 110.0},
            # Too slow for a full prediction.
            {"pause_s": 0.1, "speed": PREDICTION_FADE_MPS[1] - 0.05},
            # Dropping a prediction that is gone would only take the new one away.
            {"pause_s": 0.1, "reversal": "marker"},
            {"pause_s": 0.1, "reversal": "glide"},
            # A velocity a repositioning left behind is no turn.
            {"pause_s": 0.1, "since_jump_s": 0.0},
        ],
    )
    def test_no_jump_without_a_quick_turn_back(self, turn: dict) -> None:
        assert not self._turned(**turn)[0]

    def test_a_profile_switched_to_jump_ahead_starts_with_no_heading(self) -> None:
        state = _state(1.0, 0.0)
        turn_at_reversal(state, "ahead", 300, _FRAME_DT)
        turn_at_reversal(state, "glide", 300, _FRAME_DT)
        state.velocity = (-1.0, 0.0, 0.0)
        assert not any(turn_at_reversal(state, "ahead", 300, _FRAME_DT) for _ in range(12))


class TestMarkerPrediction:
    def test_the_prediction_rides_on_what_is_sent_never_on_pos(self) -> None:
        marker = Marker(1, "T1")
        marker.set_pos(1.0, 2.0, 1.5)
        marker.set_lift(0.25)
        marker.set_motion((0.0, 0.0, 0.0), (0.5, -0.5), None)
        assert marker.pos == (1.0, 2.0, 1.5)
        assert marker.lifted_pos == (1.0, 2.0, 1.75)
        assert marker.sent_pos == (1.5, 1.5, 1.75)

    def test_psn_sends_the_predicted_position(self) -> None:
        marker = Marker(1, "T1")
        marker.set_pos(1.0, 2.0, 1.5)
        marker.set_lift(0.25)
        marker.set_motion((0.0, 0.0, 0.0), (0.5, -0.5), None)
        tracker = marker.to_psn_marker()
        assert (tracker.pos.x, tracker.pos.y, tracker.pos.z) == (1.5, 1.5, 1.75)

    def test_psn_sends_the_real_speed(self) -> None:
        marker = Marker(1, "T1")
        marker.set_motion((1.0, 0.0, 0.0), (0.8, 0.0), None)
        tracker = marker.to_psn_marker()
        assert (tracker.speed.x, tracker.speed.y, tracker.speed.z) == (1.0, 0.0, 0.0)


def _placed(marker_id: int, pos: tuple[float, float, float]) -> Marker:
    marker = Marker(marker_id, f"T{marker_id}", clock=_StepClock(_NOW_US))
    marker.set_pos(*pos)
    return marker


class TestEveryOutputSendsThePrediction:
    def _otp(self, marker: Marker) -> bytes:
        return encode_otp_transform_packet(
            cid=b"\x11" * 16,
            component_name="X",
            folio=1,
            system_number=1,
            timestamp_us=_NOW_US,
            markers=[marker],
            priority=100,
        )

    def _rttrpm(self, monkeypatch: pytest.MonkeyPatch, marker: Marker) -> list[bytes]:
        server = RttrpmServer(host="127.0.0.1", port=24_002)
        server.register_marker(marker)
        sent: list[bytes] = []
        monkeypatch.setattr(server, "_socket", object())
        monkeypatch.setattr(server, "_send", lambda data, stop_event=None: sent.append(data))
        monkeypatch.setattr(server, "_next_pkt_id", lambda: 1)
        server._send_packet()
        return sent

    def test_otp_sends_the_predicted_point(self) -> None:
        predicted = _placed(1, (1.0, 2.0, 0.5))
        predicted.set_motion((0.0, 0.0, 0.0), (0.4, -0.2), None)
        assert self._otp(predicted) == self._otp(_placed(1, (1.4, 1.8, 0.5)))

    def test_rttrpm_sends_the_predicted_centroid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        predicted = _placed(1, (1.0, 2.0, 0.5))
        predicted.set_motion((0.0, 0.0, 0.0), (0.4, -0.2), None)
        sent = self._rttrpm(monkeypatch, predicted)
        assert sent and sent == self._rttrpm(monkeypatch, _placed(1, (1.4, 1.8, 0.5)))


def _tap_lead(frames: int, speed: float) -> float:
    """The furthest the sent point gets ahead of a marker nudged from rest for *frames* frames at *speed*."""
    state = MarkerVelocityState()
    x, lead = 0.0, 0.0
    for frame in range(120 + frames + 60):
        if 120 <= frame < 120 + frames:
            x += speed / 60
        estimate_marker_velocity(state, (x, 0.0, 0.0), 1 / 60)
        lead = max(lead, math.hypot(*prediction_offset(state, 500, 1 / 60)))
    return lead


@pytest.mark.parametrize("speed", [1.5, 3.0])
def test_a_shorter_nudge_never_throws_the_point_further(speed: float) -> None:
    leads = [_tap_lead(frames, speed) for frames in range(2, 11)]
    assert leads == sorted(leads)


def test_one_lost_sample_keeps_the_lead() -> None:
    """A 30 Hz sender loses a packet now and then; the light must not lurch back by half its lead."""
    state = MarkerVelocityState()
    leads = []
    for frame in range(720):
        sample = frame // 4
        if sample % 30 != 15:
            x = 2.0 * sample / 30
        estimate_marker_velocity(state, (x, 0.0, 0.0), 1 / 120)
        leads.append(prediction_offset(state, 500, 1 / 120)[0])
    assert min(leads[360:]) > 0.9


class TestJumpDetection:
    """The velocity estimate marks a repositioning so the prediction can sit it out."""

    @pytest.mark.parametrize("axes", [(1.0, 0.0), (1.0, 1.0)], ids=["one axis", "both axes"])
    def test_a_marker_at_the_default_max_speed_keeps_its_prediction(self, axes: tuple[float, float]) -> None:
        speed = MarkerConfig().max_speed
        state, x, y = MarkerVelocityState(), 0.0, 0.0
        leads = []
        for frame in range(180):
            dt = _FRAME_DT * (1.1 if frame % 7 == 0 else 1.0)
            x, y = x + axes[0] * speed * dt, y + axes[1] * speed * dt
            estimate_marker_velocity(state, (x, y, 0.0), dt)
            leads.append(math.hypot(*prediction_offset(state, 300, dt, 150)))
        assert state.since_jump_s == math.inf
        assert min(leads[90:]) == pytest.approx(PREDICTION_MAX_SPEED_MPS * 0.3, rel=0.02)

    def test_a_jump_resets_the_clock_and_motion_advances_it(self) -> None:
        state = MarkerVelocityState()
        estimate_marker_velocity(state, (0.0, 0.0, 0.0), 1 / 60)
        assert state.since_jump_s == math.inf
        estimate_marker_velocity(state, (10.0, 0.0, 0.0), 1 / 60)
        assert state.since_jump_s == 0.0
        estimate_marker_velocity(state, (10.02, 0.0, 0.0), 1 / 60)
        assert state.since_jump_s == pytest.approx(1 / 60)

    @pytest.mark.parametrize("snap_m", [0.2, 0.3, 1.0])
    def test_a_short_snap_at_rest_sends_no_prediction(self, snap_m: float) -> None:
        state = MarkerVelocityState()
        for _ in range(30):
            estimate_marker_velocity(state, (0.0, 0.0, 0.0), 1 / 60)
        for _ in range(30):
            estimate_marker_velocity(state, (snap_m, 0.0, 0.0), 1 / 60)
            assert prediction_offset(state, 1000, 1 / 60) == (0.0, 0.0)

    def test_a_z_step_is_not_a_jump(self) -> None:
        """Z is never predicted, so an instant lift must not switch the X/Y prediction off."""
        state = MarkerVelocityState()
        for frame in range(60):
            estimate_marker_velocity(state, (1.5 * frame / 60, 0.0, 0.0), 1 / 60)
        estimate_marker_velocity(state, (1.5, 0.0, 2.0), 1 / 60)
        assert state.since_jump_s == math.inf

    @pytest.mark.parametrize("speed", [1.5, 3.0])
    @pytest.mark.parametrize("writer_hz", [10, 30])
    def test_a_slow_writer_walking_is_not_a_jump(self, writer_hz: int, speed: float) -> None:
        """Not even its first step from a standstill, when its pace is not known yet."""
        state = MarkerVelocityState()
        for frame in range(180):
            x = speed * math.floor(frame / 60 * writer_hz + 1e-9) / writer_hz
            estimate_marker_velocity(state, (x, 0.0, 0.0), 1 / 60)
        assert state.since_jump_s == math.inf

    @pytest.mark.parametrize(
        ("writer_hz", "fps", "late_every", "late_frames", "speed"),
        [(30, 120, 6, 3, 4.0), (10, 60, 5, 5, 2.0)],
    )
    def test_a_late_sample_is_not_a_jump(
        self, writer_hz: int, fps: int, late_every: int, late_frames: int, speed: float
    ) -> None:
        """The sample after a late one follows it at once; the writer still kept its pace."""
        per = fps // writer_hz
        arrivals = {per * k + (late_frames if k % late_every == 0 else 0): speed * k / writer_hz for k in range(1, 61)}
        state = MarkerVelocityState()
        x = 0.0
        for frame in range(1, 60 * per):
            x = arrivals.get(frame, x)
            estimate_marker_velocity(state, (x, 0.0, 0.0), 1 / fps)
        assert state.since_jump_s == math.inf

    @pytest.mark.parametrize(("writer_hz", "speed", "lost_s"), [(60, 2.0, 0.1), (30, 2.0, 0.2), (20, 3.0, 0.17)])
    def test_a_burst_of_lost_samples_is_not_a_jump(self, writer_hz: int, speed: float, lost_s: float) -> None:
        """The step after the gap covers the whole gap at the writer's speed."""
        state = MarkerVelocityState()
        x = 0.0
        for frame in range(240):
            t = frame / 60
            if not 2.0 <= t < 2.0 + lost_s:
                x = speed * math.floor(t * writer_hz + 1e-9) / writer_hz
            estimate_marker_velocity(state, (x, 0.0, 0.0), 1 / 60)
        assert state.since_jump_s == math.inf

    def test_x_and_y_written_a_frame_apart_are_not_a_jump(self) -> None:
        state = MarkerVelocityState()
        x = y = 0.0
        for frame in range(180):
            if frame % 6 == 0:
                x = 3.0 / math.sqrt(2) * (frame // 6) / 10
            if frame % 6 == 1:
                y = 3.0 / math.sqrt(2) * (frame // 6) / 10
            estimate_marker_velocity(state, (x, y, 0.0), 1 / 60)
        assert state.since_jump_s == math.inf

    def test_a_slow_writer_walking_through_a_lift_is_not_a_jump(self) -> None:
        """A zone's lift eases Z every frame; the X/Y of a 10 Hz writer must not read as snaps."""
        state = MarkerVelocityState()
        for frame in range(180):
            x = 2.0 * math.floor(frame / 60 * 10 + 1e-9) / 10
            estimate_marker_velocity(state, (x, 0.0, 1.5 * frame / 60), 1 / 60)
        assert state.since_jump_s > 2.5

    @pytest.mark.parametrize("stopped_frames", [2, 3, 5, 10])
    def test_a_snap_just_after_a_stop_sends_no_prediction(self, stopped_frames: int) -> None:
        """A reset pressed as the movement keys are released: the walk's decaying velocity must not ride on it."""
        state = MarkerVelocityState()
        x = 0.0
        for _ in range(90):
            x += 3.0 / 60
            estimate_marker_velocity(state, (x, 0.0, 0.0), 1 / 60)
            prediction_offset(state, 500, 1 / 60)
        for _ in range(stopped_frames):
            estimate_marker_velocity(state, (x, 0.0, 0.0), 1 / 60)
            prediction_offset(state, 500, 1 / 60)
        for _ in range(30):
            estimate_marker_velocity(state, (x + 5.0, 0.0, 0.0), 1 / 60)
            assert prediction_offset(state, 500, 1 / 60) == (0.0, 0.0)

    def test_a_small_snap_after_a_stop_sends_no_prediction(self) -> None:
        """Under the jump speed, the snap still comes after a pause: when it was taken is unknown, so it is no speed."""
        state = MarkerVelocityState()
        x = 0.0
        for _ in range(60):
            x += 1.0 / 60
            estimate_marker_velocity(state, (x, 0.0, 0.0), 1 / 60)
            prediction_offset(state, 500, 1 / 60)
        for _ in range(18):
            estimate_marker_velocity(state, (x, 0.0, 0.0), 1 / 60)
            prediction_offset(state, 500, 1 / 60)
        for _ in range(60):
            estimate_marker_velocity(state, (x + 0.2, 0.0, 0.0), 1 / 60)
            assert prediction_offset(state, 500, 1 / 60) == (0.0, 0.0)

    @pytest.mark.parametrize("apart_frames", [1, 3, 6, 12])
    def test_a_snap_from_rest_sent_axis_by_axis_sends_no_prediction(self, apart_frames: int) -> None:
        """A preset fired as ``/x`` then ``/y``."""
        state = MarkerVelocityState()
        pos = (0.0, 0.0, 0.0)
        for frame in range(120 + apart_frames + 60):
            if frame == 120:
                pos = (3.0, 0.0, 0.0)
            if frame == 120 + apart_frames:
                pos = (3.0, 2.0, 0.0)
            estimate_marker_velocity(state, pos, 1 / 60)
            assert prediction_offset(state, 500, 1 / 60) == (0.0, 0.0)

    def test_a_fast_walk_is_not_a_jump(self) -> None:
        state = MarkerVelocityState()
        for frame in range(60):
            estimate_marker_velocity(state, (3.0 * frame / 60, 0.0, 0.0), 1 / 60)
        assert state.since_jump_s == math.inf


def _steered(speeds: list[float], *, stick: Callable[[int], bool], return_ms: int = 150) -> list[tuple[float, float]]:
    """Walk a marker at *speeds*, by a stick in the frames *stick* says; each frame's position and prediction."""
    state = MarkerVelocityState()
    estimate_marker_velocity(state, (0.0, 0.0, 0.0), _FRAME_DT)
    x, frames = 0.0, []
    for frame, speed in enumerate(speeds):
        before, x = x, x + speed * _FRAME_DT
        note_stick(state, (x, 0.0), ((before, 0.0), (x, 0.0)) if stick(frame) else None)
        estimate_marker_velocity(state, (x, 0.0, 0.0), _FRAME_DT)
        frames.append((x, prediction_offset(state, 300, _FRAME_DT, return_ms)[0]))
    return frames


class TestStick:
    """A marker steered by a stick builds its prediction up faster and keeps it at a slower walk."""

    @pytest.mark.parametrize("return_ms", [0, 150, 2000])
    def test_the_prediction_is_there_within_a_quarter_of_a_second(self, return_ms: int) -> None:
        def built_after(steered: bool) -> float:
            frames = _steered([1.5] * 120, stick=lambda _: steered, return_ms=return_ms)
            return next(i for i, (_, lead) in enumerate(frames, 1) if lead >= 0.9 * 0.45) * _FRAME_DT

        assert built_after(True) <= 0.25
        assert built_after(False) >= 0.5

    @pytest.mark.parametrize(("speed", "share"), [(0.04, 0.0), (0.1, 0.5), (0.15, 1.0), (0.3, 1.0)])
    def test_a_slow_walk_is_predicted(self, speed: float, share: float) -> None:
        state = _state(speed, 0.0)
        state.stick = True
        assert _settled(state, 1000)[0] == pytest.approx(share * speed)

    def test_jump_ahead_turns_a_slow_stick_s_full_prediction(self) -> None:
        state = _state(-0.3, 0.0)
        state.stick, state.prediction = True, (0.3, 0.0)
        for _ in range(round(REVERSAL_HOLD_S * 60) + 1):
            jumped = turn_at_reversal(state, "ahead", 1000, _FRAME_DT)
            if jumped:
                break
        assert jumped
        assert state.prediction == pytest.approx((-0.3, 0.0))

    @pytest.mark.parametrize("braking_frames", [0, 6, 18])
    def test_the_return_time_sets_how_long_a_stop_takes_to_come_back(self, braking_frames: int) -> None:
        braking = [1.5 * (1 - n / (braking_frames + 1)) for n in range(1, braking_frames + 1)]
        taken = []
        for return_ms in (150, 400, 800, 2000):
            frames = _steered([1.5] * 90 + braking + [0.0] * 180, stick=lambda _: True, return_ms=return_ms)
            leads = [lead for _, lead in frames]
            assert min(leads) >= -1e-9
            stopped = leads[90 + braking_frames :]
            taken.append(next(i for i, lead in enumerate(stopped, 1) if lead <= 0.1 * 0.45) * _FRAME_DT)
        assert taken[0] <= 0.25
        assert taken[1] == pytest.approx(0.4, abs=0.12)
        assert taken[2] == pytest.approx(0.8, abs=0.2)
        assert taken[3] == pytest.approx(2.0, abs=0.6)

    @pytest.mark.parametrize("return_ms", [150, 400, 800, 2000])
    @pytest.mark.parametrize("hz", [30, 60, 120])
    @pytest.mark.parametrize(
        ("before", "moving", "after"),
        [
            pytest.param((1.5, 0.0), (0.0, 1.5), (0.0, 0.0), id="turn, then stop"),
            pytest.param((1.5, 0.0), (0.0, 1.5), (0.0, 0.75), id="turn, then slow down"),
            pytest.param((1.5, 0.0), (-1.5, 0.0), (0.0, 0.0), id="turn back, then stop"),
            pytest.param((0.0, 0.0), (1.5, 0.0), (0.0, 0.0), id="nudge from rest"),
        ],
    )
    def test_a_stop_while_the_prediction_still_moves_never_throws_it_past(
        self,
        before: tuple[float, float],
        moving: tuple[float, float],
        after: tuple[float, float],
        hz: int,
        return_ms: int,
    ) -> None:
        """Its speed from the quick rise is more than a long return time could stop."""
        for moving_ms in range(50, 350, 50):
            leads = self._leads_of([(before, 1.0), (moving, moving_ms / 1000), (after, 2.0)], hz, return_ms)
            assert max(math.hypot(*lead) for lead in leads) <= 0.45 + 1e-6
            if moving[0] >= 0.0:
                assert min(x for x, _ in leads) >= -1e-3

    @pytest.mark.parametrize("return_ms", [150, 400, 2000])
    def test_another_input_taking_over_in_a_turn_never_throws_the_prediction_past(self, return_ms: int) -> None:
        for taken_ms in range(50, 350, 50):
            walk = [((1.5, 0.0), 1.0), ((0.0, 1.5), 2.0)]
            leads = self._leads_of(walk, 60, return_ms, stick_s=1.0 + taken_ms / 1000)
            assert min(x for x, _ in leads) >= -1e-3

    @staticmethod
    def _leads_of(
        walk: list[tuple[tuple[float, float], float]], hz: int, return_ms: int, stick_s: float = math.inf
    ) -> list[tuple[float, float]]:
        """Each frame's prediction on a *walk* of velocities and seconds, by a stick for its first *stick_s*."""
        state = MarkerVelocityState()
        estimate_marker_velocity(state, (0.0, 0.0, 0.0), 1 / hz)
        xy, leads = (0.0, 0.0), []
        for (vx, vy), seconds in walk:
            for _ in range(round(seconds * hz)):
                before, xy = xy, (xy[0] + vx / hz, xy[1] + vy / hz)
                note_stick(state, xy, (before, xy) if len(leads) < stick_s * hz else None)
                estimate_marker_velocity(state, (*xy, 0.0), 1 / hz)
                leads.append(prediction_offset(state, 300, 1 / hz, return_ms))
        return leads

    def test_after_a_stop_the_sent_point_halts_rather_than_snaps_back(self) -> None:
        frames = _steered([1.5] * 90 + [0.0] * 60, stick=lambda _: True, return_ms=400)
        sent = [x + lead for x, lead in frames]
        speeds = [(b - a) * 60 for a, b in zip(sent[88:], sent[89:], strict=False)]
        assert max(abs(b - a) for a, b in zip(speeds, speeds[1:], strict=False)) <= 1.5 + 1e-6

    @pytest.mark.parametrize(("return_ms", "within"), [(100, True), (400, False)])
    def test_switched_off_a_stick_s_prediction_comes_back_over_its_return_time(
        self, return_ms: int, within: bool
    ) -> None:
        state = _state(1.0, 0.0)
        state.stick = True
        prediction_offset(state, 500, 10.0, return_ms)
        for _ in range(7):
            left = prediction_offset(state, 0, _FRAME_DT)[0]
        assert (left <= 0.05) is within

    @pytest.mark.parametrize("first", [True, False])
    def test_another_input_taking_over_mid_move_never_makes_the_sent_point_jump(self, first: bool) -> None:
        """At a slow walk the two fade differently: a jump between them would be 6 cm in a frame, 3.6 m/s."""
        frames = _steered([0.3] * 120, stick=lambda frame: (frame < 60) is first)
        sent = [x + lead for x, lead in frames]
        speeds = [(b - a) * 60 for a, b in zip(sent[59:], sent[60:], strict=False)]
        assert max(abs(speed) for speed in speeds) < 1.5

    @pytest.mark.parametrize(
        ("xy", "move", "was", "stick"),
        [
            ((1.1, 0.0), ((1.0, 0.0), (1.1, 0.0)), False, True),
            ((1.1, 0.0), None, True, False),
            # Another input moved the marker before, or after, the stick did.
            ((1.1, 0.0), ((1.05, 0.0), (1.1, 0.0)), True, False),
            ((1.1, 0.0), ((1.0, 0.0), (1.05, 0.0)), True, False),
            # Standing still: the last answer holds, so a released stick's prediction comes back at its pace.
            ((1.0, 0.0), None, True, True),
            ((1.0, 0.0), None, False, False),
        ],
    )
    def test_only_a_move_the_stick_made_alone_counts(
        self,
        xy: tuple[float, float],
        move: tuple[tuple[float, float], tuple[float, float]] | None,
        was: bool,
        stick: bool,
    ) -> None:
        state = MarkerVelocityState(stick=was)
        state.xy.prev = (1.0, 0.0)
        note_stick(state, xy, move)
        assert state.stick is stick

    def test_the_first_position_says_nothing(self) -> None:
        state = MarkerVelocityState()
        note_stick(state, (1.0, 0.0), ((0.0, 0.0), (1.0, 0.0)))
        assert state.stick is False
