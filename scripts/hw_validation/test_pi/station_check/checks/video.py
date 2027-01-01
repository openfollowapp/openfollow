# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The station's own camera, which loses its power and gets it back."""

from __future__ import annotations

import time
from functools import partial

from ..moves import expect_move, push
from ..picture import BLOCK, HEIGHT, WIDTH, Picture
from ..plug import Plug
from ..registry import check
from ..runner import HOME, Context
from ..station import RigError
from .hud import expect_ball

NOTICE_S = 12.0  # to report the loss: the stall timeout of 3 s and one failed try
BOOT_S = 120.0  # for the camera to start and OpenFollow to find it
SAME = 12.0  # levels a block of the picture may change while no video arrives
KEPT_SHARE = 0.75  # the lost-video card and the marker cover the rest
CARD_SHARE = 0.005
MENU_S = 7.0  # after a start without video the settings open after 5 s
RED, ERROR_BLOCKS = 148.0, 60  # V, and how many blocks of the error have it: 126
LIT = 40.0  # the mean brightness of a picture; the settings on black have less
DARK = 60.0  # a camera with less leaves open whether it is on HDMI: the menus cover some of its picture


def _connected(ctx: Context) -> bool:
    return bool(ctx.station.stats()["video"]["connected"])


def _wait_for_video(ctx: Context) -> None:
    ctx.station.wait_until("the video of the camera", lambda: _connected(ctx), BOOT_S)


def _changed_share(before: Picture, now: Picture) -> float:
    pairs = zip(before.blocks(), now.blocks(), strict=True)
    changed = sum(abs(was[0] - is_[0]) > SAME for was, is_ in pairs)
    return changed / (WIDTH * HEIGHT / BLOCK**2)


def _steer(ctx: Context, what: str) -> None:
    """The 3D Mouse still moves marker 1, on the stage and on HDMI."""
    without = ctx.picture()
    motion = push(ctx, ctx.picos[1], "axis x 1000")
    expect_move(ctx, motion, what, 1, (1, 0, 0))
    place = ctx.station.position(1)
    expect_ball(ctx, f"{what}: marker 1", without, ctx.picture(), ctx.station.project(place)[0])
    ctx.station.place({1: HOME})


def outage(ctx: Context, seconds: float) -> None:
    _wait_for_video(ctx)
    time.sleep(2)
    before = ctx.picture()
    ctx.cut_camera(seconds)
    cut = time.monotonic()
    ctx.station.wait_until("the report of the lost video", lambda: not _connected(ctx), NOTICE_S)
    ctx.note("reported_after_s", round(time.monotonic() - cut, 1), f"at most {NOTICE_S:g}")
    time.sleep(1)
    share = _changed_share(before, ctx.picture())
    ctx.note("changed_percent", round(share * 100, 1), f"{CARD_SHARE * 100:g} to {100 - KEPT_SHARE * 100:g}")
    ctx.expect(share < 1 - KEPT_SHARE, f"without video {share:.0%} of the picture changed")
    ctx.expect(share > CARD_SHARE, "nothing on HDMI says that the video is lost")
    _steer(ctx, "without video")
    time.sleep(max(0.0, cut + seconds - time.monotonic()))
    _expect_back(ctx, ctx.camera_plug)
    time.sleep(2)
    share = _changed_share(before, ctx.picture())
    ctx.expect(share < 1 - KEPT_SHARE, f"with video again {share:.0%} of the picture are not as before")


def _expect_back(ctx: Context, plug: Plug) -> None:
    ctx.station.wait_until("the camera's power", plug.is_on, 5)
    begun = time.monotonic()
    _wait_for_video(ctx)
    ctx.note("back_after_s", round(time.monotonic() - begun, 1))


for _name, _seconds in (("short", 5), ("long", 60)):
    check(
        f"video.{_name}_outage", f"A camera without power for {_seconds} s comes back by itself",
        picos={1: "mouse3d"}, seconds=_seconds + 70, needs=("card", "camera_plug"), own_video=True,
    )(partial(outage, seconds=_seconds))  # fmt: skip


@check("video.camera", "The picture of the camera is on HDMI", seconds=10, needs=("card",), own_video=True)
def camera(ctx: Context) -> None:
    _wait_for_video(ctx)
    video = ctx.station.stats()["video"]
    ctx.note("source_fps", video["source_fps"])
    ctx.expect(
        video["phase"] == "decoding" and not video["failure_text"],
        f"the video is {video['phase']}: {video['failure_text']}",
    )
    ctx.expect(video["resolution"]["width"] > 0, "the video has no size")
    _expect_camera(ctx)


@check(
    "video.absent_at_start", "OpenFollow starts without the camera, says so, and shows it once it is there",
    picos={1: "mouse3d"}, seconds=150, needs=("card", "camera_plug"), own_video=True,
)  # fmt: skip
def absent_at_start(ctx: Context) -> None:
    _wait_for_video(ctx)
    ctx.spend_settings()
    ctx.cut_camera(300)
    try:
        ctx.station.wait_until("the report of the lost video", lambda: not _connected(ctx), NOTICE_S)
        ctx.station.restart()
        time.sleep(MENU_S)
        ctx.expect(not _connected(ctx), "OpenFollow reports video of a camera without power")
        red = sum(v > RED for _y, _u, v in ctx.picture().blocks())
        ctx.note("red_blocks", red, f"at least {ERROR_BLOCKS}")
        ctx.expect(red >= ERROR_BLOCKS, "the settings did not open with the error")
    finally:
        ctx.camera_plug.restore()
    _expect_back(ctx, ctx.camera_plug)
    time.sleep(2)
    ctx.station.place({1: HOME})
    expect_move(ctx, push(ctx, ctx.picos[1], "axis x 1000"), "with video again", 1, (1, 0, 0))
    _expect_camera(ctx)


def _expect_camera(ctx: Context) -> None:
    lit = [y for y, _u, _v in ctx.picture().blocks()]
    if sum(lit) / len(lit) > LIT:
        return
    light = ctx.station.call("camera_light", timeout=60)
    if light is None or light < DARK:
        raise RigError("HDMI is dark, and so is the camera or it does not answer: light what it looks at")
    ctx.expect(False, "HDMI shows no picture of the camera")
