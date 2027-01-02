# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""3D Mice: Pico 1 steers marker 1, Pico 2 marker 2.

As a real SpaceNavigator does, a Pico counts right, towards the hand and down as positive.
"""

from __future__ import annotations

import time

from ..moves import (
    expect_curves,
    expect_diagonal,
    expect_left,
    expect_move,
    expect_still,
    lose_while,
    push,
    rest,
    unlock_and_expect,
)
from ..registry import check
from ..runner import HOME, SPEED, Context


@check("mouse3d.axes", "Each axis of a 3D Mouse moves its marker one way", picos={1: "mouse3d"}, seconds=15)
def axes(ctx: Context) -> None:
    pico = ctx.picos[1]
    for index, (axis, way) in enumerate((("x", 1), ("y", -1), ("z", -1))):
        for sign in (1, -1):
            direction = [sign * way if i == index else 0 for i in range(3)]
            motion = push(ctx, pico, f"axis {axis} {sign * 1000}")
            expect_move(ctx, motion, f"{axis} {sign:+d}", 1, direction)
    for axis in ("pitch", "yaw", "roll"):
        expect_still(ctx, push(ctx, pico, f"axis {axis} 1000", seconds=0.3), axis, 1, 2)


@check("mouse3d.curves", "Each response curve gives a 3D Mouse its own speed", picos={1: "mouse3d"}, seconds=35)
def curves(ctx: Context) -> None:
    ctx.spend_settings()
    expect_curves(ctx, ctx.picos[1], "x", 1, "mouse3d", deadzone=0.0)


@check("mouse3d.diagonal", "A diagonal push moves the marker in its direction", picos={1: "mouse3d"}, seconds=30)
def diagonal(ctx: Context) -> None:
    ctx.spend_settings()
    expect_diagonal(ctx, ctx.picos[1], ("x", "y"), -1, 1, "mouse3d", deadzone=0.0, steps=350)


@check("mouse3d.buttons", "Each press of a 3D Mouse button acts once", picos={1: "mouse3d"}, seconds=5)
def buttons(ctx: Context) -> None:
    ctx.spend_settings()
    pico = ctx.picos[1]
    push(ctx, pico, "axis x 1000", seconds=0.3)
    ctx.expect(not ctx.station.is_at(1, HOME), "the marker did not move before the reset")
    pico.press("left")
    ctx.station.wait_until("the reset of marker 1", lambda: ctx.station.is_at(1, HOME), 2)
    for _ in range(3):
        pico.press("right")
        time.sleep(0.2)
    speed = ctx.station.speed(1)
    ctx.expect(speed == round(SPEED + 0.3, 3), f"three presses changed the speed from {SPEED} to {speed}")


@check("mouse3d.unplug", "A 3D Mouse pulled while deflected leaves its marker alone", picos={1: "mouse3d"}, seconds=12)
def unplug(ctx: Context) -> None:
    pico = ctx.picos[1]
    place = lose_while(ctx, pico, 1, "axis x 1000")
    ctx.station.wait_until("the missing 3D Mouse", lambda: ctx.station.slot(1).get("state") == "missing", 5)
    ctx.expect(ctx.station.slot(1)["marker_id"] == 1, "the missing 3D Mouse lost its marker")
    pico.plug("mouse3d")
    ctx.station.wait_until("the return to slot 1", lambda: ctx.station.slot(1).get("state") == "connected", 8)
    expect_left(ctx, 1, place)
    expect_still(ctx, rest(ctx), "after the return", 1, 2)
    expect_move(ctx, push(ctx, pico, "axis y 1000"), "after the return", 1, (0, -1, 0))


@check("mouse3d.two", "Two 3D Mice at once each move their own marker", picos={1: "mouse3d", 2: "mouse3d"}, seconds=4)
def two(ctx: Context) -> None:
    first, second = ctx.picos[1], ctx.picos[2]
    with ctx.station.track(1, 2) as motion:
        first.do("axis x 1000")
        second.do("axis y 1000")
        time.sleep(1)
        first.do("release")
        second.do("release")
        time.sleep(0.3)
    for marker, axis, sign in ((1, 0, 1), (2, 1, -1)):
        speed, moved = motion.speed(marker, axis) * sign, motion.moved(marker)
        ctx.expect(abs(speed - SPEED) <= 0.1 * SPEED, f"marker {marker} moved at {speed:.2f} m/s, not {SPEED}")
        ctx.expect(abs(moved[1 - axis]) < 0.01, f"marker {marker} followed the other 3D Mouse")


@check("mouse3d.lock", "Surface Lock stops a 3D Mouse, both buttons held unlock", picos={1: "mouse3d"}, seconds=10)
def lock(ctx: Context) -> None:
    pico = ctx.picos[1]
    ctx.station.lock(True)
    expect_still(ctx, push(ctx, pico, "axis x 1000"), "locked", 1, 2)
    pico.do("axis x 1000")
    unlock_and_expect(ctx, pico, ("left", "right"), 3.0)
    expect_still(ctx, rest(ctx, 0.5), "still deflected from before the unlocking", 1, 2)
    ctx.expect(ctx.station.is_at(1, HOME), "marker 1 moved at the unlocking")
    speed = ctx.station.speed(1)
    ctx.expect(speed == SPEED, f"a button pressed while locked made the speed {speed}")
    pico.do("release")
    time.sleep(0.3)
    expect_move(ctx, push(ctx, pico, "axis x 1000"), "unlocked", 1, (1, 0, 0))
