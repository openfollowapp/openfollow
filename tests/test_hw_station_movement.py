# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The short movement runs of the simulated devices (scripts/hw_validation/test_pi/station_check/movement.py)."""

from __future__ import annotations

import importlib
import os
import signal
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openfollow.input import shaping

pytestmark = pytest.mark.unit

_TEST_PI = Path(__file__).resolve().parents[1] / "scripts" / "hw_validation" / "test_pi"
_SPEED = 2.0
_SERIAL = "OFTEST1"
_WIDTH, _HEIGHT, _METRE = 1920, 1080, 150.0  # of the picture, and how many pixels one metre is there


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    monkeypatch.syspath_prepend(str(_TEST_PI / "pico"))
    names = ("movement", "runner", "station")
    modules = {name: importlib.import_module(f"station_check.{name}") for name in names}
    return SimpleNamespace(roles=importlib.import_module("roles"), **modules)


class _Station:
    """One whose first marker stands at (1, 5) and follows a device that is not shaped at all."""

    def __init__(self) -> None:
        self.at, self.speed, self.plane = (1.0, 5.0, 0.0), _SPEED, 0.5
        self.axes: dict[str, tuple[str, int]] = {}  # other ones than usual
        self.picture: dict[str, int] | None = {"width": _WIDTH, "height": _HEIGHT}
        self.held: list[str] = []
        self.uses = ""
        self.shaped: dict[str, Any] = {}  # what OpenFollow says of its settings
        # The controller slot of the Pico and one of another device.
        self.slot = {"port_key": "usb:1", "connected": True, "marker_id": 3, "parked": False, "effective_speed": _SPEED}
        self.slots = [self.slot | {"port_key": "usb:2", "marker_id": 1, "effective_speed": 9.0}, self.slot]
        self.devices = {_SERIAL: "usb:1", "another": "usb:2"}

    def connect(self) -> None:
        pass

    close = connect

    def busy(self, *words: str) -> tuple[int, str]:
        self.held.append(words[0])
        return 0, ""

    def get(self, _path: str) -> dict[str, str]:
        return {"state": "idle"}

    def call(self, op: str, device: str = "") -> Any:
        if op == "occupied":
            return self.uses
        assert op == "feel"
        usual = {
            "mouse3d": {"x": ("x", 1), "y": ("y", -1), "z": ("z", -1)},
            "gamepad": {"x": ("lx", 1), "y": ("ly", 1)},
            "xbox": {"x": ("lx", 1), "y": ("ly", 1)},
        }
        steer = {way: [*axis, 0.0, 1.0] for way, axis in (self.axes or usual.get(device, {})).items()}
        curve = [share / 100 for share in range(101)]
        return {
            "marker": 1, "speed": self.speed, "steer": steer, "curve": curve, "together": False, "plane": self.plane
        } | self.shaped  # fmt: skip

    def sockets(self) -> dict[str, str]:
        return self.devices

    def position(self, _marker: int) -> tuple[float, float, float]:
        return self.at

    def stats(self) -> dict[str, Any]:
        return {"system": {"output_resolution": self.picture}, "controllers": {"items": self.slots}}

    def wait_until(self, what: str, true: Callable[[], bool], _seconds: float) -> None:
        if not true():
            raise RuntimeError(what)

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        assert path == "/api/scene/project" and (body["w"], body["h"]) == (_WIDTH, _HEIGHT)
        assert {z for _x, _y, z in body["points"]} == {self.plane}  # where OpenFollow draws the ring of a marker
        return {"points": [[_WIDTH / 2 + x * _METRE, _HEIGHT - y * _METRE / 2] for x, y, _z in body["points"]]}


class _Pico:
    def __init__(self, tool: SimpleNamespace, stop_at: int | None = None) -> None:
        self.number, self.serial, self.sent = 1, _SERIAL, list[str]()
        self._tool, self._stop_at = tool, stop_at

    def do(self, command: str) -> dict[str, str]:
        if self._stop_at is not None and len(self.sent) == self._stop_at:
            self._stop_at = None
            raise self._tool.runner.Stopped
        self.sent.append(command)
        return {"device": "mouse3d", "open": "1"}

    def plug(self, device: str) -> None:
        self.do(f"plug {device}")

    def press(self, button: str, _seconds: float = 0.0) -> None:
        self.do(f"button {button} 1")
        self.do(f"button {button} 0")


@pytest.fixture
def clock(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(tool.movement, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: now[0]))
    return now


def _runs() -> list[tuple[str, str]]:
    import tomllib

    tables = tomllib.loads((_TEST_PI / "station_check/movements.toml").read_text(encoding="utf-8"))
    devices = ("mouse3d", "gamepad", "xbox", "keyboard", "pointer", "midi")
    return [(device, name) for device in devices for name in ("typical", *tables[device])]


@pytest.mark.parametrize(("device", "name"), _runs())
def test_the_device_knows_every_command_and_ends_at_rest(tool: SimpleNamespace, device: str, name: str) -> None:
    wanted = tool.movement.find(device, name)
    told = tool.movement.commands(wanted, _Station(), _SERIAL)
    times = [at for at, _ in told]
    assert times == sorted(times) and times[0] >= 0 and times[-1] <= wanted.seconds * 1000
    assert 0.5 <= wanted.seconds <= 60
    commands = [command for _, command in told]
    assert all(one != other for one, other in zip(commands, commands[1:], strict=False) if one.startswith("axis"))
    role = tool.roles.role_named(device)()
    for command in commands:
        if command not in ("plug", "unplug"):
            role.command(command.split())
            role.due()
    assert [command for command in commands if command.endswith("plug")] in ([], ["unplug", "plug"])
    if name != "typical" and device != "midi":
        assert not any(role.axes) and not role.pressed


def test_every_device_first_has_a_minute_like_in_a_show(tool: SimpleNamespace) -> None:
    runs = tool.movement.load()
    assert list(runs) == list(tool.movement.DEVICES)
    for of_device in runs.values():
        first = next(iter(of_device.values()))
        assert (first.name, first.seconds) == ("typical", 60)
        assert len({run.title for run in of_device.values()}) == len(of_device) >= 3


def _way(tool: SimpleNamespace) -> list[tuple[float, float]]:
    return list(tool.movement._ways(tool.movement.minute()))


def _typical(tool: SimpleNamespace, device: str, station: _Station | None = None) -> list[tuple[int, list[str]]]:
    told = tool.movement.commands(tool.movement.find(device, "typical"), station or _Station(), _SERIAL)
    return [(at, command.split()) for at, command in told]


def _followed(told: list[tuple[int, list[str]]], step: Callable[[dict[str, int]], tuple[float, float]]) -> list[Any]:
    """Where a marker is after every tick of 100 ms with what the device was told until then."""
    state: dict[str, int] = {}
    x = y = 0.0
    places, left = [], list(told)
    for tick in range(600):
        while left and left[0][0] <= tick * 100:
            _, (_verb, *words) = left.pop(0)
            state |= {name: int(value) for name, value in zip(words[::2], words[1::2], strict=True)}
        along, up = step(state)
        x, y = x + along * _SPEED / 10, y + up * _SPEED / 10
        places.append((x, y))
    return places


@pytest.mark.parametrize(
    ("device", "axes"),
    [
        ("mouse3d", {"x": ("x", 1), "y": ("y", -1)}),
        ("mouse3d", {"x": ("roll", 1), "y": ("pitch", 1)}),  # tilted instead of pushed
        ("gamepad", {"x": ("lx", 1), "y": ("ly", 1)}),
        ("xbox", {"x": ("rx", 1), "y": ("ry", -1)}),
    ],
)
def test_a_marker_goes_the_way_of_the_show(
    tool: SimpleNamespace, device: str, axes: dict[str, tuple[str, int]]
) -> None:
    station = _Station()
    station.axes = axes
    (x_axis, x_sign), (y_axis, y_sign) = axes["x"], axes["y"]
    told = _typical(tool, device, station)
    places = _followed(told, lambda s: (x_sign * s.get(x_axis, 0) / 1000, y_sign * s.get(y_axis, 0) / 1000))
    for (x, y), (to_x, to_y) in zip(places, _way(tool), strict=True):
        assert (x, y) == pytest.approx((to_x, to_y), abs=0.25)


_TILTED = 'map_pan_x = "none"\nmap_pan_y = "none"\nmap_pitch = "y"\nmap_roll = "x"\n'


@pytest.mark.parametrize("curve", ["linear", "square", "log"])
@pytest.mark.parametrize(
    ("device", "settings", "axes", "deadzones", "gains"),
    [
        ("gamepad", "[controller]\ndeadzone = 0.05\n", ("rx", "ry"), (0.05, 0.05), (1.0, 1.0)),
        ("xbox", "[controller]\ndeadzone = 0.3\n", ("rx", "ry"), (0.3, 0.3), (1.0, 1.0)),
        ("mouse3d", "[mouse3d]\n", ("x", "y"), (0.05, 0.05), (1.0, 1.0)),  # the defaults
        (
            "mouse3d",
            f"[mouse3d]\n{_TILTED}deadzone_roll = 0.2\ndeadzone_pitch = 0.0\nsens_roll = 2.0\nsens_pitch = 0.5\n",
            ("roll", "pitch"),
            (0.2, 0.0),
            (2.0, 0.5),
        ),
    ],
)
@pytest.mark.parametrize("together", [True, False], ids=["together", "one_by_one"])
def test_a_marker_goes_the_way_of_the_show_with_every_curve(
    tool: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    curve: str,
    device: str,
    settings: str,
    axes: tuple[str, str],
    deadzones: tuple[float, float],
    gains: tuple[float, float],
    together: bool,
) -> None:
    """OpenFollow shapes what the device is told, both axes together or, as it did before, one by one."""
    (tmp_path / "config.toml").write_text(f'{settings}curve = "{curve}"\n', encoding="utf-8")
    shape_pair, shape_axis = shaping.shape_pair, shaping.shape_axis
    if not together:
        monkeypatch.delattr(shaping, "shape_pair")
    station = _Station()
    feel = importlib.import_module("station_check.agent").Agent(tmp_path).op_feel(device)
    station.shaped = {key: feel[key] for key in ("steer", "curve", "together")}
    signs = [feel["steer"][way][1] for way in "xy"]

    def step(state: dict[str, int]) -> tuple[float, float]:
        x, y = (sign * state.get(axis, 0) / 1000 for sign, axis in zip(signs, axes, strict=True))
        if together:
            x, y = shape_pair(x, y, *deadzones, curve)
        else:
            x, y = (shape_axis(value, dead, curve) for value, dead in zip((x, y), deadzones, strict=True))
        return x * gains[0], y * gains[1]

    places = _followed(_typical(tool, device, station), step)
    for place, wanted in zip(places, _way(tool), strict=True):
        assert place == pytest.approx(wanted, abs=0.1)


def test_a_marker_that_cannot_be_that_fast_keeps_its_direction(tool: SimpleNamespace) -> None:
    station = _Station()
    station.slot["effective_speed"] = 0.2
    station.shaped = {"together": True}
    for _, words in _typical(tool, "gamepad", station):
        assert int(words[2]) ** 2 + int(words[4]) ** 2 <= 1001**2
    at, words = next((at, words) for at, words in _typical(tool, "gamepad", station) if int(words[2]) and int(words[4]))
    x, y = tool.movement.minute()[at // 100]
    assert int(words[2]) / int(words[4]) == pytest.approx(x / y, abs=0.01)


def test_a_device_the_station_gives_no_strength_says_so(tool: SimpleNamespace) -> None:
    station = _Station()
    station.shaped = {"steer": {"x": ["x", 1, 0.0, 0.0], "y": ["y", 1, 0.0, 1.0]}}
    with pytest.raises(tool.station.RigError, match="sensitivity of X is 0"):
        _typical(tool, "mouse3d", station)


def test_a_run_takes_the_axes_the_station_steers_with(tool: SimpleNamespace) -> None:
    station = _Station()
    station.axes = {"x": ("roll", -1), "y": ("pitch", 1)}

    def told(name: str) -> list[list[str]]:
        wanted = tool.movement.find("mouse3d", name)
        return [command.split() for _, command in tool.movement.commands(wanted, station, _SERIAL)]

    circle = told("circle")
    assert {(words[1], words[3]) for words in circle} == {("roll", "pitch")}
    assert int(circle[10][2]) < 0 < int(circle[0][4])  # to the right first, which is the other way here
    assert ["axis", "roll", "-400"] in told("pull")
    with pytest.raises(tool.station.RigError, match="moves no marker along Z"):
        told("lift")


def test_a_marker_that_is_slower_than_the_show_goes_as_fast_as_it_can(tool: SimpleNamespace) -> None:
    station = _Station()
    station.slot["effective_speed"] = 0.5
    values = [abs(int(words[2])) for _, words in _typical(tool, "gamepad", station)]
    assert max(values) == 1000


@pytest.mark.parametrize(("device", "marker"), [("mouse3d", 3), ("gamepad", 3), ("keyboard", 1)])
def test_a_marker_without_speed_cannot_go_that_way(tool: SimpleNamespace, device: str, marker: int) -> None:
    station = _Station()
    station.speed = station.slot["effective_speed"] = 0.0
    with pytest.raises(tool.station.RigError, match=f"marker {marker} has the speed 0"):
        _typical(tool, device, station)


@pytest.mark.parametrize(
    ("slot", "why"),
    [
        ({"marker_id": None}, "the station has no marker for the Gamepad"),
        ({"parked": True}, "marker 3 is parked"),
        ({"connected": False}, "a controller slot for the Gamepad"),
        ({"port_key": None}, "a controller slot for the Gamepad"),
    ],
)
def test_a_device_that_moves_no_marker_says_so(tool: SimpleNamespace, slot: dict[str, Any], why: str) -> None:
    station = _Station()
    station.slot |= slot
    for name in ("typical", "circle"):
        with pytest.raises((tool.station.RigError, RuntimeError), match=why):
            tool.movement.commands(tool.movement.find("gamepad", name), station, _SERIAL)
    assert tool.movement.commands(tool.movement.find("gamepad", "buttons"), station, _SERIAL)  # those do other things


def test_a_pico_whose_device_the_station_does_not_know_is_plugged_in_anew(
    tool: SimpleNamespace, clock: list[float]
) -> None:
    for known, first in ((True, ["status", "release"]), (False, ["status", "plug mouse3d"])):
        station, pico = _Station(), _Pico(tool)
        if not known:
            del station.devices[_SERIAL]
        tool.movement.play(station, pico, tool.movement.find("mouse3d", "buttons"), lambda: None)
        assert pico.sent[:2] == first


def test_keys_follow_the_way_of_the_show(tool: SimpleNamespace) -> None:
    places = _followed(
        _typical(tool, "keyboard"), lambda s: (s.get("d", 0) - s.get("a", 0), s.get("w", 0) - s.get("s", 0))
    )
    for (x, y), (to_x, to_y) in zip(places, _way(tool), strict=True):
        assert (x, y) == pytest.approx((to_x, to_y), abs=0.25)


def test_the_mouse_drags_the_marker_along_the_way_of_the_show(tool: SimpleNamespace) -> None:
    told = _typical(tool, "pointer")
    assert [words for _, words in told[:3]] == [told[0][1], ["button", "left", "1"], ["button", "left", "0"]]
    places = {at: (int(words[1]), int(words[2])) for at, words in told if words[0] == "at"}
    way = _way(tool)

    def pixel(x: float, y: float) -> tuple[float, float]:
        return _WIDTH / 2 + (1 + x) * _METRE, _HEIGHT - (5 + y) * _METRE / 2

    assert tool.movement.RANGE == tool.roles.Pointer.RANGE
    for at, place in places.items():
        seen = place[0] / 32767 * (_WIDTH - 1), place[1] / 32767 * (_HEIGHT - 1)
        assert seen == pytest.approx(pixel(*way[at // 100]) if at else pixel(0, 0), abs=1)


def test_a_fader_uses_its_whole_way(tool: SimpleNamespace) -> None:
    values = [int(words[3]) for _, words in _typical(tool, "midi")]
    assert (min(values), max(values)) == (0, 127)


@pytest.mark.parametrize("fault", ["no picture", "outside"])
def test_a_mouse_that_cannot_reach_the_marker_says_so(tool: SimpleNamespace, fault: str) -> None:
    station = _Station()
    if fault == "no picture":
        station.picture = None
    else:
        station.at = (100.0, 5.0, 0.0)
    with pytest.raises(tool.station.RigError, match="draws no picture" if fault == "no picture" else "leaves the"):
        tool.movement.commands(tool.movement.find("pointer", "drag"), station, _SERIAL)


@pytest.mark.parametrize(("device", "name"), [("mouse3d", "gone"), ("oven", "typical"), ("", "")])
def test_a_movement_run_that_is_not_there(tool: SimpleNamespace, device: str, name: str) -> None:
    with pytest.raises(ValueError, match="no such movement run"):
        tool.movement.find(device, name)


def test_a_device_that_is_not_there(tool: SimpleNamespace, tmp_path: Path) -> None:
    (tmp_path / "runs.toml").write_text('[oven.heat]\ntitle = "Heat"\nsteps = ["wait 1"]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="no such device: oven"):
        tool.movement.load(tmp_path / "runs.toml")


def test_a_run_is_played_at_its_pace(tool: SimpleNamespace, clock: list[float]) -> None:
    station, pico, begun = _Station(), _Pico(tool), list[float]()
    wanted = tool.movement.find("mouse3d", "circle")
    assert tool.movement.play(station, pico, wanted, lambda: begun.append(clock[0])) is True
    assert pico.sent[:2] == ["status", "release"] and pico.sent[-1] == "release"  # it is plugged in already
    assert (begun, clock[0]) == ([0.0], wanted.seconds)
    assert station.held == ["take", "release"]


def test_another_device_gets_time_to_be_found(tool: SimpleNamespace, clock: list[float]) -> None:
    pico, begun = _Pico(tool), list[float]()
    tool.movement.play(_Station(), pico, tool.movement.find("xbox", "triggers"), lambda: begun.append(clock[0]))
    assert pico.sent[:2] == ["status", "plug xbox"] and begun == [tool.movement.SETTLE_S]


@pytest.mark.parametrize(("device", "name"), [("mouse3d", "pull"), ("pointer", "drag"), ("keyboard", "two")])
def test_nothing_stays_pressed_wherever_it_is_stopped(
    tool: SimpleNamespace, clock: list[float], device: str, name: str
) -> None:
    wanted = tool.movement.find(device, name)
    for stop_at in range(len(tool.movement.commands(wanted, _Station(), _SERIAL)) + 2):
        station, pico = _Station(), _Pico(tool, stop_at)
        assert tool.movement.play(station, pico, wanted, lambda: None) is False
        role, is_in, grabbed = tool.roles.role_named(device)(), True, False
        for command in pico.sent[1:]:
            if command.startswith("plug") or command == "unplug":
                is_in = command != "unplug"
            else:
                role.command(command.split())
                role.due()
                grabbed = command == "button left 1" or (grabbed and command != "button right 1")
        assert is_in and not any(role.axes) and not role.pressed
        assert device != "pointer" or not grabbed, pico.sent
        assert station.held[-1] == "release"


def test_a_stop_counts_once_the_pico_got_the_command(tool: SimpleNamespace, clock: list[float]) -> None:
    pico = _Pico(tool)
    get = pico.do

    def do(command: str) -> dict[str, str]:
        if command == "button y 1" and "button y 0" not in pico.sent:
            os.kill(os.getpid(), signal.SIGTERM)
        return get(command)

    pico.do = do  # type: ignore[method-assign]
    assert tool.movement.play(_Station(), pico, tool.movement.find("gamepad", "buttons"), lambda: None) is False
    assert pico.sent[-4:] == ["button y 1", "release", "button y 1", "button y 0"]  # the help is closed again


@pytest.mark.parametrize("device", ["gamepad", "xbox"])
def test_neither_the_menu_nor_the_help_stays_open(tool: SimpleNamespace, clock: list[float], device: str) -> None:
    wanted = tool.movement.find(device, "buttons")
    for stop_at in range(3, len(tool.movement.commands(wanted, _Station(), _SERIAL)) + 2):
        pico = _Pico(tool, stop_at)
        tool.movement.play(_Station(), pico, wanted, lambda: None)
        pressed = [command.split()[1] for command in pico.sent if command.endswith(" 1")]
        assert pressed.count("y") % 2 == 0
        assert "back" not in pressed or "b" in pressed[pressed.index("back") :]


def test_a_station_in_use_is_left_alone(tool: SimpleNamespace, clock: list[float]) -> None:
    station, pico = _Station(), _Pico(tool)
    station.uses = "a gate"
    with pytest.raises(tool.station.RigError, match="in use: a gate"):
        tool.movement.play(station, pico, tool.movement.find("mouse3d", "circle"), lambda: None)
    assert pico.sent == []
