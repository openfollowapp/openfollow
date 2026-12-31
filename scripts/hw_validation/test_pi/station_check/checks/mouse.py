# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The mouse on Pico 2, which names places on the screen; the station says where a stage position is in its picture."""

from __future__ import annotations

import time

from ..moves import expect_still, push, rest, unlock_and_expect
from ..registry import check
from ..runner import HOME, Context, Pico

RANGE = 32767  # Pointer.RANGE of the Pico
NEAR_M = 0.03  # a pixel is one to two centimetres on the stage


def _point(ctx: Context, pico: Pico, x: float, y: float) -> None:
    """Point at a place on the stage floor."""
    screen = ctx.station.stats()["system"]["output_resolution"]
    ctx.expect(screen is not None, "the station draws no picture")
    width, height = screen["width"], screen["height"]
    answer = ctx.station.post("/api/scene/project", {"w": width, "h": height, "points": [[x, y, 0.0]]})
    across, down = answer["points"][0]
    pico.do(f"at {round(across / (width - 1) * RANGE)} {round(down / (height - 1) * RANGE)}")
    time.sleep(0.4)


def _click(pico: Pico, button: str, times: int = 1) -> None:
    for _ in range(times):
        pico.press(button, 0.04)
        time.sleep(0.06)


def _grab(ctx: Context, pico: Pico) -> None:
    """Take marker 1, which a check begins with on top of marker 2, out of the way first."""
    ctx.station.place((2,), (-4.0, 0.0, 1.6))
    _point(ctx, pico, 0.0, 0.0)
    _click(pico, "left")
    time.sleep(0.3)
    ctx.expect(ctx.station.is_at(1, HOME), "the marker jumped when it was grabbed")


def _let_go(pico: Pico) -> None:
    _click(pico, "right")
    time.sleep(0.6)  # longer than a double click


def _expect_at(ctx: Context, what: str, x: float, y: float) -> None:
    place = ctx.station.position(1)
    ctx.expect(
        ctx.station.is_at(1, (x, y, 1.6), NEAR_M),
        f"{what}: marker 1 is at {place[0]:.2f}, {place[1]:.2f}, not {x}, {y}",
    )


@check("input.mouse_drag", "Grab, drag and let go of a marker with the mouse", picos={2: "pointer"}, seconds=10)
def drag(ctx: Context) -> None:
    pico = ctx.picos[2]
    ctx.station.place((2,), (-4.0, 0.0, 1.6))
    _point(ctx, pico, 2.0, 2.0)
    _click(pico, "left")
    _point(ctx, pico, 3.0, 2.0)
    ctx.expect(ctx.station.is_at(1, HOME), "a click on the empty stage moved marker 1")
    _grab(ctx, pico)
    for x, y in ((1.0, 0.0), (1.0, 2.0), (-2.0, 1.0)):
        _point(ctx, pico, x, y)
        _expect_at(ctx, "dragged", x, y)
    _let_go(pico)
    _point(ctx, pico, 2.0, 2.0)
    _expect_at(ctx, "let go", -2.0, 1.0)


@check("input.mouse_wheel", "The wheel lifts a marker, a double right-click resets it", picos={2: "pointer"}, seconds=8)
def wheel(ctx: Context) -> None:
    pico = ctx.picos[2]
    _grab(ctx, pico)
    for steps, height in ((3, 1.9), (-2, 1.7)):  # OpenFollow takes three at once
        pico.do(f"wheel {steps}")
        time.sleep(0.4)
        z = ctx.station.position(1)[2]
        ctx.expect(abs(z - height) < 0.005, f"{steps:+d} steps made the height {z:.2f} m, not {height}")
    _point(ctx, pico, 2.0, 1.0)
    _click(pico, "right", 2)
    ctx.station.wait_until("the reset of marker 1", lambda: ctx.station.is_at(1, HOME), 2)


@check("input.mouse_takeover", "A 3D Mouse takes a grabbed marker over", picos={1: "mouse3d", 2: "pointer"}, seconds=6)
def takeover(ctx: Context) -> None:
    pico = ctx.picos[2]
    _grab(ctx, pico)
    _point(ctx, pico, 1.0, 0.0)
    _expect_at(ctx, "dragged", 1.0, 0.0)
    push(ctx, ctx.picos[1], "axis x -1000")
    left = ctx.station.position(1)
    ctx.expect(left[0] < 0.0, f"the 3D Mouse did not take the marker along, it is at {left[0]:.2f}")
    _point(ctx, pico, 2.0, 2.0)
    ctx.expect(ctx.station.is_at(1, left), "the mouse still held the marker")


@check("input.mouse_unplug", "A mouse pulled while dragging leaves the marker there", picos={2: "pointer"}, seconds=10)
def unplug(ctx: Context) -> None:
    pico = ctx.picos[2]
    _grab(ctx, pico)
    _point(ctx, pico, 1.0, 1.0)
    pico.do("button left 1")
    pico.unplug()
    expect_still(ctx, rest(ctx), "pulled", 1, 2)
    _expect_at(ctx, "pulled", 1.0, 1.0)
    pico.plug("pointer")
    expect_still(ctx, rest(ctx, 2.0), "after the return", 1, 2)
    _point(ctx, pico, 1.0, 1.0)
    _click(pico, "left")
    _point(ctx, pico, 2.0, 0.0)
    _expect_at(ctx, "grabbed again", 2.0, 0.0)
    _let_go(pico)


@check("input.mouse_lock", "Surface Lock stops a mouse, both buttons held unlock", picos={2: "pointer"}, seconds=12)
def lock(ctx: Context) -> None:
    pico = ctx.picos[2]
    ctx.station.place((2,), (-4.0, 0.0, 1.6))
    _point(ctx, pico, 0.0, 0.0)
    ctx.station.lock(True)
    _click(pico, "left")
    _point(ctx, pico, 1.0, 1.0)
    pico.do("wheel 3")
    time.sleep(0.3)
    ctx.expect(ctx.station.is_at(1, HOME), "the mouse moved marker 1 while locked")
    unlock_and_expect(ctx, pico, ("left", "right"), 3.0)
    time.sleep(0.6)
    _grab(ctx, pico)
    _point(ctx, pico, 1.0, 0.0)
    _expect_at(ctx, "unlocked", 1.0, 0.0)
    _let_go(pico)
