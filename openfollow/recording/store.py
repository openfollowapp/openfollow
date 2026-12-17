"""Where recordings live, what they are called, and the metadata kept beside them.

One folder per recording holds ``recording.json`` (its state), ``config.json``
(the redacted settings it started with) and one ``.mkv`` / ``.jsonl`` pair per
uninterrupted stretch of video. Device-local: nothing here is exported.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from openfollow.web.diagnostics import redact_config_dict

logger = logging.getLogger(__name__)

# Mirrors ``resolve_media_storage_path``: the NVMe when it is mounted, otherwise
# a folder under the working directory.
_NVME_MOUNTPOINT = "/mnt/nvme"
_NVME_RECORDINGS = "/mnt/nvme/openfollow/recordings"
_LOCAL_DIRNAME = "recordings"

# Free space a recording never eats into: models, media, backups and updates share the disk.
RESERVE_BYTES = 2 * 1024**3

META_NAME = "recording.json"
CONFIG_NAME = "config.json"
_META_VERSION = 1

STATE_RECORDING = "recording"
STATE_STOPPED = "stopped"
STATE_INTERRUPTED = "interrupted"

# Why a recording ended; a wire value for the web UI.
END_OPERATOR = "operator"
END_DISK_FULL = "disk_full"
END_WRITE_ERROR = "write_error"
END_APP_STOP = "app_stop"

_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]+")


def resolve_recordings_path() -> Path:
    """Return the device-local recordings directory (does not create it)."""
    if os.path.ismount(_NVME_MOUNTPOINT):
        return Path(_NVME_RECORDINGS)
    return Path.cwd() / _LOCAL_DIRNAME


def free_bytes(path: Path) -> int:
    """Free bytes available to this user on *path*'s filesystem, or its nearest existing parent."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    st = os.statvfs(probe)
    return st.f_bavail * st.f_frsize


def _station_slug(station: str) -> str:
    slug = _UNSAFE_NAME_CHARS.sub("-", station.strip()).strip("-")
    return slug[:40] or "station"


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
            duration_s=float(data.get("duration_s", 0.0) or 0.0),
            files=files,
        )


def _optional_float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _write_json_atomic(path: Path, data: Any) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def write_meta(folder: Path, meta: RecordingMeta) -> None:
    _write_json_atomic(folder / META_NAME, meta.to_json())


def read_meta(folder: Path) -> RecordingMeta | None:
    try:
        data = json.loads((folder / META_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return RecordingMeta.from_json(data) if isinstance(data, dict) else None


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


def write_config_snapshot(folder: Path, config_dict: dict[str, Any]) -> None:
    _write_json_atomic(folder / CONFIG_NAME, redact_config_dict(config_dict))
