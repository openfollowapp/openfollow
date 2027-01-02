# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Video that is not 16:9, and video with pixels that are not square: what HDMI and the full snapshot make of it."""

from __future__ import annotations

import time
from collections.abc import Mapping

from .. import video
from ..picture import Box, fitted, outline
from ..registry import check
from ..runner import HOME, Context
from ..sender import RADIUS
from ..station import CheckFailed
from .hud import NEAR_PX, PLACES, expect_ball

# Each has another size than the one before, which shows that OpenFollow has the new one.
SQUARE = ("1080p-4x3", "1080p", "480p-4x3")
NOT_SQUARE = ("576p-4x3", "1080p-narrow", "576p-16x9")
CONNECT_S = 30.0
SETTLE_S = 3.0  # until the HUD has followed the new shape
EDGE_PX = 4  # the card shifts the picture by one or two
OVAL = 0.02  # the slightest wrong shape here is off by 6 %
SNAPSHOT_S = 5.0


@check(
    "video.square_pixels", "4:3 video has its shape on HDMI and in the full snapshot, also after 16:9",
    seconds=70, needs=("card", "test_video"),
)  # fmt: skip
def square_pixels(ctx: Context) -> None:
    _expect_shapes(ctx, SQUARE)


@check(
    "video.other_pixels", "Video with pixels that are not square has its shape on HDMI and in the full snapshot",
    seconds=70, needs=("card", "test_video"),
)  # fmt: skip
def other_pixels(ctx: Context) -> None:
    _expect_shapes(ctx, NOT_SQUARE)


def _expect_shapes(ctx: Context, sizes: tuple[str, ...]) -> None:
    ctx.spend_settings()
    network, wrong = ctx.station.call("network"), []
    for name in sizes:
        source = video.Source("circle", name, 25)
        clip, mount = video.prepare(source), f"/{name}"  # an address of its own, else OpenFollow changes nothing
        with video.sending(source, clip, network, mount):
            _have_shown(ctx, source.settings(network["test_pi"], mount))
            if faults := _faults(ctx, name):
                wrong.append(f"{video.SIZES[name].title}: {', '.join(faults)}")
    ctx.expect(not wrong, "; ".join(wrong))


def _size(ctx: Context) -> tuple[int, int] | None:
    now = ctx.station.stats()["video"]
    return (now["resolution"]["width"], now["resolution"]["height"]) if now["connected"] else None


def _have_shown(ctx: Context, settings: Mapping[str, str]) -> None:
    before = _size(ctx)
    ctx.station.submit("/section/video_source", **settings)
    ctx.station.wait_until("the change to the new video", lambda: _size(ctx) not in (None, (0, 0), before), CONNECT_S)
    time.sleep(SETTLE_S)


def _faults(ctx: Context, name: str) -> list[str]:
    shape = float(video.SIZES[name].shape)
    faults = _snapshot_faults(ctx, name, shape)
    shown = ctx.picture()
    ctx.pictures[name] = shown
    found = outline(shown)
    if found is None:
        return [*faults, "the circle is not on HDMI"]
    wanted = fitted(shape)
    off = max(abs(is_ - to_be) for is_, to_be in zip(found.video, wanted, strict=True))
    ctx.note(f"{name}_edges_off_px", off, f"at most {EDGE_PX}")
    left, top, right, bottom = found.circle
    oval = (right - left) / (bottom - top) - 1
    ctx.note(f"{name}_oval_percent", round(oval * 100, 1), f"{-OVAL * 100:g} to {OVAL * 100:g}")
    large = (bottom - top) / (2 * RADIUS * (found.video[3] - found.video[1])) - 1
    if off > EDGE_PX:
        faults.append(f"the video is on HDMI at {_words(found.video)}, not {_words(wanted)}")
    if abs(oval) > OVAL:
        faults.append(f"the circle is {right - left} wide and {bottom - top} high on HDMI")
    elif abs(large) > OVAL:
        faults.append("HDMI does not show the whole picture")
    return faults or _marker_faults(ctx, name, wanted)


def _words(box: Box) -> str:
    return f"{box[0]}, {box[1]} to {box[2]}, {box[3]}"


def _snapshot_faults(ctx: Context, name: str, shape: float) -> list[str]:
    deadline = time.monotonic() + SNAPSHOT_S
    while True:  # the first may still be one of the video before
        width, height = ctx.station.call("snapshot_size")
        if (right := abs(width / height / shape - 1) <= OVAL) or time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    ctx.note(f"{name}_snapshot", f"{width} x {height}")
    return [] if right else [f"the full snapshot is {width} x {height}"]


def _marker_faults(ctx: Context, name: str, box: Box) -> list[str]:
    places = {1: PLACES[1], 2: PLACES[2]}
    ctx.station.place({1: HOME, 2: HOME})
    without = ctx.picture()
    ctx.station.place(places)
    shown, worst = ctx.picture(), 0.0
    for (marker, place), point in zip(places.items(), ctx.station.project(*places.values(), video=box), strict=True):
        try:
            worst = max(worst, expect_ball(ctx, f"marker {marker} at {place}", without, shown, point))
        except CheckFailed as exc:
            return [str(exc)]
    ctx.note(f"{name}_markers_off_px", round(worst, 1), f"at most {NEAR_PX:g}")
    return []
