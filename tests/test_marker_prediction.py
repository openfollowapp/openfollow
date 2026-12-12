# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Output prediction: the prediction itself, and every output sending it while the marker stays real."""

from __future__ import annotations

import math

import pytest
from conftest import PsnStepClock as _StepClock

from openfollow.otp.server import encode_otp_transform_packet
from openfollow.psn.marker import Marker, is_marker_stale
from openfollow.rttrpm.server import RttrpmServer
from openfollow.runtime.marker_prediction import (
    PREDICTION_FADE_MPS,
    PREDICTION_JUMP_HOLD_S,
    PREDICTION_MAX_SPEED_MPS,
    PREDICTION_RISE_S,
    prediction_offset,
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
    def test_no_horizon_is_no_prediction(self, horizon_ms: int) -> None:
        state = _state(1.0, 2.0)
        state.prediction = (0.5, 1.0)
        assert prediction_offset(state, horizon_ms, _FRAME_DT) == (0.0, 0.0)
        assert state.prediction == (0.0, 0.0)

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

    def test_slowing_down_takes_the_prediction_back_at_once(self) -> None:
        state = _state(2.0, 0.0)
        _settled(state, 500)
        state.velocity = (1.0, 0.0, 0.0)
        assert prediction_offset(state, 500, _FRAME_DT) == pytest.approx((0.5, 0.0))

    def test_a_turn_at_the_same_speed_swings_the_prediction_with_its_rise_time(self) -> None:
        """A new direction is no slowing down: the sent point must not jump across to it in one frame."""
        state = _state(2.0, 0.0)
        _settled(state, 500)
        state.velocity = (0.0, 2.0, 0.0)
        k = 1.0 - math.exp(-_FRAME_DT / PREDICTION_RISE_S)
        assert prediction_offset(state, 500, _FRAME_DT) == pytest.approx((1.0 - k, k))

    def test_slowing_down_in_a_turn_is_never_longer_than_the_new_target(self) -> None:
        state = _state(2.0, 0.0)
        _settled(state, 500)
        state.velocity = (0.0, 1.0, 0.0)
        assert math.hypot(*prediction_offset(state, 500, _FRAME_DT)) == pytest.approx(0.5)

    def test_a_long_stall_lands_on_the_target(self) -> None:
        assert prediction_offset(_state(1.0, 0.0), 1000, 10.0) == pytest.approx((1.0, 0.0))


class TestMarkerPrediction:
    def test_the_prediction_rides_on_what_is_sent_never_on_pos(self) -> None:
        marker = Marker(1, "T1")
        marker.set_pos(1.0, 2.0, 1.5)
        marker.set_lift(0.25)
        marker.set_prediction(0.5, -0.5)
        assert marker.pos == (1.0, 2.0, 1.5)
        assert marker.lifted_pos == (1.0, 2.0, 1.75)
        assert marker.sent_pos == (1.5, 1.5, 1.75)

    def test_psn_sends_the_predicted_position(self) -> None:
        marker = Marker(1, "T1")
        marker.set_pos(1.0, 2.0, 1.5)
        marker.set_lift(0.25)
        marker.set_prediction(0.5, -0.5)
        tracker = marker.to_psn_marker()
        assert (tracker.pos.x, tracker.pos.y, tracker.pos.z) == (1.5, 1.5, 1.75)

    def test_psn_sends_the_real_speed(self) -> None:
        marker = Marker(1, "T1")
        marker.set_speed(1.0, 0.0, 0.0)
        marker.set_prediction(0.8, 0.0)
        tracker = marker.to_psn_marker()
        assert (tracker.speed.x, tracker.speed.y, tracker.speed.z) == (1.0, 0.0, 0.0)

    def test_setting_the_prediction_is_not_a_data_write(self) -> None:
        clock = _StepClock(_NOW_US - 5_000_000)
        marker = Marker(1, "T1", clock=clock)
        marker.set_pos(1.0, 2.0, 0.0)
        stamp = marker.timestamp
        clock.now = _NOW_US
        marker.set_prediction(0.3, 0.3)
        assert marker.timestamp == stamp
        assert is_marker_stale(marker)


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
        predicted.set_prediction(0.4, -0.2)
        assert self._otp(predicted) == self._otp(_placed(1, (1.4, 1.8, 0.5)))

    def test_rttrpm_sends_the_predicted_centroid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        predicted = _placed(1, (1.0, 2.0, 0.5))
        predicted.set_prediction(0.4, -0.2)
        sent = self._rttrpm(monkeypatch, predicted)
        assert sent and sent == self._rttrpm(monkeypatch, _placed(1, (1.4, 1.8, 0.5)))


class TestJumpDetection:
    """The velocity estimate marks a repositioning so the prediction can sit it out."""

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
        state = MarkerVelocityState()
        for frame in range(120):
            x = speed * math.floor(frame / 60 * writer_hz + 1e-9) / writer_hz
            estimate_marker_velocity(state, (x, 0.0, 0.0), 1 / 60)
        assert state.since_jump_s == math.inf

    def test_a_slow_writer_walking_through_a_lift_is_not_a_jump(self) -> None:
        """A zone's lift eases Z every frame; the X/Y of a 10 Hz writer must not read as snaps."""
        state = MarkerVelocityState()
        for frame in range(120):
            x = 2.0 * math.floor(frame / 60 * 10 + 1e-9) / 10
            estimate_marker_velocity(state, (x, 0.0, 1.5 * frame / 60), 1 / 60)
        assert state.since_jump_s == math.inf

    def test_a_fast_walk_is_not_a_jump(self) -> None:
        state = MarkerVelocityState()
        for frame in range(60):
            estimate_marker_velocity(state, (3.0 * frame / 60, 0.0, 0.0), 1 / 60)
        assert state.since_jump_s == math.inf
