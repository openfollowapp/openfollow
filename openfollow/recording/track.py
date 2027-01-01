"""The marker track written beside each recorded video file, one JSON line per frame."""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openfollow.configuration import feature_on
from openfollow.recording import sync

if TYPE_CHECKING:
    from openfollow.marker_catalog.sync import ControlValues

logger = logging.getLogger(__name__)

Vec3 = tuple[float, float, float]

# Rows waiting for the writer; past this a row is dropped and counted, never blocking the stream.
_QUEUE_ROWS = 600
# How often an idle writer looks whether it was closed.
_POLL_S = 0.05


@dataclass(frozen=True)
class ControlledMarker:
    marker_id: int
    pos: Vec3
    sent: Vec3
    speed: Vec3
    status: float
    profile: str = "off"


@dataclass(frozen=True)
class ReceivedMarker:
    marker_id: int
    pos: Vec3
    speed: Vec3
    online: bool
    # Where its one controlling station's operator steers it, while that station's viewer stream says.
    operator: Vec3 | None = None
    # The profile its one controlling station's catalog beacon names.
    profile: str | None = None


@dataclass(frozen=True)
class MarkerSnapshot:
    controlled: tuple[ControlledMarker, ...] = ()
    received: tuple[ReceivedMarker, ...] = ()


EMPTY_SNAPSHOT = MarkerSnapshot()


def marker_snapshot(
    app: Any,
    remote_controllers: Mapping[int, str] | None = None,
    remote_values: Mapping[int, ControlValues] | None = None,
) -> MarkerSnapshot:
    """The markers this station controls and the ones it receives, as they are this frame.

    ``remote_controllers`` maps each received marker exactly one peer controls to that peer's address,
    ``remote_values`` to the control values that peer's beacon sent, as the marker's card reads them.
    """
    cfg = app._config
    profiles = cfg.marker_prediction_profiles if feature_on(cfg, "output_prediction") else {}
    controlled: list[ControlledMarker] = []
    controlled_ids = set(app._controlled_ids)
    server = app._server
    if server is not None:
        for marker_id in sorted(controlled_ids):
            marker = server.get_marker(marker_id)
            if marker is None:
                continue
            controlled.append(
                ControlledMarker(
                    marker_id,
                    marker.pos,
                    marker.sent_pos,
                    marker.speed,
                    marker.status,
                    profiles.get(marker_id, "off"),
                )
            )
    received: list[ReceivedMarker] = []
    psn_receiver = app._psn_receiver
    if psn_receiver is not None:
        for marker_id in sorted(set(app._viewer_ids) - controlled_ids):
            marker = psn_receiver.get_marker(marker_id)
            if marker is None:
                continue
            source = remote_controllers.get(marker_id) if remote_controllers else None
            remote = psn_receiver.viewer_positions(marker_id, source) if source else None
            values = remote_values.get(marker_id) if remote_values else None
            received.append(
                ReceivedMarker(
                    marker_id,
                    marker.pos,
                    marker.speed,
                    bool(psn_receiver.is_marker_online(marker_id)),
                    None if remote is None else remote.operator,
                    None if values is None else values.profile,
                )
            )
    return MarkerSnapshot(tuple(controlled), tuple(received))


def _vec(v: Vec3) -> list[float]:
    return [round(float(c), 4) for c in v]


def track_row(pts_s: float, t_s: float, wall: datetime | None, snapshot: MarkerSnapshot) -> dict[str, Any]:
    """One frame of the track: its time in the file and in the recording, the clock time, the markers."""
    row: dict[str, Any] = {"pts": round(pts_s, 4), "t": round(t_s, 4)}
    if wall is not None:
        row["time"] = (wall + timedelta(seconds=t_s)).isoformat(timespec="milliseconds")
    row["controlled"] = [
        {
            "id": m.marker_id,
            "pos": _vec(m.pos),
            "sent": _vec(m.sent),
            "speed": _vec(m.speed),
            "status": m.status,
            "profile": m.profile,
        }
        for m in snapshot.controlled
    ]
    row["received"] = [_received_row(m) for m in snapshot.received]
    return row


def _received_row(m: ReceivedMarker) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": m.marker_id, "pos": _vec(m.pos), "speed": _vec(m.speed), "online": m.online}
    if m.operator is not None:
        entry["operator"] = _vec(m.operator)
    if m.profile is not None:
        entry["profile"] = m.profile
    return entry


class TrackWriter:
    """Writes track rows to one file on its own thread; ``add`` never blocks the stream that calls it."""

    def __init__(self, path: Path, started_at: datetime | None) -> None:
        self._path = path
        self._started_at = started_at
        # None wakes the thread to close.
        self._queue: queue.Queue[tuple[float, float, MarkerSnapshot] | None] = queue.Queue(maxsize=_QUEUE_ROWS)
        # One writing thread per counter: the caller's for the first two, the track's own for the third.
        self._added = 0
        self._refused = 0
        self._written = 0
        self._error = ""
        self._closing = threading.Event()
        self._discard = False
        # Set once the file is closed, before it is synced.
        self._file_closed = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="RecordingTrack")
        self._thread.start()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def closing(self) -> bool:
        """Closed, but the file is not yet on the disk."""
        return self._closing.is_set() and self._thread.is_alive()

    @property
    def dropped(self) -> int:
        """Rows that found the queue full or, once the track failed, every row not written."""
        return self._added - self._written if self._error else self._refused

    @property
    def written(self) -> int:
        return self._written

    @property
    def error(self) -> str:
        return self._error

    def add(self, pts_s: float, t_s: float, snapshot: MarkerSnapshot) -> None:
        self._added += 1
        if self._error:
            return
        try:
            self._queue.put_nowait((pts_s, t_s, snapshot))
        except queue.Full:
            self._refused += 1

    def close(self, wait_s: float = 0.0, *, discard: bool = False) -> None:
        """Let the thread write what is queued and close the file, or remove it with *discard*.

        Returns at once, or within *wait_s*: ``closing`` is true until it has.
        """
        self._discard = discard
        self._closing.set()
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(None)
        if discard and not self._thread.is_alive():
            sync.discard(self._path)
        self._file_closed.wait(wait_s)

    def wait(self, timeout_s: float) -> None:
        """Wait up to *timeout_s* for a closed track to be finished."""
        self._thread.join(timeout_s)

    def _run(self) -> None:
        self._write_rows()
        if dropped := self.dropped:
            logger.warning("Recording track %s dropped %d rows", self._path.stem, dropped)
        if self._discard:
            sync.discard(self._path)
        elif not self._error:
            sync.sync_path(self._path)
            sync.sync_path(self._path.parent)

    def _write_rows(self) -> None:
        try:
            with self._path.open("w", encoding="utf-8") as fh:
                while True:
                    try:
                        item = self._queue.get(timeout=_POLL_S)
                    except queue.Empty:
                        item = None
                    if item is None:
                        if self._closing.is_set() and self._queue.empty():
                            break
                        continue
                    pts_s, t_s, snapshot = item
                    fh.write(json.dumps(track_row(pts_s, t_s, self._started_at, snapshot), separators=(",", ":")))
                    fh.write("\n")
                    self._written += 1
                    if self._queue.empty():
                        fh.flush()
        except OSError as exc:
            self._error = str(exc)
            logger.warning("Recording track %s stopped: %s", self._path.name, exc)
        finally:
            self._file_closed.set()
