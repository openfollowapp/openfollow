# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
"""What each output puts on the wire under its axis settings, read from the emitted bytes."""

from __future__ import annotations

import struct
from unittest.mock import MagicMock

import pypsn
import pytest
from conftest import psn_packet_clock

import openfollow.psn.receiver as receiver_module
from openfollow.axes import IDENTITY, AxisMap
from openfollow.otp.server import _M_TO_UM, OtpServer, _build_position_module, encode_otp_transform_packet
from openfollow.psn.receiver import PsnReceiver
from openfollow.psn.server import PsnServer
from openfollow.rttrpm.server import RttrpmServer

pytestmark = pytest.mark.unit

# 1 m stage left, 2 m upstage, 3 m up.
_STAGE = (1.0, 2.0, 3.0)
_Y_UP_TOWARD_AUDIENCE = AxisMap.from_settings("y_toward_audience", False, False, False, False)
_Y_UP_UPSTAGE = AxisMap.from_settings("y_upstage", False, False, False, False)
_SWAP_FLIP_X = AxisMap.from_settings("z", True, True, False, False)


def _vec(v: pypsn.PsnVector3) -> tuple[float, float, float]:
    return (v.x, v.y, v.z)


def _psn_tracker(monkeypatch: pytest.MonkeyPatch, axes: AxisMap | None) -> pypsn.PsnTracker:
    server = PsnServer(mcast_ip=None) if axes is None else PsnServer(mcast_ip=None, axes=axes)
    marker = server.add_marker(1, "T1")
    marker.set_pos(*_STAGE)
    marker.set_speed(0.5, -0.25, 0.125)
    sent: list[bytes] = []
    monkeypatch.setattr(server, "_send", lambda data, stop_event=None: sent.append(data))
    server._send_data_packet()
    return pypsn.parse_psn_packet(sent[0]).trackers[0]


class TestPsn:
    def test_the_default_sends_the_stage_frame(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tracker = _psn_tracker(monkeypatch, None)
        assert _vec(tracker.pos) == _STAGE
        assert _vec(tracker.speed) == (0.5, -0.25, 0.125)

    def test_y_up_toward_the_audience_sends_height_on_y_and_depth_on_z(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tracker = _psn_tracker(monkeypatch, _Y_UP_TOWARD_AUDIENCE)
        assert _vec(tracker.pos) == (1.0, 3.0, -2.0)
        assert _vec(tracker.speed) == (0.5, 0.125, 0.25)

    def test_y_up_upstage_sends_depth_upstage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert _vec(_psn_tracker(monkeypatch, _Y_UP_UPSTAGE).pos) == (1.0, 3.0, 2.0)

    def test_set_axes_applies_from_the_next_packet(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = PsnServer(mcast_ip=None)
        server.add_marker(1, "T1").set_pos(*_STAGE)
        sent: list[bytes] = []
        monkeypatch.setattr(server, "_send", lambda data, stop_event=None: sent.append(data))
        server._send_data_packet()
        server.set_axes(_SWAP_FLIP_X)
        server._send_data_packet()
        assert [_vec(pypsn.parse_psn_packet(data).trackers[0].pos) for data in sent] == [_STAGE, (-2.0, 1.0, 3.0)]


class TestPsnReceive:
    def _receive(self, monkeypatch: pytest.MonkeyPatch, sent_by: AxisMap, read_by: AxisMap) -> PsnReceiver:
        receiver = PsnReceiver(axes=read_by)
        receiver._on_packet(pypsn.parse_psn_packet(self._packet(monkeypatch, sent_by)), "192.0.2.10")
        return receiver

    @staticmethod
    def _packet(monkeypatch: pytest.MonkeyPatch, axes: AxisMap) -> bytes:
        server = PsnServer(mcast_ip=None, axes=axes)
        marker = server.add_marker(7, "T7")
        marker.set_pos(*_STAGE)
        marker.set_speed(0.5, -0.25, 0.125)
        sent: list[bytes] = []
        monkeypatch.setattr(server, "_send", lambda data, stop_event=None: sent.append(data))
        server._send_data_packet()
        return sent[0]

    @pytest.mark.parametrize("axes", [IDENTITY, _Y_UP_TOWARD_AUDIENCE, _Y_UP_UPSTAGE, _SWAP_FLIP_X])
    def test_a_station_reads_back_the_stage_frame_another_sent_on_the_same_axes(
        self, monkeypatch: pytest.MonkeyPatch, axes: AxisMap
    ) -> None:
        marker = self._receive(monkeypatch, axes, axes).get_marker(7)
        assert marker is not None
        assert marker.pos == _STAGE
        assert marker.speed == (0.5, -0.25, 0.125)

    def test_a_station_on_other_axes_reads_the_wire_as_its_own(self, monkeypatch: pytest.MonkeyPatch) -> None:
        marker = self._receive(monkeypatch, _Y_UP_TOWARD_AUDIENCE, IDENTITY).get_marker(7)
        assert marker is not None
        assert marker.pos == (1.0, 3.0, -2.0)

    def test_set_axes_applies_from_the_next_packet(self, monkeypatch: pytest.MonkeyPatch) -> None:
        receiver = PsnReceiver()
        packet = pypsn.parse_psn_packet(self._packet(monkeypatch, _SWAP_FLIP_X))
        receiver.set_axes(_SWAP_FLIP_X)
        receiver._on_packet(packet, "192.0.2.10")
        marker = receiver.get_marker(7)
        assert marker is not None
        assert marker.pos == _STAGE

    def test_an_axes_change_derives_no_speed_across_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A sender that sends no speed of its own, its marker standing still: the change moves no marker."""
        server = PsnServer(mcast_ip=None)
        server.add_marker(7, "T7").set_pos(*_STAGE)
        sent: list[bytes] = []
        monkeypatch.setattr(server, "_send", lambda data, stop_event=None: sent.append(data))
        server._send_data_packet()
        packet = pypsn.parse_psn_packet(sent[0])
        monkeypatch.setattr(receiver_module.time, "monotonic", psn_packet_clock(10.0, 10.016))

        receiver = PsnReceiver()
        receiver._on_packet(packet, "192.0.2.10")
        receiver.set_axes(_Y_UP_TOWARD_AUDIENCE)
        receiver._on_packet(packet, "192.0.2.10")

        marker = receiver.get_marker(7)
        assert marker is not None
        assert marker.pos == (1.0, -3.0, 2.0)
        assert marker.speed == (0.0, 0.0, 0.0)


def _otp_packet(axes: AxisMap | None) -> bytes:
    server = PsnServer(mcast_ip=None)
    marker = server.add_marker(1, "T1")
    marker.set_pos(*_STAGE)
    kwargs = {} if axes is None else {"axes": axes}
    return encode_otp_transform_packet(
        cid=b"\x11" * 16,
        component_name="X",
        folio=1,
        system_number=1,
        timestamp_us=3_600_000_000,
        markers=[marker],
        priority=100,
        **kwargs,
    )


def _otp_module(x: float, y: float, z: float) -> bytes:
    return _build_position_module(int(x * _M_TO_UM), int(y * _M_TO_UM), int(z * _M_TO_UM))


class TestOtp:
    def test_the_default_sends_the_stage_frame(self) -> None:
        packet = _otp_packet(None)
        assert _otp_module(*_STAGE) in packet

    def test_the_axes_reorder_the_position_module(self) -> None:
        packet = _otp_packet(_Y_UP_TOWARD_AUDIENCE)
        assert _otp_module(1.0, 3.0, -2.0) in packet
        assert _otp_module(*_STAGE) not in packet

    def test_set_axes_applies_from_the_next_folio(self) -> None:
        server = OtpServer()
        server._socket = MagicMock()
        marker = PsnServer(mcast_ip=None).add_marker(1, "T1")
        marker.set_pos(*_STAGE)
        server.register_marker(marker)
        server._send_transform_packet()
        server.set_axes(_Y_UP_TOWARD_AUDIENCE)
        server._send_transform_packet()
        first, second = (call.args[0] for call in server._socket.sendto.call_args_list)
        assert _otp_module(*_STAGE) in first
        assert _otp_module(1.0, 3.0, -2.0) in second


def _rttrpm_packets(
    monkeypatch: pytest.MonkeyPatch, axes: AxisMap | None, *, then: AxisMap | None = None
) -> list[bytes]:
    server = (
        RttrpmServer(host="127.0.0.1", port=24_002)
        if axes is None
        else RttrpmServer(host="127.0.0.1", port=24_002, axes=axes)
    )
    server_marker = PsnServer(mcast_ip=None).add_marker(1, "T1")
    server_marker.set_pos(*_STAGE)
    server.register_marker(server_marker)
    sent: list[bytes] = []
    monkeypatch.setattr(server, "_socket", object())
    monkeypatch.setattr(server, "_send", lambda data, stop_event=None: sent.append(data))
    server._send_packet()
    if then is not None:
        server.set_axes(then)
        server._send_packet()
    return sent


class TestRttrpm:
    def test_the_default_sends_the_stage_frame(self, monkeypatch: pytest.MonkeyPatch) -> None:
        (packet,) = _rttrpm_packets(monkeypatch, None)
        assert struct.pack("!ddd", *_STAGE) in packet

    def test_the_axes_reorder_the_centroid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        (packet,) = _rttrpm_packets(monkeypatch, _SWAP_FLIP_X)
        assert struct.pack("!ddd", -2.0, 1.0, 3.0) in packet

    def test_set_axes_applies_from_the_next_packet(self, monkeypatch: pytest.MonkeyPatch) -> None:
        first, second = _rttrpm_packets(monkeypatch, None, then=_Y_UP_UPSTAGE)
        assert struct.pack("!ddd", *_STAGE) in first
        assert struct.pack("!ddd", 1.0, 3.0, 2.0) in second
