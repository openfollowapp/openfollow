# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for ``openfollow.web.discovery``.

Covers beacon packet encode/decode + validation, peer-table pruning and cap
handling, and the BeaconSender / BeaconReceiver socket loops (open / bind /
multicast-join failure recovery, self-filtering, and health properties).
"""

from __future__ import annotations

import errno
import json
import logging
import time
from unittest.mock import MagicMock

import pytest

import openfollow.web.discovery as discovery_module
from openfollow.web.discovery import (
    BEACON_NAME_MAX_LEN,
    BEACON_VERSION_MAX_LEN,
    MAX_PEERS,
    BeaconPacket,
    BeaconReceiver,
    BeaconSender,
    PeerInfo,
)

pytestmark = pytest.mark.unit


def _beacon_bytes(**overrides: object) -> bytes:
    """Helper: build a beacon datagram with a base valid payload + overrides."""
    payload: dict[str, object] = {
        "type": "openfollow",
        "name": "Node",
        "web_port": 80,
        "version": "0.1.0",
    }
    payload.update(overrides)
    return json.dumps(payload).encode("utf-8")


def test_beacon_packet_roundtrip_and_type_filtering() -> None:
    packet = BeaconPacket(name="Node A", web_port=9000, version="1.2.3")
    decoded = BeaconPacket.from_bytes(packet.to_bytes())

    assert decoded is not None
    assert decoded.name == "Node A"
    assert decoded.web_port == 9000
    assert decoded.version == "1.2.3"

    bad = BeaconPacket.from_bytes(b'{"type":"other","name":"x"}')
    assert bad is None


@pytest.mark.parametrize("port", [0, -1, 65536, 70000])
def test_beacon_packet_rejects_out_of_range_port(port: int) -> None:
    assert BeaconPacket.from_bytes(_beacon_bytes(web_port=port)) is None


@pytest.mark.parametrize("port", ["80", None, [], {}, 3.14])
def test_beacon_packet_rejects_non_int_port(port: object) -> None:
    assert BeaconPacket.from_bytes(_beacon_bytes(web_port=port)) is None


@pytest.mark.parametrize("port", [True, False])
def test_beacon_packet_rejects_bool_port(port: bool) -> None:
    # bool is an int subclass in Python; must be rejected explicitly so a
    # crafted {"web_port": true} can't land as port=1.
    assert BeaconPacket.from_bytes(_beacon_bytes(web_port=port)) is None


_TIME = {"time": 1.8e9, "time_source": "ntp", "time_sync_age": 5, "time_station": "ab"}


def test_a_beacon_without_time_fields_offers_no_clock() -> None:
    receiver = BeaconReceiver()
    receiver._handle_packet(_beacon_bytes(), "10.0.0.10")
    assert receiver.get_peers()[0].clock is None


def test_a_beacons_time_becomes_the_peers_clock(monkeypatch) -> None:
    monkeypatch.setattr(discovery_module, "steady_now", lambda: 1000.0)
    receiver = BeaconReceiver()
    receiver._handle_packet(_beacon_bytes(**_TIME), "10.0.0.10")
    clock = receiver.get_peers()[0].clock
    assert clock == discovery_module.ClockSource("ntp", 1.8e9 - 1000.0, 995.0, "ab", "Node", "10.0.0.10")


def test_a_delayed_beacon_does_not_move_the_peers_clock(monkeypatch) -> None:
    """A delay only makes the time read late, so the least delayed of the last eight counts."""
    now = [1000.0]
    monkeypatch.setattr(discovery_module, "steady_now", lambda: now[0])
    receiver = BeaconReceiver()

    def hear(delay: float, **changed: object) -> float:
        fields = _TIME | {"time": 1.8e9 + now[0] - delay} | changed
        now[0] += 2.0
        receiver._handle_packet(_beacon_bytes(**fields), "10.0.0.10")
        (peer,) = receiver.get_peers()
        assert peer.clock is not None
        return peer.clock.offset - 1.8e9 + 2.0

    assert [round(hear(delay), 3) for delay in (0.3, 0.0, 0.4)] == [-0.3, 0.0, 0.0]
    # Once the quick one has left the window, a time that really is lower counts.
    assert [round(hear(0.4), 3) for _ in range(7)] == [0.0] * 6 + [-0.4]
    # Another source starts over: its time owes nothing to the one before.
    assert round(hear(5.0, time_source="browser"), 3) == -5.0


@pytest.mark.parametrize(
    "bad",
    [
        {"time": None},
        {"time": True},
        {"time": "abc"},
        {"time": float("nan")},
        {"time": 12.0},
        {"time": 10**400},
        {"time_sync_age": None},
        {"time_sync_age": True},
        {"time_sync_age": -1},
        {"time_sync_age": 24 * 3600 + 1},
        {"time_source": ""},
        {"time_source": "gps"},
        {"time_source": ["ntp"]},
    ],
)
def test_unusable_time_fields_keep_the_station_but_offer_no_clock(bad: dict[str, object]) -> None:
    receiver = BeaconReceiver()
    receiver._handle_packet(_beacon_bytes(**(_TIME | bad)), "10.0.0.10")
    (peer,) = receiver.get_peers()
    assert (peer.name, peer.clock) == ("Node", None)


def test_a_clock_correction_ages_no_peer(monkeypatch) -> None:
    receiver = BeaconReceiver()
    receiver._handle_packet(_beacon_bytes(), "10.0.0.10")
    monkeypatch.setattr(discovery_module.time, "time", lambda: 4e9)
    assert len(receiver.get_peers()) == 1


def test_the_local_addresses_are_read_right_after_boot(monkeypatch) -> None:
    monkeypatch.setattr(discovery_module.time, "monotonic", lambda: 5.0)
    monkeypatch.setattr(discovery_module, "get_local_ipv4_addresses", lambda: {"10.0.0.1"})
    receiver = BeaconReceiver()
    receiver.set_local_port(80)
    assert receiver._is_local("10.0.0.1", 80) is True


def test_beacon_packet_rejects_non_dict_json() -> None:
    assert BeaconPacket.from_bytes(b"[]") is None
    assert BeaconPacket.from_bytes(b'"openfollow"') is None
    assert BeaconPacket.from_bytes(b"null") is None


def test_beacon_packet_caps_name_length() -> None:
    oversized = "x" * (BEACON_NAME_MAX_LEN + 50)
    decoded = BeaconPacket.from_bytes(_beacon_bytes(name=oversized))
    assert decoded is not None
    assert len(decoded.name) == BEACON_NAME_MAX_LEN


def test_beacon_packet_caps_version_length() -> None:
    oversized = "v" * (BEACON_VERSION_MAX_LEN + 50)
    decoded = BeaconPacket.from_bytes(_beacon_bytes(version=oversized))
    assert decoded is not None
    assert len(decoded.version) == BEACON_VERSION_MAX_LEN


def test_beacon_packet_strips_control_chars_in_name() -> None:
    decoded = BeaconPacket.from_bytes(_beacon_bytes(name="hello\x00\x07\n\x1b[31mX"))
    assert decoded is not None
    # isprintable() drops NUL, BEL, LF, and the ESC that starts an ANSI
    # escape sequence; the trailing "[31mX" is printable and kept.
    assert decoded.name == "hello[31mX"


def test_beacon_packet_coerces_non_string_name_to_empty() -> None:
    decoded = BeaconPacket.from_bytes(_beacon_bytes(name=42))
    assert decoded is not None
    assert decoded.name == ""


def test_beacon_receiver_prunes_stale_peers() -> None:
    receiver = BeaconReceiver()
    now = time.monotonic()
    receiver._peers = {
        "old:80": PeerInfo("Old", "10.0.0.10", 80, "0.1.0", now - 60.0),
        "new:80": PeerInfo("New", "10.0.0.11", 80, "0.1.0", now),
    }

    peers = receiver.get_peers()

    assert len(peers) == 1
    assert peers[0].name == "New"


def _fill_peers(receiver: BeaconReceiver, count: int, *, last_seen: float) -> None:
    receiver._peers = {
        f"10.0.{i // 256}.{i % 256}:80": PeerInfo(f"P{i}", f"10.0.{i // 256}.{i % 256}", 80, "0.1.0", last_seen)
        for i in range(count)
    }


def test_handle_packet_refuses_new_peer_when_table_full_of_live_peers() -> None:
    discovered: list[PeerInfo] = []
    receiver = BeaconReceiver(on_peer_discovered=discovered.append)
    _fill_peers(receiver, MAX_PEERS, last_seen=time.monotonic())

    receiver._handle_packet(_beacon_bytes(web_port=9999), "192.168.1.1")

    # Live table at the cap: the new peer is dropped, not inserted, and no
    # discovery callback fires for it.
    assert len(receiver._peers) == MAX_PEERS
    assert "192.168.1.1:9999" not in receiver._peers
    assert discovered == []


def test_handle_packet_prunes_stale_then_inserts_when_table_full() -> None:
    receiver = BeaconReceiver()
    _fill_peers(receiver, MAX_PEERS, last_seen=time.monotonic() - 100.0)  # all stale

    receiver._handle_packet(_beacon_bytes(web_port=9999), "192.168.1.1")

    # Stale entries are pruned at insert time, freeing room for the new peer.
    assert "192.168.1.1:9999" in receiver._peers
    assert len(receiver._peers) == 1


def test_handle_packet_cap_warning_is_throttled(caplog) -> None:
    receiver = BeaconReceiver()
    _fill_peers(receiver, MAX_PEERS, last_seen=time.monotonic())

    with caplog.at_level("WARNING", logger="openfollow.web.discovery"):
        receiver._handle_packet(_beacon_bytes(web_port=1111), "192.168.1.1")
        receiver._handle_packet(_beacon_bytes(web_port=2222), "192.168.1.2")

    warnings = [r for r in caplog.records if "peer table full" in r.message]
    assert len(warnings) == 1  # second refusal within 30s is throttled


def test_handle_packet_cap_warning_fires_near_boot(caplog, monkeypatch) -> None:
    # time.monotonic() can be below the 30 s throttle window shortly after
    # boot; the first table-full warning must still fire (it was suppressed
    # when the throttle timestamp initialised to 0.0).
    monkeypatch.setattr(discovery_module.time, "monotonic", lambda: 5.0)
    receiver = BeaconReceiver()
    _fill_peers(receiver, MAX_PEERS, last_seen=time.monotonic())

    with caplog.at_level("WARNING", logger="openfollow.web.discovery"):
        receiver._handle_packet(_beacon_bytes(web_port=1111), "192.168.1.1")

    warnings = [r for r in caplog.records if "peer table full" in r.message]
    assert len(warnings) == 1


def test_is_local_does_not_cache_timestamp_on_lookup_failure(monkeypatch) -> None:
    receiver = BeaconReceiver()
    receiver.set_local_port(80)

    def _boom() -> set[str]:
        raise OSError("no interfaces")

    monkeypatch.setattr(discovery_module, "get_local_ipv4_addresses", _boom)
    # Failed lookup must not advance the cache timestamp (else the empty set is
    # trusted for the whole TTL and this host self-lists as a peer).
    assert receiver._is_local("10.0.0.1", 80) is False
    assert receiver._local_ips_ts == float("-inf")

    # The next packet retries; a successful refresh caches and stamps it.
    monkeypatch.setattr(discovery_module, "get_local_ipv4_addresses", lambda: {"10.0.0.1"})
    monkeypatch.setattr(discovery_module.time, "monotonic", lambda: 123.0)
    assert receiver._is_local("10.0.0.1", 80) is True
    assert receiver._local_ips_ts == 123.0


def test_beacon_receiver_detects_local_packets_with_iface_ip(monkeypatch) -> None:
    receiver = BeaconReceiver(iface_ip="10.0.0.9")
    receiver.set_local_port(80)

    monkeypatch.setattr(discovery_module, "get_local_ipv4_addresses", lambda: {"10.0.0.1"})
    monkeypatch.setattr(discovery_module.time, "monotonic", lambda: 100.0)

    assert receiver._is_local("10.0.0.1", 80) is True
    assert receiver._is_local("10.0.0.9", 80) is True
    assert receiver._is_local("10.0.0.9", 9090) is False


# ---------------------------------------------------------------------------
# BeaconSender resilience across interface changes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", [errno.ENETUNREACH, errno.ENODEV], ids=["no-route", "adapter-back-under-a-new-index"])
def test_beacon_sender_survives_transient_send_error_and_rebuilds_socket(monkeypatch, code: int) -> None:
    from openfollow.web.discovery import BeaconSender

    # Shrink the inter-beacon delay so the test rebuilds within one
    # polling window without trading off coverage.
    monkeypatch.setattr(discovery_module, "BEACON_INTERVAL", 0.05)

    sender = BeaconSender(name="Node", web_port=80, version="0.1.0", iface_ip="")

    # Two pretend sockets: the first fails once then is closed; the second
    # succeeds. _open_socket hands them out in order.
    first = _FakeSocket(fail_errno=code, fail_times=1)
    second = _FakeSocket()
    sockets = iter([first, second])

    sender._open_socket = lambda: next(sockets)  # type: ignore[assignment]

    sender.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if second.send_count >= 1:
                break
            time.sleep(0.01)
        assert second.send_count >= 1, "sender failed to recover"
        assert first.closed, "broken socket must be closed before rebuild"
        assert sender._thread is not None and sender._thread.is_alive()
    finally:
        sender.stop()


def test_beacon_sender_thread_survives_initial_open_socket_failure(monkeypatch) -> None:
    from openfollow.web.discovery import BeaconSender

    monkeypatch.setattr(discovery_module, "BEACON_INTERVAL", 0.05)

    sender = BeaconSender(name="Node", web_port=80, version="0.1.0", iface_ip="")

    # First call: blow up on socket creation. Second call: hand back a working
    # stub. _open_socket is invoked lazily whenever sock is None, so the
    # thread must be resilient across both code paths.
    attempts = {"n": 0}
    good = _FakeSocket()

    def _flaky_open():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError("network unreachable")
        return good

    sender._open_socket = _flaky_open  # type: ignore[assignment]

    sender.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if good.send_count >= 1:
                break
            time.sleep(0.01)
        assert attempts["n"] >= 2, "sender must retry after an open failure"
        assert good.send_count >= 1, "sender must recover and start sending"
        assert sender._thread is not None and sender._thread.is_alive()
    finally:
        sender.stop()


def test_beacon_sender_thread_survives_unexpected_exception(monkeypatch) -> None:
    from openfollow.web.discovery import BeaconSender

    monkeypatch.setattr(discovery_module, "BEACON_INTERVAL", 0.05)

    sender = BeaconSender(name="Node", web_port=80, version="0.1.0", iface_ip="")

    raised = {"count": 0}

    class _RaisingSocket:
        def __init__(self) -> None:
            self.closed = False
            self.send_count = 0

        def sendto(self, data: bytes, addr: tuple) -> None:
            if raised["count"] < 1:
                raised["count"] += 1
                raise RuntimeError("boom – unexpected bug")
            self.send_count += 1

        def close(self) -> None:
            self.closed = True

        def setsockopt(self, *a: object, **kw: object) -> None:
            pass

    sock = _RaisingSocket()
    sender._open_socket = lambda: sock  # type: ignore[assignment]

    sender.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if sock.send_count >= 1:
                break
            time.sleep(0.01)
        assert raised["count"] == 1
        assert sock.send_count >= 1, "thread must survive unexpected exception"
        assert sender._thread is not None and sender._thread.is_alive()
    finally:
        sender.stop()


class _FakeSocket:
    """Minimal socket double used by the recovery tests above."""

    def __init__(self, fail_errno: int | None = None, fail_times: int = 0) -> None:
        self._fail_errno = fail_errno
        self._remaining_failures = fail_times
        self.closed = False
        self.send_count = 0

    def sendto(self, data: bytes, addr: tuple) -> None:
        if self._remaining_failures > 0:
            self._remaining_failures -= 1
            raise OSError(self._fail_errno, "simulated")
        self.send_count += 1

    def close(self) -> None:
        self.closed = True

    def setsockopt(self, *a: object, **kw: object) -> None:
        pass


# ---------------------------------------------------------------------------
# PeerInfo dataclass properties
# ---------------------------------------------------------------------------


def test_peer_info_address_is_ip_port_string() -> None:
    peer = PeerInfo(name="A", ip="10.1.2.3", web_port=8080, version="0.1.0", last_seen=0.0)
    assert peer.address == "10.1.2.3:8080"


def test_peer_info_is_online_true_when_last_seen_is_recent(monkeypatch) -> None:
    monkeypatch.setattr(discovery_module.time, "monotonic", lambda: 100.0)
    peer = PeerInfo(name="A", ip="10.0.0.1", web_port=80, version="0.1.0", last_seen=99.0)
    assert peer.is_online is True


def test_peer_info_is_online_false_when_last_seen_is_old(monkeypatch) -> None:
    # PEER_TIMEOUT is 6.0s; fake a "now" well beyond that.
    monkeypatch.setattr(discovery_module.time, "monotonic", lambda: 200.0)
    peer = PeerInfo(name="A", ip="10.0.0.1", web_port=80, version="0.1.0", last_seen=100.0)
    assert peer.is_online is False


# ---------------------------------------------------------------------------
# BeaconPacket.from_bytes – UTF-8 / JSON decode failure branches
# ---------------------------------------------------------------------------


def test_beacon_packet_rejects_non_utf8_bytes() -> None:
    assert BeaconPacket.from_bytes(b"\xff\xfe\xfd") is None


def test_beacon_packet_rejects_non_json_utf8() -> None:
    assert BeaconPacket.from_bytes(b"not json at all") is None


def test_beacon_packet_rejects_empty_bytes() -> None:
    assert BeaconPacket.from_bytes(b"") is None


# ---------------------------------------------------------------------------
# BeaconSender simple state transitions
# ---------------------------------------------------------------------------


def test_beacon_sender_update_name_mutates_packet() -> None:
    from openfollow.web.discovery import BeaconSender

    sender = BeaconSender(name="Old", web_port=80)
    sender.update_name("New")
    assert sender._packet.name == "New"


def test_beacon_sender_update_web_port_changes_what_it_sends() -> None:
    sender = BeaconSender(name="Node", web_port=80)
    sender.update_web_port(8080)
    packet = BeaconPacket.from_bytes(sender._packet.to_bytes())
    assert packet is not None
    assert packet.web_port == 8080


def test_beacon_sender_double_start_is_noop(monkeypatch) -> None:
    from openfollow.web.discovery import BeaconSender

    sender = BeaconSender(name="X", web_port=80)
    sender._run = lambda: None  # type: ignore[assignment]
    sender.start()
    first_thread = sender._thread
    sender.start()  # no-op
    assert sender._thread is first_thread
    sender.stop()


def test_beacon_sender_stop_without_start_is_noop() -> None:
    from openfollow.web.discovery import BeaconSender

    sender = BeaconSender(name="X", web_port=80)
    # No thread yet – must not raise or block on a missing thread join.
    sender.stop()
    assert sender._thread is None


# ---------------------------------------------------------------------------
# BeaconSender._open_socket – iface_ip branch and OSError fallback
# ---------------------------------------------------------------------------


def test_beacon_sender_open_socket_binds_to_configured_iface(monkeypatch) -> None:
    """With a configured iface_ip, _open_socket must setsockopt IP_MULTICAST_IF."""
    from openfollow.web.discovery import BeaconSender

    setsockopt_calls: list[tuple] = []

    class _FakeSock:
        def setsockopt(self, *a):
            setsockopt_calls.append(a)

    import socket as _sock_mod

    monkeypatch.setattr(
        discovery_module.socket,
        "socket",
        lambda *a, **kw: _FakeSock(),
    )

    sender = BeaconSender(name="X", web_port=80, iface_ip="10.0.0.5")
    sock = sender._open_socket()
    assert sock is not None
    # One call sets TTL, another sets IP_MULTICAST_IF with the inet_aton of 10.0.0.5.
    bound_iface_opts = [c for c in setsockopt_calls if len(c) == 3 and c[1] == _sock_mod.IP_MULTICAST_IF]
    assert bound_iface_opts, f"IP_MULTICAST_IF not set: {setsockopt_calls}"
    assert bound_iface_opts[0][2] == _sock_mod.inet_aton("10.0.0.5")


def test_beacon_sender_selects_a_named_iface_by_index(monkeypatch) -> None:
    """The same link-local address can sit on a parent and its VLAN child;
    the interface index names one of them."""
    import socket as _sock_mod
    import struct

    from openfollow.web.discovery import BeaconSender

    setsockopt_calls: list[tuple] = []

    class _FakeSock:
        def setsockopt(self, *a):
            setsockopt_calls.append(a)

    monkeypatch.setattr(discovery_module.socket, "socket", lambda *a, **kw: _FakeSock())
    monkeypatch.setattr(_sock_mod, "if_nametoindex", {"eth1": 7}.__getitem__)

    BeaconSender(name="X", web_port=80, iface_ip="169.254.7.7", iface="eth1")._open_socket()
    multicast_if = [c[2] for c in setsockopt_calls if len(c) == 3 and c[1] == _sock_mod.IP_MULTICAST_IF]
    expected = struct.pack("@4s4si", _sock_mod.inet_aton("0.0.0.0"), _sock_mod.inet_aton("169.254.7.7"), 7)
    assert multicast_if == [expected]


def test_beacon_receiver_joins_a_named_iface(monkeypatch) -> None:
    joins: list[tuple] = []

    class _FakeSock:
        def setsockopt(self, *a):
            pass

        def bind(self, _addr):
            pass

        def settimeout(self, _t):
            pass

    monkeypatch.setattr(discovery_module.socket, "socket", lambda *a, **kw: _FakeSock())
    monkeypatch.setattr(discovery_module, "join_multicast_group_on_iface", lambda *a: joins.append(a[1:]))

    BeaconReceiver(iface_ip="169.254.7.7", iface="eth1")._setup_socket()
    assert joins == [(discovery_module.BEACON_MCAST_GROUP, "169.254.7.7", "eth1")]


@pytest.mark.parametrize("side", ["sender", "receiver"])
def test_a_new_interface_at_the_same_address_rebuilds_the_beacon(side: str) -> None:
    from openfollow.web.discovery import BeaconSender

    beacon = (
        BeaconSender(name="N", web_port=80, iface_ip="169.254.7.7", iface="eth1")
        if side == "sender"
        else BeaconReceiver(iface_ip="169.254.7.7", iface="eth1")
    )
    beacon.update_iface_ip("169.254.7.7", "eth1")
    assert not beacon._reopen.is_set()
    beacon.update_iface_ip("169.254.7.7", "eth1.2")
    assert beacon._reopen.is_set()
    assert beacon._iface == "eth1.2"


def test_beacon_sender_stays_silent_when_its_iface_vanishes(monkeypatch) -> None:
    """An unpinnable send socket must not be handed to the loop.

    An unbound multicast socket does not reach "all interfaces" - it follows
    the routing table onto whichever NIC happens to be up, which is how the
    station's name, version and web port reach a network the operator
    excluded. Refusing to open is what keeps the beacon on its own interface.
    """
    import socket as _sock_mod

    from openfollow.net_utils import InterfaceUnavailable
    from openfollow.web.discovery import BeaconSender

    class _FakeSock:
        def __init__(self) -> None:
            self.closed = False

        def setsockopt(self, *a):
            # Fail only on IP_MULTICAST_IF; allow the TTL call.
            if len(a) == 3 and a[1] == _sock_mod.IP_MULTICAST_IF:
                raise OSError("iface vanished")

        def close(self) -> None:
            self.closed = True

    made: list[_FakeSock] = []

    def _factory(*_a, **_kw):
        made.append(_FakeSock())
        return made[-1]

    monkeypatch.setattr(discovery_module.socket, "socket", _factory)

    sender = BeaconSender(name="X", web_port=80, iface_ip="10.0.0.5")
    with pytest.raises(InterfaceUnavailable):
        sender._open_socket()
    assert made[0].closed, "the refused socket leaked"


def test_beacon_sender_refuses_to_open_when_the_station_pin_is_down(monkeypatch) -> None:
    """``None`` is the pinned-but-unavailable state, and it reaches the beacon
    at construction - a station booted with its pinned interface down would
    otherwise advertise itself on whatever else is up, from the first packet.
    """
    from openfollow.net_utils import InterfaceUnavailable
    from openfollow.web.discovery import BeaconSender

    monkeypatch.setattr(discovery_module.socket, "socket", lambda *a, **kw: MagicMock())

    sender = BeaconSender(name="X", web_port=80, iface_ip=None)
    with pytest.raises(InterfaceUnavailable):
        sender._open_socket()


# ---------------------------------------------------------------------------
# BeaconReceiver – start/stop thread lifecycle, _handle_packet, _is_local
# ---------------------------------------------------------------------------


def test_beacon_receiver_start_spawns_single_thread(monkeypatch) -> None:
    receiver = BeaconReceiver()
    receiver._run = lambda: None  # type: ignore[assignment]
    receiver.start()
    first = receiver._thread
    assert first is not None
    receiver.start()  # no-op on second call
    assert receiver._thread is first
    receiver.stop()
    assert receiver._thread is None


def test_beacon_receiver_stop_without_start_is_noop() -> None:
    receiver = BeaconReceiver()
    receiver.stop()
    assert receiver._thread is None


def test_beacon_receiver_handle_packet_adds_new_peer() -> None:
    added: list[PeerInfo] = []
    receiver = BeaconReceiver(on_peer_discovered=added.append)
    data = BeaconPacket(name="Other", web_port=9000, version="0.2.0").to_bytes()

    receiver._handle_packet(data, "10.0.0.42")

    peers = receiver.get_peers()
    assert len(peers) == 1
    assert peers[0].name == "Other"
    assert peers[0].ip == "10.0.0.42"
    assert peers[0].web_port == 9000
    assert added == peers  # callback fired once for the new peer


def test_beacon_receiver_handle_packet_ignores_malformed_data() -> None:
    """Invalid beacons must not mutate peer state or crash."""
    receiver = BeaconReceiver()
    receiver._handle_packet(b"garbage", "10.0.0.42")
    assert receiver.get_peers() == []


def test_beacon_receiver_handle_packet_skips_self_emitted_beacons(monkeypatch) -> None:
    """A beacon that resolves to our own IP and port must not self-enroll."""
    monkeypatch.setattr(
        discovery_module,
        "get_local_ipv4_addresses",
        lambda: {"10.0.0.42"},
    )
    receiver = BeaconReceiver()
    receiver.set_local_port(80)

    data = BeaconPacket(name="Self", web_port=80).to_bytes()
    receiver._handle_packet(data, "10.0.0.42")

    assert receiver.get_peers() == []


def test_beacon_receiver_handle_packet_suppresses_callback_for_existing_peer() -> None:
    """The on_peer_discovered callback fires only on the first beacon from a peer."""
    added: list[PeerInfo] = []
    receiver = BeaconReceiver(on_peer_discovered=added.append)
    data = BeaconPacket(name="P", web_port=8080).to_bytes()

    receiver._handle_packet(data, "10.0.0.5")
    receiver._handle_packet(data, "10.0.0.5")

    assert len(added) == 1  # still just the initial discovery


def test_beacon_receiver_is_local_returns_false_when_no_port_set() -> None:
    receiver = BeaconReceiver()
    # _local_port starts unset; every ip must be "not local" so no beacon is dropped.
    assert receiver._is_local("10.0.0.1", 80) is False


def test_beacon_receiver_is_local_survives_get_local_ipv4_raising(monkeypatch) -> None:

    def _raise() -> set[str]:
        raise OSError("netifaces failed")

    monkeypatch.setattr(discovery_module, "get_local_ipv4_addresses", _raise)
    receiver = BeaconReceiver(iface_ip="10.0.0.9")
    receiver.set_local_port(80)
    # Even though lookup failed, the iface_ip itself is still treated as local.
    assert receiver._is_local("10.0.0.9", 80) is True
    # Non-matching port must still be non-local regardless of lookup failure.
    assert receiver._is_local("10.0.0.9", 9999) is False


# ---------------------------------------------------------------------------
# BeaconReceiver._run – full socket loop with injected fake
# ---------------------------------------------------------------------------


class _FakeRecvSocket:
    """Socket double for BeaconReceiver._run tests.

    Yields a single valid beacon, then loops on timeout so the stop flag
    can break the loop.
    """

    def __init__(self, datagrams: list[tuple[bytes, tuple[str, int]]]) -> None:
        self._datagrams = list(datagrams)
        self.closed = False
        self.setsockopt_calls: list[tuple] = []
        self.bound_to: tuple[str, int] | None = None
        self.timeout_set: float | None = None
        self.membership_failures = 0

    def setsockopt(self, *a) -> None:
        self.setsockopt_calls.append(a)

    def bind(self, addr: tuple) -> None:
        self.bound_to = addr

    def settimeout(self, t: float) -> None:
        self.timeout_set = t

    def close(self) -> None:
        self.closed = True

    def recvfrom(self, bufsize: int) -> tuple[bytes, tuple[str, int]]:
        if self._datagrams:
            return self._datagrams.pop(0)
        raise discovery_module.socket.timeout("idle")


def test_beacon_receiver_run_delivers_datagrams_to_handle_packet(monkeypatch) -> None:
    """End-to-end _run: one valid datagram arrives, _handle_packet records it,
    the timeout branch then lets the stop flag terminate the loop.
    """
    discovered: list[PeerInfo] = []
    receiver = BeaconReceiver(on_peer_discovered=discovered.append)

    beacon = BeaconPacket(name="Far", web_port=8080).to_bytes()
    fake = _FakeRecvSocket([(beacon, ("10.0.0.77", 50505))])

    monkeypatch.setattr(
        discovery_module.socket,
        "socket",
        lambda *a, **kw: fake,
    )

    # Stop the loop after the first timeout branch.
    original_timeout_handler = fake.recvfrom

    def _recv_then_stop(bufsize: int):
        try:
            return original_timeout_handler(bufsize)
        finally:
            receiver._stop_event.set()

    fake.recvfrom = _recv_then_stop  # type: ignore[assignment]

    receiver._run()

    assert fake.closed is True
    assert fake.bound_to == ("", discovery_module.BEACON_PORT)
    assert len(discovered) == 1
    assert discovered[0].ip == "10.0.0.77"
    assert discovered[0].web_port == 8080


def test_beacon_receiver_run_falls_back_to_all_iface_on_bind_error(monkeypatch, caplog) -> None:
    receiver = BeaconReceiver(iface_ip="10.0.0.5")

    import socket as _sock_mod

    class _FlakyMembershipSocket(_FakeRecvSocket):
        def setsockopt(self, *a) -> None:
            # First IP_ADD_MEMBERSHIP call fails; second (fallback) succeeds.
            if len(a) == 3 and a[1] == _sock_mod.IP_ADD_MEMBERSHIP:
                self.membership_failures += 1
                if self.membership_failures == 1:
                    raise OSError("iface not available")
            super().setsockopt(*a)

    fake = _FlakyMembershipSocket([])

    def _stop_after_timeout(bufsize: int):
        receiver._stop_event.set()
        raise discovery_module.socket.timeout()

    fake.recvfrom = _stop_after_timeout  # type: ignore[assignment]

    monkeypatch.setattr(
        discovery_module.socket,
        "socket",
        lambda *a, **kw: fake,
    )

    with caplog.at_level("WARNING", logger="openfollow.web.discovery"):
        receiver._run()

    assert fake.membership_failures == 2  # first failed, second succeeded
    assert fake.closed is True
    assert any("not available" in rec.message for rec in caplog.records)


def test_beacon_receiver_run_retries_when_bind_fails(monkeypatch, caplog) -> None:
    """A held bind (another process owns the port) used to propagate out of
    _run and kill the daemon thread silently. It must now be logged and the
    socket setup retried on the next interval."""
    receiver = BeaconReceiver()
    monkeypatch.setattr(discovery_module, "BEACON_INTERVAL", 0.0)

    class _BindFailSocket(_FakeRecvSocket):
        def bind(self, addr: tuple) -> None:
            raise OSError("address already in use")

    fake = _BindFailSocket([])

    def _factory(*a, **kw):
        # Stop the retry loop after the first failed setup so the test
        # doesn't spin forever.
        receiver._stop_event.set()
        return fake

    monkeypatch.setattr(discovery_module.socket, "socket", _factory)

    with caplog.at_level("ERROR", logger="openfollow.web.discovery"):
        receiver._run()

    assert fake.closed is True  # setup failure still closes the half-built socket
    assert any("socket setup failed" in r.message for r in caplog.records)


def test_beacon_receiver_run_throttles_repeated_setup_failures(monkeypatch, caplog) -> None:
    """Under a persistent setup failure (here: both the primary and fallback
    multicast joins fail every attempt), the first 3 failures log, then the
    error log is throttled so a sustained outage can't spam the journal."""
    receiver = BeaconReceiver(iface_ip="10.0.0.5")
    monkeypatch.setattr(discovery_module, "BEACON_INTERVAL", 0.0)

    import socket as _sock_mod

    class _JoinFailSocket(_FakeRecvSocket):
        def setsockopt(self, *a) -> None:
            if len(a) == 3 and a[1] == _sock_mod.IP_ADD_MEMBERSHIP:
                raise OSError("no joinable iface")
            super().setsockopt(*a)

    attempts = {"n": 0}

    def _factory(*a, **kw):
        attempts["n"] += 1
        if attempts["n"] >= 5:
            receiver._stop_event.set()
        return _JoinFailSocket([])

    monkeypatch.setattr(discovery_module.socket, "socket", _factory)

    with caplog.at_level("ERROR", logger="openfollow.web.discovery"):
        receiver._run()

    errors = [r for r in caplog.records if "socket setup failed" in r.message]
    assert len(errors) == 3  # failures 1-3 logged; 4-5 throttled


# ---------------------------------------------------------------------------
# BeaconSender – remaining _open_socket / _run branch coverage
# ---------------------------------------------------------------------------


def test_beacon_sender_open_socket_without_iface_skips_multicast_if(monkeypatch) -> None:
    import socket as _sock_mod

    from openfollow.web.discovery import BeaconSender

    setsockopt_calls: list[tuple] = []

    class _FakeSock:
        def setsockopt(self, *a):
            setsockopt_calls.append(a)

    monkeypatch.setattr(
        discovery_module.socket,
        "socket",
        lambda *a, **kw: _FakeSock(),
    )

    sender = BeaconSender(name="X", web_port=80, iface_ip="")
    sock = sender._open_socket()
    assert sock is not None
    assert not any(c[1] == _sock_mod.IP_MULTICAST_IF for c in setsockopt_calls if len(c) == 3)


def test_beacon_sender_run_logs_initial_open_failures_with_rate_limit(monkeypatch) -> None:
    """After three straight open failures, the fourth must stay silent until
    30s elapse – i.e. the "consecutive_errors <= 3 or (now - last_error_log) >= 30"
    predicate flips to False (the skip-log branch).
    """
    from openfollow.web.discovery import BeaconSender

    calls = {"open": 0, "wait": 0, "warns": 0}

    def _always_fail() -> None:
        calls["open"] += 1
        raise OSError("boom")

    sender = BeaconSender(name="X", web_port=80)
    sender._open_socket = _always_fail  # type: ignore[assignment]

    # Freeze monotonic so (now - last_error_log) stays 0 and the rate-limit
    # branch short-circuits.
    monkeypatch.setattr(discovery_module.time, "monotonic", lambda: 1000.0)

    def _record_warning(msg, *args, **kwargs):
        calls["warns"] += 1

    # Patch the module-level logger instance only – replacing the class
    # method (``Logger.warning``) would leak into every logger for the
    # duration of the test.
    monkeypatch.setattr(discovery_module.logger, "warning", _record_warning)

    # Make wait() short-circuit and flip the stop flag after 5 iterations.
    def _fake_wait(timeout: float) -> bool:
        calls["wait"] += 1
        if calls["wait"] >= 5:
            sender._stop_event.set()
        return False

    sender._stop_event.wait = _fake_wait  # type: ignore[assignment]

    sender._run()

    # 5 open-failure iterations. First three warned (<=3), the next two are
    # suppressed because the monotonic clock is frozen so they fail the
    # "30s since last log" check too – the skip-log branch.
    assert calls["open"] == 5
    assert calls["warns"] == 3


def test_beacon_sender_run_non_transient_oserror_keeps_socket(monkeypatch) -> None:
    from openfollow.web.discovery import BeaconSender

    class _StableFailingSock:
        def __init__(self) -> None:
            self.send_attempts = 0
            self.closed = 0

        def setsockopt(self, *a) -> None:
            pass

        def sendto(self, data: bytes, addr) -> None:
            self.send_attempts += 1
            exc = OSError("permission denied")
            exc.errno = 1  # EPERM: not in the transient set
            raise exc

        def close(self) -> None:
            self.closed += 1

    built: list[_StableFailingSock] = []

    def _build() -> _StableFailingSock:
        s = _StableFailingSock()
        built.append(s)
        return s

    sender = BeaconSender(name="X", web_port=80)
    sender._open_socket = _build  # type: ignore[assignment]
    monkeypatch.setattr(discovery_module.time, "monotonic", lambda: 1000.0)

    waits = {"n": 0}

    def _fake_wait(timeout: float) -> bool:
        waits["n"] += 1
        if waits["n"] >= 3:
            sender._stop_event.set()
        return False

    sender._stop_event.wait = _fake_wait  # type: ignore[assignment]

    sender._run()

    # Only one socket ever built – the non-transient errno kept reusing it.
    assert len(built) == 1
    # sendto kept being called on the same socket across iterations.
    assert built[0].send_attempts >= 2
    # finally: close() fired exactly once at loop exit.
    assert built[0].closed == 1


def test_beacon_sender_run_transient_oserror_rebuilds_even_if_close_raises(
    monkeypatch,
) -> None:
    import errno

    from openfollow.web.discovery import BeaconSender

    class _TransientSock:
        def __init__(self) -> None:
            self.sent = 0
            self.closed_attempts = 0

        def setsockopt(self, *a) -> None:
            pass

        def sendto(self, data: bytes, addr) -> None:
            self.sent += 1
            exc = OSError("network went away")
            exc.errno = errno.ENETUNREACH
            raise exc

        def close(self) -> None:
            self.closed_attempts += 1
            raise OSError("close also failed")

    built: list[_TransientSock] = []

    def _build() -> _TransientSock:
        s = _TransientSock()
        built.append(s)
        return s

    sender = BeaconSender(name="X", web_port=80)
    sender._open_socket = _build  # type: ignore[assignment]
    monkeypatch.setattr(discovery_module.time, "monotonic", lambda: 1000.0)

    waits = {"n": 0}

    def _fake_wait(timeout: float) -> bool:
        waits["n"] += 1
        if waits["n"] >= 4:
            sender._stop_event.set()
        return False

    sender._stop_event.wait = _fake_wait  # type: ignore[assignment]

    sender._run()

    # Each iteration tore down the socket and rebuilt. We expect >= 2 rebuilds
    # which proves the close-raised-OSError branch didn't wedge the loop.
    assert len(built) >= 2


def test_beacon_sender_run_finally_with_no_socket_built(monkeypatch) -> None:
    from openfollow.web.discovery import BeaconSender

    def _always_fail() -> None:
        raise OSError("boom")

    sender = BeaconSender(name="X", web_port=80)
    sender._open_socket = _always_fail  # type: ignore[assignment]
    monkeypatch.setattr(discovery_module.time, "monotonic", lambda: 1000.0)

    sender._stop_event.set()  # stop before the first iteration begins
    # Must not raise.
    sender._run()


def test_beacon_sender_run_finally_swallows_close_oserror(monkeypatch) -> None:
    from openfollow.web.discovery import BeaconSender

    class _CloseFailsSock:
        def __init__(self) -> None:
            self.send_ok = 0

        def setsockopt(self, *a) -> None:
            pass

        def sendto(self, data: bytes, addr) -> None:
            self.send_ok += 1

        def close(self) -> None:
            raise OSError("close blew up")

    sock = _CloseFailsSock()
    sender = BeaconSender(name="X", web_port=80)
    sender._open_socket = lambda: sock  # type: ignore[assignment]

    # One successful iteration, then stop.
    calls = {"n": 0}

    def _fake_wait(timeout: float) -> bool:
        calls["n"] += 1
        sender._stop_event.set()
        return False

    sender._stop_event.wait = _fake_wait  # type: ignore[assignment]

    # Must complete without raising even though close() raises.
    sender._run()
    assert sock.send_ok == 1


# ---------------------------------------------------------------------------
# BeaconReceiver._run – SO_REUSEPORT AttributeError fallback
# ---------------------------------------------------------------------------


def test_beacon_receiver_run_tolerates_missing_so_reuseport(monkeypatch) -> None:
    receiver = BeaconReceiver()

    fake = _FakeRecvSocket([])

    def _stop_after_timeout(bufsize: int):
        receiver._stop_event.set()
        raise discovery_module.socket.timeout()

    fake.recvfrom = _stop_after_timeout  # type: ignore[assignment]

    monkeypatch.setattr(
        discovery_module.socket,
        "socket",
        lambda *a, **kw: fake,
    )
    # Simulate platform missing SO_REUSEPORT entirely. The lookup in _run
    # (`socket.SO_REUSEPORT`) must raise AttributeError and be caught.
    monkeypatch.delattr(discovery_module.socket, "SO_REUSEPORT", raising=False)

    receiver._run()

    assert fake.closed is True
    assert fake.bound_to == ("", discovery_module.BEACON_PORT)


# ---------------------------------------------------------------------------
# Beacon health properties for the diagnostics bundle
# ---------------------------------------------------------------------------


def test_beacon_sender_health_defaults_before_start() -> None:
    """A freshly-constructed sender reports zeros and ``not alive``
    so the diagnostics bundle can render meaningful state even
    when collected during boot, before the thread has started."""
    from openfollow.web.discovery import BeaconSender

    s = BeaconSender(name="X", web_port=80)
    assert s.is_alive is False
    assert s.consecutive_errors == 0
    assert s.last_send_ts == 0.0
    assert s.send_count == 0


def test_beacon_sender_records_successful_send() -> None:
    """One successful send bumps ``send_count`` + ``last_send_ts``
    and keeps ``consecutive_errors`` at zero."""
    from openfollow.web.discovery import BeaconSender

    class _OkSocket:
        def __init__(self) -> None:
            self.sent = 0

        def sendto(self, data: bytes, addr: tuple) -> int:  # noqa: ARG002
            self.sent += 1
            return len(data)

        def close(self) -> None:
            pass

    sock = _OkSocket()
    sender = BeaconSender(name="X", web_port=80)
    sender._open_socket = lambda: sock  # type: ignore[assignment]

    def _stop_after_one(_t: float) -> bool:
        sender._stop_event.set()
        return False

    sender._stop_event.wait = _stop_after_one  # type: ignore[assignment]

    sender._run()
    assert sender.send_count == 1
    assert sender.last_send_ts > 0.0
    assert sender.consecutive_errors == 0


@pytest.mark.parametrize(("sends", "errors_left"), [(3, 2), (4, 0)])
def test_beacon_sender_errors_clear_once_sends_keep_succeeding(monkeypatch, sends: int, errors_left: int) -> None:
    """Errors bump the counter, and one good send does not reset it: with
    macOS Local Network access off, a fresh socket's first send returns
    success while nothing leaves. A second good send after the hold does."""
    import openfollow.send_health as send_health_module
    from openfollow.web.discovery import BeaconSender

    monkeypatch.setattr(send_health_module, "RECOVERY_HOLD_S", 0.0)

    class _FlakySocket:
        def __init__(self) -> None:
            self.calls = 0

        def sendto(self, data: bytes, addr: tuple) -> int:  # noqa: ARG002
            self.calls += 1
            if self.calls <= 2:
                raise OSError(99, "transient")
            return len(data)

        def close(self) -> None:
            pass

    sock = _FlakySocket()
    sender = BeaconSender(name="X", web_port=80)
    sender._open_socket = lambda: sock  # type: ignore[assignment]
    iterations = {"n": 0}

    def _stop_after_n(_t: float) -> bool:
        iterations["n"] += 1
        if iterations["n"] >= sends:
            sender._stop_event.set()
        return False

    sender._stop_event.wait = _stop_after_n  # type: ignore[assignment]
    monkeypatch.setattr(
        discovery_module,
        "TRANSIENT_SEND_ERRNOS",
        frozenset(),
    )

    sender._run()
    assert sender.consecutive_errors == errors_left
    assert sender.send_count == sends - 2


def _run_beacon(sender: BeaconSender, sock: object, sends: int) -> None:
    sender._open_socket = lambda: sock  # type: ignore[assignment]
    iterations = {"n": 0}

    def _stop_after_n(_t: float) -> bool:
        iterations["n"] += 1
        if iterations["n"] >= sends:
            sender._stop_event.set()
        return False

    sender._stop_event.wait = _stop_after_n  # type: ignore[assignment]
    sender._run()


class _RefusingSocket:
    def sendto(self, data: bytes, addr: tuple) -> int:  # noqa: ARG002
        raise OSError(errno.EHOSTUNREACH, "No route to host")

    def close(self) -> None:
        pass


def test_beacon_send_failures_log_once_per_streak(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # However long the three sends take, they never reach failing.
    monkeypatch.setattr("openfollow.send_health.FAILING_AFTER_S", float("inf"))
    sender = BeaconSender(name="X", web_port=80)
    with caplog.at_level(logging.INFO):
        _run_beacon(sender, _RefusingSocket(), sends=3)
    assert [r.getMessage() for r in caplog.records if "Discovery" in r.getMessage()] == [
        f"Discovery: send failed: [Errno {errno.EHOSTUNREACH}] No route to host"
    ]
    status = sender.send_health.status()
    assert (status.failed, status.errno, sender.consecutive_errors) == (3, errno.EHOSTUNREACH, 3)


def test_a_socket_that_takes_one_beacon_then_refuses_never_reads_as_recovered(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """macOS with Local Network access off: each fresh socket's first send
    returns success and nothing leaves, the next one is refused. Nothing gets
    through, so nothing may be logged as a recovery."""
    import openfollow.send_health as send_health_module

    monkeypatch.setattr(send_health_module, "FAILING_AFTER_S", 0.0)
    monkeypatch.setattr(send_health_module, "RECOVERY_HOLD_S", 0.0)

    class _FirstSendOnly:
        def __init__(self) -> None:
            self.sent = 0

        def sendto(self, data: bytes, addr: tuple) -> int:  # noqa: ARG002
            self.sent += 1
            if self.sent > 1:
                raise OSError(errno.EHOSTUNREACH, "No route to host")
            return len(data)

        def close(self) -> None:
            pass

    sender = BeaconSender(name="X", web_port=80)
    sender._open_socket = _FirstSendOnly  # type: ignore[assignment]
    iterations = {"n": 0}

    def _stop_after_n(_t: float) -> bool:
        iterations["n"] += 1
        if iterations["n"] >= 12:
            sender._stop_event.set()
        return False

    sender._stop_event.wait = _stop_after_n  # type: ignore[assignment]
    with caplog.at_level(logging.INFO):
        sender._run()

    status = sender.send_health.status()
    assert status.state == "failing"
    assert sender.consecutive_errors == 6
    assert not [r for r in caplog.records if "again" in r.getMessage() or "recovered" in r.getMessage()]


class _BeaconSocket:
    def __init__(self, send_fails: bool = False) -> None:
        self._send_fails = send_fails

    def sendto(self, data: bytes, addr: tuple) -> int:  # noqa: ARG002
        if self._send_fails:
            raise OSError(errno.EACCES, "Permission denied")
        return len(data)

    def close(self) -> None:
        pass


def _run_beacon_opening_late(sender: BeaconSender, failed_opens: int, sock: object, sends: int) -> None:
    """Run the loop over *failed_opens* refused opens, then *sends* beacons on *sock*."""
    opens = {"n": 0}

    def _open() -> object:
        opens["n"] += 1
        if opens["n"] <= failed_opens:
            raise OSError(errno.EADDRNOTAVAIL, "Can't assign requested address")
        return sock

    sender._open_socket = _open  # type: ignore[assignment]
    waits = {"n": 0}

    def _stop_after_the_sends(_t: float) -> bool:
        waits["n"] += 1
        if waits["n"] >= failed_opens + sends:
            sender._stop_event.set()
        return False

    sender._stop_event.wait = _stop_after_the_sends  # type: ignore[assignment]
    sender._run()


@pytest.mark.parametrize(("send_fails", "expected"), [(True, 4), (False, 3)])
def test_beacon_open_failures_count_until_beacons_keep_leaving(send_fails: bool, expected: int) -> None:
    """A failed open is a beacon that did not leave; a socket that then sends once has not ended that."""
    sender = BeaconSender(name="X", web_port=80)
    _run_beacon_opening_late(sender, failed_opens=3, sock=_BeaconSocket(send_fails), sends=1)
    assert sender.consecutive_errors == expected


def test_beacon_open_failures_clear_once_sends_keep_succeeding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("openfollow.send_health.RECOVERY_HOLD_S", 0.0)
    sender = BeaconSender(name="X", web_port=80)
    _run_beacon_opening_late(sender, failed_opens=3, sock=_BeaconSocket(), sends=2)
    assert sender.consecutive_errors == 0
    assert sender.send_health.status().state == "ok"


def test_a_beacon_socket_that_never_opens_raises_a_row_named_by_its_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Other stations stop seeing this one, though no beacon send ever failed."""
    monkeypatch.setattr("openfollow.send_health.FAILING_AFTER_S", 0.0)
    sender = BeaconSender(name="X", web_port=80)
    _run_beacon_opening_late(sender, failed_opens=2, sock=_BeaconSocket(), sends=0)
    status = sender.send_health.status()
    assert (status.state, status.error, status.failed) == ("failing", "Can't assign requested address", 2)


def test_beacon_reopen_starts_a_new_record() -> None:
    sender = BeaconSender(name="X", web_port=80)
    _run_beacon(sender, _RefusingSocket(), sends=2)
    sender.reopen()
    assert sender.send_health.status().state == "ok"
    assert sender.consecutive_errors == 0


def test_beacon_receiver_health_defaults_before_start() -> None:
    receiver = BeaconReceiver()
    assert receiver.is_alive is False
    assert receiver.packets_received == 0
    assert receiver.last_recv_ts == 0.0


def test_beacon_receiver_counts_self_filtered_packets() -> None:
    """The diagnostics bundle distinguishes "no multicast at all"
    from "multicast works but every packet is mine" by comparing
    ``packets_received`` against ``len(get_peers())``. Self-
    filtered packets must still bump the counter."""
    receiver = BeaconReceiver()
    receiver._local_port = 80
    receiver._local_ips = {"127.0.0.1"}
    receiver._local_ips_ts = time.monotonic() + 1000  # skip refresh

    receiver._handle_packet(
        _beacon_bytes(name="self", web_port=80),
        "127.0.0.1",
    )
    assert receiver.packets_received == 1
    assert receiver.last_recv_ts > 0.0
    assert receiver.get_peers() == []  # self-filtered, no peer entry


def test_beacon_receiver_counts_remote_packets() -> None:
    receiver = BeaconReceiver()
    receiver._local_port = 99
    receiver._local_ips = set()
    receiver._local_ips_ts = time.monotonic() + 1000

    receiver._handle_packet(
        _beacon_bytes(name="remote", web_port=80),
        "10.0.0.5",
    )
    assert receiver.packets_received == 1
    peers = receiver.get_peers()
    assert len(peers) == 1
    assert peers[0].name == "remote"


# ---------------------------------------------------------------------------
# update_iface_ip – repoint the beacon interface after a host IP change
# ---------------------------------------------------------------------------


def test_beacon_sender_update_iface_ip_flags_reopen_on_change() -> None:
    from openfollow.web.discovery import BeaconSender

    sender = BeaconSender(name="N", web_port=80, iface_ip="10.0.0.1")
    sender.update_iface_ip("10.0.0.2")

    assert sender._iface_ip == "10.0.0.2"
    assert sender._reopen.is_set()


def test_beacon_sender_update_iface_ip_noop_when_unchanged() -> None:
    from openfollow.web.discovery import BeaconSender

    sender = BeaconSender(name="N", web_port=80, iface_ip="10.0.0.1")
    sender.update_iface_ip("10.0.0.1")

    assert sender._iface_ip == "10.0.0.1"
    assert not sender._reopen.is_set()


def test_beacon_sender_rebuilds_socket_on_iface_change(monkeypatch) -> None:
    """A live iface change drops the open socket and reopens bound to the new IP."""
    from openfollow.web.discovery import BeaconSender

    monkeypatch.setattr(discovery_module, "BEACON_INTERVAL", 0.02)

    sender = BeaconSender(name="N", web_port=80, iface_ip="10.0.0.1")
    opened_with: list[str] = []
    sockets: list[_FakeSocket] = []

    def _open() -> _FakeSocket:
        opened_with.append(sender._iface_ip)
        sock = _FakeSocket()
        sockets.append(sock)
        return sock

    sender._open_socket = _open  # type: ignore[assignment]

    sender.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (sockets and sockets[0].send_count >= 1):
            time.sleep(0.01)
        assert sockets and sockets[0].send_count >= 1, "first socket never sent"

        sender.update_iface_ip("10.0.0.2")

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (len(opened_with) >= 2 and opened_with[-1] == "10.0.0.2"):
            time.sleep(0.01)
        assert opened_with[-1] == "10.0.0.2", "socket not reopened on the new interface"
        assert sockets[0].closed, "old socket must close before the rebuild"
    finally:
        sender.stop()


def test_beacon_sender_drain_reopen_keeps_socket_when_no_request() -> None:
    from openfollow.web.discovery import BeaconSender

    sender = BeaconSender(name="N", web_port=80)
    sock = _FakeSocket()
    assert sender._drain_reopen(sock) is sock
    assert not sock.closed


def test_beacon_sender_drain_reopen_closes_socket_and_forces_rebuild() -> None:
    from openfollow.web.discovery import BeaconSender

    sender = BeaconSender(name="N", web_port=80)
    sock = _FakeSocket()
    sender._reopen.set()
    assert sender._drain_reopen(sock) is None
    assert sock.closed
    assert not sender._reopen.is_set()


def test_beacon_sender_drain_reopen_with_no_open_socket() -> None:
    from openfollow.web.discovery import BeaconSender

    sender = BeaconSender(name="N", web_port=80)
    sender._reopen.set()
    assert sender._drain_reopen(None) is None
    assert not sender._reopen.is_set()


def test_beacon_sender_drain_reopen_swallows_close_error() -> None:
    from openfollow.web.discovery import BeaconSender

    class _BadCloseSocket(_FakeSocket):
        def close(self) -> None:
            raise OSError("interface already gone")

    sender = BeaconSender(name="N", web_port=80)
    sender._reopen.set()
    assert sender._drain_reopen(_BadCloseSocket()) is None


def test_beacon_receiver_update_iface_ip_flags_reopen_on_change() -> None:
    receiver = BeaconReceiver(iface_ip="10.0.0.1")
    receiver.update_iface_ip("10.0.0.2")

    assert receiver._iface_ip == "10.0.0.2"
    assert receiver._reopen.is_set()


def test_beacon_receiver_update_iface_ip_noop_when_unchanged() -> None:
    receiver = BeaconReceiver(iface_ip="10.0.0.1")
    receiver.update_iface_ip("10.0.0.1")

    assert receiver._iface_ip == "10.0.0.1"
    assert not receiver._reopen.is_set()


class _IdleRecvSocket:
    """Receive-socket double: ``recvfrom`` always times out so the loop idles."""

    def __init__(self) -> None:
        self.closed = False

    def recvfrom(self, _n: int) -> tuple[bytes, tuple[str, int]]:
        time.sleep(0.005)
        raise TimeoutError

    def settimeout(self, _t: float) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def test_beacon_receiver_rebuilds_socket_on_iface_change(monkeypatch) -> None:
    """A live iface change breaks the recv loop so it rejoins on the new IP."""
    monkeypatch.setattr(discovery_module, "BEACON_INTERVAL", 0.02)

    receiver = BeaconReceiver(iface_ip="10.0.0.1")
    opened_with: list[str] = []
    sockets: list[_IdleRecvSocket] = []

    def _setup() -> _IdleRecvSocket:
        opened_with.append(receiver._iface_ip)
        sock = _IdleRecvSocket()
        sockets.append(sock)
        return sock

    receiver._setup_socket = _setup  # type: ignore[assignment]

    receiver.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not opened_with:
            time.sleep(0.01)
        assert opened_with, "receiver never opened its socket"
        first = sockets[0]

        receiver.update_iface_ip("10.0.0.2")

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (len(opened_with) >= 2 and opened_with[-1] == "10.0.0.2"):
            time.sleep(0.01)
        assert opened_with[-1] == "10.0.0.2", "socket not rejoined on the new interface"
        assert first.closed, "old socket must close before the rebuild"
    finally:
        receiver.stop()


def test_beacon_receiver_update_iface_ip_resets_self_filter_cache() -> None:
    """The new IP must be re-resolved into the self-filter immediately, else the
    host's own looped-back beacon passes the filter and it self-lists as a peer."""
    receiver = BeaconReceiver(iface_ip="10.0.0.1")
    receiver._local_ips_ts = 99999.0  # pretend a recent self-filter refresh
    receiver.update_iface_ip("10.0.0.2")
    assert receiver._local_ips_ts == float("-inf")  # forced re-resolve on the next packet


def test_beacon_receiver_recv_loop_returns_on_reopen() -> None:
    """A pending repoint makes the loop return at once without reading."""
    receiver = BeaconReceiver()
    receiver._reopen.set()

    class _NeverRead:
        def recvfrom(self, _n: int) -> tuple[bytes, tuple[str, int]]:
            raise AssertionError("recvfrom must not run while a repoint is pending")

    receiver._recv_loop(_NeverRead())
    assert not receiver._reopen.is_set()


def test_beacon_receiver_recv_loop_dispatches_then_exits_on_stop() -> None:
    """Normal path: one datagram is dispatched, the timeout branch then lets
    the stop flag terminate the loop."""
    receiver = BeaconReceiver()
    receiver._local_port = 99  # not our port -> packet isn't self-filtered

    beacon = _beacon_bytes(name="remote", web_port=80)

    class _OneThenStop:
        def __init__(self) -> None:
            self._calls = 0

        def recvfrom(self, _n: int) -> tuple[bytes, tuple[str, int]]:
            self._calls += 1
            if self._calls == 1:
                return beacon, ("10.0.0.5", 50505)
            receiver._stop_event.set()
            raise TimeoutError

    receiver._recv_loop(_OneThenStop())
    assert receiver.packets_received == 1


class TestPublicReopen:
    """A link that flapped needs both sockets rebuilt even at an unchanged
    address: the kernel drops the group membership and the egress route when
    the address is removed, and the same address returning does not restore
    either - so the unchanged-IP guard in update_iface_ip is not enough."""

    def test_sender_reopen_arms_a_rebuild(self) -> None:
        from openfollow.web.discovery import BeaconSender

        sender = BeaconSender(name="Node", web_port=80, version="0.1.0", iface_ip="")
        assert not sender._reopen.is_set()
        sender.reopen()
        assert sender._reopen.is_set()

    def test_receiver_reopen_arms_a_rebuild(self) -> None:
        from openfollow.web.discovery import BeaconReceiver

        receiver = BeaconReceiver()
        assert not receiver._reopen.is_set()
        receiver.reopen()
        assert receiver._reopen.is_set()


def test_a_beacon_carries_the_psn_axes_it_was_given() -> None:
    sender = BeaconSender(name="Node", web_port=80, psn_axes="X,Z,-Y")
    packet = BeaconPacket.from_bytes(sender._packet.to_bytes())
    assert packet is not None
    assert packet.psn_axes == "X,Z,-Y"

    sender.update_psn_axes("-Y,X,Z")
    packet = BeaconPacket.from_bytes(sender._packet.to_bytes())
    assert packet is not None
    assert packet.psn_axes == "-Y,X,Z"


def test_a_beacon_without_psn_axes_reads_as_the_stage_axes() -> None:
    packet = BeaconPacket.from_bytes(_beacon_bytes())
    assert packet is not None
    assert packet.psn_axes == "X,Y,Z"


@pytest.mark.parametrize("axes", ["X,X,Z", "up", "", None, 3, ["X", "Y", "Z"], "X,Y,Z" * 50])
def test_a_beacon_with_unreadable_psn_axes_is_kept_with_none_known(axes: object) -> None:
    packet = BeaconPacket.from_bytes(_beacon_bytes(psn_axes=axes))
    assert packet is not None
    assert packet.name == "Node"
    assert packet.psn_axes == ""


def test_a_peer_keeps_the_psn_axes_its_beacon_named() -> None:
    receiver = BeaconReceiver()
    receiver._handle_packet(_beacon_bytes(psn_axes="X,Z,Y"), "192.0.2.20")
    receiver._handle_packet(_beacon_bytes(web_port=81), "192.0.2.21")
    by_ip = {peer.ip: peer.psn_axes for peer in receiver.get_peers()}
    assert by_ip == {"192.0.2.20": "X,Z,Y", "192.0.2.21": "X,Y,Z"}


def test_a_beacon_carries_the_psn_group_it_was_given() -> None:
    sender = BeaconSender(name="Node", web_port=80, psn_group="236.10.10.20")
    packet = BeaconPacket.from_bytes(sender._packet.to_bytes())
    assert packet is not None
    assert packet.psn_group == "236.10.10.20"

    sender.update_psn_group("236.10.10.10")
    packet = BeaconPacket.from_bytes(sender._packet.to_bytes())
    assert packet is not None
    assert packet.psn_group == "236.10.10.10"


@pytest.mark.parametrize(
    "group", ["192.0.2.1", "236.10.10.256", "236.010.10.10", "ff02::1", "", None, 236, ["236.10.10.10"]]
)
def test_a_beacon_with_an_unreadable_psn_group_is_kept_with_none_known(group: object) -> None:
    packet = BeaconPacket.from_bytes(_beacon_bytes(psn_group=group))
    assert packet is not None
    assert packet.name == "Node"
    assert packet.psn_group == ""


def test_a_peer_keeps_the_psn_group_its_beacon_named() -> None:
    receiver = BeaconReceiver()
    receiver._handle_packet(_beacon_bytes(psn_group=" 236.10.10.20 "), "192.0.2.20")
    receiver._handle_packet(_beacon_bytes(web_port=81), "192.0.2.21")
    by_ip = {peer.ip: peer.psn_group for peer in receiver.get_peers()}
    assert by_ip == {"192.0.2.20": "236.10.10.20", "192.0.2.21": ""}


# -- Stations no longer heard ---------------------------------------------------------------------


def _peer(name: str, ip: str, age_s: float) -> PeerInfo:
    return PeerInfo(name, ip, 80, "0.1.0", time.monotonic() - age_s)


def _departed(receiver: BeaconReceiver) -> list[PeerInfo]:
    return receiver.get_peers_and_departed()[1]


def test_a_station_no_longer_heard_is_listed_with_its_last_beacon() -> None:
    receiver = BeaconReceiver()
    gone = _peer("Gone", "10.0.0.10", 60.0)
    receiver._peers = {gone.address: gone, "10.0.0.11:80": _peer("Here", "10.0.0.11", 0.0)}

    assert [peer.name for peer in receiver.get_peers()] == ["Here"]
    assert _departed(receiver) == [gone]


def test_a_station_no_longer_heard_is_listed_most_recent_first() -> None:
    receiver = BeaconReceiver()
    older, newer = _peer("Older", "10.0.0.10", 600.0), _peer("Newer", "10.0.0.11", 60.0)
    receiver._peers = {older.address: older, newer.address: newer}

    assert [peer.name for peer in _departed(receiver)] == ["Newer", "Older"]


def test_a_station_no_longer_heard_is_forgotten_after_its_keep_time() -> None:
    receiver = BeaconReceiver()
    kept = _peer("Kept", "10.0.0.10", discovery_module.DEPARTED_KEEP_S - 60.0)
    expired = _peer("Expired", "10.0.0.11", discovery_module.DEPARTED_KEEP_S + 60.0)
    receiver._peers = {kept.address: kept, expired.address: expired}

    assert _departed(receiver) == [kept]


def test_the_stations_no_longer_heard_are_capped_keeping_the_newest(monkeypatch) -> None:
    monkeypatch.setattr(discovery_module, "MAX_PEERS", 2)
    receiver = BeaconReceiver()
    peers = [_peer(f"S{i}", f"10.0.0.{10 + i}", 60.0 + i) for i in range(3)]
    receiver._peers = {peer.address: peer for peer in peers}

    assert [peer.name for peer in _departed(receiver)] == ["S0", "S1"]


@pytest.mark.parametrize(
    ("sender_ip", "name"),
    [("10.0.0.10", "Elsewhere"), ("10.0.0.99", "Gone")],
    ids=["same address", "same name at a new address"],
)
@pytest.mark.parametrize("listed_first", [True, False], ids=["listed in between", "not listed in between"])
def test_a_station_heard_again_is_no_longer_departed(sender_ip: str, name: str, listed_first: bool) -> None:
    receiver = BeaconReceiver()
    gone = _peer("Gone", "10.0.0.10", 60.0)
    receiver._peers = {gone.address: gone}
    if listed_first:
        assert _departed(receiver) == [gone]

    receiver._handle_packet(BeaconPacket(name=name, web_port=80).to_bytes(), sender_ip)

    assert _departed(receiver) == []


def test_another_station_heard_leaves_the_departed_alone() -> None:
    receiver = BeaconReceiver()
    gone = _peer("Gone", "10.0.0.10", 60.0)
    nameless = _peer("", "10.0.0.12", 120.0)
    receiver._peers = {gone.address: gone, nameless.address: nameless}
    _departed(receiver)

    receiver._handle_packet(BeaconPacket(name="", web_port=80).to_bytes(), "10.0.0.11")

    assert _departed(receiver) == [gone, nameless]


def test_a_station_that_moved_while_its_beacons_kept_coming_leaves_no_departed_row() -> None:
    receiver = BeaconReceiver()
    receiver._handle_packet(BeaconPacket(name="Stage Left", web_port=80).to_bytes(), "10.0.0.10")
    receiver._handle_packet(BeaconPacket(name="Stage Left", web_port=80).to_bytes(), "10.0.0.11")
    receiver._peers["10.0.0.10:80"].last_seen -= discovery_module.PEER_TIMEOUT + 1.0

    assert [peer.ip for peer in receiver.get_peers()] == ["10.0.0.11"]
    assert _departed(receiver) == []


def test_a_station_that_shares_its_name_with_one_still_heard_stays_departed() -> None:
    receiver = BeaconReceiver()
    receiver._handle_packet(BeaconPacket(name="Stage Left", web_port=80).to_bytes(), "10.0.0.11")
    receiver._first_seen["10.0.0.11:80"] -= 600.0  # heard all along
    gone = _peer("Stage Left", "10.0.0.10", 60.0)
    receiver._peers[gone.address] = gone
    _departed(receiver)

    receiver._handle_packet(BeaconPacket(name="Stage Left", web_port=80).to_bytes(), "10.0.0.11")

    assert _departed(receiver) == [gone]


def test_a_nameless_station_that_falls_silent_is_listed_even_as_another_nameless_one_appears() -> None:
    receiver = BeaconReceiver()
    receiver._handle_packet(BeaconPacket(name="", web_port=80).to_bytes(), "10.0.0.10")
    receiver._handle_packet(BeaconPacket(name="", web_port=80).to_bytes(), "10.0.0.11")
    receiver._peers["10.0.0.10:80"].last_seen -= discovery_module.PEER_TIMEOUT + 1.0

    assert [peer.ip for peer in _departed(receiver)] == ["10.0.0.10"]
