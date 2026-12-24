"""Where recordings live, what they are called, and the metadata kept beside them.

One folder per recording holds ``recording.json`` (its state), ``config.json``
(the redacted settings it started with) and one ``.mkv`` / ``.jsonl`` pair per
uninterrupted stretch of video. Device-local: nothing here is exported.
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import shutil
import stat
import zipfile
from collections.abc import Collection, Iterator
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from openfollow.ascii_spelling import ascii_spelling
from openfollow.web.diagnostics import redact_config_dict

logger = logging.getLogger(__name__)

# Mirrors ``resolve_media_storage_path``: the NVMe when it is mounted, otherwise
# a folder under the working directory.
_NVME_MOUNTPOINT = "/mnt/nvme"
_NVME_RECORDINGS = "/mnt/nvme/openfollow/recordings"
_LOCAL_DIRNAME = "recordings"

# Free space a recording never eats into: models, media, backups and updates share the disk.
RESERVE_GB = 2
RESERVE_BYTES = RESERVE_GB * 1000**3
# A station without a clock battery starts in 1970; the calendar ends with year 9999, and a track counts on.
_EARLIEST_START_YEAR, _LATEST_START_YEAR = 1970, 9998

META_NAME = "recording.json"
CONFIG_NAME = "config.json"
DIAGNOSTICS_NAME = "diagnostics.txt"
_META_VERSION = 1

STATE_RECORDING = "recording"
STATE_STOPPED = "stopped"
STATE_INTERRUPTED = "interrupted"

# Why a recording ended; a wire value for the web UI.
END_OPERATOR = "operator"
END_DISK_FULL = "disk_full"
END_WRITE_ERROR = "write_error"
END_APP_STOP = "app_stop"
END_STATION_RESTART = "station_restart"
END_STATION_SHUTDOWN = "station_shutdown"

_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]+")


def resolve_recordings_path() -> Path:
    """Return the device-local recordings directory (does not create it)."""
    if os.path.ismount(_NVME_MOUNTPOINT):
        return Path(_NVME_RECORDINGS)
    return Path.cwd() / _LOCAL_DIRNAME


def _existing(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def free_bytes(path: Path) -> int:
    """Free bytes available to this user on *path*'s filesystem, or its nearest existing parent."""
    st = os.statvfs(_existing(path))
    return st.f_bavail * st.f_frsize


STORAGE_NVME = "nvme"
STORAGE_SD_CARD = "sd_card"
STORAGE_EMMC = "emmc"
STORAGE_DISK = "disk"
# The kernel's block major for MMC devices, an SD card and an eMMC alike.
_MMC_BLOCK_MAJOR = 179
_SYS_DEV_BLOCK = Path("/sys/dev/block")


@dataclass(frozen=True)
class Storage:
    kind: str
    free_bytes: int
    total_bytes: int


def _mmc_type(device: int) -> str:
    """``SD`` or ``MMC`` (an eMMC), as the kernel names the card behind *device*; ``""`` when unknown."""
    block = (_SYS_DEV_BLOCK / f"{os.major(device)}:{os.minor(device)}").resolve()
    # A partition's card is its parent's.
    for disk in (block, block.parent):
        try:
            return (disk / "device" / "type").read_text(encoding="ascii").strip()
        except OSError:
            continue
    return ""


def storage(path: Path) -> Storage:
    """What *path* is stored on, and how much of it is free to this user."""
    probe = _existing(path)
    st = os.statvfs(probe)
    if path.is_relative_to(_NVME_MOUNTPOINT):
        kind = STORAGE_NVME
    elif os.major(device := probe.stat().st_dev) == _MMC_BLOCK_MAJOR:
        kind = STORAGE_EMMC if _mmc_type(device) == "MMC" else STORAGE_SD_CARD
    else:
        kind = STORAGE_DISK
    return Storage(kind, st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize)


def _station_slug(station: str) -> str:
    slug = _UNSAFE_NAME_CHARS.sub("-", ascii_spelling(station).strip()).strip("-")
    return slug[:40] or "station"


def parse_start_time(started_at: Any) -> datetime:
    """*started_at* as a time the track can count on from; ``ValueError`` when it is none."""
    if not isinstance(started_at, str):
        raise ValueError(f"not an ISO 8601 time: {started_at!r}")
    started = datetime.fromisoformat(started_at)
    if not _EARLIEST_START_YEAR <= started.year <= _LATEST_START_YEAR:
        raise ValueError(f"not a time a recording can start at: {started_at!r}")
    return started


def _time_stamp(started_at: str) -> str:
    """``YYYYMMDD-HHMMSS`` of the browser's local time, as it sent it."""
    try:
        when = datetime.fromisoformat(started_at)
    except (TypeError, ValueError):
        raise ValueError(f"not an ISO 8601 time: {started_at!r}") from None
    return when.strftime("%Y%m%d-%H%M%S")


def create_recording_dir(root: Path, station: str, started_at: str) -> Path:
    """Create and return a new, uniquely named folder for a recording started at *started_at*."""
    base = f"{_station_slug(station)}-{_time_stamp(started_at)}"
    root.mkdir(parents=True, exist_ok=True)
    for n in range(1, 1000):
        name = base if n == 1 else f"{base}-{n}"
        path = root / name
        try:
            path.mkdir()
        except FileExistsError:
            continue
        return path
    raise FileExistsError(f"no free recording name for {base}")


@dataclass(frozen=True)
class RecordedFile:
    """One uninterrupted stretch: its video and track, and where it starts in the recording."""

    video: str
    track: str
    # Seconds into the recording of the file's first frame; None until it has one.
    started_s: float | None


@dataclass(frozen=True)
class RecordingMeta:
    name: str
    station: str
    started_at: str
    source_type: str
    source: str
    state: str = STATE_RECORDING
    end_reason: str = ""
    end_detail: str = ""
    duration_s: float = 0.0
    files: tuple[RecordedFile, ...] = field(default_factory=tuple)

    def ended(self, reason: str, detail: str, duration_s: float) -> RecordingMeta:
        return replace(self, state=STATE_STOPPED, end_reason=reason, end_detail=detail, duration_s=duration_s)

    def with_file(self, recorded: RecordedFile) -> RecordingMeta:
        return replace(self, files=(*self.files, recorded))

    def with_start(self, video: str, started_s: float) -> RecordingMeta:
        return replace(
            self, files=tuple(replace(f, started_s=started_s) if f.video == video else f for f in self.files)
        )

    def without_file(self, video: str) -> RecordingMeta:
        return replace(self, files=tuple(f for f in self.files if f.video != video))

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["version"] = _META_VERSION
        data["files"] = [asdict(f) for f in self.files]
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> RecordingMeta:
        files = tuple(
            RecordedFile(str(f["video"]), str(f["track"]), _optional_float(f.get("started_s")))
            for f in data.get("files", [])
            if isinstance(f, dict) and "video" in f and "track" in f
        )
        return cls(
            name=str(data.get("name", "")),
            station=str(data.get("station", "")),
            started_at=str(data.get("started_at", "")),
            source_type=str(data.get("source_type", "")),
            source=str(data.get("source", "")),
            state=str(data.get("state", STATE_INTERRUPTED)),
            end_reason=str(data.get("end_reason", "")),
            end_detail=str(data.get("end_detail", "")),
            duration_s=_finite(data.get("duration_s", 0.0) or 0.0),
            files=files,
        )


def _finite(value: Any) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"not a finite number: {value!r}")
    return number


def _optional_float(value: Any) -> float | None:
    try:
        return None if value is None else _finite(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _write_atomic(path: Path, text: str, *, flush: bool = True) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(text)
            if flush:
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        # A half-written copy would otherwise go out with the recording's download.
        tmp.unlink(missing_ok=True)
        raise


def _write_json_atomic(path: Path, data: Any, *, flush: bool = True) -> None:
    _write_atomic(path, json.dumps(data, indent=2) + "\n", flush=flush)


def write_meta(folder: Path, meta: RecordingMeta, *, flush: bool = True) -> None:
    """Replace *folder*'s metadata; without *flush* the caller has it put on the disk off its own thread."""
    _write_json_atomic(folder / META_NAME, meta.to_json(), flush=flush)


def read_meta(folder: Path) -> RecordingMeta | None:
    try:
        data = json.loads((folder / META_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return RecordingMeta.from_json(data)
    except (TypeError, ValueError, OverflowError):
        return None


def mark_interrupted(root: Path) -> list[str]:
    """Mark every recording still listed as running as interrupted; return their names.

    Run once at start: a recording this process did not end was cut short by a
    crash or a power loss.
    """
    marked: list[str] = []
    if not root.is_dir():
        return marked
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        meta = read_meta(folder)
        if meta is None or meta.state != STATE_RECORDING:
            continue
        try:
            write_meta(folder, replace(meta, state=STATE_INTERRUPTED))
        except OSError:
            logger.warning("Could not mark recording %s as interrupted", folder.name, exc_info=True)
            continue
        marked.append(folder.name)
    return marked


def write_config_snapshot(folder: Path, config_dict: dict[str, Any], *, flush: bool = True) -> None:
    _write_json_atomic(folder / CONFIG_NAME, redact_config_dict(config_dict), flush=flush)


def write_diagnostics(folder: Path, text: str) -> None:
    _write_atomic(folder / DIAGNOSTICS_NAME, text)


@dataclass(frozen=True)
class RecordingEntry:
    """A recording on disk, as the list shows it."""

    meta: RecordingMeta
    size_bytes: int
    # The stored duration once it ended, else how far its track got.
    duration_s: float


_TAIL_BYTES = 64 * 1024
_ZIP_CHUNK = 1024 * 1024


def _last_track_time(folder: Path, meta: RecordingMeta) -> float:
    for recorded in reversed(meta.files):
        try:
            with (folder / recorded.track).open("rb") as fh:
                fh.seek(max(0, fh.seek(0, os.SEEK_END) - _TAIL_BYTES))
                lines = fh.read().splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            try:
                return _finite(json.loads(line)["t"])
            except (ValueError, KeyError, TypeError, OverflowError):
                continue
    return 0.0


def _started(meta: RecordingMeta) -> float:
    try:
        return datetime.fromisoformat(meta.started_at).timestamp()
    except ValueError:
        return 0.0


def folder_bytes(folder: Path) -> int:
    """The bytes of the files directly in *folder*; a file that goes while it is counted counts nothing."""
    try:
        paths = list(folder.iterdir())
    except OSError:
        return 0
    total = 0
    for path in paths:
        try:
            st = path.stat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            total += st.st_size
    return total


def file_bytes(path: Path) -> int:
    """The size of *path*, 0 when it is not there."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def list_recordings(root: Path, skip: Collection[str] = ()) -> list[RecordingEntry]:
    """Every recording under *root* but those named in *skip* (any case), newest first."""
    if not root.is_dir():
        return []
    skipped = {name.casefold() for name in skip}
    entries = []
    for folder in root.iterdir():
        # Only what download and delete can reach by name; a copy named by hand is left alone.
        if _UNSAFE_NAME_CHARS.search(folder.name) or folder.name.casefold() in skipped:
            continue
        meta = read_meta(folder)
        if meta is None:
            continue
        size = folder_bytes(folder)
        duration = meta.duration_s if meta.state == STATE_STOPPED else _last_track_time(folder, meta)
        entries.append(RecordingEntry(replace(meta, name=folder.name), size, duration))
    return sorted(entries, key=lambda e: (_started(e.meta), e.meta.name), reverse=True)


def recording_folder(root: Path, name: str) -> Path | None:
    """The folder of recording *name* directly under *root*, or ``None`` when there is none."""
    if not name or _UNSAFE_NAME_CHARS.search(name):
        return None
    folder = root / name
    return folder if (folder / META_NAME).is_file() else None


def delete_recording(root: Path, name: str) -> bool:
    """Remove recording *name* with everything in it; ``False`` when there is no such recording."""
    folder = recording_folder(root, name)
    if folder is None:
        return False
    shutil.rmtree(folder)
    return True


class _Chunks(io.RawIOBase):
    """A write-only stream that hands what is written to the next ``take``; zipfile copes with no ``tell``."""

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[bytes] = []

    def write(self, data: Any) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def take(self) -> bytes:
        data, self._parts = b"".join(self._parts), []
        return data


def iter_zip(folder: Path) -> Iterator[bytes]:
    """Every file of a recording as an uncompressed ZIP, produced as it is read, never held whole."""
    out = _Chunks()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED, allowZip64=True) as archive:
        # A hidden file is a write cut short.
        for path in sorted(p for p in folder.iterdir() if p.is_file() and not p.name.startswith(".")):
            info = zipfile.ZipInfo.from_file(path, f"{folder.name}/{path.name}")
            with path.open("rb") as src, archive.open(info, "w", force_zip64=True) as dst:
                while chunk := src.read(_ZIP_CHUNK):
                    dst.write(chunk)
                    yield out.take()
    yield out.take()
