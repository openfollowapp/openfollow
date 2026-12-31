# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The base test: the station is healthy, and a 3D Mouse moves a marker."""

from __future__ import annotations

import time

from ..registry import check
from ..runner import Context

SPEED = 2.0  # marker_move_speeds in station_profile.toml
HOME = (0.0, 0.0, 1.6)


@check("base.health", "The station is healthy", seconds=5)
def health(ctx: Context) -> None:
    before = ctx.station.stats()
    time.sleep(2)
    stats = ctx.station.stats()
    frames = stats["playback"]["frame_count_total"] - before["playback"]["frame_count_total"]
    power = stats["system"]["power"]
    ctx.note("frames_per_s", round(frames / (stats["timestamp"] - before["timestamp"]), 1))
    ctx.note("temperature_c", stats["system"]["temperature_c"])
    ctx.note("video", stats["video"]["phase"])

    failed = ctx.station.call("failed_services")
    ctx.expect(not failed, f"failed services: {', '.join(failed)}")
    ctx.expect(not power["under_voltage"] and not power["throttled"], "the Pi reports undervoltage or throttling")
    ctx.expect(frames > 80, f"the frame clock made {frames} steps in 2 s")
    ctx.expect(stats["video"]["connected"], f"no video: {stats['video']['failure_text'] or stats['video']['phase']}")
    senders = [sender["label"] for sender in stats["network"]["senders"] if sender["state"] != "ok"]
    ctx.expect(not senders, f"outputs not sending: {', '.join(senders)}")


@check("base.mouse3d", "A 3D Mouse moves its marker and resets it", picos=(1,), seconds=5)
def mouse3d(ctx: Context) -> None:
    pico = ctx.picos[1]
    with ctx.station.track(1) as motion:
        pico.do("axis x 1000")
        time.sleep(1)
        pico.do("release")
        time.sleep(0.5)
    along_x, along_y, along_z = motion.moved(1)
    speed = motion.speed(1, 0)
    ctx.note("moved_m", round(along_x, 2))
    ctx.note("speed_m_s", round(speed, 2))
    ctx.expect(abs(abs(speed) - SPEED) < 0.1 * SPEED, f"marker 1 moved at {speed:.2f} m/s instead of {SPEED} m/s")
    ctx.expect(max(abs(along_y), abs(along_z)) < 0.01, f"it also moved {along_y:.2f} m in Y and {along_z:.2f} m in Z")

    stopped = ctx.station.position(1)
    time.sleep(0.5)
    ctx.expect(ctx.station.position(1) == stopped, "marker 1 kept moving after the axis was released")

    pico.press("left")
    ctx.station.wait_until("the reset of marker 1", lambda: ctx.station.position(1) == HOME, 2)
