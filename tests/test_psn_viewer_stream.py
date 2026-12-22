# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The PSN viewer stream: what each station sends, and how another station reads it."""

from __future__ import annotations

import socket
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pypsn
import pytest

import openfollow.psn.receiver as receiver_module
import openfollow.psn.server as server_module
from openfollow.axes import AxisMap
from openfollow.packet_chunking import MAX_DATAGRAM_BYTES
from openfollow.psn.marker import MARKER_STALE_AFTER_S, Marker
from openfollow.psn.receiver import PsnReceiver, PsnViewerReceiver, ViewerPositions
from openfollow.psn.server import PsnServer
from openfollow.psn.viewer import VIEWER_GROUP, VIEWER_PORT, viewer_system_name
from tests import _pinned_iface

pytestmark = pytest.mark.unit

_NOW_US = 5_000_000
_PEER = "192.0.2.21"
_OTHER = "192.0.2.22"


def _vec(v: Any) -> tuple[float, float, float]:
    return (v.x, v.y, v.z)


def _server(*, name: str = "Stage Left", axes: AxisMap | None = None, now_us: list[int] | None = None) -> PsnServer:
    clock = now_us if now_us is not None else [_NOW_US]
    kwargs: dict[str, Any] = {} if axes is None else {"axes": axes}
    return PsnServer(system_name=name, mcast_ip=None, viewer_stream=True, clock=lambda: clock[0], **kwargs)


def _capture(server: PsnServer) -> list[bytes]:
    """The viewer stream's datagrams; the PSN output's go nowhere."""
    sent: list[bytes] = []
    assert server.viewer is not None
    server._send = lambda _data, stop_event=None: None  # type: ignore[method-assign]
    server.viewer._send = lambda data, stop_event=None: sent.append(data)  # type: ignore[method-assign]
    return sent


def _viewer_frame(server: PsnServer) -> list[pypsn.PsnDataPacket]:
    sent = _capture(server)
    assert server.viewer is not None
    server.viewer._send_data_packet()
    packets = [pypsn.parse_psn_packet(datagram) for datagram in sent]
    assert all(isinstance(packet, pypsn.PsnDataPacket) for packet in packets)
    return packets


def _tracker(server: PsnServer, marker_id: int) -> pypsn.PsnTracker:
    (packet,) = _viewer_frame(server)
    return next(t for t in packet.trackers if t.tracker_id == marker_id)


# --------------------------------------------------------------------------- #
# The stream a station sends
# --------------------------------------------------------------------------- #


class TestViewerSystemName:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("Stage Left", "Stage Left Viewer"),
            ("A" * 57, "A" * 57 + " Viewer"),
            ("A" * 64, "A" * 57 + " Viewer"),
            ("A" * 50 + " " * 7 + "B" * 7, "A" * 50 + " Viewer"),
        ],
    )
    def test_the_name_is_shortened_before_the_suffix_never_the_suffix(self, name: str, expected: str) -> None:
        result = viewer_system_name(name)
        assert result == expected
        assert len(result) <= 64

    def test_the_info_packet_announces_the_viewer_name_and_follows_a_rename(self) -> None:
        server = _server(name="B" * 64)
        server.add_marker(3, "Lead")
        sent = _capture(server)
        assert server.viewer is not None
        server.viewer._send_info_packet()
        server.update_system_name("Stage Right")
        server.viewer._send_info_packet()
        first, second = (pypsn.parse_psn_packet(datagram) for datagram in sent)
        assert (first.name, second.name) == (b"B" * 57 + b" Viewer", b"Stage Right Viewer")
        assert [t.tracker_name for t in second.trackers] == [b"Lead"]


class TestViewerTracker:
    def test_position_is_what_the_output_sends_and_target_is_the_operator_position(self) -> None:
        server = _server()
        marker = server.add_marker(1, "One")
        marker.set_pos(1.0, 2.0, 0.0)
        marker.set_lift(0.5)
        marker.set_motion((0.4, 0.0, 0.0), (0.3, 0.1), None)
        tracker = _tracker(server, 1)
        assert _vec(tracker.pos) == pytest.approx((1.3, 2.1, 0.5))
        assert _vec(tracker.pos) == pytest.approx(marker.sent_pos)
        assert _vec(tracker.trgtpos) == pytest.approx((1.0, 2.0, 0.5))
        assert _vec(tracker.speed) == pytest.approx((0.4, 0.0, 0.0))
        assert (tracker.status, tracker.timestamp) == (1.0, _NOW_US)

    def test_a_smoothed_point_is_sent_as_the_position(self) -> None:
        server = _server()
        marker = server.add_marker(1, "One")
        marker.set_pos(1.0, 2.0, 0.0)
        marker.set_motion((0.0, 0.0, 0.0), (0.0, 0.0), (0.6, 1.8, 0.0))
        tracker = _tracker(server, 1)
        assert _vec(tracker.pos) == pytest.approx((0.6, 1.8, 0.0))
        assert _vec(tracker.trgtpos) == (1.0, 2.0, 0.0)

    def test_the_ai_assisted_anchor_is_the_operator_position(self) -> None:
        server = _server()
        marker = server.add_marker(1, "One")
        marker.set_pos(1.0, 2.0, 0.0)
        marker.set_lift(0.25)
        marker.set_motion((0.0, 0.0, 0.0), (0.0, 0.0), None, operator=(-4.0, 1.0, 0.0))
        tracker = _tracker(server, 1)
        assert (_vec(tracker.pos), _vec(tracker.trgtpos)) == ((1.0, 2.0, 0.25), (-4.0, 1.0, 0.25))

    def test_the_next_frame_without_an_anchor_sends_the_position_again(self) -> None:
        server = _server()
        marker = server.add_marker(1, "One")
        marker.set_motion((0.0, 0.0, 0.0), (0.0, 0.0), None, operator=(-4.0, 1.0, 0.0))
        marker.set_pos(1.0, 2.0, 0.0)
        marker.set_motion((0.0, 0.0, 0.0), (0.0, 0.0), None)
        assert _vec(_tracker(server, 1).trgtpos) == (1.0, 2.0, 0.0)

    def test_the_stream_stays_in_the_stage_frame_whatever_the_psn_axes(self) -> None:
        axes = AxisMap.from_settings("y_upstage", True, True, False, True)
        server = _server(axes=axes)
        marker = server.add_marker(1, "One")
        marker.set_pos(1.0, 2.0, 3.0)
        output: list[bytes] = []
        server._send = lambda data, stop_event=None: output.append(data)  # type: ignore[method-assign]
        server._send_data_packet()
        (psn_out,) = (pypsn.parse_psn_packet(datagram) for datagram in output)
        assert _vec(psn_out.trackers[0].pos) == pytest.approx(axes.to_wire((1.0, 2.0, 3.0)))
        assert _vec(psn_out.trackers[0].pos) != pytest.approx((1.0, 2.0, 3.0))
        tracker = _tracker(server, 1)
        assert (_vec(tracker.pos), _vec(tracker.trgtpos)) == ((1.0, 2.0, 3.0), (1.0, 2.0, 3.0))

    def test_the_psn_output_keeps_sending_zero_as_target_position(self) -> None:
        server = _server()
        marker = server.add_marker(1, "One")
        marker.set_pos(1.0, 2.0, 3.0)
        output: list[bytes] = []
        server._send = lambda data, stop_event=None: output.append(data)  # type: ignore[method-assign]
        server._send_data_packet()
        (psn_out,) = (pypsn.parse_psn_packet(datagram) for datagram in output)
        assert _vec(psn_out.trackers[0].trgtpos) == (0.0, 0.0, 0.0)

    def test_a_stale_marker_carries_status_zero(self) -> None:
        now = [_NOW_US]
        server = _server(now_us=now)
        marker = server.add_marker(1, "One")
        marker.set_pos(1.0, 2.0, 0.0)
        now[0] += int(MARKER_STALE_AFTER_S * 1_000_000) - 1
        assert _tracker(server, 1).status == 1.0
        now[0] += 1
        assert _tracker(server, 1).status == 0.0
        assert marker.status == 1.0

    def test_every_controlled_marker_is_sent_whether_or_not_its_positions_differ(self) -> None:
        server = _server()
        for marker_id in (1, 2):
            server.add_marker(marker_id, f"M{marker_id}").set_pos(float(marker_id), 0.0, 0.0)
        server.get_marker(2).set_motion((0.0, 0.0, 0.0), (0.5, 0.0), None)  # type: ignore[union-attr]
        (packet,) = _viewer_frame(server)
        assert sorted(t.tracker_id for t in packet.trackers) == [1, 2]

    def test_a_frame_too_large_for_one_datagram_is_split_across_packets(self) -> None:
        server = _server()
        for marker_id in range(1, 41):
            marker = server.add_marker(marker_id, f"Marker {marker_id}")
            marker.set_pos(float(marker_id), 1.0, 0.0)
            marker.set_motion((0.0, 0.0, 0.0), (0.2, 0.0), None)
        sent = _capture(server)
        assert server.viewer is not None
        server.viewer._send_data_packet()
        packets = [pypsn.parse_psn_packet(datagram) for datagram in sent]
        assert len(packets) > 1
        assert all(len(datagram) <= MAX_DATAGRAM_BYTES for datagram in sent)
        assert {(p.info.frame_id, p.info.packet_count, p.info.timestamp) for p in packets} == {
            (0, len(packets), _NOW_US)
        }
        trackers = {t.tracker_id: t for p in packets for t in p.trackers}
        assert sorted(trackers) == list(range(1, 41))
        assert all(_vec(t.pos)[0] == pytest.approx(_vec(t.trgtpos)[0] + 0.2) for t in trackers.values())


class _FakeMcastSocket:
    instances: list[_FakeMcastSocket] = []

    def __init__(self, _family: int, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.sent: list[tuple[str, int]] = []
        _FakeMcastSocket.instances.append(self)

    def getsockname(self) -> tuple[str, int]:
        return ("192.0.2.10", 40000 + len(_FakeMcastSocket.instances))

    def sendto(self, _data: bytes, dest: tuple[str, int]) -> None:
        self.sent.append(dest)

    def __enter__(self) -> _FakeMcastSocket:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class TestViewerSenderLifecycle:
    @pytest.fixture(autouse=True)
    def _fake_sockets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _FakeMcastSocket.instances = []
        monkeypatch.setattr(server_module.multicast_expert, "McastTxSocket", _FakeMcastSocket)
        _pinned_iface.install(monkeypatch)

    def test_it_runs_on_the_station_interface_and_stops_with_the_psn_output(self) -> None:
        server = PsnServer(source_ip="169.254.7.7", source_iface="eth1", viewer_stream=True)
        viewer = server.viewer
        assert viewer is not None
        server.start(retry_open=False)
        try:
            output, stream = _FakeMcastSocket.instances
            assert stream.kwargs["mcast_ips"] == [VIEWER_GROUP]
            assert stream.kwargs["iface"] == output.kwargs["iface"] == _pinned_iface.pinned("eth1", "169.254.7.7")
            assert viewer.bound_source_ip() == "169.254.7.7"
            assert viewer.source_address() == stream.getsockname() != server.source_address()
            viewer._send(b"x")
            assert stream.sent == [(VIEWER_GROUP, VIEWER_PORT)]
            server.rebind("169.254.8.8", source_iface="eth2")
            assert _FakeMcastSocket.instances[-1].kwargs["iface"] == _pinned_iface.pinned("eth2", "169.254.8.8")
            assert viewer.bound_source_ip() == "169.254.8.8"
        finally:
            server.stop()
        assert viewer.bound_source_ip() is None
        assert viewer.source_address() is None

    def test_a_psn_output_without_the_stream_sends_none(self) -> None:
        server = PsnServer(source_ip="169.254.7.7", source_iface="eth1")
        server.start(retry_open=False)
        try:
            assert server.viewer is None
            assert len(_FakeMcastSocket.instances) == 1
        finally:
            server.stop()

    def test_a_socket_that_will_not_open_is_logged_as_the_viewer_streams(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def _refuse(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("no route")

        monkeypatch.setattr(server_module.multicast_expert, "McastTxSocket", _refuse)
        server = PsnServer(source_ip="169.254.7.7", source_iface="eth1", viewer_stream=True)
        assert server.viewer is not None
        with caplog.at_level("WARNING", logger="openfollow.psn.server"):
            assert server.viewer._try_open_multicast_socket_once(attempt=1) is False
        assert [r.getMessage() for r in caplog.records] == [
            "PSN viewer stream multicast socket failed (attempt 1): no route"
        ]

    def test_its_send_failures_are_recorded_apart_from_the_psn_outputs(self) -> None:
        server = _server()
        viewer = server.viewer
        assert viewer is not None
        viewer._mcast_ip = VIEWER_GROUP
        viewer._open_error = None
        viewer._send(b"x")
        assert viewer.send_health.status().label == "PSN viewer stream"
        assert server.send_health.status().label == "PSN"


# --------------------------------------------------------------------------- #
# Reading the stream
# --------------------------------------------------------------------------- #


def _sent_tracker(
    marker_id: int,
    *,
    output: tuple[float, float, float] = (2.0, 1.0, 0.0),
    operator: tuple[float, float, float] = (1.5, 1.0, 0.0),
    status: float = 1.0,
) -> pypsn.PsnTracker:
    zero = pypsn.PsnVector3(0.0, 0.0, 0.0)
    return pypsn.PsnTracker(
        tracker_id=marker_id,
        pos=pypsn.PsnVector3(*output),
        speed=zero,
        ori=zero,
        accel=zero,
        trgtpos=pypsn.PsnVector3(*operator),
        status=status,
        timestamp=1,
    )


def _wire(*trackers: pypsn.PsnTracker) -> object:
    """A data packet through the wire format and back, as the receive thread hands it over."""
    info = pypsn.PsnInfo(timestamp=1, version_high=2, version_low=0, frame_id=0, packet_count=1)
    data = pypsn.prepare_psn_data_packet_bytes(pypsn.PsnDataPacket(info=info, trackers=list(trackers)))
    return pypsn.parse_psn_packet(data)


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class TestViewerReceiver:
    @staticmethod
    def _receiver() -> tuple[PsnViewerReceiver, _Clock]:
        clock = _Clock()
        return PsnViewerReceiver(clock=clock), clock

    def test_a_tracker_is_read_as_the_station_it_came_from(self) -> None:
        receiver, _ = self._receiver()
        receiver._on_packet(_wire(_sent_tracker(4)), _PEER)
        assert receiver.positions(4, _PEER) == ViewerPositions((2.0, 1.0, 0.0), (1.5, 1.0, 0.0))

    def test_a_tracker_from_an_unknown_source_address_is_not_read_as_the_controllers(self) -> None:
        receiver, _ = self._receiver()
        receiver._on_packet(_wire(_sent_tracker(4)), _OTHER)
        assert receiver.positions(4, _PEER) is None

    def test_an_entry_older_than_a_second_is_gone(self) -> None:
        receiver, clock = self._receiver()
        receiver._on_packet(_wire(_sent_tracker(4)), _PEER)
        clock.now += MARKER_STALE_AFTER_S - 0.01
        assert receiver.positions(4, _PEER) is not None
        clock.now += 0.01
        assert receiver.positions(4, _PEER) is None

    def test_a_marker_stale_at_its_sender_drops_the_entry(self) -> None:
        receiver, _ = self._receiver()
        receiver._on_packet(_wire(_sent_tracker(4)), _PEER)
        receiver._on_packet(_wire(_sent_tracker(4, status=0.0)), _PEER)
        assert receiver.positions(4, _PEER) is None

    def test_a_frame_split_across_packets_is_read_whole(self) -> None:
        receiver, _ = self._receiver()
        server = _server()
        for marker_id in range(1, 41):
            server.add_marker(marker_id, f"Marker {marker_id}").set_pos(float(marker_id), 0.0, 0.0)
        packets = _viewer_frame(server)
        assert len(packets) > 1
        for packet in packets:
            receiver._on_packet(packet, _PEER)
        assert all(receiver.positions(i, _PEER) is not None for i in range(1, 41))
        assert receiver.positions(40, _PEER) == ViewerPositions((40.0, 0.0, 0.0), (40.0, 0.0, 0.0))

    def test_its_own_controlled_markers_are_ignored(self) -> None:
        receiver, _ = self._receiver()
        receiver._on_packet(_wire(_sent_tracker(4)), _PEER)
        receiver.set_ignore_ids({4})
        assert receiver.positions(4, _PEER) is None
        receiver._on_packet(_wire(_sent_tracker(4)), _PEER)
        assert receiver.positions(4, _PEER) is None

    @pytest.mark.parametrize(
        "tracker",
        [
            _sent_tracker(4, output=(float("nan"), 0.0, 0.0)),
            _sent_tracker(4, operator=(0.0, float("inf"), 0.0)),
        ],
    )
    def test_a_non_finite_position_is_not_read(self, tracker: pypsn.PsnTracker) -> None:
        receiver, _ = self._receiver()
        receiver._on_packet(_wire(tracker), _PEER)
        assert receiver.positions(4, _PEER) is None

    @pytest.mark.parametrize(
        "tracker",
        [
            pypsn.PsnTracker(tracker_id=4, pos=pypsn.PsnVector3(1.0, 2.0, 0.0), status=1.0),
            _sent_tracker(0),
            _sent_tracker(4, status=float("nan")),
            _sent_tracker(4, status="abc"),  # type: ignore[arg-type]
            _sent_tracker(4, status=None),  # type: ignore[arg-type]
        ],
    )
    def test_a_tracker_missing_what_the_stream_carries_is_not_read(self, tracker: pypsn.PsnTracker) -> None:
        receiver, _ = self._receiver()
        receiver._on_packet(pypsn.PsnDataPacket(info=None, trackers=[tracker]), _PEER)
        assert receiver.positions(tracker.tracker_id, _PEER) is None

    def test_a_malformed_tracker_is_ignored(self) -> None:
        receiver, _ = self._receiver()
        odd = SimpleNamespace(tracker_id=4, status=1.0, pos=object(), trgtpos=object())
        receiver._on_packet(pypsn.PsnDataPacket(info=None, trackers=[odd]), _PEER)
        assert receiver.positions(4, _PEER) is None

    def test_an_info_packet_is_ignored(self) -> None:
        receiver, _ = self._receiver()
        receiver._on_packet(pypsn.PsnInfoPacket(info=None, name="X Viewer", trackers=[]), _PEER)
        assert receiver._entries == {}

    def test_a_flood_of_senders_is_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(receiver_module, "_VIEWER_MAX_ENTRIES", 3)
        receiver, _ = self._receiver()
        for index in range(5):
            receiver._on_packet(_wire(_sent_tracker(4)), f"192.0.2.{index}")
        assert [receiver.positions(4, f"192.0.2.{index}") is not None for index in range(5)] == [
            True,
            True,
            True,
            False,
            False,
        ]
        receiver._on_packet(_wire(_sent_tracker(4, operator=(9.0, 9.0, 0.0))), "192.0.2.0")
        assert receiver.positions(4, "192.0.2.0") == ViewerPositions((2.0, 1.0, 0.0), (9.0, 9.0, 0.0))

    def test_expired_entries_make_room_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(receiver_module, "_VIEWER_MAX_ENTRIES", 1)
        receiver, clock = self._receiver()
        receiver._on_packet(_wire(_sent_tracker(4)), _PEER)
        clock.now += MARKER_STALE_AFTER_S
        receiver._on_packet(_wire(_sent_tracker(5)), _OTHER)
        assert receiver.positions(5, _OTHER) is not None

    def test_a_packet_from_a_stopped_generation_is_dropped(self) -> None:
        receiver, _ = self._receiver()
        receiver._on_packet(_wire(_sent_tracker(4)), _PEER, generation=object())
        assert receiver.positions(4, _PEER) is None


class TestViewerReceiverSockets:
    def test_it_joins_the_viewer_group_on_the_station_interface(self, monkeypatch: pytest.MonkeyPatch) -> None:
        opened: list[tuple[Any, ...]] = []

        class _Refused(OSError):
            pass

        def _pinned(*args: Any) -> socket.socket:
            opened.append(args)
            raise _Refused("no such interface")

        monkeypatch.setattr(receiver_module, "_pinned_socket", _pinned)
        monkeypatch.setattr(receiver_module, "retry_with_backoff", lambda *_args, **_kwargs: None)
        receiver = PsnViewerReceiver()
        receiver.start("169.254.7.7", "eth1")
        receiver.stop()
        receiver.start("", "")
        receiver.stop()
        assert opened == [
            ("169.254.7.7", VIEWER_PORT, "eth1", VIEWER_GROUP),
            ("0.0.0.0", VIEWER_PORT, "", VIEWER_GROUP),
        ]

    @staticmethod
    def _refused_once(monkeypatch: pytest.MonkeyPatch, sock: socket.socket) -> list[Callable[[int], bool]]:
        """The first join is refused, the next gets *sock*; returns the retry's attempt, run by the test."""
        results: list[Any] = [OSError("no such interface"), sock]

        def _pinned(*_args: Any) -> socket.socket:
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        attempts: list[Callable[[int], bool]] = []
        monkeypatch.setattr(receiver_module, "_pinned_socket", _pinned)
        monkeypatch.setattr(
            receiver_module, "retry_with_backoff", lambda attempt, _stop, first: attempts.append(attempt)
        )
        return attempts

    def test_a_refused_join_is_retried_until_it_joins(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("127.0.0.1", 0))
            attempts = self._refused_once(monkeypatch, sock)
            receiver = PsnViewerReceiver()
            with caplog.at_level("INFO", logger="openfollow.psn.receiver"):
                receiver.start("169.254.7.7", "eth1")
                (attempt,) = attempts
                assert attempt(2) is True
            receiver.stop()
            assert sock.fileno() == -1
        assert [r.getMessage() for r in caplog.records] == [
            "PSN viewer stream not joined (attempt 1): no such interface",
            "PSN viewer stream joined on retry 2.",
        ]

    def test_a_join_that_lands_after_the_stop_releases_its_socket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("127.0.0.1", 0))
            attempts = self._refused_once(monkeypatch, sock)
            receiver = PsnViewerReceiver()
            receiver.start("169.254.7.7", "eth1")
            receiver.stop()
            (attempt,) = attempts
            assert attempt(2) is True
            assert sock.fileno() == -1

    def test_a_join_refused_after_the_stop_is_not_logged(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as unused:
            attempts = self._refused_once(monkeypatch, unused)
        monkeypatch.setattr(receiver_module, "_pinned_socket", lambda *_args: (_ for _ in ()).throw(OSError("gone")))
        receiver = PsnViewerReceiver()
        receiver.start("169.254.7.7", "eth1")
        receiver.stop()
        caplog.clear()
        with caplog.at_level("WARNING", logger="openfollow.psn.receiver"):
            assert attempts[0](2) is False
        assert caplog.records == []

    def test_a_retry_that_cannot_start_is_logged(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import threading

        real_start = threading.Thread.start

        def _start(thread: threading.Thread) -> None:
            if thread.name == "PSN-ViewerJoin":
                raise RuntimeError("can't start new thread")
            real_start(thread)

        monkeypatch.setattr(receiver_module, "_pinned_socket", lambda *_args: (_ for _ in ()).throw(OSError("gone")))
        monkeypatch.setattr(threading.Thread, "start", _start)
        receiver = PsnViewerReceiver()
        with caplog.at_level("WARNING", logger="openfollow.psn.receiver"):
            receiver.start("169.254.7.7", "eth1")
        receiver.stop()
        assert [r.getMessage() for r in caplog.records] == [
            "PSN viewer stream not joined (attempt 1): gone",
            "PSN viewer stream join will not be retried: can't start new thread",
        ]

    def test_the_pinned_socket_binds_and_joins_the_group_it_is_given(self, monkeypatch: pytest.MonkeyPatch) -> None:
        joins: list[tuple[Any, ...]] = []
        monkeypatch.setattr(receiver_module, "join_multicast_group_on_iface", lambda *args: joins.append(args[1:]))
        bound: list[tuple[str, int]] = []

        class _Sock:
            def setsockopt(self, *_args: Any) -> None:
                return None

            def bind(self, address: tuple[str, int]) -> None:
                bound.append(address)

        monkeypatch.setattr(receiver_module.socket, "socket", lambda *_args: _Sock())
        receiver_module._pinned_socket("169.254.7.7", VIEWER_PORT, "eth1", VIEWER_GROUP)
        assert (bound, joins) == ([(VIEWER_GROUP, VIEWER_PORT)], [(VIEWER_GROUP, "169.254.7.7", "eth1")])

    def test_a_stream_sent_on_loopback_reaches_the_reader(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("127.0.0.1", 0))
            monkeypatch.setattr(receiver_module, "_pinned_socket", lambda *_args: sock)
            receiver = PsnViewerReceiver()
            receiver.start("127.0.0.1", "lo")
            try:
                server = _server()
                server.add_marker(6, "Six").set_pos(1.0, 2.0, 0.0)
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
                    assert server.viewer is not None
                    server.viewer._send = lambda data, stop_event=None: tx.sendto(data, sock.getsockname())  # type: ignore[method-assign]
                    server.viewer._send_data_packet()
                assert _wait_for(lambda: receiver.positions(6, "127.0.0.1") is not None)
            finally:
                receiver.stop()
            assert receiver.positions(6, "127.0.0.1") is None


def _wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.005)
    return True


class TestPsnReceiverCarriesTheStream:
    def test_without_the_stream_there_are_no_viewer_positions(self) -> None:
        assert PsnReceiver().viewer_positions(4, _PEER) is None

    def test_the_stream_follows_the_receivers_start_stop_and_ignore_ids(self, monkeypatch: pytest.MonkeyPatch) -> None:
        events: list[tuple[str, Any]] = []

        class _FakeViewer:
            def __init__(self, *, own_source: Callable[[], Any]) -> None:
                events.append(("own_source", own_source()))

            def start(self, source_ip: str, source_iface: str) -> None:
                events.append(("start", (source_ip, source_iface)))

            def stop(self) -> None:
                events.append(("stop", None))

            def set_ignore_ids(self, ids: set[int]) -> None:
                events.append(("ignore", sorted(ids)))

            def positions(self, marker_id: int, source: str) -> Any:
                return (marker_id, source)

        class _FakeThread:
            def __init__(self, **_kwargs: Any) -> None:
                self.daemon = False

            def start(self) -> None:
                return None

            def stop(self) -> None:
                return None

        monkeypatch.setattr(receiver_module, "PsnViewerReceiver", _FakeViewer)
        monkeypatch.setattr(receiver_module, "_RobustReceiver", _FakeThread)
        receiver = PsnReceiver(
            source_ip="10.0.0.5",
            source_iface="eth1",
            ignore_ids=[2],
            viewer_stream=True,
            viewer_own_source=lambda: ("10.0.0.5", 4000),
        )
        receiver.start()
        receiver.set_ignore_ids({3})
        receiver.rebind("10.0.1.5")
        receiver.set_enabled(False)
        assert receiver.viewer_positions(4, _PEER) == (4, _PEER)
        assert events == [
            ("own_source", ("10.0.0.5", 4000)),
            ("ignore", [2]),
            ("start", ("10.0.0.5", "eth1")),
            ("ignore", [3]),
            ("stop", None),
            ("ignore", [3]),
            ("start", ("10.0.1.5", "eth1")),
            ("stop", None),
        ]

    def test_a_disabled_receiver_never_joins_the_stream(self, monkeypatch: pytest.MonkeyPatch) -> None:
        started: list[object] = []
        monkeypatch.setattr(PsnViewerReceiver, "start", lambda self, *_args: started.append(self))
        receiver = PsnReceiver(source_ip="10.0.0.5", enabled=False, viewer_stream=True)
        receiver.start()
        assert started == []


def test_marker_set_motion_without_an_operator_clears_the_previous_one() -> None:
    marker = Marker(1, "One", clock=lambda: _NOW_US)
    marker.set_pos(1.0, 0.0, 0.0)
    marker.set_motion((0.0, 0.0, 0.0), (0.0, 0.0), None, operator=(5.0, 5.0, 0.0))
    marker.set_motion((0.0, 0.0, 0.0), (0.0, 0.0), None)
    assert _vec(marker.to_viewer_tracker().trgtpos) == (1.0, 0.0, 0.0)
