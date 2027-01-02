# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""OpenFollow's packets and the readers of the station checks, held against readers written from the documents alone."""

from __future__ import annotations

import importlib
import itertools
import random
import re
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pythonosc.osc_message_builder import OscMessageBuilder

from openfollow.otp.server import OtpServer
from openfollow.psn.server import PsnServer
from openfollow.rttrpm.server import encode_rttrpm_packet
from tests import _blind_otp, _blind_readers
from tests._outside_packets import PACKETS

_TEST_PI = Path(__file__).resolve().parents[1] / "scripts" / "hw_validation" / "test_pi"

Said = dict[str, Any]  # what a reader says of a packet, by the names of the fields of ``Frame``


@pytest.fixture
def receivers(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    return importlib.import_module("station_check.receivers")


# --------------------------------------------------------------------------- #
# What the second readers say, in the words of the first
# --------------------------------------------------------------------------- #


class _Open(Exception):
    """The document does not say what this packet means."""


def _axes(values: dict[str, Any], prefix: str = "") -> tuple[float, ...]:
    return tuple(values[f"{prefix}{axis}"] for axis in "xyz")


def _psn(data: bytes) -> Said:
    packet = _blind_readers.read_psn(data)
    trackers = packet.get("tracker_list", [])
    if any("repeated" in part for part in (packet, *trackers)):
        raise _Open("a chunk comes twice")
    return {
        "output": "psn" if packet["packet"] == "psn_data_packet" else "psn info",
        "sequence": packet["packet_header"]["frame_id"],
        "parts": packet["packet_header"]["frame_packet_count"],
        "sender": packet.get("system_name", ""),
        "sent": packet["packet_header"]["packet_timestamp"],
        "measured": {t["tracker_id"]: t["timestamp"]["tracker_timestamp"] for t in trackers if "timestamp" in t},
        "places": {t["tracker_id"]: _axes(t["pos"], "pos_") for t in trackers if "pos" in t},
        "speeds": {t["tracker_id"]: _axes(t["speed"], "speed_") for t in trackers if "speed" in t},
        "valid": {t["tracker_id"]: t["status"]["validity"] for t in trackers if "status" in t},
        "names": {t["tracker_id"]: t["tracker_name"] for t in trackers if "tracker_name" in t},
    }


def _module(module: dict[str, Any]) -> tuple[int, int]:
    return module["manufacturer_id"], module["module_number"]


def _otp(data: bytes) -> Said:
    packet = _blind_otp.read_otp(data)
    outer = packet["otp_layer"]
    said: Said = {"output": "otp names", "sequence": outer["folio_number"], "sender": outer["component_name"]}
    said["parts"] = outer["last_page"] + 1
    if packet["message_type"] == "transform":
        layer = packet["transform_layer"]
        points = sorted(layer.get("points", []), key=lambda point: point["priority"])  # the highest counts
        modules = [(p["point_number"], m) for p in points for m in p["modules"]]
        said["output"] = "otp"
        said["systems"] = {layer.get("system_number")}
        said["sent"], said["full"] = layer.get("timestamp"), layer.get("full_point_set")
        for key, name in {"measured": "timestamp", "priorities": "priority"}.items():
            said[key] = {point["point_number"]: point[name] for point in points}
        said["points"] = {(point["group_number"], point["point_number"]) for point in points}
        said["modules"] = {_module(module) for point in points for module in point["modules"] + point["unknown"]}
        said["places"] = {
            number: tuple(value / (1e3 if module["scaling"] else 1e6) for value in _axes(module))
            for number, module in modules
            if module["module"] == "position"
        }
    elif packet["message_type"] == "name_advertisement":
        points = packet["name_advertisement_layer"]["list_of_address_point_descriptions"]
        said["names"] = {point["point_number"]: point["point_name"] for point in points}
        said["points"] = {(point["group_number"], point["point_number"]) for point in points}
        said["systems"] = {point["system_number"] for point in points}
    elif packet["message_type"] == "system_advertisement":
        said["systems"] = set(packet["system_advertisement_layer"]["list_of_system_numbers"])
    else:
        listed = packet["module_advertisement_layer"]["list_of_module_identifiers"]
        said["modules"] = {_module(module) for module in listed}
    return said


def _rttrpm(data: bytes) -> Said:
    packet = _blind_readers.read_rttrpm(data)
    positions = [
        (trackable["name"], module)
        for trackable in packet.get("packet_modules", [])
        for module in trackable["packet_modules"]
        if module["module"] == "centroid_position"
    ]
    return {
        "output": "rttrpm",
        "sequence": packet["header"]["packet_id"],
        "context": packet["header"]["context"],
        "places": {name: _axes(module) for name, module in positions},
        "latencies": {name: module["latency"] for name, module in positions},
    }


def _osc(data: bytes) -> Said:
    packet = _blind_readers.read_osc(data)
    address, _, number = packet.get("address_pattern", "").rpartition("/")
    if address != "/station-check" or not re.fullmatch("[0-9]+", number) or packet.get("type_tag_string") != ",fff":
        raise _Open("fine as OSC, but not what the checks have set up")
    return {"output": "osc", "places": {int(number): tuple(part["value"] for part in packet["arguments"])}}


_SECOND: dict[str, Callable[[bytes], Said]] = {"psn": _psn, "otp": _otp, "rttrpm": _rttrpm, "osc": _osc}


# --------------------------------------------------------------------------- #
# Packets
# --------------------------------------------------------------------------- #

_PLACES = [(-4.123, 5.75, 2.5), (0.0, -0.001, 0.0), (1234.5, -2000.0, 99.875), (5.999, 0.25, 0.125)]
_NAMES = ["Spot", "Søren", "x", "日本語"]


def _place(number: int) -> tuple[float, float, float]:
    return _PLACES[number % len(_PLACES)]


def _name(number: int) -> str:
    return f"{number} {_NAMES[number % len(_NAMES)]}"


def _openfollow(count: int) -> Iterator[tuple[str, bytes]]:
    """Every kind of packet OpenFollow sends for so many markers, enough of them split over several packets."""
    names = {number: _name(number) for number in range(1, count + 1)}
    sent: list[tuple[str, bytes]] = []
    clock = itertools.count(1_000_000, 1000).__next__
    psn = PsnServer(system_name="Stätion", name_of=names.__getitem__, clock=clock)
    psn._send = lambda data, stop_event=None: sent.append(("psn", data))  # type: ignore[method-assign]
    otp = OtpServer(system_name="Stätion", system_number=200, priority=200)
    otp._cid, otp._current_timestamp = uuid.UUID(int=1, version=4).bytes, clock  # type: ignore[method-assign]
    otp._send = lambda data, dest_ip, stop_event=None: sent.append(("otp", data))  # type: ignore[method-assign]
    markers = [psn.add_marker(number, name) for number, name in names.items()]
    for marker in markers:
        marker.set_pos(*_place(marker.marker_id))
        otp.register_marker(marker)
    psn._send_data_packet()
    psn._send_info_packet()
    otp._send_transform_packet()
    otp._send_advertisement_packets()
    yield from sent
    yield "rttrpm", encode_rttrpm_packet(4_000_000_000, markers, context=7)
    message = OscMessageBuilder("/station-check/1")
    for value in _place(1):
        message.add_arg(value, "f")
    yield "osc", message.build().dgram


def _first(receivers: ModuleType, output: str, data: bytes) -> Said:
    return vars(receivers.READERS[output](data))


def _rounded(said: Said) -> str:
    """As text, which takes a value that is no number for equal to itself."""
    places = {key: tuple(round(value, 9) for value in place) for key, place in said.get("places", {}).items()}
    whole = {**said, "places": places}
    whole.pop("at", None)
    # A field that one of them leaves out is one that the other has nothing in.
    filled = {
        what: value
        for what, value in whole.items()
        if not (value is None or value is False or value in ({}, set(), ""))
    }
    filled["parts"] = filled.get("parts", 1)
    return repr(
        sorted(
            (
                what,
                sorted(value.items())
                if isinstance(value, dict)
                else sorted(value)
                if isinstance(value, set)
                else value,
            )
            for what, value in filled.items()
        )
    )


@pytest.mark.unit
@pytest.mark.parametrize("count", [0, 1, 6, 60])
def test_openfollow_follows_the_documents_to_the_letter(receivers: ModuleType, count: int) -> None:
    places: dict[str, dict[int | str, Any]] = {output: {} for output in _SECOND}
    names: dict[str, dict[int, str]] = {output: {} for output in _SECOND}
    sent = set()
    for output, data in _openfollow(count):
        sent.add(output)
        said = _SECOND[output](data)
        assert _rounded(_first(receivers, output, data)) == _rounded(said)
        places[output] |= said.get("places", {})
        names[output] |= said.get("names", {})
        if output == "otp":
            assert _blind_otp.read_otp(data)["remarks"] == []
        elif output != "osc":
            read = _blind_readers.read_psn if output == "psn" else _blind_readers.read_rttrpm
            assert "'unknown'" not in repr(read(data))
    assert sent == set(_SECOND) - (set() if count else {"psn"})

    numbers = range(1, count + 1)
    for output, keys in {"psn": numbers, "otp": numbers, "rttrpm": map(_name, numbers), "osc": [1]}.items():
        found = places[output]
        assert found == {key: pytest.approx(_place(n), abs=1e-4) for n, key in enumerate(keys, 1)}
    assert names["psn"] == names["otp"] == {number: _name(number) for number in numbers}


@pytest.mark.unit
@pytest.mark.parametrize("label", PACKETS)
def test_both_readers_take_a_packet_from_elsewhere_for_the_same(receivers: ModuleType, label: str) -> None:
    output, data, _holds = PACKETS[label]
    assert _rounded(_first(receivers, output, data)) == _rounded(_SECOND[output](data))


# Where only one of the two refuses a packet, and the document allows both.
_ONLY_THE_FIRST = {
    "psn": r"not UTF-8"  # the document names no encoding
    r"|PSN: version"  # it does not say what a receiver does with another one
    r"|says that it holds data, not chunks",  # an empty one, where the flag says nothing
    # A receiver ignores such a layer; a sender must not use it, and a sender is what the checks look at.
    "otp": r"vector of the (transform|point) layer"
    # Left open: how the name of a point is encoded, whether a list may name something twice, and whether a point may
    # come twice with different modules.
    r"|not UTF-8|names one twice|of group \d+ comes twice",
    "rttrpm": r"the packet format",  # others are allowed, but not described
    "osc": r"$^",
}
_ONLY_THE_SECOND = {
    "psn": r"$^",
    # The first passes over what is in modules that OpenFollow does not send: rotation, frames, zones, Euler angles.
    "otp": r"\(16\.[346]\)$",
    "rttrpm": r"stands outside a trackable"  # not forbidden in so many words
    r"|module 0x22|zone|Euler order",
    "osc": r"$^",
}


def _damaged(data: bytes, chance: random.Random) -> bytes:
    found = bytearray(data)
    at = chance.randrange(len(found))
    how = chance.random()
    if how < 0.6:
        for _ in range(chance.choice((1, 1, 2))):
            at = chance.randrange(min(len(found), 160))
            found[at] = chance.choice((0, 1, 2, 3, 255, found[at] ^ 128, found[at] ^ 1, chance.randrange(256)))
    elif how < 0.75:
        del found[at:]
    elif how < 0.9:
        found[at:at] = chance.randbytes(chance.choice((1, 2, 4)))
    else:
        del found[at : at + chance.choice((1, 2, 4))]
    return bytes(found)


@pytest.mark.unit
@pytest.mark.parametrize("output", _SECOND)
def test_both_readers_refuse_the_same_damaged_packets(receivers: ModuleType, output: str) -> None:
    whole = [packet.data for packet in PACKETS.values() if packet.output == output]
    whole += [data for kind, data in _openfollow(2) if kind == output]
    chance = random.Random(1)
    read = 0
    for _ in range(4000):
        data = _damaged(chance.choice(whole), chance)
        refused: list[str] = []
        said: list[str] = []
        try:
            said.append(_rounded(_first(receivers, output, data)))
        except receivers.Unreadable as exc:
            refused.append(str(exc))
        try:
            said.append(_rounded(_SECOND[output](data)))
        except (_blind_readers.Malformed, _blind_otp.Malformed) as exc:
            refused.append(str(exc))
            only = _ONLY_THE_SECOND
        except _Open:
            continue
        else:
            only = _ONLY_THE_FIRST
        if len(refused) == 1:
            assert re.search(only[output], refused[0]), f"{refused[0]}: {data.hex()}"
        elif said:
            assert said[0] == said[1], data.hex()
            read += 1
    assert read > 100  # enough of them were still readable to say something about the values
