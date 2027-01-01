# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The station's computer restarts, shuts down, and loses its power without a warning.

Before every cut the station is asked what else it would end. That the power was really gone shows on the plug, and
that the computer really started anew on its boot id.
"""

from __future__ import annotations

import contextlib
import random
import time
from dataclasses import dataclass

from ..moves import expect_move, push
from ..registry import check
from ..runner import HOME, Context
from ..station import SETTLE_S, RigError, StationError, StationLost
from .base import health

OFF_S = 8.0  # the capacitors of the power supply are empty long before
GONE_W = 0.5
HALTED_W, HALTED_S = 2.5, 5  # a Pi 5 that was shut down still draws 1.9, with OpenFollow running 6
SHUTDOWN_S = 60.0
BOOT_S = 120.0
WEB_S = 60.0
VIDEO_S = 120.0
SAVES = ({"max_height": 1.0, "origin_length": 1.0}, {"max_height": 2.0, "origin_length": 2.0})
SAVE_S = 3.0  # OpenFollow writes what was set over OSC a little later
RECORD_S = 30.0
LOST_S = 8.0  # of a recording: written to the disk every 2 s, and a file ends with a whole group of pictures


@dataclass
class Start:
    """A start of the station's computer that is due: its boot id before, and when it gets its power."""

    earlier: str
    at: float


def _expect_unused(ctx: Context, recording: str = "") -> None:
    """Whoever else uses the station keeps it running, also when that cannot be told."""
    try:
        holder = ctx.station.call("in_use", own_recording=recording)
    except StationError as exc:
        raise RigError(f"the station keeps running, it does not say who uses it: {exc}") from exc
    if holder:
        raise RigError(f"the station keeps running for {holder}")


def _cut(ctx: Context, recording: str = "") -> Start:
    """Take the station's power away. The plug gives it back after ``OFF_S`` by itself."""
    _expect_unused(ctx, recording)
    earlier = ctx.station.call("boot_id")
    ctx.station_plug.cut(OFF_S)
    start = Start(earlier, time.monotonic() + OFF_S)
    ctx.station.drop()
    ctx.station_plug.wait_below(GONE_W, OFF_S - 2)
    return start


def _ask(ctx: Context, action: str) -> None:
    """Restart or shut down over the web interface, which may end the connection before the answer is here."""
    with contextlib.suppress(StationError, StationLost):
        ctx.station.post(f"/api/station/{action}", {})
    ctx.station.drop()


def _expect_start(ctx: Context, start: Start, *, video_later: bool = False) -> None:
    """The station comes up by itself and is healthy; what it shows at each step is kept."""

    def reached(step: str) -> None:
        ctx.note(f"{step}_after_s", round(time.monotonic() - start.at, 1))
        ctx.keep_picture(step)

    ctx.station.wait_boot(start.earlier, start.at + BOOT_S - time.monotonic())
    reached("ssh")
    ctx.station.wait_until("the web interface", lambda: bool(ctx.station.stats()), WEB_S)
    reached("web")
    ctx.station.wait_ready()
    if video_later:
        return
    ctx.station.wait_until("the video", lambda: ctx.station.stats()["video"]["connected"], VIDEO_S)
    reached("video")
    _expect_healthy(ctx)


def _expect_healthy(ctx: Context) -> None:
    time.sleep(SETTLE_S)
    ctx.keep_picture("running")
    health(ctx)
    ctx.station.wait_until("the 3D Mouse", lambda: bool(ctx.station.slot(1).get("connected")), 10)
    ctx.station.place({1: HOME, 2: HOME})
    expect_move(ctx, push(ctx, ctx.picos[1], "axis x 1000"), "after the start", 1, (1, 0, 0))


def _saved(ctx: Context, body: dict[str, float]) -> dict[str, str]:
    """The sums of the settings once OpenFollow has written the whole file itself and nothing else is on its way."""
    ctx.station.post("/api/config/grid", body)
    time.sleep(SAVE_S)
    digests: dict[str, str] = ctx.station.call("digests")
    return digests


def _changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))


def _expect_unchanged(ctx: Context, before: dict[str, str]) -> None:
    changed = _changed(before, ctx.station.call("digests"))
    ctx.expect(not changed, f"changed since: {', '.join(changed)}")


@check("power.restart", "Restart in the web interface restarts the station", picos={1: "mouse3d"}, seconds=90)
def restart(ctx: Context) -> None:
    before = _saved(ctx, SAVES[0])
    _expect_unused(ctx)
    start = Start(ctx.station.call("boot_id"), time.monotonic())
    _ask(ctx, "restart")
    _expect_start(ctx, start)
    _expect_unchanged(ctx, before)


@check(
    "power.shutdown", "Shut down in the web interface ends the station, and power starts it",
    picos={1: "mouse3d"}, seconds=100, needs=("station_plug",),
)  # fmt: skip
def shutdown(ctx: Context) -> None:
    before = _saved(ctx, SAVES[0])
    _expect_unused(ctx)
    earlier = ctx.station.call("boot_id")
    asked = time.monotonic()
    try:
        _ask(ctx, "shutdown")
        low = 0

        def halted() -> bool:
            nonlocal low
            time.sleep(1)
            low = low + 1 if ctx.station_plug.watts() < HALTED_W else 0
            return low >= HALTED_S

        ctx.station.wait_until("the shutdown", halted, SHUTDOWN_S)
        ctx.note("off_after_s", round(time.monotonic() - asked - HALTED_S, 1))
        ctx.note("halted_w", ctx.station_plug.watts())
    finally:  # a station that was shut down starts only after its power was away
        ctx.station_plug.cut(OFF_S)
    _expect_start(ctx, Start(earlier, time.monotonic() + OFF_S))
    _expect_unchanged(ctx, before)


@check(
    "power.loss_idle", "A station that loses its power starts again as it was",
    picos={1: "mouse3d"}, seconds=85, needs=("station_plug",),
)  # fmt: skip
def loss_idle(ctx: Context) -> None:
    before = _saved(ctx, SAVES[0])
    _expect_start(ctx, _cut(ctx))
    _expect_unchanged(ctx, before)


@check(
    "power.loss_saving", "Settings saved while the power goes are the old or the new ones",
    picos={1: "mouse3d"}, seconds=85, needs=("station_plug",),
)  # fmt: skip
def loss_saving(ctx: Context) -> None:
    ctx.spend_settings()
    known = [_saved(ctx, body) for body in SAVES]
    ctx.expect(known[0] != known[1], "saving did not change the settings")
    ctx.station.call("keep_saving", path="/api/config/grid", bodies=SAVES)
    ctx.station.wait_until("saving over and over", lambda: ctx.station.call("saves") >= 3, 30)
    time.sleep(random.random())  # noqa: S311  # nosec B311 - any moment of a save
    ctx.note("saves", ctx.station.call("saves"))
    _expect_start(ctx, _cut(ctx))
    after = ctx.station.call("digests")
    _expect_unchanged(ctx, min(known, key=lambda each: len(_changed(each, after))))


@check(
    "power.loss_recording", "A recording cut off by the power plays until shortly before",
    picos={1: "mouse3d"}, seconds=170, needs=("station_plug",), own_video=True,
)  # fmt: skip
def loss_recording(ctx: Context) -> None:
    ctx.station.wait_until("the video of the camera", lambda: ctx.station.stats()["video"]["connected"], VIDEO_S)
    name = ctx.record()
    ctx.station.wait_until("the recording", lambda: _elapsed(ctx) >= RECORD_S, RECORD_S + 30)
    lasted = _elapsed(ctx)
    _expect_start(ctx, _cut(ctx, name))
    found = ctx.station.call("recording", name=name, timeout=120)
    lasted -= found["about"]["files"][0]["started_s"] or 0.0  # it waits for a whole picture
    played = sum(seconds for _pictures, seconds in found["videos"])
    ctx.note("recorded_s", round(lasted, 1))
    ctx.note("plays_s", round(played, 1), f"at least {lasted - LOST_S:.1f}")
    ctx.expect(found["about"]["state"] == "interrupted", f"the recording is {found['about']['state']}")
    ctx.expect(played >= lasted - LOST_S, f"of {lasted:.0f} s only {played:.0f} s play")
    again = ctx.record()
    ctx.station.wait_until("another recording", lambda: _elapsed(ctx) >= 3, 30)
    ctx.expect(again != name, "the new recording has the name of the old one")


def _elapsed(ctx: Context) -> float:
    return ctx.station.get("/api/recording")["elapsed_s"] or 0.0


@check(
    "power.loss_together", "Station and camera lose their power, and the camera is back later",
    picos={1: "mouse3d"}, seconds=130, needs=("station_plug", "camera_plug"), own_video=True,
)  # fmt: skip
def loss_together(ctx: Context) -> None:
    before = _saved(ctx, SAVES[0])
    ctx.station.wait_until("the video of the camera", lambda: ctx.station.stats()["video"]["connected"], VIDEO_S)
    ctx.cut_camera(300)
    try:
        _expect_start(ctx, _cut(ctx), video_later=True)
        ctx.expect(not ctx.station.stats()["video"]["connected"], "it reports video of a camera without power")
    finally:
        ctx.camera_plug.restore()
    begun = time.monotonic()
    ctx.station.wait_until("the video of the camera", lambda: ctx.station.stats()["video"]["connected"], VIDEO_S)
    ctx.note("video_after_camera_s", round(time.monotonic() - begun, 1))
    _expect_healthy(ctx)
    _expect_unchanged(ctx, before)
