# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Output smoothing: the follower, and every output sending the smoothed point."""

from __future__ import annotations

import copy
import math

import pytest
from conftest import PsnStepClock as _StepClock

from openfollow.otp.server import encode_otp_transform_packet
from openfollow.psn.marker import Marker, is_marker_stale
from openfollow.runtime.marker_smoothing import smoothed_sent_point
from openfollow.runtime.marker_velocity import MarkerVelocityState, estimate_marker_velocity

pytestmark = pytest.mark.unit

_NOW_US = 4_000_000_000
_FRAME_DT = 1 / 60
_STILL = (0.0, 0.0, 0.0)


def _seeded(at: tuple[float, float, float] = (0.0, 0.0, 0.0)) -> MarkerVelocityState:
    state = MarkerVelocityState()
    smoothed_sent_point(state, at, 500, _FRAME_DT, _STILL)
    return state


class TestSmoothedSentPoint:
    @pytest.mark.parametrize("smoothing_ms", [0, -10])
    def test_no_smoothing_with_nothing_to_fade_sends_the_target_and_forgets_the_point(self, smoothing_ms: int) -> None:
        state = _seeded()
        assert smoothed_sent_point(state, (0.0, 0.0, 0.0), smoothing_ms, _FRAME_DT, _STILL) is None
        assert (state.sent, state.sent_rate, state.fade) == (None, (0.0, 0.0, 0.0), None)

    def test_never_switched_on_it_sends_the_target(self) -> None:
        assert smoothed_sent_point(MarkerVelocityState(), (3.0, 0.0, 0.0), 0, _FRAME_DT, _STILL) is None

    @staticmethod
    def _walk_lagging(state: MarkerVelocityState, speed: float = 2.0, frames: int = 120) -> float:
        x = 0.0
        for _ in range(frames):
            x += speed * _FRAME_DT
            smoothed_sent_point(state, (x, 0.0, 0.0), 1000, _FRAME_DT, (speed, 0.0, 0.0))
        return x

    def test_switched_off_while_moving_the_lag_fades_out_without_a_step(self) -> None:
        state = _seeded()
        speed = 2.0
        x = self._walk_lagging(state, speed)
        assert state.sent is not None
        sent_x = state.sent[0]
        assert x - sent_x > 0.5
        result = smoothed_sent_point(state, (x + speed * _FRAME_DT, 0.0, 0.0), 0, _FRAME_DT, (speed, 0.0, 0.0))
        assert result is not None
        # The frame it is switched off on still moves it, as the follower would have.
        assert result[0][0] - sent_x > 0.5 * speed * _FRAME_DT
        sent_x = result[0][0]
        x += speed * _FRAME_DT
        frames = 0
        while True:
            x += speed * _FRAME_DT
            result = smoothed_sent_point(state, (x, 0.0, 0.0), 0, _FRAME_DT, (speed, 0.0, 0.0))
            frames += 1
            if result is None:
                break
            # Never faster than the marker plus the follower's own catching up: no step to the target.
            assert result[0][0] - sent_x < 0.1
            sent_x = result[0][0]
            assert frames < 300
        assert x - sent_x < 0.1
        assert state.fade is None

    def test_switched_off_the_sent_speed_runs_on_from_the_followers(self) -> None:
        """Switched off while still gathering speed, it keeps the follower's speed, not the marker's."""
        state = _seeded()
        x = self._walk_lagging(state, frames=10)
        before = state.sent_rate[0]
        assert before < 1.0
        result = smoothed_sent_point(state, (x + 2.0 * _FRAME_DT, 0.0, 0.0), 0, _FRAME_DT, (2.0, 0.0, 0.0))
        assert result is not None
        assert result[1][0] == pytest.approx(before, abs=0.2)

    @pytest.mark.parametrize("hz", [30, 60])
    @pytest.mark.parametrize("smoothing_ms", [150, 500])
    def test_the_sent_speed_is_the_speed_the_point_moves_at(self, smoothing_ms: int, hz: int) -> None:
        state, dt, points = _seeded(), 1 / hz, [(0.0, 0.0, 0.0)]
        for frame in range(1, 2 * hz):
            result = smoothed_sent_point(state, (1.5 * dt * frame, 0.0, 0.0), smoothing_ms, dt, (1.5, 0.0, 0.0))
            assert result is not None
            points.append(result[0])
            assert result[1][0] == pytest.approx((points[-1][0] - points[-2][0]) / dt)
        assert result[1][0] == pytest.approx(1.5, abs=0.01)

    @pytest.mark.parametrize("hz", [30, 60])
    def test_switched_off_while_moving_the_sent_speed_stays_the_points(self, hz: int) -> None:
        state, dt = _seeded(), 1 / hz
        for frame in range(1, 2 * hz):
            smoothed_sent_point(state, (1.5 * dt * frame, 0.0, 0.0), 150, dt, (1.5, 0.0, 0.0))
        result = smoothed_sent_point(state, (3.0, 0.0, 0.0), 0, dt, (1.5, 0.0, 0.0))
        assert result is not None
        assert result[1][0] == pytest.approx(1.5, abs=0.01)

    def test_switched_back_on_while_fading_it_carries_on_from_the_fade(self) -> None:
        state = _seeded()
        x = self._walk_lagging(state)
        x += 2.0 * _FRAME_DT
        faded = smoothed_sent_point(state, (x, 0.0, 0.0), 0, _FRAME_DT, (2.0, 0.0, 0.0))
        x += 2.0 * _FRAME_DT
        resumed = smoothed_sent_point(state, (x, 0.0, 0.0), 1000, _FRAME_DT, (2.0, 0.0, 0.0))
        assert faded is not None and resumed is not None
        assert resumed[0][0] - faded[0][0] < 0.1
        assert x - resumed[0][0] > 0.4
        assert state.fade is None

    def test_switched_back_on_it_starts_where_the_fade_would_have_been_this_frame(self) -> None:
        state = _seeded()
        x = self._walk_lagging(state)
        x += 2.0 * _FRAME_DT
        smoothed_sent_point(state, (x, 0.0, 0.0), 0, _FRAME_DT, (2.0, 0.0, 0.0))
        fading = copy.deepcopy(state)
        x += 2.0 * _FRAME_DT
        faded = smoothed_sent_point(fading, (x, 0.0, 0.0), 0, _FRAME_DT, (2.0, 0.0, 0.0))
        resumed = smoothed_sent_point(state, (x, 0.0, 0.0), 1000, _FRAME_DT, (2.0, 0.0, 0.0))
        assert faded is not None and resumed is not None
        assert resumed[0] == pytest.approx(faded[0], abs=1e-12)

    def test_a_reposition_ends_the_fade(self) -> None:
        state = _seeded()
        x = self._walk_lagging(state)
        smoothed_sent_point(state, (x, 0.0, 0.0), 0, _FRAME_DT, (2.0, 0.0, 0.0))
        state.since_reposition_s = 0.0
        assert smoothed_sent_point(state, (x + 5.0, 0.0, 0.0), 0, _FRAME_DT, _STILL) is None
        assert state.fade is None

    def test_the_first_frame_starts_on_the_target(self) -> None:
        state = MarkerVelocityState()
        assert smoothed_sent_point(state, (1.0, 2.0, 3.0), 500, _FRAME_DT, _STILL) == ((1.0, 2.0, 3.0), (0.0, 0.0, 0.0))

    def test_a_reposition_lands_on_the_target(self) -> None:
        state = _seeded()
        state.since_reposition_s = 0.0
        assert smoothed_sent_point(state, (5.0, 0.0, 1.0), 500, _FRAME_DT, _STILL) == ((5.0, 0.0, 1.0), (0.0, 0.0, 0.0))

    def test_a_reposition_leaves_no_speed_to_throw_it_on(self) -> None:
        state = _seeded()
        for _ in range(30):
            smoothed_sent_point(state, (1.0, 0.0, 0.0), 500, _FRAME_DT, _STILL)
        state.since_reposition_s = 0.0
        smoothed_sent_point(state, (-5.0, 0.0, 0.0), 500, _FRAME_DT, _STILL)
        state.since_reposition_s = _FRAME_DT
        assert smoothed_sent_point(state, (-5.0, 0.0, 0.0), 500, _FRAME_DT, _STILL) == (
            (-5.0, 0.0, 0.0),
            (0.0, 0.0, 0.0),
        )

    def test_switched_on_mid_walk_it_carries_on_at_the_markers_speed(self) -> None:
        state = MarkerVelocityState()
        assert smoothed_sent_point(state, (1.0, 0.0, 0.0), 500, _FRAME_DT, (1.5, 0.0, 0.0)) == (
            (1.0, 0.0, 0.0),
            (1.5, 0.0, 0.0),
        )
        assert state.sent_rate == (1.5, 0.0, 0.0)

    def test_a_reposition_lands_still_whatever_the_estimate_says(self) -> None:
        state = _seeded()
        state.since_reposition_s = 0.0
        assert smoothed_sent_point(state, (5.0, 0.0, 0.0), 500, _FRAME_DT, (30.0, 40.0, 0.0)) == (
            (5.0, 0.0, 0.0),
            (0.0, 0.0, 0.0),
        )
        assert state.sent_rate == (0.0, 0.0, 0.0)

    def test_the_sent_speed_never_passes_the_wire_ceiling(self) -> None:
        state = MarkerVelocityState()
        smoothed_sent_point(state, (0.0, 0.0, 0.0), 1, _FRAME_DT, _STILL)
        speeds = [math.hypot(*smoothed_sent_point(state, (2.0, 0.0, 0.0), 1, 0.0005, _STILL)[1]) for _ in range(20)]  # type: ignore[index]
        assert max(speeds) == pytest.approx(20.0)

    def test_a_stopped_point_lands_exactly_and_stops(self) -> None:
        state = _seeded()
        for _ in range(600):
            out = smoothed_sent_point(state, (1.0, 0.0, 0.0), 500, _FRAME_DT, _STILL)
        assert out == ((1.0, 0.0, 0.0), (0.0, 0.0, 0.0))

    def test_a_move_starts_at_no_speed(self) -> None:
        state = _seeded()
        (x, _, _), (vx, _, _) = smoothed_sent_point(state, (1.0, 0.0, 0.0), 500, _FRAME_DT, _STILL)  # type: ignore[misc]
        assert 0.0 < x < 0.01
        assert 0.0 < vx < 1.0

    @pytest.mark.parametrize("smoothing_ms", [100, 500, 1000])
    def test_a_move_comes_within_a_tenth_in_the_setting(self, smoothing_ms: int) -> None:
        state = _seeded()
        seconds = 0.0
        while (state.sent or (0.0,))[0] < 0.9:
            smoothed_sent_point(state, (1.0, 0.0, 0.0), smoothing_ms, 0.001, _STILL)
            seconds += 0.001
        assert seconds == pytest.approx(smoothing_ms / 1000, rel=0.01)

    def test_it_never_runs_past_a_target_that_stays(self) -> None:
        state = _seeded()
        xs = [smoothed_sent_point(state, (1.0, -2.0, 0.5), 300, _FRAME_DT, _STILL)[0] for _ in range(240)]  # type: ignore[index]
        assert [x for x, _, _ in xs] == sorted(x for x, _, _ in xs)
        assert max(x for x, _, _ in xs) <= 1.0
        assert min(y for _, y, _ in xs) >= -2.0
        assert xs[-1] == pytest.approx((1.0, -2.0, 0.5), abs=1e-6)

    @pytest.mark.parametrize("frames", [1, 3, 12])
    def test_one_long_frame_moves_it_as_far_as_the_same_time_in_short_ones(self, frames: int) -> None:
        stepped, stalled = _seeded(), _seeded()
        for _ in range(frames):
            smoothed_sent_point(stepped, (1.0, 0.0, 0.0), 500, _FRAME_DT, _STILL)
        smoothed_sent_point(stalled, (1.0, 0.0, 0.0), 500, frames * _FRAME_DT, _STILL)
        assert stalled.sent == pytest.approx(stepped.sent, rel=1e-9)
        assert stalled.sent_rate == pytest.approx(stepped.sent_rate, rel=1e-9)

    def test_no_time_moves_nothing(self) -> None:
        state = _seeded()
        smoothed_sent_point(state, (1.0, 0.0, 0.0), 500, _FRAME_DT, _STILL)
        before = (state.sent, state.sent_rate)
        assert smoothed_sent_point(state, (1.0, 0.0, 0.0), 500, 0.0, _STILL) == before
        assert smoothed_sent_point(state, (1.0, 0.0, 0.0), 500, -1.0, _STILL) == before


class TestReposition:
    @staticmethod
    def _rest(state: MarkerVelocityState, at: tuple[float, float, float], frames: int = 30) -> None:
        for _ in range(frames):
            estimate_marker_velocity(state, at, _FRAME_DT)

    def test_a_large_step_from_rest_is_a_reposition(self) -> None:
        state = MarkerVelocityState()
        self._rest(state, (0.0, 0.0, 0.0))
        estimate_marker_velocity(state, (3.0, 0.0, 0.0), _FRAME_DT)
        assert state.since_reposition_s == 0.0
        assert state.since_jump_s == math.inf

    def test_a_step_from_rest_a_walk_could_take_is_not(self) -> None:
        state = MarkerVelocityState()
        self._rest(state, (0.0, 0.0, 0.0))
        estimate_marker_velocity(state, (0.2, 0.0, 0.0), _FRAME_DT)
        assert state.since_reposition_s == math.inf

    def test_a_large_step_while_moving_is_both(self) -> None:
        state = MarkerVelocityState()
        x = 0.0
        for _ in range(60):
            x += 1.0 * _FRAME_DT
            estimate_marker_velocity(state, (x, 0.0, 0.0), _FRAME_DT)
        estimate_marker_velocity(state, (x + 3.0, 0.0, 0.0), _FRAME_DT)
        assert state.since_reposition_s == state.since_jump_s == 0.0

    def test_it_counts_up_after(self) -> None:
        state = MarkerVelocityState()
        self._rest(state, (0.0, 0.0, 0.0))
        estimate_marker_velocity(state, (3.0, 0.0, 0.0), _FRAME_DT)
        self._rest(state, (3.0, 0.0, 0.0), frames=6)
        assert state.since_reposition_s == pytest.approx(6 * _FRAME_DT)

    def test_a_sample_split_across_two_frames_is_not(self) -> None:
        """An OSC sender's ``/x`` and ``/y`` landing a frame apart, once its pace is known."""
        state = MarkerVelocityState()
        x = y = 0.0
        for frame in range(120):
            if frame % 6 == 0:
                x += 0.2
            elif frame % 6 == 1:
                y += 0.2
            estimate_marker_velocity(state, (x, y, 0.0), _FRAME_DT)
            if frame >= 30:
                assert state.since_reposition_s > 0.0

    def test_a_snap_split_across_two_frames_from_rest_is_one(self) -> None:
        """``/x`` then ``/y`` a frame apart: two 2 m steps, one 2.8 m snap."""
        state = MarkerVelocityState()
        self._rest(state, (0.0, 0.0, 0.0))
        estimate_marker_velocity(state, (2.0, 0.0, 0.0), _FRAME_DT)
        assert state.since_reposition_s == math.inf
        estimate_marker_velocity(state, (2.0, 2.0, 0.0), _FRAME_DT)
        assert state.since_reposition_s == 0.0

    def test_a_slow_writer_setting_off_is_not_one(self) -> None:
        """At 2 Hz, two steps from rest add up past the reposition step without either being a snap."""
        state = MarkerVelocityState()
        self._rest(state, (0.0, 0.0, 0.0))
        x = 0.0
        for frame in range(120):
            if frame % 30 == 0:
                x += 1.3
            estimate_marker_velocity(state, (x, 0.0, 0.0), _FRAME_DT)
            assert state.since_reposition_s > 0.0

    def test_a_long_step_long_after_a_restart_is_one_only_as_a_jump(self) -> None:
        state = MarkerVelocityState()
        self._rest(state, (0.0, 0.0, 0.0))
        estimate_marker_velocity(state, (1.0, 0.0, 0.0), _FRAME_DT)
        self._rest(state, (1.0, 0.0, 0.0), frames=8)
        estimate_marker_velocity(state, (4.0, 0.0, 0.0), _FRAME_DT)
        assert state.since_reposition_s == 0.0

    @pytest.mark.parametrize("rested", [6, 24, 29, 42])
    def test_a_long_step_after_a_nudge_from_rest_is_one(self, rested: int) -> None:
        """A reset half a second after a two-frame nudge: neither a restart nor a fast step, still from rest."""
        state = MarkerVelocityState()
        self._rest(state, (0.0, 0.0, 0.0))
        estimate_marker_velocity(state, (0.02, 0.0, 0.0), _FRAME_DT)
        estimate_marker_velocity(state, (0.04, 0.0, 0.0), _FRAME_DT)
        self._rest(state, (0.04, 0.0, 0.0), frames=rested)
        estimate_marker_velocity(state, (4.04, 0.0, 0.0), _FRAME_DT)
        assert state.since_reposition_s == 0.0

    def test_a_long_step_of_a_slow_writer_still_moving_is_not_one(self) -> None:
        """3 m every third of a second is 9 m/s: the marker is moving, and under the jump speed."""
        state = MarkerVelocityState()
        self._rest(state, (0.0, 0.0, 0.0))
        x = 0.0
        for frame in range(120):
            if frame % 20 == 0:
                x += 3.0
            estimate_marker_velocity(state, (x, 0.0, 0.0), _FRAME_DT)
            if frame >= 60 and frame % 20 == 0:
                assert any(state.velocity[:2])
                assert state.since_reposition_s > 0.0

    def test_a_snap_taken_back_the_next_frame_is_one_too(self) -> None:
        """Back where the restart started, but 3 m from where it landed."""
        state = MarkerVelocityState()
        self._rest(state, (0.0, 0.0, 0.0))
        estimate_marker_velocity(state, (3.0, 0.0, 0.0), _FRAME_DT)
        estimate_marker_velocity(state, (3.0, 0.0, 0.0), _FRAME_DT)
        estimate_marker_velocity(state, (0.0, 0.0, 0.0), _FRAME_DT)
        assert state.since_reposition_s == 0.0

    def test_a_short_snap_split_across_two_frames_is_not(self) -> None:
        state = MarkerVelocityState()
        self._rest(state, (0.0, 0.0, 0.0))
        estimate_marker_velocity(state, (1.5, 0.0, 0.0), _FRAME_DT)
        estimate_marker_velocity(state, (1.5, 1.5, 0.0), _FRAME_DT)
        assert state.since_reposition_s == math.inf

    def test_a_fast_drag_is_a_jump_but_not_a_reposition(self) -> None:
        state = MarkerVelocityState()
        x = 0.0
        for frame in range(60):
            x += 15.0 * _FRAME_DT
            estimate_marker_velocity(state, (x, 0.0, 0.0), _FRAME_DT)
            if frame >= 5:
                assert state.since_jump_s == 0.0
            assert state.since_reposition_s > 0.0

    def test_a_long_jump_while_moving_is_both(self) -> None:
        state = MarkerVelocityState()
        x = 0.0
        for _ in range(60):
            x += 2.0 * _FRAME_DT
            estimate_marker_velocity(state, (x, 0.0, 0.0), _FRAME_DT)
        estimate_marker_velocity(state, (x + 3.0, 0.0, 0.0), _FRAME_DT)
        assert state.since_reposition_s == state.since_jump_s == 0.0

    def test_a_slow_writers_long_steps_are_not(self) -> None:
        """An OSC sender at 2 Hz with a performer at 6 m/s: each step is 3 m, but slow."""
        state = MarkerVelocityState()
        x = 0.0
        for frame in range(600):
            if frame % 30 == 0:
                x += 3.0
            estimate_marker_velocity(state, (x, 0.0, 0.0), _FRAME_DT)
            if frame >= 120:
                assert state.since_reposition_s > 0.0

    @pytest.mark.parametrize(("hz", "speed"), [(60, 3.0), (10, 2.0)])
    def test_a_walk_from_rest_never_is(self, hz: int, speed: float) -> None:
        state = MarkerVelocityState()
        self._rest(state, (0.0, 0.0, 0.0))
        x = 0.0
        for frame in range(120):
            if frame % (60 // hz) == 0:
                x += speed / hz
            estimate_marker_velocity(state, (x, 0.0, 0.0), _FRAME_DT)
            assert state.since_reposition_s > 0.0


class TestMarkerSmoothedPoint:
    def test_the_smoothed_point_is_sent_in_place_of_the_position(self) -> None:
        marker = Marker(1, "T1")
        marker.set_pos(1.0, 2.0, 1.5)
        marker.set_lift(0.25)
        marker.set_motion((0.0, 0.0, 0.0), (0.5, -0.5), (0.75, 1.0, 1.25))
        assert marker.pos == (1.0, 2.0, 1.5)
        assert marker.sent_pos == (0.75, 1.0, 1.25)
        marker.set_motion((0.0, 0.0, 0.0), (0.5, -0.5), None)
        assert marker.sent_pos == (1.5, 1.5, 1.75)

    def test_psn_sends_the_smoothed_point(self) -> None:
        marker = Marker(1, "T1")
        marker.set_pos(1.0, 2.0, 1.5)
        marker.set_motion((1.0, 0.0, 0.0), (0.0, 0.0), (0.75, 1.0, 1.25))
        tracker = marker.to_psn_marker()
        assert (tracker.pos.x, tracker.pos.y, tracker.pos.z) == (0.75, 1.0, 1.25)
        assert (tracker.speed.x, tracker.speed.y, tracker.speed.z) == (1.0, 0.0, 0.0)

    def test_otp_sends_the_smoothed_point(self) -> None:
        def otp(marker: Marker) -> bytes:
            return encode_otp_transform_packet(
                cid=b"\x11" * 16,
                component_name="X",
                folio=1,
                system_number=1,
                timestamp_us=_NOW_US,
                markers=[marker],
                priority=100,
            )

        smoothed = Marker(1, "T1", clock=_StepClock(_NOW_US))
        smoothed.set_pos(1.0, 2.0, 0.5)
        smoothed.set_motion((0.0, 0.0, 0.0), (0.0, 0.0), (0.5, 1.5, 0.25))
        placed = Marker(1, "T1", clock=_StepClock(_NOW_US))
        placed.set_pos(0.5, 1.5, 0.25)
        assert otp(smoothed) == otp(placed)

    def test_the_frames_write_stamps_the_marker(self) -> None:
        clock = _StepClock(_NOW_US - 5_000_000)
        marker = Marker(1, "T1", clock=clock)
        marker.set_pos(1.0, 2.0, 0.0)
        clock.now = _NOW_US
        marker.set_motion((0.0, 0.0, 0.0), (0.0, 0.0), (0.3, 0.3, 0.0))
        assert marker.timestamp == _NOW_US
        assert not is_marker_stale(marker)
