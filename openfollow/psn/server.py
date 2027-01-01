# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Sends PSN marker data via multicast or unicast UDP.

``PsnServer`` registers markers and broadcasts PSN data and info packets
from two background threads, retrying a socket that will not open on a
backoff and rebuilding one a transient send error broke.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import socket
import threading
from collections.abc import Callable, Iterable, Sequence
from typing import TypeVar

import multicast_expert
import pypsn

from openfollow.axes import IDENTITY, AxisMap
from openfollow.packet_chunking import MAX_DATAGRAM_BYTES, chunk_to_datagrams
from openfollow.psn.chunk_flags import clear_data_chunk_bits
from openfollow.psn.clock import psn_timestamp_usec
from openfollow.psn.marker import Marker, is_marker_stale
from openfollow.psn.viewer import VIEWER_GROUP, VIEWER_PORT, viewer_system_name
from openfollow.retry_backoff import retry_with_backoff
from openfollow.send_health import FailureCause, SendHealth

logger = logging.getLogger(__name__)

DEFAULT_MCAST_IP = "236.10.10.10"
DEFAULT_PORT = 56565

_SOCKET_RETRY_DELAY = 2.0  # seconds
# A socket thread's waits end on the stop event; this bounds an open it is in the middle of.
_SOCKET_THREAD_JOIN_TIMEOUT_S = 3.0
_FRAME_ID_WRAP = 256  # frame_id is a uint8 on the wire
_MAX_FRAME_PACKETS = 255  # frame_packet_count is a uint8 on the wire

# Data trackers and info trackers are distinct pypsn types; a frame is built the
# same way for both.
_TrackerT = TypeVar("_TrackerT", pypsn.PsnTracker, pypsn.PsnTrackerInfo)


class _Unchanged:
    """Sentinel to distinguish "unchanged" from None (which is a valid value)."""


_UNCHANGED = _Unchanged()


# Transient interface errors worth retrying (vs. fatal EACCES).
_TRANSIENT_SEND_ERRNOS: frozenset[int] = frozenset(
    {
        errno.EADDRNOTAVAIL,
        errno.ENETUNREACH,
        errno.ENETDOWN,
        errno.EHOSTDOWN,
        errno.EHOSTUNREACH,
    }
)


class PsnServer:
    """Sends PSN marker data via multicast or unicast UDP.

    Runs two background threads – one for data packets (60 fps default)
    and one for info packets (1 fps default).  Thread-safe via ``_lock``.
    With *viewer_stream* it also sends the viewer stream (:class:`PsnViewerServer`)
    on the same interface, started and stopped with it.
    """

    _LABEL = "PSN"

    def __init__(
        self,
        system_name: str = "OpenFollow",
        target_ip: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        mcast_ip: str | None = DEFAULT_MCAST_IP,
        source_ip: str = "",
        source_iface: str = "",
        data_fps: float = 60.0,
        info_fps: float = 1.0,
        clock: Callable[[], int] = psn_timestamp_usec,
        name_of: Callable[[int], str] | None = None,
        axes: AxisMap = IDENTITY,
        viewer_stream: bool = False,
    ) -> None:
        self._system_name = system_name
        self._axes = axes
        # Where a marker's name comes from, read under ``_lock`` on every add and rename;
        # it must never call back into this server.
        self._name_of = name_of
        self._target_ip = target_ip
        self._port = port
        self._mcast_ip = mcast_ip
        self._source_ip = source_ip.strip()
        self._source_iface = source_iface.strip()
        self._data_fps = data_fps
        self._info_fps = info_fps
        self._clock = clock

        self._markers: dict[int, Marker] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        # A receiver reads a gap in a stream's frame ids as a dropped frame, so
        # the two streams must not draw from one sequence.
        self._data_frame_id: int = 0
        self._info_frame_id: int = 0
        self._socket: multicast_expert.McastTxSocket | socket.socket | None = None
        # The multicast socket's (address, port): what this server's own packets carry when they loop back.
        self._source_address: tuple[str, int] | None = None
        self._exit_stack: contextlib.ExitStack = contextlib.ExitStack()
        self._data_thread: threading.Thread | None = None
        self._info_thread: threading.Thread | None = None
        self._socket_thread: threading.Thread | None = None
        self._send_health = SendHealth(self._LABEL)
        # What kept the multicast socket from opening last; names a streak a skipped send starts.
        self._open_error: FailureCause | None = None
        self._oversize_drops: int = 0
        self._viewer: PsnViewerServer | None = PsnViewerServer(self) if viewer_stream else None

    def add_marker(self, marker_id: int, name: str) -> Marker:
        """Register new marker (marker_id must be >= 1), named by ``name_of`` when the server has one.

        The name is read under the lock :meth:`rename_markers` takes, so whichever of an add
        and a concurrent rename runs second sees the newest name.
        """
        with self._lock:
            marker = Marker(marker_id, self._name_of(marker_id) if self._name_of else name, clock=self._clock)
            self._markers[marker_id] = marker
        return marker

    def rename_markers(self, marker_ids: Iterable[int]) -> None:
        """Rename the registered markers among *marker_ids* to the name ``name_of`` gives them now."""
        if self._name_of is None:
            return
        with self._lock:
            for marker_id in marker_ids:
                marker = self._markers.get(marker_id)
                if marker is not None:
                    marker.set_name(self._name_of(marker_id))

    def remove_marker(self, marker_id: int) -> None:
        """Remove a marker by ID (no-op if absent)."""
        with self._lock:
            self._markers.pop(marker_id, None)

    def get_marker(self, marker_id: int) -> Marker | None:
        """Return a marker by ID, or ``None``."""
        with self._lock:
            return self._markers.get(marker_id)

    @property
    def send_health(self) -> SendHealth:
        """Whether this server's sends are leaving, data and info packets together."""
        return self._send_health

    @property
    def viewer(self) -> PsnViewerServer | None:
        """The viewer stream this server sends beside its output, ``None`` without one."""
        return self._viewer

    def start(self, *, retry_open: bool = True) -> None:
        """Open the network socket and start send threads.

        A multicast socket that will not open is retried in the background.
        With ``retry_open=False`` it raises ``OSError`` instead, before any
        thread starts: a live apply needs a failure to roll back on, and a
        generation it tears down at once must record and log no send.
        """
        self._send_health.reset()
        # One stop signal per generation. A thread that outlived its join in
        # stop() keeps the previous, permanently-set one and exits on its next
        # check, rather than being revived by a shared event being cleared here.
        stop_event = threading.Event()
        self._stop_event = stop_event
        self._exit_stack = contextlib.ExitStack()
        if self._mcast_ip:
            if not self._try_open_multicast_socket_once(attempt=1):
                if not retry_open:
                    raise OSError(
                        f"PSN server failed to open multicast socket on "
                        f"mcast_ip={self._mcast_ip!r}, source_ip={self._source_ip!r}",
                    )
                self._socket_thread = threading.Thread(
                    target=self._retry_multicast_socket_background,
                    args=(stop_event,),
                    daemon=True,
                    name="PSN-SocketRetry",
                )
                self._socket_thread.start()
        else:
            self._socket = self._exit_stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        self._data_thread = threading.Thread(target=self._data_loop, args=(stop_event,), daemon=True, name="PSN-Data")
        self._info_thread = threading.Thread(target=self._info_loop, args=(stop_event,), daemon=True, name="PSN-Info")
        self._data_thread.start()
        self._info_thread.start()
        if self._viewer is not None:
            # Retried in the background: the output it rides along with has already opened.
            self._viewer.start_on(self._source_ip, self._source_iface)

    def bound_source_ip(self) -> str | None:
        """Address this server is sending from, or ``None`` when stopped.

        Lets the network observer tell "already bound correctly" from "needs a
        rebind" without tearing the socket down to find out - a rebind kills
        the background retry thread that recovers a boot where the multicast
        route came up late.
        """
        if self._stop_event.is_set() or self._data_thread is None:
            return None
        return self._source_ip

    def source_address(self) -> tuple[str, int] | None:
        """The (address, port) this server's multicast packets come from, ``None`` without a multicast socket."""
        return self._source_address

    def stop(self) -> None:
        """Signal threads to stop, wait for them, then close the socket."""
        self._stop_event.set()
        if self._viewer is not None:
            self._viewer.stop()
        # Stop retry thread first so it can't mutate _socket/_exit_stack after close.
        if self._socket_thread is not None:
            self._socket_thread.join(timeout=_SOCKET_THREAD_JOIN_TIMEOUT_S)
            if self._socket_thread.is_alive():
                logger.warning("PSN socket-retry thread did not stop within timeout")
            self._socket_thread = None
        # Wait for send threads before closing socket.
        if self._data_thread is not None:
            self._data_thread.join(timeout=0.5)
            if self._data_thread.is_alive():
                logger.warning("PSN data thread did not stop within timeout")
            self._data_thread = None
        if self._info_thread is not None:
            self._info_thread.join(timeout=1.5)
            if self._info_thread.is_alive():
                logger.warning("PSN info thread did not stop within timeout")
            self._info_thread = None
        # Now safe to close the socket. Null it and grab the exit stack under
        # the lock so a concurrent _handle_send_error spawn (which mutates the
        # same state under _lock) can't interleave with teardown. The join above
        # stays OUTSIDE the lock – the recovery thread takes _lock itself, so
        # holding it across the join would deadlock. Close the stack outside the
        # lock to avoid stalling a send loop on the FD close.
        with self._lock:
            self._socket = None
            self._source_address = None
            stack = self._exit_stack
        stack.close()
        self._send_health.reset()

    def rebind(
        self,
        source_ip: str,
        *,
        source_iface: str | _Unchanged = _UNCHANGED,
        mcast_ip: str | None | _Unchanged = _UNCHANGED,
    ) -> None:
        """Recreate multicast socket on new interface. Raises OSError on sync failure (live-apply requires signal)."""
        self.stop()
        self._source_ip = source_ip.strip()
        if not isinstance(source_iface, _Unchanged):
            self._source_iface = source_iface.strip()
        if not isinstance(mcast_ip, _Unchanged):
            if isinstance(mcast_ip, str):
                mcast_ip = mcast_ip.strip()
            self._mcast_ip = mcast_ip
        self.start(retry_open=False)

    def set_mcast_ip(self, mcast_ip: str) -> None:
        """Send to *mcast_ip* from the next start, without starting a stopped server."""
        self._mcast_ip = mcast_ip.strip()

    def rebind_mcast_ip(self, mcast_ip: str | None) -> None:
        """Recreate multicast socket on new multicast group (preserves source_ip)."""
        self.rebind(self._source_ip, mcast_ip=mcast_ip)

    def update_system_name(self, name: str) -> None:
        """Update system name announced in PSN info packets."""
        with self._lock:
            self._system_name = name

    def set_axes(self, axes: AxisMap) -> None:
        """Map the stage frame onto these wire axes from the next data packet on."""
        self._axes = axes

    def __enter__(self) -> PsnServer:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    def _resolve_stop(self, stop_event: threading.Event | None) -> threading.Event:
        """The caller's generation event; the live one for direct calls."""
        return self._stop_event if stop_event is None else stop_event

    # -- Socket helpers -------------------------------------------------------

    def _try_open_multicast_socket_once(self, attempt: int, stop_event: threading.Event | None = None) -> bool:
        """Attempt to create the multicast TX socket once. Returns True on success."""
        mcast_ip = self._mcast_ip
        if not mcast_ip:  # pragma: no cover
            return False
        from openfollow.net_utils import multicast_tx_socket

        staging = contextlib.ExitStack()
        try:
            sock = multicast_tx_socket([mcast_ip], self._source_iface, self._source_ip)
            opened = staging.enter_context(sock)
            source_address = opened.getsockname()[:2]
        except Exception as exc:
            staging.close()
            logger.warning("%s multicast socket failed (attempt %d): %s", self._LABEL, attempt, exc)
            if not self._resolve_stop(stop_event).is_set():
                self._open_error = FailureCause.from_exception(exc)
            return False
        # The open runs off the lock so a retry on a flapping NIC can't stall the
        # send loops or stop(); only the hand-over is locked, which is what pairs
        # with stop()'s teardown. A socket thread from a superseded generation
        # must not hand the live one a socket bound to the interface it just left.
        with self._lock:
            if not self._resolve_stop(stop_event).is_set():
                self._socket = opened
                self._source_address = source_address
                self._open_error = None
                self._exit_stack.push(staging.pop_all())
                return True
            stale = staging.pop_all()
        stale.close()
        return False

    def _retry_multicast_socket_background(self, stop_event: threading.Event | None = None) -> None:
        """Retry the socket start() could not open, on a backoff, until it opens or the generation stops."""
        stop = self._resolve_stop(stop_event)
        attempt = retry_with_backoff(
            lambda number: self._try_open_multicast_socket_once(attempt=number, stop_event=stop), stop, first=2
        )
        if attempt is not None:
            logger.info("%s multicast socket connected on retry %d.", self._LABEL, attempt)

    def _recover_multicast_socket_background(self, stop_event: threading.Event | None = None) -> None:
        """Recover multicast socket after transient send failure (unbounded until stop_event)."""
        stop = self._resolve_stop(stop_event)
        attempt = 0
        while not stop.is_set():
            attempt += 1
            stop.wait(_SOCKET_RETRY_DELAY)
            if stop.is_set():
                return
            if self._try_open_multicast_socket_once(attempt=attempt, stop_event=stop):
                # Not a recovery: only sends that keep succeeding are (see SendHealth).
                logger.debug("PSN multicast socket reopened on attempt %d.", attempt)
                return

    def _handle_send_error(self, exc: OSError, stop_event: threading.Event | None = None) -> None:
        """On transient interface error, rebuild socket in background."""
        # Once stopping, teardown owns the socket/exit-stack lifecycle: a recovery
        # thread spawned here would be orphaned (stop() already joined+nulled the
        # socket thread) and could leak an FD racing stop()'s stack close.
        # A send that fails on a superseded generation is judged by its own
        # event, so a dying survivor can't tear down the live socket.
        stop = self._resolve_stop(stop_event)
        if stop.is_set():
            return
        if exc.errno not in _TRANSIENT_SEND_ERRNOS:
            return
        # Unicast mode needs no socket rebuild; just retry next send.
        if not self._mcast_ip:
            return
        # Lock prevents multiple recovery threads on concurrent send failures.
        with self._lock:
            # Re-check under the lock: stop() sets the event before tearing the
            # socket/exit-stack down, so once it's set no recovery thread is
            # spawned – spawn and teardown observe one consistent stop state
            # rather than relying on the recovery loop's own stop-check.
            if stop.is_set():
                return
            if self._socket_thread is not None and self._socket_thread.is_alive():
                return
            # Tear down broken socket before spawning recovery thread.
            old_stack = self._exit_stack
            self._socket = None
            self._source_address = None
            self._exit_stack = contextlib.ExitStack()
            self._socket_thread = threading.Thread(
                target=self._recover_multicast_socket_background,
                args=(stop,),
                daemon=True,
                name="PSN-SocketRecover",
            )
            self._socket_thread.start()
        # Close old stack outside lock to avoid stalling send loops.
        try:
            old_stack.close()
        except Exception:
            logger.exception("PSN: closing stale socket stack failed")

    # -- Send loops -----------------------------------------------------------

    def _data_loop(self, stop_event: threading.Event | None = None) -> None:
        stop = self._resolve_stop(stop_event)
        interval = 1.0 / self._data_fps
        while not stop.is_set():
            try:
                self._send_data_packet(stop)
            except Exception as exc:
                if not stop.is_set():
                    self._send_health.record_broken_frame(exc, self._mcast_ip or self._target_ip)
            stop.wait(interval)

    def _info_loop(self, stop_event: threading.Event | None = None) -> None:
        stop = self._resolve_stop(stop_event)
        interval = 1.0 / self._info_fps
        while not stop.is_set():
            try:
                self._send_info_packet(stop)
            except Exception as exc:
                if not stop.is_set():
                    self._send_health.record_broken_frame(exc, self._mcast_ip or self._target_ip)
            stop.wait(interval)

    def _make_psn_info(self, frame_id: int, timestamp: int, packet_count: int) -> pypsn.PsnInfo:
        """Build the header shared by every packet of one frame."""
        return pypsn.PsnInfo(
            timestamp=timestamp,
            version_high=2,
            version_low=0,
            frame_id=frame_id,
            packet_count=packet_count,
        )

    def _next_data_frame_id(self) -> int:
        """Take the next data-stream frame id, advancing that stream's counter."""
        with self._lock:
            frame_id = self._data_frame_id
            self._data_frame_id = (self._data_frame_id + 1) % _FRAME_ID_WRAP
        return frame_id

    def _next_info_frame_id(self) -> int:
        """Take the next info-stream frame id, advancing that stream's counter."""
        with self._lock:
            frame_id = self._info_frame_id
            self._info_frame_id = (self._info_frame_id + 1) % _FRAME_ID_WRAP
        return frame_id

    def _send_frame(
        self,
        frame_id: int,
        trackers: Sequence[_TrackerT],
        encode: Callable[[pypsn.PsnInfo, Sequence[_TrackerT]], bytes],
        stop_event: threading.Event | None,
    ) -> None:
        """Send one frame, split across packets when it exceeds the MTU.

        Every packet of a split frame repeats one frame id and one timestamp,
        and declares the whole frame's packet count – that triple is what a
        receiver buffers a frame's trackers on until it has them all.
        """
        timestamp = self._clock()
        # Header fields are fixed-width, so this one also sizes the chunks below.
        single_header = self._make_psn_info(frame_id, timestamp, 1)
        single = encode(single_header, trackers)
        if len(single) <= MAX_DATAGRAM_BYTES:
            self._send(clear_data_chunk_bits(single), stop_event)
            return
        chunks = chunk_to_datagrams(
            trackers,
            lambda subset: len(encode(single_header, subset)),
            MAX_DATAGRAM_BYTES,
        )
        if len(chunks) > _MAX_FRAME_PACKETS:
            # packet_count is a uint8, so a frame past this many packets cannot
            # describe itself and struct.pack would kill the send thread. Only
            # reachable in the thousands of markers; drop the tail rather than
            # the stream, and throttle like the send-error path.
            with self._lock:
                self._oversize_drops += 1
                drops = self._oversize_drops
            if drops <= 5 or drops % 100 == 0:
                logger.warning(
                    "PSN frame needs %d packets, capped at %d (%d drops) – markers beyond the cap are not sent",
                    len(chunks),
                    _MAX_FRAME_PACKETS,
                    drops,
                )
            chunks = chunks[:_MAX_FRAME_PACKETS]
        header = self._make_psn_info(frame_id, timestamp, len(chunks))
        for chunk in chunks:
            self._send(clear_data_chunk_bits(encode(header, chunk)), stop_event)

    def _snapshot_markers(self) -> list[Marker]:
        """Return a consistent copy of the marker list under the lock."""
        with self._lock:
            return list(self._markers.values())

    def _snapshot_info(self) -> tuple[str, list[Marker]]:
        """Return the announced name and the marker list from one lock hold."""
        with self._lock:
            return self._system_name, list(self._markers.values())

    def _send_data_packet(self, stop_event: threading.Event | None = None) -> None:
        markers = self._snapshot_markers()
        if not markers:
            # Nothing is sent, so no send can end a failing streak.
            if not self._resolve_stop(stop_event).is_set():
                self._send_health.reset()
            return
        # PSN spec uses "trackers" field name; internally called markers.
        # Snapshot the trackers before stamping the header: a marker written in
        # between would otherwise carry a timestamp ahead of the header it ships
        # in, which underflows a receiver computing age as unsigned.
        # A marker the frame loop has stopped writing publishes STATUS as
        # invalid: this thread keeps transmitting at full rate regardless, so
        # validity is the only field that can say the position is no longer live.
        trackers = [self._data_tracker(t) for t in markers]

        def encode(info: pypsn.PsnInfo, chunk: Sequence[pypsn.PsnTracker]) -> bytes:
            payload: bytes = pypsn.prepare_psn_data_packet_bytes(pypsn.PsnDataPacket(info=info, trackers=list(chunk)))
            return payload

        self._send_frame(self._next_data_frame_id(), trackers, encode, stop_event)

    def _data_tracker(self, marker: Marker) -> pypsn.PsnTracker:
        return marker.to_psn_marker(stale=is_marker_stale(marker), axes=self._axes)

    def _send_info_packet(self, stop_event: threading.Event | None = None) -> None:
        name, markers = self._snapshot_info()
        if not markers:
            return
        trackers = [t.to_psn_marker_info() for t in markers]

        def encode(info: pypsn.PsnInfo, chunk: Sequence[pypsn.PsnTrackerInfo]) -> bytes:
            packet = pypsn.PsnInfoPacket(info=info, name=name, trackers=list(chunk))
            payload: bytes = pypsn.prepare_psn_info_packet_bytes(packet)
            return payload

        self._send_frame(self._next_info_frame_id(), trackers, encode, stop_event)

    def _send(self, data: bytes, stop_event: threading.Event | None = None) -> None:
        # Deliberately unlocked: locking would serialise every datagram behind
        # the socket hand-over. A send racing teardown sends, returns, or fails.
        sock = self._socket
        dest = self._mcast_ip if self._mcast_ip else self._target_ip
        if sock is None:
            if not self._resolve_stop(stop_event).is_set():
                self._send_health.record_skipped(self._open_error, dest)
            return
        try:
            sock.sendto(data, (dest, self._port))
        except OSError as exc:
            if self._resolve_stop(stop_event).is_set():
                # A survivor of stop(): the record belongs to the next generation.
                return
            self._send_health.record_failure(exc, dest)
            # Rebuild socket on transient interface errors.
            self._handle_send_error(exc, stop_event)
            return
        self._send_health.record_success()


class PsnViewerServer(PsnServer):
    """Sends the viewer stream: *source*'s markers and name, on the viewer group and port.

    Position is what *source* sends, target position the operator position, both
    in the stage frame. Started and stopped by *source*, on its interface.
    """

    _LABEL = "PSN viewer stream"

    def __init__(self, source: PsnServer) -> None:
        super().__init__(
            mcast_ip=VIEWER_GROUP,
            port=VIEWER_PORT,
            data_fps=source._data_fps,
            info_fps=source._info_fps,
            clock=source._clock,
        )
        self._source = source

    def start_on(self, source_ip: str, source_iface: str) -> None:
        """Start on *source*'s interface, retrying a socket that will not open in the background."""
        self._source_ip = source_ip
        self._source_iface = source_iface
        self.start()

    def _snapshot_markers(self) -> list[Marker]:
        return self._source._snapshot_markers()

    def _snapshot_info(self) -> tuple[str, list[Marker]]:
        name, markers = self._source._snapshot_info()
        return viewer_system_name(name), markers

    def _data_tracker(self, marker: Marker) -> pypsn.PsnTracker:
        return marker.to_viewer_tracker(stale=is_marker_stale(marker))
