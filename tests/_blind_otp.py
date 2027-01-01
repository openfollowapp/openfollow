# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""OTP, read by ANSI E1.59-2021 (R2025) alone: a second opinion on a packet.

Written without sight of OpenFollow, of the readers of the station checks or of any other implementation, so that a
rule understood wrongly there shows here. It loses that worth when it is changed to agree with them: a difference is
settled with the document, and only an error against the document is corrected here.

Section and table numbers in the comments and messages are those of the standard. What a sender must not do but a
receiver ignores stands under "remarks", and so does, with "unclear:", what the standard leaves open.
"""

from __future__ import annotations

import struct
import uuid
from typing import Any, NoReturn

OTP_PACKET_IDENTIFIER = bytes.fromhex("4f54502d45312e3539000000")  # 6.1

# Table A-28
VECTOR_OTP_TRANSFORM_MESSAGE = 0x0001
VECTOR_OTP_ADVERTISEMENT_MESSAGE = 0x0002
VECTOR_OTP_POINT = 0x0001
VECTOR_OTP_MODULE = 0x0001
VECTOR_OTP_ADVERTISEMENT_MODULE = 0x0001
VECTOR_OTP_ADVERTISEMENT_NAME = 0x0002
VECTOR_OTP_ADVERTISEMENT_SYSTEM = 0x0003
VECTOR_OTP_ADVERTISEMENT_MODULE_LIST = 0x0001
VECTOR_OTP_ADVERTISEMENT_NAME_LIST = 0x0001
VECTOR_OTP_ADVERTISEMENT_SYSTEM_LIST = 0x0001

ESTA_MANUFACTURER_ID = 0x0000  # Table A-30
MAX_MESSAGE = 1472  # 6.3.1

# Table 7-6, 9.3
MAX_SYSTEM = 200
MAX_GROUP = 60_000
MAX_POINT = 4_000_000_000
MAX_PRIORITY = 200

OTP_LAYER_SIZE = 79
TRANSFORM_HEADER = 14  # octets 83-96, after Vector and Length
POINT_HEADER = 20  # the same for the Point Layer
NAME_ENTRY = 39  # Figure 13-14

INT32_MIN, INT32_MAX = -(2**31), 2**31 - 1

# Table 6-4, totals in octets. The transform minimum is the one of its footnote.
MESSAGE_SIZES = {
    "transform": (128, 1472),
    "system_advertisement": (96, 296),
    "name_advertisement": (96, 1461),
    "module_advertisement": (99, 1471),
}

MODULE_NAMES = {  # Table 16-21
    1: "position",
    2: "position_velocity_acceleration",
    3: "rotation",
    4: "rotation_velocity_acceleration",
    5: "scale",
    6: "reference_frame",
}
ASSOCIATED = {2: 1, 4: 3}  # Table 16-21

# Number: (struct format, field names, lowest, highest, units), Tables 16-22 to 16-27
_ModuleLayout = tuple[str, tuple[str, ...], int, int, dict[str, str]]
MODULE_LAYOUTS: dict[int, _ModuleLayout] = {
    2: (
        ">6i",
        ("vx", "vy", "vz", "ax", "ay", "az"),
        INT32_MIN,
        INT32_MAX,
        {"velocity_unit": "um/s", "acceleration_unit": "um/s2"},
    ),
    3: (">3I", ("rx", "ry", "rz"), 0, 359_999_999, {"unit": "deg/1000000"}),
    4: (
        ">6i",
        ("vrx", "vry", "vrz", "arx", "ary", "arz"),
        -360_000_000,
        360_000_000,
        {"velocity_unit": "deg/1000/s", "acceleration_unit": "deg/1000/s2"},
    ),
    5: (
        ">3i",
        ("x_scale", "y_scale", "z_scale"),
        INT32_MIN,
        INT32_MAX,
        {"unit": "1/1000000"},
    ),
}


class Malformed(ValueError):
    """The datagram breaks a rule of the standard or cannot be taken apart."""


def _bad(section: str, reason: str) -> NoReturn:
    raise Malformed(f"{reason} ({section})")


def _u16(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 2], "big")


def _u32(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 4], "big")


def _split_pdu(data: bytes, what: str, section: str) -> tuple[int, int, bytes, bytes]:
    """Vector, Length, Data of the first PDU in data, and the octets after it (5.1)."""
    if len(data) < 4:
        _bad("5.1", f"{what}: {len(data)} octets are too few for Vector and Length")
    vector, length = _u16(data, 0), _u16(data, 2)
    if length > len(data) - 4:
        _bad(section, f"{what}: Length {length}, but only {len(data) - 4} octets follow")
    return vector, length, data[4 : 4 + length], data[4 + length :]


def _single_pdu(data: bytes, what: str, section: str) -> tuple[int, int, bytes]:
    vector, length, body, rest = _split_pdu(data, what, section)
    if rest:
        _bad(section, f"{what}: {len(rest)} octets left over behind the only PDU allowed here")
    return vector, length, body


def _ignored(value: int, what: str, section: str, remarks: list[str]) -> None:
    if value:
        remarks.append(f"{what} is {value:#x}, shall be sent as 0 and is ignored ({section})")


def _address(system: int, group: int, point: int, what: str, sections: tuple[str, str, str]) -> str:
    if not 1 <= system <= MAX_SYSTEM:
        _bad(sections[0], f"{what}: System Number {system} is not in 1 to {MAX_SYSTEM}")
    if not 1 <= group <= MAX_GROUP:
        _bad(sections[1], f"{what}: Group Number {group} is not in 1 to {MAX_GROUP}")
    if not 1 <= point <= MAX_POINT:
        _bad(sections[2], f"{what}: Point Number {point} is not in 1 to {MAX_POINT}")
    return f"{system}/{group}/{point}"  # 7.1.2.1


def _name(field: bytes, what: str, section: str, utf8_stated: bool, remarks: list[str]) -> str:
    """A null-padded name of 32 octets (6.12, 13.5.1)."""
    text, _, padding = field.partition(b"\0")
    if padding.strip(b"\0"):
        _bad(section, f"{what} is not padded with nulls up to the end of the field")
    try:
        return text.decode("utf-8")
    except UnicodeDecodeError as error:
        # An incomplete last character is the cut inside a rune which both sections forbid.
        if error.reason == "unexpected end of data":
            _bad(section, f"{what} ends inside a UTF-8 character")
        if utf8_stated:
            _bad(section, f"{what} is not UTF-8: {error.reason} at octet {error.start}")
        remarks.append(f"unclear: {what} is not UTF-8, octets {text.hex()} ({section})")
        return text.decode("utf-8", "replace")


# --- Modules (10, 16) ---------------------------------------------------------------


def _standard_module(number: int, body: bytes, what: str, remarks: list[str]) -> dict[str, Any]:
    """The Additional Fields of a module defined in section 16."""
    section = f"16.{number}"
    size = {1: 13, 6: 7}.get(number) or struct.calcsize(MODULE_LAYOUTS[number][0])
    if len(body) != size:
        _bad(section, f"{what}: {len(body)} octets of fields, the module has {size}")

    if number == 1:
        options, x, y, z = struct.unpack(">B3i", body)
        _ignored(options & 0x7F, f"{what}: Options, reserved bits", "16.1.1", remarks)
        scaling = bool(options & 0x80)
        return {
            "options": options,
            "scaling": scaling,
            "unit": "mm" if scaling else "um",
            "x": x,
            "y": y,
            "z": z,
        }

    if number == 6:
        system, group, point = struct.unpack(">BHI", body)
        address = _address(system, group, point, f"{what}: Reference", (section,) * 3)
        return {
            "reference_system": system,
            "reference_group": group,
            "reference_point": point,
            "reference_address": address,
        }

    layout, names, low, high, units = MODULE_LAYOUTS[number]
    fields: dict[str, Any] = {}
    for name, value in zip(names, struct.unpack(layout, body), strict=True):
        if not low <= value <= high:
            _bad(section, f"{what}: {name} {value} is not in {low} to {high}")
        fields[name] = value
    return {**fields, **units}


def _modules(data: bytes, where: str, remarks: list[str]) -> tuple[list[Any], list[Any]]:
    modules: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    index = 0
    while data:
        what = f"{where}, Module {index}"
        manufacturer, length, body, data = _split_pdu(data, what, "10.2")
        if length < 2:
            _bad("10.2", f"{what}: Length {length} leaves no room for the Module Number")
        number = _u16(body, 0)
        if (manufacturer, number) in seen:
            _bad("10", f"{what}: a second Module {manufacturer:#06x}/{number:#06x} in one Point")
        seen.add((manufacturer, number))
        entry: dict[str, Any] = {
            "index": index,
            "manufacturer_id": manufacturer,
            "length": length,
            "module_number": number,
        }
        fields = body[2:]
        if manufacturer == ESTA_MANUFACTURER_ID and number in MODULE_NAMES:
            entry["module"] = MODULE_NAMES[number]
            entry |= _standard_module(number, fields, f"{what} ({entry['module']})", remarks)
            modules.append(entry)
        else:
            entry["data"] = fields.hex()
            unknown.append(entry)
            if manufacturer == ESTA_MANUFACTURER_ID:
                remarks.append(
                    f"{what}: Module Number {number:#06x} is not defined for the ESTA "
                    "Manufacturer ID, ignored (10.3, Table 16-21)"
                )
            elif not fields:
                remarks.append(f"unclear: {what}: no octets behind the Module Number (Table 6-4)")
        index += 1

    standard = {number for manufacturer, number in seen if manufacturer == ESTA_MANUFACTURER_ID}
    for number, needed in ASSOCIATED.items():
        if number in standard and needed not in standard:
            remarks.append(
                f"unclear: {where}: {MODULE_NAMES[number]} without its associated {MODULE_NAMES[needed]} (7.4.2.2, 16)"
            )
    if not seen:
        remarks.append(f"unclear: {where} carries no Module (6, 7.4.2.2)")
    return modules, unknown


# --- Transform Message (7.1, 8, 9) --------------------------------------------------


def _point(data: bytes, length: int, system: int, generated: int, index: int, remarks: list[str]) -> dict[str, Any]:
    what = f"Point {index}"
    if length < POINT_HEADER:
        _bad("9.2", f"{what}: Length {length} is shorter than the fields of the Point Layer")
    priority, group, number, timestamp, options, reserved = struct.unpack_from(">BHIQBI", data)
    if priority > MAX_PRIORITY:
        _bad("9.3", f"{what}: Priority {priority} is reserved")
    address = _address(system, group, number, what, ("8.3", "9.4", "9.5"))
    what = f"{what} ({address})"
    _ignored(options, f"{what}: Options", "9.7", remarks)
    _ignored(reserved, f"{what}: Reserved", "9.8", remarks)
    if timestamp > generated:
        remarks.append(f"unclear: {what} was sampled after the message was generated (8.4, 9.6)")
    modules, unknown = _modules(data[POINT_HEADER:], what, remarks)
    return {
        "index": index,
        "vector": VECTOR_OTP_MODULE,
        "length": length,
        "priority": priority,
        "group_number": group,
        "point_number": number,
        "address": address,
        "timestamp": timestamp,
        "options": options,
        "reserved": reserved,
        "modules": modules,
        "unknown": unknown,
    }


def _check_repeated_addresses(points: list[dict[str, Any]], remarks: list[str]) -> None:
    """7.1.2.2: an Address may come again only for the same point, at another priority."""
    seen: dict[tuple[str, int], set[tuple[int, int]]] = {}
    for point in points:
        key = (point["address"], point["priority"])
        types = {(module["manufacturer_id"], module["module_number"]) for module in point["modules"] + point["unknown"]}
        if key not in seen:
            seen[key] = types
            continue
        if types & seen[key]:
            _bad(
                "7.1.2.2",
                f"Address {key[0]} comes twice at priority {key[1]} with the same Module",
            )
        seen[key] |= types
        remarks.append(
            f"unclear: Address {key[0]} comes twice at priority {key[1]}, with different Modules (7.1.2.2, 7.1.2.5)"
        )


def _check_reference_frames(points: list[dict[str, Any]], whole_set: bool, remarks: list[str]) -> None:
    """16.6, as far as the Points of one datagram show it."""
    # The highest priority is definitive for an Address (9.3).
    top: dict[str, int] = {}
    for point in points:
        top[point["address"]] = max(top.get(point["address"], 0), point["priority"])
    merged: dict[str, dict[str, dict[str, Any]]] = {}
    for point in points:
        own = {module["module"]: module for module in point["modules"]}
        frame = own.get("reference_frame")
        if frame and frame["reference_address"] == point["address"]:
            _bad("16.6", f"Point {point['address']} is its own Reference Frame")
        if point["priority"] == top[point["address"]]:
            merged.setdefault(point["address"], {}).update(own)

    parent = {
        address: modules["reference_frame"]["reference_address"]
        for address, modules in merged.items()
        if "reference_frame" in modules
    }
    done: set[str] = set()
    for start in parent:
        path: list[str] = []
        here = start
        while here in parent and here not in done:
            if here in path:
                _bad("16.6", "circular Reference Frames: " + " > ".join([*path, here]))
            path.append(here)
            here = parent[here]
        done.update(path)

    # The sum of positions is known only where the frames neither turn nor scale.
    for address in parent:
        modules = merged[address]
        total = [0, 0, 0]
        here = address
        while "position" in modules:
            position = modules["position"]
            factor = 1000 if position["scaling"] else 1
            total = [t + position[axis] * factor for t, axis in zip(total, "xyz", strict=True)]
            if any(not INT32_MIN * 1000 <= t <= INT32_MAX * 1000 for t in total):
                text = (
                    f"the position of Point {address}, added up to its Reference Frame {here}, "
                    "exceeds what a Position Module can hold"
                )
                if whole_set:
                    _bad("16.6", text)
                remarks.append(f"unclear: {text}, unless another message turns a frame (16.6)")
                break
            here = parent.get(here, "")
            modules = merged.get(here, {})
            if "rotation" in modules or "scale" in modules:
                break


def _transform(data: bytes, whole_folio: bool, remarks: list[str]) -> tuple[dict[str, Any], bool]:
    """The Transform Layer, and whether the minimum size of Table 6-4 applies to it."""
    vector, length, body = _single_pdu(data, "Transform Layer", "8.2")
    layer: dict[str, Any] = {"vector": vector, "length": length}
    if vector != VECTOR_OTP_POINT:
        remarks.append(f"Transform PDU with Vector {vector:#06x}, ignored (8.1)")
        layer["unknown"] = [{"index": 0, "vector": vector, "length": length, "data": body.hex()}]
        return layer, False
    if length < TRANSFORM_HEADER:
        _bad("8.2", f"Transform Layer: Length {length} is shorter than its fields")
    system, timestamp, options, reserved = struct.unpack_from(">BQBI", body)
    if not 1 <= system <= MAX_SYSTEM:
        _bad("8.3", f"System Number {system} is not in 1 to {MAX_SYSTEM}")
    _ignored(options & 0x7F, "Transform Layer: Options, reserved bits", "8.5", remarks)
    _ignored(reserved, "Transform Layer: Reserved", "8.6", remarks)

    points: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    rest = body[TRANSFORM_HEADER:]
    index = 0
    while rest:
        kind, size, content, rest = _split_pdu(rest, f"Point {index}", "9.2")
        if kind == VECTOR_OTP_MODULE:
            points.append(_point(content, size, system, timestamp, index, remarks))
        else:
            remarks.append(f"Point {index}: PDU with Vector {kind:#06x}, ignored (9.1)")
            unknown.append({"index": index, "vector": kind, "length": size, "data": content.hex()})
        index += 1
    _check_repeated_addresses(points, remarks)
    full = bool(options & 0x80)
    _check_reference_frames(points, full and whole_folio, remarks)
    layer |= {
        "system_number": system,
        "timestamp": timestamp,
        "options": options,
        "full_point_set": full,
        "reserved": reserved,
        "points": points,
        "unknown": unknown,
    }
    return layer, not unknown


# --- Advertisement Messages (7.2 to 7.4, 11 to 14) ----------------------------------


def _list_pdu(data: bytes, what: str, section: str, header: int) -> tuple[int, int, bytes]:
    vector, length, body = _single_pdu(data, what, f"{section}.2")
    if vector != 0x0001:  # all three list vectors of Table A-28 have this value
        _bad(f"{section}.1", f"{what}: Vector {vector:#06x} is not the one of its list")
    if length < header:
        _bad(f"{section}.2", f"{what}: Length {length} is shorter than its fields")
    return vector, length, body


def _check_sorted(keys: list[Any], what: str, section: str, remarks: list[str]) -> None:
    for before, after in zip(keys, keys[1:], strict=False):
        if after < before:
            _bad(section, f"{what} is not sorted: {after} comes after {before}")
        if after == before:
            remarks.append(f"unclear: {what} names {after} twice ({section})")


def _request_response(data: bytes, what: str, section: str, remarks: list[str]) -> tuple[dict[str, Any], bytes]:
    """The fields which the Name and the System Advertisement Layer share, and the list."""
    vector, length, body = _list_pdu(data, what, section, 5)
    options, reserved = struct.unpack_from(">BI", body)
    _ignored(options & 0x7F, f"{what}: Options, reserved bits", f"{section}.3", remarks)
    _ignored(reserved, f"{what}: Reserved", f"{section}.4", remarks)
    layer: dict[str, Any] = {
        "vector": vector,
        "length": length,
        "options": options,
        "request_response": bool(options & 0x80),
        "reserved": reserved,
        "unknown": [],
    }
    entries = body[5:]
    if not layer["request_response"] and entries:
        remarks.append(f"{what}: the list of a request shall be empty, ignored ({section}.5)")
        layer["unknown"].append({"index": 0, "length": len(entries), "data": entries.hex()})
        entries = b""
    return layer, entries


def _module_advertisement(data: bytes, remarks: list[str]) -> dict[str, Any]:
    what = "Module Advertisement Layer"
    vector, length, body = _list_pdu(data, what, "12", 4)
    reserved, entries = _u32(body, 0), body[4:]
    _ignored(reserved, f"{what}: Reserved", "12.3", remarks)
    if not entries:
        _bad("7.4.2.1", "the List of Module Identifiers is empty")
    if len(entries) % 4:
        _bad("12.4", f"the List of Module Identifiers has {len(entries)} octets, not a multiple of 4")
    keys = [struct.unpack_from(">HH", entries, at) for at in range(0, len(entries), 4)]
    _check_sorted(keys, "the List of Module Identifiers", "12.4", remarks)
    return {
        "vector": vector,
        "length": length,
        "reserved": reserved,
        "list_of_module_identifiers": [
            {
                "manufacturer_id": manufacturer,
                "module_number": number,
                "module": MODULE_NAMES.get(number) if manufacturer == ESTA_MANUFACTURER_ID else None,
            }
            for manufacturer, number in keys
        ],
    }


def _name_advertisement(data: bytes, remarks: list[str]) -> dict[str, Any]:
    layer, entries = _request_response(data, "Name Advertisement Layer", "13", remarks)
    what = "the List of Address Point Descriptions"
    if layer["request_response"] and not entries:
        _bad("7.3.2.2", f"{what} of a response is empty")
    if len(entries) % NAME_ENTRY:
        _bad("13.5", f"{what} has {len(entries)} octets, not a multiple of {NAME_ENTRY}")
    descriptions: list[dict[str, Any]] = []
    keys: list[tuple[int, int, int]] = []
    for index, at in enumerate(range(0, len(entries), NAME_ENTRY)):
        system, group, point = struct.unpack_from(">BHI", entries, at)
        where = f"Address Point Description {index}"
        address = _address(system, group, point, where, ("7.1.2.1",) * 3)
        if (system, group, point) in keys:
            _bad("7.3.2.2", f"{where}: Address {address} is listed twice")
        keys.append((system, group, point))
        field = entries[at + 7 : at + NAME_ENTRY]
        descriptions.append(
            {
                "system_number": system,
                "group_number": group,
                "point_number": point,
                "address": address,
                "point_name": _name(field, f"{where}: Point Name", "13.5.1", False, remarks),
            }
        )
    _check_sorted(keys, what, "13.5", remarks)
    layer["list_of_address_point_descriptions"] = descriptions
    return layer


def _system_advertisement(data: bytes, remarks: list[str]) -> dict[str, Any]:
    layer, entries = _request_response(data, "System Advertisement Layer", "14", remarks)
    what = "the List of System Numbers"
    if layer["request_response"] and not entries:
        _bad("7.2.2.2", f"{what} of a response is empty")
    numbers = list(entries)
    for number in numbers:
        if not 1 <= number <= MAX_SYSTEM:
            _bad("7.1.2.1, 8.3", f"{what} holds {number}, not in 1 to {MAX_SYSTEM}")
    _check_sorted(numbers, what, "14.5", remarks)
    layer["list_of_system_numbers"] = numbers
    return layer


ADVERTISEMENTS = {
    VECTOR_OTP_ADVERTISEMENT_MODULE: ("module_advertisement", _module_advertisement),
    VECTOR_OTP_ADVERTISEMENT_NAME: ("name_advertisement", _name_advertisement),
    VECTOR_OTP_ADVERTISEMENT_SYSTEM: ("system_advertisement", _system_advertisement),
}


# --- OTP Layer (6) ------------------------------------------------------------------


def _check_size(message_type: str, total: int, check_minimum: bool = True) -> None:
    low, high = MESSAGE_SIZES[message_type]
    if total > high or (check_minimum and total < low):
        name = message_type.replace("_", " ")
        _bad("Table 6-4", f"{total} octets, a {name} message has {low} to {high}")


def _otp_layer(data: bytes, remarks: list[str]) -> dict[str, Any]:
    if data[:12] != OTP_PACKET_IDENTIFIER:
        _bad("6.1", "the OTP Packet Identifier is not valid")
    if len(data) < OTP_LAYER_SIZE:
        _bad("6", f"{len(data)} octets are too few for the OTP Layer")
    if len(data) > MAX_MESSAGE:
        _bad("6.3.1", f"{len(data)} octets, a message has at most {MAX_MESSAGE}")
    vector, length = _u16(data, 12), _u16(data, 14)
    if vector not in (VECTOR_OTP_TRANSFORM_MESSAGE, VECTOR_OTP_ADVERTISEMENT_MESSAGE):
        _bad("6.2", f"OTP Layer Vector {vector:#06x} is neither transform nor advertisement")
    footer_options, footer_length = data[16], data[17]
    _ignored(footer_options, "Footer Options", "6.4", remarks)
    if footer_length:
        _bad("6.5", f"Footer Length {footer_length}, shall be 0")
    if length != len(data) - 16:
        _bad("6.3", f"OTP Layer Length {length}, but {len(data) - 16} octets from octet 16 on")
    cid = uuid.UUID(bytes=data[18:34])
    if not cid.int:
        _bad("6.6", "the CID is all zero, which identifies no Component")
    if cid.variant != uuid.RFC_4122 or cid.version not in range(1, 6):
        remarks.append(f"unclear: CID {cid} has no variant and version of RFC 4122 (6.6)")
    page, last_page = _u16(data, 38), _u16(data, 40)
    if page > last_page:
        _bad("6.9", f"Page {page} is behind the Last Page {last_page}")
    options, reserved = data[42], _u32(data, 43)
    _ignored(options, "OTP Layer: Options", "6.10", remarks)
    _ignored(reserved, "OTP Layer: Reserved", "6.11", remarks)
    return {
        "otp_packet_identifier": data[:12].hex(),
        "vector": vector,
        "length": length,
        "footer_options": footer_options,
        "footer_length": footer_length,
        "cid": str(cid),
        "folio_number": _u32(data, 34),
        "page": page,
        "last_page": last_page,
        "options": options,
        "reserved": reserved,
        "component_name": _name(data[47:79], "Component Name", "6.12", True, remarks),
    }


def read_otp(data: bytes) -> dict[str, Any]:
    """All fields of one OTP datagram; raises Malformed where it breaks the standard.

    Keys: message_type, otp_layer, then transform_layer, or advertisement_layer and
    the layer named like the message type, then remarks. Values stay in wire units.
    Unknown PDUs and modules stand under "unknown" in the layer they belong to, each
    with its index among its neighbours, data as hex.
    """
    data = bytes(data)
    remarks: list[str] = []
    layer = _otp_layer(data, remarks)
    result: dict[str, Any] = {"message_type": "", "otp_layer": layer}
    inner = data[OTP_LAYER_SIZE:]

    if layer["vector"] == VECTOR_OTP_TRANSFORM_MESSAGE:
        result["message_type"] = "transform"
        whole_folio = layer["last_page"] == 0
        result["transform_layer"], known = _transform(inner, whole_folio, remarks)
        _check_size("transform", len(data), known)
    else:
        vector, length, body = _single_pdu(inner, "Advertisement Layer", "11.2")
        if vector not in ADVERTISEMENTS:
            _bad("11.1", f"Advertisement Layer Vector {vector:#06x} is not defined")
        if length < 4:
            _bad("11.2", f"Advertisement Layer: Length {length} is shorter than its fields")
        message_type, read = ADVERTISEMENTS[vector]
        reserved = _u32(body, 0)
        _ignored(reserved, "Advertisement Layer: Reserved", "11.3", remarks)
        result["message_type"] = message_type
        result["advertisement_layer"] = {
            "vector": vector,
            "length": length,
            "reserved": reserved,
        }
        result[f"{message_type}_layer"] = read(body[4:], remarks)
        _check_size(message_type, len(data))

    result["remarks"] = remarks
    return result
