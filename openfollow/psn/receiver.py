# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Receives PSN marker data via multicast and maintains per-marker state.

``PsnReceiver`` runs a background thread (``_RobustReceiver``) that parses
incoming PSN packets and ignores locally-controlled marker IDs. A tracker's
speed is the sender's vector while that sender is publishing one; otherwise it
is derived from position deltas.
"""

from __future__ import annotations

import functools
import logging
import math
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import pypsn

from openfollow.axes import IDENTITY, AxisMap
from openfollow.net_utils import join_multicast_group_on_iface
from openfollow.psn.marker import MARKER_STALE_AFTER_S, Marker
from openfollow.psn.viewer import VIEWER_GROUP, VIEWER_PORT
from openfollow.receive_gate import ReceiveGate
from openfollow.retry_backoff import retry_with_backoff

logger = logging.getLogger(__name__)


class _RobustReceiver(pypsn.Receiver):  # type: ignore[misc]
    """pypsn.Receiver with proper exception handling and a prompt stop.

    The upstream implementation prints socket timeouts to stdout, runs
    parse_psn_packet/callback outside the try/except, and its stop waits out a
    2 s read. This subclass reads through a :class:`ReceiveGate`, so a stop
    from the main loop returns at once.
    """

    def __init__(
        self,
        callback: Callable[..., None],
        ip_addr: str,
        mcast_port: int,
        iface: str = "",
        own_source: Callable[[], tuple[str, int] | None] = lambda: None,
        group: str = "",
    ) -> None:
        self._own_source = own_source
        group = group or DEFAULT_GROUP
        if iface or group != DEFAULT_GROUP:
            # pypsn joins only the standard group, by address; a pinned interface is joined by index.
            threading.Thread.__init__(self)
            self.callback = callback
            self.socket = _pinned_socket(ip_addr, mcast_port, iface, group)
        else:
            super().__init__(callback=callback, ip_addr=ip_addr, mcast_port=mcast_port)
        self._gate: ReceiveGate | None = None

    # Only a callback that hangs can hold this up: the gate ends the wait itself.
    _JOIN_TIMEOUT_S = 1.0

    def start(self) -> None:
        """Start the receive thread; on failure release the gate and the socket, then raise."""
        if self.socket is None:
            return  # pypsn opened none: there is nothing to read
        try:
            # Read only once the gate reports data, so a read never blocks.
            self.socket.setblocking(False)
            self._gate = ReceiveGate(self.socket)
            super().start()
        except BaseException:
            gate, self._gate = self._gate, None
            if gate is not None:
                gate.close()
            self.socket.close()
            raise

    def stop(self) -> None:
        """End the loop and close the socket, releasing its membership. Never waits on a read."""
        if self._gate is not None:
            self._gate.stop()
            self.join(timeout=self._JOIN_TIMEOUT_S)
            if self.is_alive():
                logger.warning("PSN receiver thread did not stop within %.0fs", self._JOIN_TIMEOUT_S)
        if self.socket is not None:
            try:
                self.socket.close()
            except OSError:
                pass

    def run(self) -> None:
        gate = self._gate
        if gate is None:
            return
        try:
            self._receive(gate)
        finally:
            gate.close()

    def _receive(self, gate: ReceiveGate) -> None:
        while gate.wait():
            try:
                # Max UDP payload: a PSN data packet exceeds 1500 B at ~15
                # trackers, and a short read truncates the tail → struct.error →
                # the whole frame is dropped. Size to the largest datagram.
                data, addr = self.socket.recvfrom(65535)
            except BlockingIOError:
                continue  # readiness without a datagram
            except OSError:
                logger.debug("PSN recv socket error", exc_info=True)
                continue
            except Exception:
                logger.debug("PSN recv unexpected error", exc_info=True)
                continue
            # This station's own output, looped back: dropped before it is decoded.
            if addr[:2] == self._own_source():
                continue

            try:
                psn_data = pypsn.parse_psn_packet(data)
                # The sender's address, so speed handling can tell two stations
                # publishing the same tracker id apart.
                self.callback(psn_data, addr[0])
            except Exception:
                logger.debug("PSN parse/callback error", exc_info=True)


DEFAULT_PORT = 56565
DEFAULT_GROUP = "236.10.10.10"


def _pinned_socket(ip_addr: str, port: int, iface: str, group: str = DEFAULT_GROUP) -> socket.socket:
    """pypsn's POSIX receive socket, with *group* joined on *iface* by index."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((group, port))
        join_multicast_group_on_iface(sock, group, ip_addr, iface)
    except OSError:
        sock.close()
        raise
    return sock


# Evict markers whose last packet aged well past the 2 s online window so an
# enumerated / abandoned tracker_id (1–65535, untrusted wire data) can't keep a
# Marker (+ its lock) and its per-id bookkeeping entries alive for the whole
# process lifetime. A returning marker is re-created on its next packet.
MARKER_TTL_S = 60.0
_EVICT_SWEEP_INTERVAL_S = 5.0  # throttle the sweep so a packet flood can't make it hot
_INVALID_STATUS = 0.0  # what a tracker's validity reads as when the sender publishes none


class PsnReceiver:
    """Receives PSN marker data via multicast and maintains marker states.

    Marker IDs listed in *ignore_ids* are not updated from the network; use
    this to exclude locally-controlled markers so received loopback packets
    do not overwrite their positions.

    *source_ip* binds the multicast socket to a specific network interface.
    Leave empty to listen on all interfaces (default behaviour). *source_iface*
    names that interface, so the membership is taken on it by index. *group* is
    the multicast group it listens on, and the only one it hears.
    While not *enabled* (the PSN input feature is off) it never binds.
    With *viewer_stream* it also reads the viewer stream (:class:`PsnViewerReceiver`)
    on the same interface, started and stopped with it; *viewer_own_source* is
    where this station's own viewer stream comes from.
    """

    def __init__(
        self,
        port: int = DEFAULT_PORT,
        ignore_ids: list[int] | None = None,
        source_ip: str = "",
        source_iface: str = "",
        *,
        group: str = DEFAULT_GROUP,
        enabled: bool = True,
        own_source: Callable[[], tuple[str, int] | None] = lambda: None,
        axes: AxisMap = IDENTITY,
        viewer_stream: bool = False,
        viewer_own_source: Callable[[], tuple[str, int] | None] = lambda: None,
    ) -> None:
        self._port = port
        # The station's PSN axis setting, undone on everything received.
        self._axes = axes
        # Where this station's own PSN output comes from, read per packet.
        self._own_source = own_source
        self._enabled = enabled
        # Strip whitespace; empty/whitespace-only → listen on all interfaces.
        self._source_ip = source_ip.strip()
        self._source_iface = source_iface.strip()
        self._group = group.strip()
        self._lock = threading.Lock()
        self._ignore_ids: set[int] = set(ignore_ids or [])
        self._markers: dict[int, Marker] = {}
        self._last_seen: dict[int, float] = {}
        self._last_pos: dict[int, tuple[float, float, float]] = {}
        # Per tracker, the address of the sender last seen publishing a
        # non-zero speed for it. Only that sender's vectors are stored verbatim.
        self._wire_speed_sender: dict[int, str] = {}
        self._last_evict_sweep: float = 0.0
        self._receiver: pypsn.Receiver | None = None
        # The running receive thread's token; a packet carrying any other is dropped.
        self._generation: object | None = None
        self._viewer = PsnViewerReceiver(own_source=viewer_own_source) if viewer_stream else None

    @property
    def enabled(self) -> bool:
        """Whether the receiver may listen at all."""
        return self._enabled

    def set_axes(self, axes: AxisMap) -> None:
        """Read every tracker received from now on through these wire axes."""
        with self._lock:
            self._axes = axes
            # A speed derived across the change would span two frames.
            self._last_pos.clear()

    def set_enabled(self, enabled: bool) -> None:
        """Allow or forbid listening; forbidding stops it and forgets every received marker."""
        self._enabled = enabled
        if enabled:
            return
        self.stop()
        with self._lock:
            self._markers.clear()
            self._last_seen.clear()
            self._last_pos.clear()
            self._wire_speed_sender.clear()

    def start(self) -> None:
        """Begin listening for PSN packets on the multicast group; a no-op while not enabled."""
        if not self._enabled:
            return
        generation = object()
        try:
            receiver = _RobustReceiver(
                callback=functools.partial(self._on_packet, generation=generation),
                ip_addr=self._source_ip or "0.0.0.0",
                mcast_port=self._port,
                iface=self._source_iface,
                own_source=self._own_source,
                group=self._group,
            )
        except OSError as exc:
            logger.error(
                "PSN receiver socket failed on group %s: %s. PSN input disabled – check your network interface IP.",
                self._group,
                exc,
            )
            return
        receiver.daemon = True
        try:
            receiver.start()
        except (OSError, RuntimeError) as exc:
            # A full fd table or thread table; the receiver has released its socket.
            logger.error("PSN receiver could not start: %s. PSN input disabled.", exc)
            return
        with self._lock:
            self._generation = generation
            ignore_ids = set(self._ignore_ids)
        self._receiver = receiver
        if self._viewer is not None:
            self._viewer.set_ignore_ids(ignore_ids)
            self._viewer.start(self._source_ip, self._source_iface)

    def stop(self) -> None:
        """Stop listening and release the receiver thread."""
        with self._lock:
            self._generation = None
        if self._viewer is not None:
            self._viewer.stop()
        if self._receiver is not None:
            self._receiver.stop()
            self._receiver = None

    def bound_source_ip(self) -> str | None:
        """Address this receiver is joined on, or ``None`` when stopped."""
        if self._receiver is None:
            return None
        return self._source_ip

    @property
    def group(self) -> str:
        """The multicast group this receiver listens on, or will once started."""
        return self._group

    def set_group(self, group: str) -> None:
        """Listen on *group* from the next start, without starting a stopped receiver."""
        self._group = group.strip()

    def rebind(self, source_ip: str, *, source_iface: str | None = None, group: str | None = None) -> None:
        """Recreate socket on a new interface or group; raises on failure. ``None`` keeps the name or the group.

        While not enabled it only records them.
        """
        self.stop()
        # Strip whitespace same as __init__.
        self._source_ip = source_ip.strip()
        if source_iface is not None:
            self._source_iface = source_iface.strip()
        if group is not None:
            self.set_group(group)
        if not self._enabled:
            return
        self.start()
        if self._receiver is None:
            raise OSError(
                f"PSN receiver failed to bind to source_ip={self._source_ip!r}",
            )

    def get_marker(self, marker_id: int) -> Marker | None:
        """Return a received marker by ID, or ``None`` once it has been silent past the TTL."""
        with self._lock:
            # Swept on read too: this station's own packets are never decoded,
            # so with no peer left sending, no packet would ever sweep.
            self._sweep_if_due_locked(time.monotonic())
            return self._markers.get(marker_id)

    def is_marker_online(self, marker_id: int, timeout: float = 2.0) -> bool:
        """Return True if a packet for this marker was received within *timeout* seconds."""
        with self._lock:
            last = self._last_seen.get(marker_id)
        return last is not None and (time.monotonic() - last) < timeout

    def set_ignore_ids(self, ignore_ids: set[int]) -> None:
        """This station's controlled markers: not updated from the network, and what was received is forgotten."""
        with self._lock:
            self._ignore_ids = set(ignore_ids)
            for marker_id in self._ignore_ids:
                self._markers.pop(marker_id, None)
                self._last_seen.pop(marker_id, None)
                self._last_pos.pop(marker_id, None)
                self._wire_speed_sender.pop(marker_id, None)
        if self._viewer is not None:
            self._viewer.set_ignore_ids(ignore_ids)

    def viewer_positions(self, marker_id: int, source: str) -> ViewerPositions | None:
        """The viewer stream's live positions of *marker_id* from the station at *source*, or ``None``."""
        if self._viewer is None:
            return None
        return self._viewer.positions(marker_id, source)

    def _on_packet(self, data: object, sender: str = "", *, generation: object | None = None) -> None:
        """Callback invoked by pypsn on each received packet.

        *sender* is the source address of the datagram; it scopes the wire-speed
        decision to one station so a second station publishing the same tracker
        id cannot claim the first one's trust. *generation* is the receive
        thread's token: once that thread is stopped its packets are dropped, so
        nothing it read lands after :meth:`stop` returns.
        """
        try:
            if not isinstance(data, pypsn.PsnDataPacket):
                return
            # Acquire lock once for the entire batch of marker updates.
            with self._lock:
                if generation is not None and generation is not self._generation:
                    return
                # ``data.trackers`` and ``t.tracker_id`` are pypsn's
                # wire-protocol-derived names; our domain layer
                # translates them into Marker instances at this seam.
                # One read for the whole packet: all trackers in a packet arrive
                # together, so they share an arrival time. Local and monotonic -
                # not comparable to the sender-timed stamp the marker carries.
                now = time.monotonic()
                self._sweep_if_due_locked(now)
                axes = self._axes
                for t in data.trackers:
                    # tracker_id 0 is the reserved "ignored" id on the PSN wire;
                    # Marker(0) raises, which would abort the loop and drop every
                    # later tracker in this frame. The isinstance guard keeps a
                    # non-int id (latent if pypsn's parser is ever swapped) from
                    # raising on the ``< 1`` compare and dropping the rest of the
                    # frame. Skip both before constructing.
                    if (
                        t.pos is None
                        or not isinstance(t.tracker_id, int)
                        or t.tracker_id < 1
                        or t.tracker_id in self._ignore_ids
                    ):
                        continue
                    if t.tracker_id not in self._markers:
                        self._markers[t.tracker_id] = Marker(t.tracker_id, f"Marker {t.tracker_id}", remote=True)
                    tid = t.tracker_id
                    new_pos = axes.from_wire((t.pos.x, t.pos.y, t.pos.z))
                    wire = t.speed
                    if wire is not None and (wire.x != 0.0 or wire.y != 0.0 or wire.z != 0.0):
                        self._wire_speed_sender[tid] = sender
                    speed: tuple[float, float, float] | None = None
                    if wire is not None and self._wire_speed_sender.get(tid) == sender:
                        # This sender publishes speed for this tracker, so its
                        # vector is taken verbatim, exact zeros included: a marker
                        # it holds still reports zero. Both conditions are per
                        # packet - a frame that omits the speed chunk, or one from
                        # a second station on the same tracker id, derives instead
                        # of freezing on a vector nobody is refreshing.
                        speed = axes.from_wire((wire.x, wire.y, wire.z))
                    else:
                        # No speed to trust: derive it from the position delta,
                        # only when moving, so the last known speed stays visible
                        # between bursts.
                        prev_pos = self._last_pos.get(tid)
                        prev_t = self._last_seen.get(tid)
                        if prev_pos is not None and prev_t is not None:
                            dt = now - prev_t
                            if 0.001 < dt < 1.0:
                                dx = new_pos[0] - prev_pos[0]
                                dy = new_pos[1] - prev_pos[1]
                                dz = new_pos[2] - prev_pos[2]
                                if dx != 0.0 or dy != 0.0 or dz != 0.0:
                                    speed = (dx / dt, dy / dt, dz / dt)
                    # The sender's own timestamp and status, normalised but never
                    # fabricated; absent fields default rather than abort the frame.
                    self._markers[tid].apply_remote(
                        new_pos,
                        speed,
                        timestamp=getattr(t, "timestamp", 0),
                        status=getattr(t, "status", _INVALID_STATUS),
                    )
                    self._last_pos[tid] = new_pos
                    self._last_seen[tid] = now
        except Exception:
            logger.debug("Malformed PSN packet ignored", exc_info=True)

    def _sweep_if_due_locked(self, now: float) -> None:
        """Evict stale markers at most every ``_EVICT_SWEEP_INTERVAL_S``. Caller holds ``_lock``."""
        if now - self._last_evict_sweep >= _EVICT_SWEEP_INTERVAL_S:
            self._last_evict_sweep = now
            self._evict_stale_markers_locked(now)

    def _evict_stale_markers_locked(self, now: float) -> None:
        """Drop markers silent longer than ``MARKER_TTL_S``. Caller holds ``_lock``."""
        stale = [tid for tid, seen in self._last_seen.items() if (now - seen) > MARKER_TTL_S]
        for tid in stale:
            self._markers.pop(tid, None)
            self._last_seen.pop(tid, None)
            self._last_pos.pop(tid, None)
            self._wire_speed_sender.pop(tid, None)


Vec3 = tuple[float, float, float]
# A flood of (sender, id) pairs is refused past this many live entries.
_VIEWER_MAX_ENTRIES = 1024


@dataclass(frozen=True)
class ViewerPositions:
    """One viewer-stream tracker: what its station sends, and where its operator steers it."""

    output: Vec3
    operator: Vec3


class PsnViewerReceiver:
    """Reads the viewer stream, keeping each sender's latest positions per marker for 1 s.

    Keyed by the datagram's source address, the address the sender's catalog
    beacon comes from, so a tracker is only ever read as that station's. Status
    0.0 (stale at the sender) drops the entry. Stage frame: no axes apply.
    """

    def __init__(
        self,
        *,
        own_source: Callable[[], tuple[str, int] | None] = lambda: None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._own_source = own_source
        self._clock = clock
        self._lock = threading.Lock()
        self._ignore_ids: set[int] = set()
        self._entries: dict[tuple[str, int], tuple[ViewerPositions, float]] = {}
        self._last_sweep = -math.inf
        self._receiver: _RobustReceiver | None = None
        self._generation: object | None = None
        self._stop_event = threading.Event()
        self._retry_thread: threading.Thread | None = None

    def start(self, source_ip: str, source_iface: str) -> None:
        """Join the viewer group on the station interface, retrying a refused join on a backoff until stopped."""
        stop = threading.Event()
        self._stop_event = stop
        if self._join(source_ip, source_iface, stop, attempt=1):
            return
        retry = threading.Thread(
            target=retry_with_backoff,
            args=(lambda number: self._join(source_ip, source_iface, stop, attempt=number), stop),
            kwargs={"first": 2},
            daemon=True,
            name="PSN-ViewerJoin",
        )
        try:
            retry.start()
        except RuntimeError as exc:
            logger.warning("PSN viewer stream join will not be retried: %s", exc)
            return
        self._retry_thread = retry

    def stop(self) -> None:
        """Leave the group and forget every entry."""
        self._stop_event.set()
        retry, self._retry_thread = self._retry_thread, None
        if retry is not None:
            retry.join(timeout=_RobustReceiver._JOIN_TIMEOUT_S)
        with self._lock:
            self._generation = None
            self._entries.clear()
            receiver, self._receiver = self._receiver, None
        if receiver is not None:
            receiver.stop()

    def _join(self, source_ip: str, source_iface: str, stop: threading.Event, *, attempt: int) -> bool:
        """One join; True once joined or stopped."""
        generation = object()
        try:
            receiver = _RobustReceiver(
                callback=functools.partial(self._on_packet, generation=generation),
                ip_addr=source_ip or "0.0.0.0",
                mcast_port=VIEWER_PORT,
                iface=source_iface,
                own_source=self._own_source,
                group=VIEWER_GROUP,
            )
            receiver.daemon = True
            receiver.start()
        except (OSError, RuntimeError) as exc:
            if not stop.is_set():
                logger.warning("PSN viewer stream not joined (attempt %d): %s", attempt, exc)
            return False
        with self._lock:
            # A join that outlived its generation's stop must not hand over its socket.
            superseded = stop.is_set()
            if not superseded:
                self._generation = generation
                self._receiver = receiver
        if superseded:
            receiver.stop()
        elif attempt > 1:
            logger.info("PSN viewer stream joined on retry %d.", attempt)
        return True

    def set_ignore_ids(self, ignore_ids: set[int]) -> None:
        """This station's controlled markers: never read from the stream."""
        with self._lock:
            self._ignore_ids = set(ignore_ids)
            for key in [key for key in self._entries if key[1] in self._ignore_ids]:
                del self._entries[key]

    def positions(self, marker_id: int, source: str) -> ViewerPositions | None:
        """*marker_id*'s positions from the station at *source*, ``None`` when it sent none in the last second."""
        with self._lock:
            entry = self._entries.get((source, marker_id))
        if entry is None or self._clock() - entry[1] >= MARKER_STALE_AFTER_S:
            return None
        return entry[0]

    def _on_packet(self, data: object, sender: str = "", *, generation: object | None = None) -> None:
        if not isinstance(data, pypsn.PsnDataPacket):
            return
        try:
            now = self._clock()
            with self._lock:
                if generation is not None and generation is not self._generation:
                    return
                if now - self._last_sweep >= MARKER_STALE_AFTER_S:
                    self._last_sweep = now
                    for key in [key for key, (_, seen) in self._entries.items() if now - seen >= MARKER_STALE_AFTER_S]:
                        del self._entries[key]
                for tracker in data.trackers:
                    tid = tracker.tracker_id
                    if not isinstance(tid, int) or isinstance(tid, bool) or tid < 1 or tid in self._ignore_ids:
                        continue
                    key = (sender, tid)
                    positions = _viewer_positions(tracker)
                    if positions is None:
                        self._entries.pop(key, None)
                    elif key in self._entries or len(self._entries) < _VIEWER_MAX_ENTRIES:
                        self._entries[key] = (positions, now)
        except Exception:
            logger.debug("Malformed PSN viewer packet ignored", exc_info=True)


def _viewer_positions(tracker: pypsn.PsnTracker) -> ViewerPositions | None:
    """A live tracker's two positions; ``None`` for one stale at its sender, or missing or non-finite values."""
    try:
        status = float(getattr(tracker, "status", 0.0))
    except (TypeError, ValueError):
        return None
    if not status > 0.0:
        return None
    pos, target = tracker.pos, tracker.trgtpos
    if pos is None or target is None:
        return None
    output = (float(pos.x), float(pos.y), float(pos.z))
    operator = (float(target.x), float(target.y), float(target.z))
    if not all(math.isfinite(value) for value in (*output, *operator)):
        return None
    return ViewerPositions(output, operator)
