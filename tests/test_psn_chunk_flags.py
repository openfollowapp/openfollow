# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The sub-chunk bit of every chunk OpenFollow sends over PSN.

The packets are read the way the PSN spec describes it: a chunk is opened only
when its bit says it holds chunks. ``pypsn``'s own parser ignores the bit, so a
round trip through it cannot see a wrong one.
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from typing import Any

import pypsn
import pytest

from openfollow.packet_chunking import MAX_DATAGRAM_BYTES
from openfollow.psn.chunk_flags import clear_data_chunk_bits
from openfollow.psn.server import PsnServer

pytestmark = pytest.mark.unit

_DATA_PACKET = 0x6755
_INFO_PACKET = 0x6756
_HEADER = 0x0000
_DATA_TRACKER_LIST = 0x0001
_INFO_SYSTEM_NAME = 0x0001
_INFO_TRACKER_LIST = 0x0002
_FIELD_SIZES = {0: 12, 1: 12, 2: 12, 3: 4, 4: 12, 5: 12, 6: 8}


def _read(data: bytes) -> dict[int, Any]:
    """Chunk id to its bytes, or to its own chunks when the bit is set."""
    chunks: dict[int, Any] = {}
    offset = 0
    while offset < len(data):
        chunk_id, field = struct.unpack_from("<HH", data, offset)
        start = offset + 4
        offset = start + (field & 0x7FFF)
        assert offset <= len(data), "a chunk runs past the one that holds it"
        body = data[start:offset]
        chunks[chunk_id] = _read(body) if field >> 15 else body
    return chunks


def _psn(server: PsnServer) -> PsnServer:
    return server


def _viewer(server: PsnServer) -> PsnServer:
    assert server.viewer is not None
    return server.viewer


def _sent(server: PsnServer, send: Callable[[PsnServer], None]) -> list[bytes]:
    datagrams: list[bytes] = []
    server._send = lambda data, stop_event=None: datagrams.append(data)  # type: ignore[method-assign]
    send(server)
    return datagrams


def _server(names: dict[int, str]) -> PsnServer:
    server = PsnServer(system_name="Stage Left", mcast_ip=None, viewer_stream=True)
    for marker_id, name in names.items():
        server.add_marker(marker_id, name).set_pos(float(marker_id), 2.0, 3.0)
    return server


@pytest.mark.parametrize("stream", [_psn, _viewer])
class TestSentPackets:
    def test_a_data_packet_opens_down_to_the_tracker_fields(self, stream: Callable[[PsnServer], PsnServer]) -> None:
        (datagram,) = _sent(stream(_server({1: "Lead", 7: "Bass"})), PsnServer._send_data_packet)

        packet = _read(datagram)[_DATA_PACKET]

        assert len(packet[_HEADER]) == 12
        trackers = packet[_DATA_TRACKER_LIST]
        assert set(trackers) == {1, 7}
        for marker_id, fields in trackers.items():
            assert {field: len(body) for field, body in fields.items()} == _FIELD_SIZES
            assert struct.unpack("<fff", fields[0]) == (float(marker_id), 2.0, 3.0)

    @pytest.mark.parametrize("name", ["Lead", "", "Sängerin", "A" * 64])
    def test_an_info_packet_carries_its_names_as_data(
        self, stream: Callable[[PsnServer], PsnServer], name: str
    ) -> None:
        (datagram,) = _sent(stream(_server({1: name, 7: "Bass"})), PsnServer._send_info_packet)

        packet = _read(datagram)[_INFO_PACKET]

        assert len(packet[_HEADER]) == 12
        assert packet[_INFO_SYSTEM_NAME].startswith(b"Stage Left")
        assert packet[_INFO_TRACKER_LIST] == {1: {0: name.encode()}, 7: {0: b"Bass"}}

    @pytest.mark.parametrize(
        ("send", "packet_id", "list_id"),
        [
            (PsnServer._send_data_packet, _DATA_PACKET, _DATA_TRACKER_LIST),
            (PsnServer._send_info_packet, _INFO_PACKET, _INFO_TRACKER_LIST),
        ],
    )
    def test_every_packet_of_a_split_frame_is_readable(
        self,
        stream: Callable[[PsnServer], PsnServer],
        send: Callable[[PsnServer], None],
        packet_id: int,
        list_id: int,
    ) -> None:
        names = {marker_id: f"Marker {marker_id} " + "x" * 40 for marker_id in range(1, 41)}

        datagrams = _sent(stream(_server(names)), send)

        assert len(datagrams) > 1
        assert all(len(datagram) <= MAX_DATAGRAM_BYTES for datagram in datagrams)
        read = [tracker for datagram in datagrams for tracker in _read(datagram)[packet_id][list_id]]
        assert read == list(names)


class TestClearDataChunkBits:
    # IDs that equal a list id or carry the high bit are ordinary tracker ids.
    _IDS = (0, 1, 2, 0x8001, 65535)

    def _packets(self) -> list[bytes]:
        info = pypsn.PsnInfo(timestamp=1, version_high=2, version_low=0, frame_id=1, packet_count=1)
        vec = pypsn.PsnVector3(1.0, 2.0, 3.0)
        trackers = [
            pypsn.PsnTracker(tracker_id=i, pos=vec, speed=vec, ori=vec, accel=vec, trgtpos=vec, status=1.0, timestamp=1)
            for i in self._IDS
        ]
        names = [pypsn.PsnTrackerInfo(tracker_id=i, tracker_name=f"T{i}") for i in self._IDS]
        return [
            pypsn.prepare_psn_data_packet_bytes(pypsn.PsnDataPacket(info=info, trackers=trackers)),
            pypsn.prepare_psn_info_packet_bytes(pypsn.PsnInfoPacket(info=info, name="S", trackers=names)),
        ]

    def test_the_packet_carries_the_same_values(self) -> None:
        """pypsn ignores the bit, so it reads the same content before and after."""
        data, info = self._packets()
        before, after = pypsn.parse_psn_packet(data), pypsn.parse_psn_packet(clear_data_chunk_bits(data))
        assert [vars(t.pos) for t in after.trackers] == [vars(t.pos) for t in before.trackers]
        assert _read(clear_data_chunk_bits(data))[_DATA_PACKET][_DATA_TRACKER_LIST].keys() == set(self._IDS)
        names = _read(clear_data_chunk_bits(info))[_INFO_PACKET][_INFO_TRACKER_LIST]
        assert names == {i: {0: f"T{i}".encode()} for i in self._IDS}

    def test_a_correct_packet_is_unchanged(self) -> None:
        for packet in self._packets():
            correct = clear_data_chunk_bits(packet)
            assert clear_data_chunk_bits(correct) == correct
