# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What PSN, OTP, RTTrPM and OSC carry, read as another device on the network reads it."""

from __future__ import annotations

import itertools
import time
import tomllib
from collections.abc import Mapping, Sequence
from functools import partial

from ..moves import push
from ..receivers import OSC, OTP, OTP_NAMES, PSN, PSN_INFO, RTTRPM, Frame, Place, Recording, Unreadable
from ..registry import check
from ..runner import PROFILE, SPEED, Context
from ..station import RigError

LABELS = {PSN: "PSN", OTP: "OTP", RTTRPM: "RTTrPM", OSC: "OSC"}
RATES = {PSN: 60, OTP: 60, RTTRPM: 60, OSC: 30}  # OpenFollow's own for PSN and OTP, else as in station_profile.toml
COUNTS_TO = {PSN: 1 << 8, OTP: 1 << 32, RTTRPM: 1 << 32}
SLOWEST, FASTEST = 0.9, 1.02  # share of the rate: a sender that pauses between packets stays a little below it
LONGEST_GAP_S = 0.1
NAMES_S = 12.0  # OTP sends its names every 10 s
NEAR_M = 0.001
# Both signs, the floor, and parts a rounding to centimetres would lose.
PLACES: tuple[Place, ...] = (
    (0.0, 0.0, 1.6),
    (3.25, 1.5, 0.0),
    (-4.123, 5.75, 2.5),
    (5.999, 0.25, 0.125),
    (-0.5, 3.333, 3.751),
)
OTP_SYSTEM = tomllib.loads(PROFILE)["otp_output"]["system_number"]
SECTIONS = {PSN: ("psn", "psn_axes_"), OTP: ("otp_output", "axes_"), RTTRPM: ("rttrpm_output", "axes_")}
AXES = {"up": "z", "swap_xy": False, "flip_x": False, "flip_y": False, "flip_z": False}
# Settings, and which stage axis (1 to 3) with which sign the wire then carries as X, Y and Z.
AXES_CASES: tuple[tuple[dict[str, str | bool], tuple[int, int, int]], ...] = (
    ({"up": "y_toward_audience"}, (1, 3, -2)),
    ({"up": "y_upstage"}, (1, 3, 2)),
    ({"swap_xy": True, "flip_x": True}, (-2, 1, 3)),
    ({"up": "y_upstage", "swap_xy": True, "flip_y": True, "flip_z": True}, (3, -1, -2)),
)


def received(ctx: Context, recording: Recording, output: str) -> list[Frame]:
    try:
        frames = recording.frames(output)
    except Unreadable as exc:
        ctx.expect(False, f"a packet cannot be read: {exc}")
        raise
    ctx.expect(bool(frames), f"nothing arrived over {output}")
    _expect_system(ctx, frames)
    return frames


def _expect_system(ctx: Context, frames: Sequence[Frame]) -> None:
    others = {system for frame in frames for system in frame.systems} - {OTP_SYSTEM}
    ctx.expect(not others, f"OTP speaks of system {others}, not {OTP_SYSTEM}")


def _names(ctx: Context) -> dict[int, str]:
    names = {number: name for number, name in ctx.station.marker_names().items() if number in (1, 2)}
    if len(set(names.values())) < 2:
        raise RigError("markers 1 and 2 have the same name, so RTTrPM cannot tell them apart")
    return names


def _expect_places(ctx: Context, output: str, wanted: Mapping[int, Place], what: str) -> None:
    """All that arrives over ``output`` within 0.2 s says where the markers are."""
    with ctx.receivers.record() as recording:
        time.sleep(0.2)
    # RTTrPM knows the names only.
    numbers = {name: number for number, name in _names(ctx).items()} if output == RTTRPM else {}
    seen = set()
    for frame in received(ctx, recording, output):
        for key, place in frame.places.items():
            marker = numbers.get(key) if isinstance(key, str) else key
            ctx.expect(marker is not None, f"{what}: RTTrPM carries a name that neither marker has")
            ctx.expect(marker in wanted, f"{what}: {LABELS[output]} carries marker {marker}")
            assert marker is not None
            seen.add(marker)
            off = max(abs(is_ - should) for is_, should in zip(place, wanted[marker], strict=True))
            ctx.expect(
                off <= NEAR_M,
                f"{what}: {LABELS[output]} has marker {marker} at {_text(place)}, not {_text(wanted[marker])}",
            )
    ctx.expect(seen == set(wanted), f"{what}: {LABELS[output]} carries only marker {', '.join(map(str, sorted(seen)))}")


def _text(place: Sequence[float]) -> str:
    return ", ".join(f"{value:.3f}" for value in place)


def _place(ctx: Context, places: Mapping[int, Place]) -> None:
    ctx.station.place(places)
    time.sleep(0.2)  # what was on its way has arrived


def position(ctx: Context, output: str) -> None:
    for number, place in enumerate(PLACES):
        places = {1: place, 2: PLACES[number - 1]}
        _place(ctx, places)
        _expect_places(ctx, output, places, f"place {number + 1}")


def rate(ctx: Context, output: str) -> None:
    names = _names(ctx)
    with ctx.receivers.record() as recording:
        time.sleep(NAMES_S if output == OTP else 10.0)
    frames = received(ctx, recording, output)
    if output == OSC:
        for marker in (1, 2):
            _expect_even(ctx, output, [frame for frame in frames if marker in frame.places])
        return
    _expect_even(ctx, output, frames)
    counts = [frame.sequence or 0 for frame in frames]
    missing = sum((then - now) % COUNTS_TO[output] - 1 for now, then in itertools.pairwise(counts))
    ctx.note("missing", missing, "0")
    ctx.expect(missing == 0, f"{missing} of {len(frames) + missing} packets are missing")
    if output in (PSN, OTP):
        named = [frame.names for frame in recording.frames(PSN_INFO if output == PSN else OTP_NAMES) if frame.names]
        _expect_system(ctx, recording.frames(OTP_NAMES))
        ctx.expect(bool(named), f"no names arrived over {LABELS[output]}")
        if output == OTP:  # its names end after 32 bytes, at a whole character
            names = {number: name.encode()[:32].decode(errors="ignore") for number, name in names.items()}
        ctx.expect(all(found == names for found in named), "the names are not those of the marker catalog")


def _expect_even(ctx: Context, output: str, frames: Sequence[Frame]) -> None:
    ctx.expect(len(frames) > 2, f"only {len(frames)} packets arrived over {LABELS[output]}")
    gaps = [then.at - now.at for now, then in itertools.pairwise(frames)]
    hz = len(gaps) / sum(gaps)
    ctx.note("rate_hz", round(hz, 2), f"{SLOWEST * RATES[output]:g} to {FASTEST * RATES[output]:g}")
    ctx.note("longest_gap_ms", round(max(gaps) * 1000, 1), f"below {LONGEST_GAP_S * 1000:g}")
    ctx.expect(
        SLOWEST * RATES[output] <= hz <= FASTEST * RATES[output],
        f"{LABELS[output]} arrives at {hz:.1f} packets/s, not {RATES[output]}",
    )
    ctx.expect(max(gaps) < LONGEST_GAP_S, f"{LABELS[output]} paused for {max(gaps) * 1000:.0f} ms")


def axes(ctx: Context, output: str) -> None:
    section, prefix = SECTIONS[output]
    places = {1: PLACES[2], 2: PLACES[4]}
    _place(ctx, places)
    for settings, carried in (*AXES_CASES, ({}, (1, 2, 3))):  # the last puts the test settings back
        changed = AXES | settings
        ctx.station.post(f"/api/config/{section}", {prefix + name: value for name, value in changed.items()})
        time.sleep(1.5)
        what = "with " + (", ".join(f"{name} {value}" for name, value in settings.items()) or "the default axes")
        wanted = {m: tuple(place[abs(n) - 1] * (1 if n > 0 else -1) for n in carried) for m, place in places.items()}
        _expect_places(ctx, output, wanted, what)
        for other in LABELS:
            if other != output:
                _expect_places(ctx, other, places, f"{LABELS[output]} {what}")


def switched_off(ctx: Context, output: str) -> None:
    _switch(ctx, output, False)
    time.sleep(2)
    with ctx.receivers.record() as recording:
        time.sleep(NAMES_S if output == OTP else 2.0)
    sent = sum(name == output for _at, name, _data in recording.datagrams)
    ctx.expect(not sent, f"{sent} packets arrived over {LABELS[output]} while it was off")
    _switch(ctx, output, True)
    time.sleep(3)
    _expect_places(ctx, output, {1: PLACES[0], 2: PLACES[0]}, "switched on again")


def _switch(ctx: Context, output: str, on: bool) -> None:
    if output == OSC:
        ctx.station.submit("/section/osc_binding/station-check", **({"enabled": "on"} if on else {}))
    else:
        ctx.station.post(f"/api/config/{SECTIONS[output][0]}", {"enabled": on})


for _output, _label in LABELS.items():
    check(f"{_output}.position", f"{_label} carries both markers to the millimetre", seconds=6)(
        partial(position, output=_output)
    )
    check(f"{_output}.rate", f"{_label} arrives evenly and complete", seconds=13)(partial(rate, output=_output))
    if _output in SECTIONS:
        check(f"{_output}.axes", f"The axis settings of {_label} act on it alone", seconds=12)(
            partial(axes, output=_output)
        )
    if _output != PSN:
        check(f"{_output}.off", f"{_label} sends nothing while it is off", seconds=18 if _output == OTP else 8)(
            partial(switched_off, output=_output)
        )


@check("psn.speed", "PSN carries the speed of a marker that moves", picos={1: "mouse3d"}, seconds=12)
def speed(ctx: Context) -> None:
    for index, (axis, way) in enumerate((("x", 1), ("y", -1), ("z", -1))):
        for sign in (1, -1):
            with ctx.receivers.record() as recording:
                push(ctx, ctx.picos[1], f"axis {axis} {sign * 1000}")
                time.sleep(0.5)
            wanted = [sign * way * SPEED if i == index else 0.0 for i in range(3)]
            frames = received(ctx, recording, PSN)
            whole = all({1, 2} <= set(frame.places) & set(frame.speeds) for frame in frames)
            ctx.expect(whole, f"{axis} {sign:+d}: PSN lacks the place or the speed of a marker")
            ctx.expect(all(frame.valid.get(1) == 1.0 for frame in frames), "PSN marks marker 1 as not valid")
            way_there = frames[-1].places[1][index] - frames[0].places[1][index]
            for frame in frames:
                gone = (frame.places[1][index] - frames[0].places[1][index]) / way_there if way_there else 0.0
                if 0.4 < gone < 0.8:
                    _expect_speed(ctx, f"{axis} {sign:+d}", frame.speeds[1], wanted)
                _expect_speed(ctx, f"{axis} {sign:+d}, marker 2", frame.speeds[2], (0.0, 0.0, 0.0))
            ctx.expect(abs(way_there) > 1.0, f"{axis} {sign:+d}: marker 1 moved {abs(way_there):.2f} m")
            _expect_speed(ctx, f"{axis} {sign:+d}, at rest", frames[-1].speeds[1], (0.0, 0.0, 0.0))


def _expect_speed(ctx: Context, what: str, is_: Place, wanted: Sequence[float]) -> None:
    off = max(abs(a - b) for a, b in zip(is_, wanted, strict=True))
    ctx.expect(off <= 0.05 * SPEED, f"{what}: PSN carries the speed {_text(is_)}, not {_text(wanted)}")
