# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Switch the plugs and use the simulated devices by hand, with the same care for the station as the checks."""

from __future__ import annotations

import contextlib
import socket
import time
from collections.abc import Sequence
from typing import Any

from .plug import Plug
from .runner import Pico
from .station import CheckFailed, RigError, Station

SECONDS = (5, 600)  # until a plug switches on again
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
    """``in_use`` asks for whatever a cut would end, ``occupied`` leaves out an update and who is logged in."""
    try:
        station.connect()
        holder = station.call(op)
        if not holder and op == "occupied" and station.get("/api/recording")["state"] != "idle":
            holder = "a recording"
    except (CheckFailed, RigError) as exc:
        raise Silent(f"the station does not say what it is doing: {exc}") from exc
    if holder:
        raise RigError(f"the station is in use: {holder}")


def switch_off(station: Station, plug: Plug, seconds: int, *, although_silent: bool) -> dict[str, Any]:
    if not SECONDS[0] <= seconds <= SECONDS[1]:
        raise ValueError(f"a plug is off for {SECONDS[0]} to {SECONDS[1]} seconds")
    taken = cut = False
    silent = None
    try:
        try:
            _take(station, seconds // 60 + 5)
            taken = True
        except Silent as exc:
            silent = exc
        try:
            _expect_unused(station, "in_use" if plug.name == "station" else "occupied")
        except Silent as exc:
            silent = silent or exc
        if silent and not although_silent:
            raise silent
        plug.cut(seconds)
        cut = True
    finally:
        # A station that is off cannot be told, so its entry stays and ends by itself.
        if taken and not (cut and plug.name == "station"):
            _release(station)
        station.close()
    return {"plug": plug.name, "on": False, "on_again_in_s": seconds}


def switch_on(plug: Plug) -> dict[str, Any]:
    plug.restore()
    return {"plug": plug.name, "on": plug.is_on()}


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
    try:
        _take(station, 5)
        try:
            _expect_unused(station, "occupied")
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
        finally:
            _release(station)
    except Silent as exc:  # nobody knows what the device would disturb
        raise RigError(str(exc)) from exc
    finally:
        station.close()
    return {"pico": pico.number, "said": said, "held": hold}
