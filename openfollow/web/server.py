# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Threaded web server for the configuration UI with peer discovery."""

from __future__ import annotations

import io
import logging
import os
import secrets
import socket
import threading
import time
from collections.abc import Callable
from socketserver import TCPServer, ThreadingMixIn
from typing import TYPE_CHECKING, Any
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

if TYPE_CHECKING:
    from openfollow.diagnostics_archive import DiagnosticsArchive
    from openfollow.input.touch_remote import TouchRemote
    from openfollow.logging_setup import RingBufferLogHandler
    from openfollow.network.adapter import ApplyResult
    from openfollow.privilege.readiness import PrivilegeWarning
    from openfollow.runtime.clock_sync import ClockSync
    from openfollow.runtime.diagnostics_export import DiagnosticsExport
    from openfollow.runtime.latency_warning import LatencyWarning
    from openfollow.runtime.removable_media import Media
    from openfollow.surface_lock import SurfaceLock
    from openfollow.web.recording_view import RecordingControl

from bottle import TEMPLATE_PATH, Bottle, HTTPError

import openfollow
from openfollow import net_utils
from openfollow.axes import IDENTITY
from openfollow.net_utils import get_local_ipv4_addresses, get_primary_local_ipv4, offered_loopback
from openfollow.runtime.station_power import NOT_OFFERED, Refusal
from openfollow.services import WebCommandQueue
from openfollow.web.discovery import BeaconReceiver, BeaconSender, PeerInfo
from openfollow.web.pushed_settings import PushedSettings

logger = logging.getLogger(__name__)

# Add templates directory to Bottle's search path.
_WEB_DIR = os.path.dirname(__file__)
TEMPLATE_PATH.insert(0, os.path.join(_WEB_DIR, "templates"))


_REQUEST_MAX_CONCURRENT = 32  # semaphore cap for concurrent request handling
_request_semaphore = threading.BoundedSemaphore(_REQUEST_MAX_CONCURRENT)

# Cumulative 503 count from the concurrency cap. The semaphore is module-level
# (shared across every server instance), so its rejection counter is too. Guarded
# by a lock since ``process_request_thread`` runs on per-request worker threads.
_request_rejections_lock = threading.Lock()
_request_semaphore_rejections = 0

# Unprivileged fallback port chain. The configured ``web_port`` defaults to
# 80, which needs root on Linux; if the operator runs the service
# unprivileged (typical Pi deployment) the primary bind fails. We try each
# fallback in order and use the first that binds, so the UI is reachable on
# a known port even when the primary fails. The fallback that matches the
# configured port (if any) is skipped – no point binding the same port
# twice.
_FALLBACK_PORTS: tuple[int, ...] = (8080, 2010)

# Min seconds between live local-IP re-resolutions; the refresh runs on request
# paths and the resolver enumerates interfaces, so an IP change is picked up
# within this window rather than re-resolving on every request.
_LOCAL_IP_REFRESH_TTL = 5.0

_AUTOSTART_UNREADABLE = "Could not read whether this service starts at boot."
_CAMERA_SETUP_UNAVAILABLE = "Camera setup is not available on this build."
_CAMERA_SETUP_UNREADABLE = "Could not read this station's camera configuration."
_CAMERA_SETUP_FAILED = "The camera setting could not be changed."
_STATION_POWER_FAILED = "The station could not be restarted or shut down."
_AUTOSTART_CHANGE_FAILED = "The setting could not be changed."


def _autostart_unavailable(reason: str) -> dict[str, Any]:
    """Shape a read the toggle can't be offered from."""
    return {"available": False, "enabled": False, "reason": reason}


_REQUEST_BUSY_BODY = b"Server busy; retry"
_REQUEST_BUSY_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"Content-Length: " + str(len(_REQUEST_BUSY_BODY)).encode("ascii") + b"\r\n"
    b"Connection: close\r\n\r\n" + _REQUEST_BUSY_BODY
)


# How long a connection may idle: the request line and headers in total, then
# each read of the body, so a slow upload lives as long as it keeps moving.
_REQUEST_HEAD_TIMEOUT_S = 10.0
_REQUEST_BODY_READ_TIMEOUT_S = 60.0

# Unread request data at close makes the kernel reset the connection and can drop the
# answer, so an unread body is discarded first, within these bounds.
_UNREAD_BODY_MAX_BYTES = 16 * 1024 * 1024
_UNREAD_BODY_TIMEOUT_S = 5.0
_UNREAD_BODY_CHUNK = 64 * 1024

# A busy answer is followed by a discard too, briefly and for a few connections at once;
# past that bound the connection closes at once.
_BUSY_DRAIN_TIMEOUT_S = 2.0
_BUSY_DRAIN_MAX_BYTES = 4 * 1024 * 1024
_BUSY_DRAIN_MAX_CONCURRENT = 8
_busy_drain_semaphore = threading.BoundedSemaphore(_BUSY_DRAIN_MAX_CONCURRENT)


class _RequestStream(socket.SocketIO):
    """The connection's reads, each bounded by a deadline when one is set, else by ``read_timeout``."""

    def __init__(self, connection: socket.socket) -> None:
        super().__init__(connection, "rb")
        self._connection = connection
        self.deadline: float | None = None
        self.read_timeout: float | None = None

    def readinto(self, buffer: Any) -> int | None:
        timeout = self.read_timeout
        if self.deadline is not None:
            timeout = max(self.deadline - time.monotonic(), 1e-3)
        self._connection.settimeout(timeout)
        try:
            return super().readinto(buffer)
        except TimeoutError:
            if self.deadline is not None:
                raise
            # A body that stops arriving: Bottle answers this rather than a 500 with a traceback.
            logger.info("Config web UI gave up on a request body that stopped arriving.")
            raise HTTPError(408, "Request body timed out") from None
        finally:
            # Writes stay unbounded: a socket timeout would cap a whole sendall.
            self._connection.settimeout(None)

    def discard(self, read: Callable[[int], bytes | None], left: int, timeout: float) -> None:
        """Half-close, then drop up to ``left`` bytes from ``read`` until the client closes or ``timeout`` passes."""
        self.deadline = time.monotonic() + timeout
        try:
            self._connection.shutdown(socket.SHUT_WR)
            while left > 0:
                data = read(min(left, _UNREAD_BODY_CHUNK))
                if not data:
                    return
                left -= len(data)
        except OSError:
            pass


class _CountingReader:
    """The request stream, counting the bytes wsgiref and Bottle read through it."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self.count = 0

    def read(self, size: int | None = -1) -> bytes:
        data: bytes = self._stream.read(size)
        self.count += len(data)
        return data

    def read1(self, size: int = -1) -> bytes:
        data: bytes = self._stream.read1(size)
        self.count += len(data)
        return data

    def readline(self, size: int | None = -1) -> bytes:
        data: bytes = self._stream.readline(size)
        self.count += len(data)
        return data

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class _QuietHandler(WSGIRequestHandler):
    def log_request(self, *args: object, **kwargs: object) -> None:
        pass

    def setup(self) -> None:
        super().setup()
        self.rfile.close()
        self._stream = _RequestStream(self.connection)
        self._stream.deadline = time.monotonic() + _REQUEST_HEAD_TIMEOUT_S
        self._counted = _CountingReader(io.BufferedReader(self._stream))
        self.rfile = self._counted  # type: ignore[assignment]
        self._body_start: int | None = None

    def get_environ(self) -> dict[str, Any]:
        env = super().get_environ()
        # The station address this connection arrived on: one the browser can reach.
        env["SERVER_ADDR"] = str(self.connection.getsockname()[0])
        return env

    def parse_request(self) -> bool:
        parsed = super().parse_request()
        if parsed:
            self._body_start = self._counted.count
            self._stream.deadline = None
            self._stream.read_timeout = _REQUEST_BODY_READ_TIMEOUT_S
        return parsed

    def handle(self) -> None:
        try:
            super().handle()
        except TimeoutError:
            logger.debug(
                "Config web UI closed a connection from %s that sent no request in time.", self.client_address[0]
            )
            return
        self._discard_unread_body()

    def _discard_unread_body(self) -> None:
        """Read what is left of the request body once the answer is sent."""
        if self._body_start is None:
            return
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            # Its end is not known without decoding it: read until the client closes.
            left = _UNREAD_BODY_MAX_BYTES
        else:
            try:
                declared = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return
            left = declared - (self._counted.count - self._body_start)
            if left <= 0 or left > _UNREAD_BODY_MAX_BYTES:
                return
        self._stream.discard(self._counted.read1, left, _UNREAD_BODY_TIMEOUT_S)


def _discard_busy_request(request: socket.socket) -> None:
    """Let the busy answer arrive: discard what the client still sends, unless every drain place is taken."""
    drains = _busy_drain_semaphore
    if not drains.acquire(blocking=False):
        return
    try:
        stream = _RequestStream(request)
        try:
            stream.discard(stream.read, _BUSY_DRAIN_MAX_BYTES, _BUSY_DRAIN_TIMEOUT_S)
        finally:
            stream.close()
    finally:
        drains.release()


# Refusals at the handler cap log a streak's start, then at most one reminder per interval;
# a streak ends once a request is accepted after an interval without refusals.
_BUSY_LOG_INTERVAL_S = 60.0


class _BusyLog:
    """The log lines for refusals at the handler cap, so a reload storm stays a few lines."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._logged_at: float | None = None  # None: no streak
        self._refused_at = 0.0
        self._unlogged = 0

    def refused(self, client: str) -> None:
        now = self._clock()
        with self._lock:
            logged_at = self._logged_at
            self._refused_at = now
            if logged_at is not None:
                self._unlogged += 1
                if now - logged_at < _BUSY_LOG_INTERVAL_S:
                    return
            self._logged_at = now
            count, self._unlogged = self._unlogged, 0
        if logged_at is None:
            logger.warning(
                "Config web UI is refusing requests: concurrent handler cap %d reached (first from %s).",
                _REQUEST_MAX_CONCURRENT,
                client,
            )
        else:
            logger.warning(
                "Config web UI refused %d more requests at its concurrent handler cap %d since its last warning.",
                count,
                _REQUEST_MAX_CONCURRENT,
            )

    def accepted(self) -> None:
        now = self._clock()
        with self._lock:
            if self._logged_at is None or now - self._refused_at < _BUSY_LOG_INTERVAL_S:
                return
            self._logged_at = None
            count, self._unlogged = self._unlogged, 0
        logger.info("Config web UI accepts requests again; %d refused since its last warning.", count)


_busy_log = _BusyLog()


class _ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    # Per-request threads don't block the UI during slow handlers
    # (e.g. synchronous peer broadcasts). daemon_threads=True so
    # Python exits cleanly even if a handler is still in flight.
    daemon_threads = True

    def server_bind(self) -> None:
        # The stock one asks the DNS for the address's name between bind and listen, which takes
        # seconds where no name server answers.
        TCPServer.server_bind(self)
        host, self.server_port = self.server_address[:2]
        self.server_name = str(host)
        self.setup_environ()

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        # ThreadingMixIn has already spawned this worker thread. Gate
        # actual request handling on a global bounded semaphore so a
        # flood of concurrent slow requests cannot pile up real work.
        # Rejected threads send a short 503 and end within
        # ``_BUSY_DRAIN_TIMEOUT_S``; the total number of threads doing WSGI
        # work at once is capped at ``_REQUEST_MAX_CONCURRENT``.
        #
        # Capture the semaphore reference once so acquire and release
        # always target the same object – tests monkeypatch the module
        # attribute, and a mid-flight rebind would otherwise split an
        # acquire from its release (over-releasing the new semaphore
        # and under-releasing the old one).
        sem = _request_semaphore
        if not sem.acquire(blocking=False):
            global _request_semaphore_rejections
            with _request_rejections_lock:
                _request_semaphore_rejections += 1
            _busy_log.refused(str(client_address[0]))
            try:
                try:
                    request.sendall(_REQUEST_BUSY_RESPONSE)
                except OSError:
                    pass
                else:
                    _discard_busy_request(request)
            finally:
                try:
                    self.shutdown_request(request)
                except Exception:
                    pass
            return
        try:
            _busy_log.accepted()
            super().process_request_thread(request, client_address)
        finally:
            sem.release()


def _copy_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy the list, each row, *and* any list a row holds.

    Copying only the list leaves every caller holding the cached dicts, so a
    template helper decorating a row corrupts what a later render reads. Rows
    carry a ``dns`` list, which a per-row ``dict()`` would still share with the
    cache - one in-place edit anywhere downstream would rewrite what every
    render served from it reads.
    """
    return [{k: list(v) if isinstance(v, list) else v for k, v in row.items()} for row in rows]


class ConfigWebServer:
    """Threaded web server for configuration UI with peer discovery."""

    def __init__(
        self,
        config_path: str,
        host: str = "0.0.0.0",
        port: int = 80,
        system_name: str = "OpenFollow",
        psn_axes: str = IDENTITY.code,
        psn_group: str = "",
        command_queue: WebCommandQueue | None = None,
        local_ip: str = "",
        # Fail-closed station address for the beacons: an address pins them,
        # "" leaves the interface to the OS, and None means the configured
        # interface has no address, which stops them until it returns.
        station_ip: str | None = "",
        local_ip_provider: Callable[[], str | None] | None = None,
        # The station interface's name, which the beacons select by index.
        station_iface_provider: Callable[[], str] | None = None,
        runtime_stats_provider: Callable[[], dict[str, Any]] | None = None,
        crash_restarts_provider: Callable[[], int] | None = None,
        online_sync_status_provider: (Callable[[], dict[str, Any]] | None) = None,
        # Takes the browsers' clock reports and gives the beacon its time fields.
        clock_sync: ClockSync | None = None,
        preview_snapshot_provider: Callable[[], bytes | None] | None = None,
        zone_state_provider: Callable[[], list[tuple[int, bool, int]]] | None = None,
        zone_diagnostics_provider: (Callable[[int], dict[str, Any] | None] | None) = None,
        zone_test_send: (Callable[[int, str], dict[str, Any]] | None) = None,
        marker_positions_provider: Callable[[], list[tuple[int, float, float]]] | None = None,
        marker_position_provider: Callable[[int], tuple[float, float, float] | None] | None = None,
        path_state_provider: Callable[[], dict[str, Any]] | None = None,
        path_recorder: Callable[[str | None], bool] | None = None,
        path_renamer: Callable[[str, str], None] | None = None,
        # The touch remote's sessions and holds; the routes answer 403 without it.
        touch_remote: TouchRemote | None = None,
        # Starts, stops and lists recordings; the routes answer 403 without it.
        recording: RecordingControl | None = None,
        # This station's Surface Lock; the routes answer 503 without it.
        surface_lock: SurfaceLock | None = None,
        # Live per-marker move speeds (R/T + gamepad bumpers). Device-local and
        # runtime-authoritative; the section-save path overlays them onto the fresh
        # disk load so a save can't clobber a speed the operator just ramped.
        marker_move_speeds_provider: Callable[[], dict[int, float]] | None = None,
        # ``(update_github_repo, update_include_prereleases)`` as the station started with them.
        update_source_provider: Callable[[], tuple[str, bool]] | None = None,
        full_snapshot_provider: Callable[[], bytes | None] | None = None,
        oriented_snapshot_provider: Callable[[], tuple[bytes | None, str]] | None = None,
        mouse3d_button_provider: Callable[[], int | None] | None = None,
        osc_binding_status_provider: Callable[[str], dict[str, Any] | None] | None = None,
        osc_binding_preview_provider: Callable[[str], dict[str, Any] | None] | None = None,
        osc_binding_test_send: Callable[[str], dict[str, Any]] | None = None,
        osc_binding_conflicts_provider: (Callable[[str, str, str], list[str]] | None) = None,
        osc_manager_attached_provider: Callable[[], bool] | None = None,
        # MIDI Learn broker callables. The arm/poll split keeps each HTTP
        # call short (the broker's poll never blocks, unlike
        # ``MidiSubsystem.arm_capture``). Both default to ``None`` so the
        # existing test fleet that spins up a stand-alone web server
        # doesn't have to provide a substrate.
        midi_capture_arm: Callable[[str], None] | None = None,
        midi_capture_poll: Callable[[str], dict[str, Any]] | None = None,
        # MIDI page providers; return plain dict/list shapes for route layer.
        midi_discovered_devices_provider: (Callable[[], list[dict[str, Any]]] | None) = None,
        midi_fader_values_provider: (Callable[[], list[dict[str, Any]]] | None) = None,
        # Per-controlled-marker fader snapshot for the MIDI page's
        # read-only "Marker Faders" live viz (one entry per controlled
        # marker: id, name, 0..1 value).
        marker_fader_values_provider: (Callable[[], list[dict[str, Any]]] | None) = None,
        # Diagnostics-bundle log fallback for non-systemd hosts; optional for tests.
        log_ring: RingBufferLogHandler | None = None,
        # Read-only host-network snapshot for Overview; optional for tests.
        network_state_provider: Callable[[], dict[str, Any] | None] | None = None,
        station_fqdn_problems_provider: Callable[[], tuple[str, ...]] | None = None,
        # Web write path: config snapshot + apply/renew handlers; optional for tests.
        network_config_provider: (Callable[[str | None], dict[str, Any] | None] | None) = None,
        # Every interface at once, for the Network Settings list. Costs one
        # backend call per interface, so the result is TTL-cached here.
        network_interfaces_provider: (Callable[[], list[dict[str, Any]]] | None) = None,
        # Each interface's address source for the diagnostics bundle; raises on a backend failure.
        network_address_sources_provider: (Callable[[], list[dict[str, Any]] | None] | None) = None,
        network_apply_handler: Callable[[str, Any], ApplyResult] | None = None,
        network_renew_handler: Callable[[str], ApplyResult] | None = None,
        network_vlan_provider: Callable[[], dict[str, Any]] | None = None,
        network_vlan_create_handler: Callable[[str, int], ApplyResult] | None = None,
        network_vlan_delete_handler: Callable[[str], ApplyResult] | None = None,
        # Interfaces that are not present but have saved settings, and deleting those settings.
        network_saved_provider: Callable[[], list[dict[str, Any]]] | None = None,
        network_forget_handler: Callable[[str], ApplyResult] | None = None,
        # Scan: drop the network reading the sections share, so the next read asks the backend.
        network_rescan_handler: Callable[[], None] | None = None,
        # Privilege capability snapshot for the diagnostics bundle; optional for tests.
        privilege_states_provider: Callable[[], dict[str, str]] | None = None,
        # The page banner for privileged actions that can't run; optional for tests.
        privilege_warning_provider: Callable[[], PrivilegeWarning | None] | None = None,
        # Boot-autostart switch: host state on read, broker-elevated write.
        autostart_state_provider: (Callable[[str], dict[str, Any]] | None) = None,
        autostart_apply_handler: (Callable[[str, bool], dict[str, Any]] | None) = None,
        # Pi camera setup: config.txt read as the service, changed through the broker.
        camera_setup_state_provider: Callable[[], dict[str, Any]] | None = None,
        camera_setup_apply_handler: Callable[[str], dict[str, Any]] | None = None,
        camera_setup_restart_handler: Callable[[], dict[str, Any]] | None = None,
        station_power_provider: Callable[[], frozenset[str]] | None = None,
        station_power_handler: Callable[[str], Refusal | None] | None = None,
        # Shared marker catalog (id/name/color) + multicast sync.
        # The inline catalog UI in the Markers & Zones tab (rendered
        # via the ``/api/markers/catalog`` poll) and the ``/api/markers/*``
        # endpoints both read the catalog from these providers – they're
        # called lazily (lambda) so the catalog can be created after
        # the server. The standalone ``/markers`` page was retired in
        # favour of the inline UI.
        marker_catalog_provider: Callable[[], Any] | None = None,
        marker_catalog_sync_provider: Callable[[], Any] | None = None,
        # Renames saved on this station, handed to the running outputs.
        marker_rename_handler: Callable[[list[int]], None] | None = None,
        # Live per-controller SDL snapshot for the diagnostics bundle's
        # gamepad section (backend / GUID / calibration-match). Optional so
        # the server still constructs in tests that don't wire input.
        gamepad_runtime_provider: Callable[[], list[dict[str, Any]]] | None = None,
        # Diagnostics I/O providers: recent OSC/MIDI events + USB-visibility cross-reference.
        recent_osc_sends_provider: (Callable[[], list[dict[str, Any]]] | None) = None,
        osc_listener_status_provider: (Callable[[], dict[str, Any]] | None) = None,
        network_planes_provider: (Callable[[], list[dict[str, Any]]] | None) = None,
        recent_midi_events_provider: (Callable[[], list[dict[str, Any]]] | None) = None,
        midi_port_names_provider: Callable[[], list[str]] | None = None,
        camera_names_provider: Callable[[], list[str]] | None = None,
        # Startup PSN-source advisory when pinned iface unavailable; optional for tests.
        psn_source_advisory_provider: (Callable[[], dict[str, str]] | None) = None,
        # Removable drives and the one-at-a-time bundle export to them; None where unwired.
        media_list_provider: Callable[[], list[Media]] | None = None,
        # The same listing for diagnostics, raising where the picker's lists nothing.
        media_scan_provider: Callable[[], list[Media]] | None = None,
        diagnostics_export: DiagnosticsExport | None = None,
        # The logs, settings and bundles kept across restarts; None where unwired.
        diagnostics_archive: DiagnosticsArchive | None = None,
        web_bind_advisory_provider: (Callable[[], dict[str, str]] | None) = None,
    ) -> None:
        self._config_path = os.path.abspath(config_path)
        self._host = host
        self._port = port
        self._system_name = system_name
        self._psn_axes = psn_axes
        self._psn_group = psn_group
        if local_ip and local_ip in get_local_ipv4_addresses():
            self._local_ip = local_ip
        else:
            if local_ip:
                logger.warning("Configured source IP %s is not a local interface, using auto-detected IP.", local_ip)
            self._local_ip = get_primary_local_ipv4(default="127.0.0.1")
        # Live re-resolver so a runtime IP change (static → DHCP, new lease)
        # is picked up without a restart. The lock guards the cached
        # ``_local_ip`` + beacon-interface repoint against concurrent overview
        # requests; the throttle timestamp keeps request-path refreshes cheap.
        self._local_ip_provider = local_ip_provider
        self._station_iface_provider = station_iface_provider
        self._local_ip_lock = threading.Lock()
        self._local_ip_refresh_ts = 0.0  # monotonic; throttles _refresh_local_ip
        # Whether the pinned station interface currently has no address. The
        # displayed IP deliberately keeps its last known good value, so this is
        # what lets a surface say the address no longer reaches the station
        # rather than showing a number whose meaning changed silently.
        self._station_interface_down = False
        self._command_queue = command_queue or WebCommandQueue()
        # Tells a browser waiting out a restart this process from the one it asked to restart.
        self.instance_id = secrets.token_hex(8)
        self.pushed_settings = PushedSettings()
        self._runtime_stats_provider = runtime_stats_provider
        self.crash_restarts_provider = crash_restarts_provider
        self.online_sync_status_provider = online_sync_status_provider
        self.clock_sync = clock_sync
        self._preview_snapshot_provider = preview_snapshot_provider
        self._zone_state_provider = zone_state_provider
        self._zone_diagnostics_provider = zone_diagnostics_provider
        self._zone_test_send = zone_test_send
        self._marker_positions_provider = marker_positions_provider
        self._marker_position_provider = marker_position_provider
        self._path_state_provider = path_state_provider
        self._path_recorder = path_recorder
        self._path_renamer = path_renamer
        self.touch_remote = touch_remote
        self.recording = recording
        self.surface_lock = surface_lock
        self._marker_move_speeds_provider = marker_move_speeds_provider
        self._update_source_provider = update_source_provider
        self._full_snapshot_provider = full_snapshot_provider
        self._oriented_snapshot_provider = oriented_snapshot_provider
        self._mouse3d_button_provider = mouse3d_button_provider
        self._osc_binding_status_provider = osc_binding_status_provider
        self._osc_binding_preview_provider = osc_binding_preview_provider
        self._osc_binding_test_send = osc_binding_test_send
        self._osc_binding_conflicts_provider = osc_binding_conflicts_provider
        self._osc_manager_attached_provider = osc_manager_attached_provider
        self._midi_capture_arm = midi_capture_arm
        self._midi_capture_poll = midi_capture_poll
        self._midi_discovered_devices_provider = midi_discovered_devices_provider
        self._midi_fader_values_provider = midi_fader_values_provider
        self._marker_fader_values_provider = marker_fader_values_provider
        # log_ring used by diagnostics when journalctl unavailable.
        self._log_ring = log_ring
        self._network_state_provider = network_state_provider
        self._station_fqdn_problems_provider = station_fqdn_problems_provider
        self._network_config_provider = network_config_provider
        self._network_interfaces_provider = network_interfaces_provider
        self._network_address_sources_provider = network_address_sources_provider
        # The last interface list read, served when a read fails.
        self._network_ifaces_cache: list[dict[str, Any]] = []
        self._network_ifaces_lock = threading.Lock()
        self._network_apply_handler = network_apply_handler
        self._network_renew_handler = network_renew_handler
        self._network_vlan_provider = network_vlan_provider
        self._network_vlan_create_handler = network_vlan_create_handler
        self._network_vlan_delete_handler = network_vlan_delete_handler
        self._network_saved_provider = network_saved_provider
        self._network_forget_handler = network_forget_handler
        self._network_rescan_handler = network_rescan_handler
        self._psn_source_advisory_provider = psn_source_advisory_provider
        self._web_bind_advisory_provider = web_bind_advisory_provider
        self._privilege_states_provider = privilege_states_provider
        self._privilege_warning_provider = privilege_warning_provider
        self._autostart_state_provider = autostart_state_provider
        self._autostart_apply_handler = autostart_apply_handler
        self._camera_setup_state_provider = camera_setup_state_provider
        self._camera_setup_apply_handler = camera_setup_apply_handler
        self._camera_setup_restart_handler = camera_setup_restart_handler
        self._station_power_provider = station_power_provider
        self._station_power_handler = station_power_handler
        self._marker_catalog_provider = marker_catalog_provider
        self._marker_catalog_sync_provider = marker_catalog_sync_provider
        self._marker_rename_handler = marker_rename_handler
        # Public so ``_build_diagnostics_providers`` can pass it straight
        # through; ``None`` when unwired keeps the bundle's "not wired" vs
        # "no controllers connected" distinction meaningful.
        self.gamepad_runtime_provider = gamepad_runtime_provider
        # Public so diagnostics builders pass directly to DiagnosticsProviders.
        self.recent_osc_sends_provider = recent_osc_sends_provider
        self.osc_listener_status_provider = osc_listener_status_provider
        self.network_planes_provider = network_planes_provider
        self.recent_midi_events_provider = recent_midi_events_provider
        self.midi_port_names_provider = midi_port_names_provider
        self.camera_names_provider = camera_names_provider
        self.media_list_provider = media_list_provider
        self.media_scan_provider = media_scan_provider
        self.diagnostics_export = diagnostics_export
        self.diagnostics_archive = diagnostics_archive
        self._started_at = time.monotonic()
        self._rebinder: threading.Thread | None = None
        self._app = Bottle()
        # Guards the HTTP-server slot assignment in ``_run`` against ``stop()``.
        # Without it, ``stop()`` could run in the window after ``start()`` sets
        # the thread but before ``_run`` populates the slot, miss the freshly
        # bound server, and leave it squatting the port.
        self._lifecycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        # Held while the listeners start or stop, so a rebind never crosses a stop.
        self._listeners_lock = threading.RLock()
        self._started = False
        self._thread: threading.Thread | None = None
        self._http_server: Any = None
        self._fallback_thread: threading.Thread | None = None
        self._fallback_http_server: Any = None
        # ``_fallback_port`` is the port the fallback thread is serving on.
        # Truth for "is the server up?" is the ``_http_server`` /
        # ``_fallback_http_server`` slots, which ``_run`` populates after
        # ``make_server`` succeeds and clears in its finally block – so
        # ``display_port`` automatically tracks bind/crash/restart cycles
        # without a separate flag.
        self._fallback_port: int | None = None
        # Loopback listener: when ``host`` pins a specific (non-loopback) IP,
        # the server ALSO serves 127.0.0.1 so the on-screen embedded browser
        # (which always targets loopback) keeps working. Idle when host is
        # ``0.0.0.0`` / a loopback address (already covers loopback).
        self._loopback_thread: threading.Thread | None = None
        self._loopback_http_server: Any = None

        # Peer discovery
        beacon_iface = self._station_iface()
        # 127.0.0.1 is "could not resolve", unless the station is pinned to an offered loopback.
        beacon_iface_ip = station_ip if station_ip != "127.0.0.1" or offered_loopback(beacon_iface) else ""
        self._beacon_sender = BeaconSender(
            name=system_name,
            web_port=port,
            version=openfollow.__version__,
            iface_ip=beacon_iface_ip,
            iface=beacon_iface,
            psn_axes=psn_axes,
            psn_group=psn_group,
            time_fields=clock_sync.beacon_fields if clock_sync is not None else None,
        )
        self._beacon_receiver = BeaconReceiver(
            on_peer_discovered=self._on_peer_discovered,
            iface_ip=beacon_iface_ip,
            iface=beacon_iface,
        )
        self._beacon_receiver.set_local_port(port)

        # Import routes and bind to this app
        from openfollow.web import routes

        routes.setup_routes(self._app, self)

    @property
    def config_path(self) -> str:
        return self._config_path

    def get_marker_catalog(self) -> Any:
        """Return the shared :class:`MarkerCatalog`, or ``None``."""
        if self._marker_catalog_provider is None:
            return None
        return self._marker_catalog_provider()

    def apply_marker_renames(self, marker_ids: list[int]) -> None:
        """Hand catalog entries saved on this station to the running outputs."""
        if self._marker_rename_handler is not None:
            self._marker_rename_handler(marker_ids)

    def get_marker_catalog_sync(self) -> Any:
        """Return the running :class:`MarkerCatalogSync`, or ``None``."""
        if self._marker_catalog_sync_provider is None:
            return None
        return self._marker_catalog_sync_provider()

    @property
    def local_ip(self) -> str:
        return self._local_ip

    @property
    def station_interface_down(self) -> bool:
        """Whether the pinned station interface currently has no address.

        ``local_ip`` keeps its last known good value through an outage, because
        the web UI is usually still reachable there - it binds every interface -
        and blanking it would take information away from an operator who is
        demonstrably connected. This says the identity behind that address is
        down, so a surface can report the state instead of a stale number.
        """
        return self._station_interface_down

    @property
    def port(self) -> int:
        return self._port

    @property
    def system_name(self) -> str:
        return self._system_name

    @property
    def log_ring(self) -> RingBufferLogHandler | None:
        """In-memory log ring; diagnostics falls back when journalctl unavailable."""
        return self._log_ring

    def update_system_name(self, name: str) -> None:
        """Update beacon name when config changes."""
        self._system_name = name
        self._beacon_sender.update_name(name)

    def update_psn_axes(self, code: str) -> None:
        """Advertise the PSN axes this station sends and reads by."""
        self._psn_axes = code
        self._beacon_sender.update_psn_axes(code)

    def update_psn_group(self, group: str) -> None:
        """Advertise the multicast group this station sends PSN to."""
        self._psn_group = group
        self._beacon_sender.update_psn_group(group)

    def get_peers(self) -> list[PeerInfo]:
        """Get list of discovered peers."""
        return self._beacon_receiver.get_peers()

    def get_peers_and_departed(self) -> tuple[list[PeerInfo], list[PeerInfo]]:
        """The peers heard now and, from the same snapshot, those no longer heard."""
        return self._beacon_receiver.get_peers_and_departed()

    def get_privilege_warning(self) -> PrivilegeWarning | None:
        """The banner for privileged actions that can't run; ``None`` when they can or when unwired."""
        if self._privilege_warning_provider is None:
            return None
        try:
            return self._privilege_warning_provider()
        except Exception:  # noqa: BLE001
            logger.exception("Privilege warning provider raised")
            return None

    def get_privilege_capability_states(self) -> dict[str, str]:
        """Snapshot of every privilege capability's state; empty dict when unwired."""
        if self._privilege_states_provider is None:
            return {}
        try:
            return dict(self._privilege_states_provider())
        except Exception:  # noqa: BLE001
            logger.exception("Privilege states provider raised")
            return {}

    def get_network_state(self) -> dict[str, Any] | None:
        """Read-only host-network snapshot; None when unwired."""
        if self._network_state_provider is None:
            return None
        try:
            return self._network_state_provider()
        except Exception:  # noqa: BLE001
            logger.exception("Network state provider raised")
            return None

    def get_station_fqdn_problems(self) -> tuple[str, ...]:
        """What the last DHCP change for the configured station FQDN could not do."""
        if self._station_fqdn_problems_provider is None:
            return ()
        try:
            return tuple(self._station_fqdn_problems_provider())
        except Exception:  # noqa: BLE001
            logger.exception("Station FQDN problems provider raised")
            return ()

    def get_network_config(self, iface: str | None = None) -> dict[str, Any] | None:
        """Raw editable network-config snapshot; iface=None picks active."""
        if self._network_config_provider is None:
            return None
        try:
            return self._network_config_provider(iface)
        except Exception:  # noqa: BLE001
            logger.exception("Network config provider raised")
            return None

    def get_network_interfaces(self) -> list[dict[str, Any]]:
        """Every interface with address / method / up-state.

        A provider that raises serves the last good list rather than blanking the card.
        """
        if self._network_interfaces_provider is None:
            return []
        try:
            rows = self._network_interfaces_provider()
        except Exception:  # noqa: BLE001
            logger.exception("Network interfaces provider raised")
            with self._network_ifaces_lock:
                return _copy_rows(self._network_ifaces_cache)
        with self._network_ifaces_lock:
            self._network_ifaces_cache = _copy_rows(rows)
        return _copy_rows(rows)

    def rescan_network(self) -> None:
        """Make the next network read ask the backend rather than share the last reading."""
        if self._network_rescan_handler is not None:
            self._network_rescan_handler()

    def read_address_sources(self) -> list[dict[str, Any]] | None:
        """Each interface's address source read now, uncached; a backend failure
        raises, so the diagnostics bundle can report it. ``None``: not reported."""
        if self._network_address_sources_provider is None:
            return None
        return self._network_address_sources_provider()

    def apply_network(self, iface: str, config: Any) -> ApplyResult:
        """Apply IPv4 config to iface; always returns ApplyResult."""
        from openfollow.network.adapter import ApplyResult

        if self._network_apply_handler is None:
            return ApplyResult(ok=False, message="Network writes are not available on this build.")
        try:
            return self._network_apply_handler(iface, config)
        except Exception as exc:  # noqa: BLE001
            logger.exception("network_apply handler raised")
            return ApplyResult(ok=False, message=str(exc))

    def renew_network(self, iface: str) -> ApplyResult:
        """Renew DHCP lease on iface; always returns ApplyResult."""
        from openfollow.network.adapter import ApplyResult

        if self._network_renew_handler is None:
            return ApplyResult(ok=False, message="Network writes are not available on this build.")
        try:
            return self._network_renew_handler(iface)
        except Exception as exc:  # noqa: BLE001
            logger.exception("network_renew handler raised")
            return ApplyResult(ok=False, message=str(exc))

    def get_autostart(self, service_name: str) -> dict[str, Any]:
        """Whether ``service_name`` starts at boot, as systemd reports it now."""
        if self._autostart_state_provider is None:
            return _autostart_unavailable("Autostart cannot be changed on this build.")
        try:
            return dict(self._autostart_state_provider(service_name))
        except Exception:  # noqa: BLE001
            logger.exception("Autostart state provider raised")
            return _autostart_unavailable(_AUTOSTART_UNREADABLE)

    def apply_autostart(self, service_name: str, enabled: bool) -> dict[str, Any]:
        """Enable/disable ``service_name`` at boot; always returns a result dict."""
        unavailable = _autostart_unavailable("Autostart cannot be changed on this build.")
        if self._autostart_apply_handler is None:
            return {"ok": False, "error": unavailable["reason"], **unavailable}
        try:
            return dict(self._autostart_apply_handler(service_name, enabled))
        except Exception:  # noqa: BLE001
            # Written sentence, not ``str(exc)``: this branch is a bug in the
            # handler, and raw Python text (with whatever host detail it
            # carries) is not something an operator can act on. The exception
            # itself is in the log above.
            logger.exception("Autostart apply handler raised")
            return {"ok": False, "error": _AUTOSTART_CHANGE_FAILED, **_autostart_unavailable(_AUTOSTART_UNREADABLE)}

    def get_camera_setup(self) -> dict[str, Any]:
        """The Pi camera the boot configuration names; unavailable when not wired or unreadable."""
        if self._camera_setup_state_provider is None:
            return {"available": False, "reason": _CAMERA_SETUP_UNAVAILABLE}
        try:
            return dict(self._camera_setup_state_provider())
        except Exception:  # noqa: BLE001
            logger.exception("Camera setup state provider raised")
            return {"available": False, "reason": _CAMERA_SETUP_UNREADABLE}

    def apply_camera_setup(self, token: str) -> dict[str, Any]:
        """Name a camera (``sensor,camN`` or ``automatic``); always returns a result dict."""
        if self._camera_setup_apply_handler is None:
            return {"ok": False, "error": _CAMERA_SETUP_UNAVAILABLE, "available": False}
        try:
            return dict(self._camera_setup_apply_handler(token))
        except Exception:  # noqa: BLE001
            logger.exception("Camera setup apply handler raised")
            return {"ok": False, "error": _CAMERA_SETUP_FAILED, **self.get_camera_setup()}

    def restart_for_camera(self) -> dict[str, Any]:
        """Reboot the station so a camera change that waits for a restart applies."""
        if self._camera_setup_restart_handler is None:
            return {"ok": False, "error": _CAMERA_SETUP_UNAVAILABLE}
        try:
            return dict(self._camera_setup_restart_handler())
        except Exception:  # noqa: BLE001
            logger.exception("Camera setup restart handler raised")
            return {"ok": False, "error": _CAMERA_SETUP_FAILED}

    def station_power_offered(self) -> frozenset[str]:
        """The station actions this station can take; none when unwired or unreadable."""
        if self._station_power_provider is None:
            return frozenset()
        try:
            return self._station_power_provider()
        except Exception:  # noqa: BLE001
            logger.exception("Station power provider raised")
            return frozenset()

    def power_station(self, action: str) -> Refusal | None:
        """Restart or shut down the computer; why it did not, or ``None`` once started."""
        if self._station_power_handler is None:
            return NOT_OFFERED
        try:
            return self._station_power_handler(action)
        except Exception:  # noqa: BLE001
            logger.exception("Station power handler raised")
            return Refusal(_STATION_POWER_FAILED, "Details in Logs.")

    def get_network_vlans(self) -> dict[str, Any]:
        """Return ``{"supported": bool, "vlans": [{name, parent, vlan_id}]}``.

        Reported unsupported when unwired or when the provider fails, so the
        card omits the VLAN controls rather than offering a button that cannot
        work.
        """
        empty: dict[str, Any] = {"supported": False, "vlans": []}
        if self._network_vlan_provider is None:
            return empty
        try:
            return self._network_vlan_provider()
        except Exception:  # noqa: BLE001
            logger.exception("Network VLAN provider raised")
            return empty

    def create_network_vlan(self, parent: str, vlan_id: int) -> ApplyResult:
        """Create a VLAN sub-interface on ``parent``; always returns ApplyResult."""
        from openfollow.network.adapter import ApplyResult

        if self._network_vlan_create_handler is None:
            return ApplyResult(ok=False, message="Network writes are not available on this build.")
        try:
            return self._network_vlan_create_handler(parent, vlan_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("network_vlan_create handler raised")
            return ApplyResult(ok=False, message=str(exc))

    def delete_network_vlan(self, name: str) -> ApplyResult:
        """Delete the VLAN sub-interface ``name``; always returns ApplyResult."""
        from openfollow.network.adapter import ApplyResult

        if self._network_vlan_delete_handler is None:
            return ApplyResult(ok=False, message="Network writes are not available on this build.")
        try:
            return self._network_vlan_delete_handler(name)
        except Exception as exc:  # noqa: BLE001
            logger.exception("network_vlan_delete handler raised")
            return ApplyResult(ok=False, message=str(exc))

    def get_network_saved(self) -> list[dict[str, Any]]:
        """Every interface that is not present but has saved settings; empty when unwired or unreadable."""
        if self._network_saved_provider is None:
            return []
        try:
            return self._network_saved_provider()
        except Exception:  # noqa: BLE001
            logger.exception("Network saved-settings provider raised")
            return []

    def forget_network_interface(self, name: str) -> ApplyResult:
        """Delete the saved settings of the absent interface ``name``; always returns ApplyResult."""
        from openfollow.network.adapter import ApplyResult

        if self._network_forget_handler is None:
            return ApplyResult(ok=False, message="Network writes are not available on this build.")
        try:
            return self._network_forget_handler(name)
        except Exception as exc:  # noqa: BLE001
            logger.exception("network_forget handler raised")
            return ApplyResult(ok=False, message=str(exc))

    def get_psn_source_advisory(self) -> dict[str, str]:
        """Startup advisory when pinned PSN source iface unavailable; returns status/banner/resolved_ip."""
        empty = {"status": "", "banner": "", "resolved_ip": ""}
        if self._psn_source_advisory_provider is None:
            return empty
        try:
            return self._psn_source_advisory_provider()
        except Exception:  # noqa: BLE001
            logger.exception("PSN source advisory provider raised")
            return empty

    def get_web_bind_advisory(self) -> dict[str, str]:
        """How the web UI's own interface pin resolved at bind time; returns
        status/banner/resolved_ip. ``status`` is ``"down"`` when the pin was
        unresolvable and the wildcard bind was substituted."""
        empty = {"status": "", "banner": "", "resolved_ip": ""}
        if self._web_bind_advisory_provider is None:
            return empty
        try:
            return self._web_bind_advisory_provider()
        except Exception:  # noqa: BLE001
            logger.exception("web bind advisory provider raised")
            return empty

    def _refresh_local_ip(self) -> bool:
        """Re-resolve this host's primary IP and adopt it if it changed.

        Returns True only when the beacons were actually repointed, so a
        caller that would otherwise force a rebuild afterwards can tell it has
        already happened.

        The IP captured at startup goes stale when the operator switches the
        interface from static to DHCP (or a lease hands back a new address)
        without restarting. Peers already track us by the beacon's UDP source
        address, so this keeps our own self-row and the beacon's send/receive
        interface in step with them. An unresolved (offline / loopback) result
        is ignored so the last known good IP is never downgraded to blank.

        Throttled to ``_LOCAL_IP_REFRESH_TTL``: this runs on request paths
        (overview poll, /api/info, /api/peers) and the provider does interface
        enumeration, so it must not re-resolve on every hit.
        """
        if self._local_ip_provider is None:
            return False
        now = time.monotonic()
        with self._local_ip_lock:
            if now - self._local_ip_refresh_ts < _LOCAL_IP_REFRESH_TTL:
                return False
            self._local_ip_refresh_ts = now
        try:
            candidate = self._local_ip_provider()
        except Exception:  # noqa: BLE001
            logger.exception("local_ip provider raised")
            return False
        # ``None`` is the one state that means *stop*: an interface is pinned
        # and has no address. Blank or loopback only mean "could not resolve",
        # which is no reason to unpin a beacon that is working - unpinned
        # multicast follows the routing table onto an unchosen NIC.
        if candidate is None:
            with self._local_ip_lock:
                self._station_interface_down = True
                self._beacon_sender.update_iface_ip(None)
                self._beacon_receiver.update_iface_ip(None)
            return True
        iface = self._station_iface()
        if not candidate or (candidate.startswith("127.") and not offered_loopback(iface)):
            return False
        with self._local_ip_lock:
            self._station_interface_down = False
            if (
                candidate == self._local_ip
                and self._beacon_sender.iface_ip == candidate
                and self._beacon_sender.iface == iface
            ):
                return False
            self._local_ip = candidate
            # Repoint beacons under the lock so IP + interface stay consistent
            # under concurrent refreshes (update_iface_ip never blocks).
            self._beacon_sender.update_iface_ip(candidate, iface)
            self._beacon_receiver.update_iface_ip(candidate, iface)
        logger.info("Local IP changed to %s; beacon interface repointed.", candidate)
        return True

    def _station_iface(self) -> str:
        return self._station_iface_provider() if self._station_iface_provider is not None else ""

    def refresh_local_ip(self) -> bool:
        """Re-resolve this station's address; True when the beacons repointed.

        Called by the runtime network observer on a timer and by the request
        paths; the internal throttle makes the extra calls free. The return
        value lets the observer's recovery path tell whether the beacons have
        already been rebuilt, so it does not rebuild them a second time.
        """
        return self._refresh_local_ip()

    def suspend_beacons(self) -> None:
        """Stop both beacons because the station interface has no address.

        Called on the observer's down edge so the beacon goes quiet by
        decision rather than by waiting for its next send to fail: a socket
        pinned to a removed address does not reliably error, and the whole
        point is that nothing leaves on an interface nobody chose.

        Also flips the station-down flag. This is the authoritative edge; the
        request-driven refresh is not, so a diagnostics bundle collected
        without a preceding page load would otherwise record the address as if
        it still reached the station.
        """
        with self._local_ip_lock:
            self._station_interface_down = True
            self._beacon_sender.update_iface_ip(None)
            self._beacon_receiver.update_iface_ip(None)

    def reopen_beacons(self) -> None:
        """Rebuild both beacon sockets regardless of whether the IP changed.

        Called on recovery from an interface outage: the kernel drops the
        group membership and the egress route when an address is removed, and
        the same address coming back does not restore either - so the
        unchanged-IP guard in ``update_iface_ip`` is not enough on its own.

        Clears the station-down flag for the same reason ``suspend_beacons``
        sets it: recovery is an observer decision, not something to be
        discovered by the next HTTP request.
        """
        with self._local_ip_lock:
            self._station_interface_down = False
        self._beacon_sender.reopen()
        self._beacon_receiver.reopen()

    def get_local_peer_info(self) -> PeerInfo:
        """Get info about this server as a PeerInfo object."""
        self._refresh_local_ip()
        return PeerInfo(
            name=self._system_name,
            ip=self._local_ip,
            web_port=self.display_port,
            version=openfollow.__version__,
            last_seen=time.monotonic(),
            psn_axes=self._psn_axes,
            psn_group=self._psn_group,
        )

    def is_update_busy(self) -> bool:
        """True while an update is queued or running."""
        return self._command_queue.is_update_busy()

    def is_restart_pending(self) -> bool:
        """True from a restart request until the process goes down."""
        return self._command_queue.is_restart_pending()

    def station_power_action(self) -> str | None:
        """The station restart or shutdown under way, if any."""
        return self._command_queue.power_action()

    def request_restart_unless_updating(self) -> bool:
        """Request a restart unless an update is queued or running; False when refused."""
        return self._command_queue.request_restart_unless_updating()

    def restart_after(self, change: Callable[[], None]) -> bool:
        """Run ``change`` and request a restart unless an update is queued or running; False when refused."""
        return self._command_queue.restart_after(change)

    def request_button_detection(self) -> None:
        """Signal that button detection wizard was requested."""
        self._command_queue.request_button_detection()

    def cancel_button_detection(self) -> None:
        """Signal that the in-progress wizard should be cancelled.
        Drained on the main loop, which calls ``exit_button_detection`` –
        the only thread that may touch the wizard / input state."""
        self._command_queue.request_button_detection_cancel()

    def set_button_detection_active(self, active: bool) -> None:
        """Mark the wizard as running (or done) so the web UI can reflect it."""
        self._command_queue.set_button_detection_active(active)

    def is_button_detection_active(self) -> bool:
        """Return True while the wizard is running on the app display."""
        return self._command_queue.is_button_detection_active()

    def check_restart_requested(self) -> bool:
        """Check and clear restart flag. Called by app main loop."""
        return self._command_queue.consume_restart_requested()

    def request_deb_update(self, service_name: str) -> bool:
        """Queue a web-triggered GitHub-release .deb update command."""
        return self._command_queue.request_deb_update(service_name)

    def request_local_update(self, service_name: str, *, deb_path: str | None = None) -> bool:
        """Queue an offline install of an operator-uploaded .deb."""
        return self._command_queue.request_local_update(service_name, deb_path=deb_path)

    def set_update_status(self, state: str, message: str = "", error: str = "") -> None:
        """Update web-visible status of the update workflow."""
        self._command_queue.set_update_status(state=state, message=message, error=error)

    def get_update_status(self) -> dict[str, str]:
        """Get current web-visible status of the update workflow."""
        return self._command_queue.get_update_status()

    def get_update_available(self) -> str:
        """Newest release the background online-sync found ("" if up to date)."""
        return self._command_queue.get_update_available()

    def request_slot_action(self, action: str, index: int, ref: str) -> None:
        """Queue a Controller Slots action for the main loop."""
        self._command_queue.request_slot_action(action, index, ref)

    def request_slot_marker(self, index: int, ref: str, marker_id: int) -> None:
        """Queue a marker picked for a controller slot, for the main loop."""
        self._command_queue.request_slot_marker(index, ref, marker_id)

    def request_latency(self) -> None:
        """Queue the start of a camera latency run for the main loop."""
        self._command_queue.request_latency()

    @property
    def latency_warning(self) -> LatencyWarning:
        """The Operator Screen's warning card, held up by Measure dialogs showing their warnings."""
        return self._command_queue.latency_warning

    def get_latency_status(self) -> dict[str, Any]:
        """The camera latency run as the main loop last reported it."""
        return self._command_queue.get_latency_status()

    def whats_new_pending(self) -> bool:
        """True when the page should open the updater's What's new step."""
        return self._command_queue.whats_new_pending()

    def dismiss_whats_new(self, version: str) -> None:
        """Record that What's new was shown for ``version``."""
        self._command_queue.dismiss_whats_new(version)

    def pending_privilege_password_request(self) -> dict[str, str] | None:
        """Return the active privilege-password prompt or None."""
        return self._command_queue.pending_privilege_password_request()

    def submit_privilege_password(self, password: str) -> None:
        """Forward an operator-typed device password to the parked privilege worker."""
        self._command_queue.submit_privilege_password(password)

    def cancel_privilege_password(self) -> None:
        """Operator dismissed the privilege-password modal – wake the
        worker so it can surface a clean cancellation error."""
        self._command_queue.cancel_privilege_password()

    def try_claim_detection_install(
        self,
        *,
        action: str,
        extra: str,
        message: str = "",
    ) -> bool:
        """Atomically transition detection-install state idle → running."""
        return self._command_queue.try_claim_detection_install(
            action=action,
            extra=extra,
            message=message,
        )

    def set_detection_install_status(
        self,
        *,
        state: str,
        message: str = "",
        tail: str = "",
        extra: str | None = None,
        action: str | None = None,
    ) -> None:
        """Publish the terminal state of a detection install/uninstall job."""
        self._command_queue.set_detection_install_status(
            state=state,
            message=message,
            tail=tail,
            extra=extra,
            action=action,
        )

    def get_detection_install_status(self) -> dict[str, str]:
        """Get the detection install/uninstall job status."""
        return self._command_queue.get_detection_install_status()

    def get_runtime_stats(self) -> dict[str, Any]:
        """Return latest runtime telemetry snapshot for web routes."""
        if self._runtime_stats_provider is None:
            return {}
        return self._runtime_stats_provider()

    def get_preview_snapshot(self) -> bytes | None:
        """Return latest JPEG preview snapshot, or None."""
        if self._preview_snapshot_provider is None:
            return None
        return self._preview_snapshot_provider()

    def get_zone_states(self) -> list[tuple[int, bool, int]]:
        """Return current zone occupancy as [(zone_index, is_occupied, count), ...]."""
        if self._zone_state_provider is None:
            return []
        return self._zone_state_provider()

    # Per-zone Diagnostics tab; optional providers fall back to "manager not running" shape.
    def get_zone_diagnostics(self, index: int) -> dict[str, Any] | None:
        """Return per-zone diagnostics (occupants, last fire) or ``None``
        when no engine is attached or the index is out of range."""
        if self._zone_diagnostics_provider is None:
            return None
        return self._zone_diagnostics_provider(index)

    def trigger_zone_test_send(self, index: int, which: str) -> dict[str, Any]:
        """Force a one-shot send for the zone at ``index`` on the
        ``which`` field (``"first"`` / ``"additional"`` / ``"partial"``
        / ``"final"``). Empty dict signals "test endpoint unavailable"
        so the caller can surface a friendly notice instead of crashing."""
        if self._zone_test_send is None:
            return {}
        return self._zone_test_send(index, which)

    def get_marker_positions(self) -> list[tuple[int, float, float]]:
        """Return current marker XY positions in PSN-absolute world coordinates."""
        if self._marker_positions_provider is None:
            return []
        return self._marker_positions_provider()

    def get_marker_position(self, marker_id: int) -> tuple[float, float, float] | None:
        """Where ``marker_id`` is now, X/Y/Z without a zone's lift; ``None`` when it is not here or offline."""
        if self._marker_position_provider is None:
            return None
        return self._marker_position_provider(marker_id)

    def get_path_state(self) -> dict[str, Any]:
        """Which path records and which markers are locked onto which path."""
        if self._path_state_provider is None:
            return {"recording": None, "locks": {}}
        return self._path_state_provider()

    def record_path(self, name: str | None) -> bool:
        """Start recording into the path called ``name``, or stop with ``None``."""
        return self._path_recorder is not None and self._path_recorder(name)

    def path_renaming(self, old: str, new: str) -> None:
        """Path ``old`` is about to be saved as ``new``: the markers on it and its recording follow."""
        if self._path_renamer is not None:
            self._path_renamer(old, new)

    def get_marker_move_speeds(self) -> dict[int, float]:
        """Return live per-marker move speeds; empty dict when unwired.

        The provider (wired in ``services``) hands back a copy, so a section save
        can overlay these onto its fresh disk load without touching the live dict.
        """
        if self._marker_move_speeds_provider is None:
            return {}
        return self._marker_move_speeds_provider()

    def update_source(self, saved_repo: str, saved_prereleases: bool) -> tuple[str, bool]:
        """The release repo and pre-release opt-in the updater runs with.

        The installer and the online-sync worker read them as the station started, so the
        manual check does too; the saved values stand in only when unwired.
        """
        if self._update_source_provider is None:
            return saved_repo, saved_prereleases
        return self._update_source_provider()

    def get_full_snapshot(self) -> bytes | None:
        """Return a full-resolution JPEG snapshot, or None."""
        if self._full_snapshot_provider is None:
            return None
        return self._full_snapshot_provider()

    def get_oriented_snapshot(self) -> tuple[bytes | None, str | None]:
        """A full-resolution JPEG snapshot and the picture orientation it was taken in, None where unknown."""
        if self._oriented_snapshot_provider is None:
            return self.get_full_snapshot(), None
        return self._oriented_snapshot_provider()

    def latest_mouse3d_button(self) -> int | None:
        """Return the 3D Mouse button index currently held, or None."""
        if self._mouse3d_button_provider is None:
            return None
        return self._mouse3d_button_provider()

    # OSC-binding diagnostics surface; optional providers fall back to "manager not running" shape.
    def is_osc_manager_attached(self) -> bool:
        """Whether the live OSC transmitter manager is up. Lets the diagnostics
        routes tell "row saved but the manager hasn't picked it up yet" apart
        from "no manager attached at all" (boot / restart)."""
        if self._osc_manager_attached_provider is None:
            return False
        return self._osc_manager_attached_provider()

    def get_osc_binding_status(self, row_id: str) -> dict[str, Any] | None:
        """Return per-row diagnostics (pps, last_error, healthy,
        ring_buffer) or ``None`` when no manager is attached or the row
        is unknown."""
        if self._osc_binding_status_provider is None:
            return None
        return self._osc_binding_status_provider(row_id)

    def get_osc_binding_preview(self, row_id: str) -> dict[str, Any] | None:
        """Return a rendered preview (resolved address + args + skip
        reason) for ``row_id`` against current marker state, or
        ``None`` when no manager is attached / the row is unknown."""
        if self._osc_binding_preview_provider is None:
            return None
        return self._osc_binding_preview_provider(row_id)

    def trigger_osc_binding_test(self, row_id: str) -> dict[str, Any]:
        """Force a one-shot send for ``row_id`` and return the result
        dict. Empty dict signals "test endpoint unavailable" so the
        caller can surface a friendly notice instead of crashing."""
        if self._osc_binding_test_send is None:
            return {}
        return self._osc_binding_test_send(row_id)

    # MIDI Learn capture surface for the OSC binding form's Capture
    # button. Both methods return a sentinel ``{"status": "unavailable"}`` /
    # no-op when no broker is wired so the route layer can respond cleanly
    # during boot or in unit tests that didn't spin up a substrate.
    def midi_capture_arm(self, row_id: str = "") -> dict[str, Any]:
        """Arm a fresh MIDI Learn capture. Returns a status dict
        the route layer turns into JSON. ``unavailable`` covers
        the "no MIDI subsystem wired" case (e.g. headless test
        contexts) so the form renders a meaningful banner instead
        of a stack trace.

        ``row_id`` scopes the capture to the calling row so two
        concurrent rows can each get their own ``cancelled`` /
        ``captured`` signal back."""
        if self._midi_capture_arm is None:
            return {"status": "unavailable"}
        self._midi_capture_arm(row_id)
        return {"status": "armed"}

    def midi_capture_poll(self, row_id: str = "") -> dict[str, Any]:
        """Read the broker's current state. Returns the broker's
        ``poll`` shape verbatim, or ``{"status": "unavailable"}``
        when no broker is wired."""
        if self._midi_capture_poll is None:
            return {"status": "unavailable"}
        return self._midi_capture_poll(row_id)

    # MIDI page reads (return empty lists when no substrate wired).
    def midi_discovered_devices(self) -> list[dict[str, Any]]:
        """List of currently-connected MIDI devices. Each entry is
        ``{"identifier": str, "port_name": str, "product": str,
        "serial": str | None, "usb_socket": str, "usb_label": str}``
        – plain dict shapes so the template
        + JSON callers don't have to know the substrate's
        :class:`DiscoveredDevice` dataclass."""
        if self._midi_discovered_devices_provider is None:
            return []
        return self._midi_discovered_devices_provider()

    def midi_fader_values(self) -> list[dict[str, Any]]:
        """Snapshot of the eight virtual faders for the live-poll
        endpoint. Each entry is ``{"index": int, "name": str,
        "value": float, "picked_up": bool, "show_on_display":
        bool}``. Empty list when no substrate is wired (test
        contexts) so the poll endpoint returns ``[]`` rather than
        500."""
        if self._midi_fader_values_provider is None:
            return []
        return self._midi_fader_values_provider()

    def marker_fader_values(self) -> list[dict[str, Any]]:
        """Snapshot of the per-controlled-marker gamepad faders for the
        MIDI page's read-only "Marker Faders" live viz. Each entry is
        ``{"marker_id": int, "name": str, "value": float}`` (one per
        controlled marker). Empty list when no substrate is wired (test
        contexts) so the poll endpoint returns ``[]`` rather than 500."""
        if self._marker_fader_values_provider is None:
            return []
        return self._marker_fader_values_provider()

    def get_osc_binding_conflicts(
        self,
        kind: str,
        identifier: str,
        owner: str,
    ) -> list[str]:
        """Conflict probe for the on-blur validator. ``kind`` is one of
        ``"key"`` / ``"controller_button"`` etc., matching
        :data:`InputBinding.kind`; ``owner`` excludes self-conflicts.
        Empty list when no registry is wired (treat as "no conflicts
        known" for unit-test contexts)."""
        if self._osc_binding_conflicts_provider is None:
            return []
        return self._osc_binding_conflicts_provider(kind, identifier, owner)

    @staticmethod
    def _can_bind(host: str, port: int) -> bool:
        """Return True if an IPv4 TCP socket can bind to host:port and no other socket shares the port there."""
        bind_host = "" if host in {"", "0.0.0.0"} else host
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((bind_host, port))
            except OSError:
                return False
        shared = net_utils.tcp_port_shared(bind_host, port)
        if shared:
            logger.info("Web UI port %d is in use on %s.", port, ", ".join(shared))
        return not shared

    def start(self) -> None:
        """Start web server and beacon threads.

        Tries the configured (primary) port and then walks ``_FALLBACK_PORTS``
        looking for the first that binds. The primary may fail (e.g. port 80
        on an unprivileged Pi); when it does, the fallback takes over.  A
        hard error is logged only when neither primary nor any fallback can
        bind.

        Idempotent: re-entering while either the primary or the fallback
        thread is alive is a no-op. The fallback-only branch must guard on
        ``_fallback_thread`` too, otherwise a primary-failed restart would
        re-probe and log a spurious hard error.
        """
        with self._listeners_lock:
            if self._thread is not None or self._fallback_thread is not None:
                return
            if self._start_listeners():
                self._started = True

    def rebind(self, host: str, *, wait_s: float = 0.0) -> None:
        """Serve on ``host`` from now on, the port and the beacons as they are; every interface if it cannot.

        Runs on its own thread, as closing a listener takes up to half a second; ``wait_s`` waits for it.
        A request being answered finishes on its connection.
        """
        if host != self._host:
            self._host = host
            self._rebinder = threading.Thread(target=self._relisten, daemon=True, name="ConfigWebServerRebind")
            self._rebinder.start()
        # A move already under way to the same address is waited for as well.
        worker = self._rebinder
        if worker is None:
            return
        until = time.monotonic() + wait_s
        worker.join(wait_s)
        # Each listener opens on its own thread.
        while self._started and not (self._http_server or self._fallback_http_server) and time.monotonic() < until:
            time.sleep(0.01)

    def _relisten(self) -> None:
        with self._listeners_lock:
            if not self._started:
                return
            self._stop_listeners()
            if not self._start_listeners() and self._host != net_utils.WEB_BIND_ALL:
                self._host = net_utils.WEB_BIND_ALL
                self._start_listeners()

    def _start_listeners(self) -> bool:
        """Open the listeners on the configured host; False when no port is free there."""

        # Its own signal for every generation: a worker still opening for the last one must see its stop.
        self._stop_event = threading.Event()

        primary_ok = self._can_bind(self._host, self._port)

        # Pick the first fallback port that differs from the primary and
        # binds. Skipping the matching port avoids redundantly trying to
        # bind the same address twice. Reset before the search so a prior
        # ``stop()`` + ``start()`` cycle doesn't leave a stale port.
        self._fallback_port = None
        fallback_port: int | None = None
        for candidate in _FALLBACK_PORTS:
            if candidate == self._port:
                continue
            if self._can_bind(self._host, candidate):
                fallback_port = candidate
                break

        if not primary_ok and fallback_port is None:
            # Mirror the candidate-loop's behaviour: if the operator
            # configured the primary port to one of the fallback entries,
            # that entry was never actually probed – listing it would be
            # misleading.
            tried = [p for p in _FALLBACK_PORTS if p != self._port]
            logger.error(
                "Cannot start config web UI: %s:%d unavailable and no fallback port (%s) is free.",
                self._host,
                self._port,
                ", ".join(str(p) for p in tried),
            )
            return False

        serving = fallback_port if not primary_ok and fallback_port is not None else self._port
        # Probed before any listener binds: on macOS the station's own wildcard would read as sharing 127.0.0.1.
        loopback_ok = self._needs_loopback_listener() and self._can_bind("127.0.0.1", serving)
        self._fallback_port = fallback_port
        self._advertise_port(serving)

        # Start beacon discovery (only once at least one HTTP socket will bind); a no-op while it runs.
        self._beacon_sender.start()
        self._beacon_receiver.start()

        if primary_ok:
            self._thread = threading.Thread(
                target=self._run,
                args=(self._host, self._port, "primary"),
                daemon=True,
                name="ConfigWebServer",
            )
            self._thread.start()
            logger.info(
                "Starting config web UI at http://%s:%d",
                self._local_ip,
                self._port,
            )
        else:
            logger.warning(
                "Primary web UI port %d unavailable; serving on fallback port %d only.",
                self._port,
                fallback_port,
            )

        if fallback_port is not None:
            self._fallback_thread = threading.Thread(
                target=self._run,
                args=(self._host, fallback_port, "fallback"),
                daemon=True,
                name="ConfigWebServerFallback",
            )
            self._fallback_thread.start()
            if primary_ok:
                logger.info(
                    "Config web UI also reachable at http://%s:%d (fallback)",
                    self._local_ip,
                    fallback_port,
                )
            else:
                logger.info(
                    "Config web UI reachable at http://%s:%d",
                    self._local_ip,
                    fallback_port,
                )

        # The on-screen embedded browser always targets 127.0.0.1, so serve it
        # there on the live display port; a loopback-bind failure must not
        # take down the external listener.
        if loopback_ok:
            self._loopback_thread = threading.Thread(
                target=self._run,
                args=("127.0.0.1", serving, "loopback"),
                daemon=True,
                name="ConfigWebServerLoopback",
            )
            self._loopback_thread.start()
            logger.info("Config web UI also reachable at http://127.0.0.1:%d (loopback)", serving)
        return True

    def _needs_loopback_listener(self) -> bool:
        """True when the external listener does not hold 127.0.0.1 itself: a
        specific non-loopback IP, or on macOS the wildcard, beside which
        another process could still bind 127.0.0.1 on the same port."""
        host = self._host
        if not host or host == "0.0.0.0":
            return net_utils.BINDS_SHARE_PORTS
        return not host.startswith("127.") and host != "::1"

    def _advertise_port(self, port: int) -> None:
        """Point the beacon, and its filter for this station's own, at the port served."""
        self._beacon_sender.update_web_port(port)
        self._beacon_receiver.set_local_port(port)

    @property
    def bind_host(self) -> str:
        """Address the external listener was started on.

        Moved only by ``rebind``, which follows the pin the server started
        with, so a configured pin is compared against this to tell whether a
        restart is still pending.
        """
        return self._host

    @property
    def listener(self) -> tuple[str, str]:
        """The external listener's ``host:port`` and whether it is serving there."""
        host = self._host or "0.0.0.0"  # noqa: S104 - a label, not a bind
        if self._http_server is not None:
            return f"{host}:{self._port}", "listening"
        if self._fallback_http_server is not None and self._fallback_port is not None:
            return f"{host}:{self._fallback_port}", f"listening on the fallback port, not {self._port}"
        return f"{host}:{self._port}", "not listening"

    @property
    def display_port(self) -> int:
        """Port that the operator should type in their browser.

        Derived from the live HTTP server slots so the value automatically
        tracks bind success, mid-run crashes, and stop+restart cycles –
        no separate "did the primary bind?" flag to keep in sync.

        - Primary slot live: configured port (the URL the operator set).
        - Primary down, fallback live: the fallback port (what actually
          reaches the UI).
        - Neither live (server never started, or fully stopped): falls
          back to the configured port so the HUD value is never blank.
        """
        if self._http_server is not None:
            return self._port
        if self._fallback_http_server is not None and self._fallback_port is not None:
            return self._fallback_port
        return self._port

    # -- Diagnostics accessors -----------------------------------------------
    # Read-only views into runtime state for the bundle. The collector
    # in ``openfollow.web.diagnostics`` consumes these via
    # ``DiagnosticsProviders`` callables built in the route handler.

    @property
    def beacon_sender(self) -> BeaconSender:
        """The :class:`BeaconSender` instance. Exposed so the bundle's
        sender-health subsection reads straight from the substrate
        rather than via a duplicated dict."""
        return self._beacon_sender

    @property
    def beacon_receiver(self) -> BeaconReceiver:
        """The :class:`BeaconReceiver` instance."""
        return self._beacon_receiver

    @property
    def process_uptime_s(self) -> float:
        """Seconds since this server instance was constructed.
        Tracks the instance, not the process – a restart of the web
        server within the same Python process resets the clock,
        which matches what the operator wants to see when they're
        debugging a hot reload."""
        return time.monotonic() - self._started_at

    @property
    def request_semaphore_rejections(self) -> int:
        """Cumulative count of 503s from the concurrent-handler cap."""
        with _request_rejections_lock:
            return _request_semaphore_rejections

    def _run(self, host: str, port: int, slot: str) -> None:
        """Run the WSGI server on ``host:port`` (called in a thread).

        ``slot`` is one of ``"primary"`` / ``"fallback"`` / ``"loopback"`` and
        selects which ``_http_server`` / thread slot this listener owns.
        """
        from wsgiref.simple_server import make_server

        stop = self._stop_event
        try:
            srv = make_server(
                host,
                port,
                self._app,
                server_class=_ThreadingWSGIServer,
                handler_class=_QuietHandler,
            )
            # Publish the slot under the lifecycle lock so a concurrent
            # ``stop()`` either sees the server here (and shuts it down) or
            # has already set ``stop`` – in which case we shut down
            # before ``serve_forever`` so the listener can't squat the port.
            with self._lifecycle_lock:
                stopping = stop.is_set()
                if stopping:
                    pass  # the slot may be the next generation's by now
                elif slot == "fallback":
                    self._fallback_http_server = srv
                elif slot == "loopback":
                    self._loopback_http_server = srv
                else:
                    self._http_server = srv
            if stopping:
                # ``stop()`` already ran and missed this slot. Don't enter
                # ``serve_forever`` – release the port directly. (Calling
                # ``shutdown()`` here would deadlock: it waits on a
                # ``serve_forever`` loop that never starts.)
                srv.server_close()
                return
            srv.serve_forever()
        except OSError as exc:
            logger.error("Config web UI failed on %s:%d: %s", host, port, exc)
        except Exception:
            logger.exception("Config web UI thread crashed.")
        finally:
            if stop is not self._stop_event:
                pass  # the slots are the next generation's
            elif slot == "fallback":
                # Clear ``_fallback_http_server`` first: ``display_port``
                # reads it as the liveness signal and would otherwise look
                # at a server that's already shutting down.
                self._fallback_http_server = None
                self._fallback_port = None
                self._fallback_thread = None
            elif slot == "loopback":
                self._loopback_http_server = None
                self._loopback_thread = None
            else:
                self._http_server = None
                self._thread = None
                fallback = self._fallback_port
                if fallback is not None and not stop.is_set():
                    self._advertise_port(fallback)

    def stop(self) -> None:
        """Stop the web server and beacons."""
        with self._listeners_lock:
            self._started = False
            # After a move that was under way, which starts them again.
            self._beacon_sender.stop()
            self._beacon_receiver.stop()
            self._stop_listeners()

    def _stop_listeners(self) -> None:
        # Flag the stop and snapshot the slots under the lifecycle lock. This
        # pairs with ``_run``: either a worker has already published its slot
        # (snapshot below shuts it down) or it hasn't yet and will see
        # its stop event and self-close instead of squatting the port.
        with self._lifecycle_lock:
            self._stop_event.set()
            servers = (self._http_server, self._fallback_http_server, self._loopback_http_server)
        for srv in servers:
            if srv is not None:
                srv.shutdown()
                # An answer still in flight holds the server, and would keep the port with it.
                srv.server_close()
        # A worker that ends clears its own slot meanwhile.
        for worker in (self._thread, self._fallback_thread, self._loopback_thread):
            if worker is not None:
                worker.join(timeout=3.0)
        self._thread = self._fallback_thread = self._loopback_thread = None

    def _on_peer_discovered(self, peer: PeerInfo) -> None:
        """Called when a new peer is discovered."""
        logger.info("Discovered peer: %s at %s", peer.name, peer.address)
