# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Unified OSC service – single entry point for all OSC traffic.

Outbound: a shared client cache keyed on ``(host, port, protocol, framing)``.
Inbound: a single UDP listener with a filtered allowlist and a ``pythonosc``
dispatcher that subscribers attach patterns to.
"""

from __future__ import annotations

import errno
import logging
import socket
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from openfollow.configuration import VALID_OSC_FRAMINGS as _VALID_OSC_FRAMINGS_TUPLE
from openfollow.configuration import is_ipv4_literal
from openfollow.net_egress import Egress, pin_socket_egress
from openfollow.net_utils import (
    IPV4_RESOLVER,
    MAX_LOOKUPS_IN_FLIGHT,
    BoundedResolver,
    destination_addresses,
    join_multicast_group_on_iface,
    unpinned_multicast_iface,
)
from openfollow.osc.address_match import reaches
from openfollow.osc.lanes import SendLanes
from openfollow.osc.transport import TcpBackoffError, TcpOscSender
from openfollow.receive_gate import ReceiveGate
from openfollow.send_health import SendHealth

logger = logging.getLogger(__name__)

# Only a handler that hangs can hold this up: shutdown ends the wait itself.
_LISTENER_JOIN_TIMEOUT_S = 1.0

try:
    from pythonosc.dispatcher import Dispatcher
    from pythonosc.osc_message import INFINITUM
    from pythonosc.osc_server import BlockingOSCUDPServer
    from pythonosc.udp_client import SimpleUDPClient

    _PYTHONOSC_AVAILABLE = True
# pragma: no cover – python-osc is a hard pyproject dependency; the
# import-failure arm only fires for installs that strip it out.
except ImportError:  # pragma: no cover
    _PYTHONOSC_AVAILABLE = False


_VALID_PROTOCOLS: frozenset[str] = frozenset({"udp", "tcp"})
# Frozenset wrapper for O(1) membership on the hot ``send`` path; the
# configuration tuple is the canonical form the validation registry iterates.
_VALID_FRAMINGS: frozenset[str] = frozenset(_VALID_OSC_FRAMINGS_TUPLE)
# UDP rows pin to this framing in the cache key so the key shape stays a
# uniform 4-tuple across transports (framing is a TCP-only concern).
_UDP_FRAMING_PIN = "length_prefix"

# How long a target whose client could not be created waits before the next
# attempt, so a name that does not resolve, or a refused pin, is not retried per
# send. The address a pin needs can lag the interface by an observer debounce,
# so that failure is expected to clear on its own.
_CREATE_RETRY_S = 1.0

# How long a stop waits for the posted messages to be sent.
_POST_JOIN_S = 1.0

# One cached client per target and the interface it is pinned to.
_CacheKey = tuple[str, int, str, str, Egress | None]


def _cache_framing(protocol: str, framing: str) -> str:
    """Normalise the framing component of the cache key.

    UDP rows pin to ``_UDP_FRAMING_PIN`` so UDP rows differing only in
    framing share one cached client. TCP rows pass through unchanged.
    Unknown framings fall back to ``"slip"`` to keep the cache key in sync
    with the sender's actual framing.
    """
    if protocol != "tcp":
        return _UDP_FRAMING_PIN
    if framing not in _VALID_FRAMINGS:
        return "slip"
    return framing


# Multicast send TTL – 1 keeps datagrams on the local segment (the show
# network); the deployment would raise it only to route OSC across subnets.
_MULTICAST_TTL = 1


def _udp_dest_class(host: str) -> str:
    """Classify a UDP destination as multicast / broadcast / unicast by IP."""
    try:
        packed = socket.inet_aton(host)
    except OSError:
        return "unicast"  # hostname or non-IPv4 literal
    if 224 <= packed[0] <= 239:
        return "multicast"
    if host == "255.255.255.255" or packed[3] == 255:
        return "broadcast"
    return "unicast"


# Hard cap on the DNS lookup for a hostname target: every message for it
# waits behind it, and so does a stop.
_RESOLVE_TIMEOUT_S = 1.0
# IPv4 only: the client, its multicast options and an interface pin are all IPv4.
# A lookup older than the wait answers the next send at once, so a host that
# never resolves never stalls every 60 Hz send.
_resolver = IPV4_RESOLVER
# TCP connects over either family. No failure is remembered: ``TcpOscSender``
# spaces its own attempts, and a host that comes up is found at the next one.
_tcp_resolver = BoundedResolver(ttl_s=10.0, max_in_flight=MAX_LOOKUPS_IN_FLIGHT, thread_name="osc-tcp-dns")


def _resolve_addresses(host: str, resolver: BoundedResolver) -> tuple[str, ...]:
    """``host``'s addresses within ``_RESOLVE_TIMEOUT_S``, or raise ``OSError``."""
    return destination_addresses(host, resolver, _RESOLVE_TIMEOUT_S, output="OSC")


def _resolve_host(host: str) -> str:
    return _resolve_addresses(host, _resolver)[0]


def _resolve_tcp(host: str) -> tuple[str, ...]:
    return _resolve_addresses(host, _tcp_resolver)


def _make_client(
    host: str,
    port: int,
    protocol: str,
    framing: str,
    egress: Egress | None = None,
    on_lost: Callable[[OSError], None] | None = None,
) -> Any:
    """Construct the cached client for ``protocol``.

    UDP: ``SimpleUDPClient``, socket opened eagerly with the broadcast/multicast
    options the destination needs (else broadcast sends raise ``EACCES`` and
    multicast goes out with implicit options). TCP: ``TcpOscSender`` wired with
    ``framing``, socket opened lazily on first ``send_message``; ``on_lost`` hears
    of a connection that ended with messages still undelivered.

    A hostname target is resolved to an IPv4 literal first via
    ``_resolve_host`` so the per-frame send loop never blocks on an unbounded
    DNS lookup; TCP looks it up, bounded the same way, for every connection.
    """
    if protocol == "tcp":
        return TcpOscSender(host, port, framing, egress=egress, resolve=_resolve_tcp, on_lost=on_lost)
    # pragma: no branch – protocol is validated against ``_VALID_PROTOCOLS``
    # before reaching here, so the only remaining value is ``"udp"``.
    dest = _udp_dest_class(host)
    resolved = _resolve_host(host)
    client = SimpleUDPClient(resolved, port, allow_broadcast=dest == "broadcast")
    if egress is not None:
        try:
            pin_socket_egress(client._sock, egress, multicast=dest == "multicast")
        except OSError:
            client._sock.close()
            raise
    if dest == "multicast":
        sock = client._sock
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, _MULTICAST_TTL)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    return client


def _close_clients_in_background(clients: list[Any]) -> None:
    """Close *clients* off the calling thread: a TCP close joins its reader for up to 1 s."""
    if not clients:
        return

    def _close_all() -> None:
        for client in clients:
            _close_client(client)

    threading.Thread(target=_close_all, daemon=True, name="OscEvict").start()


def _close_client(client: Any) -> None:
    """Close a cached client of either transport. UDP exposes only
    ``_sock``; ``TcpOscSender.close()`` also joins the reader thread."""
    if isinstance(client, TcpOscSender):
        client.close()
        return
    sock = getattr(client, "_sock", None)
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass


# Subscriber callbacks receive ``(address, *args)`` per pythonosc's
# Dispatcher contract; args type unconstrained (handlers discriminate per-pattern).
OscHandler = Callable[..., None]


def _without_impulses(handler: OscHandler) -> OscHandler:
    """*handler*, called without OSC impulses (type tag ``I``) as arguments: they carry no value."""

    def handle(address: str, *args: Any) -> None:
        handler(address, *(arg for arg in args if arg is not INFINITUM))

    return handle


@dataclass
class ClientStats:
    """Per-target outbound stats."""

    total_sent: int = 0
    total_errors: int = 0
    last_error: str = ""


@dataclass
class _ClientEntry:
    """Cached OSC client for a single ``(host, port, protocol, framing)`` target.

    ``framing`` is meaningful for TCP only (``"slip"`` / ``"length_prefix"``);
    UDP entries pin to ``"length_prefix"`` to keep the key shape uniform.
    """

    client: Any
    health: SendHealth
    stats: ClientStats = field(default_factory=ClientStats)


# pragma: no branch – pythonosc is a pyproject-pinned dependency, so the
# False arm of the availability check would only trigger in a stripped
# install (same reasoning as the import guard above).
if _PYTHONOSC_AVAILABLE:  # pragma: no branch

    class _GuardedDispatcher(Dispatcher):
        """Dispatcher whose map mutation and dispatch iteration share one lock.

        ``handlers_for_address`` matches with :func:`reaches`, so it iterates
        ``self._map`` itself, outside the library's own lock. A ``subscribe``
        adding a new pattern (new dict key) during that iteration would raise
        ``RuntimeError: dictionary changed size during iteration``.

        Mutations hold ``_map_lock``; ``handlers_for_address`` snapshots the
        matching handlers under the same lock and yields the snapshot
        afterwards, so the lock is never held across handler invocation.
        """

        def __init__(self) -> None:
            # Strict timing would sleep on the listener thread until a bundle's time tag, holding up every message.
            super().__init__(strict_timing=False)
            self._map_lock = threading.Lock()

        def map(self, address: str, handler: Any, *args: Any, **kwargs: Any) -> Any:
            with self._map_lock:
                return super().map(address, handler, *args, **kwargs)

        def unmap(self, address: str, handler: Any, *args: Any, **kwargs: Any) -> None:
            with self._map_lock:
                super().unmap(address, handler, *args, **kwargs)

        def handlers_for_address(self, address_pattern: str) -> Any:
            with self._map_lock:
                handlers = [h for addr, hs in self._map.items() if reaches(address_pattern, addr) for h in hs]
            return iter(handlers)

    class _FilteredOSCUDPServer(BlockingOSCUDPServer):
        """OSC UDP server with an optional source-IP allowlist.

        ``verify_request`` runs before dispatch; returning False drops the
        packet with no handler invoked. An empty allowlist accepts everything.

        Serves through a :class:`ReceiveGate`, so ``shutdown`` ends the loop at
        once rather than after socketserver's 0.5 s poll, and never blocks.
        """

        def __init__(
            self,
            server_address: tuple[str, int],
            dispatcher: Dispatcher,
            allowed_ips: frozenset[str],
        ) -> None:
            super().__init__(server_address, dispatcher)
            self._allowed_ips = allowed_ips
            try:
                # Read only once the gate reports data, so a read never blocks.
                self.socket.setblocking(False)
                self._gate = ReceiveGate(self.socket)
            except OSError:
                self.server_close()
                raise

        def serve_forever(self, poll_interval: float = 0.5) -> None:
            try:
                while self._gate.wait():
                    self._handle_request_noblock()  # type: ignore[attr-defined]  # socketserver, untyped in typeshed
            finally:
                self._gate.close()

        def shutdown(self) -> None:
            """End ``serve_forever``; the caller joins the serving thread."""
            self._gate.stop()

        def server_close(self) -> None:
            """Close the socket and stop the loop; the serving thread closes its own gate."""
            super().server_close()
            # Absent when the bind or the gate failed: the constructor closes before it returns.
            gate: ReceiveGate | None = getattr(self, "_gate", None)
            if gate is not None:
                gate.stop()

        def discard(self) -> None:
            """Release a listener whose ``serve_forever`` never ran."""
            self.server_close()
            self._gate.close()

        def verify_request(
            self,
            request: Any,
            client_address: tuple[str, int] | str,
        ) -> bool:
            if not self._allowed_ips:
                return True
            # UDP always yields a (host, port) tuple; the supertype allows a
            # ``str`` (unix-socket) address – treat that as not-in-allowlist
            # so verification fails closed.
            if isinstance(client_address, tuple) and client_address[0] in self._allowed_ips:
                return True
            host = client_address[0] if isinstance(client_address, tuple) else client_address
            logger.debug(
                "Dropped OSC packet from %s – not in allowed_sender_ips.",
                host,
            )
            return False


class OscService:
    """Process-wide OSC service. The constructor opens no sockets.

    Send-side: caches one client per ``(host, port, protocol, framing)``
    target. ``send()`` never raises – failures are caught and counted in
    per-target ``ClientStats``; a network failure is also recorded in that
    target's ``SendHealth``, which logs it.

    Receive-side: a single ``BlockingOSCUDPServer`` (when started) hosts one
    ``Dispatcher``. ``subscribe``/``unsubscribe`` mutate the dispatcher
    mapping; mappings survive listener restarts, so callers can subscribe
    before the listener starts and stay subscribed across restarts.
    """

    def __init__(self, *, close_async: Callable[[list[Any]], None] = _close_clients_in_background) -> None:
        self._cache: dict[_CacheKey, _ClientEntry] = {}
        self._cache_lock = threading.Lock()
        # Targets whose client could not be created, and when to try again:
        # each would otherwise be retried and logged per send.
        self._create_retry_at: dict[_CacheKey, float] = {}
        # Per target, not per client: a target whose client cannot be created still fails its sends.
        self._health: dict[_CacheKey, SendHealth] = {}
        self._close_async = close_async

        self._dispatcher: Any = _GuardedDispatcher() if _PYTHONOSC_AVAILABLE else None
        self._subscriptions: dict[str, OscHandler] = {}
        self._listener: Any = None
        self._listener_thread: threading.Thread | None = None
        self._listener_port: int | None = None
        self._listener_allowed_ips: frozenset[str] = frozenset()
        # Optional IPv4 multicast group the listener joins; empty = off.
        # Part of the idempotency key so a group change triggers a rebind.
        self._listener_multicast_group: str = ""
        # Whether the live socket actually joined that group – a failed
        # IP_ADD_MEMBERSHIP is non-fatal, so "requested" can differ from "joined".
        self._listener_multicast_joined: bool = False
        # Interface address the multicast membership is taken on: "" = let the
        # routing table pick, an address = that interface, None = an interface
        # is pinned but currently has no address, so no membership is held.
        self._listener_multicast_iface: str | None = ""
        self._listener_multicast_iface_name = ""
        # The index of the interface an unpinned membership is on, 0 for none or a pinned one.
        self._listener_multicast_index = 0
        self._listener_lock = threading.Lock()

        self._missing_dep_warned = False

        # The sender threads behind ``post``, one set per generation; None while none was needed.
        self._post_lock = threading.Lock()
        self._posted: SendLanes | None = None

    # ------------------------------------------------------------------
    # Outbound
    # ------------------------------------------------------------------

    def post(
        self,
        address: str,
        args: Sequence[Any] = (),
        *,
        host: str,
        port: int,
        protocol: str = "udp",
        framing: str = "slip",
        egress: Egress | None = None,
    ) -> None:
        """:meth:`send` on the endpoint's own thread, in the order posted to it.

        For the frame loop, which must not wait for a name lookup or a TCP
        connect. With more than ``LANE_LIMIT`` waiting, the oldest is dropped.
        """

        def job() -> bool:
            return self.send(address, args, host=host, port=port, protocol=protocol, framing=framing, egress=egress)

        def report(reason: str) -> None:
            logger.warning("OSC message %s to %s:%d dropped: %s", address, host, port, reason)

        with self._post_lock:
            if self._posted is None:
                self._posted = SendLanes("OscPost")
            self._posted.submit((host, port, protocol, framing, egress), job, on_drop=report)

    def _stop_posting(self) -> None:
        """Send what waits, for up to ``_POST_JOIN_S``, and end the sender threads."""
        with self._post_lock:
            posted, self._posted = self._posted, None
        if posted is not None and not posted.stop(_POST_JOIN_S, drain=True):
            logger.warning("OSC messages still waiting to be sent as OpenFollow stops")

    def send(
        self,
        address: str,
        args: Sequence[Any] = (),
        *,
        host: str,
        port: int,
        protocol: str = "udp",
        framing: str = "slip",
        egress: Egress | None = None,
    ) -> bool:
        """Send a single OSC message; True once it reached the socket.

        Empty ``address`` is silently dropped. ``host``/``port`` must be
        valid (non-empty / >0); callers resolve any default fallback first.
        ``framing`` selects the TCP wire framing (ignored for UDP); invalid
        values fall back to ``"slip"`` with a warning. ``egress`` pins the
        send to an interface; a down one sends nothing rather than roam.
        Never raises: anything that stops the message returns False.
        """
        if not address:
            return False
        if egress is not None and egress.down:
            return False
        if not host or port <= 0:
            return False
        if protocol not in _VALID_PROTOCOLS:
            logger.warning(
                "OSC send: unknown protocol %r (expected 'udp' or 'tcp')",
                protocol,
            )
            return False
        # Framing matters only for TCP; restrict the validate-and-warn to
        # ``protocol == "tcp"`` so a UDP row with a stray framing value stays
        # silent (``_get_or_create_client`` normalises the cache key anyway).
        if protocol == "tcp" and framing not in _VALID_FRAMINGS:
            logger.warning(
                "OSC send: unknown TCP framing %r (expected 'slip' or 'length_prefix') – defaulting to 'slip'",
                framing,
            )
            framing = "slip"
        if not _PYTHONOSC_AVAILABLE:
            if not self._missing_dep_warned:
                logger.warning("python-osc not installed – OSC output disabled. Run: pip install python-osc")
                self._missing_dep_warned = True
            return False

        entry = self._get_or_create_client(host, port, protocol, framing, egress)
        if entry is None:
            return False
        # Broad catch upholds the documented "never raises" contract: pythonosc
        # raises BuildError (not OSError/ValueError) on un-encodable args.
        try:
            try:
                entry.client.send_message(address, list(args))
            except OSError as exc:
                if protocol != "udp" or exc.errno != errno.ENODEV:
                    raise
                # The adapter came back under a new interface index; the socket names the old one.
                logger.debug("OSC to udp://%s:%d: %s; sending on a new socket.", host, port, exc)
                self._discard_client((host, int(port), protocol, _cache_framing(protocol, framing), egress), entry)
                fresh = self._get_or_create_client(host, port, protocol, framing, egress)
                if fresh is None:
                    return False
                entry = fresh
                entry.client.send_message(address, list(args))
        except Exception as exc:
            with self._cache_lock:
                entry.stats.total_errors += 1
                entry.stats.last_error = str(exc)
                errors = entry.stats.total_errors
            if isinstance(exc, TcpBackoffError):
                # Nothing was attempted; the refusal that opened the window is on record.
                return False
            if isinstance(exc, OSError):
                entry.health.record_failure(exc, host)
                return False
            # Throttle: log the first few, then every 100th, so a
            # message that never encodes doesn't flood the log.
            if errors <= 5 or errors % 100 == 0:
                logger.warning(
                    "OSC send to %s://%s:%d failed (%d errors): %s",
                    protocol,
                    host,
                    port,
                    errors,
                    exc,
                )
            return False
        with self._cache_lock:
            entry.stats.total_sent += 1
        entry.health.record_success()
        return True

    def _record_lost_connection(self, key: _CacheKey, exc: OSError) -> None:
        """Count messages that had been sent and never arrived. Runs on the connection's reader thread."""
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is None:
                return
            entry.stats.total_errors += 1
            entry.stats.last_error = str(exc)
        entry.health.record_failure(exc, key[0])

    def evict(
        self,
        host: str,
        port: int,
        protocol: str = "udp",
        framing: str = "slip",
        egress: Egress | None = None,
    ) -> None:
        """Close and drop the cached client for a target, if any, and its send record."""
        key = (host, int(port), protocol, _cache_framing(protocol, framing), egress)
        with self._cache_lock:
            entry = self._cache.pop(key, None)
            self._health.pop(key, None)
        if entry is None:
            return
        _close_client(entry.client)

    def _discard_client(self, key: _CacheKey, entry: _ClientEntry) -> None:
        """Close *entry*'s client, keeping its target's send record. Another thread's replacement stays."""
        with self._cache_lock:
            if self._cache.get(key) is entry:
                del self._cache[key]
        _close_client(entry.client)

    def evict_egress(self, iface: str) -> None:
        """Drop every client pinned to *iface*, at any address, so the next send rebuilds it."""
        self._drop_pinned(lambda egress: egress.iface == iface)

    def retain_egress(self, live: frozenset[Egress]) -> None:
        """Drop pinned clients whose interface and address are no longer in *live*."""
        self._drop_pinned(lambda egress: egress not in live)

    def _drop_pinned(self, drop: Callable[[Egress], bool]) -> None:
        with self._cache_lock:
            keys = [key for key in self._cache if key[4] is not None and drop(key[4])]
            clients = [self._cache.pop(key).client for key in keys]
            for key in [key for key in self._create_retry_at if key[4] is not None and drop(key[4])]:
                del self._create_retry_at[key]
            dropped = [health for key, health in self._health.items() if key[4] is not None and drop(key[4])]
        self._close_async(clients)
        # The plane stopped or moved: its targets start afresh, as every sender does on a stop.
        for health in dropped:
            health.reset()

    def shutdown_clients(self) -> None:
        """Drain the entire client cache. Called at app shutdown."""
        with self._cache_lock:
            entries = list(self._cache.values())
            self._cache.clear()
        for entry in entries:
            _close_client(entry.client)

    def stats_for(
        self,
        host: str,
        port: int,
        protocol: str = "udp",
        framing: str = "slip",
        egress: Egress | None = None,
    ) -> ClientStats:
        """Return a snapshot of per-target stats; empty stats for an
        unknown target."""
        key = (host, int(port), protocol, _cache_framing(protocol, framing), egress)
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is None:
                return ClientStats()
            return ClientStats(
                total_sent=entry.stats.total_sent,
                total_errors=entry.stats.total_errors,
                last_error=entry.stats.last_error,
            )

    def send_health_for(
        self,
        host: str,
        port: int,
        protocol: str = "udp",
        framing: str = "slip",
        egress: Egress | None = None,
    ) -> SendHealth | None:
        """The send record of a target; None before its first send."""
        key = (host, int(port), protocol, _cache_framing(protocol, framing), egress)
        with self._cache_lock:
            return self._health.get(key)

    def reset_send_health_except(self, targets: Iterable[tuple[str, int, str, str, Egress | None]]) -> None:
        """Forget the streak of every target not in *targets* (host, port, protocol, framing, egress)."""
        keep = {
            (host, int(port), protocol, _cache_framing(protocol, framing), egress)
            for host, port, protocol, framing, egress in targets
        }
        with self._cache_lock:
            idle = [health for key, health in self._health.items() if key not in keep]
            # A target that never got a client has nothing else to remember it by.
            for key in [key for key in self._health if key not in keep and key not in self._cache]:
                del self._health[key]
                self._create_retry_at.pop(key, None)
        for health in idle:
            health.reset()

    def _health_for(self, key: _CacheKey) -> SendHealth:
        """The send record of *key*, created on first use. Caller holds ``_cache_lock``."""
        health = self._health.get(key)
        if health is None:
            host, port, protocol = key[0], key[1], key[2]
            health = self._health[key] = SendHealth(
                f"OSC to {protocol}://{host}:{port}", clock=time.monotonic, recovers_when_quiet=True
            )
        return health

    def _get_or_create_client(
        self,
        host: str,
        port: int,
        protocol: str,
        framing: str,
        egress: Egress | None = None,
    ) -> _ClientEntry | None:
        cache_framing = _cache_framing(protocol, framing)
        key: _CacheKey = (host, int(port), protocol, cache_framing, egress)
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is not None:
                return entry
            if time.monotonic() < self._create_retry_at.get(key, 0.0):
                return None
        try:
            client = _make_client(
                host, port, protocol, cache_framing, egress, lambda exc: self._record_lost_connection(key, exc)
            )
        except (OSError, ValueError) as exc:
            # OSError: socket/DNS failure or a refused pin. ValueError:
            # malformed host string.
            with self._cache_lock:
                self._create_retry_at[key] = time.monotonic() + _CREATE_RETRY_S
                health = self._health_for(key)
            health.record_failure(exc, host)
            return None
        with self._cache_lock:
            # Re-check under lock to resolve a duplicate-creation race.
            existing = self._cache.get(key)
            if existing is not None:
                # Discard ours; close the socket we just opened.
                _close_client(client)
                return existing
            # Under the same lock as the put, so a concurrent forget cannot orphan the record.
            new_entry = self._cache[key] = _ClientEntry(client=client, health=self._health_for(key))
            return new_entry

    # ------------------------------------------------------------------
    # Inbound
    # ------------------------------------------------------------------

    def subscribe(self, pattern: str, handler: OscHandler) -> None:
        """Register an OSC dispatcher mapping.

        Patterns follow :func:`~openfollow.osc.address_match.reaches` (``/marker/*`` matches
        ``/marker/0`` … ``/marker/3``). Re-subscribing a pattern replaces
        the prior handler rather than appending. An OSC impulse is no argument
        to the handler.
        """
        if not _PYTHONOSC_AVAILABLE:  # pragma: no cover
            return
        with self._listener_lock:
            previous = self._subscriptions.get(pattern)
            if previous is not None:
                self._dispatcher.unmap(pattern, previous)
            self._subscriptions[pattern] = mapped = _without_impulses(handler)
            self._dispatcher.map(pattern, mapped)

    def unsubscribe(self, pattern: str) -> None:
        """Remove a previously-registered mapping. No-op if absent."""
        if not _PYTHONOSC_AVAILABLE:  # pragma: no cover
            return
        with self._listener_lock:
            handler = self._subscriptions.pop(pattern, None)
            if handler is not None:
                self._dispatcher.unmap(pattern, handler)

    def start_listener(
        self,
        port: int,
        *,
        allowed_ips: Iterable[str] = (),
        multicast_group: str = "",
        multicast_iface: str | None = "",
        multicast_iface_name: str = "",
    ) -> None:
        """Start the inbound UDP listener.

        Idempotent: a second call with the same parameters is a no-op.
        A call with a different port, allowlist, multicast group or interface
        is treated as ``restart_listener``.
        """
        normalised_ips = frozenset(ip.strip() for ip in allowed_ips if isinstance(ip, str) and ip.strip())
        group = multicast_group.strip()
        with self._listener_lock:
            if self._listener is not None and (
                self._listener_port == port
                and self._listener_allowed_ips == normalised_ips
                and self._listener_multicast_group == group
                and self._listener_multicast_iface == multicast_iface
                and self._listener_multicast_iface_name == multicast_iface_name
            ):
                return
        self.restart_listener(
            port=port,
            allowed_ips=normalised_ips,
            multicast_group=group,
            multicast_iface=multicast_iface,
            multicast_iface_name=multicast_iface_name,
        )

    def stop_listener(self) -> None:
        """Stop the inbound listener. No-op if not running."""
        with self._listener_lock:
            listener = self._listener
            thread = self._listener_thread
            self._listener = None
            self._listener_thread = None
            self._listener_port = None
            self._listener_allowed_ips = frozenset()
            self._listener_multicast_group = ""
            self._listener_multicast_joined = False
            self._listener_multicast_iface = ""
            self._listener_multicast_iface_name = ""
            self._listener_multicast_index = 0
        if listener is not None:
            listener.shutdown()
        if thread is not None:
            thread.join(timeout=_LISTENER_JOIN_TIMEOUT_S)
        if listener is not None:
            listener.server_close()

    def restart_listener(
        self,
        *,
        port: int,
        allowed_ips: Iterable[str],
        multicast_group: str = "",
        multicast_iface: str | None = "",
        multicast_iface_name: str = "",
    ) -> None:
        """Stop, rebind, and restart the inbound listener atomically.

        Raises ``OSError`` on bind failure so the caller can revert the
        config (transactional hot-reload contract).

        The socket always binds every interface. Binding it to one address
        would stop it receiving multicast and broadcast entirely - the kernel
        matches a datagram's destination against the bound address, and a group
        address never equals an interface address - so the interface pin
        governs the *membership* and nothing else. ``multicast_iface`` is that
        pin, resolved: ``""`` lets the routing table choose, an address takes
        the membership on that interface, and ``None`` means an interface is
        pinned but has no address, so no membership is taken at all.
        ``multicast_iface_name`` names the pinned interface so the join selects it
        by index.

        A failed join is non-fatal (logged); only a failed bind raises.
        """
        if not _PYTHONOSC_AVAILABLE:  # pragma: no cover
            logger.warning("python-osc not installed – OSC input disabled. Run: pip install python-osc")
            return
        normalised_ips = frozenset(ip.strip() for ip in allowed_ips if isinstance(ip, str) and ip.strip())
        group = multicast_group.strip()
        self.stop_listener()
        try:
            # The IPv4 wildcard, spelled out: python-osc takes the socket family from the
            # host, and macOS resolves "" to IPv6, where no IPv4 group can be joined.
            listener = _FilteredOSCUDPServer(
                ("0.0.0.0", port),
                self._dispatcher,
                normalised_ips,
            )
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                logger.error("Cannot start OSC listener on port %d – port likely in use.", port)
            else:
                logger.error("Cannot start OSC listener on port %d: %s", port, exc)
            raise
        # Read before the join, so a route that changes meanwhile shows as a difference.
        join_ip, index = multicast_iface, 0
        if group and multicast_iface == "":
            join_ip, index = unpinned_multicast_iface(group)
        joined_group = (
            _join_multicast_group(listener.socket, group, port, iface_ip=join_ip, iface=multicast_iface_name)
            if group
            else False
        )
        thread = threading.Thread(
            target=listener.serve_forever,
            daemon=True,
            name="OscService-Listener",
        )
        # Started inside the lock: a concurrent ``stop_listener`` joining an
        # unstarted thread would raise ``RuntimeError``.
        with self._listener_lock:
            self._listener = listener
            self._listener_thread = thread
            self._listener_port = port
            self._listener_allowed_ips = normalised_ips
            self._listener_multicast_group = group
            self._listener_multicast_joined = joined_group
            self._listener_multicast_iface = multicast_iface
            self._listener_multicast_iface_name = multicast_iface_name
            self._listener_multicast_index = index if joined_group else 0
            try:
                thread.start()
            except Exception:
                # Thread launch failed (e.g. thread exhaustion): tear the bound
                # listener back down so no half-installed socket/unstarted
                # thread is left for stop_listener to trip over.
                self._listener = None
                self._listener_thread = None
                self._listener_port = None
                self._listener_allowed_ips = frozenset()
                self._listener_multicast_group = ""
                self._listener_multicast_joined = False
                self._listener_multicast_iface = ""
                self._listener_multicast_index = 0
                listener.discard()
                raise
        group_note = ""
        if group:
            via = f" via {multicast_iface}" if multicast_iface else ""
            group_note = (
                f"; joined multicast group {group}{via}"
                if joined_group
                else f"; NOT subscribed to multicast group {group}"
            )
        if normalised_ips and not any(is_ipv4_literal(ip) for ip in normalised_ips):
            logger.warning(
                "OSC input listening on UDP port %d; accepting no packets: the sender allowlist (%s) "
                "holds no IPv4 address, and OSC input is IPv4 only%s",
                port,
                ", ".join(sorted(normalised_ips)),
                group_note,
            )
        elif normalised_ips:
            logger.info(
                "OSC input listening on UDP port %d; accepting packets only from %s%s",
                port,
                ", ".join(sorted(normalised_ips)),
                group_note,
            )
        else:
            logger.warning(
                "OSC input listening on UDP port %d with no sender allowlist "
                "– any LAN device can send OSC. Set osc.allowed_sender_ips "
                "in config.toml to restrict.%s",
                port,
                group_note,
            )

    def set_multicast_iface(self, multicast_iface: str | None, iface: str = "", *, rejoin: bool = False) -> bool:
        """Move the multicast membership to *multicast_iface*, rebinding the listener.

        The membership is released by closing the socket, never by dropping
        it. ``IP_DROP_MEMBERSHIP`` is keyed by interface address, so the case
        that matters most - a pinned interface that lost its address - is
        exactly the one where that address no longer resolves: the kernel
        reports the drop as successful and releases nothing. The group then
        stays subscribed on an interface the operator has moved off, and the
        stranded membership outlives the socket, the process and a link
        bounce. Closing releases every membership the socket holds, whatever
        became of the address it took them on.

        Rebinding costs the subscriptions nothing - they live on the service's
        dispatcher, which each listener generation is handed - so what it costs
        is a sub-millisecond gap in inbound OSC, against a group that otherwise
        stays live on the wrong adapter.

        ``None`` takes no membership at all, which is what a pinned interface
        with no address has to mean. The listener still binds every interface,
        so unicast and broadcast keep arriving throughout.

        *rejoin* rebinds even with nothing to move: an unpinned membership is
        lost with its adapter, while this service still counts it as held.

        Returns whether a membership is now held. A no-op (and False) when no
        listener is running or no group is configured. Raises ``OSError`` if
        the rebind fails, so a caller following an interface records the
        failure rather than reading a silent no-op as success.
        """
        with self._listener_lock:
            listener = self._listener
            group = self._listener_multicast_group
            port = self._listener_port
            allowed_ips = self._listener_allowed_ips
            current = self._listener_multicast_iface
            current_name = self._listener_multicast_iface_name
            joined = self._listener_multicast_joined
        if listener is None or not group or port is None:
            return False
        unchanged = current == multicast_iface and current_name == iface and joined == (multicast_iface is not None)
        if unchanged and not rejoin:
            return joined
        self.restart_listener(
            port=port,
            allowed_ips=allowed_ips,
            multicast_group=group,
            multicast_iface=multicast_iface,
            multicast_iface_name=iface,
        )
        with self._listener_lock:
            return self._listener_multicast_joined

    @property
    def listener_port(self) -> int | None:
        """Currently-bound listener port, or None if stopped."""
        return self._listener_port

    def listener_status(self) -> dict[str, Any]:
        """Live inbound-listener state for diagnostics: bound port, the
        multicast group and the interface the membership is held on (and
        whether it actually succeeded), and the sender allowlist (empty = open
        to any LAN device).

        ``multicast_iface`` is what the socket really did, not the pin that
        asked for it: ``""`` is a membership on whichever interface the routing
        table chose, an address is the pinned one, and ``None`` is a pin whose
        interface has no address, so no membership is held. ``multicast_index``
        is the interface index of an unpinned membership, 0 otherwise.
        """
        with self._listener_lock:
            return {
                "port": self._listener_port,
                "multicast_group": self._listener_multicast_group,
                "multicast_iface": self._listener_multicast_iface,
                "multicast_joined": self._listener_multicast_joined,
                "multicast_index": self._listener_multicast_index,
                "allowed_sender_ips": sorted(self._listener_allowed_ips),
            }

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def shutdown(self) -> None:
        """Stop the listener, send what was posted and drain all outbound clients."""
        self.stop_listener()
        self._stop_posting()
        self.shutdown_clients()

    def __enter__(self) -> OscService:
        return self

    def __exit__(self, *_args: object) -> None:
        self.shutdown()


# ---------------------------------------------------------------------------
# Free helpers
# ---------------------------------------------------------------------------


def _join_multicast_group(sock: Any, group: str, port: int, *, iface_ip: str | None = "", iface: str = "") -> bool:
    """Join ``group`` on ``sock``, via ``iface_ip`` when one is given.

    ``INADDR_ANY`` does not subscribe on every interface - the kernel picks one
    by routing table, so an unpinned listener can take the group on a different
    adapter from one restart to the next.

    Returns True on success, False if no membership is held (logged +
    swallowed): the listener keeps serving unicast and broadcast either way, so
    a group it could not take is a degraded state, not a fatal one.
    """
    if iface_ip is None:
        logger.error(
            "OSC listener on port %d is not subscribed to multicast group %s: the configured "
            "interface has no address, and it will not take the group on another one.",
            port,
            group,
        )
        return False
    try:
        join_multicast_group_on_iface(sock, group, iface_ip, iface)
    except OSError as exc:
        logger.warning(
            "OSC listener on port %d could not join multicast group %s via %s: %s – unicast/broadcast still active.",
            port,
            group,
            iface_ip or "the default interface",
            exc,
        )
        return False
    return True
