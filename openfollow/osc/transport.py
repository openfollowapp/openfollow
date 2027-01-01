# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""TCP transport for OSC – SLIP and length-prefix framing.

OSC over TCP needs an explicit message boundary. Two framings are
supported per-binding:

- SLIP (RFC 1055): each message is bracketed by ``END=0xC0`` bytes;
  ``0xC0``/``0xDB`` inside the payload are escaped to ``0xDB,0xDC`` and
  ``0xDB,0xDD``. Required by OSC 1.1.
- Length-prefix (OSC 1.0): each message is preceded by a 4-byte
  big-endian length.

Framing is a stateless per-message transform; the persistent
``SOCK_STREAM`` connection, reconnect, and backoff machinery are shared.

Behaviour:

- Drop-on-down, no buffering: a packet arriving during backoff is
  dropped (same skip-on-loss as UDP; bounds memory on an unreachable
  receiver).
- A connection the receiver has ended is replaced before the write, with
  no backoff, so a receiver that restarts or ends idle connections loses
  no message.
- A receiver that acknowledges nothing for 3 s, its cable pulled or its
  power gone, ends the connection, and what was on its way to it is
  discarded. TCP by itself resends for minutes and then delivers every
  queued cue at once. The kernel does both, so it holds without a send.
  On Linux a receiver that answers but reads nothing for as long counts too.
- Bounded write deadline: ``select`` waits up to 100 ms for writability;
  if the kernel send buffer is full the packet is dropped rather than
  stalling the 60 Hz scheduler thread.
- Reader thread: a daemon thread drains inbound RX per connection so the
  kernel receive buffer can't fill and back-pressure the writer.
- Backoff schedule: 0.25/0.5/1/2/5 s, steady at 5 s; reset on every
  successful send.
- ``close()`` joins the reader with a 1 s timeout so a stuck receiver
  can't block shutdown beyond ~1 s per target.
"""

from __future__ import annotations

import logging
import select
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

from openfollow.configuration import VALID_OSC_FRAMINGS as _FRAMINGS
from openfollow.net_egress import Egress, pin_socket_egress

logger = logging.getLogger(__name__)

try:
    from pythonosc.osc_message_builder import OscMessageBuilder

    _PYTHONOSC_AVAILABLE = True
# pragma: no cover – see openfollow.osc.service for the rationale.
except ImportError:  # pragma: no cover
    _PYTHONOSC_AVAILABLE = False


# Backoff in ms. A transient failure advances the index (capped at
# len-1); a successful send resets it to 0. Tail = steady-state interval
# for a permanently-down peer.
_BACKOFF_SCHEDULE_MS: tuple[int, ...] = (250, 500, 1000, 2000, 5000)
# Tight connect timeout: the 60 Hz scheduler thread is the typical
# caller, and a stalling connect blocks every other transmitter row on
# that thread. Unreachable peers fail fast into the backoff schedule.
_CONNECT_TIMEOUT_S = 0.250
_WRITE_DEADLINE_S = 0.100
_READER_POLL_S = 0.5
# A receiver that ends its connections at once would otherwise get a new one per message.
_RECONNECT_MIN_AGE_S = 0.250
# How long sent bytes may stay unacknowledged before the kernel ends the connection.
_UNANSWERED_S = 3
# From <linux/tcp.h> (ms) and <netinet/tcp.h> (s); Python names only the first, on Linux only.
_TCP_USER_TIMEOUT = 18
_TCP_RXT_CONNDROPTIME = 0x80
_SHUTDOWN_JOIN_S = 1.0


def _now() -> float:
    """Monotonic clock; wrapped so tests can monkeypatch it."""
    return time.monotonic()


# RFC 1055 SLIP framing constants.
_SLIP_END = 0xC0
_SLIP_ESC = 0xDB
_SLIP_ESC_END = 0xDC
_SLIP_ESC_ESC = 0xDD


def _slip_encode(payload: bytes) -> bytes:
    """Encode ``payload`` per RFC 1055.

    Brackets the payload with ``END=0xC0`` on both sides (leading END
    flushes preceding line noise; trailing END marks the boundary).
    ``0xC0`` and ``0xDB`` inside the payload are escaped to two-byte
    sequences so they can't be mistaken for framing bytes.
    """
    out = bytearray()
    out.append(_SLIP_END)
    for b in payload:
        if b == _SLIP_END:
            out.append(_SLIP_ESC)
            out.append(_SLIP_ESC_END)
        elif b == _SLIP_ESC:
            out.append(_SLIP_ESC)
            out.append(_SLIP_ESC_ESC)
        else:
            out.append(b)
    out.append(_SLIP_END)
    return bytes(out)


def _length_prefix_encode(payload: bytes) -> bytes:
    """Encode ``payload`` with a 4-byte big-endian length header."""
    return len(payload).to_bytes(4, "big") + payload


def _system_lookup(host: str) -> list[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]


def _peer_closed(sock: socket.socket) -> bool:
    """Whether the receiver ended this non-blocking connection. A write would still succeed once."""
    try:
        return sock.recv(1, socket.MSG_PEEK) == b""
    except BlockingIOError:
        return False
    except OSError:
        return True


def _limit_unanswered(sock: socket.socket) -> None:
    """Have the kernel end *sock*, queue included, once its bytes stay unacknowledged for ``_UNANSWERED_S``."""
    if sys.platform == "darwin":
        sock.setsockopt(socket.IPPROTO_TCP, _TCP_RXT_CONNDROPTIME, _UNANSWERED_S)
    else:
        sock.setsockopt(socket.IPPROTO_TCP, _TCP_USER_TIMEOUT, _UNANSWERED_S * 1000)


def _discard_queue(sock: socket.socket) -> None:
    """Have ``close()`` throw away what *sock* still holds instead of delivering it later."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        # Wakes the reader: on Linux its ``select`` would keep the closed connection open until it returns.
        sock.shutdown(socket.SHUT_RD)
    except OSError:
        pass


class TcpBackoffError(OSError):
    """A send dropped inside the post-failure backoff window, without touching the OS."""


class TcpOscSender:
    """Connection-oriented OSC sender for one ``(host, port)`` target.

    Surface mirrors ``SimpleUDPClient``: callers see
    ``send_message(address, args)`` and don't care about transport.
    ``OscService`` caches one instance per target.

    Thread model:

    - ``send_message`` runs on the caller's thread (typically the 60 Hz
      transmitter scheduler); it builds the framed packet and writes it
      through ``select``-bounded loops.
    - One daemon reader thread per connection drains and discards inbound
      bytes; it exits when the socket closes or ``close()`` sets the stop
      event.

    ``send_message`` raises ``OSError`` on transport error or backoff
    drop (same as ``SimpleUDPClient`` on UDP failure), counted in
    ``ClientStats``. A connection the network ended after the send had
    succeeded is reported to ``on_lost``, on the reader thread.
    """

    def __init__(
        self,
        host: str,
        port: int,
        framing: str = "length_prefix",
        *,
        egress: Egress | None = None,
        resolve: Callable[[str], Sequence[str]] = _system_lookup,
        on_lost: Callable[[OSError], None] | None = None,
    ) -> None:
        # Constructor default is ``"length_prefix"``; the runtime path
        # always passes ``framing`` explicitly, so the config-layer
        # default (``"slip"``) is unaffected. Direct callers wanting SLIP
        # must pass ``framing="slip"``.
        if framing not in _FRAMINGS:
            raise ValueError(
                f"TcpOscSender framing must be one of {_FRAMINGS}, got {framing!r}",
            )
        self._host = host
        self._port = port
        self._framing = framing
        # Every connection, reconnects included, leaves on this interface.
        self._egress = egress
        # The host's addresses, looked up for every connection; ``OscService`` passes a bounded lookup.
        self._resolve = resolve
        self._on_lost = on_lost
        self._sock: socket.socket | None = None
        self._opened_at: float = 0.0
        self._reader_thread: threading.Thread | None = None
        self._reader_stop: threading.Event = threading.Event()
        self._lock = threading.Lock()
        # Send-side serialization. Concurrent ``send_message`` callers
        # could otherwise both observe ``_sock is None`` and
        # double-connect, or interleave bytes mid-frame and break the
        # receiver's framing. ``close()`` also takes this lock so shutdown
        # can't race an in-flight ``_open()`` and orphan a fresh socket /
        # reader. ``_lock`` is nested under ``_send_lock`` for
        # field-mutation windows; ordering is always ``_send_lock`` →
        # ``_lock``, never the reverse, so no deadlock cycle.
        self._send_lock = threading.Lock()
        # Backoff: ``_next_attempt_at`` gates the next connection attempt;
        # sends inside the window raise OSError without touching the OS.
        self._next_attempt_at: float = 0.0
        self._backoff_idx: int = 0

    def send_message(self, address: str, args: list[Any]) -> None:
        """Send one OSC message. Raises ``OSError`` on transport failure
        or while the target is in its post-failure backoff window.

        Thread-safe: ``_send_lock`` keeps concurrent callers sharing one
        cached sender from racing through ``_open()`` (leaking sockets)
        or interleaving bytes mid-frame (breaking framing).
        """
        with self._send_lock:
            if self._sock is not None and _now() - self._opened_at >= _RECONNECT_MIN_AGE_S and _peer_closed(self._sock):
                self._drop_socket()
            if self._sock is None:
                now = _now()
                if now < self._next_attempt_at:
                    raise TcpBackoffError(
                        f"TCP {self._host}:{self._port} in backoff window",
                    )
                self._open()
            packet = self._build_packet(address, args)
            try:
                self._write(packet)
            except (OSError, ValueError):
                self._mark_failed()
                raise
            # Reset backoff on success so a transient blip doesn't leave
            # the target throttled.
            self._backoff_idx = 0

    def close(self) -> None:
        """Stop the reader thread and close the socket. Idempotent.

        Serialised with ``send_message`` via ``_send_lock`` so shutdown
        can't race an in-flight ``_open()`` (which would install a fresh
        socket + reader thread after close declared us shut down).
        Ordering stays ``_send_lock`` → ``_lock``.
        """
        with self._send_lock:
            self._reader_stop.set()
            with self._lock:
                sock = self._sock
                thread = self._reader_thread
                self._sock = None
                self._reader_thread = None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            if thread is not None:
                thread.join(timeout=_SHUTDOWN_JOIN_S)

    def _connect(self) -> socket.socket:
        errors: list[OSError] = []
        addresses = self._resolve(self._host)
        if self._egress is not None:
            # An interface pin is IPv4.
            addresses = [address for address in addresses if ":" not in address]
        for address in addresses:
            try:
                return self._connect_to(address)
            except OSError as exc:
                errors.append(exc)
        raise errors[0] if errors else OSError(f"{self._host!r} has no address")

    def _connect_to(self, address: str) -> socket.socket:
        if self._egress is None:
            return socket.create_connection((address, self._port), timeout=_CONNECT_TIMEOUT_S)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # Before connect(): that is where the route is chosen.
            pin_socket_egress(sock, self._egress)
            sock.settimeout(_CONNECT_TIMEOUT_S)
            sock.connect((address, self._port))
        except OSError:
            sock.close()
            raise
        return sock

    def _open(self) -> None:
        try:
            sock = self._connect()
            try:
                _limit_unanswered(sock)
            except OSError:
                sock.close()
                raise
        except OSError:
            self._mark_failed()
            raise
        sock.setblocking(False)
        self._opened_at = _now()
        # Fresh stop event for the new reader; ``close()`` may have set
        # the previous one.
        self._reader_stop = threading.Event()
        thread = threading.Thread(
            target=self._read_loop,
            args=(sock, self._reader_stop),
            daemon=True,
            name=f"OscTcp-{self._host}:{self._port}",
        )
        with self._lock:
            self._sock = sock
            self._reader_thread = thread
        try:
            thread.start()
        except RuntimeError as exc:
            # Thread creation can fail under OS thread exhaustion. The
            # socket is already installed but has no reader draining its
            # RX; route through ``_mark_failed`` so it's closed and the
            # backoff schedule advances, and surface it as a transport
            # error to honour the documented OSError contract.
            self._mark_failed()
            raise OSError(f"TCP reader thread start failed: {exc}") from exc

    def _build_packet(self, address: str, args: list[Any]) -> bytes:
        # python-osc is a hard dependency; this arm fires only for
        # installs that strip it out.
        if not _PYTHONOSC_AVAILABLE:  # pragma: no cover
            raise OSError("python-osc not installed")
        builder = OscMessageBuilder(address=address)
        for arg in args:
            builder.add_arg(arg)
        msg_bytes = builder.build().dgram
        if self._framing == "slip":
            return _slip_encode(msg_bytes)
        return _length_prefix_encode(msg_bytes)

    def _write(self, packet: bytes) -> None:
        sock = self._sock
        if sock is None:  # pragma: no cover - defensive; _open() set it
            raise OSError("TCP socket not connected")
        deadline = _now() + _WRITE_DEADLINE_S
        written = 0
        while written < len(packet):
            remaining = deadline - _now()
            if remaining <= 0:
                raise OSError(
                    f"TCP write deadline exceeded for {self._host}:{self._port}",
                )
            try:
                _, ready, _ = select.select([], [sock], [], remaining)
            except (OSError, ValueError) as exc:
                raise OSError(f"TCP select failed: {exc}") from exc
            if not ready:
                continue
            try:
                n = sock.send(packet[written:])
            except BlockingIOError:
                # Kernel buffer filled between select and send. Loop;
                # the deadline guard bounds the retry.
                continue
            if n == 0:
                raise OSError("TCP socket closed by peer")
            written += n

    def _read_loop(
        self,
        sock: socket.socket,
        stop: threading.Event,
    ) -> None:
        """Drain RX from the peer until the socket closes or stop fires."""
        while not stop.is_set():
            try:
                ready, _, _ = select.select([sock], [], [], _READER_POLL_S)
            except (OSError, ValueError):
                return
            if not ready:
                continue
            try:
                data = sock.recv(4096)
            except (BlockingIOError, ConnectionResetError):
                return
            except OSError as exc:
                if self._on_lost is not None and not stop.is_set():
                    self._on_lost(exc)
                return
            if not data:
                # Peer closed cleanly.
                return
            # RX is drained and discarded; this only stops the kernel
            # receive buffer from back-pressuring the writer.

    def _drop_socket(self, *, discard: bool = False) -> None:
        """Close the current socket, with *discard* also what it has not delivered; the next send connects anew.

        Does not join the reader thread (that would block the 60 Hz
        sender for up to a poll cycle). Setting ``_reader_stop`` and
        closing the socket suffices: the reader's next ``select`` either
        wakes on the closed fd or hits its 0.5 s timeout and sees the
        stop event. ``close()`` is the path that joins.
        """
        with self._lock:
            sock = self._sock
            self._sock = None
            self._reader_thread = None
        # Stop the reader so it can't race the next reconnect's socket;
        # ``_open`` mints a fresh stop event.
        self._reader_stop.set()
        if sock is not None:
            if discard:
                _discard_queue(sock)
            try:
                sock.close()
            except OSError:
                pass

    def _mark_failed(self) -> None:
        """Drop the current socket, its queue included, and schedule the next attempt."""
        self._drop_socket(discard=True)
        ms = _BACKOFF_SCHEDULE_MS[min(self._backoff_idx, len(_BACKOFF_SCHEDULE_MS) - 1)]
        self._next_attempt_at = _now() + ms / 1000.0
        if self._backoff_idx < len(_BACKOFF_SCHEDULE_MS) - 1:
            self._backoff_idx += 1
