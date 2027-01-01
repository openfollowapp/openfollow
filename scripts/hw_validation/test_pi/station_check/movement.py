# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Play the short movement runs of ``movements.toml`` on a simulated device, to see what the station makes of them."""

from __future__ import annotations

import bisect
import csv
import functools
import itertools
import math
import time
import tomllib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import hand
from .runner import Pico, Stopped, stop_on_signals
from .station import RigError, Station

FILE = Path(__file__).with_name("movements.toml")
# How fast a marker went along X and Y in a show, in m/s, ten times a second. Anonymised, at rest at both ends.
MINUTE = Path(__file__).with_name("typical_minute.csv")
MINUTE_TICK_MS = 100
DEVICES = {
    "mouse3d": "3D Mouse",
    "gamepad": "Gamepad",
    "xbox": "Xbox controller",
    "keyboard": "Keyboard",
    "pointer": "Mouse",
    "midi": "MIDI controller",
}
TYPICAL = "typical"
MARKER = "marker-"  # before x, y or z: whichever axis moves a marker that way on this station
TICK_MS = 50  # between two commands of a movement; the answer to one takes the Pico about 20
PAUSE_MS = 250  # after a button
GRAB_MS, DROP_MS = 700, 360  # longer than the second click of a double one may take
SLOT_S = 10.0  # until OpenFollow has given it a slot, at most
SETTLE_S = 2.5  # until OpenFollow, which looks every 1.5 s, has found a device that was plugged in
RANGE = 32767  # Pointer.RANGE of the Pico
MINUTES = 3  # the station is held for, at most

Steps = Iterator[tuple[int, str]]  # the milliseconds from the beginning, and a command for the Pico


@dataclass(frozen=True)
class Movement:
    device: str
    name: str
    title: str
    steps: tuple[str, ...]

    @property
    def seconds(self) -> float:
        return sum(_length(step.split()) for step in self.steps) / 1000


def _length(words: Sequence[str]) -> int:
    fixed = {"grab": GRAB_MS, "drop": DROP_MS, TYPICAL: len(minute()) * MINUTE_TICK_MS}
    if words[0] in ("wait", "swing", "circle", "fade", "drag"):
        return int(words[-1])
    return int(words[-1]) + PAUSE_MS if words[0] == "press" else fixed.get(words[0], 0)


def load(path: Path = FILE) -> dict[str, dict[str, Movement]]:
    """The movement runs of each device by name, the typical minute first."""
    tables = tomllib.loads(path.read_text(encoding="utf-8"))
    runs: dict[str, dict[str, Movement]] = {}
    for device in DEVICES:
        what = "fader movement" if device == "midi" else "movement"
        runs[device] = {TYPICAL: Movement(device, TYPICAL, f"A minute of typical {what}", (TYPICAL,))}
        for name, table in tables.pop(device, {}).items():
            runs[device][name] = Movement(device, name, table["title"], tuple(table["steps"]))
    if tables:
        raise ValueError(f"{path}: no such device: {', '.join(tables)}; there are {', '.join(DEVICES)}")
    return runs


def find(device: str, name: str) -> Movement:
    movement = load().get(device, {}).get(name)
    if movement is None:
        raise ValueError(f"no such movement run: {device} {name}")
    return movement


@functools.cache
def minute() -> list[tuple[float, float]]:
    with MINUTE.open(encoding="utf-8", newline="") as file:
        return [(float(row["x"]), float(row["y"])) for row in csv.DictReader(file)]


def _ways(speeds: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """Where a marker is after each tick, from where it began."""
    seconds = MINUTE_TICK_MS / 1000
    return [
        (x * seconds, y * seconds)
        for x, y in itertools.accumulate(speeds, lambda way, speed: (way[0] + speed[0], way[1] + speed[1]))
    ]


# -- what the devices have to do for the typical minute --------------------------------


def _feel(station: Station, device: str, serial: str) -> dict[str, Any]:
    """How ``device``, which is on the station with ``serial``, moves its marker there, and which one that is."""
    feel: dict[str, Any] = station.call("feel", device=device)
    if device not in ("mouse3d", "gamepad", "xbox"):
        return feel  # those move the marker that is selected, at first the first one
    slot: dict[str, Any] = {}

    def has_slot() -> bool:
        socket = station.sockets().get(serial)
        slots = station.stats()["controllers"]["items"]
        slot.update(next((each for each in slots if each["connected"] and each["port_key"] == socket), {}))
        return socket is not None and bool(slot)

    station.wait_until(f"a controller slot for the {DEVICES[device]}", has_slot, SLOT_S)
    if slot["marker_id"] is None:
        raise RigError(f"the station has no marker for the {DEVICES[device]}, give its controller slot one")
    if slot["parked"]:
        raise RigError(f"marker {slot['marker_id']} is parked, so the {DEVICES[device]} does not move it")
    return feel | {"marker": slot["marker_id"], "speed": slot["effective_speed"]}


def _steering(feel: dict[str, Any], direction: str) -> tuple[str, int, float, float]:
    """The axis of the Pico that moves a marker along X, Y or Z here, its sign, its deadzone and its sensitivity."""
    found: tuple[str, int, float, float] | None = feel["steer"].get(direction)
    if found is None:
        raise RigError(f"with this device the station moves no marker along {direction.upper()}")
    return found


def _travel(curve: Sequence[float], share: float) -> float:
    """How much of the travel past the deadzone gives this share of the speed."""
    above = bisect.bisect_left(curve, min(share, curve[-1]))
    if above == 0:
        return 0.0
    below = curve[above - 1]
    return (above - 1 + (min(share, curve[-1]) - below) / (curve[above] - below)) / (len(curve) - 1)


def _pushed(feel: dict[str, Any], x: float, y: float) -> tuple[float, float]:
    """The deflections that OpenFollow shapes into these speeds along X and Y, the other way round than it does."""
    _, _, dead_x, gain_x = _steering(feel, "x")
    _, _, dead_y, gain_y = _steering(feel, "y")
    x, y = x / feel["speed"] / gain_x, y / feel["speed"] / gain_y
    curve, length = feel["curve"], math.hypot(x, y)
    if length == 0:
        return 0.0, 0.0
    if not feel["together"]:
        x, y = (math.copysign(_travel(curve, abs(share)), share) for share in (x, y))
    else:
        travel = _travel(curve, length)
        if dead_x == dead_y:
            edge = dead_x * length / max(abs(x), abs(y))  # how far out the square deadzone ends in this direction
            travel = edge + travel * (1 - edge)
            return x / length * travel, y / length * travel
        x, y = x / length * travel, y / length * travel
    return (
        math.copysign(dead_x + abs(x) * (1 - dead_x), x) if x else 0.0,
        math.copysign(dead_y + abs(y) * (1 - dead_y), y) if y else 0.0,
    )


def _steered(feel: dict[str, Any]) -> Steps:
    """Deflections that make a marker as fast as in the show, with the speed and the curve this station has."""
    ways = [_steering(feel, direction) for direction in "xy"]
    for (_, _, _, gain), name in zip(ways, "XY", strict=True):
        if gain <= 0:
            raise RigError(f"the sensitivity of {name} is 0 on this station")
    for tick, speeds in enumerate(minute()):
        pushed = zip(ways, _pushed(feel, *speeds), strict=True)
        told = [f"{axis} {round(1000 * sign * deflection)}" for (axis, sign, _, _), deflection in pushed]
        yield tick * MINUTE_TICK_MS, f"axis {' '.join(told)}"


def _typed(feel: dict[str, Any]) -> Steps:
    """A key is held while the marker, which has only one speed, is behind the one of the show."""
    step = feel["speed"] * MINUTE_TICK_MS / 1000
    is_at, held = [0.0, 0.0], ["", ""]
    for tick, wanted in enumerate(_ways(minute())):
        for axis, keys in enumerate(("da", "ws")):
            behind = wanted[axis] - is_at[axis]
            # Half a tick is as near as it gets; a held key goes on until then, another one waits for a whole one.
            least = step / 2 if held[axis] else max(step, 0.1)
            key = "" if abs(behind) < least else keys[behind < 0]
            if key != held[axis]:
                for name, down in ((held[axis], 0), (key, 1)):
                    if name:
                        yield tick * MINUTE_TICK_MS, f"button {name} {down}"
                held[axis] = key
            if key:
                is_at[axis] += math.copysign(step, behind)


def _faded() -> Steps:
    """The way across the stage as the way of a fader."""
    way = [x for x, _ in _ways(minute())]
    least, most = min(way), max(way)
    for tick, x in enumerate(way):
        yield tick * MINUTE_TICK_MS, f"cc 1 1 {round((x - least) / (most - least) * 127)}"


# -- steps ---------------------------------------------------------------------------


class _Mouse:
    """Names places on the screen by where they are on the stage, from the marker it grabs."""

    def __init__(self, station: Station) -> None:
        feel = station.call("feel", device="pointer")
        self._station, self._marker, self._plane = station, feel["marker"], feel["plane"]
        self._from = station.position(self._marker)
        self._screen = station.stats()["system"]["output_resolution"]
        if self._screen is None:
            raise RigError("the station draws no picture, so the mouse cannot find a marker")
        self.at = (0.0, 0.0)

    def places(self, ways: Sequence[tuple[float, float]]) -> list[str]:
        """The commands that point at these places, in metres from where the marker was; at its ground circle."""
        width, height = self._screen["width"], self._screen["height"]
        body = {
            "w": width,
            "h": height,
            "points": [[self._from[0] + x, self._from[1] + y, self._plane] for x, y in ways],
        }
        commands = []
        for seen in self._station.post("/api/scene/project", body)["points"]:
            if seen is None or not (0 <= seen[0] < width and 0 <= seen[1] < height):
                raise RigError(f"the way of marker {self._marker} leaves the picture, so the mouse cannot drag it")
            commands.append(f"at {round(seen[0] / (width - 1) * RANGE)} {round(seen[1] / (height - 1) * RANGE)}")
        self.at = ways[-1]
        return commands


def _ticks(length_ms: int, tick_ms: int = TICK_MS) -> list[tuple[int, float]]:
    """When something happens in a movement of this length, and which part of it is done then."""
    count = max(1, length_ms // tick_ms)
    return [(tick * length_ms // count, tick / count) for tick in range(1, count + 1)]


def _step(words: list[str], device: str, feel: Callable[[], dict[str, Any]]) -> Steps:
    """One step that needs more than one command, or a look at the station."""
    verb, *values = words
    signs = {}
    if verb in ("swing", "circle", "axis"):
        for at, name in enumerate(values):
            if name.startswith(MARKER):
                axis, signs[at], *_ = _steering(feel(), name.removeprefix(MARKER))
                values[at] = axis
    if verb == "axis":
        pairs = [f"{values[at]} {signs.get(at, 1) * int(values[at + 1])}" for at in range(0, len(values), 2)]
        yield 0, f"axis {' '.join(pairs)}"
    elif verb == "press":
        yield 0, f"button {values[0]} 1"
        yield int(values[1]), f"button {values[0]} 0"
    elif verb == "swing":
        for at, done in _ticks(int(values[2])):
            yield at, f"axis {values[0]} {round(signs.get(0, 1) * int(values[1]) * math.sin(math.tau * done))}"
    elif verb == "circle":
        size, length = int(values[2]), int(values[3])
        for at, done in _ticks(length)[:-1]:
            right, up = (round(abs(size) * turned(math.tau * done)) for turned in (math.sin, math.cos))
            right *= signs.get(0, 1) * (1 if size > 0 else -1)
            yield at, f"axis {values[0]} {right} {values[1]} {signs.get(1, 1) * up}"
        yield length, f"axis {values[0]} 0 {values[1]} 0"
    elif verb == "fade":
        begin, end = int(values[2]), int(values[3])
        for at, done in _ticks(int(values[4])):
            yield at, f"cc {values[0]} {values[1]} {round(begin + (end - begin) * done)}"
    elif device == "midi":
        yield from _faded()
    else:
        known = feel()
        if known["speed"] <= 0:
            raise RigError(f"marker {known['marker']} has the speed 0 on this station")
        yield from _typed(known) if device == "keyboard" else _steered(known)


def _pointed(words: list[str], mouse: _Mouse) -> Steps:
    verb, *values = words
    if verb in ("grab", TYPICAL):
        yield 0, mouse.places([(0.0, 0.0)])[0]
        yield 300, "button left 1"
        yield 360, "button left 0"
    if verb == "drop":
        yield 0, "button right 1"
        yield 60, "button right 0"
    elif verb == "drag":
        x, y = mouse.at
        to_x, to_y, ticks = float(values[0]), float(values[1]), _ticks(int(values[2]))
        ways = [(x + (to_x - x) * done, y + (to_y - y) * done) for _, done in ticks]
        yield from ((at, place) for (at, _), place in zip(ticks, mouse.places(ways), strict=True))
    elif verb == TYPICAL:
        ways = [way for tick, way in enumerate(_ways(minute())) if tick * MINUTE_TICK_MS >= GRAB_MS]
        for tick, place in enumerate(mouse.places(ways)):
            yield GRAB_MS + tick * MINUTE_TICK_MS, place


def commands(movement: Movement, station: Station, serial: str) -> list[tuple[int, str]]:
    """Everything the Pico with this serial number is told, and when, without what would change nothing."""
    told: list[tuple[int, str]] = []
    feel = functools.cache(lambda: _feel(station, movement.device, serial))
    mouse = _Mouse(station) if movement.device == "pointer" else None
    begin, steered = 0, ""
    for step in movement.steps:
        words = step.split()
        if words[0] == "wait":
            sent: Steps = iter(())
        elif mouse is not None and words[0] in ("grab", "drag", "drop", TYPICAL):
            sent = _pointed(words, mouse)
        elif words[0] in ("press", "swing", "circle", "axis", "fade", TYPICAL):
            sent = _step(words, movement.device, feel)
        else:
            sent = iter([(0, step)])
        for at, command in sent:
            if command.startswith(("axis", "at", "cc")):
                if command == steered:
                    continue
                steered = command
            elif command == "plug":
                steered = ""
            told.append((begin + at, command))
        begin += _length(words)
    return told


# -- playing -------------------------------------------------------------------------


def _become(station: Station, pico: Pico, device: str) -> None:
    now = pico.do("status")
    if now.get("device") == device and now.get("open") == "1" and pico.serial in station.sockets():
        pico.do("release")
    else:
        pico.plug(device)
        time.sleep(SETTLE_S)


def _let_go(pico: Pico, sent: Sequence[str]) -> None:
    """Nothing stays pressed, deflected, grabbed, unplugged or open on the Operator Screen."""
    plugs = [command for command in sent if command.startswith(("plug", "unplug"))]
    if plugs and plugs[-1] == "unplug":
        pico.do("plug")
    pico.do("release")
    clicks = [command for command in sent if command in ("button left 1", "button right 1")]
    if clicks and clicks[-1] == "button left 1" and any(command.startswith("at") for command in sent):
        pico.press("right", 0.06)
    pressed = [command for command in sent if command.startswith("button") and command.endswith(" 1")]
    for closes, is_open in (
        ("b", "button back 1" in pressed and pressed[-1] == "button back 1"),  # the menu
        ("y", pressed.count("button y 1") % 2 == 1),  # the help
    ):
        if is_open:
            time.sleep(PAUSE_MS / 1000)
            pico.press(closes, 0.12)


def play(station: Station, pico: Pico, movement: Movement, begun: Callable[[], None]) -> bool:
    """Hold the station while the run lasts, and call ``begun`` when it begins; ``False`` when it was stopped."""
    sent: list[str] = []
    try:
        with stop_on_signals() as signals, hand.held(station, MINUTES):
            try:
                _become(station, pico, movement.device)
                told = commands(movement, station, pico.serial)
                begun()
                started = time.monotonic()
                for at, command in told:
                    time.sleep(max(0.0, started + at / 1000 - time.monotonic()))
                    with signals.later():  # so it is known what the Pico got
                        pico.do(command)
                        sent.append(command)
                time.sleep(max(0.0, started + movement.seconds - time.monotonic()))
            finally:
                signals.shield()
                _let_go(pico, sent)
    except Stopped:
        return False
    return True
