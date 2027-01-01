# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""PosiStageNet, RTTrPM and OSC 1.0, read by their documents alone: a second opinion on a packet.

Written without sight of OpenFollow, of the readers of the station checks or of any other implementation, so that a
rule understood wrongly there shows here. It loses that worth when it is changed to agree with them: a difference is
settled with the document, and only an error against the document is corrected here.

Each reader takes one UDP datagram. Raw data is returned as ``bytes``. The key "unknown" is present only where
something unknown but permitted was found, "repeated" where something came again that is there once.
"""

from __future__ import annotations

import math
import struct
from typing import Any


class Malformed(ValueError):
    """The datagram breaks a rule of its document or cannot be taken apart."""


# --------------------------------------------------------------------------
# PosiStageNet
# --------------------------------------------------------------------------

PSN_MAX_PACKET = 1500
PSN_DATA_PACKET = 0x6755
PSN_INFO_PACKET = 0x6756

_PSN_HEADER_FIELDS = (
    "packet_timestamp",
    "version_high",
    "version_low",
    "frame_id",
    "frame_packet_count",
)

# chunk id -> (key, struct format, field names), valid inside PSN_DATA_TRACKER
_PSN_TRACKER_CHUNKS: dict[int, tuple[str, str, tuple[str, ...]]] = {
    0x0000: ("pos", "<3f", ("pos_x", "pos_y", "pos_z")),
    0x0001: ("speed", "<3f", ("speed_x", "speed_y", "speed_z")),
    0x0002: ("ori", "<3f", ("ori_x", "ori_y", "ori_z")),
    0x0003: ("status", "<f", ("validity",)),
    0x0004: ("accel", "<3f", ("accel_x", "accel_y", "accel_z")),
    0x0005: ("trgtpos", "<3f", ("trgtpos_x", "trgtpos_y", "trgtpos_z")),
    0x0006: ("timestamp", "<Q", ("tracker_timestamp",)),
}

_Chunk = tuple[int, bool, bytes]


def _psn_chunks(data: bytes, where: str) -> list[_Chunk]:
    chunks: list[_Chunk] = []
    pos = 0
    while pos < len(data):
        if len(data) - pos < 4:
            raise Malformed(f"{where}: {len(data) - pos} bytes left, too few for a chunk header")
        (word,) = struct.unpack_from("<I", data, pos)
        pos += 4
        chunk_id, data_len, has_subchunks = word & 0xFFFF, word >> 16 & 0x7FFF, bool(word >> 31)
        if data_len > len(data) - pos:
            raise Malformed(f"{where}: chunk 0x{chunk_id:04X} claims {data_len} bytes, {len(data) - pos} are there")
        chunks.append((chunk_id, has_subchunks, data[pos : pos + data_len]))
        pos += data_len
    return chunks


def _psn_raw(chunk: _Chunk) -> dict[str, Any]:
    return {"id": chunk[0], "data_len": len(chunk[2]), "has_subchunks": chunk[1], "data": chunk[2]}


def _psn_children(chunk: _Chunk, where: str) -> list[_Chunk]:
    if not chunk[1] and chunk[2]:
        raise Malformed(f"{where}: has data but has_subchunks is not set")
    return _psn_chunks(chunk[2], where)


def _psn_binary(chunk: _Chunk, where: str) -> bytes:
    if chunk[1]:
        raise Malformed(f"{where}: has_subchunks is set on a chunk of binary data")
    return chunk[2]


def _psn_struct(chunk: _Chunk, fmt: str, names: tuple[str, ...], where: str) -> dict[str, Any]:
    data = _psn_binary(chunk, where)
    size = struct.calcsize(fmt)
    if len(data) < size:
        raise Malformed(f"{where}: {len(data)} bytes, its structure has {size}")
    out: dict[str, Any] = dict(zip(names, struct.unpack_from(fmt, data), strict=True))
    if len(data) > size:
        out["unknown"] = [{"data": data[size:]}]  # members added by a newer version
    return out


def _psn_text(chunk: _Chunk, where: str) -> str:
    data = _psn_binary(chunk, where)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _psn_tracker(chunk: _Chunk, is_data: bool) -> dict[str, Any]:
    where = f"tracker {chunk[0]}"
    tracker: dict[str, Any] = {"tracker_id": chunk[0]}
    for child in _psn_children(chunk, where):
        value: Any
        if is_data and child[0] in _PSN_TRACKER_CHUNKS:
            key, fmt, names = _PSN_TRACKER_CHUNKS[child[0]]
            value = _psn_struct(child, fmt, names, f"{where} {key}")
        elif not is_data and child[0] == 0x0000:
            key, value = "tracker_name", _psn_text(child, f"{where} name")
        else:
            tracker.setdefault("unknown", []).append(_psn_raw(child))
            continue
        if key in tracker:
            tracker.setdefault("repeated", []).append(_psn_raw(child))
        else:
            tracker[key] = value
    return tracker


def read_psn(data: bytes) -> dict[str, Any]:
    """Take one PSN_DATA or PSN_INFO packet apart."""
    data = bytes(data)
    if len(data) > PSN_MAX_PACKET:
        raise Malformed(f"{len(data)} bytes, the protocol allows {PSN_MAX_PACKET}")
    roots = _psn_chunks(data, "packet")
    if not roots:
        raise Malformed("empty packet")
    root = roots[0]
    if root[0] not in (PSN_DATA_PACKET, PSN_INFO_PACKET):
        raise Malformed(f"root chunk 0x{root[0]:04X} is neither PSN_DATA nor PSN_INFO")
    if len(roots) > 1:
        raise Malformed("data after the root chunk")

    is_data = root[0] == PSN_DATA_PACKET
    name = "psn_data_packet" if is_data else "psn_info_packet"
    list_id = 0x0001 if is_data else 0x0002
    out: dict[str, Any] = {"packet": name, "id": root[0]}
    for child in _psn_children(root, name):
        if child[0] == 0x0000:
            header = _psn_struct(child, "<Q4B", _PSN_HEADER_FIELDS, "packet header")
            if "packet_header" in out:
                out.setdefault("repeated", []).append(_psn_raw(child))
            else:
                out["packet_header"] = header
        elif child[0] == list_id:
            trackers = [_psn_tracker(t, is_data) for t in _psn_children(child, "tracker list")]
            out.setdefault("tracker_list", []).extend(trackers)
        elif not is_data and child[0] == 0x0001:
            system_name = _psn_text(child, "system name")
            if "system_name" in out:
                out.setdefault("repeated", []).append(_psn_raw(child))
            else:
                out["system_name"] = system_name
        else:
            out.setdefault("unknown", []).append(_psn_raw(child))
    if "packet_header" not in out:
        raise Malformed("packet header chunk is missing")
    return out


# --------------------------------------------------------------------------
# RTTrPM
# --------------------------------------------------------------------------

RTTRP_HEADER_SIZE = 18
RTTRP_HEADER_VERSION = 0x0002

_EULER_ORDERS: dict[int, str] = {
    a << 8 | b << 4 | c: f"{'XYZ'[a - 1]}1 {'XYZ'[b - 1]}2 {'XYZ'[c - 1]}3"
    for a in (1, 2, 3)
    for b in (1, 2, 3)
    for c in (1, 2, 3)
}

_Fields = tuple[tuple[str, str], ...]
_XYZ: _Fields = (("x", "d"), ("y", "d"), ("z", "d"))
_MOTION: _Fields = (
    *_XYZ,
    ("acceleration_x", "f"),
    ("acceleration_y", "f"),
    ("acceleration_z", "f"),
    ("velocity_x", "f"),
    ("velocity_y", "f"),
    ("velocity_z", "f"),
)
_LATENCY: _Fields = (("latency", "H"),)
_INDEX: _Fields = (("index", "B"),)

# type -> (module name, fields after type and size)
_RTTRPM_FIXED: dict[int, tuple[str, _Fields]] = {
    0x02: ("centroid_position", _LATENCY + _XYZ),
    0x03: ("orientation_quaternion", _LATENCY + (("qx", "d"), ("qy", "d"), ("qz", "d"), ("qw", "d"))),
    0x04: ("orientation_euler", _LATENCY + (("order", "H"), ("r1", "d"), ("r2", "d"), ("r3", "d"))),
    0x06: ("tracked_point_position", _LATENCY + _XYZ + _INDEX),
    0x20: ("centroid_acceleration_and_velocity", _MOTION),
    0x21: ("tracked_point_acceleration_and_velocity", _MOTION + _INDEX),
}
_ZONES = 0x22
_TRACKABLES = {0x01: "trackable_without_timestamp", 0x51: "trackable_with_timestamp"}


class _Cursor:
    """Reads on through a block; integers and floats each have their own byte order."""

    def __init__(self, data: bytes, int_order: str, float_order: str, where: str) -> None:
        self.data, self.pos, self.where = data, 0, where
        self.int_order, self.float_order = int_order, float_order

    def take(self, count: int, what: str) -> bytes:
        if count > len(self.data) - self.pos:
            raise Malformed(f"{self.where}: {what} needs {count} bytes, {len(self.data) - self.pos} are left")
        self.pos += count
        return self.data[self.pos - count : self.pos]

    def number(self, code: str, what: str) -> Any:
        order = self.float_order if code in "fd" else self.int_order
        return struct.unpack(order + code, self.take(struct.calcsize(order + code), what))[0]

    def text(self, count: int, what: str) -> str:
        try:
            return self.take(count, what).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise Malformed(f"{self.where}: {what} is not UTF-8") from exc

    def sub(self, data: bytes, where: str) -> _Cursor:
        return _Cursor(data, self.int_order, self.float_order, where)

    def module(self) -> tuple[int, int, _Cursor]:
        """Type, size and the rest of the next packet module."""
        kind = self.number("B", "module type")
        size = self.number("H", "module size")
        if size < 3:
            raise Malformed(f"{self.where}: module 0x{kind:02X} has size {size}, type and size alone are 3")
        rest = self.take(size - 3, f"module 0x{kind:02X} of size {size}")
        return kind, size, self.sub(rest, f"module 0x{kind:02X}")

    def finish(self) -> None:
        if self.pos != len(self.data):
            raise Malformed(f"{self.where}: {len(self.data) - self.pos} bytes left over")


def _rttrpm_unknown(number: int, kind: int, size: int, body: _Cursor) -> dict[str, Any]:
    return {"module_number": number, "type": kind, "size": size, "data": body.data}


def _rttrpm_submodule(kind: int, size: int, body: _Cursor) -> dict[str, Any]:
    if kind == _ZONES:
        count = body.number("B", "number of zones")
        zones = []
        for _ in range(count):
            zone_size = body.number("B", "zone size")
            length = body.number("B", "zone name length")
            if zone_size != length + 2:
                raise Malformed(f"zone sub-module has size {zone_size}, its name of {length} makes {length + 2}")
            zones.append({"size": zone_size, "length": length, "zone_name": body.text(length, "zone name")})
        body.finish()
        return {
            "type": kind,
            "module": "zone_collision_detection",
            "size": size,
            "number_of_zones": count,
            "zones": zones,
        }

    name, fields = _RTTRPM_FIXED[kind]
    expected = 3 + sum(struct.calcsize("=" + code) for _, code in fields)
    if size != expected:
        raise Malformed(f"{name} has size {size}, the document gives {expected}")
    out: dict[str, Any] = {"type": kind, "module": name, "size": size}
    for field, code in fields:
        out[field] = body.number(code, field)
    if kind == 0x04:
        if out["order"] not in _EULER_ORDERS:
            raise Malformed(f"Euler order 0x{out['order']:04X} is not in the table")
        out["order_name"] = _EULER_ORDERS[out["order"]]
    return out


def _rttrpm_trackable(kind: int, size: int, body: _Cursor) -> dict[str, Any]:
    out: dict[str, Any] = {"type": kind, "module": _TRACKABLES[kind], "size": size}
    out["name_length"] = body.number("B", "name length")
    out["name"] = body.text(out["name_length"], "trackable name")
    if kind == 0x51:
        out["timestamp"] = body.number("I", "timestamp")
    out["number_of_packet_modules"] = body.number("B", "number of packet modules")
    out["packet_modules"] = []
    for number in range(out["number_of_packet_modules"]):
        sub_kind, sub_size, sub = body.module()
        if sub_kind in _RTTRPM_FIXED or sub_kind == _ZONES:
            out["packet_modules"].append(_rttrpm_submodule(sub_kind, sub_size, sub))
        else:
            out.setdefault("unknown", []).append(_rttrpm_unknown(number, sub_kind, sub_size, sub))
    body.finish()
    return out


def read_rttrpm(data: bytes) -> dict[str, Any]:
    """Take one RTTrPM packet apart."""
    data = bytes(data)
    if len(data) < RTTRP_HEADER_SIZE:
        raise Malformed(f"{len(data)} bytes, the header alone has {RTTRP_HEADER_SIZE}")
    int_signature, float_signature = struct.unpack_from(">HH", data)
    int_order = {0x4154: ">", 0x5441: "<"}.get(int_signature)
    if int_order is None:
        raise Malformed(f"integer signature 0x{int_signature:04X} is not one of RTTrP")
    if float_signature in (0x4434, 0x3444):
        raise Malformed(f"float signature 0x{float_signature:04X} is RTTrPL, not RTTrPM")
    float_order = {0x4334: ">", 0x3443: "<"}.get(float_signature)
    if float_order is None:
        raise Malformed(f"float signature 0x{float_signature:04X} is not one of RTTrPM")

    cursor = _Cursor(data, int_order, float_order, "packet")
    cursor.take(4, "signatures")
    header: dict[str, Any] = {
        "integer_signature": int_signature,
        "float_signature": float_signature,
        "integer_byte_order": "big" if int_order == ">" else "little",
        "float_byte_order": "big" if float_order == ">" else "little",
        "header_version": cursor.number("H", "header version"),
        "packet_id": cursor.number("I", "packet id"),
        "packet_format": cursor.number("B", "packet format"),
        "size": cursor.number("H", "size"),
        "context": cursor.number("I", "context"),
        "number_of_packet_modules": cursor.number("B", "number of packet modules"),
    }
    if header["header_version"] != RTTRP_HEADER_VERSION:
        raise Malformed(f"header version {header['header_version']}, the document describes 2")
    if header["packet_format"] > 0x02:
        raise Malformed(f"packet format 0x{header['packet_format']:02X} is not in the table")
    if header["size"] != len(data):
        raise Malformed(f"size field says {header['size']}, the packet has {len(data)} bytes")

    out: dict[str, Any] = {"header": header}
    if header["packet_format"] != 0x00:
        # Protobuf and Thrift are permitted, but their content is not described.
        out["unknown"] = [{"data": data[RTTRP_HEADER_SIZE:]}]
        return out

    out["packet_modules"] = []
    for number in range(header["number_of_packet_modules"]):
        kind, size, body = cursor.module()
        if kind in _TRACKABLES:
            out["packet_modules"].append(_rttrpm_trackable(kind, size, body))
        elif kind in _RTTRPM_FIXED or kind == _ZONES:
            raise Malformed(f"module 0x{kind:02X} stands outside a trackable")
        else:
            out.setdefault("unknown", []).append(_rttrpm_unknown(number, kind, size, body))
    cursor.finish()
    return out


# --------------------------------------------------------------------------
# Open Sound Control 1.0
# --------------------------------------------------------------------------

_OSC_TAGS = frozenset("ifsbhtdScrmTFNI[]")
_OSC_WITHOUT_DATA: dict[str, Any] = {"T": True, "F": False, "N": None, "I": math.inf}
_OSC_NUMBERS = {"i": ">i", "f": ">f", "h": ">q", "d": ">d"}


class _OscCursor:
    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.data, self.pos = data, pos

    def take(self, count: int, what: str) -> bytes:
        if count > len(self.data) - self.pos:
            raise Malformed(f"{what} needs {count} bytes, {len(self.data) - self.pos} are left")
        self.pos += count
        return self.data[self.pos - count : self.pos]

    def unpack(self, fmt: str, what: str) -> Any:
        return struct.unpack(fmt, self.take(struct.calcsize(fmt), what))[0]

    def padding(self, what: str) -> None:
        if any(self.take(-self.pos % 4, f"padding of {what}")):
            raise Malformed(f"padding of {what} is not zero")

    def string(self, what: str) -> str:
        end = self.data.find(b"\0", self.pos)
        if end < 0:
            raise Malformed(f"{what} has no terminating null")
        raw = self.take(end - self.pos, what)
        self.take(1, what)
        self.padding(what)
        try:
            return raw.decode("ascii")
        except UnicodeDecodeError as exc:
            raise Malformed(f"{what} is not ASCII") from exc

    def blob(self) -> bytes:
        size = self.unpack(">i", "blob size")
        if size < 0:
            raise Malformed(f"blob size {size} is negative")
        raw = self.take(size, "blob")
        self.padding("blob")
        return raw

    def time_tag(self) -> dict[str, Any]:
        raw = self.unpack(">Q", "time tag")
        return {"seconds": raw >> 32, "fraction": raw & 0xFFFFFFFF, "immediately": raw == 1}

    def character(self) -> str:
        raw = self.take(4, "character")
        code = int.from_bytes(raw, "big")
        if code > 127 and not any(raw[1:]):
            code = raw[0]  # the document does not say which of the 4 bytes holds it
        if code > 127:
            raise Malformed(f"character 0x{code:08X} is not ASCII")
        return chr(code)

    def argument(self, tag: str) -> Any:
        if tag in _OSC_WITHOUT_DATA:
            return _OSC_WITHOUT_DATA[tag]
        if tag in _OSC_NUMBERS:
            return self.unpack(_OSC_NUMBERS[tag], f"argument '{tag}'")
        if tag in "sS":
            return self.string(f"argument '{tag}'")
        if tag == "b":
            return self.blob()
        if tag == "t":
            return self.time_tag()
        if tag == "c":
            return self.character()
        names = ("red", "green", "blue", "alpha") if tag == "r" else ("port_id", "status_byte", "data1", "data2")
        return dict(zip(names, self.take(4, f"argument '{tag}'"), strict=True))


def _osc_message(data: bytes, out: dict[str, Any]) -> None:
    cursor = _OscCursor(data)
    out["packet"] = "osc_message"
    out["address_pattern"] = cursor.string("address pattern")
    rest = data[cursor.pos :]
    if not rest.startswith(b","):
        # Older senders may omit the type tag string; the arguments then cannot be told apart.
        if rest:
            out["unknown"] = [{"data": rest}]
        return
    tags = cursor.string("type tag string")
    out["type_tag_string"] = tags
    if not _OSC_TAGS.issuperset(tags[1:]):
        out["unknown"] = [{"data": data[cursor.pos :]}]
        return

    arguments: list[dict[str, Any]] = []
    open_arrays = [arguments]
    for tag in tags[1:]:
        if tag == "[":
            inner: list[dict[str, Any]] = []
            open_arrays[-1].append({"type_tag": "[", "value": inner})
            open_arrays.append(inner)
        elif tag == "]":
            if len(open_arrays) == 1:
                raise Malformed("type tag ']' without '['")
            open_arrays.pop()
        else:
            open_arrays[-1].append({"type_tag": tag, "value": cursor.argument(tag)})
    if len(open_arrays) > 1:
        raise Malformed("type tag '[' without ']'")
    if cursor.pos != len(data):
        raise Malformed(f"{len(data) - cursor.pos} bytes left after the last argument")
    out["arguments"] = arguments


def read_osc(data: bytes) -> dict[str, Any]:
    """Take one OSC packet (message or bundle) apart."""
    top: dict[str, Any] = {}
    # A list of open work instead of recursion: the nesting depth has no limit.
    work: list[tuple[bytes, int, dict[str, Any]]] = [(bytes(data), 0, top)]
    while work:
        contents, enclosing_tag, out = work.pop()
        if not contents:
            raise Malformed("empty contents, neither message nor bundle")
        if len(contents) % 4:
            raise Malformed(f"size {len(contents)} is not a multiple of 4")
        if contents.startswith(b"/"):
            _osc_message(contents, out)
            continue
        if not contents.startswith(b"#bundle\0"):
            raise Malformed("contents start with neither '/' nor '#bundle'")

        cursor = _OscCursor(contents, 8)
        time_tag = cursor.time_tag()
        tag_value = time_tag["seconds"] << 32 | time_tag["fraction"]
        if tag_value < enclosing_tag:
            raise Malformed("time tag of an enclosed bundle is before that of the enclosing one")
        elements: list[dict[str, Any]] = []
        out.update(packet="osc_bundle", time_tag=time_tag, bundle_elements=elements)
        while cursor.pos < len(contents):
            size = cursor.unpack(">i", "bundle element size")
            if size < 0:
                raise Malformed(f"bundle element size {size} is negative")
            if size % 4:
                raise Malformed(f"bundle element size {size} is not a multiple of 4")
            child: dict[str, Any] = {}
            elements.append({"size": size, "contents": child})
            work.append((cursor.take(size, "bundle element"), tag_value, child))
    return top
