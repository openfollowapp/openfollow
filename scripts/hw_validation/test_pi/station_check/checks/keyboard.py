# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The keyboard on Pico 2 steers the selected marker, which is marker 1 when a check begins."""

from __future__ import annotations

import re
import time

from ..moves import expect_left, expect_move, expect_still, lose_while, push, rest, unlock_and_expect
from ..registry import check
from ..runner import HOME, SPEED, Context, Pico

KEYS = {"d": (1, 0, 0), "a": (-1, 0, 0), "w": (0, 1, 0), "s": (0, -1, 0), "q": (0, 0, 1), "e": (0, 0, -1)}

WITH_3D_MOUSE = {1: "mouse3d", 2: "keyboard"}  # its slot says the speed of marker 1


def _speed(ctx: Context) -> float:
    return ctx.station.speed(1)  # the slot of the 3D Mouse that steers the same marker


@check("input.keyboard_keys", "The keys move the marker while held and act once", picos={2: "keyboard"}, seconds=20)
def keys(ctx: Context) -> None:
    pico = ctx.picos[2]
    for key, direction in KEYS.items():
        expect_move(ctx, push(ctx, pico, f"button {key} 1"), key, 1, direction)

    push(ctx, pico, "button d 1", seconds=0.3)
    ctx.expect(not ctx.station.is_at(1, HOME), "the marker did not move before the reset")
    pico.press("x")
    ctx.station.wait_until("the reset of marker 1", lambda: ctx.station.is_at(1, HOME), 2)

    pico.press("tab")
    time.sleep(0.3)
    expect_move(ctx, push(ctx, pico, "button d 1"), "after one Tab", 2, (1, 0, 0))
    pico.press("tab")
    time.sleep(0.3)
    expect_move(ctx, push(ctx, pico, "button d 1"), "after another Tab", 1, (1, 0, 0))


@check("input.keyboard_layout", "On a German keyboard the key printed Z is Z", picos=WITH_3D_MOUSE, seconds=4)
def layout(ctx: Context) -> None:
    pico = ctx.picos[2]
    # Keys are named by their US position: "y" is the one a German keyboard prints Z on. Z is speed up, T down.
    for key, wanted in (("z", SPEED), ("y", SPEED + 0.1), ("t", SPEED)):
        pico.press(key)
        time.sleep(0.3)
        speed = _speed(ctx)
        ctx.expect(speed == round(wanted, 3), f"the key at {key} made the speed {speed}, not {wanted:.1f}")


def _pick(ctx: Context, pico: Pico, label: str) -> None:
    """Choose a video source at the Operator Screen, from its menu."""
    page = ctx.station.get("/section/video_source")
    select = re.search(r'<select[^>]*name="video_source_type".*?</select>', page, re.DOTALL)
    names = re.findall(r"<option[^>]*>\s*([^<]+?)\s*</option>", select[0] if select else "")
    current = re.search(r"<option[^>]*\sselected[^>]*>\s*([^<]+?)\s*</option>", select[0] if select else "")
    ctx.expect(label in names and current is not None, f"{label} is not among the video sources: {names}")
    assert current is not None
    names.sort(key=str.lower)
    for key in ("m", "down", "enter"):  # Settings, from Network Interfaces to Change Video Source
        pico.press(key)
        time.sleep(0.3)
    steps = names.index(label) - names.index(current[1])
    for _ in range(abs(steps)):
        pico.press("down" if steps > 0 else "up")
        time.sleep(0.2)
    pico.press("enter")
    time.sleep(0.5)


@check("input.keyboard_text", "Typing at the Operator Screen moves no marker", picos={2: "keyboard"}, seconds=10)
def text(ctx: Context) -> None:
    ctx.spend_settings()
    pico = ctx.picos[2]
    ctx.station.place((1,), (1.0, 1.0, 1.6))  # away from where X, the key for the reset, would take it
    _pick(ctx, pico, "RTSP")
    with ctx.station.track(1, 2) as motion:
        for key in "wasdqexy":
            pico.press(key, 0.2)
            time.sleep(0.1)
    pico.press("enter")
    expect_still(ctx, motion, "while typing", 1, 2)
    ctx.station.wait_until("the end of the typing", lambda: bool(ctx.station.get("/api/config")["rtsp_url"]), 5)
    typed = ctx.station.get("/api/config")["rtsp_url"]
    ctx.note("typed", typed)
    ctx.expect(typed == "wasdqexz", f"the field holds {typed!r}")


@check(
    "input.keyboard_unplug", "A keyboard pulled with a key held leaves no key stuck", picos={2: "keyboard"}, seconds=10
)
def unplug(ctx: Context) -> None:
    pico = ctx.picos[2]
    keyboards = ctx.station.keyboards()
    place = lose_while(ctx, pico, 1, "button d 1")
    pico.plug("keyboard")
    ctx.station.wait_until("the return of the keyboard", lambda: ctx.station.keyboards() == keyboards, 8)
    expect_left(ctx, 1, place)
    expect_still(ctx, rest(ctx), "after the return", 1, 2)
    expect_move(ctx, push(ctx, pico, "button w 1"), "after the return", 1, (0, 1, 0))


@check("input.keyboard_lock", "Surface Lock stops a keyboard, A and B unlock", picos={2: "keyboard"}, seconds=8)
def lock(ctx: Context) -> None:
    pico = ctx.picos[2]
    ctx.station.lock(True)
    expect_still(ctx, push(ctx, pico, "button d 1"), "locked", 1, 2)
    unlock_and_expect(ctx, pico, ("a", "b"), 0.0)
    time.sleep(0.2)
    ctx.expect(ctx.station.is_at(1, HOME), "the unlocking keys moved marker 1")
    expect_move(ctx, push(ctx, pico, "button d 1"), "unlocked", 1, (1, 0, 0))
