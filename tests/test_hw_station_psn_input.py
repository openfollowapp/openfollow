# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The checks of the station's PSN input, against a simulated station that receives with OpenFollow's own receiver."""

from __future__ import annotations

import contextlib
import importlib
import socket
import struct
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pypsn
import pytest

from openfollow.axes import AxisMap
from openfollow.psn import receiver as receiver_module
from tests import _blind_readers
from tests._station_screen import ball, stage, yuyv

_TEST_PI = Path(__file__).resolve().parents[1] / "scripts" / "hw_validation" / "test_pi"
_CHECKS = ("psn.input_position", "psn.input_axes", "psn.input_off", "psn.input_hdmi")


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    names = ("registry", "runner", "station", "receivers", "senders", "picture", "psn_packets", "checks.psn_input")
    return SimpleNamespace(
        **{name.rpartition(".")[2]: importlib.import_module(f"station_check.{name}") for name in names}
    )


# --------------------------------------------------------------------------- #
# The packets and their sender
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_both_readers_find_in_the_packets_what_is_said_about_them(tool: SimpleNamespace) -> None:
    for frame in tool.psn_packets.FRAMES:
        places: dict[int, Any] = {}
        for datagram in frame.datagrams:
            _blind_readers.read_psn(datagram)
            places |= tool.receivers.read_psn(datagram).places
        assert places[2] == pytest.approx(frame.place, abs=1e-6)
    assert tool.receivers.read_psn(tool.psn_packets.NAMES).names == {1: "One", 2: "Two"}


@pytest.mark.unit
def test_the_packets_hold_the_cases_a_receiver_can_stumble_over(tool: SimpleNamespace) -> None:
    frames = [[tool.receivers.read_psn(each) for each in frame.datagrams] for frame in tool.psn_packets.FRAMES]
    assert any(1 in frame.places for datagrams in frames for frame in datagrams)
    assert any(not frame.speeds for datagrams in frames for frame in datagrams)
    assert any(len(datagrams) > 1 for datagrams in frames)
    # An axis that is swapped or flipped shows only in a place with three different distances.
    assert len({abs(value) for value in tool.psn_packets.FRAMES[1].place} - {0.0}) == 3


@pytest.mark.integration
def test_the_sender_repeats_the_datagrams_as_they_are(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(5)
        monkeypatch.setattr(tool.senders, "PSN_PORT", receiver.getsockname()[1])
        monkeypatch.setattr(tool.senders, "RATE", 200)
        with tool.senders.sending_psn("127.0.0.1", "127.0.0.1", [b"one", b"two"], b"names"):
            arrived = [receiver.recv(100) for _ in range(1 + 2 * 200 + 2)]
        assert arrived == [b"names", *[b"one", b"two"] * 200, b"names", b"one"]
        receiver.setblocking(False)
        with contextlib.suppress(BlockingIOError):
            while True:
                receiver.recv(100)
        receiver.settimeout(0.05)
        with pytest.raises(TimeoutError):
            receiver.recv(100)


@pytest.mark.unit
def test_packets_that_cannot_be_sent_are_no_fault_of_openfollow(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(*_args: Any) -> None:
        raise OSError("Network is unreachable")

    monkeypatch.setattr(tool.senders, "socket", SimpleNamespace(socket=unreachable, AF_INET=0, SOCK_DGRAM=0))
    with (
        pytest.raises(tool.station.RigError, match="could not send PSN: Network is unreachable"),
        tool.senders.sending_psn("192.0.2.1", "236.10.10.10", [b"one"], b"names"),
    ):
        raise tool.station.CheckFailed("the station does not receive marker 2")


@pytest.mark.unit
def test_a_run_stopped_while_the_sender_starts_leaves_it_not_sending(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads = []

    class Interrupted(threading.Thread):
        def start(self) -> None:
            threads.append(self)
            super().start()
            raise tool.runner.Stopped("stopped by SIGTERM")

    made = SimpleNamespace(Thread=Interrupted, Event=threading.Event)
    monkeypatch.setattr(tool.senders, "threading", made)
    monkeypatch.setattr(tool.senders, "PSN_PORT", 9)
    with pytest.raises(tool.runner.Stopped), tool.senders.sending_psn("127.0.0.1", "127.0.0.1", [], b"names"):
        pass
    assert not threads[0].is_alive()


# --------------------------------------------------------------------------- #
# The checks against a simulated station, in simulated time
# --------------------------------------------------------------------------- #


def _simulated(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str = "") -> Any:
    """A station that only the test Pi sends PSN to. ``fault`` is what it does wrong."""

    class Simulated(tool.station.Station):  # type: ignore[name-defined, misc]
        def __init__(self) -> None:
            super().__init__("station", "", "")
            self.now = 100.0
            self.arriving: Sequence[bytes] = ()
            if fault == "somebody else sends marker 2":
                self.arriving = tool.psn_packets.FRAMES[0].datagrams
            self.controls: dict[int, tuple[float, ...]] = {1: (0.0, 0.0, 1.6), 2: (0.0, 0.0, 1.6)}
            self.on = True
            self.drawn: tuple[float, ...] | None = None
            self.receiver = receiver_module.PsnReceiver(ignore_ids=[1, 2])
            self.context = tool.runner.Context(self, {}, tool.runner.Rig(card=self))

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            for _ in range(max(1, round(seconds * 60))):
                self.now += 1 / 60
                for datagram in self.arriving if self.on and fault != "deaf" else ():
                    self.receiver._on_packet(pypsn.parse_psn_packet(datagram), "192.0.2.1")

        @contextlib.contextmanager
        def sending(self, here: str, group: str, datagrams: Sequence[bytes], between: bytes) -> Iterator[None]:
            assert (here, group) == ("192.0.2.1", "236.10.10.10")
            self.arriving = (*datagrams, between)
            yield
            self.arriving = ()

        def place_of(self, marker: int) -> tuple[float, ...] | None:
            if marker in self.controls:
                moved = self.receiver.get_marker(marker) if fault == "takes its own marker from PSN" else None
                return moved.pos if moved else self.controls[marker]
            received = self.receiver.get_marker(marker)
            if received is None or not (self.receiver.is_marker_online(marker) or fault == "keeps the marker"):
                return None
            x, y, z = received.pos
            return x, y, z + (0.01 if fault == "a centimetre off" else 0)

        def call(self, op: str, **values: Any) -> Any:
            if op == "network":
                elsewhere = "eth1" if fault == "another interface" else ""
                return {
                    "test_pi": "192.0.2.1", "station": "192.0.2.2", "psn_group": "236.10.10.10", "elsewhere": elsewhere,
                }  # fmt: skip
            if op == "osc":
                for address, *place in values["messages"]:  # OSC carries them in 32 bits
                    if (marker := int(address.rpartition("/")[2])) in self.controls:
                        self.controls[marker] = struct.unpack("<3f", struct.pack("<3f", *place))
                return None
            assert op == "http"
            path, body = values["path"], values.get("body")
            if path.startswith("/api/paths/marker/"):
                if fault == "broken":
                    raise tool.station.StationError("http: HTTP Error 500: Internal Server Error")
                place = self.place_of(int(path.rpartition("/")[2]))
                if place is None:
                    raise tool.station.StationError("http: HTTP Error 404: Not Found")
                return dict(zip("xyz", place, strict=True))
            if path == "/api/scene/project":
                return {"points": [self.at(place) for place in body["points"]]}
            return self.save(path, body)

        def save(self, path: str, body: dict[str, Any]) -> None:
            if path == "/api/markers/selection":
                assert body == {"changes": {"2": "view"}}
                if fault != "keeps control":
                    del self.controls[2]
                self.receiver.set_ignore_ids(set() if fault == "takes its own marker from PSN" else set(self.controls))
            elif path == "/api/config/psn":
                names = ("up", "swap_xy", "flip_x", "flip_y", "flip_z")
                chosen = AxisMap.from_settings(*(body["psn_axes_" + name] for name in names))
                if fault == "sends its axes instead of undoing them":
                    forth = [chosen.to_wire(axis) for axis in ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))]
                    chosen = AxisMap(tuple((row.index(sum(row)), sum(row)) for row in forth))  # type: ignore[arg-type]
                if fault != "axes ignored":
                    self.receiver.set_axes(chosen)
            else:
                assert path == "/api/config/features"
                if not body["psn_input"] and fault == "stays on":
                    return
                self.on = body["psn_input"] and fault != "stays off"
                self.receiver.set_enabled(self.on)
                if fault == "comes back":
                    self.on = True

        # -- the capture card

        def at(self, place: Sequence[float]) -> tuple[float, float]:
            return 960.3 - 90 * place[0], 700.6 - 60 * place[1] - 80 * place[2]

        def next(self) -> Any:
            image = stage()
            place = self.place_of(2)
            if fault == "shows the place before":
                self.drawn, place = place, self.drawn
            if place is not None and fault != "draws no marker":
                x, y = self.at(place)
                ball(image, x + (4 if fault == "four pixels off" else 0), y, (255, 255, 0), 14)
            return tool.picture.Picture(yuyv(image))

    station = Simulated()
    clock = SimpleNamespace(monotonic=station.monotonic, sleep=station.sleep)
    for module in (receiver_module, tool.station, tool.psn_input):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(tool.psn_input, "sending_psn", station.sending)
    return station


@pytest.mark.unit
@pytest.mark.parametrize("name", _CHECKS)
def test_an_input_check_passes_openfollows_receiver(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    station = _simulated(tool, monkeypatch)
    tool.registry.load_checks()[name].run(station.context)
    assert not station.context.fresh  # marker 2 belongs to no controller any more
    assert station.on


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "fault", "reason"),
    [
        *((name, "deaf", "the station does not receive marker 2") for name in _CHECKS[:3]),
        (
            "psn.input_position",
            "a centimetre off",
            "on the floor: marker 2 is at 3.250, 1.500, 0.010, not 3.250, 1.500, 0.000",
        ),
        (
            "psn.input_position",
            "takes its own marker from PSN",
            "PSN moved marker 1, which the station controls itself",
        ),
        ("psn.input_position", "keeps the marker", "the end of marker 2, .* did not happen within 3 s"),
        ("psn.input_position", "broken", "HTTP Error 500"),
        ("psn.input_position", "keeps control", "the station still controls marker 2, which it is only to view"),
        ("psn.input_axes", "axes ignored", "with up y_toward_audience: marker 2 is at"),
        ("psn.input_axes", "sends its axes instead of undoing them", "with up y_toward_audience: marker 2 is at"),
        ("psn.input_off", "stays on", "PSN input off did not happen"),
        ("psn.input_off", "comes back", "marker 2 came back while PSN input was off"),
        ("psn.input_off", "stays off", "PSN input on again did not happen"),
        ("psn.input_hdmi", "draws no marker", "marker 2 upstage left, on the floor is not on HDMI"),
        ("psn.input_hdmi", "deaf", "marker 2 upstage left, on the floor is not on HDMI"),
        ("psn.input_hdmi", "shows the place before", "marker 2 upstage left, on the floor is not on HDMI"),
        ("psn.input_hdmi", "four pixels off", "marker 2 upstage left, on the floor is on HDMI at"),
    ],
)
def test_an_input_check_finds(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, fault: str, reason: str
) -> None:
    station = _simulated(tool, monkeypatch, fault)
    with pytest.raises(tool.station.CheckFailed, match=reason):
        tool.registry.load_checks()[name].run(station.context)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        (
            "somebody else sends marker 2",
            "another device on the network sends marker 2 over PSN, at 3.250, 1.500, 0.000",
        ),
        ("another interface", "receives on another interface"),
    ],
)
def test_what_the_test_setup_lacks_is_no_fault_of_openfollow(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str, reason: str
) -> None:
    station = _simulated(tool, monkeypatch, fault)
    with pytest.raises(tool.station.RigError, match=reason):
        tool.registry.load_checks()["psn.input_position"].run(station.context)
