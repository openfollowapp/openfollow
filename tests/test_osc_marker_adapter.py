# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for :class:`OscMarkerAdapter`.

The adapter is the surface that ``InputManager`` calls every frame:
``flush_updates()`` returns a sparse ``dict[int, dict[str, float]]`` of
pending axis writes per marker. The consumer fills missing axes from the
marker's current position before applying. Covers triple/per-axis dispatch,
start/stop lifecycle, and the real-UDP round-trip.
"""

from __future__ import annotations

import math
import socket
import struct
import time
from typing import Any

import pytest

from openfollow.osc.input import _SPLITS_TO_HOLD, OscMarkerAdapter
from openfollow.osc.paths import MarkerPath, PathOscAdapter
from openfollow.osc.service import _PYTHONOSC_AVAILABLE, OscService
from openfollow.runtime.marker_velocity import MarkerVelocityState, estimate_marker_velocity
from tests._ports import bind_free_udp_port

pytestmark = pytest.mark.unit

# ---------------------------------------------------------------------------
# Hermetic dispatch – invoke the handlers directly, no socket
# ---------------------------------------------------------------------------


def _adapter() -> OscMarkerAdapter:
    return OscMarkerAdapter(OscService(), port=12345)


def _listening_adapter(svc: OscService, **kwargs: Any) -> tuple[OscMarkerAdapter, int]:
    """Started adapter on a free port, plus the port it took.

    The adapter takes its port at construction, so a lost port race has to
    rebuild it rather than re-``start()`` the same one.
    """
    built: list[OscMarkerAdapter] = []

    def _start(port: int) -> None:
        adapter = OscMarkerAdapter(svc, port=port, **kwargs)
        adapter.start()
        built.append(adapter)

    port = bind_free_udp_port(_start)
    return built[-1], port


class _RecordingService:
    """Records what ``start_listener`` was actually called with.

    The input-manager tests assert on the adapter's constructor argument, which
    cannot see whether ``start`` then hands it to the service - so the pin can
    be dropped between the two with every one of them still green.
    """

    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    def subscribe(self, _pattern: str, _handler: Any) -> None:
        pass

    def unsubscribe(self, _pattern: str) -> None:
        pass

    def start_listener(self, port: int, **kwargs: Any) -> None:
        self.kwargs = {"port": port, **kwargs}

    def stop_listener(self) -> None:
        pass


@pytest.mark.parametrize("iface", ["10.0.0.9", "", None])
def test_start_hands_the_multicast_interface_to_the_service(iface: str | None) -> None:
    """All three states have to survive the hop: an address pins the
    membership, "" leaves it to the routing table, and None holds none at all."""
    service = _RecordingService()
    OscMarkerAdapter(service, port=9001, multicast_group="239.1.2.3", multicast_iface=iface).start()
    assert service.kwargs["multicast_iface"] == iface
    assert service.kwargs["multicast_group"] == "239.1.2.3"


def test_start_hands_the_interface_name_to_the_service() -> None:
    service = _RecordingService()
    OscMarkerAdapter(service, port=9001, multicast_iface="10.0.0.9", multicast_iface_name="eth1").start()
    assert service.kwargs["multicast_iface_name"] == "eth1"


def test_handle_routes_three_floats_into_pending() -> None:
    a = _adapter()
    a._handle_triple("/marker/0", 1.0, 2.0, 3.0)
    assert a.flush_updates() == {0: {"x": 1.0, "y": 2.0, "z": 3.0}}


def test_handle_handles_multiple_marker_ids() -> None:
    a = _adapter()
    a._handle_triple("/marker/0", 1.0, 0.0, 0.0)
    a._handle_triple("/marker/2", 0.0, 1.0, 0.0)
    a._handle_triple("/marker/3", 0.0, 0.0, 1.0)
    assert a.flush_updates() == {
        0: {"x": 1.0, "y": 0.0, "z": 0.0},
        2: {"x": 0.0, "y": 1.0, "z": 0.0},
        3: {"x": 0.0, "y": 0.0, "z": 1.0},
    }


def test_handle_later_triple_overwrites_earlier() -> None:
    a = _adapter()
    a._handle_triple("/marker/0", 1.0, 1.0, 1.0)
    a._handle_triple("/marker/0", 9.0, 9.0, 9.0)
    assert a.flush_updates() == {0: {"x": 9.0, "y": 9.0, "z": 9.0}}


def test_handle_drops_address_with_wrong_part_count() -> None:
    a = _adapter()
    a._handle_triple("/marker", 1.0, 2.0, 3.0)
    a._handle_triple("/marker/0/extra", 1.0, 2.0, 3.0)
    assert a.flush_updates() == {}


def test_handle_drops_non_finite_values() -> None:
    # NaN/inf must not reach a marker position (they'd serialise into PSN).
    a = _adapter()
    a._handle_triple("/marker/0", float("nan"), 1.0, 2.0)
    a._handle_triple("/marker/1", float("inf"), 1.0, 2.0)
    a._handle_axis("x", "/marker/2/x", float("-inf"))
    assert a.flush_updates() == {}


@pytest.mark.parametrize("far", [10_000.1, -10_000.1, 1e300])
def test_a_coordinate_no_stage_has_is_dropped(far: float) -> None:
    a = _adapter()
    a._handle_triple("/marker/0", 1.0, far, 2.0)
    a._handle_axis("x", "/marker/1/x", far)
    assert a.flush_updates() == {}


def test_the_furthest_coordinate_is_kept() -> None:
    a = _adapter()
    a._handle_triple("/marker/0", 10_000.0, -10_000.0, 0.0)
    assert a.flush_updates() == {0: {"x": 10_000.0, "y": -10_000.0, "z": 0.0}}


def test_handle_drops_non_integer_marker_id() -> None:
    a = _adapter()
    a._handle_triple("/marker/foo", 1.0, 2.0, 3.0)
    assert a.flush_updates() == {}


def test_handle_drops_message_with_too_few_args() -> None:
    a = _adapter()
    a._handle_triple("/marker/0", 1.0, 2.0)
    a._handle_triple("/marker/1")
    assert a.flush_updates() == {}


def test_handle_drops_message_with_non_numeric_args() -> None:
    a = _adapter()
    a._handle_triple("/marker/0", "hello", 2.0, 3.0)
    a._handle_triple("/marker/1", None, None, None)
    assert a.flush_updates() == {}


@pytest.mark.parametrize("flag", [True, False])
def test_handle_drops_a_boolean_coordinate(flag: bool) -> None:
    """An OSC ``T`` / ``F`` is a toggle, not 1 m or 0 m."""
    a = _adapter()
    a._handle_triple("/marker/0", flag, 2.0, 3.0)
    a._handle_triple("/marker/1", 1.0, 2.0, flag)
    assert a.flush_updates() == {}


def test_flush_updates_clears_queue() -> None:
    a = _adapter()
    a._handle_triple("/marker/0", 1.0, 2.0, 3.0)
    assert a.flush_updates() == {0: {"x": 1.0, "y": 2.0, "z": 3.0}}
    assert a.flush_updates() == {}


def test_port_property_exposes_configured_port() -> None:
    a = OscMarkerAdapter(OscService(), port=9999)
    assert a.port == 9999


# ---------------------------------------------------------------------------
# Per-axis dispatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("axis", ["x", "y", "z"])
def test_handle_axis_writes_single_axis(axis: str) -> None:
    a = _adapter()
    a._handle_axis(axis, f"/marker/4/{axis}", 7.5)
    assert a.flush_updates() == {4: {axis: 7.5}}


def test_handle_axis_merges_multiple_axes_for_same_marker() -> None:
    a = _adapter()
    a._handle_axis("x", "/marker/1/x", 1.0)
    a._handle_axis("y", "/marker/1/y", 2.0)
    a._handle_axis("z", "/marker/1/z", 3.0)
    assert a.flush_updates() == {1: {"x": 1.0, "y": 2.0, "z": 3.0}}


def test_handle_axis_later_overwrites_earlier_same_axis() -> None:
    a = _adapter()
    a._handle_axis("x", "/marker/0/x", 1.0)
    a._handle_axis("x", "/marker/0/x", 9.0)
    assert a.flush_updates() == {0: {"x": 9.0}}


def test_handle_axis_drops_wrong_path_depth() -> None:
    a = _adapter()
    # Two segments – looks like a triple address, not a per-axis one.
    a._handle_axis("x", "/marker/0", 1.0)
    # Four segments – extra trailing token.
    a._handle_axis("x", "/marker/0/x/extra", 1.0)
    assert a.flush_updates() == {}


def test_handle_axis_drops_when_axis_param_disagrees_with_address() -> None:
    a = _adapter()
    a._handle_axis("x", "/marker/0/y", 1.0)  # bound axis ≠ address
    assert a.flush_updates() == {}


def test_handle_axis_drops_unknown_axis_name() -> None:
    a = _adapter()
    a._handle_axis("w", "/marker/0/w", 1.0)
    assert a.flush_updates() == {}


def test_handle_axis_drops_non_integer_marker_id() -> None:
    a = _adapter()
    a._handle_axis("x", "/marker/foo/x", 1.0)
    assert a.flush_updates() == {}


def test_handle_axis_drops_wrong_arg_count() -> None:
    a = _adapter()
    a._handle_axis("x", "/marker/0/x")  # zero args
    a._handle_axis("y", "/marker/0/y", 1.0, 2.0)  # too many
    assert a.flush_updates() == {}


def test_handle_axis_drops_non_numeric_arg() -> None:
    a = _adapter()
    a._handle_axis("x", "/marker/0/x", "nope")
    a._handle_axis("y", "/marker/0/y", None)
    assert a.flush_updates() == {}


@pytest.mark.parametrize("flag", [True, False])
def test_handle_axis_drops_a_boolean_arg(flag: bool) -> None:
    a = _adapter()
    a._handle_axis("x", "/marker/0/x", flag)
    assert a.flush_updates() == {}


def test_per_axis_after_triple_overwrites_only_that_axis() -> None:
    """Triple seeds all three axes; a per-axis write that arrives later
    in the same window updates one key without disturbing the others."""
    a = _adapter()
    a._handle_triple("/marker/0", 1.0, 2.0, 3.0)
    a._handle_axis("x", "/marker/0/x", 9.0)
    assert a.flush_updates() == {0: {"x": 9.0, "y": 2.0, "z": 3.0}}


def test_triple_after_per_axis_clears_partial_state() -> None:
    """A triple is the operator's "use exactly these three values"
    signal – any per-axis writes queued earlier in the window are
    discarded so the resulting state is unambiguous."""
    a = _adapter()
    a._handle_axis("x", "/marker/0/x", 100.0)
    a._handle_axis("y", "/marker/0/y", 200.0)
    a._handle_triple("/marker/0", 1.0, 2.0, 3.0)
    assert a.flush_updates() == {0: {"x": 1.0, "y": 2.0, "z": 3.0}}


# ---------------------------------------------------------------------------
# Lifecycle – start/stop idempotence
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
def test_start_idempotent_on_second_call() -> None:
    svc = OscService()
    a, _ = _listening_adapter(svc)
    listener_first = svc._listener
    a.start()
    assert svc._listener is listener_first
    a.stop()


@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
def test_stop_idempotent_when_not_started() -> None:
    svc = OscService()
    a = OscMarkerAdapter(svc, port=12345)
    a.stop()


@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
def test_start_subscribes_triple_and_per_axis_patterns() -> None:
    svc = OscService()
    a, _ = _listening_adapter(svc)
    try:
        assert "/marker/*" in svc._subscriptions
        assert "/marker/*/x" in svc._subscriptions
        assert "/marker/*/y" in svc._subscriptions
        assert "/marker/*/z" in svc._subscriptions
    finally:
        a.stop()
    # Stop must remove every pattern – no stale mappings left on the
    # shared service for other callers to inherit.
    assert "/marker/*" not in svc._subscriptions
    assert "/marker/*/x" not in svc._subscriptions
    assert "/marker/*/y" not in svc._subscriptions
    assert "/marker/*/z" not in svc._subscriptions


@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
def test_start_unsubscribes_on_bind_failure() -> None:
    svc = OscService()
    blocker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    blocker.bind(("127.0.0.1", 0))
    port = blocker.getsockname()[1]
    a = OscMarkerAdapter(svc, port=port)
    try:
        with pytest.raises(OSError):
            a.start()
        for pattern in (
            "/marker/*",
            "/marker/*/x",
            "/marker/*/y",
            "/marker/*/z",
        ):
            assert pattern not in svc._subscriptions
    finally:
        blocker.close()


# ---------------------------------------------------------------------------
# Integration – real UDP round-trip
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
def test_real_udp_send_round_trips_through_adapter() -> None:
    """Wire-level proof: send via ``OscService.send`` to the adapter's
    own listener port, observe the dispatch via ``flush_updates``."""
    svc = OscService()
    adapter, port = _listening_adapter(svc)
    try:
        svc.send(
            "/marker/2",
            [3.5, -1.25, 0.0],
            host="127.0.0.1",
            port=port,
        )
        deadline = time.monotonic() + 1.0
        updates: dict[int, dict[str, float]] = {}
        while time.monotonic() < deadline and not updates:
            updates = adapter.flush_updates()
            if not updates:
                time.sleep(0.01)
        assert updates == {2: {"x": 3.5, "y": -1.25, "z": 0.0}}
    finally:
        adapter.stop()
        svc.shutdown()


def _packet(address: bytes, tags: bytes, data: bytes) -> bytes:
    """An OSC message written by hand, so a packet no builder makes can be sent."""
    return b"".join(text + b"\0" * (4 - len(text) % 4) for text in (address, tags)) + data


@pytest.mark.integration
@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
@pytest.mark.parametrize(
    "packet",
    [
        pytest.param(
            _packet(b"/marker/2", b",cfff", struct.pack(">Ifff", ord("A"), 1.0, 2.0, 3.0)),
            id="character-before-the-position",
        ),
        pytest.param(_packet(b"/marker/2", b",qfff", struct.pack(">Ifff", 7, 1.0, 2.0, 3.0)), id="unknown-type-tag"),
        pytest.param(_packet(b"/marker/2", b",fff", struct.pack(">ff", 1.0, 2.0)), id="third-float-missing"),
        pytest.param(_packet(b"/marker/2/z", b",f", b""), id="only-float-missing"),
    ],
)
def test_a_packet_that_does_not_start_with_a_whole_position_moves_no_marker(packet: bytes) -> None:
    svc = OscService()
    adapter, port = _listening_adapter(svc)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(packet, ("127.0.0.1", port))
            # Read in order, so its arrival says the packet before it was handled.
            sender.sendto(_packet(b"/marker/9", b",fff", struct.pack(">fff", 4.0, 5.0, 6.0)), ("127.0.0.1", port))
        deadline = time.monotonic() + 1.0
        updates: dict[int, dict[str, float]] = {}
        while time.monotonic() < deadline and 9 not in updates:
            updates |= adapter.flush_updates()
            if 9 not in updates:
                time.sleep(0.01)
        assert updates == {9: {"x": 4.0, "y": 5.0, "z": 6.0}}
    finally:
        adapter.stop()
        svc.shutdown()


@pytest.mark.integration
@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
def test_real_udp_per_axis_round_trip() -> None:
    svc = OscService()
    adapter, port = _listening_adapter(svc)
    try:
        svc.send("/marker/2/y", [1.5], host="127.0.0.1", port=port)
        deadline = time.monotonic() + 1.0
        updates: dict[int, dict[str, float]] = {}
        while time.monotonic() < deadline and not updates:
            updates = adapter.flush_updates()
            if not updates:
                time.sleep(0.01)
        assert updates == {2: {"y": 1.5}}
    finally:
        adapter.stop()
        svc.shutdown()


@pytest.mark.integration
@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
def test_real_udp_dispatch_respects_allowlist() -> None:
    """The adapter inherits the listener's allowlist filter – packets
    from a non-allowed sender are dropped before reaching ``flush``."""
    svc = OscService()
    # Bind to a specific source address so we can demonstrate filtering;
    # localhost is in the allowlist, "192.0.2.1" wouldn't be (TEST-NET-1).
    adapter, port = _listening_adapter(svc, allowed_sender_ips=["192.0.2.1"])
    try:
        svc.send(
            "/marker/0",
            [1.0, 2.0, 3.0],
            host="127.0.0.1",
            port=port,
        )
        # Wait long enough that the packet would have arrived if accepted.
        time.sleep(0.2)
        assert adapter.flush_updates() == {}
    finally:
        adapter.stop()
        svc.shutdown()


# ---------------------------------------------------------------------------
# Park / unpark
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["2", "all"])
@pytest.mark.parametrize("args", [(), (1,), (0,), (1.0,), ("x", 2)])
def test_park_and_unpark_ignore_their_arguments(target: str, args: tuple[Any, ...]) -> None:
    """A console button sends 1 on press and 0 on release: both land on one state."""
    marker_id = None if target == "all" else 2
    a = _adapter()
    a._handle_park(True, f"/marker/{target}/park", *args)
    assert a.flush_parks() == [(marker_id, True)]
    a._handle_park(False, f"/marker/{target}/unpark", *args)
    assert a.flush_parks() == [(marker_id, False)]


def test_park_commands_come_out_once_in_arrival_order() -> None:
    """A message for every marker never outranks a later one for a single marker, nor the other way round."""
    a = _adapter()
    a._handle_park(True, "/marker/2/park", 1)
    a._handle_park(False, "/marker/all/unpark", 1)
    a._handle_park(True, "/marker/3/park", 0)
    assert a.flush_parks() == [(None, False), (3, True)]
    assert a.flush_parks() == []


def test_a_park_flood_between_two_frames_keeps_every_marker_s_latest_request() -> None:
    """A stalled frame loop must not lose a park for one marker under a burst for others."""
    a = _adapter()
    a._handle_park(True, "/marker/5/park")
    for i in range(300):
        a._handle_park(i % 2 == 0, f"/marker/{1 + i % 4}/{'park' if i % 2 == 0 else 'unpark'}")
    assert sorted(a.flush_parks(), key=str) == [(1, True), (2, False), (3, True), (4, False), (5, True)]


@pytest.mark.parametrize(
    ("requests", "expected"),
    [
        # A later message for every marker supersedes everything before it.
        ([("2", True), ("all", False), ("3", True), ("all", True)], [(None, True)]),
        # A later message for one marker supersedes that marker's earlier one only.
        ([("2", True), ("all", False), ("2", False)], [(None, False), (2, False)]),
        ([("2", True), ("3", True), ("2", False)], [(3, True), (2, False)]),
    ],
)
def test_park_requests_keep_only_what_a_later_one_does_not_supersede(
    requests: list[tuple[str, bool]], expected: list[tuple[int | None, bool]]
) -> None:
    a = _adapter()
    for target, parked in requests:
        a._handle_park(parked, f"/marker/{target}/{'park' if parked else 'unpark'}")
    assert a.flush_parks() == expected


@pytest.mark.parametrize(
    ("parked", "address"),
    [
        (True, "/marker/x/park"),
        (True, "/marker/2/unpark"),
        (False, "/marker/2/park"),
        (True, "/marker/2/park/now"),
        (True, "/marker/all/unpark"),
        (False, "/marker/all/park"),
        (True, "/marker/all/park/now"),
        # ``all`` is one lower-case word; any other in the id's place is ignored.
        (True, "/marker/ALL/park"),
        (False, "/marker/All/unpark"),
        (True, "/marker/*/park"),
        (True, "/marker//park"),
        (True, "/marker/every/park"),
    ],
)
def test_a_malformed_park_address_is_dropped(parked: bool, address: str) -> None:
    a = _adapter()
    a._handle_park(parked, address, 1)
    assert a.flush_parks() == []


@pytest.mark.parametrize("address", ["/marker/all", "/marker/ALL", "/marker/All"])
def test_a_position_for_every_marker_is_ignored(address: str) -> None:
    """A full position for every marker would stack them on one point."""
    a = _adapter()
    a._handle_triple(address, 1.0, 2.0, 3.0)
    assert a.flush_updates() == {}


@pytest.mark.parametrize("axis", ["x", "y", "z"])
def test_an_axis_for_every_marker_is_ignored(axis: str) -> None:
    """One axis for every marker would put them all on one line."""
    a = _adapter()
    a._handle_axis(axis, f"/marker/all/{axis}", 2.0)
    assert a.flush_updates() == {}


def test_a_park_is_no_position() -> None:
    """``/marker/*`` also matches the park address; the triple handler must not read it as one."""
    a = _adapter()
    a._handle_triple("/marker/2/park", 1.0, 2.0, 3.0)
    assert a.flush_updates() == {}


@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
def test_start_subscribes_park_and_unpark_and_stop_drops_them() -> None:
    svc = OscService()
    a, _ = _listening_adapter(svc)
    try:
        assert {"/marker/*/park", "/marker/*/unpark"} <= set(svc._subscriptions)
    finally:
        a.stop()
    assert not {"/marker/*/park", "/marker/*/unpark"} & set(svc._subscriptions)


@pytest.mark.integration
@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
def test_real_udp_park_round_trip() -> None:
    svc = OscService()
    adapter, port = _listening_adapter(svc)
    try:
        svc.send("/marker/2/park", [0], host="127.0.0.1", port=port)
        deadline = time.monotonic() + 1.0
        parks: list[tuple[int | None, bool]] = []
        while time.monotonic() < deadline and not parks:
            parks = adapter.flush_parks()
            if not parks:
                time.sleep(0.01)
        assert parks == [(2, True)]
        assert adapter.flush_updates() == {}
    finally:
        adapter.stop()
        svc.shutdown()


# Prediction


@pytest.mark.parametrize(
    ("arg", "expected"),
    [
        ("fast", "fast"),
        ("Medium", "medium"),
        (" SLOW ", "slow"),
        ("off", "off"),
        (0, "off"),
        (1, "slow"),
        (2.0, "medium"),
        (3, "fast"),
        ("2", "medium"),
    ],
)
def test_a_profile_by_name_or_number_is_queued(arg: Any, expected: str) -> None:
    a = _adapter()
    a._handle_prediction("/marker/2/prediction", arg)
    assert a.flush_profiles() == [(2, expected)]
    assert a.flush_profiles() == []


def test_all_addresses_every_marker_in_arrival_order() -> None:
    a = _adapter()
    a._handle_prediction("/marker/all/prediction", "slow")
    a._handle_prediction("/marker/3/prediction", "fast")
    assert a.flush_profiles() == [(None, "slow"), (3, "fast")]


def test_a_flood_between_two_frames_keeps_every_marker_s_latest_request() -> None:
    """A stalled frame loop must not lose a profile for one marker under a burst for others."""
    a = _adapter()
    a._handle_prediction("/marker/5/prediction", "fast")
    for i in range(300):
        a._handle_prediction(f"/marker/{1 + i % 4}/prediction", i % 4)
    assert sorted(a.flush_profiles(), key=str) == [(1, "off"), (2, "slow"), (3, "medium"), (4, "fast"), (5, "fast")]


def test_a_profile_for_every_marker_supersedes_the_requests_before_it() -> None:
    a = _adapter()
    a._handle_prediction("/marker/2/prediction", "fast")
    a._handle_prediction("/marker/all/prediction", "slow")
    a._handle_prediction("/marker/3/prediction", "medium")
    a._handle_prediction("/marker/3/prediction", "off")
    assert a.flush_profiles() == [(None, "slow"), (3, "off")]


@pytest.mark.parametrize(
    ("address", "args"),
    [
        ("/marker/x/prediction", ("fast",)),
        ("/marker/2/prediction/now", ("fast",)),
        ("/marker/2/prediction", ()),
        ("/marker/2/prediction", ("fast", "slow")),
        ("/marker/all/prediction", ()),
        ("/marker/all/prediction", ("fast", "slow")),
        ("/marker/all/prediction/now", ("fast",)),
        ("/marker/ALL/prediction", ("fast",)),
        ("/marker/*/prediction", ("fast",)),
    ],
)
def test_a_malformed_prediction_address_is_dropped(address: str, args: tuple[Any, ...]) -> None:
    a = _adapter()
    a._handle_prediction(address, *args)
    assert a.flush_profiles() == []


@pytest.mark.parametrize(
    "arg",
    [
        # A non-integral number names no profile.
        1.5,
        # Out of range.
        4,
        -1,
        "4",
        # Unknown names.
        "abc",
        "",
        "turbo",
        None,
        float("nan"),
        float("inf"),
        # An OSC ``T`` / ``F`` from a toggle button names no profile.
        True,
        False,
    ],
)
@pytest.mark.parametrize("target", ["2", "all"])
def test_a_value_that_names_no_profile_is_dropped(target: str, arg: Any) -> None:
    a = _adapter()
    a._handle_prediction(f"/marker/{target}/prediction", arg)
    assert a.flush_profiles() == []


@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
def test_start_subscribes_prediction_and_stop_drops_it() -> None:
    svc = OscService()
    a, _ = _listening_adapter(svc)
    try:
        assert "/marker/*/prediction" in svc._subscriptions
    finally:
        a.stop()
    assert "/marker/*/prediction" not in svc._subscriptions


# ---------------------------------------------------------------------------
# Surface Lock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("args", [(), (1,), (0,), ("x", 2)])
def test_surface_lock_and_unlock_ignore_their_arguments(args: tuple[Any, ...]) -> None:
    a = _adapter()
    a._handle_surface(True, "/surface/lock", *args)
    assert a.flush_surface() is True
    a._handle_surface(False, "/surface/unlock", *args)
    assert a.flush_surface() is False


def test_the_latest_surface_command_wins_and_flush_clears_it() -> None:
    a = _adapter()
    assert a.flush_surface() is None
    a._handle_surface(True, "/surface/lock")
    a._handle_surface(False, "/surface/unlock")
    assert a.flush_surface() is False
    assert a.flush_surface() is None


@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
def test_start_subscribes_the_surface_addresses_and_stop_drops_them() -> None:
    svc = OscService()
    a, _ = _listening_adapter(svc)
    try:
        assert {"/surface/lock", "/surface/unlock"} <= set(svc._subscriptions)
    finally:
        a.stop()
    assert not {"/surface/lock", "/surface/unlock"} & set(svc._subscriptions)


@pytest.mark.integration
@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
@pytest.mark.parametrize(("allowed", "expected"), [([], True), (["192.0.2.1"], None)])
def test_a_surface_lock_obeys_the_sender_allowlist(allowed: list[str], expected: bool | None) -> None:
    svc = OscService()
    adapter, port = _listening_adapter(svc, allowed_sender_ips=allowed)
    try:
        svc.send("/surface/lock", [1], host="127.0.0.1", port=port)
        deadline = time.monotonic() + (1.0 if expected else 0.2)
        got = None
        while time.monotonic() < deadline and got is None:
            got = adapter.flush_surface()
            if got is None:
                time.sleep(0.01)
        assert got is expected
    finally:
        adapter.stop()
        svc.shutdown()


@pytest.mark.integration
@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
@pytest.mark.parametrize(
    ("address", "args", "taken"),
    [
        ("/marker/all/park", [1], [(None, True)]),
        ("/marker/all/unpark", [], [(None, False)]),
        ("/marker/all/prediction", ["fast"], [(None, "fast")]),
        ("/marker/all/path", ["cross"], [MarkerPath(None, "cross")]),
        ("/marker/all/path", [], [MarkerPath(None, None)]),
    ],
)
@pytest.mark.parametrize("allowed", [[], ["192.0.2.1"]])
def test_a_message_for_every_marker_obeys_the_sender_allowlist(
    address: str, args: list[Any], taken: list[Any], allowed: list[str]
) -> None:
    svc = OscService()
    adapter, port = _listening_adapter(svc, allowed_sender_ips=allowed)
    paths = PathOscAdapter(svc)
    paths.start()
    expected = taken if not allowed else []

    def take() -> list[Any]:
        return [*adapter.flush_parks(), *adapter.flush_profiles(), *paths.take()]

    try:
        svc.send(address, args, host="127.0.0.1", port=port)
        deadline = time.monotonic() + (1.0 if expected else 0.2)
        got: list[Any] = []
        while time.monotonic() < deadline and not got:
            got = take()
            if not got:
                time.sleep(0.01)
        assert got == expected
    finally:
        paths.stop()
        adapter.stop()
        svc.shutdown()


# ---------------------------------------------------------------------------
# /x and /y a frame apart
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _clocked() -> tuple[OscMarkerAdapter, _Clock]:
    clock = _Clock()
    return OscMarkerAdapter(OscService(), port=12345, clock=clock), clock


def test_a_split_diagonal_walk_reads_as_the_walk_it_describes() -> None:
    """A 2 m/s walk on a 45 degree diagonal, written at 20 Hz with ``/y`` one frame after ``/x``."""
    a, clock = _clocked()
    frame, speed = 1.0 / 60.0, 2.0
    state, pos = MarkerVelocityState(), [0.0, 0.0, 0.0]
    readings: list[tuple[float, float]] = []
    for n in range(180):
        clock.now += frame
        if n % 3 == 0:
            a._handle_axis("x", "/marker/1/x", speed * math.cos(math.pi / 4) * n * frame)
        elif n % 3 == 1:
            a._handle_axis("y", "/marker/1/y", speed * math.sin(math.pi / 4) * (n - 1) * frame)
        for axis, value in a.flush_updates().get(1, {}).items():
            pos["xyz".index(axis)] = value
        vx, vy, _ = estimate_marker_velocity(state, (pos[0], pos[1], pos[2]), frame)
        if n >= 60:
            readings.append((math.degrees(math.atan2(vy, vx)), math.hypot(vx, vy)))
    assert all(direction == pytest.approx(45.0, abs=1.0) for direction, _ in readings)
    assert all(reading == pytest.approx(speed, rel=0.02) for _, reading in readings)


def _pairs(a: OscMarkerAdapter, count: int, first: str = "x") -> None:
    """Write *count* lone axes each answered a flush later by the other one."""
    other = "y" if first == "x" else "x"
    for _ in range(count):
        a._handle_axis(first, f"/marker/1/{first}", 0.0)
        a.flush_updates()
        a._handle_axis(other, f"/marker/1/{other}", 0.0)
        a.flush_updates()


@pytest.mark.parametrize(("first", "other"), [("x", "y"), ("y", "x")])
def test_once_a_sender_splits_its_axes_a_lone_axis_waits_one_flush_for_the_other(first: str, other: str) -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD, first)
    a._handle_axis(first, f"/marker/1/{first}", 1.0)
    assert a.flush_updates() == {}
    a._handle_axis(other, f"/marker/1/{other}", 2.0)
    assert a.flush_updates() == {1: {first: 1.0, other: 2.0}}


def test_fewer_answered_pairs_hold_nothing() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD - 1)
    a._handle_axis("x", "/marker/1/x", 1.0)
    assert a.flush_updates() == {1: {"x": 1.0}}


def test_an_unanswered_lone_axis_starts_the_count_again() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD - 1)
    a._handle_axis("x", "/marker/1/x", 0.0)
    a.flush_updates()
    a.flush_updates()
    _pairs(a, 1)
    a._handle_axis("x", "/marker/1/x", 1.0)
    assert a.flush_updates() == {1: {"x": 1.0}}


@pytest.mark.parametrize(
    ("x_frames", "y_frames"),
    [
        (range(0, 120), range(0, 120, 3)),
        (range(0, 120), range(1, 120, 2)),
        (range(0, 120, 2), range(0, 120, 3)),
        (range(0, 120, 3), range(0, 120, 2)),
    ],
    ids=["x60-y20", "x60-y30", "x30-y20", "x20-y30"],
)
def test_a_sender_writing_the_axes_at_different_rates_is_never_held(x_frames: range, y_frames: range) -> None:
    a, _ = _clocked()
    for frame in range(120):
        written = {}
        if frame in x_frames:
            a._handle_axis("x", "/marker/1/x", float(frame))
            written["x"] = float(frame)
        if frame in y_frames:
            a._handle_axis("y", "/marker/1/y", float(frame))
            written["y"] = float(frame)
        assert a.flush_updates().get(1, {}) == written


def test_the_first_lone_axis_is_not_held() -> None:
    a, _ = _clocked()
    a._handle_axis("x", "/marker/1/x", 1.0)
    assert a.flush_updates() == {1: {"x": 1.0}}


def test_a_held_axis_without_its_pair_is_released_and_the_split_forgotten() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD)
    a._handle_axis("x", "/marker/1/x", 1.0)
    assert a.flush_updates() == {}
    assert a.flush_updates() == {1: {"x": 1.0}}
    a._handle_axis("x", "/marker/1/x", 2.0)
    assert a.flush_updates() == {1: {"x": 2.0}}


def test_one_axis_moving_alone_after_a_split_loses_at_most_one_flush() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD)
    flushed = []
    for n in range(1, 5):
        a._handle_axis("x", "/marker/1/x", float(n))
        flushed.append(a.flush_updates())
    assert flushed == [{}, {1: {"x": 2.0}}, {1: {"x": 3.0}}, {1: {"x": 4.0}}]


def test_an_answer_with_the_next_sample_of_the_held_axis_ends_the_split() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD)
    a._handle_axis("x", "/marker/1/x", 1.0)
    assert a.flush_updates() == {}
    a._handle_axis("y", "/marker/1/y", 2.0)
    a._handle_axis("x", "/marker/1/x", 3.0)
    assert a.flush_updates() == {1: {"x": 3.0, "y": 2.0}}
    a._handle_axis("x", "/marker/1/x", 4.0)
    assert a.flush_updates() == {1: {"x": 4.0}}


def test_a_split_sender_that_starts_writing_both_axes_together_is_followed_at_once() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD)
    a._handle_axis("x", "/marker/1/x", 0.0)
    a.flush_updates()
    for n in range(1, 10):
        a._handle_axis("x", "/marker/1/x", float(n))
        a._handle_axis("y", "/marker/1/y", float(n))
        assert a.flush_updates() == {1: {"x": float(n), "y": float(n)}}


@pytest.mark.parametrize(("after_s", "held"), [(1.0, True), (1.001, False)])
def test_a_split_is_remembered_for_a_second(after_s: float, held: bool) -> None:
    a, clock = _clocked()
    _pairs(a, _SPLITS_TO_HOLD)
    clock.now += after_s
    a._handle_axis("x", "/marker/1/x", 1.0)
    assert a.flush_updates() == ({} if held else {1: {"x": 1.0}})


def test_an_answered_hold_renews_the_memory() -> None:
    a, clock = _clocked()
    _pairs(a, _SPLITS_TO_HOLD)
    clock.now += 0.9
    a._handle_axis("x", "/marker/1/x", 1.0)
    a.flush_updates()
    a._handle_axis("y", "/marker/1/y", 2.0)
    a._handle_axis("z", "/marker/1/z", 3.0)
    assert a.flush_updates() == {1: {"x": 1.0, "y": 2.0, "z": 3.0}}
    clock.now += 0.9
    a._handle_axis("x", "/marker/1/x", 4.0)
    assert a.flush_updates() == {}


def test_another_markers_split_does_not_hold() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD)
    a._handle_axis("x", "/marker/2/x", 1.0)
    assert a.flush_updates() == {2: {"x": 1.0}}


def test_axes_of_two_markers_a_flush_apart_are_no_split() -> None:
    a, _ = _clocked()
    for _ in range(_SPLITS_TO_HOLD):
        a._handle_axis("x", "/marker/1/x", 0.0)
        a.flush_updates()
        a._handle_axis("y", "/marker/2/y", 0.0)
        a.flush_updates()
    a._handle_axis("x", "/marker/1/x", 1.0)
    assert a.flush_updates() == {1: {"x": 1.0}}


def test_z_is_never_held_back_with_a_lone_axis() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD)
    a._handle_axis("x", "/marker/1/x", 1.0)
    a._handle_axis("z", "/marker/1/z", 3.0)
    assert a.flush_updates() == {1: {"z": 3.0}}
    a._handle_axis("y", "/marker/1/y", 2.0)
    assert a.flush_updates() == {1: {"x": 1.0, "y": 2.0}}


def test_a_lone_z_is_no_split() -> None:
    a, _ = _clocked()
    for _ in range(_SPLITS_TO_HOLD):
        a._handle_axis("x", "/marker/1/x", 0.0)
        a.flush_updates()
        a._handle_axis("z", "/marker/1/z", 0.0)
        a.flush_updates()
    a._handle_axis("x", "/marker/1/x", 1.0)
    assert a.flush_updates() == {1: {"x": 1.0}}


def test_a_triple_replaces_a_held_axis() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD)
    a._handle_axis("x", "/marker/1/x", 1.0)
    assert a.flush_updates() == {}
    a._handle_triple("/marker/1", 4.0, 5.0, 6.0)
    assert a.flush_updates() == {1: {"x": 4.0, "y": 5.0, "z": 6.0}}
    assert a.flush_updates() == {}


def test_both_axes_in_one_flush_after_a_split_are_not_held() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD)
    a._handle_axis("x", "/marker/1/x", 1.0)
    a._handle_axis("y", "/marker/1/y", 2.0)
    assert a.flush_updates() == {1: {"x": 1.0, "y": 2.0}}


def test_a_triple_after_a_lone_axis_is_no_split() -> None:
    a, _ = _clocked()
    for _ in range(_SPLITS_TO_HOLD):
        a._handle_axis("x", "/marker/1/x", 0.0)
        a.flush_updates()
        a._handle_triple("/marker/1", 1.0, 1.0, 1.0)
        a.flush_updates()
    a._handle_axis("x", "/marker/1/x", 2.0)
    assert a.flush_updates() == {1: {"x": 2.0}}


def test_axes_two_flushes_apart_are_no_split() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD - 1)
    a._handle_axis("x", "/marker/1/x", 0.0)
    a.flush_updates()
    a.flush_updates()
    a._handle_axis("y", "/marker/1/y", 0.0)
    a.flush_updates()
    a._handle_axis("x", "/marker/1/x", 1.0)
    assert a.flush_updates() == {1: {"x": 1.0}}


def test_a_released_hold_still_pairs_with_the_next_axis() -> None:
    a, _ = _clocked()
    _pairs(a, _SPLITS_TO_HOLD)
    a._handle_axis("x", "/marker/1/x", 1.0)
    a.flush_updates()
    assert a.flush_updates() == {1: {"x": 1.0}}
    a._handle_axis("y", "/marker/1/y", 2.0)
    a.flush_updates()
    _pairs(a, _SPLITS_TO_HOLD - 1)
    a._handle_axis("x", "/marker/1/x", 3.0)
    assert a.flush_updates() == {}


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("args", [(), (1,), (0,), ("x", 2)])
def test_recording_start_and_stop_ignore_their_arguments(args: tuple[Any, ...]) -> None:
    a = _adapter()
    a._handle_recording(True, "/recording/start", *args)
    assert a.flush_recording() == [True]
    a._handle_recording(False, "/recording/stop", *args)
    assert a.flush_recording() == [False]
    assert a.flush_recording() == []


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ([True, True, True], [True]),
        ([True, False], [True, False]),
        ([False, True], [False, True]),
        ([True, False] * 50, [True, False]),
        ([True, False] * 50 + [True], [False, True]),
    ],
)
def test_a_burst_keeps_only_what_decides_the_recording(sent: list[bool], kept: list[bool]) -> None:
    a = _adapter()
    for start in sent:
        a._handle_recording(start, "/recording/x")
    assert a.flush_recording() == kept


@pytest.mark.integration
@pytest.mark.skipif(not _PYTHONOSC_AVAILABLE, reason="python-osc not installed")
@pytest.mark.parametrize("address", ["/recording/start", "/recording/stop"])
@pytest.mark.parametrize("allowed", [[], ["192.0.2.1"]])
def test_a_recording_command_obeys_the_sender_allowlist(allowed: list[str], address: str) -> None:
    svc = OscService()
    adapter, port = _listening_adapter(svc, allowed_sender_ips=allowed)
    try:
        svc.send(address, [1], host="127.0.0.1", port=port)
        deadline = time.monotonic() + (0.2 if allowed else 1.0)
        got: list[bool] = []
        while time.monotonic() < deadline and not got:
            got = adapter.flush_recording()
            if not got:
                time.sleep(0.01)
        assert got == ([] if allowed else [address.endswith("start")])
    finally:
        adapter.stop()
        svc.shutdown()
    assert not {"/recording/start", "/recording/stop"} & set(svc._subscriptions)
