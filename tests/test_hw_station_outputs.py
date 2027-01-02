# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""How the station checks read PSN, OTP, RTTrPM and OSC, and what they object to.

That a reader is right is shown with ``_outside_packets`` and by a second set of readers in
``test_hw_station_second_readers.py``. The other packets come from OpenFollow's encoders, for OSC ``pythonosc``, or are
put together here by the protocol description, PSN ones always, since ``pypsn`` marks every chunk as one that holds
chunks.
"""

from __future__ import annotations

import contextlib
import importlib
import itertools
import socket
import struct
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pythonosc.osc_message_builder import OscMessageBuilder

from openfollow.axes import AxisMap
from openfollow.otp.requests import Request, read_request
from openfollow.otp.server import (
    encode_otp_module_advertisement_packet,
    encode_otp_name_advertisement_packet,
    encode_otp_system_advertisement_packet,
    encode_otp_transform_packet,
)
from openfollow.psn.marker import Marker
from openfollow.rttrpm.server import encode_rttrpm_packet
from tests._outside_packets import PACKETS

_TEST_PI = Path(__file__).resolve().parents[1] / "scripts" / "hw_validation" / "test_pi"
# The second is longer than an OTP name can be, which ends inside its "ø".
_NAMES = {1: "Søren", 2: "Followspot stage right, front tøss"}
_CID = bytes(range(16))


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    names = ("registry", "runner", "station", "receivers", "senders", "moves", "checks.outputs")
    return SimpleNamespace(
        **{name.rpartition(".")[2]: importlib.import_module(f"station_check.{name}") for name in names}
    )


# --------------------------------------------------------------------------- #
# Packets
# --------------------------------------------------------------------------- #


def _chunk(number: int, body: bytes, holds_chunks: bool = False) -> bytes:
    return struct.pack("<HH", number, len(body) | holds_chunks << 15) + body


def _psn_header(frame: int, version: int = 2, sent: int = 12345, parts: int = 1) -> bytes:
    return _chunk(0, struct.pack("<QBBBB", sent, version, 2, frame, parts))


def _psn(
    frame: int,
    places: dict[int, Any],
    speeds: dict[int, Any],
    status: float = 1.0,
    *,
    times: tuple[int, int | None] = (12345, 99),
    parts: int = 1,
) -> bytes:
    sent, measured = times
    trackers = b"".join(
        _chunk(
            number,
            _chunk(0, struct.pack("<3f", *place))
            + _chunk(1, struct.pack("<3f", *speeds[number]))
            + _chunk(3, struct.pack("<f", status))
            + (b"" if measured is None else _chunk(6, struct.pack("<Q", measured))),
            True,
        )
        for number, place in places.items()
    )
    return _chunk(0x6755, _psn_header(frame, sent=sent, parts=parts) + _chunk(1, trackers, True), True)


def _psn_info(
    frame: int, names: dict[int, str], sender: str = "A station", *, sent: int = 12345, parts: int = 1
) -> bytes:
    trackers = b"".join(_chunk(number, _chunk(0, name.encode()), True) for number, name in names.items())
    return _chunk(
        0x6756,
        _psn_header(frame, sent=sent, parts=parts) + _chunk(1, sender.encode()) + _chunk(2, trackers, True),
        True,
    )


def _markers(places: dict[int, Any], names: dict[int, str]) -> list[Marker]:
    markers = [Marker(number, names[number]) for number in places]
    for marker in markers:
        marker.set_pos(*places[marker.marker_id])
    return markers


def _otp(
    folio: int, places: dict[int, Any], names: dict[int, str] = _NAMES, system: int = 200, **changed: Any
) -> bytes:
    usual = {"component_name": "A", "timestamp_us": 5, "priority": 9}
    markers = _markers(places, names)
    return encode_otp_transform_packet(
        cid=_CID, folio=folio, system_number=system, markers=markers, **(usual | changed)
    )


def _otp_names(folio: int, names: dict[int, str], system: int = 200, group: int = 1) -> bytes:
    markers = [Marker(number, name) for number, name in names.items()]
    return encode_otp_name_advertisement_packet(
        cid=_CID, component_name="A", folio=folio, system_number=system, markers=markers, group=group
    )


def _rttrpm(number: int, places: dict[int, Any], names: dict[int, str] = _NAMES, context: int = 0) -> bytes:
    markers = [SimpleNamespace(name=names[n], pos=p) for n, p in places.items()]
    return encode_rttrpm_packet(number, markers, context)  # type: ignore[arg-type]


def _osc(marker: int, place: Any) -> bytes:
    message = OscMessageBuilder(f"/station-check/{marker}")
    for value in place:
        message.add_arg(value, "f")
    data: bytes = message.build().dgram
    return data


_OSC = PACKETS["osc marker 1"].data
_PLACES = {1: (-4.123, 5.75, 2.5), 2: (0.0, -0.001, 0.0)}
_SPEEDS = {1: (2.0, 0.0, -0.5), 2: (0.0, 0.0, 0.0)}


@pytest.mark.unit
@pytest.mark.parametrize("label", PACKETS)
def test_a_packet_from_elsewhere_is_read_as_it_was_meant(tool: SimpleNamespace, label: str) -> None:
    output, data, holds = PACKETS[label]
    frame = vars(tool.receivers.READERS[output](data))
    wanted = {**vars(tool.receivers.Frame("")), **holds}
    for what in ("places", "speeds"):
        found, meant = frame.pop(what), wanted.pop(what)
        assert found.keys() == meant.keys()
        for key, value in found.items():
            assert value == pytest.approx(meant[key], abs=1e-6)
    assert frame == wanted


@pytest.mark.unit
def test_a_psn_packet_that_grew_is_read_as_far_as_it_is_known(tool: SimpleNamespace) -> None:
    """The protocol lets a structure grow at its end, and wants unknown chunks ignored whatever they hold."""
    header = _chunk(0, struct.pack("<QBBBB", 12345, 2, 2, 7, 1) + b"\xff" * 4)  # as psn-cpp sends it on 64 bit
    unknown = _chunk(99, _chunk(0, bytes(4)), True) + _chunk(98, b"?")
    place = _chunk(0, struct.pack("<3f", 1.0, 2.0, 3.0) + bytes(4))
    data = _chunk(0x6755, header + unknown + _chunk(1, _chunk(4, place + unknown, True), True), True)
    frame = tool.receivers.read_psn(data)
    assert (frame.sequence, frame.places) == (7, {4: (1.0, 2.0, 3.0)})
    info = _chunk(0x6756, header + _chunk(2, _chunk(4, _chunk(0, b"Spot") + unknown, True), True), True)
    assert tool.receivers.read_psn(info).names == {4: "Spot"}


def _rttrpm_module(kind: int, body: bytes) -> bytes:
    return struct.pack("!BH", kind, 3 + len(body)) + body


def _rttrpm_packet(*modules: bytes) -> bytes:
    body = b"".join(modules)
    return struct.pack("!HHHIBHIB", 0x4154, 0x4334, 2, 5, 0, 18 + len(body), 0, len(modules)) + body


@pytest.mark.unit
def test_rttrpm_modules_of_another_type_do_not_hide_the_position(tool: SimpleNamespace) -> None:
    """The protocol has a second kind of trackable, with a timestamp, and wants unknown types ignored everywhere."""
    place = _rttrpm_module(2, struct.pack("!H3d", 0, 1.0, 2.0, 3.0))
    unknown = _rttrpm_module(0x99, b"?")
    timed = _rttrpm_module(0x51, b"\x04Spot" + struct.pack("!IB", 77, 2) + unknown + place)
    assert tool.receivers.read_rttrpm(_rttrpm_packet(unknown, timed, unknown)).places == {"Spot": (1.0, 2.0, 3.0)}


def _otp_pdu(vector: int, body: bytes) -> bytes:
    return struct.pack("!HH", vector, len(body)) + body


def _otp_message(vector: int, body: bytes) -> bytes:
    layer = bytes(2) + _CID + bytes(4 + 4 + 5 + 32) + body
    return b"OTP-E1.59\0\0\0" + _otp_pdu(vector, layer)


def _otp_layer(system: int, points: bytes) -> bytes:
    return _otp_message(1, _otp_pdu(1, bytes([system]) + bytes(13) + points))


def _otp_point(modules: bytes) -> bytes:
    return _otp_pdu(1, struct.pack("!BHI", 100, 1, 7) + bytes(13) + modules)


def _otp_module(kind: int, size: int) -> bytes:
    return _otp_pdu(0, struct.pack("!H", kind) + bytes(size))


_OTP_ANSWER = b"\x80" + bytes(4)


def _otp_list(kind: int, body: bytes) -> bytes:
    return _otp_message(2, _otp_pdu(kind, bytes(4) + _otp_pdu(1, body)))


def _otp_named(point: int) -> bytes:
    return struct.pack("!BHI32s", 1, 1, point, b"A")


@pytest.mark.unit
def test_what_an_otp_receiver_has_to_ignore_is_no_error(tool: SimpleNamespace) -> None:
    """Options and reserved fields are for later versions; modules may be anybody's; a request carries no list."""
    data = bytearray(_otp(1, _PLACES))
    for at in (16, 42, 43, 92, 93, 116, 117):
        data[at] |= 0x7F
    frame = tool.receivers.read_otp(bytes(data))
    assert (frame.systems, frame.places.keys()) == ({200}, {1, 2})
    strange = _otp_pdu(0x1234, struct.pack("!H", 1) + b"?") + _otp_module(9, 3)
    place = _otp_pdu(0, struct.pack("!HB3i", 1, 0x80, 1000, 2000, 3000))
    assert tool.receivers.read_otp(_otp_layer(1, _otp_point(strange + place))).places == {7: (1.0, 2.0, 3.0)}
    for kind in (2, 3):
        request = tool.receivers.read_otp(_otp_list(kind, bytes(5) + b"?"))
        assert (request.names, request.systems) == ({}, set())


@pytest.mark.unit
def test_the_highest_priority_of_an_otp_point_counts(tool: SimpleNamespace) -> None:
    def point(priority: int, x: int) -> bytes:
        place = _otp_pdu(0, struct.pack("!HB3i", 1, 0x80, x, 0, 0))
        return _put(_otp_point(place), 4, bytes([priority]))

    for points in ((point(200, 1000), point(50, 9000)), (point(50, 9000), point(200, 1000))):
        frame = tool.receivers.read_otp(_otp_layer(1, b"".join(points)))
        assert (frame.places, frame.priorities) == ({7: (1.0, 0.0, 0.0)}, {7: 200})


@pytest.mark.unit
def test_what_is_just_within_a_limit_is_read(tool: SimpleNamespace) -> None:
    info = _chunk(0x6756, _psn_header(1) + _chunk(1, b"A" * 1476), True)
    last = _put(_otp(1, _PLACES), 102, struct.pack("!HI", 60_000, 4_000_000_000))
    longest = _otp_layer(200, _otp_point(_otp_module(9, 1345)))
    shortest = _otp_layer(1, _put(_otp_point(_otp_module(9, 1)), 4, b"\xc8"))
    assert (len(info), len(longest), len(shortest)) == (1500, 1472, 128)
    assert tool.receivers.read_psn(info).sequence == 1
    assert 4_000_000_000 in tool.receivers.read_otp(last).places
    assert [tool.receivers.read_otp(data).systems for data in (longest, shortest)] == [{200}, {1}]


# What pypsn sends for a position.
_PSN_POSITION_MARKED_AS_CHUNKS = _chunk(
    0x6755, _psn_header(1) + _chunk(1, _chunk(4, _chunk(0, bytes(12), True), True), True), True
)

# The flag counts on a value that is not read, too.
_PSN_TIME_MARKED_AS_CHUNKS = _chunk(
    0x6755, _psn_header(1) + _chunk(1, _chunk(4, _chunk(6, bytes(8), True), True), True), True
)


def _psn_value(number: int, size: int) -> bytes:
    return _chunk(0x6755, _psn_header(1) + _chunk(1, _chunk(4, _chunk(number, bytes(size)), True), True), True)


def _put(data: bytes, at: int, part: bytes) -> bytes:
    return data[:at] + part + data[at + len(part) :]


def _flip(data: bytes, at: int) -> bytes:
    return _put(data, at, bytes([data[at] ^ 0xFF]))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("output", "data", "reason"),
    [
        ("psn", _PSN_POSITION_MARKED_AS_CHUNKS, "value 0"),
        ("psn", _chunk(0x6755, _chunk(0, bytes(12), True), True), "the header"),
        ("psn", _chunk(0x6755, _chunk(0, bytes(11)), True), "bytes expected"),
        ("psn", _PSN_TIME_MARKED_AS_CHUNKS, "value 6"),
        *(("psn", _psn_value(value, size - 1), "expected") for value, size in enumerate((12, 12, 12, 4, 12, 12, 8))),
        ("psn", _chunk(0x6756, _psn_header(1) + _chunk(1, _chunk(0, b""), True), True), "the system name"),
        ("psn", _chunk(0x6756, _psn_header(1) + _chunk(1, b"\xff"), True), "UTF-8"),
        ("psn", _chunk(0x6756, _psn_header(1) + _chunk(1, b"A" * 1477), True), "1501 bytes"),
        ("psn", _chunk(0x6755, _psn_header(1) + _chunk(1, b"")), "the packet"),
        ("psn", _chunk(0x6755, _chunk(1, b"", True), True), "no header"),
        ("psn", _chunk(0x6755, _psn_header(1, version=1), True), "version 1"),
        ("psn", _chunk(0x503C, b"", True), "not one data or info packet"),
        ("psn", b"", "not one data or info packet"),
        ("psn", _psn(1, _PLACES, _SPEEDS)[:-1], "bytes expected"),
        ("psn", _psn(1, _PLACES, _SPEEDS) + b"\0", "bytes expected"),
        ("psn", _chunk(0x6756, _psn_header(1) + _chunk(2, _chunk(1, _chunk(0, b"\xff"), True), True), True), "UTF-8"),
        ("otp", _flip(_otp(1, _PLACES), 0), "identifier"),
        ("otp", _flip(_otp(1, _PLACES), 13), "message type"),
        ("otp", _flip(_otp(1, _PLACES), 17), "footer"),
        ("otp", _put(_otp(1, _PLACES), 18, bytes(16)), "component id"),
        ("otp", _put(_otp(1, _PLACES), 38, b"\0\1\0\0"), "page 1, not 0 to 0"),
        ("otp", _put(_otp(1, _PLACES), 78, b"x"), "not filled up"),
        ("otp", _put(_otp(1, _PLACES), 83, b"\0"), "system 0"),
        ("otp", _put(_otp(1, _PLACES), 83, b"\xc9"), "system 201"),
        ("otp", _put(_otp(1, _PLACES), 101, b"\xc9"), "priority 201"),
        ("otp", _put(_otp(1, _PLACES), 102, b"\0\0"), "group 0"),
        ("otp", _put(_otp(1, _PLACES), 102, b"\xea\x61"), "group 60001"),
        ("otp", _put(_otp(1, _PLACES), 104, bytes(4)), "point 0"),
        ("otp", _put(_otp(1, _PLACES), 104, struct.pack("!I", 4_000_000_001)), "point 4000000001"),
        ("otp", _otp_layer(1, _otp_point(_otp_module(1, 13)) * 2), "point 7 of group 1 comes twice"),
        ("otp", _otp_layer(1, _otp_point(_otp_module(9, 1) * 2)), "module 9 of point 7 comes twice"),
        *(
            ("otp", _otp_layer(1, _otp_point(_otp_module(kind, size + 1))), f"module {kind} has {size + 1} bytes")
            for kind, size in enumerate((13, 24, 12, 24, 12, 7), 1)
        ),
        ("otp", _otp_layer(1, _otp_point(_otp_module(9, 1346))), "1473 bytes"),
        ("otp", _otp_layer(1, b""), "97 bytes, less than"),
        ("otp", _otp_layer(1, _otp_point(_otp_module(9, 0))), "127 bytes, less than"),
        ("otp", _otp_message(1, _otp_pdu(1, b"\1" + bytes(13) + _otp_point(_otp_module(9, 9))) + b"?"), "1 bytes too"),
        ("otp", _flip(PACKETS["otp modules"].data, 88), "advertised list"),
        ("otp", _flip(PACKETS["otp systems"].data, 88), "advertised list"),
        ("otp", _otp_list(1, bytes(4)), "the list of modules is empty"),
        ("otp", _otp_list(1, bytes(4) + bytes.fromhex("00000003 00000001")), "modules is empty, not sorted"),
        ("otp", _otp_list(1, bytes(4) + bytes.fromhex("00000001 0000")), "expected"),
        ("otp", _otp_list(2, _OTP_ANSWER), "the list of points is empty"),
        ("otp", _otp_list(2, _OTP_ANSWER + _otp_named(2) + _otp_named(1)), "the list of points is empty, not sorted"),
        ("otp", _otp_list(2, _OTP_ANSWER + _otp_named(1) * 2), "names one twice"),
        ("otp", _otp_list(2, _OTP_ANSWER + _otp_named(0)), "point 0"),
        ("otp", _otp_list(2, _OTP_ANSWER + _otp_named(1)[:-1] + b"x"), "not filled up"),
        ("otp", _otp_list(3, _OTP_ANSWER), "the list of systems is empty"),
        ("otp", _otp_list(3, _OTP_ANSWER + b"\2\1"), "the list of systems is empty, not sorted"),
        ("otp", _otp_list(3, _OTP_ANSWER + b"\0"), "system 0"),
        ("otp", _otp(1, _PLACES) + b"\0", "1 bytes too many"),
        ("otp", _otp(1, _PLACES)[:-1], "bytes expected"),
        ("otp", _flip(_otp(1, _PLACES), 80), "transform layer"),
        ("otp", _flip(_otp_names(1, _NAMES), 80), "advertisement"),
        ("rttrpm", _flip(_rttrpm(1, _PLACES), 0), "integer signature"),
        ("rttrpm", _flip(_rttrpm(1, _PLACES), 12), "packet size"),
        ("rttrpm", _rttrpm(1, _PLACES)[:-1], "packet size"),
        ("rttrpm", _rttrpm(1, _PLACES)[:20] + b"\x02" + _rttrpm(1, _PLACES)[21:], "bytes expected"),
        *(
            ("rttrpm", _rttrpm_packet(_rttrpm_module(1, b"\1A\1" + _rttrpm_module(kind, bytes(9)))), f"not {size}")
            for kind, size in ((0x02, 26), (0x03, 34), (0x04, 28), (0x06, 27), (0x20, 48), (0x21, 49))
        ),
        ("osc", _OSC.replace(b"station", b"another"), "address"),
        ("osc", _OSC.replace(b"/1", b"/A"), "address"),
        ("osc", _OSC.replace(b"/1", b"/" + b"1" * 5001), "address"),
        ("osc", _OSC.replace(b"/1\0", "/\u0663".encode()), "address"),
        ("osc", _OSC.replace(b",fff", b",ffi"), "type tags ,ffi"),
        ("osc", _OSC[:-1], "bytes expected"),
        ("osc", _OSC + b"\0\0\0\0", "4 bytes too many"),
        ("osc", b"/station-check/1", "without an end"),
        ("osc", b"/station-check/1\0x\0\0", "filled up"),
    ],
)  # fmt: skip
def test_a_packet_a_strict_receiver_could_not_read_is_refused(
    tool: SimpleNamespace, output: str, data: bytes, reason: str
) -> None:
    with pytest.raises(tool.receivers.Unreadable, match=reason):
        tool.receivers.READERS[output](data)


# --------------------------------------------------------------------------- #
# Receiving
# --------------------------------------------------------------------------- #


class _GroupSocket:
    """A socket that writes down the groups it is to join, which this machine may not be able to."""

    def __init__(self, receiver: socket.socket, port: int, joined: list[tuple[int, bytes]]) -> None:
        self._receiver, self._port, self._joined = receiver, port, joined
        self.fileno, self.recvfrom, self.close = receiver.fileno, receiver.recvfrom, receiver.close

    def setsockopt(self, _level: int, _option: int, member: bytes) -> None:
        if member.startswith(socket.inet_aton("236.0.0.1")):
            raise OSError("no such device")
        self._joined.append((self._port, member))


@pytest.mark.integration
def test_only_what_the_station_sends_during_a_recording_is_kept(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    receivers = tool.receivers.Receivers()
    joined: list[tuple[int, bytes]] = []

    def group_socket(_address: str, port: int) -> Any:
        opened.append(open_(_address, 0))
        return _GroupSocket(opened[-1], port, joined)

    open_ = receivers._open
    monkeypatch.setattr(receivers, "_open", group_socket)
    opened: list[socket.socket] = []
    try:
        with pytest.raises(OSError, match="no such device"):
            receivers.listen("192.0.2.1", "127.0.0.1", "236.0.0.1", 200)
        assert [receiver.fileno() for receiver in opened] == [-1, -1]
        for _ in range(2):  # the settings are loaded several times in a run
            receivers.listen("192.0.2.1", "127.0.0.1", "236.10.10.10", 200)
        here = socket.inet_aton("192.0.2.1")
        groups = [(56565, "236.10.10.10"), (5568, "239.159.1.200"), (5568, "239.159.2.1")]
        assert joined == [(port, socket.inet_aton(group) + here) for port, group in groups]

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:

            def send(data: bytes, output: str = "osc") -> None:
                sender.sendto(data, ("127.0.0.1", receivers.port(output)))
                time.sleep(0.1)

            send(_osc(1, (9.0, 9.0, 9.0)))
            with receivers.record() as recording:
                send(_osc(2, (1.0, 2.0, 3.0)))
                send(_rttrpm(5, _PLACES), "rttrpm")
                receivers._station = "192.0.2.7"
                send(_osc(1, (8.0, 8.0, 8.0)))
                receivers._station = "127.0.0.1"
            send(_osc(1, (7.0, 7.0, 7.0)))
        assert [frame.places for frame in recording.frames("osc")] == [{2: (1.0, 2.0, 3.0)}]
        assert [frame.sequence for frame in recording.frames("rttrpm")] == [5]
        assert 0 <= recording.frames("osc")[0].at < 60
    finally:
        receivers.close()


# --------------------------------------------------------------------------- #
# The checks against a simulated station, in simulated time
# --------------------------------------------------------------------------- #


_STATION = "Prüfstand am Bühnenrand link ü"  # 32 octets end within the last letter


class _Wire:
    """The station with its four outputs, and what receives them. ``fault`` is what it does wrong."""

    def __init__(self, tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str = "") -> None:
        self.tool, self.fault, self.now = tool, fault, 0.0
        self.places: dict[int, tuple[float, ...]] = {1: (0.0, 0.0, 1.6), 2: (0.0, 0.0, 1.6)}
        self.speed = (0.0, 0.0, 0.0)
        self.axes = dict.fromkeys(("psn", "otp", "rttrpm"), AxisMap())
        self.on = dict.fromkeys(("psn", "otp", "rttrpm", "osc"), True)
        self.recording: Any = None
        self.counters = dict.fromkeys(self.on, 0)
        self.due = dict.fromkeys(self.on, 0.0)
        self.names_due = {"psn": 0.0, "otp": 0.0}
        self.advertised = 0
        self.marks = {"priority": 100, "context": 0}
        monkeypatch.setattr(tool.outputs, "time", SimpleNamespace(sleep=self.sleep))
        monkeypatch.setattr(tool.outputs, "push", self.push)
        monkeypatch.setattr(tool.outputs, "ask", self.ask)
        self.context = tool.runner.Context(self, {1: None}, tool.runner.Rig(receivers=self))

    # -- the station

    def place(self, places: dict[int, Any]) -> None:
        self.places |= places

    def marker_names(self) -> dict[int, str]:
        return {**_NAMES, 7: _NAMES[1], **({2: _NAMES[1]} if self.fault == "same names" else {})}

    def post(self, path: str, body: dict[str, Any]) -> None:
        output = {"psn": "psn", "otp_output": "otp", "rttrpm_output": "rttrpm"}[path.rpartition("/")[2]]
        if "enabled" in body:
            self.on[output] = body["enabled"] or self.fault == "stays on"
            if self.fault == "stays off":
                self.on[output] = False
            return
        if body.keys() <= self.marks.keys():
            self.marks |= {} if self.fault == "mark ignored" else body
            return
        prefix = "psn_axes_" if output == "psn" else "axes_"
        changed = [AxisMap.from_settings(*(body[prefix + n] for n in ("up", "swap_xy", "flip_x", "flip_y", "flip_z")))]
        if self.fault == "axes ignored":
            changed = [AxisMap()]
        for name in self.axes if self.fault == "axes everywhere" else (output,):
            self.axes[name] = changed[0]

    def get(self, path: str) -> dict[str, Any]:
        assert path == "/api/config/psn"
        return {"psn_system_name": _STATION}

    def call(self, name: str) -> dict[str, Any]:
        assert name == "network"
        elsewhere = self.fault == "on another network"
        return {"test_pi": "192.0.2.5", "station": "192.0.2.10", "elsewhere": elsewhere}

    def ask(
        self, here: str, group: str, port: int, questions: list[bytes], seconds: float
    ) -> list[tuple[float, bytes, str]]:
        """What the station answers, and what another OTP sender there does."""
        assert (here, group, port) == ("192.0.2.5", "239.159.2.1", 5568)
        answers = []
        for question in questions:
            wanted = read_request(question)
            if wanted is None and self.fault != "answers an answer" or self.fault == "no answers":
                continue
            markers = [Marker(number, name) for number, name in _NAMES.items()]
            if self.fault == "wrong name":
                markers[1] = Marker(2, "Wrong")
            about: dict[str, Any] = {
                "cid": _CID,
                "component_name": "Another" if self.fault == "another sender" else _STATION,
                "folio": 1,
                "system_number": 7 if self.fault == "another system" else 200,
            }
            group_number = 3 if self.fault == "other points" else 1
            if wanted is Request.NAMES:
                data = encode_otp_name_advertisement_packet(**about, markers=markers, group=group_number)
            else:
                data = encode_otp_system_advertisement_packet(**about)
            if self.fault == "only names" and wanted is Request.SYSTEMS:
                continue
            if self.fault == "unreadable":
                data = data[:-1]
            if self.fault == "not marked":
                data = _put(data, 91, b"\0")
            after = 5.2 if self.fault == "late answers" else 1.5
            answers += [(after, data, "192.0.2.10")] * (2 if self.fault == "answers twice" else 1)
            answers.append((0.5, b"of another sender", "192.0.2.77"))
        assert seconds > 5.2
        return answers

    def submit(self, path: str, **form: str) -> None:
        assert path == "/section/osc_binding/station-check"
        self.on["osc"] = (form == {"enabled": "on"} or self.fault == "stays on") and self.fault != "stays off"

    def push(self, _ctx: Any, _pico: Any, command: str) -> None:
        _, axis, value = command.split()
        index, way = {"x": (0, 1), "y": (1, -1), "z": (2, -1)}[axis]
        self.speed = tuple(2.0 * way * int(value) / 1000 if n == index else 0.0 for n in range(3))  # type: ignore[assignment]
        if self.fault == "does not move":
            self.speed = (0.0, 0.0, 0.0)
        if self.fault == "jumps":
            self.sleep(0.1)
            self.places[1] = tuple(p + s * 0.8 for p, s in zip(self.places[1], self.speed, strict=True))
            self.speed = (0.0, 0.0, 0.0)
        self.sleep(0.8)
        self.speed = (0.0, 0.0, 0.0)
        self.sleep(0.3)

    # -- the wire

    def sleep(self, seconds: float) -> None:
        for _ in range(round(seconds * 1000)):
            self.now += 0.001
            if self.fault == "still advertises" and not self.on["otp"] and self.now >= self.due["otp"]:
                self.due["otp"] = self.now + 10
                self._arrive("otp", _otp_names(1, _NAMES))
            self.places[1] = tuple(p + s * 0.001 for p, s in zip(self.places[1], self.speed, strict=True))
            for output, on in self.on.items():
                rate = (30 if output == "osc" else 60) * (0.8 if self.fault == "slow" else 1)
                if on and self.now >= self.due[output]:
                    self.due[output] = self.now + 1 / rate
                    paused = self.fault == "pause" and 5.0 < self.now < 5.2
                    if not paused:
                        self._send(output)

    def _send(self, output: str) -> None:
        self.counters[output] += 1
        count = self.counters[output]
        if self.fault == "loses packets" and count % 50 == 0:
            return
        places = dict(self.places)
        if self.fault == "a centimetre off":
            places[2] = (places[2][0], places[2][1], places[2][2] + 0.01)
        if self.fault == "lacks marker 2":
            del places[2]
        if self.fault == "marker 2 as 3":
            places[3] = places.pop(2)
        if output != "osc":
            places = {number: self.axes[output].to_wire(place) for number, place in places.items()}  # type: ignore[arg-type]
        names = {**_NAMES, 3: "Another", **({2: "Wrong"} if self.fault == "wrong name" else {})}
        if output == "osc":
            for number, place in places.items():
                self._arrive(output, _osc(number, place))
        elif output == "rttrpm":
            data = _rttrpm(count, places, names, self.marks["context"])
            at = data.index(b"\x02\x00\x1d") + 3  # the latency of the first marker
            self._arrive(output, _put(data, at, b"\x00\x33") if self.fault == "late places" else data)
        elif output == "otp":
            self._send_otp(count, places, names)
        else:
            shown = {"no speed": (0.0, 0.0, 0.0), "half the speed": tuple(s / 2 for s in self.speed)}
            speed = (2.0, 0.0, 0.0) if self.fault == "never at rest" else shown.get(self.fault, self.speed)
            other = (0.5, 0.0, 0.0) if self.fault == "speed on both" else (0.0, 0.0, 0.0)
            speeds = {1: speed, 2: other, 3: other}
            status = 0.0 if self.fault == "not valid" else 1.0
            parts = 2 if self.fault == "in two parts" else 1
            data = _psn(count % 256, places, speeds, status, times=self._times(count), parts=parts)
            self._arrive(output, data[:-1] if self.fault == "unreadable" else data)
        if output in self.names_due and self.now >= self.names_due[output] and self.fault != "no names":
            self.names_due[output] = self.now + (1 if output == "psn" else 8.5 if self.fault == "too often" else 10)
            shown_names = {number: names[number] for number in (1, 2)}
            sender = "Another" if self.fault == "another sender" else _STATION
            if output == "psn":
                sent = count if self.fault == "names without a time" else self._times(count)[0] - 1
                parts = 7 if self.fault == "names in parts" else 1
                self._arrive(output, _psn_info(count % 256, shown_names, sender, sent=sent, parts=parts))
            else:
                self._advertise(shown_names, sender)

    def _times(self, count: int) -> tuple[int, int | None]:
        """When a packet is sent and when its places were measured, on a clock that began before the recording."""
        sent = round(self.now * 1e6) + 7_003_000
        if self.fault == "clock runs fast":
            sent += round(self.now * 80_000)
        if self.fault == "time stands still":
            sent = 7_003_000
        # A real station needs more time in one frame than in the next, and seldom a lot more.
        usual = 20_000 if count % (6 if self.fault == "often late" else 20) == 0 else 3000 + count % 3 * 3000
        if 50 <= count % 100 < (70 if self.fault == "often old" else 53):  # it stood still for a moment
            usual = 88_000
        ages = {"measured later": -1, "old places": 51_000, "measured anyhow": 3000 + count % 3 * 5000}
        return sent, None if self.fault == "not measured" else sent - ages.get(self.fault, usual)

    def _send_otp(self, count: int, places: dict[int, Any], names: dict[int, str]) -> None:
        sent, measured = self._times(count)
        system = 7 if self.fault == "another system" else 200
        sender = "Another" if self.fault == "another sender" else _STATION
        if self.fault == "marker 1 twice":
            places = {1: places[1], 3: places[1], 2: places[2]}
        data = bytearray(
            _otp(
                count, places, names, system, component_name=sender, timestamp_us=sent, priority=self.marks["priority"]
            )
        )
        for point in range(len(places)):
            at = 97 + 43 * point
            data[at + 11 : at + 19] = struct.pack("!Q", measured or 0)
            if self.fault == "marker 1 twice" and data[at + 7 : at + 11] == b"\0\0\0\3":
                data[at + 5 : at + 11] = struct.pack("!HI", 2, 1)
            if self.fault == "another group":
                data[at + 5 : at + 7] = b"\0\2"
            if self.fault == "another module":
                data[at + 28 : at + 30] = b"\0\x09"
        if self.fault == "seldom full" and count % 200:
            data[92] = 0
        if self.fault == "in two parts":
            data[40:42] = b"\0\1"
        self._arrive("otp", bytes(data))

    def _advertise(self, names: dict[int, str], sender: str) -> None:
        self.advertised += 2 if self.fault == "count jumps" else 0 if self.fault == "count stands" else 1
        system = 7 if self.fault == "another system in the names" else 200
        called = "" if self.fault == "unsigned list" else sender
        about = {"cid": _CID, "component_name": called, "folio": self.advertised}
        if self.fault != "no modules":
            data = encode_otp_module_advertisement_packet(**about)  # type: ignore[arg-type]
            self._arrive("otp", _put(data, 97, b"\0\2") if self.fault == "other modules" else data)
        counts = {"another receiver asks": self.advertised * 3, "count of the lists falls": 9 - self.advertised}
        about["folio"] = counts.get(self.fault, self.advertised)
        group = 3 if self.fault == "other points" else 1
        markers = [Marker(number, name) for number, name in names.items()]
        self._arrive(
            "otp",
            encode_otp_name_advertisement_packet(**about, system_number=system, markers=markers, group=group),  # type: ignore[arg-type]
        )
        self._arrive("otp", encode_otp_system_advertisement_packet(**about, system_number=system))  # type: ignore[arg-type]

    def _arrive(self, output: str, data: bytes) -> None:
        if self.recording is not None:
            self.recording.datagrams.append((self.recording.begun + self.now, output, data))

    @contextlib.contextmanager
    def record(self) -> Iterator[Any]:
        self.recording = recording = self.tool.receivers.Recording()
        recording.datagrams = []
        yield recording
        self.recording = None


_OUTPUTS = ("psn", "otp", "rttrpm", "osc")
_MEASURED = ("psn", "otp")


def _checks(tool: SimpleNamespace) -> dict[str, Any]:
    checks = tool.registry.load_checks()
    return {n: item for n, item in checks.items() if item.area in _OUTPUTS and ".input_" not in n}


@pytest.mark.unit
def test_every_output_check_passes_a_station_that_sends_right(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks = _checks(tool)
    assert len(checks) == 4 + 4 + 3 + 3 + 1 + 2 + 2 + 2
    for item in checks.values():
        wire = _Wire(tool, monkeypatch)
        item.run(wire.context)
        assert (wire.on, wire.axes) == (
            dict.fromkeys(_OUTPUTS, True),
            dict.fromkeys(("psn", "otp", "rttrpm"), AxisMap()),
        )


_FAULTS: tuple[tuple[str, tuple[str, ...], str, str], ...] = (
    ("position", _OUTPUTS, "a centimetre off", "place 1: .* has marker 2 at"),
    ("position", _OUTPUTS, "lacks marker 2", "carries only marker 1"),
    ("position", ("psn", "otp", "osc"), "marker 2 as 3", "carries marker 3"),
    ("position", ("rttrpm",), "wrong name", "a name that neither marker has"),
    ("position", ("psn",), "unreadable", "a packet cannot be read: "),
    ("rate", _OUTPUTS, "slow", "arrives at .* packets/s, not"),
    ("rate", _OUTPUTS, "pause", "paused for 2.. ms"),
    ("rate", ("psn", "otp", "rttrpm"), "loses packets", "packets are missing"),
    ("rate", ("psn", "otp"), "wrong name", "names are not those"),
    ("rate", ("psn", "otp"), "no names", "no names arrived over"),
    ("axes", ("psn", "otp", "rttrpm"), "axes ignored", "with up y_toward_audience: .* has marker 1 at"),
    ("axes", ("psn", "otp", "rttrpm"), "axes everywhere", "with up y_toward_audience: .* has marker 1 at"),
    ("off", ("otp", "rttrpm", "osc"), "stays on", "packets arrived over .* while it was off"),
    ("position", ("otp",), "another system", "OTP speaks of system .7., not 200"),
    ("rate", ("otp",), "another system in the names", "OTP speaks of system .7., not 200"),
    ("off", ("otp",), "still advertises", "packets arrived over OTP while it was off"),
    ("off", ("otp", "rttrpm", "osc"), "stays off", "nothing arrived over"),
    ("speed", ("psn",), "no speed", "x \\+1: PSN carries the speed 0.000"),
    ("speed", ("psn",), "half the speed", "x \\+1: PSN carries the speed 1.000"),
    ("speed", ("psn",), "never at rest", "at rest: PSN carries the speed 2.000"),
    ("speed", ("psn",), "speed on both", "marker 2: PSN carries the speed 0.500"),
    ("speed", ("psn",), "not valid", "marker 1 as not valid"),
    ("speed", ("psn",), "lacks marker 2", "lacks the place or the speed"),
    ("speed", ("psn",), "does not move", "marker 1 moved 0.00 m"),
    ("rate", ("psn", "otp"), "in two parts", "packets for two markers, which come in one"),
    ("rate", ("psn", "otp"), "another sender", "does not carry the name of the station"),
    ("rate", ("psn",), "names in parts", "speaks of .7. packets for two markers"),
    ("rate", ("otp",), "unsigned list", "does not carry the name of the station"),
    ("rate", ("otp",), "seldom full", "no full point set for 3.4 s"),
    ("rate", ("rttrpm",), "late places", "a place is 51 ms old"),
    ("times", _MEASURED, "time stands still", "the time in .* does not rise"),
    ("times", ("psn",), "not measured", "does not say where a marker is and when"),
    ("times", ("psn",), "names without a time", "the clock of PSN and that of the test Pi differ by"),
    ("times", _MEASURED, "lacks marker 2", "does not say where a marker is and when"),
    ("times", _MEASURED, "measured later", "was sent before a marker was where it is"),
    ("times", _MEASURED, "old places", "has places up to 51 ms old, 1.. times"),
    ("times", _MEASURED, "often old", "has places up to 88 ms old, .. times"),
    ("times", _MEASURED, "clock runs fast", "and that of the test Pi differ by 0.1"),
    ("times", _MEASURED, "measured anyhow", "has marker 1 up to 10 mm from where it was"),
    ("times", _MEASURED, "often late", "has marker 1 up to 2. mm from where it was at that time, [45] times"),
    ("times", _MEASURED, "does not move", "marker 1 moved 0.00 m"),
    ("times", _MEASURED, "jumps", "has marker 1 in 0 places while it moves"),
    ("priority", ("otp",), "mark ignored", "carries the priority .100., not 200"),
    ("context", ("rttrpm",), "mark ignored", "carries the context .0., not 4275878552"),
    ("advertisements", ("otp",), "another group", "has the groups and points ..2, 1., .2, 2.."),
    ("advertisements", ("otp",), "marker 1 twice", "has the groups and points ..1, 1., .1, 2., .2, 1.."),
    ("advertisements", ("otp",), "another module", "carries the modules ..0, 9.."),
    ("advertisements", ("otp",), "no modules", "advertised its modules 0 times"),
    ("advertisements", ("otp",), "other modules", "advertises other modules than it sends"),
    ("advertisements", ("otp",), "other points", "names other points than it sends"),
    ("advertisements", ("otp",), "too often", "advertised its modules again after 8.5 s"),
    ("advertisements", ("otp",), "count jumps", "the count of the modules OTP advertises goes from 2 to 4"),
    ("advertisements", ("otp",), "count stands", "the count of the modules OTP advertises goes from 0 to 0"),
    ("advertisements", ("otp",), "count of the lists falls", "the count of the names OTP advertises goes from 8 to 7"),
    ("answers", ("otp",), "no answers", "answered 0 times to the question for its names"),
    ("answers", ("otp",), "only names", "answered 0 times to the question for its systems"),
    ("answers", ("otp",), "answers twice", "answered 2 times to the question for its names"),
    ("answers", ("otp",), "late answers", "OTP answered after 5.2 s"),
    ("answers", ("otp",), "answers an answer", "answered what is an answer itself"),
    ("answers", ("otp",), "wrong name", "names are not those"),
    ("answers", ("otp",), "another sender", "does not carry the name of the station"),
    ("answers", ("otp",), "another system", "OTP speaks of system .7., not 200"),
    ("answers", ("otp",), "other points", "names other points than it sends"),
    ("answers", ("otp",), "unreadable", "an answer cannot be read: "),
    ("answers", ("otp",), "not marked", "answered 0 times to the question for its names"),
)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "fault", "reason"),
    [(f"{output}.{kind}", fault, reason) for kind, outputs, fault, reason in _FAULTS for output in outputs],
)
def test_an_output_check_finds(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, fault: str, reason: str
) -> None:
    wire = _Wire(tool, monkeypatch, fault)
    with pytest.raises(tool.station.CheckFailed, match=reason):
        _checks(tool)[name].run(wire.context)


@pytest.mark.unit
def test_answers_to_another_receiver_are_no_lost_lists(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    _checks(tool)["otp.advertisements"].run(_Wire(tool, monkeypatch, "another receiver asks").context)


@pytest.mark.unit
def test_the_questions_for_otp_are_those_of_outside_software(tool: SimpleNamespace) -> None:
    assert tuple(PACKETS[f"otp asks for {what}"].data for what in ("systems", "names")) == tool.outputs.ASKS


@pytest.mark.unit
def test_a_station_out_of_reach_of_questions_is_no_fault_of_openfollow(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(tool.station.RigError, match="on another interface"):
        _checks(tool)["otp.answers"].run(_Wire(tool, monkeypatch, "on another network").context)


@pytest.mark.integration
def test_what_comes_back_to_a_question_is_kept_with_its_time_and_sender(tool: SimpleNamespace) -> None:
    def answer(station: socket.socket) -> None:
        for _ in range(2):
            question, asker = station.recvfrom(100)
            station.sendto(b"to " + question, asker)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as station:
        station.bind(("127.0.0.1", 0))
        station.settimeout(5)
        answering = threading.Thread(target=answer, args=(station,))
        answering.start()
        heard = tool.senders.ask("127.0.0.1", "127.0.0.1", station.getsockname()[1], [b"one", b"two"], 0.5)
        answering.join()
    assert [(data, sender) for _, data, sender in heard] == [(b"to one", "127.0.0.1"), (b"to two", "127.0.0.1")]
    assert all(0 <= after <= 0.5 for after, *_ in heard)


@pytest.mark.unit
def test_a_question_that_cannot_be_sent_is_no_fault_of_openfollow(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(*_args: Any) -> None:
        raise OSError("Network is unreachable")

    monkeypatch.setattr(tool.senders, "socket", SimpleNamespace(socket=unreachable, AF_INET=0, SOCK_DGRAM=0))
    with pytest.raises(tool.station.RigError, match="could not ask over the network: Network is unreachable"):
        tool.senders.ask("192.0.2.5", "239.159.2.1", 5568, [b"one"], 1)


@pytest.mark.unit
def test_an_axes_check_expects_each_setting_to_change_something(tool: SimpleNamespace) -> None:
    carried = [case[1] for case in tool.outputs.AXES_CASES] + [(1, 2, 3)]
    assert len(set(carried)) == len(carried)
    for settings, wanted in tool.outputs.AXES_CASES:
        chosen = tool.outputs.AXES | settings
        x, y, z = AxisMap.from_settings(*chosen.values()).to_wire((1.0, 2.0, 3.0))
        assert (x, y, z) == wanted

    def used(name: str) -> set[Any]:
        return {(tool.outputs.AXES | case[0])[name] for case in tool.outputs.AXES_CASES}

    assert all(len(used(name)) > 1 for name in tool.outputs.AXES)
    assert len(set(itertools.chain.from_iterable(tool.outputs.PLACES))) > 10


@pytest.mark.unit
@pytest.mark.parametrize("name", ["rttrpm.position", "psn.rate"])
def test_markers_with_one_name_are_no_fault_of_openfollow(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    with pytest.raises(tool.station.RigError, match="the same name"):
        _checks(tool)[name].run(_Wire(tool, monkeypatch, "same names").context)


@pytest.mark.unit
def test_an_output_check_without_receivers_is_no_fault_of_openfollow(tool: SimpleNamespace) -> None:
    with pytest.raises(tool.station.RigError):
        _ = tool.runner.Context(None, {}).receivers
