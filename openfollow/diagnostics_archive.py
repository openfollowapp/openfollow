# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The logs, settings and diagnostics bundles a station keeps across restarts.

One folder, one size limit, oldest file first. Every file name starts with a
number that only ever grows: a station without a clock battery can start in the
past, so neither a time stamp nor an mtime says which file is older.

Everything is redacted before it is written. Nothing here blocks or raises into
its caller: a full or read-only disk costs the archive, never the show.
Device-local: never exported, pushed or backed up.
"""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import tomllib
import zipfile
import zlib
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import tomli_w

from openfollow.logging_setup import DEFAULT_FORMAT
from openfollow.runtime.clock_sync import read_boot_id
from openfollow.web.diagnostics import redact_config_dict, redact_log_line

logger = logging.getLogger(__name__)

_NVME_MOUNTPOINT = "/mnt/nvme"
_NVME_ARCHIVE = "/mnt/nvme/openfollow/diagnostics"
_LOCAL_DIRNAME = "diagnostics"

NVME_LIMIT_BYTES = 200 * 1000**2
LOCAL_LIMIT_BYTES = 50 * 1000**2
# The archive gives up its own files before the disk has less than this left for everything else.
MIN_FREE_BYTES = 100 * 1000**2

LOGS, SETTINGS, BUNDLES = "logs", "settings", "bundles"
_MARKER = "running"

# A log file is closed and compressed at this size.
SEGMENT_BYTES = 2 * 1000**2
# Lines reach the kernel every tick, so a crash of the app loses about a second; the disk is synced less often.
_TICK_S = 1.0
_SYNC_INTERVAL_S = 10.0
# An error is worth a sync of its own, a storm of them is not worth the SD card.
_URGENT_SYNC_INTERVAL_S = 3.0
_RETRY_AFTER_S = 30.0
# Also what bounds a runaway log: no more than this many lines are written per tick.
_MAX_PENDING_LINES = 2000
_MAX_PENDING_ERRORS = 100

_STAMP = "%Y%m%dT%H%M%SZ"
_NAME_RE = re.compile(r"(\d{8})-(\d{8}T\d{6}Z)(?:-([a-z-]+))?\.(log|log\.gz|toml\.gz|txt\.gz)")
# A bundle as earlier versions kept it, outside the archive.
_LOOSE_BUNDLE_RE = re.compile(r"ofdiag-[A-Za-z0-9._-]+-(\d{8}T\d{6}Z)\.txt")

# Why the run before this one did not end in order.
CRASH, POWER_LOSS, UNCLEAN = "crash", "power-loss", "unclean"


@dataclass(frozen=True)
class SavedFile:
    path: Path
    folder: str
    number: int
    saved_at: datetime
    kind: str
    size: int


def resolve_archive_path(config_path: str | Path) -> Path:
    """The archive's folder (not created): on the NVMe when it is mounted, else beside the config file."""
    if os.path.ismount(_NVME_MOUNTPOINT):
        return Path(_NVME_ARCHIVE)
    return Path(config_path).resolve().parent / _LOCAL_DIRNAME


def archive_limit(root: Path) -> int:
    return NVME_LIMIT_BYTES if root.is_relative_to(_NVME_MOUNTPOINT) else LOCAL_LIMIT_BYTES


class ArchiveLogHandler(logging.Handler):
    """Queues formatted lines for the archive's writer; never waits on the disk."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.setFormatter(logging.Formatter(DEFAULT_FORMAT, "%Y-%m-%d %H:%M:%S%z"))
        self._queue_lock = threading.Lock()
        self._lines: deque[str] = deque()
        self._dropped = 0
        self._errors: deque[tuple[str, str]] = deque(maxlen=_MAX_PENDING_ERRORS)
        self.urgent = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception:  # noqa: BLE001 - a broken log call is reported the way logging does
            self.handleError(record)
            return
        with self._queue_lock:
            if len(self._lines) >= _MAX_PENDING_LINES:
                self._lines.popleft()
                self._dropped += 1
            self._lines.append(line)
            if record.levelno >= logging.ERROR:
                # The message without its arguments: the same fault with another number is the same error.
                self._errors.append((record.name, str(record.msg)))
        if record.levelno >= logging.ERROR:
            self.urgent.set()

    def take(self) -> tuple[list[str], int]:
        """The queued lines, and how many older ones the queue had no room for."""
        with self._queue_lock:
            lines, self._lines = list(self._lines), deque()
            dropped, self._dropped = self._dropped, 0
        return lines, dropped

    def put_back(self, lines: list[str], dropped: int) -> None:
        """Return what :meth:`take` gave, ahead of what was logged since; the oldest go when it is too much."""
        with self._queue_lock:
            self._lines.extendleft(reversed(lines))
            self._dropped += dropped
            while len(self._lines) > _MAX_PENDING_LINES:
                self._lines.popleft()
                self._dropped += 1

    def take_errors(self) -> list[tuple[str, str]]:
        """Each error logged since the last call, as ``(logger, message template)``."""
        with self._queue_lock:
            errors = list(self._errors)
            self._errors.clear()
        return errors


class DiagnosticsArchive:
    """Writes the archive on a thread of its own; every public method is safe from any thread."""

    def __init__(
        self,
        config_path: str | Path,
        root: Path | None = None,
        *,
        limit_bytes: int | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
        boot_id: Callable[[], str] = read_boot_id,
        free_bytes: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free,
    ) -> None:
        self.root = root if root is not None else resolve_archive_path(config_path)
        self.limit_bytes = archive_limit(self.root) if limit_bytes is None else limit_bytes
        self.handler = ArchiveLogHandler()
        # How the run before this one ended when it was not in order; set by ``start``.
        self.unclean: str | None = None
        self._config_path = Path(config_path).resolve()
        self._now = now
        self._clock = clock
        self._boot_id = boot_id
        self._free_bytes = free_bytes
        # Guards the folder and the open log file.
        self._files = threading.RLock()
        self._log: io.BufferedWriter | None = None
        self._log_path: Path | None = None
        self._unsynced = False
        self._synced_at = clock()
        self._retry_at: float | None = None
        self._failing: set[str] = set()  # the folders whose last write the disk refused
        self._config_seen: tuple[int, int, int] | None = None
        self._settings: str | None = None
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    # -- one run ------------------------------------------------------------

    def start(self, adopt: Iterable[Path] = ()) -> None:
        """Note how the last run ended, mark this one, and start the writer. *adopt*: folders of loose bundles."""
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self.unclean = self._read_marker()
            self._write_marker()
        except OSError as exc:
            logger.warning("Diagnostics archive %s can't be written: %s", self.root, exc)
        stop = self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(stop, tuple(adopt)), daemon=True, name="DiagnosticsArchive"
        )
        self._thread.start()

    def close(self, *, clean: bool) -> None:
        """Write what is queued and stop. *clean*: the run ended in order, so the next start finds nothing wrong."""
        stop, self._stop = self._stop, None
        if stop is None or self._thread is None:
            return
        stop.set()
        self._thread.join(5.0)
        if self._thread.is_alive():
            return  # stuck in a write: waiting for its lock would hang the stop
        self.flush()
        with self._files:
            self._close_log()
            if clean:
                with contextlib.suppress(OSError):
                    (self.root / _MARKER).unlink()
                    _sync_folder(self.root)

    def _read_marker(self) -> str | None:
        try:
            raw = (self.root / _MARKER).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return UNCLEAN
        try:
            was = json.loads(raw)["boot_id"]
        except (ValueError, KeyError, TypeError):
            return UNCLEAN
        is_now = self._boot_id()
        if not was or not is_now:
            return UNCLEAN
        return CRASH if was == is_now else POWER_LOSS

    def _write_marker(self) -> None:
        data = {"boot_id": self._boot_id(), "started_at": self._now().isoformat(timespec="seconds")}
        self._replace(self.root / _MARKER, json.dumps(data).encode())

    def _run(self, stop: threading.Event, adopt: tuple[Path, ...]) -> None:
        try:
            self._tidy(adopt)
        except Exception:  # noqa: BLE001 - the writer must run whatever the last run left behind
            logger.warning("Tidying the diagnostics archive failed", exc_info=True)
        while not stop.wait(_TICK_S):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - one bad pass must not end the log
                logger.warning("Writing the diagnostics archive failed", exc_info=True)
                stop.wait(_RETRY_AFTER_S)

    def _tidy(self, adopt: tuple[Path, ...]) -> None:
        with self._files:
            for folder in adopt:
                self._adopt(folder)
            for folder_name in (LOGS, SETTINGS, BUNDLES):
                for stray in (self.root / folder_name).glob(".tmp-*"):
                    stray.unlink(missing_ok=True)
            for saved in self.files():
                if saved.path.suffix == ".log" and saved.path != self._log_path:
                    self._compress(saved.path)
            newest = next((f for f in self.files() if f.folder == SETTINGS), None)
            if newest is not None:
                with contextlib.suppress(OSError, EOFError, ValueError, zlib.error):
                    self._settings = gzip.decompress(newest.path.read_bytes()).decode()
            self._prune()

    def _adopt(self, folder: Path) -> None:
        """Take over the bundles an earlier version kept in *folder*, oldest first."""
        try:
            loose = sorted((m.group(1), p) for p in folder.iterdir() if (m := _LOOSE_BUNDLE_RE.fullmatch(p.name)))
        except OSError:
            return
        if not os.access(folder, os.W_OK):
            return  # what can't be deleted there would be copied again at every start
        for stamp, path in loose:
            with contextlib.suppress(OSError, ValueError):
                saved_at = datetime.strptime(stamp, _STAMP).replace(tzinfo=UTC)
                if self._save(BUNDLES, "manual", "txt.gz", path.read_bytes(), saved_at) is not None:
                    path.unlink()

    # -- the log ------------------------------------------------------------

    def tick(self) -> None:
        """One pass of the writer: the queued lines, then the settings."""
        with self._files:
            if self._retry_at is not None and self._clock() < self._retry_at:
                return  # the queue keeps what it can hold until the disk is tried again
            interval = _URGENT_SYNC_INTERVAL_S if self.handler.urgent.is_set() else _SYNC_INTERVAL_S
            self._write_lines(sync=self._clock() - self._synced_at >= interval)
            self._keep_settings()

    def flush(self) -> None:
        """Everything logged so far is on the disk when this returns, as far as the disk takes it."""
        with self._files:
            self._write_lines(sync=True)

    def _write_lines(self, *, sync: bool) -> None:
        lines, dropped = self.handler.take()
        wrote = bool(lines)
        start: int | None = None  # the segment's length before this write
        try:
            if lines:
                log = self._open_log()
                start = log.tell()
                noted = [f"[{dropped} lines dropped]", *lines] if dropped else lines
                text = "\n".join(redact_log_line(part) for line in noted for part in line.split("\n"))
                log.write(text.encode("utf-8", "replace") + b"\n")
                log.flush()
                self._unsynced = True
            if self._log is not None and self._unsynced and sync:
                self.handler.urgent.clear()
                os.fsync(self._log.fileno())
                self._unsynced = False
                self._synced_at = self._clock()
            lines = []  # written: a failure from here on is no reason to write them again
            if self._log is not None and self._log.tell() >= SEGMENT_BYTES:
                self._close_log()
                self._prune()
        except OSError as exc:
            path = self._log_path
            self._drop_log()
            if lines:
                if path is not None and start is not None:
                    self._cut(path, start)
                self.handler.put_back(lines, dropped)
            self._failed(LOGS, exc)
            return
        if wrote:
            self._worked(LOGS)

    @staticmethod
    def _cut(path: Path, length: int) -> None:
        """Take a half-finished write off the end of *path*, or the file if it held nothing before."""
        with contextlib.suppress(OSError):
            if length:
                os.truncate(path, length)
            else:
                path.unlink()

    def _worked(self, folder: str) -> None:
        self._failing.discard(folder)
        self._retry_at = None

    def _failed(self, folder: str, exc: OSError) -> None:
        """Leave the disk alone for a while; said once until every folder that failed takes a write again."""
        first = not self._failing
        self._failing.add(folder)
        self._retry_at = self._clock() + _RETRY_AFTER_S
        self._prune()
        if first:
            logger.warning("The diagnostics archive can't be written: %s", exc)

    def _open_log(self) -> io.BufferedWriter:
        if self._log is None:
            path = self._new_path(LOGS, "", "log")
            self._log = open(path, "ab")  # noqa: SIM115 - stays open until the segment is full
            self._log_path = path
        return self._log

    def _drop_log(self) -> None:
        log, self._log, self._log_path = self._log, None, None
        if log is not None:
            with contextlib.suppress(OSError):
                log.close()

    def _close_log(self) -> None:
        path = self._log_path
        self._drop_log()
        if path is not None:
            self._compress(path)

    def _compress(self, path: Path) -> None:
        with contextlib.suppress(OSError):
            self._replace(path.with_name(path.name + ".gz"), gzip.compress(path.read_bytes(), 6))
            path.unlink()

    # -- the settings -------------------------------------------------------

    def _keep_settings(self) -> None:
        """Keep a redacted copy of the config file whenever its content is new."""
        try:
            st = self._config_path.stat()
        except OSError:
            return
        seen = (st.st_mtime_ns, st.st_size, st.st_ino)
        if seen == self._config_seen:
            return
        try:
            # Parsed, not matched line by line: a hand-edited file can write a password in ways no pattern expects.
            config = tomllib.loads(self._config_path.read_text(encoding="utf-8"))
        except OSError:
            return
        except ValueError:
            self._config_seen = seen  # unreadable as it is; the next change is read again
            return
        text = tomli_w.dumps(redact_config_dict(config))
        if text != self._settings:
            if self._save(SETTINGS, "", "toml.gz", text.encode(), self._now()) is None:
                return
            self._settings = text
        self._config_seen = seen

    # -- the bundles --------------------------------------------------------

    def save_bundle(self, text: str, kind: str) -> Path | None:
        """Keep a bundle; *kind* is what it was taken for. ``None`` when the disk refused it."""
        return self._save(BUNDLES, kind, "txt.gz", text.encode("utf-8", "replace"), self._now())

    def bundle_age_s(self, kind: str) -> float | None:
        """How long ago the last bundle of *kind* was saved, by the station's clock."""
        last = next((f for f in self.files() if f.folder == BUNDLES and f.kind == kind), None)
        return None if last is None else (self._now() - last.saved_at).total_seconds()

    # -- the folder ---------------------------------------------------------

    def files(self) -> list[SavedFile]:
        """Every file of the archive, newest first."""
        found = []
        for folder in (LOGS, SETTINGS, BUNDLES):
            try:
                entries = list(os.scandir(self.root / folder))
            except OSError:
                continue
            for entry in entries:
                match = _NAME_RE.fullmatch(entry.name)
                if match is None:
                    continue
                try:
                    saved_at = datetime.strptime(match.group(2), _STAMP).replace(tzinfo=UTC)
                    size = entry.stat().st_size
                except (OSError, ValueError):
                    continue
                found.append(
                    SavedFile(Path(entry.path), folder, int(match.group(1)), saved_at, match.group(3) or "", size)
                )
        return sorted(found, key=lambda f: f.number, reverse=True)

    def _new_path(self, folder: str, kind: str, extension: str, saved_at: datetime | None = None) -> Path:
        newest = self.files()
        number = newest[0].number + 1 if newest else 1
        (self.root / folder).mkdir(parents=True, exist_ok=True)
        stamp = (saved_at or self._now()).strftime(_STAMP)
        label = f"-{kind}" if kind else ""
        return self.root / folder / f"{number:08d}-{stamp}{label}.{extension}"

    def _save(self, folder: str, kind: str, extension: str, data: bytes, saved_at: datetime) -> Path | None:
        packed = gzip.compress(data, 6)
        with self._files:
            try:
                path = self._new_path(folder, kind, extension, saved_at)
                self._replace(path, packed)
            except OSError as exc:
                self._failed(folder, exc)
                return None
            self._worked(folder)
            self._prune()
            return path

    @staticmethod
    def _replace(target: Path, data: bytes) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        _sync_folder(target.parent)

    def _prune(self) -> None:
        """Drop the oldest files over the limit, never the open log, the settings in force nor the last bundle."""
        files = self.files()
        used = sum(f.size for f in files)
        limit = self.limit_bytes
        with contextlib.suppress(OSError):
            limit = min(limit, used + self._free_bytes(self.root) - MIN_FREE_BYTES)
        latest = [next((f.path for f in files if f.folder == folder), None) for folder in (SETTINGS, BUNDLES)]
        for saved in reversed(files):
            if used <= limit:
                return
            if saved.path in (self._log_path, *latest):
                continue
            with contextlib.suppress(OSError):
                saved.path.unlink()
                used -= saved.size

    def summary(self) -> list[str]:
        """What is kept, for the diagnostics bundle."""
        files = self.files()
        used = sum(f.size for f in files)
        rows = [
            f"  Folder: {self.root}",
            f"  Size: {used / 1e6:.1f} MB of {self.limit_bytes / 1e6:.0f} MB",
            f"  Last run: {_ENDINGS.get(self.unclean or '', 'ended in order')}",
        ]
        for folder in (LOGS, SETTINGS, BUNDLES):
            kept = [f for f in files if f.folder == folder]
            since = f", since {kept[-1].saved_at:%Y-%m-%d %H:%M:%S} UTC" if kept else ""
            rows.append(f"  {folder}: {len(kept)}{since}")
        bundles = [f for f in files if f.folder == BUNDLES]
        rows.extend(f"    {f.saved_at:%Y-%m-%d %H:%M:%S} UTC  {f.kind}" for f in bundles[:_SUMMARY_BUNDLES])
        if len(bundles) > _SUMMARY_BUNDLES:
            rows.append(f"    and {len(bundles) - _SUMMARY_BUNDLES} older ones")
        return rows


_SUMMARY_BUNDLES = 50


_ENDINGS = {
    CRASH: "OpenFollow ended without a stop (a crash or a kill)",
    POWER_LOSS: "the station lost power or was reset",
    UNCLEAN: "did not end in order",
}


def _sync_folder(folder: Path) -> None:
    """Make a rename in *folder* survive a power loss."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# -- the ZIP the station hands over ------------------------------------------

# Below the 32 MB the USB helper writes; the names and the ZIP's own directory take the rest.
ZIP_LIMIT_BYTES = 30 * 1000**2
_ENTRY_OVERHEAD = 256
_CONTENTS = "contents.txt"


def _read(saved: SavedFile) -> bytes:
    path = saved.path
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        # The writer closed this log since it was listed.
        path = path.with_name(path.name + ".gz")
        data = path.read_bytes()
    return gzip.decompress(data) if path.suffix == ".gz" else data


def _entry(name: str, saved_at: datetime) -> zipfile.ZipInfo:
    # A ZIP knows no time before 1980, where a station without a clock battery can start.
    when = max(saved_at.timetuple()[:6], (1980, 1, 1, 0, 0, 0))
    info = zipfile.ZipInfo(name, when)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    return info


def _without_logins(data: bytes) -> bytes:
    """A kept bundle or settings file without a login an older version left in it. Only lines with an ``@`` are read."""
    if b"@" not in data:
        return data
    lines = data.decode("utf-8", "replace").split("\n")
    return "\n".join(redact_log_line(line) if "@" in line else line for line in lines).encode("utf-8")


def build_zip(
    text_name: str,
    text: str,
    archive: DiagnosticsArchive | None,
    generated_at: datetime,
    *,
    skip: Path | None = None,
    limit_bytes: int = ZIP_LIMIT_BYTES,
) -> bytes:
    """The bundle *text* with the archive beside it, newest file first until the ZIP is full.

    *skip* is the archive's own copy of *text*.
    """
    files: list[SavedFile] = []
    if archive is not None:
        archive.flush()
        files = [f for f in archive.files() if f.path != skip]
    out = io.BytesIO()
    lines = [
        f"{text_name}: the station when this file was made",
        "bundles/: saved by the station itself, named by what happened, and earlier manual ones",
        "settings/: the settings in force from the time in the name on, credentials removed",
        "logs/: the log from the time in the name on",
        "The number each name starts with is the order they were saved in. Times in names are UTC.",
        "",
    ]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        target.writestr(_entry(text_name, generated_at), text.encode("utf-8", "replace"))
        left_out = 0
        for index, saved in enumerate(files):
            try:
                data = _read(saved)
            except (OSError, EOFError, zlib.error):
                lines.append(f"{saved.folder}/{saved.path.name}: could not be read")
                continue
            if saved.folder != LOGS:
                data = _without_logins(data)
            packed = saved.size if saved.path.suffix == ".gz" else len(zlib.compress(data, 6))
            if out.tell() + packed + (index + 2) * _ENTRY_OVERHEAD > limit_bytes:
                left_out = len(files) - index
                break
            target.writestr(_entry(f"{saved.folder}/{saved.path.name.removesuffix('.gz')}", saved.saved_at), data)
        if left_out:
            assert archive is not None
            lines.append(f"Left out for size: the {left_out} oldest files. They are on the station in {archive.root}.")
        target.writestr(_entry(_CONTENTS, generated_at), "\n".join(lines) + "\n")
    return out.getvalue()
