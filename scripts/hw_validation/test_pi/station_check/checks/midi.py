# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""MIDI: control 1 of Pico 1 is virtual fader 1, the same control of Pico 2 fader 2."""

from __future__ import annotations

import time

from ..registry import check
from ..runner import Context, Pico


def _turn(pico: Pico, *values: int) -> None:
    for value in values:
        pico.do(f"cc 1 1 {value}")
        time.sleep(0.05)


def _expect(ctx: Context, fader: int, value: int, seconds: float = 1.0) -> None:
    wanted = round(value / 127, 2)
    ctx.station.wait_until(
        f"{wanted:.2f} on fader {fader}", lambda: abs(ctx.station.fader(fader)[0] - wanted) < 0.006, seconds
    )


def _pick_up(ctx: Context, pico: Pico, fader: int) -> None:
    """A fader follows its control once that passed the fader's value."""
    if not ctx.station.fader(fader)[1]:
        _turn(pico, 0, 127)
    ctx.station.wait_until(f"the pick-up of fader {fader}", lambda: ctx.station.fader(fader)[1], 1)


@check("input.midi_fader", "A MIDI control moves its virtual fader", picos={1: "midi"}, seconds=4)
def fader(ctx: Context) -> None:
    pico = ctx.picos[1]
    _pick_up(ctx, pico, 1)
    for value in (0, 64, 127):
        _turn(pico, value)
        _expect(ctx, 1, value)
    pico.do("cc 1 2 0", "cc 2 1 0")
    time.sleep(0.3)
    _expect(ctx, 1, 127)


@check("input.midi_two", "Two alike MIDI devices are told apart", picos={1: "midi", 2: "midi"}, seconds=4)
def two(ctx: Context) -> None:
    for number in (1, 2):
        _pick_up(ctx, ctx.picos[number], number)
    for first, second in ((0, 127), (100, 20)):
        _turn(ctx.picos[1], first)
        _turn(ctx.picos[2], second)
        _expect(ctx, 1, first)
        _expect(ctx, 2, second)


@check("input.midi_return", "A MIDI device works again after it was gone", picos={1: "midi"}, seconds=25)
def comes_back(ctx: Context) -> None:
    pico = ctx.picos[1]
    _pick_up(ctx, pico, 1)
    for away in (0.0, 2.0, 6.0):
        _turn(pico, 127)
        _expect(ctx, 1, 127)
        pico.unplug()
        time.sleep(away)
        pico.plug("midi")
        begun = time.monotonic()
        while time.monotonic() - begun < 10 and ctx.station.fader(1)[0] > 0.3:
            _turn(pico, 25)
            time.sleep(0.2)
        ctx.note(f"back_after_{away:.0f}_s", round(time.monotonic() - begun, 1))
        _expect(ctx, 1, 25)
