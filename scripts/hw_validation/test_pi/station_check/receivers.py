# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What the station sends to the network, received and read.

The decoders follow the protocol descriptions and take nothing from OpenFollow or ``pypsn``: an error the sender
shares with its own decoder would never show. They refuse what a strict receiver could not read.
"""

from __future__ import annotations

import contextlib
import select
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple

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
    places: dict[int | str, Place] = field(default_factory=dict)  # by marker number, in RTTrPM by name
    speeds: dict[int, Place] = field(default_factory=dict)
    valid: dict[int, float] = field(default_factory=dict)
    names: dict[int, str] = field(default_factory=dict)
    systems: set[int] = field(default_factory=set)  # the OTP systems it speaks of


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
            _time, version, _minor, frame.sequence, _count = header.take("<QBBBB")  # type: ignore[assignment]
            if version != 2:
                raise Unreadable(f"PSN: version {version!r}")
        elif info and chunk.id == 0x0001:
            _whole_text(_data(chunk, "the system name"))
        elif chunk.id == (0x0002 if info else 0x0001):
            for tracker in _inside(chunk, "the tracker list"):
                for value in _inside(tracker, f"tracker {tracker.id}"):
                    if value.id >= (1 if info else len(_PSN_VALUES)):
                        continue
                    body = _data(value, f"value {value.id} of tracker {tracker.id}")
                    if info:
                        frame.names[tracker.id] = _whole_text(body)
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


def _layer(reader: _Reader, vector: int, what: str) -> _Reader:
    reader.expect("!H", vector, f"OTP: the vector of the {what}")
    return _Reader(reader.bytes(reader.number("!H")))


def read_otp(data: bytes) -> Frame:
    reader = _Reader(data)
    if reader.bytes(12) != b"OTP-E1.59\0\0\0":
        raise Unreadable("OTP: wrong packet identifier")
    vector = reader.number("!H")
    if vector not in (1, 2):
        raise Unreadable(f"OTP: message type {vector}")
    message = _Reader(reader.bytes(reader.number("!H")))
    reader.end()
    message.expect("!H", 0, "OTP: the footer")
    message.bytes(16)  # component id
    frame = Frame(OTP if vector == 1 else OTP_NAMES, sequence=message.number("!I"))
    message.bytes(4 + 5)  # page, last page, options, reserved
    _text(message.bytes(32).rstrip(b"\0"))
    if vector == 1:
        _transforms(_layer(message, 1, "transform layer"), frame)
    else:
        _advertisement(message, frame)
    message.end()
    return frame


def _transforms(layer: _Reader, frame: Frame) -> None:
    frame.systems.add(layer.number("!B"))
    layer.bytes(8 + 1 + 4)  # timestamp, options, reserved
    while layer.left():
        point = _layer(layer, 1, "point layer")
        point.bytes(1 + 2)  # priority, group
        number = point.number("!I")
        point.bytes(8 + 1 + 4)  # when it was sampled, options, reserved
        while point.left():
            maker, length = point.number("!H"), point.number("!H")
            module = _Reader(point.bytes(length))
            if (maker, module.number("!H")) == (0, 1):  # ESTA, position
                unit = 1e3 if module.number("!B") & 0x80 else 1e6
                frame.places[number] = tuple(value / unit for value in module.floats("!3i"))
                module.end()


def _advertisement(message: _Reader, frame: Frame) -> None:
    kind = message.number("!H")
    if kind not in (1, 2, 3):
        raise Unreadable(f"OTP: advertisement {kind}")
    layer = _Reader(message.bytes(message.number("!H")))
    layer.bytes(4)
    if kind != 2:  # only the names matter here
        return
    names = _layer(layer, 1, "name advertisement")
    layer.end()
    names.bytes(1 + 4)
    while names.left():
        frame.systems.add(names.number("!B"))
        names.bytes(2)  # group
        number = names.number("!I")
        frame.names[number] = _text(names.bytes(32).rstrip(b"\0"))


# -- RTTrPM: big endian, a header and one trackable per marker; modules of an unknown type are to be ignored --------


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
    reader.bytes(4)  # context
    for kind, module in _modules(reader):
        if kind not in (0x01, 0x51):  # a trackable without and with a timestamp
            continue
        name = _text(module.bytes(module.number("!B")))
        if kind == 0x51:
            module.bytes(4)
        for part_kind, part in _modules(module):
            if part_kind == 0x02:
                part.bytes(2)  # latency
                frame.places[name] = part.floats("!3d")
                part.end()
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
    if head != "/station-check" or not number.isdecimal():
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
