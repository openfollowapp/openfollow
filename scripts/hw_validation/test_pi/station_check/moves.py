# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What the checks of the input devices share: pushing something and saying where the marker has to go."""

from __future__ import annotations

import itertools
import time
from collections.abc import Sequence

from .runner import SPEED, Context, Pico
from .station import Motion

STILL_M = 0.01  # a marker that moved less stood still
SPEED_SHARE = 0.1  # how far a measured speed may be off
PUSH_S = 0.8  # long enough to measure the speed in the middle of the way


def push(ctx: Context, pico: Pico, *commands: str, seconds: float = PUSH_S) -> Motion:
    """Send the commands, let go after ``seconds``, and record both markers until they stand."""
    with ctx.station.track(1, 2) as motion:
        pico.do(*commands)
        time.sleep(seconds)
        pico.do("release")
        time.sleep(0.3)
    return motion


def expect_move(ctx: Context, motion: Motion, what: str, marker: int, direction: Sequence[int]) -> None:
    """``marker`` moved at full speed along each axis of ``direction``, not along the others, and nobody else did."""
    moved = motion.moved(marker)
    for axis, (name, sign) in enumerate(zip("XYZ", direction, strict=True)):
        if sign:
            speed = motion.speed(marker, axis) * sign + 0.0  # no -0.00
            ctx.expect(
                abs(speed - SPEED) <= SPEED_SHARE * SPEED,
                f"{what}: marker {marker} moved at {speed:.2f} m/s along {'+' if sign > 0 else '-'}{name}, not {SPEED}",
            )
        else:
            ctx.expect(abs(moved[axis]) < STILL_M, f"{what}: marker {marker} also moved {moved[axis]:.2f} m in {name}")
    expect_still(ctx, motion, what, 3 - marker)


def expect_still(ctx: Context, motion: Motion, what: str, *markers: int) -> None:
    """None of ``markers`` left its place at any time, also not to come back."""
    for marker in markers:
        begun, *later = motion.of(marker)
        way = max(abs(is_ - was) for sample in later for is_, was in zip(sample[1:], begun[1:], strict=True))
        ctx.expect(way < STILL_M, f"{what}: marker {marker} moved {way:.2f} m")


def longest_halt(motion: Motion, marker: int) -> float:
    """The longest time in seconds the marker stayed at one place, or its place was not known."""
    way = motion.of(marker)
    moved = [way[0][0], *(at for (_, *was), (at, *is_) in itertools.pairwise(way) if is_ != was), way[-1][0]]
    return max(later - earlier for earlier, later in itertools.pairwise(moved))


def rest(ctx: Context, seconds: float = 1.0) -> Motion:
    """Record both markers while nothing is sent."""
    with ctx.station.track(1, 2) as motion:
        time.sleep(seconds)
    return motion


def lose_while(ctx: Context, pico: Pico, marker: int, *commands: str) -> tuple[float, ...]:
    """Pull the device while ``commands`` move the marker: it stops. Where it then is, for ``expect_left``."""
    pico.do(*commands)
    time.sleep(0.4)
    ctx.expect(not ctx.station.is_at(marker, (0.0, 0.0, 1.6)), f"{commands[0]}: marker {marker} did not move")
    with ctx.station.track(marker) as motion:
        pico.unplug()
        time.sleep(1)
    way = motion.of(marker)
    last = way[-1]
    moving = [at for at, *place in way if place != list(last[1:])]
    ctx.note("stops_after_s", round(max(moving, default=0.0), 2))
    ctx.expect(max(moving, default=0.0) < 0.6, f"marker {marker} still moved after its device was pulled")
    return last[1:]


def expect_left(ctx: Context, marker: int, place: Sequence[float]) -> None:
    """The marker is where it stopped: its device did not move it while it came back."""
    ctx.expect(ctx.station.is_at(marker, place), f"marker {marker} moved while its device came back")


def unlock_and_expect(ctx: Context, pico: Pico, buttons: Sequence[str], held_s: float) -> None:
    """Both ``buttons`` unlock, after ``held_s`` of holding them and not before."""
    if held_s:
        pico.do(*(f"button {button} 1" for button in buttons))
        time.sleep(held_s - 1)
        ctx.expect(ctx.station.locked(), f"it unlocked after less than {held_s - 1:.0f} s")
        time.sleep(1.2)
    else:
        pico.do(f"button {buttons[0]} 1")
        time.sleep(0.3)
        ctx.expect(ctx.station.locked(), f"{buttons[0]} alone unlocked it")
        pico.do(f"button {buttons[1]} 1")
    ctx.station.wait_until("the unlocking", lambda: not ctx.station.locked(), 1)
    pico.do(*(f"button {button} 0" for button in buttons))
