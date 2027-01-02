# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What the station sends to the network, received and read.

The decoders follow the protocol descriptions and take nothing from OpenFollow or ``pypsn``: an error the sender
shares with its own decoder would never show. They refuse what a strict receiver could not read, and what a sender
must not send. The unit tests hold them against packets from elsewhere and against readers written blind.
"""

from __future__ import annotations

import contextlib
import itertools
import re
import select
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

PSN, PSN_INFO, OTP, OTP_NAMES, RTTRPM, OSC = "psn", "psn info", "otp", "otp names", "rttrpm", "osc"
PSN_PORT, OTP_PORT = 56565, 5568
OTP_ADVERTISEMENTS = "239.159.2.1"

Place = tuple[float, ...]


class Unreadable(ValueError):
    """A datagram does not follow its protocol."""


@dataclass
class Frame:
    """One datagram as its receiver understands it."""

    output: str
    at: float = 0.0  # seconds since the recording began
    sequence: int | None = None  # the counter of the packets, where the protocol has one
    parts: int = 1  # how many datagrams share this counter
    sender: str = ""  # its name, in PSN only beside the names of the markers
    sent: int | None = None  # in microseconds on the sender's clock; in OTP when it was generated
    places: dict[int | str, Place] = field(default_factory=dict)  # by marker number, in RTTrPM by name
    speeds: dict[int, Place] = field(default_factory=dict)
    valid: dict[int, float] = field(default_factory=dict)
    names: dict[int, str] = field(default_factory=dict)
    measured: dict[int, int] = field(default_factory=dict)  # when a marker was there, on the clock of ``sent``
    latencies: dict[str, int] = field(default_factory=dict)  # RTTrPM: in milliseconds, how old a place is
    context: int | None = None  # RTTrPM: free for the user
    systems: set[int] = field(default_factory=set)  # the OTP systems it speaks of
    points: set[tuple[int, int]] = field(default_factory=set)  # OTP: group and number, one for each marker
    priorities: dict[int, int] = field(default_factory=dict)  # OTP
    modules: set[tuple[int, int]] = field(default_factory=set)  # OTP: manufacturer and number, carried or advertised
    full: bool = False  # OTP: says that it holds every point of the system


class _Reader:
    """Takes a datagram apart; running past its end or leaving something over is an error."""

    def __init__(self, data: bytes) -> None:
        self.data, self.at = data, 0

    def take(self, layout: str) -> tuple[int | float | bytes, ...]:
        size = struct.calcsize(layout)
        return struct.unpack(layout, self.bytes(size))

    def number(self, layout: str) -> int:
        (value,) = self.take(layout)
        assert isinstance(value, int)
        return value

    def floats(self, layout: str) -> Place:
        return tuple(float(value) for value in self.take(layout))

    def bytes(self, size: int) -> bytes:
        part = self.data[self.at : self.at + size]
        if len(part) != size:
            raise Unreadable(f"{size} bytes expected at {self.at}, {len(part)} there")
        self.at += size
        return part

    def left(self) -> int:
        return len(self.data) - self.at

    def end(self) -> None:
        if self.left():
            raise Unreadable(f"{self.left()} bytes too many")

    def expect(self, layout: str, wanted: int, what: str) -> None:
        found = self.number(layout)
        if found != wanted:
            raise Unreadable(f"{what} is {found:#x}, not {wanted:#x}")


def _text(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Unreadable(f"a name is not UTF-8: {exc}") from exc


def _whole_text(body: _Reader) -> str:
    return _text(body.bytes(body.left()))


# -- PosiStageNet 2: little endian chunks of id (16 bit), length (15 bit) and "holds chunks" (1 bit) ---------------
# The protocol lets a structure grow at its end and wants unknown chunks ignored, so neither is an error.

_PSN_LONGEST = 1500
# Position, speed, orientation, status, acceleration, target position, timestamp.
_PSN_VALUES = ("<3f", "<3f", "<3f", "<f", "<3f", "<3f", "<Q")


class _Chunk(NamedTuple):
    id: int
    body: _Reader
    holds_chunks: bool


def _chunks(reader: _Reader) -> Iterator[_Chunk]:
    while reader.left():
        header = reader.number("<I")
        yield _Chunk(header & 0xFFFF, _Reader(reader.bytes(header >> 16 & 0x7FFF)), bool(header >> 31))


def _inside(chunk: _Chunk, what: str) -> Iterator[_Chunk]:
    if not chunk.holds_chunks:
        raise Unreadable(f"PSN: the chunk of {what} says that it holds data, not chunks")
    return _chunks(chunk.body)


def _data(chunk: _Chunk, what: str) -> _Reader:
    if chunk.holds_chunks:
        raise Unreadable(f"PSN: the chunk of {what} says that it holds chunks, not data")
    return chunk.body


def read_psn(data: bytes) -> Frame:
    if len(data) > _PSN_LONGEST:
        raise Unreadable(f"PSN: {len(data)} bytes, more than the {_PSN_LONGEST} a packet may have")
    whole = list(_chunks(_Reader(data)))
    if len(whole) != 1 or whole[0].id not in (0x6755, 0x6756):
        raise Unreadable("PSN: not one data or info packet")
    (packet,) = whole
    info = packet.id == 0x6756
    frame = Frame(PSN_INFO if info else PSN)
    for chunk in _inside(packet, "the packet"):
        if chunk.id == 0x0000:
            header = _data(chunk, "the header")
            frame.sent, version, _minor, frame.sequence, frame.parts = header.take("<QBBBB")  # type: ignore[assignment]
            if version != 2:
                raise Unreadable(f"PSN: version {version!r}")
        elif info and chunk.id == 0x0001:
            frame.sender = _whole_text(_data(chunk, "the system name"))
        elif chunk.id == (0x0002 if info else 0x0001):
            for tracker in _inside(chunk, "the tracker list"):
                for value in _inside(tracker, f"tracker {tracker.id}"):
                    if value.id >= (1 if info else len(_PSN_VALUES)):
                        continue
                    body = _data(value, f"value {value.id} of tracker {tracker.id}")
                    if info:
                        frame.names[tracker.id] = _whole_text(body)
                        continue
                    if value.id == 0x0006:
                        frame.measured[tracker.id] = body.number(_PSN_VALUES[value.id])
                        continue
                    numbers = body.floats(_PSN_VALUES[value.id])
                    if value.id == 0x0000:
                        frame.places[tracker.id] = numbers
                    elif value.id == 0x0001:
                        frame.speeds[tracker.id] = numbers
                    elif value.id == 0x0003:
                        (frame.valid[tracker.id],) = numbers
    if frame.sequence is None:
        raise Unreadable("PSN: no header")
    return frame


# -- OTP, ANSI E1.59: big endian layers, each with a vector and the length of what follows it ----------------------
# What only a later version may fill, options and reserved fields, a receiver ignores. Numbers are sections.

_OTP_LONGEST = 1472  # 6.3.1
_OTP_SHORTEST_TRANSFORM = 128  # one point with one module, table 6-4
_OTP_MODULE_SIZES = {1: 13, 2: 24, 3: 12, 4: 24, 5: 12, 6: 7}  # 16.1 to 16.6


def _layer(reader: _Reader, vector: int, what: str) -> _Reader:
    reader.expect("!H", vector, f"OTP: the vector of the {what}")
    return _Reader(reader.bytes(reader.number("!H")))


def _padded_text(data: bytes) -> str:
    name, _, padding = data.partition(b"\0")
    if padding.strip(b"\0"):
        raise Unreadable("OTP: a name not filled up with zeros")
    return _text(name)


def _within(number: int, lowest: int, highest: int, what: str) -> int:
    if not lowest <= number <= highest:
        raise Unreadable(f"OTP: {what} {number}, not {lowest} to {highest}")
    return number


def _otp_system(reader: _Reader) -> int:
    return _within(reader.number("!B"), 1, 200, "system")  # 8.3


def _otp_point(reader: _Reader) -> tuple[int, int]:
    group = _within(reader.number("!H"), 1, 60_000, "group")  # 9.4
    return group, _within(reader.number("!I"), 1, 4_000_000_000, "point")  # 9.5


def _sorted_list(entries: Sequence[Any], what: str) -> None:  # 12.4, 13.5, 14.5
    if not entries or any(after <= before for before, after in itertools.pairwise(entries)):
        raise Unreadable(f"OTP: the list of {what} is empty, not sorted or names one twice")


def read_otp(data: bytes) -> Frame:
    reader = _Reader(data)
    if reader.bytes(12) != b"OTP-E1.59\0\0\0":
        raise Unreadable("OTP: wrong packet identifier")
    if len(data) > _OTP_LONGEST:
        raise Unreadable(f"OTP: {len(data)} bytes, more than the {_OTP_LONGEST} a message may have")
    vector = reader.number("!H")
    if vector not in (1, 2):
        raise Unreadable(f"OTP: message type {vector}")
    message = _Reader(reader.bytes(reader.number("!H")))
    reader.end()
    message.bytes(1)  # footer options
    message.expect("!B", 0, "OTP: the length of the footer")
    if not any(message.bytes(16)):
        raise Unreadable("OTP: the component id is all zero")
    frame = Frame(OTP if vector == 1 else OTP_NAMES, sequence=message.number("!I"))
    page, last_page = message.number("!H"), message.number("!H")
    _within(page, 0, last_page, "page")  # 6.9
    frame.parts = last_page + 1
    message.bytes(5)  # options, reserved
    frame.sender = _padded_text(message.bytes(32))  # 6.12
    if vector == 1:
        layer = _layer(message, 1, "transform layer")
        if len(data) < _OTP_SHORTEST_TRANSFORM:
            raise Unreadable(f"OTP: {len(data)} bytes, less than a point with a module needs")
        _transforms(layer, frame)
    else:
        _advertisement(message, frame)
    message.end()
    return frame


def _transforms(layer: _Reader, frame: Frame) -> None:
    frame.systems.add(_otp_system(layer))
    frame.sent = layer.number("!Q")  # 8.4
    frame.full = bool(layer.number("!B") & 0x80)  # 8.5
    layer.bytes(4)
    points = set()
    highest: dict[int, int] = {}
    while layer.left():
        point = _layer(layer, 1, "point layer")
        priority = _within(point.number("!B"), 0, 200, "priority")  # 9.3
        group, number = _otp_point(point)
        if (priority, group, number) in points:  # 7.1.2.2
            raise Unreadable(f"OTP: point {number} of group {group} comes twice")
        points.add((priority, group, number))
        frame.points.add((group, number))
        sampled = point.number("!Q")  # 9.6
        point.bytes(1 + 4)  # options, reserved
        if priority >= frame.priorities.get(number, 0):  # the highest counts, 9.3
            frame.priorities[number], frame.measured[number] = priority, sampled
        modules = set()
        while point.left():
            maker, length = point.number("!H"), point.number("!H")
            module = _Reader(point.bytes(length))
            kind = module.number("!H")
            if (maker, kind) in modules:  # 10
                raise Unreadable(f"OTP: module {kind} of point {number} comes twice")
            modules.add((maker, kind))
            frame.modules.add((maker, kind))
            if maker != 0 or kind not in _OTP_MODULE_SIZES:  # 0 is ESTA
                continue
            if module.left() != _OTP_MODULE_SIZES[kind]:
                raise Unreadable(f"OTP: module {kind} has {module.left()} bytes, not {_OTP_MODULE_SIZES[kind]}")
            if kind == 1 and priority >= highest.get(number, 0):  # the position, 16.1
                highest[number] = priority
                unit = 1e3 if module.number("!B") & 0x80 else 1e6
                frame.places[number] = tuple(value / unit for value in module.floats("!3i"))


def _advertisement(message: _Reader, frame: Frame) -> None:
    kind = message.number("!H")
    if kind not in (1, 2, 3):
        raise Unreadable(f"OTP: advertisement {kind}")
    layer = _Reader(message.bytes(message.number("!H")))
    layer.bytes(4)
    entries = _layer(layer, 1, "advertised list")
    layer.end()
    if kind == 1:  # the modules a receiver wants
        entries.bytes(4)
        modules = []
        while entries.left():
            modules.append(entries.take("!HH"))
        _sorted_list(modules, "modules")
        frame.modules.update(modules)
        return
    answer = entries.number("!B") & 0x80
    entries.bytes(4)
    if not answer:  # the list of a request is ignored, 13.5 and 14.5
        return
    if kind == 3:
        systems = []
        while entries.left():
            systems.append(_otp_system(entries))
        _sorted_list(systems, "systems")
        frame.systems.update(systems)
        return
    points = []
    while entries.left():
        system = _otp_system(entries)
        group, number = _otp_point(entries)
        points.append((system, group, number))
        frame.systems.add(system)
        frame.points.add((group, number))
        frame.names[number] = _padded_text(entries.bytes(32))
    _sorted_list(points, "points")


# -- RTTrPM: big endian, a header and one trackable per marker; modules of an unknown type are to be ignored --------

# Position, quaternion, Euler angles, tracked point, motion of the centroid and of a tracked point; without the
# 3 bytes of type and size.
_RTTRPM_MODULE_SIZES = {0x02: 26, 0x03: 34, 0x04: 28, 0x06: 27, 0x20: 48, 0x21: 49}


def _modules(reader: _Reader) -> Iterator[tuple[int, _Reader]]:
    for _ in range(reader.number("!B")):
        yield reader.number("!B"), _Reader(reader.bytes(reader.number("!H") - 3))


def read_rttrpm(data: bytes) -> Frame:
    reader = _Reader(data)
    for wanted, what in ((0x4154, "integer signature"), (0x4334, "float signature"), (2, "version")):
        reader.expect("!H", wanted, f"RTTrPM: the {what}")
    frame = Frame(RTTRPM, sequence=reader.number("!I"))
    reader.expect("!B", 0, "RTTrPM: the packet format")
    reader.expect("!H", len(data), "RTTrPM: the packet size")
    frame.context = reader.number("!I")
    for kind, module in _modules(reader):
        if kind not in (0x01, 0x51):  # a trackable without and with a timestamp
            continue
        name = _text(module.bytes(module.number("!B")))
        if kind == 0x51:
            module.bytes(4)
        for part_kind, part in _modules(module):
            size = _RTTRPM_MODULE_SIZES.get(part_kind, part.left())
            if part.left() != size:
                raise Unreadable(f"RTTrPM: module {part_kind} has {part.left()} bytes, not {size}")
            if part_kind == 0x02:
                frame.latencies[name] = part.number("!H")
                frame.places[name] = part.floats("!3d")
        module.end()
    reader.end()
    return frame


# -- OSC 1.0 --------------------------------------------------------------------------------------------------------


def _osc_text(reader: _Reader) -> str:
    end = reader.data.find(b"\0", reader.at)
    if end < 0:
        raise Unreadable("OSC: a text without an end")
    text = reader.bytes(end - reader.at)
    if reader.bytes(4 - len(text) % 4).strip(b"\0"):
        raise Unreadable("OSC: a text not filled up with zeros")
    return _text(text)


def read_osc(data: bytes) -> Frame:
    """``/station-check/<marker>`` with x, y and z, as the test settings have it sent."""
    reader = _Reader(data)
    head, _, number = _osc_text(reader).rpartition("/")
    if head != "/station-check" or not re.fullmatch("[0-9]{1,9}", number):
        raise Unreadable("OSC: not the address of the test settings")
    if (tags := _osc_text(reader)) != ",fff":
        raise Unreadable(f"OSC: type tags {tags}")
    frame = Frame(OSC, places={int(number): reader.floats(">3f")})
    reader.end()
    return frame


READERS: dict[str, Callable[[bytes], Frame]] = {PSN: read_psn, OTP: read_otp, RTTRPM: read_rttrpm, OSC: read_osc}


class Receivers:
    """The sockets of a run, drained all the time so nothing waits in them when a recording begins."""

    def __init__(self) -> None:
        self._sockets = {RTTRPM: self._open("", 0), OSC: self._open("", 0)}
        self._station = ""
        self._recording: list[tuple[float, str, bytes]] | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._drain, daemon=True)
        self._thread.start()

    @staticmethod
    def _open(address: str, port: int) -> socket.socket:
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        receiver.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        receiver.setblocking(False)
        receiver.bind((address, port))
        return receiver

    def port(self, output: str) -> int:
        port: int = self._sockets[output].getsockname()[1]
        return port

    def listen(self, here: str, station: str, psn_group: str, otp_system: int) -> None:
        """Hear ``station`` alone, and join the multicast groups it sends to on the interface with address ``here``."""
        self._station = station
        if PSN in self._sockets:
            return
        joined = {PSN: self._open("", PSN_PORT), OTP: self._open("", OTP_PORT)}
        try:
            for output, group in ((PSN, psn_group), (OTP, f"239.159.1.{otp_system}"), (OTP, OTP_ADVERTISEMENTS)):
                member = socket.inet_aton(group) + socket.inet_aton(here)
                joined[output].setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, member)
        except OSError:
            for receiver in joined.values():
                receiver.close()
            raise
        self._sockets = {**self._sockets, **joined}

    def _drain(self) -> None:
        while not self._stop.is_set():
            outputs = {receiver: output for output, receiver in self._sockets.items()}
            for receiver in select.select(list(outputs), [], [], 0.2)[0]:
                with contextlib.suppress(OSError):
                    data, (sender, _port) = receiver.recvfrom(65535)
                    now = time.monotonic()
                    with self._lock:
                        if self._recording is not None and sender == self._station:
                            self._recording.append((now, outputs[receiver], data))

    @contextlib.contextmanager
    def record(self) -> Iterator[Recording]:
        """Keep what arrives inside the block; the recording can be read after it."""
        recording = Recording()
        with self._lock:
            self._recording = []
        try:
            yield recording
        finally:
            with self._lock:
                recording.datagrams, self._recording = self._recording or [], None

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        for receiver in self._sockets.values():
            receiver.close()


class Recording:
    def __init__(self) -> None:
        self.begun = time.monotonic()
        self.datagrams: Sequence[tuple[float, str, bytes]] = ()

    def frames(self, output: str) -> list[Frame]:
        """What arrived for ``output``; ``Unreadable`` when one of its datagrams is not in order."""
        socket_of = {PSN_INFO: PSN, OTP_NAMES: OTP}.get(output, output)
        frames = []
        for at, name, data in self.datagrams:
            if name == socket_of:
                frame = READERS[name](data)
                frame.at = at - self.begun
                frames.append(frame)
        return [frame for frame in frames if frame.output == output]
