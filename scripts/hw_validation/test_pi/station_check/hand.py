# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Switch the plugs, restart OpenFollow and use the simulated devices by hand, as carefully as the checks."""

from __future__ import annotations

import contextlib
import functools
import socket
import time
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from .plug import Plug
from .runner import Pico
from .station import CheckFailed, RigError, Station

SECONDS = (5, 600)  # until a plug switches on again
RESTART_MINUTES = 3
MOST_COMMANDS = 50
MOST_WAIT_MS = 60_000  # of all ``wait`` in one go
MOST_S = 100.0  # then no further command is sent; the service gives up on the whole a while later
# Not ``restart``, which makes the Pico a USB console on the station.
VERBS = {"plug", "unplug", "demo", "status", "release", "axis", "button", "note", "cc", "move", "wheel", "at", "wait"}


class Silent(Exception):
    """The station does not say what it is doing, so a person has to decide."""


def _release(station: Station) -> None:
    with contextlib.suppress(RigError):  # the entry ends by itself too
        station.busy("release", f"check-{socket.gethostname()}")


def _take(station: Station, minutes: int) -> None:
    try:
        held, holder = station.busy("take", f"check-{socket.gethostname()}", str(minutes), "somebody using it by hand")
    except RigError as exc:
        _release(station)  # it may be written although the answer was lost
        raise Silent(str(exc)) from exc
    if held:
        raise RigError(f"the station is in use: {holder}")


def _expect_unused(station: Station, op: str) -> None:
    """``in_use`` asks for whatever a cut would end, ``occupied`` leaves out an update and who is logged in.

    ``restartable`` leaves out only who is logged in.
    """
    try:
        station.connect()
        holder = station.call(op)
        if not holder and op != "in_use" and station.get("/api/recording")["state"] != "idle":
            holder = "a recording"
    except (CheckFailed, RigError) as exc:
        raise Silent(f"the station does not say what it is doing: {exc}") from exc
    if holder:
        raise RigError(f"the station is in use: {holder}")


def _carefully(
    station: Station, op: str, minutes: int, act: Callable[[], None], *, although_silent: bool, goes_off: bool = False
) -> None:
    """Hold the station while ``act`` interrupts something, unless somebody uses it."""
    taken = done = False
    silent = None
    try:
        try:
            _take(station, minutes)
            taken = True
        except Silent as exc:
            silent = exc
        try:
            _expect_unused(station, op)
        except Silent as exc:
            silent = silent or exc
        if silent and not although_silent:
            raise silent
        act()
        done = True
    finally:
        # A station that is off cannot be told, so its entry stays and ends by itself.
        if taken and not (done and goes_off):
            _release(station)
        station.close()


def switch_off(station: Station, plug: Plug, seconds: int, *, although_silent: bool) -> dict[str, Any]:
    if not SECONDS[0] <= seconds <= SECONDS[1]:
        raise ValueError(f"a plug is off for {SECONDS[0]} to {SECONDS[1]} seconds")
    its_own = plug.name == "station"
    op, minutes = "in_use" if its_own else "occupied", seconds // 60 + 5
    act = functools.partial(plug.cut, seconds)
    _carefully(station, op, minutes, act, although_silent=although_silent, goes_off=its_own)
    return {"plug": plug.name, "on": False, "on_again_in_s": seconds}


def switch_on(plug: Plug) -> dict[str, Any]:
    plug.restore()
    return {"plug": plug.name, "on": plug.is_on()}


def restart(station: Station, *, although_silent: bool) -> dict[str, Any]:
    """Start OpenFollow again, and wait until it runs."""
    begun = time.monotonic()
    _carefully(station, "restartable", RESTART_MINUTES, station.restart, although_silent=although_silent)
    return {"restarted": True, "took_s": round(time.monotonic() - begun)}


@contextlib.contextmanager
def held(station: Station, minutes: int) -> Iterator[None]:
    """Hold the station for a simulated device, unless somebody uses it."""
    try:
        try:
            _take(station, minutes)
            _expect_unused(station, "occupied")
            yield
        finally:
            _release(station)
    except Silent as exc:  # nobody knows what the device would disturb
        raise RigError(str(exc)) from exc
    finally:
        station.close()


def checked(commands: Sequence[str]) -> list[list[str]]:
    """The words of each command; what they mean is for the Pico to check."""
    if not 1 <= len(commands) <= MOST_COMMANDS:
        raise ValueError(f"1 to {MOST_COMMANDS} commands at once")
    words = [command.split() for command in commands]
    for command, each in zip(commands, words, strict=True):
        if not each or each[0] not in VERBS or len(command) > 80 or not (command.isascii() and command.isprintable()):
            raise ValueError(f"no such command: {command!r}; there are {', '.join(sorted(VERBS))}")
        if each[0] == "wait" and (len(each) != 2 or not each[1].isdecimal()):
            raise ValueError("wait takes milliseconds")
    if sum(int(each[1]) for each in words if each[0] == "wait") > MOST_WAIT_MS:
        raise ValueError(f"at most {MOST_WAIT_MS} ms of waiting")
    return words


def use(station: Station, pico: Pico, commands: Sequence[str], *, hold: bool) -> dict[str, Any]:
    """Send ``commands``. Without ``hold`` nothing stays pressed or deflected afterwards."""
    words = checked(commands)
    until = time.monotonic() + MOST_S
    said: list[dict[str, str]] = []
    with held(station, 5):
        try:
            for each in words:
                if time.monotonic() > until:
                    raise RigError(f"stopped after {len(said)} answers, the commands take too long")
                if each[0] == "wait":
                    time.sleep(int(each[1]) / 1000)
                else:
                    said.append(pico.do(" ".join(each)))
        finally:
            if not hold:
                pico.do("release")
    return {"pico": pico.number, "said": said, "held": hold}
