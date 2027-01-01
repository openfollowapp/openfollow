# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The checks of the station's OSC input, against a simulated station that receives with OpenFollow's own adapter."""

from __future__ import annotations

import contextlib
import importlib
import math
import socket
import struct
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pythonosc.osc_bundle import OscBundle
from pythonosc.osc_packet import OscPacket

from openfollow.osc import input as input_module
from openfollow.osc.service import OscService

_TEST_PI = Path(__file__).resolve().parents[1] / "scripts" / "hw_validation" / "test_pi"
_CHECKS = ("position", "refused", "commands", "burst", "senders")
_HERE, _STATION = "192.0.2.1", "192.0.2.2"


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    names = ("registry", "runner", "station", "senders", "osc_packets", "checks.osc_input")
    return SimpleNamespace(
        **{name.rpartition(".")[2]: importlib.import_module(f"station_check.{name}") for name in names}
    )


# --------------------------------------------------------------------------- #
# The packets and their sender
# --------------------------------------------------------------------------- #


def _read(packet: bytes) -> dict[str, list[Any]]:
    return {timed.message.address: list(timed.message) for timed in OscPacket(packet).messages}


@pytest.mark.unit
def test_the_packets_say_what_is_said_about_them(tool: SimpleNamespace) -> None:
    for title, packet, places in tool.osc_packets.MOVES:
        wanted = {
            f"/marker/{marker}{suffix}": numbers
            for marker, place in places.items()
            for suffix, numbers in (
                [("", list(place))]
                if None not in place and "axes" not in title
                else [(f"/{axis}", [value]) for axis, value in zip("xyz", place, strict=True) if value is not None]
            )
        }
        read = _read(packet)
        assert read.keys() == wanted.keys(), title
        for address, numbers in wanted.items():
            assert read[address] == pytest.approx(numbers, abs=1e-6), title


@pytest.mark.unit
def test_the_packets_hold_the_cases_a_receiver_can_stumble_over(tool: SimpleNamespace) -> None:
    packets = tool.osc_packets
    bundles = [OscBundle(move.packet) for move in packets.MOVES if move.packet.startswith(b"#bundle")]
    assert min(bundle.timestamp for bundle in bundles) < 1.8e9 < 2e9 < max(bundle.timestamp for bundle in bundles)
    assert any(isinstance(part, OscBundle) for bundle in bundles for part in bundle)
    refused = dict(packets.REFUSED)
    assert len(refused) == len(packets.REFUSED)
    assert math.isnan(_read(refused["not a number"])["/marker/2"][1])
    assert _read(refused["infinity"]) == {"/marker/2/y": [math.inf]}
    assert _read(refused["X beyond 10 km"])["/marker/2"][0] == 10001
    assert _read(refused["true as X"]) == {"/marker/2/x": [True]}


@pytest.mark.integration
def test_the_sender_sends_the_packets_as_they_are_and_in_order(tool: SimpleNamespace) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(5)
        with tool.senders.OscSender("127.0.0.1", "127.0.0.1", receiver.getsockname()[1]) as sender:
            sender.send(b"one", b"")
            sender.send(b"three")
            arrived = [receiver.recvfrom(100) for _ in range(3)]
    assert [data for data, _ in arrived] == [b"one", b"", b"three"]
    assert len({address for _, address in arrived}) == 1


@pytest.mark.unit
def test_a_group_gets_its_packets_from_the_interface_the_station_is_reached_on(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Any] = []
    options: list[Any] = []
    made = SimpleNamespace(
        setsockopt=lambda *option: options.append(option), sendto=lambda *what: sent.append(what), close=lambda: None
    )
    names = {name: getattr(socket, name) for name in ("AF_INET", "SOCK_DGRAM", "IPPROTO_IP", "IP_MULTICAST_IF")}
    monkeypatch.setattr(
        tool.senders, "socket", SimpleNamespace(socket=lambda *_: made, inet_aton=socket.inet_aton, **names)
    )
    with tool.senders.OscSender(_HERE, _STATION, 8765) as sender:
        sender.send(b"one")
        sender.send(b"two", group="239.20.20.21")
    assert sent == [(b"one", (_STATION, 8765)), (b"two", ("239.20.20.21", 8765))]
    assert options == [(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(_HERE))]


@pytest.mark.unit
def test_packets_that_cannot_be_sent_are_no_fault_of_openfollow(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(*_args: Any) -> None:
        raise OSError("Network is unreachable")

    with tool.senders.OscSender("127.0.0.1", "127.0.0.1", 9) as sender:
        sender._socket.close()
        sender._socket = SimpleNamespace(sendto=unreachable, close=lambda: None)
        with pytest.raises(tool.station.RigError, match="could not send OSC: Network is unreachable"):
            sender.send(b"one")


# --------------------------------------------------------------------------- #
# The checks against a simulated station, in simulated time
# --------------------------------------------------------------------------- #


class _Motion:
    def __init__(self) -> None:
        self.samples: dict[int, list[tuple[float, ...]]] = {1: [], 2: []}

    def of(self, marker: int) -> list[tuple[float, ...]]:
        return self.samples[marker]


def _simulated(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str = "") -> Any:
    """A station with OpenFollow's ``OscMarkerAdapter``. ``fault`` is what it does wrong."""

    class Simulated(tool.station.Station):  # type: ignore[name-defined, misc]
        def __init__(self) -> None:
            super().__init__("station", "", "")
            self.now, self.frames = 100.0, 0
            self.places: dict[int, tuple[float, ...]] = {1: (0.0, 0.0, 1.6), 2: (0.0, 0.0, 1.6)}
            self.parked: set[int] = set()
            self.profiles: dict[int, str] = {}
            self.osc = {"port": 8765, "enabled": True, "allowed_sender_ips": ["127.0.0.1", _HERE]}
            self.osc["multicast_group"] = ""
            self.motion: _Motion | None = None
            self.late: list[bytes] = []
            self.dropped = 7  # since the station started
            self.count = 0
            service = OscService()
            monkeypatch.setattr(service, "start_listener", lambda *_args, **_kwargs: None)
            self.adapter = input_module.OscMarkerAdapter(service, clock=self.monotonic)
            self.adapter.start()
            self.give = service._dispatcher.call_handlers_for_packet
            self.context = tool.runner.Context(self, {}, tool.runner.Rig())

        # -- its time and its frames

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            for _ in range(max(1, round(seconds * 60))):
                self.now += 1 / 60
                self.frame()

        def frame(self) -> None:
            if fault == "slow frames in a burst" and self.motion is not None and int(self.now * 60) % 2:
                return
            self.frames += 1
            for marker, parked in self.adapter.flush_parks():
                targets = {1, 2} if marker is None else {marker} & ({2, 3} if fault == "parks marker 3" else {1, 2})
                self.parked = self.parked | targets if parked else self.parked - targets
            for marker, profile in self.adapter.flush_profiles() if fault != "no profiles" else ():
                for each in (1, 2) if marker is None else (marker,) if marker in (1, 2) else ():
                    self.profiles[each] = profile
            for marker, axes in self.adapter.flush_updates().items():
                if marker not in self.places or (fault == "a parked marker stays" and marker in self.parked):
                    continue
                x, y, z = (axes.get(name, was) for name, was in zip("xyz", self.places[marker], strict=True))
                self.places[marker] = x, y, z + (0.01 if fault == "a centimetre off" else 0)
                if fault == "a single axis resets the others" and len(axes) == 1:
                    self.places[marker] = axes.get("x", 0.0), axes.get("y", 0.0), axes.get("z", 0.0)
            if self.motion is not None and fault != "stands still in a burst":
                for marker, place in self.places.items():
                    self.motion.samples[marker].append((self.now, *place))

        # -- what arrives

        def arrive(self, packet: bytes, sender: str, group: str = "") -> None:
            allowed = self.osc["allowed_sender_ips"]
            if not (self.osc["enabled"] or fault == "stays on"):
                return
            if allowed and sender not in allowed and fault != "lets anybody in":
                return
            if group != self.osc["multicast_group"] and group and fault != "any group":
                return
            if group and fault == "deaf to the group":
                return
            if fault == "hears nobody without a list" and not allowed:
                return
            if fault == "hears only the group" and self.osc["multicast_group"] and not group:
                return
            if (
                fault == "deaf"
                or (fault == "goes deaf" and self.motion is not None)
                or (fault == "deaf to bundles" and packet.startswith(b"#bundle"))
            ):
                return
            if fault == "dies of damage" and len(packet) % 4:
                self.give = lambda *_: []
            if fault == "takes true for a number" and b",T" in packet:
                packet = tool.osc_packets.MOVES[0].packet
            if fault == "fills up a short message" and packet.startswith(b"/marker/2\0\0\0,fff") and len(packet) == 28:
                packet += bytes(4)
            if fault == "leaves a character out" and b",cfff" in packet:
                packet = packet.replace(b",cfff\0\0\0", b",fff\0\0\0\0")[:32]
            if fault == "out of order" and self.motion is not None:
                self.count += 1
                if 600 < self.count <= 660:
                    self.late.append(packet)
                    return
                if self.count == 780:
                    for each in self.late:
                        self.give(each, (sender, 50000))
                    return
            if fault == "takes any profile" and packet in tool.osc_packets.NO_PROFILES:
                packet = tool.osc_packets.PROFILES[1].packet
            if (
                fault in ("no room", "hardly any room")
                and self.motion is not None
                and self.count < (108 if fault == "hardly any room" else 109)
            ):
                self.count += 1
                self.dropped += 1
                return
            self.give(packet, (sender, 50000))

        # -- what the checks ask

        def call(self, op: str, **values: Any) -> Any:
            if op == "network":
                return {"test_pi": _HERE, "station": _STATION, "psn_group": "236.10.10.10", "elsewhere": ""}
            if op == "osc":
                for address, *place in values["messages"]:
                    data = address.encode() + bytes(4 - len(address) % 4) + b",fff\0\0\0\0" + struct.pack(">3f", *place)
                    self.arrive(data, "127.0.0.1")
                return None
            if op == "udp_drops":
                assert values == {"port": 8765}
                return self.dropped
            assert op == "http"
            path, body = values["path"], values.get("body")
            if path.startswith("/api/paths/marker/"):
                return dict(zip("xyz", self.places[int(path.rpartition("/")[2])], strict=True))
            if path == "/api/config/osc":
                self.osc |= body or {}
                if fault == "stays off" and body == {"enabled": True}:
                    self.osc["enabled"] = False
                return dict(self.osc)
            if path == "/api/config":
                shown = {str(marker): each for marker, each in self.profiles.items() if each != "off"}
                return {"parked_marker_ids": sorted(self.parked), "marker_prediction_profiles": shown}
            assert path == "/api/stats"
            items = [{"controller_index": n - 1, "parked": n in self.parked} for n in (1, 2)]
            if fault == "saves a park only":
                items[1]["parked"] = False
            return {
                "playback": {"frame_count_total": self.frames}, "timestamp": self.now, "controllers": {"items": items},
            }  # fmt: skip

        @contextlib.contextmanager
        def track(self, *markers: int) -> Iterator[_Motion]:
            assert markers == (1, 2)
            self.motion = motion = _Motion()
            self.frame()
            yield motion
            self.motion = None

    station = Simulated()

    class Sender:
        def __init__(self, here: str, to: str, port: int) -> None:
            assert (here, to, port) == (_HERE, _STATION, 8765)

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: object) -> None: ...

        def send(self, *packets: bytes, group: str = "") -> None:
            for packet in packets:
                station.arrive(packet, _HERE, group)

    clock = SimpleNamespace(monotonic=station.monotonic, sleep=station.sleep)
    for module in (tool.station, tool.osc_input):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(tool.osc_input, "OscSender", Sender)
    return station


@pytest.mark.unit
@pytest.mark.parametrize("name", _CHECKS)
def test_an_input_check_passes_openfollows_adapter(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    station = _simulated(tool, monkeypatch)
    tool.registry.load_checks()[f"osc.input_{name}"].run(station.context)
    assert station.context.fresh == (name not in ("commands", "senders"))


@pytest.mark.unit
def test_a_burst_may_lose_one_message_in_a_hundred(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    station = _simulated(tool, monkeypatch, "hardly any room")
    tool.registry.load_checks()["osc.input_burst"].run(station.context)
    assert station.context.values["dropped"] == 108


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "fault", "reason"),
    [
        ("position", "deaf", "three numbers: marker 2 is at 0.000, 0.000, 1.600, not 3.250, 1.500, 0.500"),
        ("position", "a centimetre off", "three numbers: marker 2 is at 3.250, 1.500, 0.510"),
        ("position", "a single axis resets the others", "X alone: marker 2 is at 2.750, 0.000, 0.000"),
        ("position", "deaf to bundles", "both markers in a bundle: marker 1 is at"),
        ("refused", "takes true for a number", "true instead of numbers: marker 2 went from"),
        ("refused", "fills up a short message", "the first 28 bytes of a message: marker 2 went from"),
        ("refused", "leaves a character out", "a character before the numbers: marker 2 went from"),
        ("refused", "dies of damage", "the message after noise|the message after the first 1 bytes"),
        ("refused", "deaf", "the message after true instead of numbers: marker 1 is at"),
        ("commands", "a parked marker stays", "parked, and moved over OSC: marker 2 is at"),
        ("commands", "parks marker 3", "marker 3 parked: the station has"),
        ("commands", "saves a park only", "parked: the station has .*False"),
        ("commands", "deaf", "parked: the station has"),
        ("burst", "slow frames in a burst", "the frame clock made .* steps a second during the burst"),
        ("burst", "out of order", "marker 1 jumped back by 0.[0-9]+ m"),
        ("burst", "stands still in a burst", "marker 1 was seen in 0 places"),
        ("burst", "no room", "had no room for 109 of 10800 messages"),
        ("burst", "goes deaf", "after the burst: marker 1 is at"),
        ("senders", "lets anybody in", "not among the allowed senders: marker 2 follows"),
        ("senders", "any group", "follows a multicast group that is not set"),
        ("senders", "deaf to the group", "sent to the multicast group: marker 2 does not follow"),
        ("senders", "stays on", "OSC input off: marker 2 follows"),
        ("senders", "deaf", "allowed: marker 2 does not follow"),
        ("senders", "hears nobody without a list", "any sender allowed: marker 2 does not follow"),
        (
            "senders",
            "hears only the group",
            "sent to the station alone, with a multicast group: marker 2 does not follow",
        ),
        ("senders", "stays off", "OSC input on again: marker 2 does not follow"),
        ("commands", "takes any profile", "then only what is no profile: the station has"),
        ("commands", "no profiles", "prediction fast: the station has"),
    ],
)
def test_an_input_check_finds(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, fault: str, reason: str
) -> None:
    station = _simulated(tool, monkeypatch, fault)
    with pytest.raises(tool.station.CheckFailed, match=reason):
        tool.registry.load_checks()[f"osc.input_{name}"].run(station.context)
