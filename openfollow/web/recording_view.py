"""What the web Recording section shows: the recorder and the recordings on disk."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from openfollow.configuration import feature_on
from openfollow.recording import store
from openfollow.recording.service import (
    IDLE,
    PAUSED,
    REFUSED_FULL,
    REFUSED_RUNNING,
    REFUSED_SOURCE,
    RecordingStatus,
)
from openfollow.video.inputs import get_input_class

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from openfollow.configuration import AppConfig
    from openfollow.recording.service import RecordingService


class RecordingControl(Protocol):
    @property
    def recording(self) -> RecordingService | None: ...  # pragma: no cover - Protocol method body, never executed

    def start_recording(
        self, started_at: str | None, *, by: str
    ) -> str: ...  # pragma: no cover - Protocol method body, never executed

    def stop_recording(self, *, by: str) -> bool: ...  # pragma: no cover - Protocol method body, never executed


@dataclass(frozen=True)
class Notice:
    level: str  # "", "warning" or "error": the notice classes
    text: str
    sub: str


@dataclass(frozen=True)
class RecorderView:
    chip_level: str
    chip: str
    lines: tuple[str, ...]
    notices: tuple[Notice, ...]
    running: bool
    can_act: bool
    # A station without a recording service has nothing to poll for.
    polls: bool = True

    @property
    def key(self) -> str:
        return hashlib.sha256(repr(self).encode()).hexdigest()[:16]

    @property
    def notices_key(self) -> str:
        """What the notices say; the poll replaces them only when this changes, so an alert is announced once."""
        return hashlib.sha256(repr(self.notices).encode()).hexdigest()[:8]

    @property
    def actions_key(self) -> str:
        """What the Start / Stop row shows; the poll replaces the row only when this changes."""
        return f"{int(self.running)}{int(self.can_act)}"


@dataclass(frozen=True)
class RecordingRow:
    name: str
    started: str
    duration: str
    files: int
    size: str
    size_bytes: int
    ended_level: str
    ended: str

    @property
    def delete_question(self) -> str:
        if self.files == 1:
            what = f"its video file ({self.size}) and its marker track"
        elif self.files:
            what = f"its {self.files} video files ({self.size}) and their marker tracks"
        else:
            what = f"its folder ({self.size})"
        return f"The recording started on {self.started} is removed from this station: {what}. This cannot be undone."


def format_bytes(count: int) -> str:
    if count < 1000**3:
        return f"{count / 1000**2:.0f} MB"
    gb = count / 1000**3
    return f"{gb:.0f} GB" if gb >= 100 else f"{gb:.1f} GB"


def format_duration(seconds: float) -> str:
    whole = max(0, int(seconds))
    return f"{whole // 3600}:{whole // 60 % 60:02d}:{whole % 60:02d}"


# Not ``%b``: that follows the process locale, which GTK takes from the system's.
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def format_started(started_at: str) -> str:
    """The browser's own clock time a recording started at, as the operator read it then."""
    try:
        started = datetime.fromisoformat(started_at)
    except ValueError:
        return started_at
    return f"{started.day} {_MONTHS[started.month - 1]} {started:%Y, %H:%M}"


_STORAGE_NAMES = {
    store.STORAGE_NVME: "NVMe",
    store.STORAGE_SD_CARD: "SD card",
    store.STORAGE_EMMC: "eMMC",
    store.STORAGE_DISK: "System disk",
}


def _source(cfg: AppConfig) -> tuple[str, bool]:
    input_cls = get_input_class(cfg.video_source_type)
    if input_cls is None:
        return cfg.video_source_type, False
    return input_cls.display_name, input_cls.record_tap_element_name is not None


def _files_line(count: int, size: int) -> str:
    if count == 0:
        return "No file yet"
    return f"{count} file{'s' if count != 1 else ''}, {format_bytes(size)}"


def recorder_view(control: RecordingControl | None, cfg: AppConfig) -> RecorderView:
    service = control.recording if control is not None else None
    if service is None:
        notice = Notice("", "Recording is not available on this station.", "It needs the GStreamer video pipeline.")
        return RecorderView("info", "Unavailable", (), (notice,), running=False, can_act=False, polls=False)
    status = service.status()
    source, recordable = _source(cfg)
    try:
        disk = store.storage(service.root)
    except OSError:
        disk = None
    storage_line = (
        f"Storage: {_STORAGE_NAMES[disk.kind]}, {format_bytes(disk.free_bytes)} free of "
        f"{format_bytes(disk.total_bytes)}"
        if disk is not None
        else "Storage: not readable"
    )
    sd_card = (
        (Notice("warning", "Recordings are stored on the SD card.", "Record to an NVMe for long recordings."),)
        if disk is not None and disk.kind == store.STORAGE_SD_CARD
        else ()
    )
    if status.state != IDLE:
        return _running_view(service.root, status, source, recordable, storage_line, sd_card)
    notices: list[Notice] = []
    if not recordable:
        notices.append(Notice("", f"{source} cannot be recorded.", "Only RTSP, RTP and SRT video can be recorded."))
    full = disk is not None and disk.free_bytes < store.RESERVE_BYTES
    if disk is None:
        notices.append(
            Notice("error", "The recording storage cannot be read.", "Check the storage, then record again.")
        )
    elif full:
        text = (
            f"The last recording stopped: less than {store.RESERVE_GB} GB free."
            if status.last_end_reason == store.END_DISK_FULL
            else f"Less than {store.RESERVE_GB} GB free for recordings."
        )
        notices.append(Notice("error", text, "Delete recordings you no longer need, then record again."))
    elif status.last_end_reason == store.END_WRITE_ERROR:
        notices.append(
            Notice(
                "error", "The last recording stopped: it could not be written.", "Check the storage, then record again."
            )
        )
    return RecorderView(
        "info",
        "Idle",
        (f"Source: {source}", storage_line),
        (*notices, *sd_card),
        running=False,
        can_act=recordable and disk is not None and not full,
    )


def _running_view(
    root: Path, status: RecordingStatus, source: str, recordable: bool, storage_line: str, sd_card: tuple[Notice, ...]
) -> RecorderView:
    notices: tuple[Notice, ...] = ()
    if status.state == PAUSED:
        notices = (
            (
                Notice(
                    "",
                    "No video is arriving from the camera.",
                    "The recording goes on in a new file when the video returns.",
                ),
            )
            if recordable
            else (
                Notice(
                    "",
                    f"{source} cannot be recorded.",
                    "The recording goes on in a new file when RTSP, RTP or SRT video returns.",
                ),
            )
        )
    lines = (
        f"Running for {format_duration(status.elapsed_s)}, since {format_started(status.started_at)}",
        _files_line(status.files, store.folder_bytes(root / status.name)),
        storage_line,
    )
    chip = ("ok", "Recording") if status.state != PAUSED else ("info", "Paused")
    return RecorderView(*chip, lines, (*notices, *sd_card), running=True, can_act=True)


RECORDING_OFF = "Recording is switched off on this station."


def recorder_state(control: RecordingControl | None, cfg: AppConfig) -> dict[str, Any]:
    """The recorder as the JSON API gives it. No stream URL: this is read by other devices."""
    service = control.recording if control is not None else None
    status = service.status() if service is not None else RecordingStatus()
    running = status.state != IDLE
    disk = None
    if service is not None:
        try:
            disk = store.storage(service.root)
        except OSError:
            pass
    recordable = _source(cfg)[1]
    if service is None or not feature_on(cfg, "recording"):
        reason = RECORDING_OFF
    elif running:
        reason = REFUSED_RUNNING
    elif not recordable:
        reason = REFUSED_SOURCE
    elif disk is None:
        reason = "The recording storage cannot be read."
    elif disk.free_bytes < store.RESERVE_BYTES:
        reason = REFUSED_FULL
    else:
        reason = None
    size, current = 0, None
    if running and service is not None:
        folder = service.root / status.name
        size = store.folder_bytes(folder)
        if status.current_file:
            current = {"name": status.current_file, "size_bytes": store.file_bytes(folder / status.current_file)}
    return {
        "state": status.state,
        "name": status.name or None,
        "started_at": status.started_at or None,
        "elapsed_s": status.elapsed_s,
        "files": status.files,
        "size_bytes": size,
        "current_file": current,
        "source": {"type": cfg.video_source_type, "recordable": recordable},
        "storage": {
            "kind": disk.kind,
            "free_bytes": disk.free_bytes,
            "total_bytes": disk.total_bytes,
            "reserve_bytes": store.RESERVE_BYTES,
        }
        if disk is not None
        else None,
        "can_start": reason is None,
        "reason": reason,
        "last": {
            "name": status.last_name,
            "end_reason": status.last_end_reason,
            "end_detail": status.last_end_detail,
        }
        if status.last_name
        else None,
    }


def _ended(entry: store.RecordingEntry) -> tuple[str, str]:
    meta = entry.meta
    if meta.state != store.STATE_STOPPED:
        return "warn", "Interrupted"
    if meta.end_reason in (store.END_DISK_FULL, store.END_WRITE_ERROR):
        return "off", "Disk full" if meta.end_reason == store.END_DISK_FULL else "Write error"
    if meta.end_reason == store.END_APP_STOP:
        return "", "OpenFollow stopped"
    if meta.end_reason == store.END_STATION_RESTART:
        return "", "Station restarted"
    if meta.end_reason == store.END_STATION_SHUTDOWN:
        return "", "Station shut down"
    return "", "Stopped"


def recordings_view(control: RecordingControl | None) -> tuple[RecordingRow, ...] | None:
    """The finished recordings as rows; ``None`` when the recordings folder cannot be read."""
    service = control.recording if control is not None else None
    if service is None:
        return ()
    try:
        entries = service.recordings()
    except OSError:
        logger.warning("Could not list the recordings", exc_info=True)
        return None
    rows = []
    for entry in entries:
        level, ended = _ended(entry)
        rows.append(
            RecordingRow(
                name=entry.meta.name,
                started=format_started(entry.meta.started_at),
                duration=format_duration(entry.duration_s),
                files=len(entry.meta.files),
                size=format_bytes(entry.size_bytes),
                size_bytes=entry.size_bytes,
                ended_level=level,
                ended=ended,
            )
        )
    return tuple(rows)


def rows_key(rows: tuple[RecordingRow, ...] | None) -> str:
    return hashlib.sha256(repr(rows).encode()).hexdigest()[:16]
