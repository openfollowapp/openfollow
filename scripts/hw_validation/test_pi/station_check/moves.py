# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What the checks of the input devices share: pushing something and saying where the marker has to go."""

from __future__ import annotations

import itertools
import math
import time
from collections.abc import Callable, Sequence

from .runner import HOME, SPEED, Context, Pico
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


# What share of the full speed each response curve gives for a share ``x`` of the travel past the deadzone.
CURVES: dict[str, Callable[[float], float]] = {
    "linear": lambda x: x,
    "square": lambda x: x * x,
    "log": lambda x: (1000**x - 1) / 999,
}


def expect_curves(ctx: Context, pico: Pico, axis: str, marker: int, section: str, deadzone: float) -> None:
    """Each response curve, chosen in ``section``, moves ``marker`` in +X at its own speed for part of the travel."""
    for curve, share in CURVES.items():
        ctx.station.submit(f"/section/{section}", enabled="on", curve=curve)  # a checkbox left out is off
        time.sleep(2)  # OpenFollow does not say when it uses them
        for travel in (0.5, 0.8):
            ctx.station.place({marker: HOME})
            motion = push(ctx, pico, f"axis {axis} {round(travel * 1000)}", seconds=1.2)
            wanted = SPEED * share((travel - deadzone) / (1 - deadzone))
            speed = motion.speed(marker, 0)
            ctx.note(f"{curve}_{round(travel * 100)}_m_s", round(speed, 3))
            ctx.expect(
                abs(speed - wanted) <= max(SPEED_SHARE * wanted, 0.02),
                f"{curve}: {travel:.0%} of the travel moved marker {marker} at {speed:.2f} m/s, not {wanted:.2f}",
            )
            expect_still(ctx, motion, f"{curve} at {travel:.0%}", 3 - marker)


def pair_share(first: float, second: float, deadzone: float, curve: str) -> float:
    """What share of the full speed a push of two axes that steer together gives, each from -1 to 1."""
    length = math.hypot(first, second)
    edge = deadzone * length / max(abs(first), abs(second))  # the deadzone is a square
    return CURVES[curve]((length - edge) / (1 - edge))


def expect_diagonal(
    ctx: Context, pico: Pico, axes: tuple[str, str], up: int, marker: int, section: str, deadzone: float, steps: int
) -> None:
    """A push between ``axes`` moves ``marker`` in its direction, whichever curve ``section`` uses.

    ``up`` is the sign of the second axis that moves the marker in +Y, ``steps`` what the device counts from rest to
    the end of an axis: a steep curve makes a speed of its own of what a coarse axis cuts off.
    """
    for curve in ("linear", "square", "log"):
        ctx.station.submit(f"/section/{section}", enabled="on", curve=curve)  # a checkbox left out is off
        time.sleep(2)  # OpenFollow does not say when it uses them
        for angle in (0, 20, 45):
            ctx.station.place({marker: HOME})
            first, second = 800 * math.cos(math.radians(angle)), up * 800 * math.sin(math.radians(angle))
            # Both in one command: an axis that starts earlier bends the way.
            motion = push(ctx, pico, f"axis {axes[0]} {round(first)} {axes[1]} {round(second)}", seconds=1.2)
            x, y, _ = motion.moved(marker)
            way = math.degrees(math.atan2(y, x))
            speed = math.hypot(motion.speed(marker, 0), motion.speed(marker, 1) if angle else 0.0)
            sent = (int(round(value) * steps / 1000) / steps for value in (first, second))
            wanted = SPEED * pair_share(*sent, deadzone, curve)
            ctx.note(f"{curve}_{angle}_deg", round(way, 1))
            ctx.note(f"{curve}_{angle}_m_s", round(speed, 3))
            # The gamepad's sticks have 255 steps, which alone is up to 0.7 degrees.
            ctx.expect(abs(way - angle) <= 1, f"{curve}: a push at {angle} degrees moved marker {marker} at {way:.1f}")
            ctx.expect(
                abs(speed - wanted) <= SPEED_SHARE * wanted,
                f"{curve}: a push at {angle} degrees moved marker {marker} at {speed:.2f} m/s, not {wanted:.2f}",
            )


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
