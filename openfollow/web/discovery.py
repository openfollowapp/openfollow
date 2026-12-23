# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""UDP multicast beacon for peer discovery.

``BeaconSender`` / ``BeaconReceiver`` run daemon threads that emit and ingest
JSON ``BeaconPacket`` datagrams on a fixed multicast group; ``BeaconReceiver``
tracks live ``PeerInfo`` entries with self-filtering, a peer-table cap, and
stale-entry pruning. Incoming datagrams are untrusted: ``from_bytes`` validates
``web_port`` range and caps / sanitises string fields.
"""

from __future__ import annotations

import errno
import json
import logging
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any

from openfollow.axes import IDENTITY, AxisMap
from openfollow.net_utils import (
    bind_multicast_send_iface,
    get_local_ipv4_addresses,
    join_multicast_group_on_iface,
    multicast_ipv4,
)
from openfollow.runtime.clock_sync import BROWSER, MAX_SOURCE_AGE_S, NTP, ClockSource, steady_now
from openfollow.runtime.time_sync import is_plausible_epoch
from openfollow.send_health import FailureCause, SendHealth

logger = logging.getLogger(__name__)

BEACON_MCAST_GROUP = "239.255.50.50"
BEACON_PORT = 50505
BEACON_INTERVAL = 2.0  # seconds
PEER_TIMEOUT = 6.0  # seconds (3 missed beacons)
# Hard cap on the peer table. A real LAN fleet is <100 devices; the cap stops
# an attacker-controlled beacon flood (web_port spans [1, 65535], spoofable
# source IPs) from growing the table without bound between read-side prunes.
MAX_PEERS = 256
# How long a station no longer heard stays listed, with when it was last heard.
DEPARTED_KEEP_S = 30 * 60.0

# Errno values from transient interface changes (reconnect on next iteration)
_TRANSIENT_SEND_ERRNOS: frozenset[int] = frozenset(
    {
        errno.EADDRNOTAVAIL,
        errno.ENETUNREACH,
        errno.ENETDOWN,
        errno.EHOSTDOWN,
        errno.EHOSTUNREACH,
    }
)

BEACON_NAME_MAX_LEN = 128  # cap untrusted field length to prevent overflow
BEACON_VERSION_MAX_LEN = 32
BEACON_TIME_STATION_MAX_LEN = 16
# Beacons a station's time is taken from: the least delayed of them is the closest.
_CLOCK_WINDOW = 8


@dataclass
class PeerInfo:
    """Information about a discovered peer."""

    name: str
    ip: str
    web_port: int
    version: str
    last_seen: float  # ``time.monotonic()``: a clock correction must not age every peer at once
    # The PSN axes it sends and reads by, as an ``AxisMap`` code; "" when its beacon named none we read.
    psn_axes: str = IDENTITY.code
    # The multicast group it sends PSN to; "" when its beacon named none we read.
    psn_group: str = ""
    # The direct time source it offers; ``None`` when it has none.
    clock: ClockSource | None = None
    # The clock offsets its last beacons gave, newest last.
    clock_offsets: tuple[float, ...] = ()

    @property
    def address(self) -> str:
        return f"{self.ip}:{self.web_port}"

    @property
    def is_online(self) -> bool:
        return (time.monotonic() - self.last_seen) < PEER_TIMEOUT


@dataclass
class BeaconPacket:
    """Beacon packet structure."""

    type: str = "openfollow"
    name: str = ""
    web_port: int = 80
    version: str = "0.1.0"
    psn_axes: str = IDENTITY.code
    psn_group: str = ""
    # The time as this station's source gives it, "" when it has none, and the seconds since that source's sync.
    time: float = 0.0
    time_source: str = ""
    time_sync_age: float = 0.0
    time_station: str = ""

    def to_bytes(self) -> bytes:
        return json.dumps(asdict(self)).encode("utf-8")

    @classmethod
    def from_bytes(cls, data: bytes) -> BeaconPacket | None:
        """Parse an untrusted UDP datagram into a beacon packet.

        Returns ``None`` on any malformed input. In particular, ``web_port``
        must be an ``int`` in ``[1, 65535]`` (bool is rejected because
        ``bool`` is a subclass of ``int`` in Python); strings are capped
        and non-printable characters are stripped from ``name`` /
        ``version``. A beacon without ``psn_axes`` comes from a station that
        sends the stage axes; one that is not a valid code reads as ``""``, and
        so does a ``psn_group`` that is not an IPv4 multicast address. Time
        fields that are missing or not usable read as no time source.
        """
        try:
            d = json.loads(data.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(d, dict) or d.get("type") != "openfollow":
            return None

        web_port = d.get("web_port", 80)
        if isinstance(web_port, bool) or not isinstance(web_port, int):
            return None
        if not (1 <= web_port <= 65535):
            return None

        name = clean_peer_name(d.get("name", ""))
        version = _sanitize_beacon_text(d.get("version", "0.1.0"), BEACON_VERSION_MAX_LEN)
        axes = AxisMap.from_code(d.get("psn_axes", IDENTITY.code))

        return cls(
            name=name,
            web_port=web_port,
            version=version,
            psn_axes=axes.code if axes is not None else "",
            psn_group=multicast_ipv4(d.get("psn_group", "")),
            **_time_fields(d),
        )


def _offered_clock(packet: BeaconPacket, ip: str) -> ClockSource | None:
    if not packet.time_source:
        return None
    now = steady_now()
    return ClockSource(
        packet.time_source, packet.time - now, now - packet.time_sync_age, packet.time_station, packet.name, ip
    )


def _least_delayed(clock: ClockSource | None, before: PeerInfo | None) -> tuple[ClockSource | None, tuple[float, ...]]:
    """*clock* at the offset of the least delayed recent beacon, and the offsets to keep for the next one.

    A delay on the way (Wi-Fi power save, a busy station) only ever makes the time read late, so the highest is closest.
    """
    if clock is None:
        return None, ()
    known = before.clock if before is not None else None
    same = known is not None and (known.kind, known.station) == (clock.kind, clock.station)
    offsets = (*(before.clock_offsets if before is not None and same else ()), clock.offset)[-_CLOCK_WINDOW:]
    return replace(clock, offset=max(offsets)), offsets


def _time_fields(d: dict[str, object]) -> dict[str, Any]:
    """The beacon's time fields; none at all when one of them is not usable."""
    epoch, source, age = d.get("time"), d.get("time_source"), d.get("time_sync_age")
    if source not in (NTP, BROWSER):
        return {}
    for value in (epoch, age):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return {}
    if not is_plausible_epoch(epoch) or not 0 <= age <= MAX_SOURCE_AGE_S:  # type: ignore[arg-type,operator]
        return {}
    station = _sanitize_beacon_text(d.get("time_station"), BEACON_TIME_STATION_MAX_LEN)
    return {"time": epoch, "time_source": source, "time_sync_age": age, "time_station": station}


def clean_peer_name(value: object) -> str:
    """A station name another station sent, cleaned the way a beacon's is."""
    return _sanitize_beacon_text(value, BEACON_NAME_MAX_LEN)


def _sanitize_beacon_text(value: object, max_len: int) -> str:
    """Coerce ``value`` to a printable, length-capped string.

    Non-string input becomes ``""``. Control characters (anything where
    ``str.isprintable()`` returns False) are dropped so a crafted beacon
    can't inject terminal escapes or newlines into the web UI.
    """
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch for ch in value if ch.isprintable())
    return cleaned[:max_len]


class BeaconSender:
    """Sends periodic beacon packets via UDP multicast."""

    def __init__(
        self,
        name: str,
        web_port: int,
        version: str = "0.1.0",
        iface_ip: str | None = "",
        iface: str = "",
        psn_axes: str = IDENTITY.code,
        psn_group: str = "",
        time_fields: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._packet = BeaconPacket(
            name=name, web_port=web_port, version=version, psn_axes=psn_axes, psn_group=psn_group
        )
        self._iface_ip = iface_ip
        self._iface = iface
        # The time fields, read for each beacon as it goes out.
        self._time_fields = time_fields
        self._stop_event = threading.Event()
        # Set by ``update_iface_ip`` to make the send loop drop and rebuild its
        # socket so beacons egress from the new source interface.
        self._reopen = threading.Event()
        self._thread: threading.Thread | None = None
        # Health metrics for diagnostics bundle.
        # Reads of monotonic floats / int counters are atomic under
        # CPython's GIL so the diagnostics-thread reads don't need
        # the discovery thread's own lock; the values are at-most a
        # tick stale, which is fine for a snapshot.
        self._open_errors = 0
        self._send_health = SendHealth("Discovery")
        self._last_send_ts = 0.0  # monotonic, 0 = never sent successfully
        self._send_count = 0

    @property
    def iface_ip(self) -> str | None:
        """Interface this beacon sends from; ``None`` while it is stopped."""
        return self._iface_ip

    @property
    def iface(self) -> str:
        """Name of the pinned interface; ``""`` when the OS chooses."""
        return self._iface

    def update_name(self, name: str) -> None:
        """Update the beacon name (e.g., after config change)."""
        self._packet.name = name

    def update_web_port(self, port: int) -> None:
        """Advertise the port the web UI serves on."""
        self._packet.web_port = port

    def update_psn_axes(self, code: str) -> None:
        """Advertise the PSN axes this station sends and reads by."""
        self._packet.psn_axes = code

    def update_psn_group(self, group: str) -> None:
        """Advertise the multicast group this station sends PSN to."""
        self._packet.psn_group = group

    def update_iface_ip(self, iface_ip: str | None, iface: str = "") -> None:
        """Repoint the multicast send interface after a host IP change.

        The send loop rebuilds its socket on the next iteration so beacons
        egress from the new source address. A no-op when nothing changed.

        ``None`` means the configured interface currently has no address, which
        stops the beacon until it returns rather than moving it elsewhere.
        """
        if iface_ip == self._iface_ip and iface == self._iface:
            return
        self._iface_ip = iface_ip
        self._iface = iface
        self.reopen()

    def reopen(self) -> None:
        """Force the send socket to rebuild on the next loop iteration.

        For a link that flapped: removing an address drops the egress route,
        and getting the identical address back does not restore it - so an
        unchanged-IP guard alone would leave the beacon sending nowhere.
        """
        self._send_health.reset()
        self._reopen.set()

    def _drain_reopen(self, sock: socket.socket | None) -> socket.socket | None:
        """Drop the socket on a pending repoint so the loop rebuilds it.

        Returns the socket to keep, or None to force a rebuild.
        """
        if not self._reopen.is_set():
            return sock
        self._reopen.clear()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        return None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="BeaconSender")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=BEACON_INTERVAL + 1.0)
            self._thread = None

    def _open_socket(self) -> socket.socket:
        """Create a fresh multicast TX socket bound to the configured interface."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        try:
            bind_multicast_send_iface(sock, self._iface_ip, self._iface)
        except OSError:
            sock.close()
            raise
        return sock

    def _beacon(self) -> bytes:
        if self._time_fields is None:
            return self._packet.to_bytes()
        return replace(self._packet, **self._time_fields()).to_bytes()

    def _run(self) -> None:
        # Recovery state: we rebuild the socket on transient send errors
        # (interface change, VPN toggle). Unknown exceptions are caught
        # here too so the daemon thread can never die silently. Both the
        # initial open and any rebuild go through the same sock-is-None
        # branch so an open failure can never kill the thread.
        sock: socket.socket | None = None
        last_error_log = 0.0
        try:
            while not self._stop_event.is_set():
                sock = self._drain_reopen(sock)
                if sock is None:
                    try:
                        sock = self._open_socket()
                    except Exception as exc:
                        self._send_health.record_skipped(FailureCause.from_exception(exc), BEACON_MCAST_GROUP)
                        self._open_errors += 1
                        now = time.monotonic()
                        if self._open_errors <= 3 or (now - last_error_log) >= 30.0:
                            logger.warning(
                                "BeaconSender: socket open failed (%d consecutive): %s",
                                self._open_errors,
                                exc,
                            )
                            last_error_log = now
                        self._stop_event.wait(BEACON_INTERVAL)
                        continue

                data = self._beacon()
                try:
                    sock.sendto(data, (BEACON_MCAST_GROUP, BEACON_PORT))
                    self._send_health.record_success()
                    self._open_errors = 0
                    self._last_send_ts = time.monotonic()
                    self._send_count += 1
                except OSError as exc:
                    self._send_health.record_failure(exc, BEACON_MCAST_GROUP)
                    if exc.errno in _TRANSIENT_SEND_ERRNOS:
                        # Interface changed – drop the socket; the next loop
                        # iteration will rebuild it via the branch above.
                        try:
                            sock.close()
                        except OSError:
                            pass
                        sock = None
                except Exception:
                    # Defence-in-depth: never let this daemon thread die on
                    # an unexpected error. Log once and continue the loop.
                    logger.exception("BeaconSender: unexpected error in send loop")
                self._stop_event.wait(BEACON_INTERVAL)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    # -- Diagnostics surface ------------------------------------------------
    # All four read-only; the writes come from ``_run`` on the daemon
    # thread. CPython's GIL makes the int / float reads atomic so a
    # stale snapshot (off by at most one tick) is the worst the
    # diagnostics collector ever sees.

    @property
    def is_alive(self) -> bool:
        """``True`` once :meth:`start` has been called and the daemon
        thread is still running. Catches the "service started but the
        sender thread died" case the bundle wants to surface."""
        return self._thread is not None and self._thread.is_alive()

    @property
    def consecutive_errors(self) -> int:
        """Failed opens and sends since beacons last kept going out.

        Zero again only once sends keep succeeding (see ``SendHealth``);
        non-zero in the bundle is the strongest signal that beacons
        aren't going out right now."""
        return self._send_health.status().failed

    @property
    def send_health(self) -> SendHealth:
        return self._send_health

    @property
    def last_send_ts(self) -> float:
        """``time.monotonic()`` at the last successful send, or 0.0
        if no send has succeeded yet. Diagnostics renders ``time.
        monotonic() - last_send_ts`` to give an absolute "last sent
        N seconds ago" reading."""
        return self._last_send_ts

    @property
    def send_count(self) -> int:
        """Cumulative successful sends since process start.
        A frozen counter alongside a thriving thread = silently
        broken multicast (interface up, sock open, no packets)."""
        return self._send_count


_LOCAL_IP_CACHE_TTL = 30.0  # seconds between local-IP refreshes


class BeaconReceiver:
    """Receives beacon packets and tracks discovered peers."""

    def __init__(
        self,
        on_peer_discovered: Callable[[PeerInfo], None] | None = None,
        iface_ip: str | None = "",
        iface: str = "",
    ) -> None:
        self._peers: dict[str, PeerInfo] = {}  # ip:port -> PeerInfo
        self._departed: dict[str, PeerInfo] = {}  # ip:port -> its last beacon, for DEPARTED_KEEP_S
        self._first_seen: dict[str, float] = {}  # ip:port -> its first beacon
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._on_peer_discovered = on_peer_discovered
        self._iface_ip = iface_ip
        self._iface = iface
        # Set by ``update_iface_ip`` to make the receive loop rebuild its
        # socket so multicast membership rejoins on the new interface.
        self._reopen = threading.Event()
        self._local_port: int | None = None  # To filter out self
        self._local_ips: set[str] = set()
        self._local_ips_ts = float("-inf")  # monotonic, of the last refresh
        # Counters for diagnostics bundle.
        # ``packets_received`` includes self-filtered + ignored
        # packets so a "no packets at all" host can still be
        # distinguished from a "packets arriving but all from
        # myself" host. The discriminator matters: the second case
        # means multicast is fine and the operator's discovery bug
        # is in the self-filter / port logic, not the network.
        self._packets_received = 0
        self._last_recv_ts = 0.0
        # Monotonic ts of the last table-full warning; -inf so the FIRST
        # warning always fires. (0.0 would suppress it for ~30 s after boot,
        # since time.monotonic() can start below 30 – exactly when a flood at
        # startup most needs surfacing.)
        self._peer_cap_log_ts = float("-inf")

    @property
    def iface_ip(self) -> str | None:
        """Interface this beacon listens on; ``None`` while it is stopped."""
        return self._iface_ip

    def set_local_port(self, port: int) -> None:
        """Set local web port to filter out self-discovery."""
        self._local_port = port

    def update_iface_ip(self, iface_ip: str | None, iface: str = "") -> None:
        """Rejoin the multicast group on a new interface after a host IP change.

        The receive loop rebuilds its socket on the next iteration so membership
        moves to the new interface. A no-op when nothing changed.
        """
        if iface_ip == self._iface_ip and iface == self._iface:
            return
        self._iface_ip = iface_ip
        self._iface = iface
        # Force the self-filter cache to re-resolve so the new IP is recognised
        # as local immediately; otherwise our own looped-back beacon passes the
        # filter and we self-list as a peer until the next TTL refresh.
        self._local_ips_ts = float("-inf")
        self.reopen()

    def reopen(self) -> None:
        """Force the receive socket to rebuild on the next loop iteration.

        For a link that flapped: the kernel drops the group membership when the
        address is removed, and getting the identical address back does not
        restore it - so an unchanged-IP guard alone would leave the receiver
        joined to nothing while still looking healthy.
        """
        self._reopen.set()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="BeaconReceiver")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)  # socket has 1s timeout
            self._thread = None

    def get_peers(self) -> list[PeerInfo]:
        """Return list of discovered peers, removing stale ones."""
        now = time.monotonic()
        with self._lock:
            self._prune_stale_locked(now)
            return list(self._peers.values())

    def get_peers_and_departed(self) -> tuple[list[PeerInfo], list[PeerInfo]]:
        """The peers heard now, and in one snapshot those no longer heard, most recently heard first."""
        now = time.monotonic()
        with self._lock:
            self._prune_stale_locked(now)
            departed = sorted(self._departed.values(), key=lambda peer: peer.last_seen, reverse=True)
            return list(self._peers.values()), departed

    def _prune_stale_locked(self, now: float) -> None:
        """Move peers not seen within ``PEER_TIMEOUT`` to the departed, and forget departed ones past
        ``DEPARTED_KEEP_S``. Caller holds ``self._lock``."""
        stale = [k for k, v in self._peers.items() if (now - v.last_seen) > PEER_TIMEOUT]
        gone = {k: self._peers.pop(k) for k in stale}
        for k, peer in gone.items():
            self._first_seen.pop(k, None)
            if not self._moved_locked(peer):
                self._departed[k] = peer
        expired = [k for k, v in self._departed.items() if (now - v.last_seen) > DEPARTED_KEEP_S]
        for k in expired:
            del self._departed[k]
        if len(self._departed) > MAX_PEERS:
            newest = sorted(self._departed.items(), key=lambda item: item[1].last_seen, reverse=True)
            self._departed = dict(newest[:MAX_PEERS])

    def _moved_locked(self, peer: PeerInfo) -> bool:
        """Whether a station heard now under *peer*'s name was first heard after *peer*'s last beacon (less
        ``PEER_TIMEOUT``): the same station at a new address. One heard since before is another station."""
        if not peer.name:
            return False
        since = peer.last_seen - PEER_TIMEOUT
        return any(
            other.name == peer.name and self._first_seen.get(key, 0.0) >= since for key, other in self._peers.items()
        )

    def _setup_socket(self) -> socket.socket:
        """Create, bind, and join the multicast group.

        Raises ``OSError`` on an unrecoverable setup failure (bind held by
        another process, malformed ``iface_ip``, no joinable interface) so the
        caller can log + retry instead of letting the daemon thread die.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except AttributeError:
            pass  # SO_REUSEPORT not available on all platforms
        try:
            sock.bind(("", BEACON_PORT))
            join_multicast_group_on_iface(sock, BEACON_MCAST_GROUP, self._iface_ip, self._iface)
            sock.settimeout(1.0)
        except OSError:
            sock.close()
            raise
        return sock

    def _run(self) -> None:
        # Rebuild the socket on setup failure rather than letting the daemon
        # thread die silently: a bind held by another process or a malformed
        # iface_ip would otherwise flip is_alive to False with no recovery.
        consecutive = 0
        last_error_log = 0.0
        while not self._stop_event.is_set():
            try:
                sock = self._setup_socket()
            except OSError as exc:
                consecutive += 1
                now = time.monotonic()
                # Log first 3 failures, then at most every 30s during an outage.
                if consecutive <= 3 or (now - last_error_log) >= 30.0:
                    logger.error(
                        "BeaconReceiver: socket setup failed (%d consecutive): %s; retrying.",
                        consecutive,
                        exc,
                    )
                    last_error_log = now
                self._stop_event.wait(BEACON_INTERVAL)
                continue
            consecutive = 0
            try:
                self._recv_loop(sock)
            finally:
                sock.close()

    def _recv_loop(self, sock: socket.socket) -> None:
        """Receive + dispatch packets until stop, or a repoint is requested.

        Returns on a pending repoint so the caller rebuilds the socket and
        rejoins multicast on the new interface.
        """
        while not self._stop_event.is_set():
            if self._reopen.is_set():
                self._reopen.clear()
                return
            try:
                data, addr = sock.recvfrom(2048)
                self._handle_packet(data, addr[0])
            except TimeoutError:
                continue

    def _handle_packet(self, data: bytes, sender_ip: str) -> None:
        packet = BeaconPacket.from_bytes(data)
        if packet is None:
            return

        # Count every well-formed beacon packet for diagnostics.
        self._packets_received += 1
        self._last_recv_ts = time.monotonic()

        # Check if this is from ourselves
        if self._is_local(sender_ip, packet.web_port):
            return

        key = f"{sender_ip}:{packet.web_port}"
        now = time.monotonic()

        with self._lock:
            is_new = key not in self._peers
            if is_new and len(self._peers) >= MAX_PEERS:
                # At the cap: prune stale entries first, and only refuse the
                # new peer if the table is still full of live ones. Bounds the
                # table under a beacon flood instead of relying solely on the
                # read-side prune in get_peers (which may have no caller).
                self._prune_stale_locked(now)
                if len(self._peers) >= MAX_PEERS:
                    self._note_peer_cap()
                    return
            clock, clock_offsets = _least_delayed(_offered_clock(packet, sender_ip), self._peers.get(key))
            self._peers[key] = PeerInfo(
                name=packet.name,
                ip=sender_ip,
                web_port=packet.web_port,
                version=packet.version,
                last_seen=now,
                psn_axes=packet.psn_axes,
                psn_group=packet.psn_group,
                clock=clock,
                clock_offsets=clock_offsets,
            )
            peer = self._peers[key]
            if is_new:
                self._first_seen[key] = now
            # Heard again, here or newly under its name at another address (it moved): no longer departed.
            # A station already heard that shares the name is a different one and clears nothing.
            for gone_key, gone in list(self._departed.items()):
                if gone_key == key or (is_new and packet.name and gone.name == packet.name):
                    del self._departed[gone_key]

        if is_new and self._on_peer_discovered:
            self._on_peer_discovered(peer)

    def _note_peer_cap(self) -> None:
        """Log the peer-table-full condition, throttled to avoid flood spam."""
        now = time.monotonic()
        if (now - self._peer_cap_log_ts) >= 30.0:
            logger.warning(
                "BeaconReceiver: peer table full at %d entries; dropping new peers "
                "until existing ones age out (possible beacon flood).",
                MAX_PEERS,
            )
            self._peer_cap_log_ts = now

    def _is_local(self, ip: str, port: int) -> bool:
        """Check if this beacon is from ourselves.

        Local IPs are cached for ``_LOCAL_IP_CACHE_TTL`` seconds to avoid
        repeated DNS lookups on every received packet.
        """
        if self._local_port is None:
            return False
        if port != self._local_port:
            return False
        now = time.monotonic()
        if now - self._local_ips_ts > _LOCAL_IP_CACHE_TTL:
            try:
                self._local_ips = get_local_ipv4_addresses()
            except OSError:
                # Don't advance the cache timestamp on a failed lookup: the
                # prior (possibly empty) set would otherwise be trusted for the
                # full TTL, during which this host fails its own self-filter and
                # adds itself to the peer list. Retry on the next packet instead.
                pass
            else:
                self._local_ips_ts = now
            if self._iface_ip:
                self._local_ips.add(self._iface_ip)
        return ip in self._local_ips

    # -- Diagnostics surface ------------------------------------------------

    @property
    def is_alive(self) -> bool:
        """``True`` once :meth:`start` has been called and the
        receive thread is still running."""
        return self._thread is not None and self._thread.is_alive()

    @property
    def packets_received(self) -> int:
        """Cumulative count of well-formed beacon packets seen by the
        socket, including self-filtered ones. The bundle compares
        this to ``len(get_peers())`` to distinguish "no multicast"
        from "multicast works but every packet is from me"."""
        return self._packets_received

    @property
    def last_recv_ts(self) -> float:
        """``time.monotonic()`` of the most recent received beacon
        packet (any source), or 0.0 if none received yet."""
        return self._last_recv_ts
