"""One recording at a time: started and stopped by the operator, carried across video outages.

Everything here runs on the GTK main loop except ``status`` (any thread) and
the per-frame callback the branch makes from a streaming thread.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from openfollow.recording import store
from openfollow.recording.branch import RecordBranch
from openfollow.recording.diagnostics import DiagnosticsCollection, DiagnosticsWriter
from openfollow.recording.sync import FileSyncer
from openfollow.recording.track import EMPTY_SNAPSHOT, MarkerSnapshot, TrackWriter

logger = logging.getLogger(__name__)

IDLE = "idle"
RECORDING = "recording"
# Recording, with no video to write: the feed is down or the source cannot be recorded.
PAUSED = "paused"

# Why a start is refused, as an operator reads it: when it is tried, and in the state the API gives.
REFUSED_RUNNING = "A recording is already running."
REFUSED_SOURCE = "Only RTSP, RTP and SRT video can be recorded."
REFUSED_FULL = f"Less than {store.RESERVE_GB} GB free on the recording disk."

_SPACE_CHECK_S = 1.0
# Closed branches whose late bus messages are still the recording's.
_RECENT_BRANCHES = 4
# How long an app stop waits for files a slow disk is still finishing; within systemd's 15 s stop timeout.
APP_STOP_WAIT_S = 5.0


@dataclass(frozen=True)
class RecordingStatus:
    state: str = IDLE
    name: str = ""
    started_at: str = ""
    elapsed_s: float = 0.0
    files: int = 0
    frames: int = 0
    # The video file being written, "" while none is.
    current_file: str = ""
    free_bytes: int | None = None
    # How the last recording ended, and the detail an operator reads.
    last_name: str = ""
    last_end_reason: str = ""
    last_end_detail: str = ""


class _Download:
    """A download's chunks; ``close``, which the server calls when the response ends, releases the recording."""

    def __init__(self, chunks: Iterator[bytes], release: Callable[[], None]) -> None:
        self._chunks = chunks
        self._release: Callable[[], None] | None = release

    def __iter__(self) -> Iterator[bytes]:
        return self

    def __next__(self) -> bytes:
        try:
            return next(self._chunks)
        except BaseException:
            # Its end, or a read that failed: the recording is free either way.
            self.close()
            raise

    def close(self) -> None:
        release, self._release = self._release, None
        if release is not None:
            release()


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
        # Sync threads of ended recordings, still putting their end on the disk.
        self._ending: tuple[FileSyncer, ...] = ()
        self._meta: store.RecordingMeta | None = None
        self._started_mono = 0.0
        self._started_at: datetime | None = None
        self._branch: RecordBranch | None = None
        # The live pipeline and record tee the current file hangs off, and when its first frame landed.
        self._tap: tuple[Any, Any] | None = None
        self._first_frame_s: list[float | None] = [None]
        self._recent: deque[RecordBranch] = deque(maxlen=_RECENT_BRANCHES)
        # Closed files a slow disk is still finishing, kept until it has, however many files came since.
        self._finishing: tuple[RecordBranch | TrackWriter | DiagnosticsWriter, ...] = ()
        # The latest diagnostics collection; recordings started before it begins share it.
        self._collection: DiagnosticsCollection | None = None
        self._track: TrackWriter | None = None
        self._file_index = 0
        self._snapshot: MarkerSnapshot = EMPTY_SNAPSHOT
        self._next_space_check = 0.0
        self._free: int | None = None
        self._status = RecordingStatus()
        # The folder of the recording in progress, from the moment it is created.
        self._claimed = ""
        # Downloads in progress, by folder name in any case.
        self._downloads_lock = threading.Lock()
        self._downloads: dict[str, int] = {}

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

    # -- Web thread: recordings on disk ---------------------------------------
    # These never touch the recording in progress.

    def recordings(self) -> list[store.RecordingEntry]:
        """The finished recordings on disk, newest first: not the one running, nor one still being closed."""
        return store.list_recordings(self._root, skip=[self._claimed, *self._closing_names()])

    def _closing_names(self) -> list[str]:
        """The recordings whose files or metadata are not all written yet."""
        files = [f.path.parent.name for f in self._finishing if f.closing]
        return files + [s.name for s in self._ending if s.closing]

    def wait_closed(self, timeout_s: float) -> None:
        """Wait up to *timeout_s* until what was recorded is written and listed. Never on the main loop."""
        deadline = time.monotonic() + timeout_s
        while self._closing_names() and time.monotonic() < deadline:
            time.sleep(0.01)

    def download(self, name: str) -> Iterator[bytes] | None:
        """Recording *name* as a ZIP, held from deletion until the download ends; ``None`` when there is none."""
        self._refuse_if_busy(name, "downloaded")
        # Looked up under the lock a delete holds, so a folder found here is not removed before it is counted.
        with self._downloads_lock:
            folder = store.recording_folder(self._root, name)
            if folder is None:
                return None
            key = folder.name.casefold()
            self._downloads[key] = self._downloads.get(key, 0) + 1

        def release() -> None:
            with self._downloads_lock:
                self._downloads[key] -= 1
                if not self._downloads[key]:
                    del self._downloads[key]

        return _Download(store.iter_zip(folder), release)

    def _refuse_if_busy(self, name: str, verb: str) -> None:
        # Folder names are compared as a case-insensitive file system (macOS) would resolve them.
        key = name.casefold()
        if self._claimed and key == self._claimed.casefold():
            raise RecordingRefused(f"A recording that is running cannot be {verb}.")
        if any(closing.casefold() == key for closing in self._closing_names()):
            raise RecordingRefused("This recording is still being written to the disk.")

    def delete(self, name: str) -> bool:
        """Remove a finished recording; ``False`` when there is none of that name."""
        self._refuse_if_busy(name, "deleted")
        with self._downloads_lock:
            if self._downloads.get(name.casefold()):
                raise RecordingRefused("This recording is being downloaded.")
            return store.delete_recording(self._root, name)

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
        diagnostics: Callable[[], str] | None = None,
    ) -> str:
        """Start a recording named after *started_at*, the clock time of whoever starts it; return its name.

        *tap* is the live pipeline and its record tee, when there is one now;
        *recordable* says whether the current source can be recorded at all.
        *diagnostics* builds the station's diagnostics bundle, kept in the folder.
        """
        if self.active:
            raise RecordingRefused(REFUSED_RUNNING)
        if not recordable:
            raise RecordingRefused(REFUSED_SOURCE)
        try:
            started = store.parse_start_time(started_at)
        except ValueError:
            raise RecordingRefused("The start time is not readable.") from None
        free = self._free_bytes(self._root)
        if free < store.RESERVE_BYTES:
            raise RecordingRefused(REFUSED_FULL)
        folder = store.create_recording_dir(self._root, station, started_at)
        # Claimed before its metadata exists, so the web never lists or deletes it.
        self._claimed = folder.name
        meta = store.RecordingMeta(
            name=folder.name, station=station, started_at=started_at, source_type=source_type, source=source
        )
        try:
            # The syncer puts both on the disk: a flush here would hold the picture and the markers.
            store.write_config_snapshot(folder, config, flush=False)
            store.write_meta(folder, meta, flush=False)
        except OSError:
            self._claimed = ""
            raise
        self._folder, self._meta = folder, meta
        self._started_mono, self._started_at = self._clock(), started
        self._file_index = 0
        self._free = free
        self._next_space_check = self._started_mono + _SPACE_CHECK_S
        self._syncer = FileSyncer(self._sync_paths, folder.name)
        self._finishing = tuple(f for f in self._finishing if f.closing)
        if diagnostics is not None:
            self._keep_diagnostics(folder, diagnostics)
        logger.info("Recording %s started (%s)", folder.name, source)
        if tap is not None:
            self._open_file(*tap)
        self._publish()
        return folder.name

    def _keep_diagnostics(self, folder: Path, build: Callable[[], str]) -> None:
        try:
            current = self._collection
            if current is None or not current.running:
                current = DiagnosticsCollection(build)
            elif current.begun:
                # One at a time, and none from before this start.
                current = DiagnosticsCollection(build, previous=current)
            self._collection = current
            # Held like a file still closing until it is written.
            self._finishing = (*self._finishing, DiagnosticsWriter(folder, current))
        except RuntimeError:
            logger.warning("Recording %s: no diagnostics bundle, its thread did not start", folder.name)

    def stop(self, reason: str = store.END_OPERATOR, detail: str = "") -> None:
        if self._meta is None or self._folder is None:
            return
        self._close_file()
        elapsed = self._clock() - self._started_mono
        meta = self._meta = self._meta.ended(reason, detail, round(elapsed, 3))
        self._write_meta()
        logger.info("Recording %s ended: %s%s", meta.name, reason, f" ({detail})" if detail else "")
        assert self._syncer is not None
        self._syncer.stop()
        self._ending = (*(s for s in self._ending if s.running), self._syncer)
        self._syncer = None
        self._folder = self._meta = None
        self._started_at = None
        self._snapshot = EMPTY_SNAPSHOT
        self._status = RecordingStatus(
            free_bytes=self._free, last_name=meta.name, last_end_reason=reason, last_end_detail=detail
        )
        self._claimed = ""

    def wait_finished(self, timeout_s: float = APP_STOP_WAIT_S) -> bool:
        """App stop: give closed files and ended recordings up to *timeout_s* to reach the disk.

        A diagnostics bundle not yet written is dropped, not waited for.
        ``True`` once the rest is on the disk; what is left is cut off when the process exits.
        """
        files: list[RecordBranch | TrackWriter] = []
        for item in self._finishing:
            if isinstance(item, DiagnosticsWriter):
                item.cancel()
            else:
                files.append(item)
        deadline = time.monotonic() + timeout_s
        for waiting in (*files, *self._ending):
            waiting.wait(max(0.0, deadline - time.monotonic()))
        left = [f.path.name for f in files if f.closing]
        if any(s.running for s in self._ending):
            left.append(store.META_NAME)
        if left:
            logger.warning("Recording files still being written as OpenFollow stops: %s", ", ".join(left))
        return not left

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
                logger.info("Recording %s: the stream changed, a new file starts", self._meta.name)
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
                self.stop(store.END_DISK_FULL, f"less than {store.RESERVE_GB} GB free")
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
        while any(f.closing and f.path.stem == self._file_path(self._file_index).stem for f in self._finishing):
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
            track.close(discard=True)
            self._finishing = (*self._finishing, track)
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
        """The open file, its track, the settings, the metadata and the folder that lists them."""
        folder, branch = self._folder, self._branch
        if folder is None:
            return ()
        files = (branch.path, branch.path.with_suffix(".jsonl")) if branch is not None else ()
        return (*files, folder / store.CONFIG_NAME, folder / store.META_NAME, folder)

    def _file_path(self, index: int) -> Path:
        assert self._folder is not None
        return self._folder / f"{self._folder.name}-{index:02d}.mkv"

    def _close_file(self) -> None:
        branch, track = self._branch, self._track
        self._branch = self._track = None
        if branch is None or track is None:
            return
        # Their threads finish both files: the markers and the picture go on whatever the disk does.
        branch.detach()
        self._note_first_frame(branch)
        # Nothing reached the file: the feed went down before a keyframe.
        track.close(discard=branch.frames == 0)
        self._finishing = tuple(f for f in (*self._finishing, branch, track) if f.closing)
        if branch.frames == 0 and self._meta is not None:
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
        """Have the syncer write the metadata: even a rename waits for a disk that is busy."""
        assert self._folder is not None and self._meta is not None and self._syncer is not None
        folder, meta = self._folder, self._meta

        def write() -> None:
            try:
                store.write_meta(folder, meta, flush=False)
            except OSError:
                logger.warning("Could not write recording %s", meta.name, exc_info=True)

        self._syncer.request(write)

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
            current_file=branch.path.name if branch is not None else "",
            free_bytes=self._free,
            last_name=self._status.last_name,
            last_end_reason=self._status.last_end_reason,
            last_end_detail=self._status.last_end_detail,
        )
