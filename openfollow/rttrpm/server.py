# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""RTTrPM (Real Time Tracking Protocol – Motion) output server.

Transmits marker position data via UDP unicast using the RTTrP v2 binary
format (Big Endian).  OpenFollow is a send-only participant: it never
receives RTTrPM packets.

Packet structure (Big Endian throughout):

  Data packet (``fps`` Hz, default 60):
    Header | [Per marker: Trackable(name) | CentroidPosition(x, y, z)]

Header (18 bytes) – struct "!HHHIBHIB":
  uint16  intSig     = 0x4154  (Big Endian integer signifier)
  uint16  floatSig   = 0x4334  (Big Endian float signifier)
  uint16  version    = 0x0002
  uint32  pktId      (sequence counter, wraps at 2^32)
  uint8   pktFormat  = 0x00    (Raw / uncompressed)
  uint16  size       (total packet size in bytes, header included)
  uint32  context    (user-definable, configurable)
  uint8   numModules (count of top-level Trackable modules in this packet)

Trackable module (type 0x01) per marker:
  uint8   pkType   = 0x01
  uint16  size     (total module size including pkType and size field)
  uint8   nameLen  (byte length of the UTF-8 name)
  bytes   name     (nameLen bytes, UTF-8)
  uint8   numMods  = 1
  [child modules follow immediately]

Centroid Position module (type 0x02) – struct "!BHHddd" = 29 bytes:
  uint8   pkType   = 0x02
  uint16  size     = 29
  uint16  latency  = 0  (milliseconds; unknown → 0)
  double  x        (metres, IEEE 754 double precision)
  double  y        (metres, IEEE 754 double precision)
  double  z        (metres, IEEE 754 double precision)

Positions are Marker.sent_pos (metres) on the output's axes, with no unit
conversion – RTTrPM uses doubles where OTP uses integer micrometres.

Example sizes:
  One marker named "T"  (1-byte name): 18 + 35 = 53 bytes
  One marker named "T0" (2-byte name): 18 + 36 = 54 bytes
"""

from __future__ import annotations

import errno
import logging
import socket
import struct
import threading
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, NamedTuple

from openfollow.axes import IDENTITY, AxisMap
from openfollow.net_egress import Egress, is_multicast_host, pin_socket_egress
from openfollow.net_utils import IPV4_RESOLVER, destination_addresses
from openfollow.packet_chunking import MAX_DATAGRAM_BYTES, chunk_to_datagrams
from openfollow.psn.marker import is_marker_stale
from openfollow.send_health import FailureCause, SendHealth

if TYPE_CHECKING:
    from openfollow.psn.marker import Marker

logger = logging.getLogger(__name__)

# Transient network errors that warrant socket rebuild.
_TRANSIENT_SEND_ERRNOS: frozenset[int] = frozenset(
    {
        errno.EADDRNOTAVAIL,
        errno.ENETUNREACH,
        errno.ENETDOWN,
        errno.EHOSTDOWN,
        errno.EHOSTUNREACH,
        # A pinned USB adapter re-created under the same name.
        errno.ENODEV,
    }
)
_SOCKET_REBUILD_MIN_INTERVAL_SECONDS = 1.0
# How long the send thread waits for a host name never resolved yet.
_RESOLVE_WAIT_S = 1.0

# ---------------------------------------------------------------------------
# RTTrP protocol constants
# ---------------------------------------------------------------------------

_INT_SIG = 0x4154  # Big Endian integer signifier
_FLOAT_SIG = 0x4334  # Big Endian float signifier
_VERSION = 0x0002  # Protocol version 2
_PKT_FORMAT_RAW = 0x00  # Uncompressed / Raw packet format

_PKT_TYPE_TRACKABLE = 0x01  # Trackable module (no timestamp)
_PKT_TYPE_CENTROID = 0x02  # Centroid Position module

# Centroid module is always exactly 29 bytes:
#   B(1) + H(2) + H(2) + d(8) + d(8) + d(8) = 29
_CENTROID_SIZE = 29

# Header is always exactly 18 bytes:
#   H(2) + H(2) + H(2) + I(4) + B(1) + H(2) + I(4) + B(1) = 18
_HEADER_SIZE = 18

# Trackable names limited by uint8 name-length field.
_MAX_TRACKABLE_NAME_BYTES = 255

# Packet caps: numModules is a uint8 and size is a uint16 – exceeding either
# makes struct.pack raise. Also bound by the max UDP/IPv4 payload.
_MAX_MODULES = 255
_MAX_PACKET_BYTES = 65507


DEFAULT_PORT = 36700


# ---------------------------------------------------------------------------
# Encoding helpers (pure functions – no side effects, safe to unit-test)
# ---------------------------------------------------------------------------


def encode_rttrpm_centroid_module(
    x: float,
    y: float,
    z: float,
    latency: int = 0,
) -> bytes:
    """Encode a Centroid Position module (type 0x02, 29 bytes).

    Args:
        x: X coordinate in metres.
        y: Y coordinate in metres.
        z: Z coordinate in metres.
        latency: Data latency in milliseconds (0 when unknown).

    Returns:
        29-byte Big Endian binary module.
    """
    return struct.pack("!BHHddd", _PKT_TYPE_CENTROID, _CENTROID_SIZE, latency, x, y, z)


def _encode_trackable_name(name: str) -> bytes:
    """Encode name as UTF-8, truncating on rune boundary to stay under 255 bytes."""
    raw = name.encode("utf-8")
    if len(raw) <= _MAX_TRACKABLE_NAME_BYTES:
        return raw
    cut = _MAX_TRACKABLE_NAME_BYTES
    while cut > 0 and (raw[cut] & 0xC0) == 0x80:
        cut -= 1
    return raw[:cut]


def encode_rttrpm_trackable_module(name: str, centroid: bytes) -> bytes:
    """Encode a Trackable module (type 0x01) wrapping a single centroid.

    Args:
        name: Marker name encoded as UTF-8. Truncated on a rune
            boundary if it exceeds 255 bytes (the uint8 ``nameLen``
            field's cap).
        centroid: Pre-encoded Centroid Position module bytes.

    Returns:
        Variable-length Big Endian binary module.
    """
    name_bytes = _encode_trackable_name(name)
    # body = nameLen(1) + name(N) + numMods(1) + centroid(29)
    body = struct.pack("!B", len(name_bytes)) + name_bytes + struct.pack("!B", 1) + centroid
    # total = pkType(1) + size_field(2) + body
    total = 1 + 2 + len(body)
    return struct.pack("!BH", _PKT_TYPE_TRACKABLE, total) + body


class _FrozenMarker(NamedTuple):
    """One frame's view of a marker: what the encoder reads, read once."""

    name: str
    pos: tuple[float, float, float]


def encode_rttrpm_packet(
    pkt_id: int,
    markers: Sequence[Marker | _FrozenMarker],
    context: int = 0,
) -> bytes:
    """Encode a complete RTTrPM UDP payload.

    Args:
        pkt_id: Sequence number (masked to 32 bits).
        markers: objects whose ``.pos`` and ``.name`` are read (the server freezes each marker's ``sent_pos``).
        context: User-definable 32-bit context field (default 0).

    Returns:
        Full packet bytes ready to send via UDP.
    """
    # Build modules one at a time and cap the packet: ``numModules`` is a
    # uint8 (≤ 255) and ``size`` is a uint16, so > 255 markers (or fewer with
    # long names exceeding the UDP payload) would make struct.pack raise and
    # kill the send thread. Drop the overflow silently – a hard backstop; the
    # operator-facing limit belongs in controlled_marker_ids validation, and
    # the send loop surfaces capping (see ``RttrpmServer._send_packet``).
    module_blobs: list[bytes] = []
    total_size = _HEADER_SIZE
    for t in markers:
        if len(module_blobs) >= _MAX_MODULES:
            break
        blob = encode_rttrpm_trackable_module(t.name, encode_rttrpm_centroid_module(*t.pos))
        if total_size + len(blob) > _MAX_PACKET_BYTES:
            break
        module_blobs.append(blob)
        total_size += len(blob)

    header = struct.pack(
        "!HHHIBHIB",
        _INT_SIG,
        _FLOAT_SIG,
        _VERSION,
        pkt_id & 0xFFFFFFFF,
        _PKT_FORMAT_RAW,
        total_size,
        context & 0xFFFFFFFF,
        len(module_blobs),
    )
    return header + b"".join(module_blobs)


# ---------------------------------------------------------------------------
# RttrpmServer
# ---------------------------------------------------------------------------


class RttrpmServer:
    """Sends RTTrPM marker position data via UDP unicast.

    Accepts references to existing ``Marker`` objects (from
    openfollow.psn.marker) so that PSN and RTTrPM share the same position
    state without duplication.

    Runs a single background thread:
    - Send thread (``fps`` Hz, default 60): position data packets

    Thread-safe via ``_lock``.
    """

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        fps: float = 60.0,
        context: int = 0,
        egress: Egress | None = None,
        axes: AxisMap = IDENTITY,
    ) -> None:
        self._host = host
        # The host with the address it last resolved to. Send-thread only.
        self._resolved: tuple[str, str] | None = None
        self._axes = axes
        self._port = port
        self._fps = fps
        self._context = context
        # None leaves the route to the OS; otherwise the only interface used.
        self._egress = egress

        # Shared marker references (keyed by marker_id)
        self._markers: dict[int, Marker] = {}
        self._lock = threading.Lock()

        self._pkt_id: int = 0
        self._stop_event = threading.Event()
        self._socket: socket.socket | None = None
        self._send_thread: threading.Thread | None = None
        self._send_health = SendHealth("RTTrPM output")
        # What kept the socket from opening last; names a streak a skipped send starts.
        self._open_error: FailureCause | None = None
        self._next_rebuild_at: float = 0.0
        self._stale_warned = False
        # Warn-once-per-episode guard: True while a run of capped frames is
        # being suppressed; re-armed once frames stop capping so a later
        # misconfiguration surfaces again.
        self._cap_warned: bool = False

    # -- Marker management ---------------------------------------------------

    def register_marker(self, marker: Marker) -> None:
        """Register an existing Marker reference for RTTrPM output.

        The Marker must be the same object used by PsnServer so that
        position updates are automatically reflected in RTTrPM packets.
        """
        with self._lock:
            self._markers[marker.marker_id] = marker

    def unregister_marker(self, marker_id: int) -> None:
        """Remove a marker from RTTrPM output (no-op if absent)."""
        with self._lock:
            self._markers.pop(marker_id, None)

    def get_marker(self, marker_id: int) -> Marker | None:
        """Return a registered marker by ID, or ``None``."""
        with self._lock:
            return self._markers.get(marker_id)

    @property
    def send_health(self) -> SendHealth:
        """Whether this server's sends are leaving."""
        return self._send_health

    # -- Lifecycle ------------------------------------------------------------

    def start(self, *, retry_open: bool = True) -> None:
        """Open the UDP socket and start the send thread.

        A socket that will not open is retried by the send loop. With
        ``retry_open=False`` a pinned one raises ``OSError`` instead, before the
        thread starts, as ``PsnServer.start()`` does; an unpinned one is still
        left to the send loop.
        """
        self._send_health.reset()
        # One stop signal per generation – see ``PsnServer.start()``.
        stop_event = threading.Event()
        self._stop_event = stop_event
        self._cap_warned = False
        try:
            self._socket = self._open_socket()
            self._open_error = None
        except OSError as exc:
            # Retried by the send loop, unless a pinned one raises below; never sent unpinned meanwhile.
            logger.warning("RTTrPM: %s", exc)
            self._socket = None
            self._open_error = FailureCause.from_exception(exc)
        egress = self._egress
        if self._socket is None and not retry_open and egress is not None:
            raise OSError(f"RTTrPM could not open a socket pinned to {egress.iface} ({egress.address or 'no address'})")
        self._send_thread = threading.Thread(
            target=self._send_loop, args=(stop_event,), daemon=True, name="RTTrPM-Send"
        )
        self._send_thread.start()

    def stop(self) -> None:
        """Signal the send thread to stop, wait for it, then close the socket."""
        self._stop_event.set()
        if self._send_thread is not None:
            self._send_thread.join(timeout=1.0)
            if self._send_thread.is_alive():
                logger.warning("RTTrPM send thread did not stop within timeout")
            self._send_thread = None
        with self._lock:
            sock = self._socket
            self._socket = None
        if sock is not None:
            sock.close()
        self._send_health.reset()

    def set_axes(self, axes: AxisMap) -> None:
        """Map the stage frame onto these wire axes from the next packet on."""
        self._axes = axes

    def restart(self, *, host: str, port: int, fps: float, context: int, egress: Egress | None) -> None:
        """Stop, reconfigure, and restart; marker registrations survive.

        Raises ``OSError`` when a pinned socket cannot be opened. At boot
        ``start()`` leaves that to the send loop's retry, which gives a live
        apply nothing to roll back on.
        """
        self.stop()
        self._host = host
        self._port = port
        self._fps = fps
        self._context = context
        self._egress = egress
        self.start(retry_open=False)

    def bound_source_ip(self) -> str | None:
        """Address this server sends from: "" when unpinned, None when stopped or its pin failed."""
        if self._stop_event.is_set() or self._send_thread is None:
            return None
        if self._egress is None:
            return ""
        if self._socket is None:
            return None
        return self._egress.address

    def _open_socket(self) -> socket.socket:
        """A UDP socket, pinned to the configured interface when there is one."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if self._egress is not None:
            try:
                pin_socket_egress(sock, self._egress, multicast=is_multicast_host(self._host))
            except OSError:
                sock.close()
                raise
        return sock

    def __enter__(self) -> RttrpmServer:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    # -- Send loop ------------------------------------------------------------

    def _resolve_stop(self, stop_event: threading.Event | None) -> threading.Event:
        """The caller's generation event; the live one for direct calls."""
        return self._stop_event if stop_event is None else stop_event

    def _send_loop(self, stop_event: threading.Event | None = None) -> None:
        stop = self._resolve_stop(stop_event)
        # Guard against zero fps in direct constructor calls.
        fps = self._fps if self._fps > 0 else 1
        interval = 1.0 / fps
        while not stop.is_set():
            try:
                self._send_packet(stop)
            except Exception as exc:
                if not stop.is_set():
                    self._send_health.record_broken_frame(exc, self._host)
            stop.wait(interval)

    def _send_packet(self, stop_event: threading.Event | None = None) -> None:
        with self._lock:
            markers = list(self._markers.values())
        # No validity field exists, so absence is the only way to say a position
        # is no longer live; the receiver's own timeout then drops it.
        live = [m for m in markers if not is_marker_stale(m)]
        self._warn_if_withheld(len(markers) - len(live))
        markers = live
        if not markers:
            # Nothing is sent, so no send can end a failing streak.
            if not self._resolve_stop(stop_event).is_set():
                self._send_health.reset()
            return
        # A prior socket rebuild that failed leaves _socket None; retry it
        # (throttled) here so the loop can recover instead of spinning on a
        # dead None socket for the rest of the server's life.
        if self._socket is None:
            self._maybe_rebuild_socket_after_error(stop_event)
            if self._socket is None:
                # Still down: skip encoding a packet _send() would only drop.
                self._record_skipped(stop_event)
                return
        # Freeze name and position before sizing anything. The trackable module
        # is 34 octets plus the name, and the size the split budgets against is
        # read separately from the size the datagram is encoded at - a rename
        # landing between the two would put a chunk over the MTU.
        axes = self._axes
        frozen = [_FrozenMarker(marker.name, axes.to_wire(marker.sent_pos)) for marker in markers]
        pkt_id = self._next_pkt_id()
        payload = encode_rttrpm_packet(pkt_id, frozen, self._context)
        if len(payload) <= MAX_DATAGRAM_BYTES:
            self._warn_if_capped(len(markers), payload)
            self._send(payload, stop_event)
            return
        # Over the MTU. RTTrPM groups nothing across packets - a trackable is
        # complete in the packet that carries it - so one oversize packet
        # becomes several independent ones rather than needing reassembly.
        chunks = chunk_to_datagrams(
            frozen,
            lambda subset: len(encode_rttrpm_packet(pkt_id, list(subset), self._context)),
            MAX_DATAGRAM_BYTES,
        )
        for index, chunk in enumerate(chunks):
            chunk_markers = list(chunk)
            chunk_id = pkt_id if index == 0 else self._next_pkt_id()
            payload = encode_rttrpm_packet(chunk_id, chunk_markers, self._context)
            self._warn_if_capped(len(chunk_markers), payload)
            self._send(payload, stop_event)

    def _next_pkt_id(self) -> int:
        """Take the next packet sequence number. Send-thread only, like ``_pkt_id``."""
        pkt_id = self._pkt_id
        self._pkt_id = (self._pkt_id + 1) & 0xFFFFFFFF
        return pkt_id

    def _warn_if_withheld(self, withheld: int) -> None:
        """Warn once per episode while trackables are being withheld as stale.

        Withholding is silent on the wire by design, and unlike the other three
        protocols it removes the trackable entirely - without this a partial
        stall makes a marker vanish from the console with no evidence anywhere.
        Re-arms once nothing is withheld, so a recurrence is surfaced again.
        """
        if withheld <= 0:
            self._stale_warned = False
            return
        if self._stale_warned:
            return
        self._stale_warned = True
        logger.warning(
            "RTTrPM withholding %d stale trackable(s): the frame loop has stopped writing them.",
            withheld,
        )

    def _warn_if_capped(self, submitted: int, payload: bytes) -> None:
        """Warn once per cap episode when markers are dropped from a packet.

        ``numModules`` is the uint8 at offset 17. When fewer modules ship
        than were submitted, the packet was capped. Re-arms once a frame is
        no longer capped so a recurring or newly-introduced misconfiguration
        is surfaced rather than suppressed for the rest of the process.
        """
        encoded = payload[17]
        dropped = submitted - encoded
        if dropped <= 0:
            self._cap_warned = False
            return
        if self._cap_warned:
            return
        self._cap_warned = True
        logger.warning(
            "RTTrPM packet capped: dropped %d of %d markers (uint8 count / UDP size limit).",
            dropped,
            submitted,
        )

    def _record_skipped(self, stop_event: threading.Event | None) -> None:
        """Count a send skipped for want of a socket, unless its generation has stopped."""
        if not self._resolve_stop(stop_event).is_set():
            self._send_health.record_skipped(self._open_error, self._host)

    def _send(self, data: bytes, stop_event: threading.Event | None = None) -> None:
        sock = self._socket
        if sock is None:
            self._record_skipped(stop_event)
            return
        try:
            sock.sendto(data, (self._destination(), self._port))
        except OSError as exc:
            if self._resolve_stop(stop_event).is_set():
                return
            self._send_health.record_failure(exc, self._host)
            if exc.errno in _TRANSIENT_SEND_ERRNOS:
                self._maybe_rebuild_socket_after_error(stop_event)
            return
        self._send_health.record_success()

    def _destination(self) -> str:
        """The address to send to. A name being looked up again, or no longer answered, keeps its last one."""
        host = self._host
        known = self._resolved
        if known is None or known[0] != host:
            known = (host, destination_addresses(host, IPV4_RESOLVER, _RESOLVE_WAIT_S, output="RTTrPM")[0])
        elif addresses := IPV4_RESOLVER.lookup(host, 0.0).addresses:
            known = (host, addresses[0])
        self._resolved = known
        return known[1]

    def _maybe_rebuild_socket_after_error(self, stop_event: threading.Event | None = None) -> None:
        stop = self._resolve_stop(stop_event)
        with self._lock:
            if stop.is_set():
                return
            now = time.monotonic()
            if now < self._next_rebuild_at:
                return
            self._next_rebuild_at = now + _SOCKET_REBUILD_MIN_INTERVAL_SECONDS
        self._rebuild_socket_after_error(stop)

    def _rebuild_socket_after_error(self, stop_event: threading.Event | None = None) -> None:
        """Close and reopen the UDP socket after transient interface errors."""
        stop = self._resolve_stop(stop_event)
        with self._lock:
            # Decided under the lock stop() takes to null the socket, so a send
            # failing on a superseded generation can't replace the live socket.
            if stop.is_set():
                return
            old_sock = self._socket
            try:
                self._socket = self._open_socket()
                self._open_error = None
            except OSError as exc:
                logger.warning("RTTrPM: socket rebuild failed: %s", exc)
                self._socket = None
                self._open_error = FailureCause.from_exception(exc)
        if old_sock is not None:
            try:
                old_sock.close()
            except OSError:
                pass
