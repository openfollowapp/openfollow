# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What the station makes of OSC from another system: the test Pi steers markers 1 and 2 over the network."""

from __future__ import annotations

import contextlib
import itertools
import struct
import time
from collections.abc import Callable
from typing import Any

from ..osc_packets import MARKER_1, MARKER_2_X, MARKER_2_Y, MOVES, NO_PROFILES, PARKS, PROFILES, REFUSED
from ..receivers import Place
from ..registry import check
from ..runner import HOME, Context
from ..senders import OscSender
from ..station import StationError
from .outputs import NEAR_M
from .psn_input import in_words, is_near

ARRIVE_S = 2.0
LIVE_S = 5.0  # until saved settings work
LOOKS = 10
GROUP = "239.20.20.21"  # not the one OpenFollow suggests, which a system on the network may send to
BURST_S = 3.0
BURSTS = 60  # a second
AT_ONCE = 20
FRAMES = 40  # a second, as in base.health
LOST = 0.01  # the share that may be lost: OpenFollow pauses now and then, and the next message makes up for it
MOVES_SEEN = 30


def _sender(ctx: Context) -> OscSender:
    network = ctx.station.call("network")
    return OscSender(network["test_pi"], network["station"], ctx.station.get("/api/config/osc")["port"])


def _with(packet: bytes, *numbers: float) -> bytes:
    """``packet`` with other numbers at its end."""
    return packet[: -4 * len(numbers)] + struct.pack(f">{len(numbers)}f", *numbers)


def _expect_arrival(ctx: Context, what: str, marker: int, place: Place) -> None:
    try:
        ctx.station.wait_until("the move", lambda: ctx.station.is_at(marker, place, NEAR_M), ARRIVE_S)
    except StationError:
        ctx.expect(
            False, f"{what}: marker {marker} is at {in_words(ctx.station.position(marker))}, not {in_words(place)}"
        )


def _expect_still(ctx: Context, what: str, marker: int, place: Place) -> None:
    now = ctx.station.position(marker)
    ctx.expect(is_near(now, place), f"{what}: marker {marker} went from {in_words(place)} to {in_words(now)}")


def _follow(ctx: Context, sender: OscSender, what: str, place: Place) -> None:
    """Move marker 1 and wait for it: whatever was sent before has had its effect by then."""
    sender.send(_with(MARKER_1, *place))
    _expect_arrival(ctx, f"the message after {what}", 1, place)


@check("osc.input_position", "OSC from another system puts a marker where it says", seconds=8, needs=("receivers",))
def position(ctx: Context) -> None:
    places: dict[int, Place] = {1: HOME, 2: HOME}
    with _sender(ctx) as sender:
        for title, packet, moved in MOVES:
            for marker, wanted in moved.items():
                x, y, z = (was if new is None else new for was, new in zip(places[marker], wanted, strict=True))
                places[marker] = x, y, z
            sender.send(packet)
            for marker in sorted(places, key=lambda marker: marker not in moved):
                _expect_arrival(ctx, title, marker, places[marker])
            time.sleep(0.1)
            for marker, place in places.items():
                _expect_still(ctx, f"after {title}", marker, place)


@check("osc.input_refused", "OSC that is wrong moves nothing", seconds=20, needs=("receivers",))
def refused(ctx: Context) -> None:
    whole = MOVES[0].packet
    damaged = [
        ("an empty packet", b""),
        ("zeros", bytes(40)),
        ("noise", bytes(range(255, 155, -1))),
        # Not cut within its last number: python-osc fills that up, as Reaktor leaves out its closing zeros.
        *((f"the first {length} bytes of a message", whole[:length]) for length in range(1, len(whole) - 3)),
        ("a character before the numbers", whole.replace(b",fff\0\0\0\0", b",cfff\0\0\0\0\0\0A")),
        ("a message without the comma", whole.replace(b",fff", b"ffff")),
        ("a bundle with a part of two gigabytes", _bundle(0x7FFFFFFF, whole)),
        ("a bundle with a part of less than nothing", _bundle(0xFFFFFFFC, whole)),
        ("a bundle that ends within its part", _bundle(len(whole), whole[:12])),
    ]
    with _sender(ctx) as sender:
        for count, (title, packet) in enumerate((*REFUSED, *damaged)):
            sender.send(packet)
            _follow(ctx, sender, title, (0.25 + count % 2, 0.5, 1.0))
            _expect_still(ctx, title, 2, HOME)


def _bundle(size: int, part: bytes) -> bytes:
    return b"#bundle\0" + struct.pack(">QI", 1, size) + part


@check(
    "osc.input_commands", "OSC parks markers and sets their prediction",
    picos={2: "mouse3d"}, seconds=12, needs=("receivers",),
)  # fmt: skip
def commands(ctx: Context) -> None:
    ctx.spend_settings()

    def saved(name: str) -> Any:
        return ctx.station.get("/api/config")[name]

    def parked() -> tuple[set[int], Any]:
        return set(saved("parked_marker_ids")), ctx.station.slot(2).get("parked")

    def profiles() -> dict[int, str]:
        return {int(marker): profile for marker, profile in saved("marker_prediction_profiles").items()}

    with _sender(ctx) as sender:
        for count, (title, packet, wanted) in enumerate(PARKS):
            sender.send(packet)
            _expect_state(ctx, title, parked, (wanted, 2 in wanted))
            place = (-1.0 - count, 1.5, 0.5)
            sender.send(_with(MOVES[0].packet, *place))
            _expect_arrival(ctx, f"{title}, and moved over OSC", 2, place)
        for title, packet, chosen in PROFILES:
            sender.send(packet)
            _expect_state(ctx, f"prediction {title}", profiles, chosen)
        sender.send(PROFILES[0].packet, *NO_PROFILES)
        _expect_state(ctx, "prediction fast, then only what is no profile", profiles, PROFILES[0].profiles)


def _expect_state(ctx: Context, what: str, now: Callable[[], Any], wanted: Any) -> None:
    """``now`` becomes ``wanted`` and stays it."""
    with contextlib.suppress(StationError):
        ctx.station.wait_until("the change", lambda: now() == wanted, ARRIVE_S)
    time.sleep(0.5)
    found = now()
    ctx.expect(found == wanted, f"{what}: the station has {found}, not {wanted}")


@check(
    "osc.input_burst", "Thousands of OSC messages a second are taken in their order", seconds=6, needs=("receivers",)
)
def burst(ctx: Context) -> None:
    steps = round(BURST_S * BURSTS) * AT_ONCE
    ctx.station.place({1: (-4.0, 2.0, 1.0), 2: (-4.0, 5.0, HOME[2])})
    port = ctx.station.get("/api/config/osc")["port"]
    dropped, before = ctx.station.call("udp_drops", port=port), ctx.station.stats()
    with _sender(ctx) as sender, ctx.station.track(1, 2) as motion:
        begun = time.monotonic()
        for step in range(1, steps + 1):
            x = -4.0 + 8.0 * step / steps
            sender.send(_with(MARKER_1, x, 2.0, 1.0), _with(MARKER_2_X, x), _with(MARKER_2_Y, 4.0 - x / 4))
            if step % AT_ONCE == 0:
                time.sleep(max(0.0, begun + step / AT_ONCE / BURSTS - time.monotonic()))
        took = time.monotonic() - begun
        time.sleep(0.2)
        sender.send(_with(MARKER_1, 4.0, 2.0, 1.0), _with(MARKER_2_X, 4.0), _with(MARKER_2_Y, 3.0))
        _expect_arrival(ctx, "after the burst", 1, (4.0, 2.0, 1.0))
        _expect_arrival(ctx, "after the burst", 2, (4.0, 3.0, HOME[2]))
    stats = ctx.station.stats()
    frames = stats["playback"]["frame_count_total"] - before["playback"]["frame_count_total"]
    rate = frames / (stats["timestamp"] - before["timestamp"])
    dropped = ctx.station.call("udp_drops", port=port) - dropped
    ctx.note("sent_per_s", round(3 * steps / took))
    ctx.note("dropped", dropped, f"at most {3 * steps * LOST:.0f}")
    ctx.note("frames_per_s", round(rate, 1), f"at least {FRAMES}")
    ctx.expect(rate >= FRAMES, f"the frame clock made {rate:.1f} steps a second during the burst")
    ctx.expect(
        dropped <= 3 * steps * LOST, f"the station had no room for {dropped} of {3 * steps} messages and dropped them"
    )
    for marker in (1, 2):
        way = [x for _, x, *_ in motion.of(marker)]
        back = max((was - now for was, now in zip(way, way[1:], strict=False)), default=0.0)
        ctx.expect(back <= NEAR_M, f"marker {marker} jumped back by {back:.3f} m: messages out of their order")
        seen = len(set(way))
        ctx.expect(seen >= MOVES_SEEN, f"marker {marker} was seen in {seen} places during the burst")


@check(
    "osc.input_senders", "Only allowed senders and the chosen group reach OSC input", seconds=14, needs=("receivers",)
)
def senders(ctx: Context) -> None:
    ctx.spend_settings()
    steps = itertools.count()

    with _sender(ctx) as sender:

        def moves(group: str = "") -> bool:
            """Whether marker 2 follows the test Pi."""
            place = (-4.0 + next(steps) * 0.02, 1.0, 0.5)  # a new one each time, as a marker may be where it was
            sender.send(_with(MOVES[0].packet, *place), group=group)
            time.sleep(0.2)
            return ctx.station.is_at(2, place, NEAR_M)

        def expect_follows(what: str, follows: bool, group: str = "", **settings: Any) -> None:
            if settings:
                ctx.station.post("/api/config/osc", settings)
            with contextlib.suppress(StationError):
                ctx.station.wait_until(what, lambda: moves(group) == follows, LIVE_S)
                if follows:
                    return
            ctx.expect(not follows, f"{what}: marker 2 does not follow the test Pi")
            for _ in range(LOOKS):
                ctx.expect(not moves(group), f"{what}: marker 2 follows the test Pi")

        here = ctx.station.call("network")["test_pi"]
        expect_follows("allowed", True)
        expect_follows("not among the allowed senders", False, allowed_sender_ips=["127.0.0.1"])
        ctx.station.place({1: (1.0, 1.0, 1.0)})  # from the station itself, which is allowed
        expect_follows("any sender allowed", True, allowed_sender_ips=[])
        ctx.expect(not moves(GROUP), "marker 2 follows a multicast group that is not set")
        expect_follows("sent to the multicast group", True, GROUP, multicast_group=GROUP, allowed_sender_ips=[here])
        expect_follows("sent to the station alone, with a multicast group", True)
        expect_follows("OSC input off", False, enabled=False)
        expect_follows("OSC input on again", True, enabled=True)
