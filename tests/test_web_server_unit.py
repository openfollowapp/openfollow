# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Unit tests for ConfigWebServer / _ThreadingWSGIServer / _QuietHandler.

All tests in this module are hermetic – no real HTTP sockets, no live Bottle
server.  Beacon I/O is neutralised via monkeypatch so the tests can exercise
lifecycle guards, provider wiring, and error paths without touching the
network.  Integration-style tests (against a live server) live in
``tests/test_web_server.py`` under the ``integration`` marker.
"""

from __future__ import annotations

import errno
import logging
import socket
import threading
import time

import pytest

import openfollow
import openfollow.web.discovery as discovery_module
from openfollow.web.server import ConfigWebServer
from tests._port_sharing import STATION_ADDRESS, SharingKernel, share_ports

pytestmark = pytest.mark.unit

# A fixed port number used in place of a real free-port lookup. Unit tests
# never invoke ``ConfigWebServer.start()``, so the port is never bound – it
# only needs to be present on the instance for identity / introspection.
_UNIT_PLACEHOLDER_PORT = 18080

# ---------------------------------------------------------------------------
# Infrastructure
# ---------------------------------------------------------------------------


def _make_quiet_server(
    tmp_path,
    monkeypatch,
    *,
    port: int = _UNIT_PLACEHOLDER_PORT,
    local_ip: str = "",
    host: str = "127.0.0.1",
    **kwargs,
) -> ConfigWebServer:
    """Build a ConfigWebServer with beacon I/O neutralised so unit tests can
    exercise lifecycle and provider methods without touching the network."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    return ConfigWebServer(
        config_path=str(tmp_path / "config.toml"),
        host=host,
        port=port,
        system_name=kwargs.pop("system_name", "UnitSystem"),
        local_ip=local_ip,
        **kwargs,
    )


class _FakeSocket:
    """Minimal stand-in for ``socket.socket`` used by ``_can_bind`` tests.

    Implements just enough of the socket protocol (context-manager,
    ``setsockopt``, ``bind``) to exercise the production code path without
    touching the OS network stack. Pass ``bind_error`` to simulate an
    ``EADDRINUSE``-style failure.
    """

    def __init__(self, bind_error: OSError | None = None) -> None:
        self._bind_error = bind_error
        self.binds: list[tuple[str, int]] = []

    def setsockopt(self, *_args, **_kwargs) -> None:
        return None

    def bind(self, addr: tuple[str, int]) -> None:
        self.binds.append(addr)
        if self._bind_error is not None:
            raise self._bind_error

    def __enter__(self) -> _FakeSocket:
        return self

    def __exit__(self, *_exc) -> bool:
        return False


# ---------------------------------------------------------------------------
# ConfigWebServer – lifecycle guards and provider paths
# ---------------------------------------------------------------------------


def test_configwebserver_local_ip_fallback_when_not_on_interface(
    tmp_path,
    monkeypatch,
    caplog,
) -> None:
    monkeypatch.setattr(
        "openfollow.web.server.get_local_ipv4_addresses",
        lambda: {"10.99.99.99"},
    )
    monkeypatch.setattr(
        "openfollow.web.server.get_primary_local_ipv4",
        lambda default="127.0.0.1": "10.99.99.99",
    )

    with caplog.at_level("WARNING", logger="openfollow.web.server"):
        srv = _make_quiet_server(tmp_path, monkeypatch, local_ip="203.0.113.5")

    assert srv.local_ip == "10.99.99.99"
    assert any("not a local interface" in r.message for r in caplog.records)


def test_configwebserver_local_ip_preserved_when_matches_interface(
    tmp_path,
    monkeypatch,
) -> None:
    """When the configured local_ip matches an interface, it's used verbatim
    (line 116 branch – does NOT enter the fallback warning)."""
    monkeypatch.setattr(
        "openfollow.web.server.get_local_ipv4_addresses",
        lambda: {"10.0.0.55", "127.0.0.1"},
    )

    srv = _make_quiet_server(tmp_path, monkeypatch, local_ip="10.0.0.55")

    assert srv.local_ip == "10.0.0.55"


def test_configwebserver_log_ring_property_round_trip(tmp_path, monkeypatch) -> None:
    from openfollow.logging_setup import RingBufferLogHandler

    ring = RingBufferLogHandler(capacity=4)
    srv = _make_quiet_server(tmp_path, monkeypatch, log_ring=ring)
    assert srv.log_ring is ring
    # Default-None construction (the path the existing test fleet
    # has used for every other test).
    bare = _make_quiet_server(tmp_path, monkeypatch)
    assert bare.log_ring is None


def test_configwebserver_update_system_name_syncs_beacon(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)
    srv.update_system_name("Renamed")

    assert srv.system_name == "Renamed"
    assert srv._beacon_sender._packet.name == "Renamed"


def test_configwebserver_command_queue_proxies(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)

    # Button detection wizard.
    assert srv.is_button_detection_active() is False
    srv.request_button_detection()
    srv.set_button_detection_active(True)
    assert srv.is_button_detection_active() is True
    srv.set_button_detection_active(False)
    assert srv.is_button_detection_active() is False

    # Cancel forwards to the queue's cancel edge.
    srv.cancel_button_detection()
    assert srv._command_queue.consume_button_detection_cancel_requested() is True

    # Update workflow – queue a deb-release update; it occupies the
    # single in-flight slot.
    ok = srv.request_deb_update("svc")
    assert ok is True
    srv.set_update_status("running", message="installing", error="")
    status = srv.get_update_status()
    assert status["state"] == "running"
    assert status["message"] == "installing"

    # A second update request is rejected because the update started
    # above is still in flight – for both the deb-release and the
    # offline-upload path.
    assert srv.request_deb_update("svc") is False
    assert srv.request_local_update("svc", deb_path="/tmp/openfollow-update-x.deb") is False


def test_configwebserver_request_local_update_forwards_payload(tmp_path, monkeypatch) -> None:
    """request_local_update must forward deb_path to the queue and queue an
    offline install when idle."""
    srv = _make_quiet_server(tmp_path, monkeypatch)

    assert srv.request_local_update("svc", deb_path="/tmp/openfollow-update-x.deb") is True
    payload = srv._command_queue.consume_update_requested()
    assert payload is not None
    assert payload["kind"] == "deb-local"
    assert payload["service_name"] == "svc"
    assert payload["deb_path"] == "/tmp/openfollow-update-x.deb"


def test_configwebserver_providers_return_empty_when_unset(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)

    assert srv.get_runtime_stats() == {}
    assert srv.get_preview_snapshot() is None
    assert srv.get_zone_states() == []
    assert srv.get_marker_positions() == []
    assert srv.get_full_snapshot() is None
    assert srv.get_network_state() is None  #


def test_configwebserver_get_network_state_invokes_provider(
    tmp_path,
    monkeypatch,
) -> None:
    expected = {
        "interfaces": ["eth0"],
        "active_interface": "eth0",
        "method": "DHCP",
        "address": "10.0.0.5",
    }
    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        network_state_provider=lambda: expected,
    )
    assert srv.get_network_state() == expected


def test_configwebserver_get_network_state_swallows_provider_exception(
    tmp_path,
    monkeypatch,
) -> None:

    def boom():
        raise RuntimeError("adapter offline")

    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        network_state_provider=boom,
    )
    assert srv.get_network_state() is None


def test_configwebserver_providers_are_invoked_when_set(tmp_path, monkeypatch) -> None:
    """Provider callables must actually be called (lines 220, 226, 232, 238, 244)."""
    stats = {"fps": 30}
    snap = b"jpg-bytes"
    zones = [(0, True, 2), (1, False, 0)]
    markers = [(1, 12.5, -7.0)]
    full = b"full-jpg"

    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        runtime_stats_provider=lambda: stats,
        preview_snapshot_provider=lambda: snap,
        zone_state_provider=lambda: zones,
        marker_positions_provider=lambda: markers,
        full_snapshot_provider=lambda: full,
    )

    assert srv.get_runtime_stats() == stats
    assert srv.get_preview_snapshot() == snap
    assert srv.get_zone_states() == zones
    assert srv.get_marker_positions() == markers
    assert srv.get_full_snapshot() == full


def test_configwebserver_get_local_peer_info_reflects_identity(
    tmp_path,
    monkeypatch,
) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, system_name="Local")
    peer = srv.get_local_peer_info()

    assert peer.name == "Local"
    assert peer.web_port == srv.port
    assert peer.ip == srv.local_ip
    # Version must reflect the real package version, not the "0.1.0" placeholder.
    assert peer.version == openfollow.__version__
    # last_seen is time.monotonic() – sanity-check monotonic direction rather than
    # an exact value, which would be flaky.
    assert peer.last_seen > 0.0


def test_configwebserver_beacon_advertises_real_version(tmp_path, monkeypatch) -> None:
    """The emitted discovery beacon must carry the real package version so
    peers, the Overview list, and the diagnostics bundle don't see "0.1.0"."""
    srv = _make_quiet_server(tmp_path, monkeypatch)

    # Round-trip the packet the sender serialises onto the wire.
    emitted = discovery_module.BeaconPacket.from_bytes(srv._beacon_sender._packet.to_bytes())

    assert emitted is not None
    assert emitted.version == openfollow.__version__


def test_configwebserver_can_bind_true_when_bind_succeeds(monkeypatch) -> None:
    from openfollow.web import server as server_mod

    created: list[_FakeSocket] = []

    def _factory(*_a, **_kw) -> _FakeSocket:
        sock = _FakeSocket()
        created.append(sock)
        return sock

    monkeypatch.setattr(server_mod.socket, "socket", _factory)

    assert ConfigWebServer._can_bind("127.0.0.1", 12345) is True
    assert created[-1].binds == [("127.0.0.1", 12345)]

    assert ConfigWebServer._can_bind("0.0.0.0", 12345) is True
    # Wildcard host must be rewritten to "" before the bind call.
    assert created[-1].binds == [("", 12345)]


def test_configwebserver_can_bind_false_when_bind_raises_oserror(monkeypatch) -> None:
    from openfollow.web import server as server_mod

    monkeypatch.setattr(
        server_mod.socket,
        "socket",
        lambda *_a, **_kw: _FakeSocket(bind_error=OSError("address already in use")),
    )

    assert ConfigWebServer._can_bind("127.0.0.1", 12345) is False


def test_configwebserver_start_short_circuits_when_thread_exists(
    tmp_path,
    monkeypatch,
) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)

    sentinel_thread = object()
    srv._thread = sentinel_thread  # type: ignore[assignment]

    # Must not even attempt a bind check – verify by monkeypatching _can_bind
    # to blow up if called.
    def _boom(*a, **kw):
        raise AssertionError("_can_bind must not be called on second start")

    monkeypatch.setattr(srv, "_can_bind", _boom)

    srv.start()  # must early-return
    assert srv._thread is sentinel_thread


def test_configwebserver_start_refuses_when_no_port_can_bind(
    tmp_path,
    monkeypatch,
    caplog,
) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)

    monkeypatch.setattr(srv, "_can_bind", lambda h, p: False)

    beacon_started = {"sender": False, "receiver": False}
    monkeypatch.setattr(
        srv._beacon_sender,
        "start",
        lambda: beacon_started.__setitem__("sender", True),
    )
    monkeypatch.setattr(
        srv._beacon_receiver,
        "start",
        lambda: beacon_started.__setitem__("receiver", True),
    )

    with caplog.at_level("ERROR", logger="openfollow.web.server"):
        srv.start()

    assert srv._thread is None
    assert srv._fallback_thread is None
    assert beacon_started == {"sender": False, "receiver": False}
    assert any("no fallback port" in r.message for r in caplog.records)


def test_configwebserver_hard_error_log_excludes_primary_from_fallback_list(
    tmp_path,
    monkeypatch,
    caplog,
) -> None:
    """Regression: when the operator configures the primary port to one of
    the fallback entries (e.g. 8080) and nothing binds, the hard-error log
    must not list that port as part of the "fallback port set" – the
    candidate loop explicitly skipped it, so listing it would be
    misleading."""
    from openfollow.web import server as server_mod

    primary = server_mod._FALLBACK_PORTS[0]
    srv = _make_quiet_server(tmp_path, monkeypatch, port=primary)
    monkeypatch.setattr(srv, "_can_bind", lambda h, p: False)

    with caplog.at_level("ERROR", logger="openfollow.web.server"):
        srv.start()

    [record] = [r for r in caplog.records if "no fallback port" in r.message]
    # The fallback list in the message must omit the primary port – the
    # remaining chain entries are what was actually tried.
    expected_chain = [p for p in server_mod._FALLBACK_PORTS if p != primary]
    expected_fragment = f"({', '.join(str(p) for p in expected_chain)})"
    assert expected_fragment in record.message
    assert f"({primary}, " not in record.message
    assert f", {primary})" not in record.message


def test_configwebserver_run_logs_oserror_and_clears_state(
    tmp_path,
    monkeypatch,
    caplog,
) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)

    # Simulate a leftover thread handle so the finally-block cleanup is observable.
    srv._thread = "sentinel"  # type: ignore[assignment]
    srv._http_server = "alive"

    def _boom(*a, **kw):
        raise OSError("port 80 requires root")

    import wsgiref.simple_server as wsgi_mod

    monkeypatch.setattr(wsgi_mod, "make_server", _boom)

    with caplog.at_level("ERROR", logger="openfollow.web.server"):
        srv._run(srv._host, srv.port, "primary")

    assert srv._thread is None
    assert srv._http_server is None
    assert any("failed on" in r.message for r in caplog.records)


def test_configwebserver_run_logs_unexpected_exception(
    tmp_path,
    monkeypatch,
    caplog,
) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)
    srv._thread = "sentinel"  # type: ignore[assignment]

    def _boom(*a, **kw):
        raise RuntimeError("unexpected")

    import wsgiref.simple_server as wsgi_mod

    monkeypatch.setattr(wsgi_mod, "make_server", _boom)

    with caplog.at_level("ERROR", logger="openfollow.web.server"):
        srv._run(srv._host, srv.port, "primary")

    assert srv._thread is None
    assert srv._http_server is None
    assert any("crashed" in r.message for r in caplog.records)


def test_configwebserver_start_spawns_primary_and_first_fallback(
    tmp_path,
    monkeypatch,
) -> None:
    from openfollow.web import server as server_mod

    srv = _make_quiet_server(tmp_path, monkeypatch, port=9999)
    monkeypatch.setattr(srv, "_can_bind", lambda h, p: True)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    srv.start()

    assert srv._thread is not None
    assert srv._fallback_thread is not None
    # First fallback in the chain wins because it bound.
    assert srv._fallback_port == server_mod._FALLBACK_PORTS[0]
    assert srv._fallback_thread._args == (srv._host, server_mod._FALLBACK_PORTS[0], "fallback")


def test_configwebserver_start_falls_through_to_second_fallback_when_first_busy(
    tmp_path,
    monkeypatch,
) -> None:
    from openfollow.web import server as server_mod

    srv = _make_quiet_server(tmp_path, monkeypatch, port=9999)

    busy = {server_mod._FALLBACK_PORTS[0]}

    def _selective_bind(host: str, port: int) -> bool:
        return port not in busy

    monkeypatch.setattr(srv, "_can_bind", _selective_bind)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    srv.start()

    assert srv._fallback_port == server_mod._FALLBACK_PORTS[1]
    assert srv._fallback_thread is not None


def test_configwebserver_start_skips_fallback_entry_matching_primary(
    tmp_path,
    monkeypatch,
) -> None:
    """If the operator configured the primary port to one of the fallback
    entries, that entry is skipped (no point binding the same address
    twice) and the next chain entry is used."""
    from openfollow.web import server as server_mod

    primary = server_mod._FALLBACK_PORTS[0]
    srv = _make_quiet_server(tmp_path, monkeypatch, port=primary)

    monkeypatch.setattr(srv, "_can_bind", lambda h, p: True)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    srv.start()

    # 8080 is the primary; the fallback walker skips it and picks 2010.
    assert srv._fallback_port == server_mod._FALLBACK_PORTS[1]


def test_configwebserver_start_skips_all_fallbacks_when_busy(
    tmp_path,
    monkeypatch,
) -> None:
    """When every fallback port is taken but the primary still binds, the
    server runs on primary only and ``_fallback_port`` stays None."""
    from openfollow.web import server as server_mod

    srv = _make_quiet_server(tmp_path, monkeypatch, port=9999)

    busy = set(server_mod._FALLBACK_PORTS)

    def _selective_bind(host: str, port: int) -> bool:
        return port not in busy

    monkeypatch.setattr(srv, "_can_bind", _selective_bind)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    srv.start()

    assert srv._thread is not None
    assert srv._fallback_thread is None
    assert srv._fallback_port is None


def test_configwebserver_start_uses_fallback_when_primary_fails(
    tmp_path,
    monkeypatch,
    caplog,
) -> None:
    from openfollow.web import server as server_mod

    srv = _make_quiet_server(tmp_path, monkeypatch, port=80)

    def _selective_bind(host: str, port: int) -> bool:
        return port != 80

    monkeypatch.setattr(srv, "_can_bind", _selective_bind)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    with caplog.at_level("WARNING", logger="openfollow.web.server"):
        srv.start()

    assert srv._thread is None
    assert srv._fallback_thread is not None
    assert srv._fallback_port == server_mod._FALLBACK_PORTS[0]
    assert any("Primary web UI port 80 unavailable" in r.message for r in caplog.records)


def test_configwebserver_display_port_returns_primary_when_slot_live(
    tmp_path,
    monkeypatch,
) -> None:
    """``display_port`` reads the live HTTP server slots, not a flag set
    pre-bind. Primary slot non-None → return the configured port."""
    srv = _make_quiet_server(tmp_path, monkeypatch, port=9000)
    srv._http_server = object()
    srv._fallback_http_server = object()
    srv._fallback_port = 8080

    # Primary wins when both are live – that's the URL the operator
    # originally configured.
    assert srv.display_port == 9000


def test_configwebserver_display_port_returns_fallback_when_primary_slot_empty(
    tmp_path,
    monkeypatch,
) -> None:
    """Primary slot empty (failed to bind, or crashed mid-run) but fallback
    live → return the fallback port. This is the case the HUD needs to
    surface so the operator types a URL that actually works."""
    srv = _make_quiet_server(tmp_path, monkeypatch, port=80)
    srv._http_server = None
    srv._fallback_http_server = object()
    srv._fallback_port = 8080

    assert srv.display_port == 8080


def test_configwebserver_display_port_falls_back_to_primary_when_nothing_live(
    tmp_path,
    monkeypatch,
) -> None:
    """Both slots empty (never started, or fully stopped) → return the
    configured port. The URL won't work, but a blank HUD value is worse."""
    srv = _make_quiet_server(tmp_path, monkeypatch, port=80)
    srv._http_server = None
    srv._fallback_http_server = None
    srv._fallback_port = None

    assert srv.display_port == 80


@pytest.mark.parametrize(
    ("primary", "fallback", "expected"),
    [
        (True, True, ("192.0.2.10:9000", "listening")),
        (False, True, ("192.0.2.10:8080", "listening on the fallback port, not 9000")),
        (False, False, ("192.0.2.10:9000", "not listening")),
    ],
    ids=["primary", "fallback", "down"],
)
def test_configwebserver_listener_says_whether_and_where_it_serves(
    tmp_path, monkeypatch, primary: bool, fallback: bool, expected: tuple[str, str]
) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, port=9000, host="192.0.2.10")
    srv._http_server = object() if primary else None
    srv._fallback_http_server = object() if fallback else None
    srv._fallback_port = 8080 if fallback else None
    assert srv.listener == expected


def test_configwebserver_listener_names_the_wildcard(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, port=9000, host="")
    srv._http_server = object()
    assert srv.listener == ("0.0.0.0:9000", "listening")


def test_configwebserver_display_port_ignores_stale_primary_bound_flag(
    tmp_path,
    monkeypatch,
) -> None:
    """Regression: with the old ``_primary_bound`` flag, a primary thread
    that crashed in ``_run`` would leave the flag stuck at True and the
    HUD would lie about reachability. Deriving from the live slot fixes
    this – even if some other state suggests primary "should" be up, the
    slot being None is authoritative."""
    srv = _make_quiet_server(tmp_path, monkeypatch, port=80)
    srv._http_server = None  # primary thread crashed and cleared its slot
    srv._fallback_http_server = object()
    srv._fallback_port = 8080

    assert srv.display_port == 8080


def test_configwebserver_start_is_idempotent_in_fallback_only_mode(
    tmp_path,
    monkeypatch,
) -> None:
    """Regression: the old guard checked only ``_thread``. When the primary
    failed and only the fallback was running, a second ``start()`` call
    would re-probe ``_can_bind`` and could log a spurious hard error.
    The guard must trip on either thread."""
    srv = _make_quiet_server(tmp_path, monkeypatch)

    sentinel_thread = object()
    srv._fallback_thread = sentinel_thread  # type: ignore[assignment]
    # Primary thread slot stays None – the only liveness signal is fallback.

    def _boom(*a, **kw):
        raise AssertionError("_can_bind must not be called when fallback is alive")

    monkeypatch.setattr(srv, "_can_bind", _boom)

    srv.start()  # must early-return without re-probing
    assert srv._fallback_thread is sentinel_thread


def test_configwebserver_run_clears_fallback_port_on_finally(
    tmp_path,
    monkeypatch,
) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)
    srv._fallback_port = 8080
    srv._fallback_thread = "sentinel"  # type: ignore[assignment]

    class _FakeSrv:
        def serve_forever(self) -> None:
            return None  # immediate return triggers finally

    import wsgiref.simple_server as wsgi_mod

    monkeypatch.setattr(wsgi_mod, "make_server", lambda *a, **kw: _FakeSrv())

    srv._run(srv._host, 8080, "fallback")

    assert srv._fallback_port is None
    assert srv._fallback_http_server is None
    assert srv._fallback_thread is None


def test_configwebserver_run_clears_fallback_state_on_oserror(
    tmp_path,
    monkeypatch,
    caplog,
) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)
    srv._fallback_thread = "sentinel"  # type: ignore[assignment]
    srv._fallback_http_server = "alive"

    def _boom(*a, **kw):
        raise OSError("port unavailable")

    import wsgiref.simple_server as wsgi_mod

    monkeypatch.setattr(wsgi_mod, "make_server", _boom)

    with caplog.at_level("ERROR", logger="openfollow.web.server"):
        srv._run(srv._host, 8080, "fallback")

    assert srv._fallback_thread is None
    assert srv._fallback_http_server is None


def test_configwebserver_run_assigns_to_fallback_slot(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)

    captured: dict[str, object] = {}

    class _FakeSrv:
        def serve_forever(self) -> None:
            captured["primary"] = srv._http_server
            captured["fallback"] = srv._fallback_http_server

    import wsgiref.simple_server as wsgi_mod

    monkeypatch.setattr(wsgi_mod, "make_server", lambda *a, **kw: _FakeSrv())

    srv._run(srv._host, 8080, "fallback")

    assert captured["primary"] is None
    assert isinstance(captured["fallback"], _FakeSrv)
    # The finally block clears the slot after serve_forever returns.
    assert srv._fallback_http_server is None


def test_needs_loopback_listener_only_for_pinned_non_loopback_host(tmp_path, monkeypatch) -> None:
    cases = [
        ("0.0.0.0", False),
        ("", False),
        ("127.0.0.1", False),
        ("127.0.0.5", False),
        ("::1", False),
        ("10.0.0.5", True),
        ("192.168.1.20", True),
    ]
    for host, expected in cases:
        srv = _make_quiet_server(tmp_path, monkeypatch, host=host)
        assert srv._needs_loopback_listener() is expected, host


def test_start_spawns_loopback_listener_for_pinned_host(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, port=9999, host="10.0.0.5")
    monkeypatch.setattr(srv, "_can_bind", lambda h, p: True)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    srv.start()

    assert srv._loopback_thread is not None
    # Loopback listener serves 127.0.0.1 on the live (primary) port.
    assert srv._loopback_thread._args == ("127.0.0.1", 9999, "loopback")


def test_run_assigns_to_loopback_slot(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, host="10.0.0.5")

    captured: dict[str, object] = {}

    class _FakeSrv:
        def serve_forever(self) -> None:
            captured["loopback"] = srv._loopback_http_server

    import wsgiref.simple_server as wsgi_mod

    monkeypatch.setattr(wsgi_mod, "make_server", lambda *a, **kw: _FakeSrv())

    srv._run("127.0.0.1", 9999, "loopback")

    assert isinstance(captured["loopback"], _FakeSrv)
    assert srv._loopback_http_server is None  # finally clears the slot


def test_stop_joins_loopback_thread(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, host="10.0.0.5")

    shutdown_count = {"n": 0}
    join_count = {"n": 0}

    class _FakeHttp:
        def shutdown(self) -> None:
            shutdown_count["n"] += 1

        def server_close(self) -> None:
            pass

    class _FakeThread:
        def join(self, timeout: float) -> None:
            join_count["n"] += 1

    srv._loopback_http_server = _FakeHttp()
    srv._loopback_thread = _FakeThread()
    srv.stop()

    assert shutdown_count["n"] == 1
    assert join_count["n"] == 1
    assert srv._loopback_thread is None


def test_configwebserver_stop_joins_fallback_thread(tmp_path, monkeypatch) -> None:
    """stop() must shut down the fallback HTTP server and join its thread."""
    srv = _make_quiet_server(tmp_path, monkeypatch)

    shutdown_count = {"n": 0}
    join_count = {"n": 0}

    class _FakeHttp:
        def shutdown(self) -> None:
            shutdown_count["n"] += 1

        def server_close(self) -> None:
            pass

    class _FakeThread:
        def join(self, timeout: float) -> None:
            join_count["n"] += 1

    srv._fallback_http_server = _FakeHttp()
    srv._fallback_thread = _FakeThread()  # type: ignore[assignment]

    srv.stop()

    assert shutdown_count["n"] == 1
    assert join_count["n"] == 1
    assert srv._fallback_thread is None


def test_configwebserver_stop_joins_existing_thread(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)

    shutdown_called = {"n": 0}
    joined = {"n": 0}

    class _FakeHttp:
        def shutdown(self) -> None:
            shutdown_called["n"] += 1

        def server_close(self) -> None:
            pass

    class _FakeThread:
        def __init__(self) -> None:
            self.is_alive_calls = 0

        def join(self, timeout: float) -> None:
            joined["n"] += 1

    srv._http_server = _FakeHttp()
    srv._thread = _FakeThread()  # type: ignore[assignment]

    srv.stop()

    assert shutdown_called["n"] == 1
    assert joined["n"] == 1
    assert srv._thread is None


def test_configwebserver_stop_without_http_server_still_stops_beacons(
    tmp_path,
    monkeypatch,
) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)

    sender_stopped = {"n": 0}
    receiver_stopped = {"n": 0}
    monkeypatch.setattr(
        srv._beacon_sender,
        "stop",
        lambda: sender_stopped.__setitem__("n", sender_stopped["n"] + 1),
    )
    monkeypatch.setattr(
        srv._beacon_receiver,
        "stop",
        lambda: receiver_stopped.__setitem__("n", receiver_stopped["n"] + 1),
    )

    srv.stop()  # nothing to join, nothing to shut down

    assert sender_stopped["n"] == 1
    assert receiver_stopped["n"] == 1


def test_configwebserver_on_peer_discovered_logs(tmp_path, monkeypatch, caplog) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)

    from openfollow.web.discovery import PeerInfo

    peer = PeerInfo(
        name="Remote",
        ip="10.1.2.3",
        web_port=9000,
        version="0.1.0",
        last_seen=time.monotonic(),
    )

    with caplog.at_level("INFO", logger="openfollow.web.server"):
        srv._on_peer_discovered(peer)

    assert any("Remote" in r.message and "10.1.2.3:9000" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# _ThreadingWSGIServer – concurrency overflow path
# ---------------------------------------------------------------------------


def _half_closed_pair() -> tuple[socket.socket, socket.socket]:
    """A rejected connection whose client sent its request and half-closed: the station's end, the client's end."""
    ours, theirs = socket.socketpair()
    theirs.shutdown(socket.SHUT_WR)
    theirs.settimeout(5)
    return ours, theirs


@pytest.fixture()
def rejected_client():
    ours, theirs = _half_closed_pair()
    yield ours, theirs
    ours.close()
    theirs.close()


def test_threading_wsgi_server_returns_503_when_semaphore_full(monkeypatch, rejected_client) -> None:
    from openfollow.web import server as server_mod

    # Swap in a pre-exhausted semaphore so the first acquire attempt fails.
    exhausted = threading.BoundedSemaphore(1)
    exhausted.acquire()  # leaves zero permits
    monkeypatch.setattr(server_mod, "_request_semaphore", exhausted)
    ours, theirs = rejected_client

    shutdowns: list[object] = []
    srv = server_mod._ThreadingWSGIServer.__new__(server_mod._ThreadingWSGIServer)
    srv.shutdown_request = lambda req: shutdowns.append(req)  # type: ignore[assignment]

    srv.process_request_thread(ours, ("127.0.0.1", 40000))

    assert theirs.recv(65536) == server_mod._REQUEST_BUSY_RESPONSE
    assert theirs.recv(65536) == b""
    assert shutdowns == [ours]


def test_threading_wsgi_server_swallows_sendall_oserror(monkeypatch) -> None:
    from openfollow.web import server as server_mod

    exhausted = threading.BoundedSemaphore(1)
    exhausted.acquire()
    monkeypatch.setattr(server_mod, "_request_semaphore", exhausted)

    half_closed: list[int] = []

    class _FlakyRequest:
        def sendall(self, data: bytes) -> None:
            raise OSError("broken pipe")

        def shutdown(self, how: int) -> None:
            half_closed.append(how)

    shutdowns: list[object] = []
    srv = server_mod._ThreadingWSGIServer.__new__(server_mod._ThreadingWSGIServer)
    srv.shutdown_request = lambda req: shutdowns.append(req)  # type: ignore[assignment]

    # Must not propagate the OSError.
    srv.process_request_thread(_FlakyRequest(), ("127.0.0.1", 40001))

    assert len(shutdowns) == 1
    assert half_closed == []  # no answer went out, so there is nothing to wait for


def test_threading_wsgi_server_swallows_shutdown_exception(monkeypatch, rejected_client) -> None:
    from openfollow.web import server as server_mod

    exhausted = threading.BoundedSemaphore(1)
    exhausted.acquire()
    monkeypatch.setattr(server_mod, "_request_semaphore", exhausted)

    srv = server_mod._ThreadingWSGIServer.__new__(server_mod._ThreadingWSGIServer)

    def _boom(req):
        raise RuntimeError("transport went away")

    srv.shutdown_request = _boom  # type: ignore[assignment]

    # Must not raise – exception is swallowed at lines 80-81.
    srv.process_request_thread(rejected_client[0], ("127.0.0.1", 40002))


def test_threading_wsgi_server_counts_rejection(monkeypatch) -> None:
    """A 503 rejection must bump the module-level rejection counter so the
    diagnostics bundle reports the cap being hit instead of a constant 0."""
    from openfollow.web import server as server_mod

    exhausted = threading.BoundedSemaphore(1)
    exhausted.acquire()  # leaves zero permits
    monkeypatch.setattr(server_mod, "_request_semaphore", exhausted)
    # Reset the cumulative counter so the assertion is order-independent.
    monkeypatch.setattr(server_mod, "_request_semaphore_rejections", 0)

    srv = server_mod._ThreadingWSGIServer.__new__(server_mod._ThreadingWSGIServer)
    srv.shutdown_request = lambda req: None  # type: ignore[assignment]

    pairs = [_half_closed_pair(), _half_closed_pair()]
    try:
        srv.process_request_thread(pairs[0][0], ("127.0.0.1", 40010))
        srv.process_request_thread(pairs[1][0], ("127.0.0.1", 40011))
    finally:
        for sock in (s for pair in pairs for s in pair):
            sock.close()

    assert server_mod._request_semaphore_rejections == 2


def test_threading_wsgi_server_closes_a_refused_connection_whatever_the_drain_raises(
    monkeypatch, rejected_client
) -> None:
    from openfollow.web import server as server_mod

    exhausted = threading.BoundedSemaphore(1)
    exhausted.acquire()
    monkeypatch.setattr(server_mod, "_request_semaphore", exhausted)

    def _boom(_request: object) -> None:
        raise RuntimeError("drain failed")

    monkeypatch.setattr(server_mod, "_discard_busy_request", _boom)
    shutdowns: list[object] = []
    srv = server_mod._ThreadingWSGIServer.__new__(server_mod._ThreadingWSGIServer)
    srv.shutdown_request = lambda req: shutdowns.append(req)  # type: ignore[assignment]

    with pytest.raises(RuntimeError):
        srv.process_request_thread(rejected_client[0], ("127.0.0.1", 40013))
    assert shutdowns == [rejected_client[0]]


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _busy_lines(caplog) -> list[tuple[int, str]]:
    return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "openfollow.web.server"]


@pytest.fixture()
def busy_log(caplog):
    from openfollow.web import server as server_mod

    caplog.set_level("INFO", logger="openfollow.web.server")
    clock = _FakeClock()
    return server_mod._BusyLog(clock=clock), clock


def test_a_burst_of_refusals_logs_one_line(busy_log, caplog) -> None:
    log, clock = busy_log
    for i in range(50):
        clock.now = i
        log.refused("192.0.2.7")
    lines = _busy_lines(caplog)
    assert len(lines) == 1
    assert lines[0][0] == logging.WARNING
    assert "192.0.2.7" in lines[0][1]


def test_a_reminder_comes_after_the_interval_and_carries_the_count(busy_log, caplog) -> None:
    from openfollow.web import server as server_mod

    log, clock = busy_log
    log.refused("192.0.2.7")
    for _ in range(49):
        clock.now = server_mod._BUSY_LOG_INTERVAL_S - 0.1
        log.refused("192.0.2.7")
    assert len(_busy_lines(caplog)) == 1
    clock.now = server_mod._BUSY_LOG_INTERVAL_S
    log.refused("192.0.2.7")
    clock.now = server_mod._BUSY_LOG_INTERVAL_S + 1
    log.refused("192.0.2.7")
    lines = _busy_lines(caplog)
    assert [level for level, _ in lines] == [logging.WARNING, logging.WARNING]
    assert "refused 50 more requests" in lines[1][1]


def test_an_accept_during_a_busy_streak_does_not_end_it(busy_log, caplog) -> None:
    from openfollow.web import server as server_mod

    log, clock = busy_log
    log.refused("192.0.2.7")
    clock.now = server_mod._BUSY_LOG_INTERVAL_S - 1
    log.refused("192.0.2.7")
    clock.now = server_mod._BUSY_LOG_INTERVAL_S + 1
    log.accepted()
    log.refused("192.0.2.7")
    lines = _busy_lines(caplog)
    assert [level for level, _ in lines] == [logging.WARNING, logging.WARNING]
    assert "refused 2 more requests" in lines[1][1]


def test_an_accept_after_a_quiet_interval_ends_the_streak(busy_log, caplog) -> None:
    from openfollow.web import server as server_mod

    log, clock = busy_log
    log.accepted()
    log.refused("192.0.2.7")
    clock.now = 1
    log.refused("192.0.2.7")
    clock.now = 1 + server_mod._BUSY_LOG_INTERVAL_S
    log.accepted()
    log.accepted()
    log.refused("192.0.2.8")
    lines = _busy_lines(caplog)
    assert [level for level, _ in lines] == [logging.WARNING, logging.INFO, logging.WARNING]
    assert "accepts requests again; 1 refused" in lines[1][1]
    assert "192.0.2.8" in lines[2][1]


def test_configwebserver_rejection_count_surfaces_via_property(tmp_path, monkeypatch, rejected_client) -> None:
    """The ``request_semaphore_rejections`` property must report the live
    counter, not a placeholder zero, so diagnostics reflect rejections."""
    from openfollow.web import server as server_mod

    monkeypatch.setattr(server_mod, "_request_semaphore_rejections", 0)
    srv = _make_quiet_server(tmp_path, monkeypatch)
    assert srv.request_semaphore_rejections == 0

    exhausted = threading.BoundedSemaphore(1)
    exhausted.acquire()
    monkeypatch.setattr(server_mod, "_request_semaphore", exhausted)

    wsgi = server_mod._ThreadingWSGIServer.__new__(server_mod._ThreadingWSGIServer)
    wsgi.shutdown_request = lambda req: None  # type: ignore[assignment]
    wsgi.process_request_thread(rejected_client[0], ("127.0.0.1", 40012))

    assert srv.request_semaphore_rejections == 1


def test_configwebserver_run_shuts_down_server_bound_after_stop(tmp_path, monkeypatch) -> None:
    """Regression: if ``stop()`` runs in the window before ``_run`` publishes
    its HTTP-server slot, the freshly bound server must still be released
    rather than left squatting the port. With the stop already set,
    ``_run`` must close the server and never enter ``serve_forever``."""
    srv = _make_quiet_server(tmp_path, monkeypatch)
    srv._thread = "sentinel"  # type: ignore[assignment]
    srv._stop_event.set()  # stop() already ran and missed the slot

    closed = {"n": 0}
    served = {"n": 0}

    class _FakeSrv:
        def serve_forever(self) -> None:
            served["n"] += 1

        def server_close(self) -> None:
            closed["n"] += 1

    import wsgiref.simple_server as wsgi_mod

    monkeypatch.setattr(wsgi_mod, "make_server", lambda *a, **kw: _FakeSrv())

    srv._run(srv._host, srv.port, "primary")

    assert served["n"] == 0  # must NOT start serving
    assert closed["n"] == 1  # port released directly
    assert srv._http_server is None  # finally cleared the slot
    assert srv._thread is None


def test_configwebserver_stop_flags_stopping_before_snapshot(tmp_path, monkeypatch) -> None:
    """stop() must set its event so a worker that publishes its slot after
    stop() began still self-closes instead of holding the port."""
    srv = _make_quiet_server(tmp_path, monkeypatch)

    assert not srv._stop_event.is_set()
    srv.stop()
    assert srv._stop_event.is_set()


def test_configwebserver_start_mints_its_own_stop_event(tmp_path, monkeypatch) -> None:
    """A stop()+start() cycle must mint a new event so the new workers
    don't immediately self-shutdown."""
    srv = _make_quiet_server(tmp_path, monkeypatch, port=9999)
    srv._stop_event.set()

    monkeypatch.setattr(srv, "_can_bind", lambda h, p: True)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    srv.start()

    assert not srv._stop_event.is_set()


def test_quiet_handler_records_the_address_the_connection_arrived_on() -> None:
    import http.client
    from types import SimpleNamespace

    from openfollow.web.server import _QuietHandler

    handler = _QuietHandler.__new__(_QuietHandler)
    handler.server = SimpleNamespace(base_environ={})
    handler.request_version = "HTTP/1.1"
    handler.command = "GET"
    handler.path = "/"
    handler.client_address = ("198.51.100.7", 50000)
    handler.headers = http.client.HTTPMessage()
    handler.connection = SimpleNamespace(getsockname=lambda: ("192.0.2.10", 80))
    environ = handler.get_environ()
    assert environ["SERVER_ADDR"] == "192.0.2.10"
    assert environ["REMOTE_ADDR"] == "198.51.100.7"


def test_quiet_handler_log_request_is_noop() -> None:
    from openfollow.web.server import _QuietHandler

    handler = _QuietHandler.__new__(_QuietHandler)
    # Must not raise and must return None regardless of arguments.
    assert handler.log_request() is None
    assert handler.log_request(200, "100") is None
    assert handler.log_request(code=500, size="0") is None


# ---------------------------------------------------------------------------
# get_local_peer_info – live local-IP refresh after a runtime IP change
# ---------------------------------------------------------------------------


def test_get_local_peer_info_adopts_live_ip_change(tmp_path, monkeypatch) -> None:
    """A static→DHCP switch (new address, same interface) is picked up without
    a restart: the self-row IP and both beacon interfaces follow the provider."""
    monkeypatch.setattr(
        "openfollow.web.server.get_local_ipv4_addresses",
        lambda: {"10.0.0.1", "10.0.0.2"},
    )
    current = {"ip": "10.0.0.1"}
    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        local_ip="10.0.0.1",
        station_ip="10.0.0.1",
        local_ip_provider=lambda: current["ip"],
    )

    assert srv.get_local_peer_info().ip == "10.0.0.1"

    current["ip"] = "10.0.0.2"
    srv._local_ip_refresh_ts -= 1000.0  # elapse the refresh throttle window
    assert srv.get_local_peer_info().ip == "10.0.0.2"
    assert srv.local_ip == "10.0.0.2"
    assert srv._beacon_sender._iface_ip == "10.0.0.2"
    assert srv._beacon_receiver._iface_ip == "10.0.0.2"


def test_the_beacons_follow_the_station_interface_by_name(tmp_path, monkeypatch) -> None:
    """A new station interface at the same address still repoints them: a VLAN
    child can hold its parent's link-local address."""
    monkeypatch.setattr("openfollow.web.server.get_local_ipv4_addresses", lambda: {"169.254.7.7"})
    station = {"iface": "eth1"}
    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        local_ip="169.254.7.7",
        station_ip="169.254.7.7",
        local_ip_provider=lambda: "169.254.7.7",
        station_iface_provider=lambda: station["iface"],
    )
    assert (srv._beacon_sender.iface, srv._beacon_receiver._iface) == ("eth1", "eth1")

    station["iface"] = "eth1.2"
    assert srv.refresh_local_ip() is True
    assert (srv._beacon_sender.iface, srv._beacon_receiver._iface) == ("eth1.2", "eth1.2")
    srv._local_ip_refresh_ts -= 1000.0
    assert srv.refresh_local_ip() is False


@pytest.mark.parametrize("unresolved", ["", "127.0.0.1"])
def test_get_local_peer_info_keeps_ip_when_provider_unresolved(
    tmp_path,
    monkeypatch,
    unresolved: str,
) -> None:
    """An offline / loopback resolution must not downgrade the last known IP."""
    monkeypatch.setattr(
        "openfollow.web.server.get_local_ipv4_addresses",
        lambda: {"10.0.0.1"},
    )
    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        local_ip="10.0.0.1",
        station_ip="10.0.0.1",
        local_ip_provider=lambda: unresolved,
    )

    assert srv.get_local_peer_info().ip == "10.0.0.1"
    # "Could not resolve" is not "unpin": an unpinned beacon follows the
    # routing table onto a NIC nobody chose, so a working pin has to survive.
    assert srv._beacon_sender._iface_ip == "10.0.0.1"


def test_get_local_peer_info_without_provider_uses_startup_ip(tmp_path, monkeypatch) -> None:
    """No provider wired (e.g. test harness) keeps the boot-time resolution."""
    monkeypatch.setattr(
        "openfollow.web.server.get_local_ipv4_addresses",
        lambda: {"10.0.0.1"},
    )
    srv = _make_quiet_server(tmp_path, monkeypatch, local_ip="10.0.0.1")

    assert srv.get_local_peer_info().ip == "10.0.0.1"


def test_get_local_peer_info_survives_provider_exception(tmp_path, monkeypatch, caplog) -> None:
    """A raising provider is logged and ignored – the self-row stays usable."""
    monkeypatch.setattr(
        "openfollow.web.server.get_local_ipv4_addresses",
        lambda: {"10.0.0.1"},
    )

    def _boom() -> str:
        raise RuntimeError("nic enumeration failed")

    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        local_ip="10.0.0.1",
        local_ip_provider=_boom,
    )

    with caplog.at_level("ERROR", logger="openfollow.web.server"):
        peer = srv.get_local_peer_info()

    assert peer.ip == "10.0.0.1"
    assert any("local_ip provider raised" in r.message for r in caplog.records)


def test_get_local_peer_info_throttles_ip_refresh(tmp_path, monkeypatch) -> None:
    """The live IP refresh runs on request paths; it must re-resolve at most
    once per TTL, not on every call (the provider enumerates interfaces)."""
    monkeypatch.setattr(
        "openfollow.web.server.get_local_ipv4_addresses",
        lambda: {"10.0.0.1", "10.0.0.2"},
    )
    calls = {"n": 0}

    def _provider() -> str:
        calls["n"] += 1
        return "10.0.0.1"

    srv = _make_quiet_server(tmp_path, monkeypatch, local_ip="10.0.0.1", local_ip_provider=_provider)

    srv.get_local_peer_info()
    assert calls["n"] == 1  # first call resolves
    srv.get_local_peer_info()
    assert calls["n"] == 1  # within TTL -> throttled, provider not called again

    # Simulate the TTL elapsing -> the next call re-resolves.
    srv._local_ip_refresh_ts -= 1000.0
    srv.get_local_peer_info()
    assert calls["n"] == 2


class TestGetNetworkInterfaces:
    """Each render reads the interface list; a failed read serves the last good one."""

    def test_no_provider_returns_empty(self, tmp_path, monkeypatch) -> None:
        """Stations wiring only the single-interface provider must degrade to
        an empty list, not raise – the card falls back to synthesising rows."""
        srv = _make_quiet_server(tmp_path, monkeypatch)
        assert srv.get_network_interfaces() == []

    def test_every_call_reads_the_provider(self, tmp_path, monkeypatch) -> None:
        """Each call asks the provider again."""
        addresses = iter(["10.0.0.5", "10.0.0.6"])

        def _provider() -> list[dict]:
            return [{"name": "eth0", "address": next(addresses)}]

        srv = _make_quiet_server(tmp_path, monkeypatch, network_interfaces_provider=_provider)
        assert srv.get_network_interfaces()[0]["address"] == "10.0.0.5"
        assert srv.get_network_interfaces()[0]["address"] == "10.0.0.6"

    def test_provider_failure_serves_the_last_good_snapshot(self, tmp_path, monkeypatch) -> None:
        """A transient backend failure must not blank the interface list -
        stale rows are far more useful than an empty card."""
        state = {"fail": False}

        def _provider() -> list[dict]:
            if state["fail"]:
                raise RuntimeError("nmcli exploded")
            return [{"name": "eth0", "address": "10.0.0.5"}]

        srv = _make_quiet_server(tmp_path, monkeypatch, network_interfaces_provider=_provider)
        assert srv.get_network_interfaces()[0]["address"] == "10.0.0.5"
        state["fail"] = True
        assert srv.get_network_interfaces()[0]["address"] == "10.0.0.5"

    def test_scan_drops_the_shared_reading(self, tmp_path, monkeypatch) -> None:
        scans: list[int] = []
        srv = _make_quiet_server(tmp_path, monkeypatch, network_rescan_handler=lambda: scans.append(1))
        srv.rescan_network()
        assert scans == [1]

    def test_scan_without_a_shared_reading_keeps_the_last_good_list(self, tmp_path, monkeypatch) -> None:
        state = {"fail": False}

        def _provider() -> list[dict]:
            if state["fail"]:
                raise RuntimeError("nmcli exploded")
            return [{"name": "eth0"}]

        srv = _make_quiet_server(tmp_path, monkeypatch, network_interfaces_provider=_provider)
        srv.get_network_interfaces()
        srv.rescan_network()
        state["fail"] = True
        assert [r["name"] for r in srv.get_network_interfaces()] == ["eth0"]

    def test_provider_failure_with_no_snapshot_yet_returns_empty(self, tmp_path, monkeypatch) -> None:
        def _provider() -> list[dict]:
            raise RuntimeError("nmcli exploded")

        srv = _make_quiet_server(tmp_path, monkeypatch, network_interfaces_provider=_provider)
        assert srv.get_network_interfaces() == []

    def test_the_diagnostics_read_reports_a_failure_instead_of_the_last_rows(self, tmp_path, monkeypatch) -> None:
        """The bundle says the backend failed; stale rows would read as current DHCP / static data."""
        state = {"fail": False}

        def _provider() -> list[dict]:
            if state["fail"]:
                raise RuntimeError("nmcli exploded")
            return [{"name": "eth0", "address": "10.0.0.5"}]

        def _sources() -> list[dict]:
            if state["fail"]:
                raise RuntimeError("nmcli exploded")
            return [{"name": "eth0", "address": "10.0.0.5", "source": "dhcp", "reason": ""}]

        srv = _make_quiet_server(
            tmp_path,
            monkeypatch,
            network_interfaces_provider=_provider,
            network_address_sources_provider=_sources,
        )
        assert srv.get_network_interfaces()[0]["address"] == "10.0.0.5"
        assert srv.read_address_sources() == [{"name": "eth0", "address": "10.0.0.5", "source": "dhcp", "reason": ""}]
        state["fail"] = True
        assert srv.get_network_interfaces()[0]["address"] == "10.0.0.5"
        with pytest.raises(RuntimeError, match="nmcli exploded"):
            srv.read_address_sources()

    def test_the_diagnostics_read_with_no_backend_reports_nothing(self, tmp_path, monkeypatch) -> None:
        assert _make_quiet_server(tmp_path, monkeypatch).read_address_sources() is None

    @staticmethod
    def _failing_after_first(rows: list[dict]):
        calls: list[int] = []

        def _provider() -> list[dict]:
            calls.append(1)
            if len(calls) > 1:
                raise RuntimeError("nmcli exploded")
            return rows

        return _provider

    def test_caller_cannot_mutate_the_last_good_list(self, tmp_path, monkeypatch) -> None:
        """Rows are handed out as a copy, so a template helper decorating them
        can't corrupt what a failed read serves next."""
        srv = _make_quiet_server(
            tmp_path, monkeypatch, network_interfaces_provider=self._failing_after_first([{"name": "eth0"}])
        )
        srv.get_network_interfaces().append({"name": "bogus"})
        assert [r["name"] for r in srv.get_network_interfaces()] == ["eth0"]

    def test_caller_cannot_mutate_a_last_good_row(self, tmp_path, monkeypatch) -> None:
        srv = _make_quiet_server(
            tmp_path, monkeypatch, network_interfaces_provider=self._failing_after_first([{"name": "eth0"}])
        )
        srv.get_network_interfaces()[0]["name"] = "corrupted"
        assert [r["name"] for r in srv.get_network_interfaces()] == ["eth0"]

    def test_caller_cannot_mutate_a_last_good_rows_list_value(self, tmp_path, monkeypatch) -> None:
        """Rows carry a ``dns`` list, which a per-row ``dict()`` would still share."""
        srv = _make_quiet_server(
            tmp_path,
            monkeypatch,
            network_interfaces_provider=self._failing_after_first([{"name": "eth0", "dns": ["1.1.1.1"]}]),
        )
        srv.get_network_interfaces()[0]["dns"].append("8.8.8.8")
        assert srv.get_network_interfaces()[0]["dns"] == ["1.1.1.1"]

    def test_the_provider_cannot_mutate_the_last_good_list_afterwards(self, tmp_path, monkeypatch) -> None:
        """The services provider rebuilds its rows each call, but a future one
        reusing dicts must not reach into what is kept."""
        rows = [{"name": "eth0"}]
        srv = _make_quiet_server(tmp_path, monkeypatch, network_interfaces_provider=self._failing_after_first(rows))
        srv.get_network_interfaces()
        rows[0]["name"] = "corrupted"
        assert [r["name"] for r in srv.get_network_interfaces()] == ["eth0"]


# ---------------------------------------------------------------------------
# Always-reachable web UI: the wildcard bind is what makes the link-local
# fallback usable, so it has to survive a station that boots with no address.
# ---------------------------------------------------------------------------


def test_wildcard_bind_accepts_on_every_interface(monkeypatch) -> None:
    """The bind must reach the socket layer as INADDR_ANY. A station whose
    address only appears after the DHCP fallback kicks in is reachable the
    moment it does, with no restart - but only if the listener took the
    wildcard rather than an address resolved at startup."""
    from openfollow.web import server as server_mod

    created: list[_FakeSocket] = []

    def _factory(*_a, **_kw) -> _FakeSocket:
        sock = _FakeSocket()
        created.append(sock)
        return sock

    monkeypatch.setattr(server_mod.socket, "socket", _factory)
    assert ConfigWebServer._can_bind("0.0.0.0", 12345) is True
    assert created[-1].binds == [("", 12345)]


def test_default_host_is_the_wildcard(tmp_path, monkeypatch) -> None:
    """Restricting the web UI is opt-in. Asserted on a constructed server so
    a change to how the default is applied is caught, not just its literal."""
    srv = _make_quiet_server(tmp_path, monkeypatch, host="0.0.0.0")
    assert srv._needs_loopback_listener() is False
    bare = ConfigWebServer(config_path=str(tmp_path / "c.toml"), port=1, system_name="x")
    assert bare._host == "0.0.0.0"


def test_pinned_bind_gets_a_loopback_listener(tmp_path, monkeypatch) -> None:
    """A pinned non-loopback bind still has to serve the on-screen browser,
    so the loopback slot is what keeps the device usable while the UI is
    restricted to one interface."""
    srv = _make_quiet_server(tmp_path, monkeypatch, host="192.168.1.5")
    assert srv._needs_loopback_listener() is True
    for host in ("127.0.0.1", "::1", "0.0.0.0", ""):
        assert _make_quiet_server(tmp_path, monkeypatch, host=host)._needs_loopback_listener() is False


def test_a_web_bind_iface_pin_still_serves_the_on_screen_browser(tmp_path, monkeypatch) -> None:
    """Carried end to end from the config field the operator sets: pinning
    the web UI to one interface must not take the on-screen browser (always
    loopback) with it, or the station's own recovery screen goes dark."""
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod
    from openfollow.configuration import AppConfig
    from openfollow.net_utils import resolve_web_bind

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {"eth1": [SimpleNamespace(family=_socket.AF_INET, address="172.16.4.20")]},
    )
    cfg = AppConfig(network_mode="advanced", web_bind_iface="eth1")
    host, _status = resolve_web_bind(cfg.web_bind, cfg.web_bind_iface)
    assert host == "172.16.4.20"
    assert _make_quiet_server(tmp_path, monkeypatch, host=host)._needs_loopback_listener() is True


def test_bind_host_reports_the_listening_address(tmp_path, monkeypatch) -> None:
    """The panel compares the configured pin against this to tell whether a
    restart is still owed, so it has to be the address actually bound."""
    assert _make_quiet_server(tmp_path, monkeypatch, host="10.0.0.9").bind_host == "10.0.0.9"


def test_web_bind_advisory_without_a_provider_is_empty(tmp_path, monkeypatch) -> None:
    """A server built without the runtime behind it (boot, unit contexts)
    reports no advisory rather than raising into the panel render."""
    srv = _make_quiet_server(tmp_path, monkeypatch)
    assert srv.get_web_bind_advisory() == {"status": "", "banner": "", "resolved_ip": ""}


def test_web_bind_advisory_survives_a_raising_provider(tmp_path, monkeypatch) -> None:
    """The advisory is decoration on a panel whose job is fixing
    reachability; a provider fault must not 500 the page that fixes it."""

    def _boom() -> dict[str, str]:
        raise RuntimeError("no runtime")

    srv = _make_quiet_server(tmp_path, monkeypatch, web_bind_advisory_provider=_boom)
    assert srv.get_web_bind_advisory() == {"status": "", "banner": "", "resolved_ip": ""}


def test_web_bind_advisory_passes_the_provider_through(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        web_bind_advisory_provider=lambda: {"status": "down", "banner": "b", "resolved_ip": ""},
    )
    assert srv.get_web_bind_advisory()["status"] == "down"


def test_suspending_beacons_marks_the_station_down(tmp_path, monkeypatch) -> None:
    """The observer's down edge is authoritative. The request-driven refresh
    is not, so a diagnostics bundle collected without a preceding page load
    would otherwise record the address as if it still reached the station."""
    srv = _make_quiet_server(tmp_path, monkeypatch)
    assert srv.station_interface_down is False

    srv.suspend_beacons()

    assert srv.station_interface_down is True


def test_reopening_beacons_clears_the_station_down_mark(tmp_path, monkeypatch) -> None:
    """Recovery is an observer decision too, not something to be discovered
    by whoever next loads a page."""
    srv = _make_quiet_server(tmp_path, monkeypatch)
    srv.suspend_beacons()

    srv.reopen_beacons()

    assert srv.station_interface_down is False


def test_refresh_local_ip_is_publicly_callable(tmp_path, monkeypatch) -> None:
    """The runtime observer drives the refresh on a timer. It used to happen
    only on a request path, so a station whose address changed healed its
    self-row and beacon interface only while a browser tab was open."""
    monkeypatch.setattr(
        "openfollow.web.server.get_local_ipv4_addresses",
        lambda: {"10.0.0.55"},
    )
    srv = _make_quiet_server(tmp_path, monkeypatch, local_ip="10.0.0.55")
    srv._local_ip_provider = lambda: "10.0.0.77"
    srv.refresh_local_ip()
    assert srv.local_ip == "10.0.0.77"


def test_reopen_beacons_rebuilds_both_sockets(tmp_path, monkeypatch) -> None:
    """Recovery from an interface outage: the unchanged-IP guard in
    update_iface_ip is not enough, because the kernel already dropped the
    membership and the route while the address string stayed put."""
    srv = _make_quiet_server(tmp_path, monkeypatch)
    srv._beacon_sender._reopen.clear()
    srv._beacon_receiver._reopen.clear()
    srv.reopen_beacons()
    assert srv._beacon_sender._reopen.is_set()
    assert srv._beacon_receiver._reopen.is_set()


# ---------------------------------------------------------------------------
# Beacon interface: pinned-but-down must stop it, never move it
# ---------------------------------------------------------------------------


def test_beacons_start_unpinned_when_the_station_pin_is_down(tmp_path, monkeypatch) -> None:
    """A station booted with its pinned interface dark must not advertise.

    ``station_ip=None`` is what the strict station resolver returns then. The
    displayed address still collapses to a string, so seeding the beacon from
    the display value is what let a misconfigured station advertise its name,
    version and web port on an unchosen NIC from its very first packet.
    """
    monkeypatch.setattr("openfollow.web.server.get_local_ipv4_addresses", lambda: {"10.0.0.1"})
    srv = _make_quiet_server(tmp_path, monkeypatch, local_ip="10.0.0.1", station_ip=None)

    assert srv._beacon_sender._iface_ip is None
    assert srv._beacon_receiver._iface_ip is None


def test_a_down_station_pin_is_reported_rather_than_left_implicit(tmp_path, monkeypatch) -> None:
    """The displayed address stays, and the state is published alongside it.

    Blanking it would take information away from an operator who is
    demonstrably connected - the web UI binds every interface, so it is usually
    still reachable at that address while the pinned one is dark. Leaving the
    number alone and saying nothing is the other half of the problem: the value
    silently stops meaning "where peers reach this station". This is what lets
    the self-row and the diagnostics bundle say which of the two it is.
    """
    monkeypatch.setattr("openfollow.web.server.get_local_ipv4_addresses", lambda: {"10.0.0.1"})
    resolved: list[str | None] = ["10.0.0.1"]
    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        local_ip="10.0.0.1",
        station_ip="10.0.0.1",
        local_ip_provider=lambda: resolved[0],
    )
    assert srv.station_interface_down is False

    resolved[0] = None
    srv._local_ip_refresh_ts -= 1000.0
    srv.refresh_local_ip()
    assert srv.station_interface_down is True
    assert srv.local_ip == "10.0.0.1", "the displayed address should still not be downgraded"

    # And it clears when the interface returns, so the row stops warning.
    resolved[0] = "10.0.0.1"
    srv._local_ip_refresh_ts -= 1000.0
    srv.refresh_local_ip()
    assert srv.station_interface_down is False, "the warning outlived the outage"


def test_a_station_pin_going_down_stops_the_beacons(tmp_path, monkeypatch) -> None:
    """The interface goes dark at runtime: both beacons take ``None`` and stop,
    while the displayed address keeps its last known good value.
    """
    monkeypatch.setattr("openfollow.web.server.get_local_ipv4_addresses", lambda: {"10.0.0.1"})
    resolved: list[str | None] = ["10.0.0.1"]
    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        local_ip="10.0.0.1",
        station_ip="10.0.0.1",
        local_ip_provider=lambda: resolved[0],
    )

    resolved[0] = None
    srv._local_ip_refresh_ts -= 1000.0  # elapse the refresh throttle window
    srv.refresh_local_ip()

    assert srv._beacon_sender._iface_ip is None
    assert srv._beacon_receiver._iface_ip is None
    assert srv.local_ip == "10.0.0.1", "the displayed address should not be downgraded"


class TestTheRefreshReportsWhetherItRepointed:
    """The observer's recovery path forces a rebuild only when the refresh did
    not already do one. Getting this backwards costs a rebuild in one
    direction and doubles it in the other, and neither shows up in a test that
    only checks where the beacons ended up."""

    def _server(self, tmp_path, monkeypatch, resolved, **kwargs):
        monkeypatch.setattr(
            "openfollow.web.server.get_local_ipv4_addresses",
            lambda: {"10.0.0.1", "10.0.0.2"},
        )
        return _make_quiet_server(
            tmp_path,
            monkeypatch,
            local_ip_provider=lambda: resolved[0],
            **kwargs,
        )

    def test_an_unchanged_address_reports_no_repoint(self, tmp_path, monkeypatch) -> None:
        """The case the forced rebuild exists for: nothing moved, so nothing
        was rebuilt, and the caller still has to rebuild the membership the
        kernel dropped."""
        resolved: list[str | None] = ["10.0.0.1"]
        srv = self._server(tmp_path, monkeypatch, resolved, local_ip="10.0.0.1", station_ip="10.0.0.1")
        srv._local_ip_refresh_ts -= 1000.0

        assert srv.refresh_local_ip() is False

    def test_a_new_address_reports_the_repoint(self, tmp_path, monkeypatch) -> None:
        resolved: list[str | None] = ["10.0.0.2"]
        srv = self._server(tmp_path, monkeypatch, resolved, local_ip="10.0.0.1", station_ip="10.0.0.1")
        srv._local_ip_refresh_ts -= 1000.0

        assert srv.refresh_local_ip() is True

    def test_going_dark_reports_the_repoint(self, tmp_path, monkeypatch) -> None:
        """Stopping the beacons is a rebuild too - the caller must not stack a
        forced reopen on top of sockets that were just torn down."""
        resolved: list[str | None] = [None]
        srv = self._server(tmp_path, monkeypatch, resolved, local_ip="10.0.0.1", station_ip="10.0.0.1")
        srv._local_ip_refresh_ts -= 1000.0

        assert srv.refresh_local_ip() is True

    def test_a_throttled_call_reports_no_repoint(self, tmp_path, monkeypatch) -> None:
        """A call that never read the provider cannot have repointed anything,
        so reporting a repoint would suppress the rebuild recovery owes."""
        resolved: list[str | None] = ["10.0.0.1"]
        srv = self._server(tmp_path, monkeypatch, resolved, local_ip="10.0.0.1", station_ip="10.0.0.1")
        srv._local_ip_refresh_ts -= 1000.0
        assert srv.refresh_local_ip() is False  # opens the throttle window

        # A value that WOULD repoint, so False can only mean "did not run".
        resolved[0] = "10.0.0.2"
        assert srv.refresh_local_ip() is False
        assert srv._beacon_sender.iface_ip != "10.0.0.2", "the throttled call ran after all"

    def test_an_unresolved_address_reports_no_repoint(self, tmp_path, monkeypatch) -> None:
        resolved: list[str | None] = [""]
        srv = self._server(tmp_path, monkeypatch, resolved, local_ip="10.0.0.1", station_ip="10.0.0.1")
        srv._local_ip_refresh_ts -= 1000.0

        assert srv.refresh_local_ip() is False

    def test_a_raising_provider_reports_no_repoint(self, tmp_path, monkeypatch) -> None:
        def _boom() -> str:
            raise OSError("no interfaces")

        srv = _make_quiet_server(tmp_path, monkeypatch, local_ip="10.0.0.1", local_ip_provider=_boom)
        srv._local_ip_refresh_ts -= 1000.0

        assert srv.refresh_local_ip() is False

    def test_a_server_with_no_provider_reports_no_repoint(self, tmp_path, monkeypatch) -> None:
        srv = _make_quiet_server(tmp_path, monkeypatch, local_ip="10.0.0.1")
        srv._local_ip_refresh_ts -= 1000.0

        assert srv.refresh_local_ip() is False


def test_the_beacons_come_back_when_the_interface_returns(tmp_path, monkeypatch) -> None:
    """Recovery needs no restart - the observer's next poll repins both."""
    monkeypatch.setattr(
        "openfollow.web.server.get_local_ipv4_addresses",
        lambda: {"10.0.0.1", "10.0.0.2"},
    )
    resolved: list[str | None] = [None]
    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        local_ip="10.0.0.1",
        station_ip=None,
        local_ip_provider=lambda: resolved[0],
    )
    assert srv._beacon_sender._iface_ip is None

    resolved[0] = "10.0.0.2"
    srv._local_ip_refresh_ts -= 1000.0
    srv.refresh_local_ip()

    assert srv._beacon_sender._iface_ip == "10.0.0.2"
    assert srv._beacon_receiver._iface_ip == "10.0.0.2"


def test_the_beacons_come_back_at_the_very_same_address(tmp_path, monkeypatch) -> None:
    """A replug that returns the identical DHCP lease must still repin.

    The displayed address never downgrades, so on recovery the candidate can
    equal the address already on record. Comparing against that alone would
    short-circuit and leave the beacons stopped with nothing to say so.
    """
    monkeypatch.setattr("openfollow.web.server.get_local_ipv4_addresses", lambda: {"10.0.0.1"})
    resolved: list[str | None] = ["10.0.0.1"]
    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        local_ip="10.0.0.1",
        station_ip="10.0.0.1",
        local_ip_provider=lambda: resolved[0],
    )

    resolved[0] = None
    srv._local_ip_refresh_ts -= 1000.0
    srv.refresh_local_ip()
    assert srv._beacon_sender.iface_ip is None

    resolved[0] = "10.0.0.1"  # same lease back
    srv._local_ip_refresh_ts -= 1000.0
    srv.refresh_local_ip()

    assert srv._beacon_sender.iface_ip == "10.0.0.1"
    assert srv._beacon_receiver.iface_ip == "10.0.0.1"


def test_suspend_beacons_stops_both(tmp_path, monkeypatch) -> None:
    """The observer's down edge stops the beacons by decision, not by waiting
    for a send to fail - a socket pinned to a removed address does not
    reliably error.
    """
    monkeypatch.setattr("openfollow.web.server.get_local_ipv4_addresses", lambda: {"10.0.0.1"})
    srv = _make_quiet_server(tmp_path, monkeypatch, local_ip="10.0.0.1", station_ip="10.0.0.1")

    srv.suspend_beacons()

    assert srv._beacon_sender.iface_ip is None
    assert srv._beacon_receiver.iface_ip is None


# ---------------------------------------------------------------------------
# The port the station serves is the port it advertises
# ---------------------------------------------------------------------------


def _advertised_port(srv: ConfigWebServer) -> int:
    packet = discovery_module.BeaconPacket.from_bytes(srv._beacon_sender._packet.to_bytes())
    assert packet is not None
    return packet.web_port


def _start_where_free(srv: ConfigWebServer, monkeypatch, free: set[int]) -> None:
    monkeypatch.setattr(srv, "_can_bind", lambda _host, port: port in free)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    srv.start()


@pytest.mark.parametrize(
    ("free", "served"),
    [({80, 8080}, 80), ({8080}, 8080), ({2010}, 2010)],
    ids=["primary", "first-fallback", "second-fallback"],
)
def test_the_beacon_advertises_the_port_the_station_serves(tmp_path, monkeypatch, free, served) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, port=80)
    _start_where_free(srv, monkeypatch, free)
    assert _advertised_port(srv) == served


def test_the_station_skips_only_its_own_beacon_on_the_fallback_port(tmp_path, monkeypatch) -> None:
    """Its own beacon carries the fallback port; another station on the same
    host serving the configured port is a peer, not this station."""
    monkeypatch.setattr(discovery_module, "get_local_ipv4_addresses", lambda: {"192.0.2.10"})
    srv = _make_quiet_server(tmp_path, monkeypatch, port=80)
    _start_where_free(srv, monkeypatch, {8080})

    srv._beacon_receiver._handle_packet(srv._beacon_sender._packet.to_bytes(), "192.0.2.10")
    other = discovery_module.BeaconPacket(name="Other", web_port=80).to_bytes()
    srv._beacon_receiver._handle_packet(other, "192.0.2.10")

    assert [peer.address for peer in srv.get_peers()] == ["192.0.2.10:80"]


def _fail_bind(monkeypatch) -> None:
    import wsgiref.simple_server as wsgi_mod

    def _taken(*_a, **_kw):
        raise OSError(errno.EADDRINUSE, "Address already in use")

    monkeypatch.setattr(wsgi_mod, "make_server", _taken)


def test_a_primary_that_stops_hands_the_beacon_to_the_fallback(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(discovery_module, "get_local_ipv4_addresses", lambda: {"192.0.2.10"})
    srv = _make_quiet_server(tmp_path, monkeypatch, port=80)
    _start_where_free(srv, monkeypatch, {80, 8080})

    _fail_bind(monkeypatch)
    srv._run(srv._host, 80, "primary")

    assert _advertised_port(srv) == 8080
    srv._beacon_receiver._handle_packet(srv._beacon_sender._packet.to_bytes(), "192.0.2.10")
    assert srv.get_peers() == []


def test_a_primary_that_stops_with_no_fallback_keeps_its_port(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, port=2010)
    _start_where_free(srv, monkeypatch, {2010})

    _fail_bind(monkeypatch)
    srv._run(srv._host, 2010, "primary")

    assert _advertised_port(srv) == 2010


def test_the_station_row_names_the_port_it_serves(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, port=80)
    srv._fallback_http_server = object()
    srv._fallback_port = 8080
    assert srv.get_local_peer_info().web_port == 8080


# ---------------------------------------------------------------------------
# macOS: a port shared with another socket is not the station's
# ---------------------------------------------------------------------------


def _start_on(kernel: SharingKernel, srv: ConfigWebServer, monkeypatch) -> list[tuple[str, int, str]]:
    """Start ``srv`` on ``kernel``; each listener thread binds as it starts."""
    started: list[tuple[str, int, str]] = []

    def _start(thread: threading.Thread) -> None:
        host, port, slot = thread._args  # type: ignore[attr-defined]
        kernel.listen_on(host, port)
        started.append((host, port, slot))

    monkeypatch.setattr(threading.Thread, "start", _start)
    srv.start()
    return started


@pytest.mark.parametrize("holder", ["127.0.0.1", STATION_ADDRESS])
def test_macos_never_serves_a_port_another_socket_holds_on_an_address_of_this_host(
    tmp_path, monkeypatch, caplog, holder: str
) -> None:
    kernel = SharingKernel(held={(holder, 8080)})
    share_ports(monkeypatch, kernel)
    srv = _make_quiet_server(tmp_path, monkeypatch, port=8080, host="0.0.0.0")

    with caplog.at_level("INFO", logger="openfollow.web.server"):
        started = _start_on(kernel, srv, monkeypatch)

    assert [port for _host, port, slot in started if slot != "loopback"] == [2010]
    assert _advertised_port(srv) == 2010
    assert f"Web UI port 8080 is in use on {holder}" in caplog.text


def test_macos_pinned_station_never_serves_a_port_another_socket_holds_on_the_wildcard(tmp_path, monkeypatch) -> None:
    kernel = SharingKernel(held={("", 8080)})
    share_ports(monkeypatch, kernel)
    srv = _make_quiet_server(tmp_path, monkeypatch, port=8080, host=STATION_ADDRESS)

    started = _start_on(kernel, srv, monkeypatch)

    assert (STATION_ADDRESS, 2010, "fallback") in started
    assert all(port != 8080 for _host, port, _slot in started)


def test_macos_falls_back_past_a_fallback_another_socket_holds(tmp_path, monkeypatch) -> None:
    kernel = SharingKernel(held={("127.0.0.1", 80), ("127.0.0.1", 8080)})
    share_ports(monkeypatch, kernel)
    srv = _make_quiet_server(tmp_path, monkeypatch, port=80, host="0.0.0.0")

    started = _start_on(kernel, srv, monkeypatch)

    assert ("0.0.0.0", 2010, "fallback") in started
    assert _advertised_port(srv) == 2010


def test_macos_holds_loopback_beside_the_wildcard(tmp_path, monkeypatch) -> None:
    """Open Web UI opens 127.0.0.1: the station binds it too, so no process
    started later can take it - even though its own wildcard is up first."""
    kernel = SharingKernel()
    share_ports(monkeypatch, kernel)
    srv = _make_quiet_server(tmp_path, monkeypatch, port=8080, host="0.0.0.0")

    started = _start_on(kernel, srv, monkeypatch)

    assert ("0.0.0.0", 8080, "primary") in started
    assert ("127.0.0.1", 8080, "loopback") in started


@pytest.mark.parametrize(
    ("host", "expected"),
    [("0.0.0.0", True), ("", True), ("127.0.0.1", False), ("::1", False), (STATION_ADDRESS, True)],
)
def test_macos_needs_a_loopback_listener_unless_it_serves_loopback(tmp_path, monkeypatch, host, expected) -> None:
    share_ports(monkeypatch, SharingKernel())
    assert _make_quiet_server(tmp_path, monkeypatch, host=host)._needs_loopback_listener() is expected


def test_linux_wildcard_serves_loopback_itself(tmp_path, monkeypatch) -> None:
    kernel = SharingKernel()
    monkeypatch.setattr("openfollow.net_utils.socket.socket", kernel.socket)
    srv = _make_quiet_server(tmp_path, monkeypatch, port=8080, host="0.0.0.0")

    started = _start_on(kernel, srv, monkeypatch)

    assert [slot for _host, _port, slot in started] == ["primary", "fallback"]


def test_the_beacons_pin_to_loopback_when_the_station_is_on_it(tmp_path, monkeypatch) -> None:
    """On a Mac a station on lo0 keeps discovery there: 127.0.0.1 is its address, not "unresolved"."""
    import openfollow.net_utils as net_utils

    monkeypatch.setattr(net_utils, "LOOPBACK_OFFERED", True)
    monkeypatch.setattr("openfollow.web.server.get_local_ipv4_addresses", lambda: {"127.0.0.1", "10.0.0.1"})
    station = {"iface": "lo0"}
    resolved = ["127.0.0.1"]
    srv = _make_quiet_server(
        tmp_path,
        monkeypatch,
        local_ip="127.0.0.1",
        station_ip="127.0.0.1",
        local_ip_provider=lambda: resolved[0],
        station_iface_provider=lambda: station["iface"],
    )
    assert (srv._beacon_sender.iface_ip, srv._beacon_sender.iface) == ("127.0.0.1", "lo0")

    station["iface"], resolved[0] = "en0", "10.0.0.1"
    srv._local_ip_refresh_ts -= 1000.0
    assert srv.refresh_local_ip() is True
    station["iface"], resolved[0] = "lo0", "127.0.0.1"
    srv._local_ip_refresh_ts -= 1000.0
    assert srv.refresh_local_ip() is True
    assert (srv._beacon_sender.iface_ip, srv._beacon_receiver.iface_ip) == ("127.0.0.1", "127.0.0.1")


def test_configwebserver_advertises_its_psn_axes_and_follows_a_change(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, psn_axes="X,Z,-Y")
    assert srv.beacon_sender._packet.psn_axes == "X,Z,-Y"
    assert srv.get_local_peer_info().psn_axes == "X,Z,-Y"

    srv.update_psn_axes("-X,Y,Z")
    assert srv.beacon_sender._packet.psn_axes == "-X,Y,Z"
    assert srv.get_local_peer_info().psn_axes == "-X,Y,Z"


def test_configwebserver_advertises_its_psn_group_and_follows_a_change(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, psn_group="236.10.10.20")
    assert srv.beacon_sender._packet.psn_group == "236.10.10.20"
    assert srv.get_local_peer_info().psn_group == "236.10.10.20"

    srv.update_psn_group("236.10.10.10")
    assert srv.beacon_sender._packet.psn_group == "236.10.10.10"
    assert srv.get_local_peer_info().psn_group == "236.10.10.10"


# ---------------------------------------------------------------------------
# rebind: the listeners move to another address, the beacons stay up
# ---------------------------------------------------------------------------


def _listening_on(monkeypatch, srv: ConfigWebServer, busy: set[str] | None = None) -> list[tuple[str, int, str]]:
    """Fake listeners that block until closed; the hosts they opened on, in order. No port is free on ``busy``."""
    opened: list[tuple[str, int, str]] = []

    class _Http:
        def __init__(self, host: str) -> None:
            self.closed = threading.Event()

        def serve_forever(self) -> None:
            assert self.closed.wait(5.0)

        def shutdown(self) -> None:
            self.closed.set()

        def server_close(self) -> None:
            pass

    def _run(host: str, port: int, slot: str) -> None:
        name = {"primary": "_http_server", "fallback": "_fallback_http_server", "loopback": "_loopback_http_server"}[
            slot
        ]
        http = _Http(host)
        setattr(srv, name, http)
        opened.append((host, port, slot))
        http.serve_forever()
        setattr(srv, name, None)

    monkeypatch.setattr(srv, "_run", _run)
    monkeypatch.setattr(srv, "_can_bind", lambda host, port: port == srv._port and host not in (busy or set()))
    return opened


def _wait_for(condition) -> None:  # noqa: ANN001
    deadline = time.monotonic() + 5.0
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def test_a_rebind_moves_every_listener_and_leaves_the_beacons_running(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, host="10.0.0.5")
    opened = _listening_on(monkeypatch, srv)
    stopped: list[int] = []
    monkeypatch.setattr(srv._beacon_sender, "stop", lambda: stopped.append(1))
    srv.start()
    _wait_for(lambda: len(opened) == 2)

    srv.rebind("10.0.0.9", wait_s=5.0)
    _wait_for(lambda: len(opened) == 4)

    assert {(host, slot) for host, _port, slot in opened[2:]} == {("10.0.0.9", "primary"), ("127.0.0.1", "loopback")}
    assert srv.bind_host == "10.0.0.9"
    assert stopped == []
    srv.rebind("10.0.0.9")
    srv.stop()
    assert len(opened) == 4


def test_a_rebind_to_the_same_address_waits_for_the_one_under_way(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, host="10.0.0.5")
    opened = _listening_on(monkeypatch, srv)
    srv.rebind("10.0.0.5", wait_s=5.0)
    srv.start()
    _wait_for(lambda: srv._http_server is not None)
    srv._listeners_lock.acquire()
    try:
        srv.rebind("10.0.0.9")
        assert ("10.0.0.9", srv._port, "primary") not in opened
    finally:
        srv._listeners_lock.release()
    srv.rebind("10.0.0.9", wait_s=5.0)
    assert ("10.0.0.9", srv._port, "primary") in opened and srv._http_server is not None
    srv.stop()


def test_a_rebind_waits_until_the_new_listener_answers(tmp_path, monkeypatch) -> None:
    import types

    from openfollow.web import server as server_module

    srv = _make_quiet_server(tmp_path, monkeypatch, host="10.0.0.5")
    srv._started = True
    monkeypatch.setattr(srv, "_relisten", lambda: None)
    waited: list[float] = []

    def _opens(seconds: float) -> None:
        waited.append(seconds)
        srv._http_server = object()  # type: ignore[assignment]

    monkeypatch.setattr(server_module, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=_opens))
    srv.rebind("10.0.0.9", wait_s=5.0)
    assert len(waited) == 1 and srv._http_server is not None


def test_a_stop_ends_the_beacons_a_move_under_way_started(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, host="10.0.0.5")
    _listening_on(monkeypatch, srv)
    calls: list[str] = []
    for beacon in (srv._beacon_sender, srv._beacon_receiver):
        monkeypatch.setattr(beacon, "start", lambda: calls.append("start"))
        monkeypatch.setattr(beacon, "stop", lambda: calls.append("stop"))
    srv.start()
    srv._listeners_lock.acquire()
    stopper = threading.Thread(target=srv.stop)
    stopper.start()
    srv._start_listeners()  # the move that holds the lock
    srv._listeners_lock.release()
    stopper.join(10.0)
    assert calls[-2:] == ["stop", "stop"] and calls.count("stop") == 2


def test_a_rebind_with_no_free_port_there_serves_on_every_interface(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, host="10.0.0.5")
    opened = _listening_on(monkeypatch, srv, busy={"10.0.0.9"})
    srv.start()
    srv.rebind("10.0.0.9", wait_s=5.0)
    _wait_for(lambda: opened[-1][0] in ("0.0.0.0", "127.0.0.1") and len(opened) >= 3)
    assert srv.bind_host == "0.0.0.0"
    srv.stop()


def test_a_stopped_server_is_not_brought_back_by_a_rebind(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, host="10.0.0.5")
    opened = _listening_on(monkeypatch, srv)
    srv.rebind("10.0.0.9", wait_s=5.0)
    assert opened == []
    assert srv.bind_host == "10.0.0.9"


def test_a_listener_still_opening_for_the_last_address_leaves_the_next_ones_alone(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch)
    opening, go = threading.Event(), threading.Event()
    closed: list[int] = []

    class _LateHttp:
        def serve_forever(self) -> None:
            raise AssertionError("served after its stop")

        def server_close(self) -> None:
            closed.append(1)

    def _make_server(*_a: object, **_kw: object) -> _LateHttp:
        opening.set()
        assert go.wait(5.0)
        return _LateHttp()

    import wsgiref.simple_server as wsgi_mod

    monkeypatch.setattr(wsgi_mod, "make_server", _make_server)
    late = threading.Thread(target=srv._run, args=("10.0.0.5", 80, "primary"))
    late.start()
    assert opening.wait(5.0)
    srv._stop_event.set()
    # The next generation is up before the last one's worker comes back.
    srv._stop_event = threading.Event()
    srv._http_server = srv._thread = current = object()  # type: ignore[assignment]
    go.set()
    late.join(5.0)
    assert closed == [1]
    assert srv._http_server is current and srv._thread is current


def test_a_listener_closed_for_a_move_does_not_advertise_the_fallback_port(tmp_path, monkeypatch) -> None:
    srv = _make_quiet_server(tmp_path, monkeypatch, host="10.0.0.5")
    opened = _listening_on(monkeypatch, srv)
    monkeypatch.setattr(srv, "_can_bind", lambda _host, _port: True)
    monkeypatch.setattr(srv, "_run", type(srv)._run.__get__(srv))
    ports: list[int] = []
    monkeypatch.setattr(srv, "_advertise_port", ports.append)

    class _Http:
        def __init__(self) -> None:
            self.closed = threading.Event()

        def serve_forever(self) -> None:
            assert self.closed.wait(5.0)

        def shutdown(self) -> None:
            self.closed.set()

        def server_close(self) -> None:
            pass

    import wsgiref.simple_server as wsgi_mod

    monkeypatch.setattr(wsgi_mod, "make_server", lambda *_a, **_kw: _Http())
    srv.start()
    _wait_for(lambda: srv._http_server is not None)
    srv.rebind("10.0.0.9", wait_s=5.0)
    srv.stop()
    assert opened == []
    assert set(ports) == {srv._port}


def test_the_listener_never_asks_the_dns_for_its_own_name(monkeypatch) -> None:
    from openfollow.web.server import _QuietHandler, _ThreadingWSGIServer

    def _asked(*_a: object) -> str:
        raise AssertionError("a name server was asked")

    monkeypatch.setattr(socket, "getfqdn", _asked)
    http = _ThreadingWSGIServer(("127.0.0.1", 0), _QuietHandler)
    try:
        assert http.server_name == "127.0.0.1"
        assert http.base_environ["SERVER_PORT"] == str(http.server_port) != "0"
    finally:
        http.server_close()
