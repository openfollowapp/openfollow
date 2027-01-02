# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Gamepads: a plain USB one and an Xbox controller, which another driver reads.

A lone controller steers the selected marker, so a check of one on Pico 2 needs Pico 1 beside it.
"""

from __future__ import annotations

import time

from ..moves import (
    expect_curves,
    expect_diagonal,
    expect_left,
    expect_move,
    expect_still,
    longest_halt,
    lose_while,
    push,
    rest,
    unlock_and_expect,
)
from ..registry import check
from ..runner import HOME, SPEED, Context, Pico

HALT_S = 0.15  # samples come every 20 ms or so, frames too
SEARCH_S = 16  # how long OpenFollow looks for a gamepad after its start

TRIGGERS = {"gamepad": ("button lt 1", "button rt 1"), "xbox": ("axis lt 1000", "axis rt 1000")}


def _controls(ctx: Context, device: str) -> None:
    """The right stick, the triggers and the buttons of Pico 2 act on marker 2."""
    pico = ctx.picos[2]
    down, up = TRIGGERS[device]
    for command, direction in (
        ("axis rx 1000", (1, 0, 0)),
        ("axis rx -1000", (-1, 0, 0)),
        ("axis ry 1000", (0, 1, 0)),
        ("axis ry -1000", (0, -1, 0)),
        (up, (0, 0, 1)),
        (down, (0, 0, -1)),
    ):
        expect_move(ctx, push(ctx, pico, command), command, 2, direction)
    expect_still(ctx, push(ctx, pico, "axis lx 1000", "axis ly 1000", seconds=0.3), "the left stick", 1, 2)

    push(ctx, pico, "axis rx 1000", seconds=0.3)
    ctx.expect(not ctx.station.is_at(2, HOME), "the marker did not move before the reset")
    pico.press("x")
    ctx.station.wait_until("the reset of marker 2", lambda: ctx.station.is_at(2, HOME), 2)
    for button, wanted in (("rb", SPEED + 0.3), ("lb", SPEED)):
        for _ in range(3):
            pico.press(button)
            time.sleep(0.2)
        speed = ctx.station.speed(2)
        ctx.expect(speed == round(wanted, 3), f"three presses of {button} made the speed {speed}, not {wanted:.1f}")


@check(
    "gamepad.controls", "Stick, triggers and buttons of a USB gamepad", picos={1: "mouse3d", 2: "gamepad"}, seconds=20
)
def controls(ctx: Context) -> None:
    _controls(ctx, "gamepad")


@check(
    "gamepad.xbox_controls",
    "Stick, triggers and buttons of an Xbox controller",
    picos={1: "mouse3d", 2: "xbox"},
    seconds=20,
)
def xbox_controls(ctx: Context) -> None:
    _controls(ctx, "xbox")


@check(
    "gamepad.none_at_start",
    "Without a gamepad the markers move evenly right after the start",
    picos={1: "mouse3d", 2: "mouse3d"},
    seconds=45,
)
def none_at_start(ctx: Context) -> None:
    pico = ctx.picos[1]
    ctx.station.restart()
    ctx.station.wait_until("the 3D Mouse in slot 1", lambda: ctx.station.slot(1).get("state") == "connected", 8)
    pico.do("axis x 1000")
    time.sleep(0.3)
    with ctx.station.track(1) as motion:
        for turn in range(SEARCH_S):
            time.sleep(1)
            pico.do(f"axis x {1000 if turn % 2 else -1000}")
    pico.do("release")
    halt = longest_halt(motion, 1)
    ctx.note("longest_halt_s", round(halt, 3), f"below {HALT_S:g}")
    ctx.expect(halt < HALT_S, f"marker 1 stood still for {halt:.2f} s while it was pushed")


@check(
    "gamepad.late",
    "A gamepad plugged in just after the start is found",
    picos={1: "mouse3d", 2: "gamepad"},
    seconds=30,
)
def late(ctx: Context) -> None:
    pico = ctx.picos[2]
    pico.unplug()
    ctx.station.restart()
    ctx.expect(ctx.station.slot(2).get("state") != "connected", "the pulled gamepad is still there")
    time.sleep(3)  # into the time OpenFollow looks for one
    pico.plug("gamepad")
    plugged = time.monotonic()
    ctx.station.wait_until("the gamepad in slot 2", lambda: ctx.station.slot(2).get("state") == "connected", 8)
    ctx.note("found_after_s", round(time.monotonic() - plugged, 1))
    time.sleep(0.5)
    ctx.station.place({1: HOME, 2: HOME})
    expect_move(ctx, push(ctx, pico, "axis rx 1000"), "plugged in late", 2, (1, 0, 0))


@check(
    "gamepad.no_deadzone",
    "The sticks of a USB gamepad work with a deadzone of 0",
    picos={1: "mouse3d", 2: "gamepad"},
    seconds=12,
)
def no_deadzone(ctx: Context) -> None:
    """The simulated pad has 8-bit axes, which rest beside zero."""
    ctx.spend_settings()
    pico = ctx.picos[2]
    ctx.station.submit("/section/gamepad", enabled="on", deadzone="0")  # a checkbox left out is off
    time.sleep(2)  # OpenFollow does not say when it uses them
    pico.unplug()  # sticks are ignored from the plugging in until they were at rest
    ctx.station.wait_until("the missing gamepad", lambda: ctx.station.slot(2).get("state") == "missing", 5)
    pico.plug("gamepad")
    ctx.station.wait_until("the return to slot 2", lambda: ctx.station.slot(2).get("state") == "connected", 8)
    time.sleep(0.5)
    for command, direction in (("axis rx 1000", (1, 0, 0)), ("axis ry -1000", (0, -1, 0))):
        expect_move(ctx, push(ctx, pico, command), command, 2, direction)
    expect_still(ctx, rest(ctx, 3), "with the stick released", 1, 2)


@check(
    "gamepad.curves",
    "Each response curve gives a gamepad stick its own speed",
    picos={1: "mouse3d", 2: "gamepad"},
    seconds=35,
)
def curves(ctx: Context) -> None:
    ctx.spend_settings()
    expect_curves(ctx, ctx.picos[2], "rx", 2, "gamepad", deadzone=0.05)


@check(
    "gamepad.diagonal",
    "A diagonal push of a gamepad stick moves the marker in its direction",
    picos={1: "mouse3d", 2: "gamepad"},
    seconds=30,
)
def diagonal(ctx: Context) -> None:
    ctx.spend_settings()
    expect_diagonal(ctx, ctx.picos[2], ("rx", "ry"), 1, 2, "gamepad", deadzone=0.05, steps=127)


def _unplug(ctx: Context, pico: Pico, device: str) -> None:
    place = lose_while(ctx, pico, 2, "axis rx 1000", TRIGGERS[device][1], "button rb 1")
    ctx.station.wait_until("the missing gamepad", lambda: ctx.station.slot(2).get("state") == "missing", 5)
    ctx.expect(ctx.station.slot(2)["marker_id"] == 2, "the missing gamepad lost its marker")
    pico.plug(device)
    ctx.station.wait_until("the return to slot 2", lambda: ctx.station.slot(2).get("state") == "connected", 8)
    expect_left(ctx, 2, place)
    expect_still(ctx, rest(ctx), "after the return", 1, 2)
    speed = ctx.station.speed(2)
    ctx.expect(speed == round(SPEED + 0.1, 3), f"one press of rb made the speed {speed}")
    pico.press("lb")
    time.sleep(0.2)
    expect_move(ctx, push(ctx, pico, "axis ry 1000"), "after the return", 2, (0, 1, 0))


@check(
    "gamepad.unplug",
    "A USB gamepad pulled while held leaves its marker alone",
    picos={1: "mouse3d", 2: "gamepad"},
    seconds=12,
)
def unplug(ctx: Context) -> None:
    _unplug(ctx, ctx.picos[2], "gamepad")


@check(
    "gamepad.xbox_unplug",
    "An Xbox controller pulled while held does so too",
    picos={1: "mouse3d", 2: "xbox"},
    seconds=12,
)
def xbox_unplug(ctx: Context) -> None:
    _unplug(ctx, ctx.picos[2], "xbox")


@check(
    "gamepad.other_port",
    "One gamepad drives the marker of the port it is in",
    picos={1: "gamepad", 2: "mouse3d"},
    seconds=20,
)
def other_port(ctx: Context) -> None:
    first, second = ctx.picos[1], ctx.picos[2]
    expect_move(ctx, push(ctx, first, "axis rx 1000"), "in the first port", 1, (1, 0, 0))
    first.unplug()
    second.plug("gamepad", first.serial)
    ctx.station.wait_until("the gamepad in slot 2", lambda: ctx.station.slot(2).get("kind") == "gamepad", 8)
    time.sleep(0.5)
    expect_move(ctx, push(ctx, second, "axis rx 1000"), "in the second port", 2, (1, 0, 0))
    second.unplug()
    first.plug("gamepad")
    ctx.station.wait_until("the gamepad in slot 1", lambda: ctx.station.slot(1).get("state") == "connected", 8)
    time.sleep(0.5)
    expect_move(ctx, push(ctx, first, "axis rx -1000"), "back in the first port", 1, (-1, 0, 0))


@check("gamepad.two", "Two gamepads at once each move their own marker", picos={1: "gamepad", 2: "xbox"}, seconds=4)
def two(ctx: Context) -> None:
    first, second = ctx.picos[1], ctx.picos[2]
    with ctx.station.track(1, 2) as motion:
        first.do("axis rx 1000")
        second.do("axis ry -1000")
        time.sleep(1)
        first.do("release")
        second.do("release")
        time.sleep(0.3)
    for marker, axis, sign in ((1, 0, 1), (2, 1, -1)):
        speed, moved = motion.speed(marker, axis) * sign, motion.moved(marker)
        ctx.expect(abs(speed - SPEED) <= 0.1 * SPEED, f"marker {marker} moved at {speed:.2f} m/s, not {SPEED}")
        ctx.expect(abs(moved[1 - axis]) < 0.01, f"marker {marker} followed the other gamepad")


@check(
    "gamepad.lock",
    "Surface Lock stops a gamepad, A and B together unlock",
    picos={1: "mouse3d", 2: "gamepad"},
    seconds=8,
)
def lock(ctx: Context) -> None:
    pico = ctx.picos[2]
    ctx.station.lock(True)
    expect_still(ctx, push(ctx, pico, "axis rx 1000", "button rt 1"), "locked", 1, 2)
    pico.do("axis rx 1000")
    unlock_and_expect(ctx, pico, ("a", "b"), 0.0)
    expect_still(ctx, rest(ctx, 0.5), "still deflected from before the unlocking", 1, 2)
    ctx.expect(ctx.station.is_at(2, HOME), "marker 2 moved at the unlocking")
    pico.do("release")
    time.sleep(0.3)
    expect_move(ctx, push(ctx, pico, "axis rx 1000"), "unlocked", 2, (1, 0, 0))


@check(
    "gamepad.rumble",
    "Identify in the web interface shakes the Xbox controller",
    picos={1: "mouse3d", 2: "xbox"},
    seconds=4,
)
def rumble(ctx: Context) -> None:
    pico = ctx.picos[2]
    seen = {pico.do("status")["output"]}
    ctx.station.submit("/section/controller_slots/identify/1", ref=ctx.station.slot(2)["slot_ref"])
    end = time.monotonic() + 2
    while time.monotonic() < end:
        seen.add(pico.do("status")["output"])
    ctx.note("output", " ".join(sorted(seen)))
    # 00 08 00, then how strong each of the two motors runs.
    strong = [text for text in seen if text.startswith("0008") and text[6:10] not in ("", "0000")]
    ctx.expect(bool(strong), "no rumble reached the controller")
