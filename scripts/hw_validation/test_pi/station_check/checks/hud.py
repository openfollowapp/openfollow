# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What comes out of the station's HDMI socket, seen by the capture card."""

from __future__ import annotations

import time
from collections.abc import Sequence
from itertools import groupby, pairwise

from ..picture import BLOCK, WIDTH, Picture, centre, changed
from ..registry import check
from ..runner import Context
from ..station import RigError

BLOCK_OFF = 20.0  # levels of 255 a block may be off in Y, U or V; the card shifts edges by part of a pixel
BLOCKS_OFF = 0.002  # the share of blocks that may be: 10 of them, while a marker card covers 40
NEAR_PX = 3.0  # the card shows everything one to two pixels further right
REACH_PX = 44  # around a marker, more than the radius of its ball
SEEN = 25  # levels a pixel of a marker differs from the stage behind it, in brightness or colour
LEAST_PIXELS = 150
REPEATS = 2  # refreshes in a row that may show the same picture while a marker moves
REPEATED = 0.4  # their share; the card itself repeats up to a quarter, every second one means 30 pictures per second
DRIVES, DRIVE_S = 6, 1.5
RATE = 60
PLACES = ((0.0, 0.0, 1.6), (4.0, 1.0, 1.0), (-4.5, 4.0, 0.5), (2.0, 5.5, 2.5), (-2.0, 2.5, 0.2))


@check("hud.picture", "HDMI shows the picture the station draws", seconds=6, needs=("card",))
def picture(ctx: Context) -> None:
    shown = ctx.picture().blocks()
    drawn = ctx.station.screenshot()
    off = [max(abs(a - b) for a, b in zip(*pair, strict=True)) for pair in zip(shown, drawn, strict=True)]
    share = sum(value > BLOCK_OFF for value in off) / len(off)
    ctx.note("blocks_off_percent", round(share * 100, 2), f"at most {BLOCKS_OFF * 100:g}")
    ctx.note("mean_off", round(sum(off) / len(off), 1))
    lit = [y for y, _u, _v in drawn]
    ctx.expect(max(lit) - min(lit) > 50, "the station draws an even area")
    worst = off.index(max(off))
    ctx.expect(
        share <= BLOCKS_OFF,
        f"{share:.1%} of the picture on HDMI differ from what the station draws, most at "
        f"{worst % (WIDTH // BLOCK) * BLOCK}, {worst // (WIDTH // BLOCK) * BLOCK} by {max(off):.0f} levels",
    )


@check("hud.markers", "Markers are on HDMI where they are on the stage", seconds=15, needs=("card",))
def markers(ctx: Context) -> None:
    pictures: list[Picture] = []
    for number, place in enumerate(PLACES):
        ctx.station.place({1: place, 2: PLACES[number - 1]})
        pictures.append(ctx.picture())
    points = ctx.station.project(*PLACES)
    worst = 0.0
    # Three steps on neither marker is there, so the ball is all that differs.
    for number, point in enumerate(points):
        without = pictures[(number + 3) % len(PLACES)]
        for marker, shown in ((1, pictures[number]), (2, pictures[(number + 1) % len(PLACES)])):
            worst = max(worst, expect_ball(ctx, f"marker {marker} at {PLACES[number]}", without, shown, point))
    ctx.note("worst_px", round(worst, 1), f"at most {NEAR_PX:g}")


def expect_ball(ctx: Context, what: str, without: Picture, shown: Picture, point: Sequence[float]) -> float:
    left, top = round(point[0]) - REACH_PX, round(point[1]) - REACH_PX
    box = (left, top, left + 2 * REACH_PX + 1, top + 2 * REACH_PX + 1)
    pixels = changed(without, shown, box, SEEN)
    ctx.expect(len(pixels) >= LEAST_PIXELS, f"{what} is not on HDMI")
    x, y = centre(pixels)
    off = max(abs(x - point[0]), abs(y - point[1]))
    ctx.expect(off <= NEAR_PX, f"{what} is on HDMI at {x:.0f}, {y:.0f}, not {point[0]:.0f}, {point[1]:.0f}")
    return off


@check("hud.evenness", "A marker moves evenly on HDMI", picos={1: "mouse3d"}, seconds=30, needs=("card",))
def evenness(ctx: Context) -> None:
    drives: list[float] = []

    def drive() -> None:
        for number in range(DRIVES):
            drives.append(time.monotonic())
            ctx.picos[1].do("axis x -1000" if number % 2 else "axis x 1000")
            time.sleep(DRIVE_S)
            ctx.picos[1].do("release")
            time.sleep(1)

    seen = ctx.card.fluent(drive)
    longest, most = 0, 0.0
    for begun in drives:
        window = [each for each in seen if begun <= each[0] < begun + DRIVE_S + 0.9]
        if len(window) < 0.9 * RATE * (DRIVE_S + 0.9):
            raise RigError(f"the capture card delivers {len(window)} pictures in {DRIVE_S + 0.9:.1f} s")
        new = [number for number, (one, other) in enumerate(pairwise(window), 1) if one[1] != other[1]]
        ctx.expect(len(new) > 0.5 * RATE * DRIVE_S, f"only {len(new)} pictures of a movement of {DRIVE_S} s")
        # The first and the last few may be the load of the station, which changes once a second.
        same = [one[1] == other[1] for one, other in pairwise(window[new[2] : new[-3] + 1])]
        longest = max([longest, *(len(list(run)) for repeated, run in groupby(same) if repeated)])
        most = max(most, sum(same) / len(same))
    ctx.note("longest_repeat", longest, f"at most {REPEATS}")
    ctx.note("repeated_percent", round(most * 100, 1), f"at most {REPEATED * 100:g}")
    ctx.expect(longest <= REPEATS, f"the picture stood still for {longest + 1} refreshes while a marker moved")
    ctx.expect(most <= REPEATED, f"{most:.0%} of the refreshes showed no new picture while a marker moved")
