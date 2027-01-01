# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What the station makes of PSN from another system: the test Pi sends marker 2, which the station only views."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator, Sequence

from ..psn_packets import FRAMES, NAMES, PsnFrame
from ..registry import check
from ..runner import HOME, Context
from ..senders import sending_psn
from ..station import RigError, StationError
from .hud import NEAR_PX, expect_ball
from .outputs import AXES, AXES_CASES, NEAR_M

ARRIVE_S = 1.0
GONE_S = 2.0  # a marker that is no longer sent keeps its place this long
LIVE_S = 5.0  # until saved settings work
LOOKS = 10
ELSEWHERE = (-2.1, 2.4, 0.7)


def _seen(ctx: Context) -> tuple[float, float, float] | None:
    """Where the station has marker 2, ``None`` when it has none."""
    try:
        return ctx.station.position(2)
    except StationError as exc:
        if "HTTP Error 404" in str(exc):
            return None
        raise


def _view(ctx: Context) -> None:
    """Have the station only view marker 2, which then has no place until somebody sends it."""

    def nobody_sends() -> bool:
        for _ in range(LOOKS):  # a packet of another device may be just about to arrive
            if _seen(ctx) is not None:
                return False
            time.sleep(0.05)
        return True

    ctx.spend_settings()
    ctx.station.post("/api/markers/selection", {"changes": {"2": "view"}})
    try:
        ctx.station.wait_until("marker 2 without a place", nobody_sends, LIVE_S)
    except StationError as exc:
        place = _seen(ctx) or ()
        try:
            ctx.station.place({2: ELSEWHERE})  # only a marker the station controls follows
        except StationError:
            raise RigError(f"another device on the network sends marker 2 over PSN, at {in_words(place)}") from exc
        ctx.expect(False, "the station still controls marker 2, which it is only to view")


@contextlib.contextmanager
def _sent(ctx: Context, frame: PsnFrame) -> Iterator[None]:
    network = ctx.station.call("network")
    if network["elsewhere"]:
        raise RigError("the station receives on another interface than the one the test Pi reaches it on")
    with sending_psn(network["test_pi"], network["psn_group"], frame.datagrams, NAMES):
        time.sleep(ARRIVE_S)
        yield


def _expect_place(ctx: Context, what: str, wanted: Sequence[float]) -> None:
    """Marker 2 is where the packets say and stays there, and marker 1 is not moved by them."""
    for _ in range(LOOKS):
        place = _seen(ctx)
        ctx.expect(place is not None, f"{what}: the station does not receive marker 2")
        assert place is not None
        ctx.expect(is_near(place, wanted), f"{what}: marker 2 is at {in_words(place)}, not {in_words(wanted)}")
        ctx.expect(ctx.station.is_at(1, HOME, NEAR_M), f"{what}: PSN moved marker 1, which the station controls itself")
        time.sleep(0.05)


def is_near(place: Sequence[float], wanted: Sequence[float]) -> bool:
    return len(place) == 3 and all(abs(is_ - should) <= NEAR_M for is_, should in zip(place, wanted, strict=True))


def in_words(place: Sequence[float]) -> str:
    return ", ".join(f"{value:.3f}" for value in place)


@check("psn.input_position", "A marker from another PSN system is where that says, and goes with it", seconds=13)
def position(ctx: Context) -> None:
    _view(ctx)
    for frame in FRAMES:
        with _sent(ctx, frame):
            _expect_place(ctx, frame.title, frame.place)
    ctx.station.wait_until("the end of marker 2, which nobody sends any more,", lambda: _seen(ctx) is None, GONE_S + 1)


@check("psn.input_axes", "The axis settings of PSN act on what the station receives", seconds=14)
def axes(ctx: Context) -> None:
    _view(ctx)
    frame = FRAMES[1]
    with _sent(ctx, frame):
        for settings, carried in (*AXES_CASES, ({}, (1, 2, 3))):
            changed = AXES | settings
            ctx.station.post("/api/config/psn", {"psn_axes_" + name: value for name, value in changed.items()})
            time.sleep(1.5)
            wanted = [0.0, 0.0, 0.0]
            for value, axis in zip(frame.place, carried, strict=True):
                wanted[abs(axis) - 1] = value if axis > 0 else -value
            what = ", ".join(f"{name} {value}" for name, value in settings.items()) or "the default axes"
            _expect_place(ctx, f"with {what}", wanted)


@check("psn.input_off", "PSN input that is off receives nothing", seconds=6)
def switched_off(ctx: Context) -> None:
    _view(ctx)
    with _sent(ctx, FRAMES[0]):
        _expect_place(ctx, "switched on", FRAMES[0].place)
        ctx.station.post("/api/config/features", {"psn_input": False})
        ctx.station.wait_until("PSN input off", lambda: _seen(ctx) is None, LIVE_S)
        for _ in range(LOOKS):
            ctx.expect(_seen(ctx) is None, "marker 2 came back while PSN input was off")
            time.sleep(0.1)
        ctx.station.post("/api/config/features", {"psn_input": True})
        ctx.station.wait_until("PSN input on again", lambda: _seen(ctx) is not None, LIVE_S)
        _expect_place(ctx, "switched on again", FRAMES[0].place)


@check("psn.input_hdmi", "HDMI shows a marker from another PSN system where it is", seconds=7, needs=("card",))
def on_hdmi(ctx: Context) -> None:
    _view(ctx)
    frames = FRAMES[:2]
    without = ctx.picture()
    pictures = []
    for frame in frames:
        with _sent(ctx, frame):
            pictures.append(ctx.picture())
    points = ctx.station.project(*(frame.place for frame in frames))
    worst = 0.0
    for frame, shown, point in zip(frames, pictures, points, strict=True):
        worst = max(worst, expect_ball(ctx, f"marker 2 {frame.title}", without, shown, point))
    ctx.note("worst_px", round(worst, 1), f"at most {NEAR_PX:g}")
