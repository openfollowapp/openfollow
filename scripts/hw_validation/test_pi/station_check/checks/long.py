# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""A show of three hours: real movements over OSC, the camera's video, and once an hour something goes wrong."""

from __future__ import annotations

import base64
import csv
import gzip
import struct
import time
import zlib
from collections.abc import Callable
from pathlib import Path
from statistics import median

from ..receivers import OSC, OTP, PSN, RTTRPM
from ..registry import check
from ..runner import Context
from ..station import SETTLE_S
from ..testdata import FOLDER
from .outputs import LABELS, received

HOURS = 3
HOUR_S = 3600.0
LOOK_S = 60.0  # how often everything is measured
SAMPLE_S = 5.0  # of the outputs
LEAST_FPS = 50.0  # of the frame clock over a minute, which video and movement slow down a little
LEAST_HZ = {PSN: 50.0, OTP: 50.0, RTTRPM: 50.0, OSC: 50.0}  # OSC sends 30 a second for each of two markers
CAMERA_AT, CAMERA_S = 1500.0, 60.0  # in each hour: when the camera loses its power, and for how long
MOUSE_AT, MOUSE_S = 2400.0, 10.0  # and when the 3D Mouse is pulled
BACK_S = 180.0  # after which everything has to be as before
MAX_C = 80.0  # the Pi throttles from there
MAX_GROWTH_MB = 40.0  # an hour


def movement(folder: Path) -> str:
    """The movement of both markers as ``Agent.op_play`` takes it: rows of a time and two places."""
    tracks = []
    for marker in (1, 2):
        with gzip.open(folder / f"marker{marker}.csv.gz", "rt", encoding="utf-8") as file:
            tracks.append([(r["t"], r["input_x"], r["input_y"], r["input_z"]) for r in csv.DictReader(file)])
    rows, at, before = bytearray(), 0.0, 0.0
    for one, other in zip(*tracks, strict=True):
        now = float(one[0])
        at += min(now - before, 1.0)  # the interval of the show is cut out
        before = now
        rows += struct.pack("<7f", at, *map(float, (*one[1:], *other[1:])))
    return base64.b64encode(zlib.compress(bytes(rows))).decode()


@check(
    "long.show", "A show of three hours with a camera that fails and a 3D Mouse that is pulled",
    picos={1: "mouse3d"}, seconds=round(HOURS * HOUR_S), needs=("receivers", "camera_plug"), data="show-2h",
    own_video=True,
)  # fmt: skip
def show(ctx: Context) -> None:
    station = ctx.station
    station.wait_until("the video of the camera", lambda: station.stats()["video"]["connected"], BACK_S)
    begun, clock = time.monotonic(), station.call("time")
    station.call("play", rows=movement(FOLDER / "show-2h"), timeout=120)
    station.motions.clear()
    memory: list[tuple[float, float]] = []
    events: list[str] = []
    paces: list[float] = []
    errors: list[str] = []
    slowest: dict[str, float] = {}
    hottest = 0.0
    due = [
        (hour * HOUR_S + at, what)
        for hour in range(HOURS)
        for at, what in ((CAMERA_AT, _pull_camera), (MOUSE_AT, _pull_mouse))
    ]

    def minute() -> str:
        return f"{(time.monotonic() - begun) / 60:.1f}"

    def lost(what: str) -> None:
        events.append(f"{what} lost at {minute()} min with {held:.0f} MB")

    try:
        while (now := time.monotonic() - begun) < HOURS * HOUR_S:
            ctx.renew()
            if due and now >= due[0][0]:
                errors += station.call("log_errors", since=clock)
                clock = station.call("time")
                _at, pull = due.pop(0)
                held = station.call("memory")
                pull(ctx, lost)
                events[-1] += f" and back at {minute()} min"
                events[-1] += f" with {station.call('memory'):.0f} MB"
                if pull is _pull_camera:  # each attempt to reach it is reported as an error, which is no fault
                    errors += [line for line in station.call("log_errors", since=clock) if "[ERROR]" not in line]
                    clock = station.call("time")
            before = station.stats()
            _expect_outputs(ctx, slowest, now)
            time.sleep(LOOK_S - SAMPLE_S)
            stats = station.stats()
            frames = stats["playback"]["frame_count_total"] - before["playback"]["frame_count_total"]
            fps = frames / (stats["timestamp"] - before["timestamp"])
            paces.append(fps)
            ctx.expect(fps >= LEAST_FPS, f"after {now / 60:.0f} min the frame clock made {fps:.0f} steps a second")
            ctx.expect(stats["video"]["connected"], f"after {now / 60:.0f} min no video: {stats['video']['phase']}")
            hottest = max(hottest, stats["system"]["temperature_c"])
            power = stats["system"]["power"]
            ctx.expect(
                hottest < MAX_C and not power["throttled"] and not power["under_voltage"],
                f"after {now / 60:.0f} min the Pi has {hottest:.0f} degrees, throttles or lacks voltage",
            )
            memory.append((time.monotonic() - begun, station.call("memory")))
    finally:
        for name, value in slowest.items():
            ctx.note(f"slowest_{name}_per_s", round(value, 2), f"at least {LEAST_HZ[name]:g}")
        every = max(1, len(paces) // 12)
        ctx.note("frames_per_s", [round(pace, 1) for pace in paces[::every]])
        if paces:
            ctx.note("slowest_frames_per_s", round(min(paces), 2), f"at least {LEAST_FPS:g}")
        if hottest:
            ctx.note("hottest_c", hottest, f"below {MAX_C:g}")
        ctx.note("events", events)
        ctx.note("memory_mb_by_minute", [f"{at / 60:.1f}={mb:.0f}" for at, mb in memory])
        played = station.connected and station.call("play_stop")  # last, as a station that is gone raises here
    ctx.expect(played, "the movement ended early")
    growth = _growth(memory)
    ctx.note("memory_growth_mb_per_h", round(growth, 1), f"at most {MAX_GROWTH_MB:g}")
    ctx.expect(growth <= MAX_GROWTH_MB, f"OpenFollow takes {growth:.0f} MB more memory every hour")
    errors += station.call("log_errors", since=clock)
    ctx.note("errors_in_log", len(errors), "0")
    ctx.expect(not errors, "the log has errors:\n" + "\n".join(errors[:20]))


def _growth(memory: list[tuple[float, float]]) -> float:
    """MB an hour, from the middle of the first third to that of the last; what a start takes does not count."""
    third = max(1, len(memory) // 3)
    first, last = memory[:third], memory[-third:]
    hours = (median(at for at, _ in last) - median(at for at, _ in first)) / HOUR_S
    return (median(mb for _, mb in last) - median(mb for _, mb in first)) / hours if hours else 0.0


def _expect_outputs(ctx: Context, slowest: dict[str, float], now: float) -> None:
    with ctx.receivers.record() as recording:
        time.sleep(SAMPLE_S)
    for output, least in LEAST_HZ.items():
        hz = len(received(ctx, recording, output)) / SAMPLE_S
        slowest[output] = min(slowest.get(output, hz), hz)
        ctx.expect(hz >= least, f"after {now / 60:.0f} min {LABELS[output]} brings {hz:.0f} packets a second")


def _pull_camera(ctx: Context, lost: Callable[[str], None]) -> None:
    def connected() -> bool:
        return bool(ctx.station.stats()["video"]["connected"])

    ctx.cut_camera(CAMERA_S)
    lost("camera")
    ctx.station.wait_until("the report of the lost video", lambda: not connected(), CAMERA_S)
    time.sleep(CAMERA_S)
    ctx.station.wait_until("the video of the camera", connected, BACK_S)


def _pull_mouse(ctx: Context, lost: Callable[[str], None]) -> None:
    pico = ctx.picos[1]
    pico.unplug()
    lost("3D Mouse")
    ctx.station.wait_until("the loss of the 3D Mouse", lambda: not ctx.station.slot(1).get("connected"), MOUSE_S)
    time.sleep(MOUSE_S)
    pico.plug("mouse3d")
    ctx.station.wait_until("the 3D Mouse", lambda: bool(ctx.station.slot(1).get("connected")), SETTLE_S)
