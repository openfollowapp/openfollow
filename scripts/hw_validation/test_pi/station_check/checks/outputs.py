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
from statistics import median

from ..moves import push
from ..receivers import (
    OSC,
    OTP,
    OTP_ADVERTISEMENTS,
    OTP_NAMES,
    OTP_PORT,
    PSN,
    PSN_INFO,
    RTTRPM,
    Frame,
    Place,
    Recording,
    Unreadable,
    read_otp,
)
from ..registry import check
from ..runner import PROFILE, SPEED, Context
from ..senders import ask
from ..station import RigError

LABELS = {PSN: "PSN", OTP: "OTP", RTTRPM: "RTTrPM", OSC: "OSC"}
RATES = {PSN: 60, OTP: 60, RTTRPM: 60, OSC: 30}  # OpenFollow's own for PSN and OTP, else as in station_profile.toml
COUNTS_TO = {PSN: 1 << 8, OTP: 1 << 32, RTTRPM: 1 << 32}
SLOWEST, FASTEST = 0.9, 1.02  # share of the rate: a sender that pauses between packets stays a little below it
LONGEST_GAP_S = 0.1
NAMES_S = 12.0  # OTP sends its names every 10 s
ADVERTISED_S = 10.0  # OpenFollow's own choice: E1.59 has a sender answer requests, and has receivers list modules
ANSWERED_S = 5.0  # E1.59, table A-29: OTP_SYSTEM_ADVERTISEMENT_MAX_BACKOFF, and the same for the names
ANSWERS_BETWEEN = 1000  # more than other receivers ask for between two lists
FULL_S = 3.0  # E1.59, table A-29: OTP_TRANSFORM_FULL_POINT_SET_TIMING_MAX
NEAR_M = 0.001
OLDEST_S = 0.05  # a place when it is sent: three frames of the station
OFF_LINE_M = 0.009  # where a marker was when it was measured; taken for when it was sent, it is off by 14 mm and more
LATE_SHARE = 0.1  # of the places may be older or dated too late: now and then the station needs long for a frame
POSITION = (0, 1)  # the module of E1.59, section 16.1
GROUP = 1  # OpenFollow puts all its markers in this one
# A receiver asks for the systems and for the names: packed by the layers of https://github.com/dsmurfin/OTPKit.
ASKS = (
    bytes.fromhex(
        "4f54502d45312e3539000000000200500000000102030405060708090a0b0c0d0e0f000000080000000000000000004120726563"
        "6569766572000000000000000000000000000000000000000000000003000d00000000000100050000000000"
    ),
    bytes.fromhex(
        "4f54502d45312e3539000000000200500000000102030405060708090a0b0c0d0e0f000000090000000000000000004120726563"
        "6569766572000000000000000000000000000000000000000000000002000d00000000000100050000000000"
    ),
)
ASK_OPTIONS = 91  # where its highest bit makes an answer of a question, 13.3 and 14.3
# Both signs, the floor, and parts a rounding to centimetres would lose.
PLACES: tuple[Place, ...] = (
    (0.0, 0.0, 1.6),
    (3.25, 1.5, 0.0),
    (-4.123, 5.75, 2.5),
    (5.999, 0.25, 0.125),
    (-0.5, 3.333, 3.751),
)
TEST_SETTINGS = tomllib.loads(PROFILE)
OTP_SYSTEM = TEST_SETTINGS["otp_output"]["system_number"]
# A field with a setting, and values over its whole range.
MARKS = {
    OTP: ("priority", (200, 0, TEST_SETTINGS["otp_output"]["priority"])),
    RTTRPM: ("context", (0xFEDCBA98, TEST_SETTINGS["rttrpm_output"]["context"])),
}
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
    others = recording.frames({PSN: PSN_INFO, OTP: OTP_NAMES}.get(output, output))
    split = {frame.parts for frame in (*frames, *others)} - {1}
    ctx.expect(not split, f"{LABELS[output]} speaks of {split} packets for two markers, which come in one")
    if output == RTTRPM:
        oldest = max(max(frame.latencies.values(), default=0) for frame in frames)
        ctx.note("stated_latency_ms", oldest, f"at most {OLDEST_S * 1000:g}, 0 also when unknown")
        ctx.expect(oldest <= OLDEST_S * 1000, f"RTTrPM says that a place is {oldest} ms old")
    if output == OTP:
        full = [frame.at for frame in frames if frame.full]
        apart = [then - now for now, then in itertools.pairwise([frames[0].at, *full, frames[-1].at])]
        ctx.expect(max(apart) <= FULL_S, f"OTP sends no full point set for {max(apart):.1f} s")
    if output in (PSN, OTP):
        named = [frame.names for frame in recording.frames(PSN_INFO if output == PSN else OTP_NAMES) if frame.names]
        _expect_system(ctx, recording.frames(OTP_NAMES))
        ctx.expect(bool(named), f"no names arrived over {LABELS[output]}")
        if output == OTP:  # its names end after 32 bytes, at a whole character
            names = {number: name.encode()[:32].decode(errors="ignore") for number, name in names.items()}
        ctx.expect(all(found == names for found in named), "the names are not those of the marker catalog")
        _expect_sender(ctx, output, (*frames, *others) if output == OTP else others)


def _expect_sender(ctx: Context, output: str, frames: Sequence[Frame]) -> None:
    name = ctx.station.get("/api/config/psn")["psn_system_name"]
    if output == OTP:
        name = name.encode()[:32].decode(errors="ignore")
    found = {frame.sender for frame in frames}
    ctx.expect(found == {name}, f"{LABELS[output]} does not carry the name of the station")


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


def times(ctx: Context, output: str) -> None:
    """PSN, chapters PSN_DATA_PACKET_HEADER and PSN_DATA_TRACKER_TIMESTAMP; E1.59, sections 8.4 and 9.6."""
    with ctx.receivers.record() as recording:
        push(ctx, ctx.picos[1], "axis x 1000")
        time.sleep(0.5)
    frames = received(ctx, recording, output)
    label = LABELS[output]
    names = recording.frames(PSN_INFO) if output == PSN else []
    for kind in (frames, names):  # a packet of one kind may overtake one of the other
        sent = [frame.sent or 0 for frame in kind]
        ctx.expect(all(now < then for now, then in itertools.pairwise(sent)), f"the time in {label} does not rise")
    whole = all(frame.measured.keys() & frame.places.keys() >= {1, 2} for frame in frames)
    ctx.expect(whole, f"{label} does not say where a marker is and when it was there")
    ages = [(frame.sent or 0) - measured for frame in frames for measured in frame.measured.values()]
    old = sum(age > OLDEST_S * 1e6 for age in ages)
    ctx.note("oldest_ms", round(max(ages) / 1000, 1))
    ctx.note("places_old", old, f"at most {LATE_SHARE:.0%} of {len(ages)}")
    ctx.expect(min(ages) >= 0, f"{label} was sent before a marker was where it is")
    ctx.expect(old <= LATE_SHARE * len(ages), f"{label} has places up to {max(ages) / 1000:.0f} ms old, {old} times")
    behind = [frame.at - (frame.sent or 0) / 1e6 for frame in (*frames, *names)]
    strays = max(behind) - min(behind)
    ctx.note("clock_strays_ms", round(strays * 1000, 1), f"below {LONGEST_GAP_S * 1000:g}")
    ctx.expect(strays < LONGEST_GAP_S, f"the clock of {label} and that of the test Pi differ by {strays:.3f} s")
    _expect_line(ctx, label, [(frame.measured[1] / 1e6, frame.places[1][0]) for frame in frames])


def _expect_line(ctx: Context, label: str, way: Sequence[tuple[float, float]]) -> None:
    """The marker moves evenly, so each place tells when it was there."""
    gone = way[-1][1] - way[0][1]
    ctx.expect(gone > 1.0, f"marker 1 moved {gone:.2f} m")
    middle = [place - SPEED * at for at, place in way if 0.25 < (place - way[0][1]) / gone < 0.85]
    ctx.expect(len(middle) > 10, f"{label} has marker 1 in {len(middle)} places while it moves")
    off = [abs(start - median(middle)) for start in middle]
    strays = sum(far > OFF_LINE_M for far in off)
    ctx.note("farthest_off_mm", round(max(off) * 1000, 1))
    ctx.note("places_off", strays, f"at most {LATE_SHARE:.0%} of {len(off)}")
    ctx.expect(
        strays <= LATE_SHARE * len(off),
        f"{label} has marker 1 up to {max(off) * 1000:.0f} mm from where it was at that time, {strays} times",
    )


def marks(ctx: Context, output: str) -> None:
    """RTTrP, field Context; E1.59, section 9.3."""
    name, values = MARKS[output]
    for value in values:  # the last puts the test settings back
        ctx.station.post(f"/api/config/{SECTIONS[output][0]}", {name: value})
        time.sleep(1.5)
        with ctx.receivers.record() as recording:
            time.sleep(0.5)
        for frame in received(ctx, recording, output):
            found = {frame.context} if output == RTTRPM else set(frame.priorities.values())
            ctx.expect(found == {value}, f"{LABELS[output]} carries the {name} {found}, not {value}")


@check("otp.advertisements", "OTP says every 10 s what it sends", seconds=23)
def advertisements(ctx: Context) -> None:
    """E1.59, sections 6.7 for the counts and 9.4, 10, 12.4, 13.5 and 14.5 for what they hold."""
    with ctx.receivers.record() as recording:
        time.sleep(2 * ADVERTISED_S + 1)
    points = received(ctx, recording, OTP)
    for frame in points:
        ctx.expect(frame.points == {(GROUP, 1), (GROUP, 2)}, f"OTP has the groups and points {sorted(frame.points)}")
        ctx.expect(frame.modules == {POSITION}, f"OTP carries the modules {frame.modules}")
    every = received(ctx, recording, OTP_NAMES)
    wanted = {"modules": [f for f in every if f.modules], "names": [f for f in every if f.names]}
    wanted["systems"] = [f for f in every if f.systems and not f.names]
    for what, frames in wanted.items():
        ctx.expect(len(frames) >= 2, f"OTP advertised its {what} {len(frames)} times in {2 * ADVERTISED_S + 1:g} s")
        for now, then in itertools.pairwise(frames):
            apart = then.at - now.at
            ctx.expect(abs(apart - ADVERTISED_S) <= 1, f"OTP advertised its {what} again after {apart:.1f} s")
            rise = ((then.sequence or 0) - (now.sequence or 0)) % COUNTS_TO[OTP]
            # An answer to another receiver counts too, and only that one hears it. Modules are no answer.
            follows = rise == 1 if what == "modules" else 1 <= rise <= ANSWERS_BETWEEN
            ctx.expect(follows, f"the count of the {what} OTP advertises goes from {now.sequence} to {then.sequence}")
    ctx.expect(all(f.modules == {POSITION} for f in wanted["modules"]), "OTP advertises other modules than it sends")
    ctx.expect(all(f.points == points[0].points for f in wanted["names"]), "OTP names other points than it sends")


@check("otp.answers", "OTP answers a receiver that asks for its systems and the names of its points", seconds=14)
def answers(ctx: Context) -> None:
    """E1.59, sections 7.2.2.2, 7.3.2.2 and 15.1."""
    network = ctx.station.call("network")
    if network["elsewhere"]:
        raise RigError("the station receives on another interface than the one the test Pi reaches it on")

    def heard(questions: Sequence[bytes]) -> list[tuple[float, Frame]]:
        found = ask(network["test_pi"], OTP_ADVERTISEMENTS, OTP_PORT, questions, ANSWERED_S + 1)
        try:
            return [(after, read_otp(data)) for after, data, sender in found if sender == network["station"]]
        except Unreadable as exc:
            ctx.expect(False, f"an answer cannot be read: {exc}")
            raise

    found = heard(ASKS)
    names = _names(ctx)
    for what, frames in {
        "names": [frame for _, frame in found if frame.names],
        "systems": [frame for _, frame in found if not frame.names],
    }.items():
        ctx.expect(len(frames) == 1, f"OTP answered {len(frames)} times to the question for its {what}")
        _expect_system(ctx, frames)
        ctx.expect(frames[0].systems == {OTP_SYSTEM}, f"the answer about the {what} names no system")
        _expect_sender(ctx, OTP, frames)
        if what == "names":
            wanted = {number: name.encode()[:32].decode(errors="ignore") for number, name in names.items()}
            ctx.expect(frames[0].names == wanted, "the names are not those of the marker catalog")
            ctx.expect(frames[0].points == {(GROUP, 1), (GROUP, 2)}, "OTP names other points than it sends")
    latest = max(after for after, _ in found)
    ctx.note("answered_after_s", round(latest, 2), f"at most {ANSWERED_S:g}")
    ctx.expect(latest <= ANSWERED_S + LONGEST_GAP_S, f"OTP answered after {latest:.1f} s")
    marked = [question[:ASK_OPTIONS] + b"\x80" + question[ASK_OPTIONS + 1 :] for question in ASKS]
    ctx.expect(not heard(marked), "OTP answered what is an answer itself")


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


for _output in (PSN, OTP):
    check(
        f"{_output}.times",
        f"The timestamps of {LABELS[_output]} say when a marker was where it is",
        picos={1: "mouse3d"},
        seconds=5,
    )(partial(times, output=_output))
for _output, (_mark, _values) in MARKS.items():
    check(f"{_output}.{_mark}", f"{LABELS[_output]} carries the {_mark} that is set", seconds=3 * len(_values))(
        partial(marks, output=_output)
    )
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
