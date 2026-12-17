"""One recording at a time: started and stopped by the operator, carried across video outages.

Everything here runs on the GTK main loop except ``status`` (any thread) and
the per-frame callback the branch makes from a streaming thread.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from openfollow.recording import store
from openfollow.recording.branch import RecordBranch
from openfollow.recording.sync import FileSyncer
from openfollow.recording.track import EMPTY_SNAPSHOT, MarkerSnapshot, TrackWriter

logger = logging.getLogger(__name__)

IDLE = "idle"
RECORDING = "recording"
# Recording, with no video to write: the feed is down or the source cannot be recorded.
PAUSED = "paused"

_SPACE_CHECK_S = 1.0
# Closed branches whose late bus messages are still the recording's.
_RECENT_BRANCHES = 4


@dataclass(frozen=True)
class RecordingStatus:
    state: str = IDLE
    name: str = ""
    started_at: str = ""
    elapsed_s: float = 0.0
    files: int = 0
    frames: int = 0
    free_bytes: int | None = None
    # How the last recording ended, and the detail an operator reads.
    last_name: str = ""
    last_end_reason: str = ""
    last_end_detail: str = ""


class RecordingRefused(Exception):
    """A start that cannot go ahead; the message is the reason an operator reads."""


class RecordingService:
    def __init__(
        self,
        gst: Any,
        *,
        root: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        free_bytes: Callable[[Path], int] = store.free_bytes,
    ) -> None:
        self._gst = gst
        self._root = root if root is not None else store.resolve_recordings_path()
        self._clock = clock
        self._free_bytes = free_bytes
        self._folder: Path | None = None
        self._syncer: FileSyncer | None = None
        self._meta: store.RecordingMeta | None = None
        self._started_mono = 0.0
        self._started_at: datetime | None = None
        self._branch: RecordBranch | None = None
        # The live pipeline and record tee the current file hangs off, and when its first frame landed.
        self._tap: tuple[Any, Any] | None = None
        self._first_frame_s: list[float | None] = [None]
        self._recent: deque[RecordBranch] = deque(maxlen=_RECENT_BRANCHES)
        self._track: TrackWriter | None = None
        self._file_index = 0
        self._snapshot: MarkerSnapshot = EMPTY_SNAPSHOT
        self._next_space_check = 0.0
        self._free: int | None = None
        self._status = RecordingStatus()

    @property
    def root(self) -> Path:
        return self._root

    @property
    def active(self) -> bool:
        return self._meta is not None

    @property
    def writing(self) -> bool:
        """A file is open: the frame loop's markers are wanted."""
        return self._branch is not None

    def status(self) -> RecordingStatus:
        return self._status

    def mark_interrupted(self) -> list[str]:
        """At start: recordings a previous run never ended were cut short."""
        if self.active:
            return []
        try:
            return store.mark_interrupted(self._root)
        except OSError:
            logger.warning("Could not check recordings for interrupted ones", exc_info=True)
            return []

    # -- Operator ------------------------------------------------------------

    def start(
        self,
        started_at: str,
        *,
        station: str,
        source_type: str,
        source: str,
        config: dict[str, Any],
        tap: tuple[Any, Any] | None,
        recordable: bool,
    ) -> str:
        """Start a recording named after the browser's *started_at*; return its name.

        *tap* is the live pipeline and its record tee, when there is one now;
        *recordable* says whether the current source can be recorded at all.
        """
        if self.active:
            raise RecordingRefused("A recording is already running.")
        if not recordable:
            raise RecordingRefused("Only RTSP, RTP and SRT video can be recorded.")
        try:
            started = datetime.fromisoformat(started_at)
        except (TypeError, ValueError):
            raise RecordingRefused("The start time sent by the browser is not readable.") from None
        free = self._free_bytes(self._root)
        if free < store.RESERVE_BYTES:
            raise RecordingRefused(f"Less than {store.RESERVE_BYTES // 1024**3} GB free on the recording disk.")
        folder = store.create_recording_dir(self._root, station, started_at)
        meta = store.RecordingMeta(
            name=folder.name, station=station, started_at=started_at, source_type=source_type, source=source
        )
        store.write_config_snapshot(folder, config)
        store.write_meta(folder, meta)
        self._folder, self._meta = folder, meta
        self._started_mono, self._started_at = self._clock(), started
        self._file_index = 0
        self._free = free
        self._next_space_check = self._started_mono + _SPACE_CHECK_S
        self._syncer = FileSyncer(self._sync_paths)
        logger.info("Recording %s started (%s)", folder.name, source)
        if tap is not None:
            self._open_file(*tap)
        self._publish()
        return folder.name

    def stop(self, reason: str = store.END_OPERATOR, detail: str = "") -> None:
        if self._meta is None or self._folder is None:
            return
        self._close_file()
        elapsed = self._clock() - self._started_mono
        meta = self._meta.ended(reason, detail, round(elapsed, 3))
        try:
            store.write_meta(self._folder, meta)
        except OSError:
            logger.warning("Could not write the end of recording %s", meta.name, exc_info=True)
        logger.info("Recording %s ended: %s%s", meta.name, reason, f" ({detail})" if detail else "")
        assert self._syncer is not None
        self._syncer.stop()
        self._syncer = None
        self._folder = self._meta = None
        self._started_at = None
        self._snapshot = EMPTY_SNAPSHOT
        self._status = RecordingStatus(
            free_bytes=self._free, last_name=meta.name, last_end_reason=reason, last_end_detail=detail
        )

    def poll(self) -> None:
        """Housekeeping: stop before the disk runs out, and refresh the status."""
        if self._meta is None:
            return
        branch = self._branch
        if branch is not None:
            error = branch.writer_error()
            if error is not None:
                self.branch_error(error)
                return
            self._note_first_frame()
            if branch.caps_changed and self._tap is not None:
                logger.info("Recording %s: the stream changed its format, a new file starts", self._meta.name)
                tap = self._tap
                self._close_file()
                self._open_file(*tap)
                if self._meta is None:
                    return
        now = self._clock()
        if now >= self._next_space_check:
            self._next_space_check = now + _SPACE_CHECK_S
            try:
                self._free = self._free_bytes(self._root)
            except OSError as exc:
                self.stop(store.END_WRITE_ERROR, f"the recording disk cannot be read: {exc}")
                return
            if self._free < store.RESERVE_BYTES:
                self.stop(store.END_DISK_FULL, f"less than {store.RESERVE_BYTES // 1024**3} GB free")
                return
        self._publish()

    # -- Frame loop ----------------------------------------------------------

    def note_markers(self, snapshot: MarkerSnapshot) -> None:
        self._snapshot = snapshot

    # -- Receiver ------------------------------------------------------------

    def pipeline_built(self, pipeline: Any, tee: Any) -> None:
        """A new video pipeline; *tee* is its record tee, or ``None`` for a source that cannot be recorded."""
        if self._meta is None or tee is None:
            self._publish()
            return
        self._open_file(pipeline, tee)
        self._publish()

    def pipeline_closing(self) -> None:
        """The pipeline is about to go down: close the file while it can still be finished."""
        self._tap = None
        self._close_file()
        self._publish()

    def owns(self, element: Any) -> bool:
        """Whether a live pipeline message comes from a recording branch, this one or one just closed."""
        return any(branch.owns(element) for branch in self._recent)

    def branch_error(self, text: str) -> None:
        """An error from the recording branch: the recording stops, the video does not."""
        logger.warning("Recording write failed: %s", text)
        self.stop(store.END_WRITE_ERROR, text)

    # -- Files ---------------------------------------------------------------

    def _open_file(self, pipeline: Any, tee: Any) -> None:
        assert self._folder is not None and self._meta is not None
        self._file_index += 1
        # A dropped empty file's number is taken again only once its closer has removed it.
        while any(b.closing and b.path == self._file_path(self._file_index) for b in self._recent):
            self._file_index += 1
        video = self._file_path(self._file_index)
        track_path = video.with_suffix(".jsonl")
        track = TrackWriter(track_path, self._started_at)
        started_mono = self._started_mono
        first: list[float | None] = [None]

        def on_frame(pts_s: float) -> None:
            t_s = self._clock() - started_mono
            if first[0] is None:
                first[0] = t_s
            track.add(pts_s, t_s, self._snapshot)

        try:
            branch = RecordBranch(self._gst, video, on_frame)
            branch.attach(pipeline, tee)
        except Exception as exc:  # noqa: BLE001 - the video keeps playing whatever the recording does
            track.close()
            track_path.unlink(missing_ok=True)
            logger.warning("Recording could not attach to the video: %s", exc)
            self.stop(store.END_WRITE_ERROR, str(exc))
            return
        self._branch, self._track = branch, track
        self._tap, self._first_frame_s = (pipeline, tee), first
        self._recent.append(branch)
        recorded = store.RecordedFile(video.name, track_path.name, None)
        self._meta = self._meta.with_file(recorded)
        self._write_meta()

    def _sync_paths(self) -> tuple[Path, ...]:
        """Sync thread: the open file, its track, the metadata and the folder that lists them."""
        folder, branch = self._folder, self._branch
        if folder is None:
            return ()
        files = (branch.path, branch.path.with_suffix(".jsonl")) if branch is not None else ()
        return (*files, folder / store.META_NAME, folder)

    def _file_path(self, index: int) -> Path:
        assert self._folder is not None
        return self._folder / f"{self._folder.name}-{index:02d}.mkv"

    def _close_file(self) -> None:
        branch, track = self._branch, self._track
        self._branch = self._track = None
        if branch is None or track is None:
            return
        branch.detach()
        self._note_first_frame(branch)
        track.close()
        if branch.frames == 0 and self._meta is not None:
            # Nothing reached the file: the feed went down before a keyframe.
            branch.path.with_suffix(".jsonl").unlink(missing_ok=True)
            self._meta = self._meta.without_file(branch.path.name)
            self._write_meta()
            self._file_index -= 1

    def _note_first_frame(self, branch: RecordBranch | None = None) -> None:
        """Place the file on the recording's timeline once its first frame is in."""
        branch = branch or self._branch
        first_s = self._first_frame_s[0]
        if branch is None or self._meta is None or first_s is None:
            return
        name = branch.path.name
        if any(f.video == name and f.started_s is None for f in self._meta.files):
            self._meta = self._meta.with_start(name, round(first_s, 3))
            self._write_meta()

    def _write_meta(self) -> None:
        assert self._folder is not None and self._meta is not None
        try:
            store.write_meta(self._folder, self._meta)
        except OSError:
            logger.warning("Could not write recording %s", self._meta.name, exc_info=True)

    def _publish(self) -> None:
        if self._meta is None:
            self._status = RecordingStatus(
                free_bytes=self._free,
                last_name=self._status.last_name,
                last_end_reason=self._status.last_end_reason,
                last_end_detail=self._status.last_end_detail,
            )
            return
        branch = self._branch
        self._status = RecordingStatus(
            # A pipeline that never delivers a frame (a reconnect that fails) is no recording yet.
            state=RECORDING if branch is not None and branch.frames > 0 else PAUSED,
            name=self._meta.name,
            started_at=self._meta.started_at,
            elapsed_s=round(self._clock() - self._started_mono, 1),
            files=len(self._meta.files),
            frames=branch.frames if branch is not None else 0,
            free_bytes=self._free,
        )
