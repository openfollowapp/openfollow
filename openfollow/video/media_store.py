# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Device-local media store for the Media Gallery video source.

Holds operator-uploaded still images and short looping clips, plus the
read-only bundled defaults (Stage, Concert, Festival, Grey). This module
is the single source of truth for the storage layout, id rules, hard caps, and
upload validation shared by the gallery plugin (``video/inputs/testpattern.py``) and the web routes.

The storage directory is device-local *by construction* (resolved per host,
never a config field), so nothing here ever crosses machines.

Heavy media operations (decode, scale, encode, probe) run through GStreamer
behind the ``_render_jpeg`` / ``_probe_video`` seams.
Everything security-relevant – the format allowlist, the byte-size caps, the
id / traversal rules, and the codec / dimension / fps / duration checks – is
pure Python so it is fully exercised without a live pipeline.

Trust boundary for clips: uploaded WebM is stored *verbatim* (no transcode) and
later handed to ``decodebin`` for the thumbnail and for live playback. Images
are re-encoded on store (a JPEG round-trip discards any trailing/polyglot data),
but a clip's bytes are not normalised, so the barrier between an uploaded file
and the decoder is the up-front validation (magic-byte container check +
``GstDiscoverer`` codec / dimension / fps / duration limits) plus GStreamer's
own decode robustness. This is acceptable under the LAN threat model – the
uploader is an authenticated operator on an isolated show network, and
transcoding VP8 on a Pi is too costly to run on every upload. A hostile-input
hardening step (server-side transcode / stricter demux) would go here.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import secrets
import shutil
import stat
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from openfollow.station_dir import station_dir
from openfollow.video.source_limits import MAX_FPS, MAX_LONG_SIDE, MAX_SHORT_SIDE, OverLimit, over_limits

logger = logging.getLogger(__name__)

# Serialises the capacity-check-then-write across concurrent web uploads so two
# simultaneous saves can't both pass the check and overshoot MAX_ITEMS /
# MAX_TOTAL_BYTES (the web routes run in WSGI worker threads).
_store_lock = threading.Lock()

# -- Reserved defaults --------------------------------------------------------

DEFAULT_STAGE_ID = "default:stage"
DEFAULT_CONCERT_ID = "default:concert"
DEFAULT_FESTIVAL_ID = "default:festival"
DEFAULT_GREY_ID = "default:grey"
# Ordered for display: defaults always render first in the grid.
DEFAULT_IDS: tuple[str, ...] = (
    DEFAULT_STAGE_ID,
    DEFAULT_CONCERT_ID,
    DEFAULT_FESTIVAL_ID,
    DEFAULT_GREY_ID,
)
# The AppConfig default for ``testpattern_selected_media``.
DEFAULT_SELECTED_MEDIA = DEFAULT_STAGE_ID

# -- Storage location ---------------------------------------------------------

# Mirrors ``resolve_detection_storage_path``: the NVMe location when the drive
# is mounted, otherwise a folder beside the config file. Device-local by
# construction, so it is never stored in config and never exported.
_NVME_MOUNTPOINT = "/mnt/nvme"
_NVME_MEDIA_STORAGE = "/mnt/nvme/openfollow/media"
_LOCAL_STORAGE_DIRNAME = "media"

# Stage default asset – the single source of truth for its location and the
# JPG-preferred-over-SVG ordering, shared with the gallery plugin.
STAGE_ASSET_JPG = Path(__file__).parent / "inputs" / "assets" / "stage_default.jpg"
STAGE_ASSET_SVG = STAGE_ASSET_JPG.with_suffix(".svg")
# A concert stage from the back truss, rendered by scripts/gen_concert_default.py.
CONCERT_ASSET_JPG = STAGE_ASSET_JPG.with_name("concert_default.jpg")
# A festival stage from the front truss, rendered by scripts/gen_festival_default.py.
FESTIVAL_ASSET_JPG = STAGE_ASSET_JPG.with_name("festival_default.jpg")

# -- Hard caps ----------------------------------------------------------------

# Byte unit for the caps below and the operator-facing "max N MB" messages.
BYTES_PER_MB = 1024 * 1024

# Gallery total budget – bundled defaults are excluded from both counts. Sized
# to stay comfortable on an SD-card-only Pi while holding a useful library.
MAX_ITEMS = 100
MAX_TOTAL_BYTES = 1024 * BYTES_PER_MB  # 1 GiB

# Per-upload ceilings. Images are normalised down on store, so the image cap
# only bounds the transient upload spool; the clip cap bounds the stored clip.
MAX_IMAGE_UPLOAD_BYTES = 32 * BYTES_PER_MB
MAX_VIDEO_UPLOAD_BYTES = 64 * BYTES_PER_MB

# -- Image normalisation ------------------------------------------------------

IMAGE_MAX_DIM = 1920  # longest side for normalised uploads
THUMB_MAX_DIM = 320  # longest side for grid thumbnails
JPEG_QUALITY = 85

# -- Video limits -------------------------------------------------------------

VIDEO_CODEC = "vp8"
VIDEO_MAX_DURATION_S = 60
# Absorbs container rounding (e.g. a 60.04 s duration).
_DURATION_TOLERANCE_S = 0.5

# -- Id / file conventions ----------------------------------------------------

# User media lands as ``<id>.<ext>`` with the thumbnail as ``<id>.thumb.jpg``.
# ``\A``/``\Z`` (not ``^``/``$``): ``$`` also matches just before a trailing
# newline, so ``<id>\n`` would slip past the canonical-id gate that every
# traversal defence rests on. ``\Z`` anchors the very end of the string.
_USER_ID_RE = re.compile(r"\A[0-9a-f]{16}\Z")
_IMAGE_EXT = "jpg"
_VIDEO_EXT = "webm"
_THUMB_SUFFIX = ".thumb.jpg"
# A Setup Wizard entry's saved camera and grid, ``<id>.toml``; its presence is what makes the entry the wizard's.
_SETTINGS_SUFFIX = ".toml"
_USER_FILE_RE = re.compile(r"\A(?P<id>[0-9a-f]{16})\.(?P<ext>jpg|webm)\Z")


# What the operator sees when the store cannot be written; the log names the path.
STORE_WRITE_FAILED = "Could not write to the gallery's storage folder."
STORE_WRITE_ACTION = "Download a diagnostics bundle."


class MediaStoreError(Exception):
    """A media operation failed in a way the operator should see.

    ``message`` is safe to surface verbatim in the web UI – it names the
    specific limit or format problem and never leaks a filesystem path.
    ``action`` is one short next step, kept apart from it, or "".
    """

    def __init__(self, message: str, action: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.action = action


@dataclass(frozen=True)
class MediaItem:
    """A gallery entry – a bundled default or a stored user file."""

    media_id: str
    kind: str  # "image" | "video" | "grey" | "stage"
    read_only: bool
    path: Path | None  # bundled-synthetic (grey) has no backing file
    size_bytes: int
    label: str


@dataclass(frozen=True)
class VideoProbe:
    """Result of probing an uploaded clip (one video stream)."""

    codec: str
    width: int
    height: int
    fps: float
    duration_s: float


# -- Storage path -------------------------------------------------------------


def resolve_media_storage_path() -> Path:
    """Return the device-local media directory (does not create it).

    NVMe location when ``/mnt/nvme`` is a real mountpoint, otherwise a ``media``
    folder beside the config file. Idempotent and host-specific.
    """
    if os.path.ismount(_NVME_MOUNTPOINT):
        return Path(_NVME_MEDIA_STORAGE)
    return station_dir() / _LOCAL_STORAGE_DIRNAME


def _store_failed(storage: Path, exc: OSError) -> MediaStoreError:
    logger.error("Media store %s cannot be written: %s", storage, exc)
    return MediaStoreError(STORE_WRITE_FAILED, STORE_WRITE_ACTION)


def _ensure_storage_dir() -> Path:
    path = resolve_media_storage_path()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _store_failed(path, exc) from exc
    return path


def stage_asset_path() -> Path | None:
    """Backing file for the Stage default (JPG preferred, SVG fallback).

    The single resolver for the bundled Stage asset, shared with the gallery
    plugin (which maps the returned suffix to a GStreamer decoder).
    """
    if STAGE_ASSET_JPG.exists():
        return STAGE_ASSET_JPG
    if STAGE_ASSET_SVG.exists():
        return STAGE_ASSET_SVG
    return None


# -- Id rules -----------------------------------------------------------------


def is_default(media_id: str) -> bool:
    """True for a reserved bundled-default id."""
    return media_id in DEFAULT_IDS


def is_read_only(media_id: str) -> bool:
    """True when the id may not be deleted, downloaded, or overwritten."""
    return is_default(media_id)


def is_valid_id(media_id: str) -> bool:
    """True for a reserved default or a well-formed user id.

    Rejects traversal (``..``, slashes) and any non-canonical token – the only
    user ids that exist are the 16-hex names this module generates.
    """
    return is_default(media_id) or bool(_USER_ID_RE.match(media_id))


def _new_user_id(storage: Path) -> str:
    """A fresh 16-hex id with no existing file collision."""
    while True:
        candidate = secrets.token_hex(8)
        taken = (f"{candidate}.{_IMAGE_EXT}", f"{candidate}.{_VIDEO_EXT}", f"{candidate}{_SETTINGS_SUFFIX}")
        if not any((storage / name).exists() for name in taken):
            return candidate


# -- Listing / resolution -----------------------------------------------------


def _bundled_image(media_id: str, path: Path, label: str) -> MediaItem | None:
    # Without its file the default is not offered, and a selection of it falls back to Stage.
    if not path.is_file():
        return None
    return MediaItem(media_id, "image", True, path, path.stat().st_size, label)


def _default_item(media_id: str) -> MediaItem | None:
    if media_id == DEFAULT_GREY_ID:
        return MediaItem(DEFAULT_GREY_ID, "grey", True, None, 0, "Grey")
    if media_id == DEFAULT_CONCERT_ID:
        return _bundled_image(DEFAULT_CONCERT_ID, CONCERT_ASSET_JPG, "Concert")
    if media_id == DEFAULT_FESTIVAL_ID:
        return _bundled_image(DEFAULT_FESTIVAL_ID, FESTIVAL_ASSET_JPG, "Festival")
    asset = stage_asset_path()
    size = asset.stat().st_size if asset is not None else 0
    return MediaItem(DEFAULT_STAGE_ID, "stage", True, asset, size, "Stage")


def _user_item(path: Path, *, size: int | None = None) -> MediaItem:
    match = _USER_FILE_RE.match(path.name)
    if match is None:  # pragma: no cover - callers pass only regex-matched paths
        raise MediaStoreError("Not a gallery media file.")
    ext = match.group("ext")
    kind = "video" if ext == _VIDEO_EXT else "image"
    if size is None:
        size = path.stat().st_size
    return MediaItem(match.group("id"), kind, False, path, size, match.group("id"))


def _stat_user_files(storage: Path) -> list[tuple[Path, os.stat_result]]:
    """``(path, stat)`` for each user media file, newest first.

    One guarded ``stat`` per file: an entry that vanishes between ``iterdir``
    and its ``stat`` (a concurrent delete runs in a separate request thread) is
    skipped rather than raised on, so a delete during a grid render can't 500
    the listing. The single stat feeds the regular-file test, the mtime sort,
    the listing sizes, and the capacity accounting so none of them re-stat.
    """
    if not storage.is_dir():
        return []
    dated: list[tuple[float, Path, os.stat_result]] = []
    for f in storage.iterdir():
        if not _USER_FILE_RE.match(f.name):
            continue
        try:
            info = f.stat()
        except OSError:
            continue  # removed between iterdir() and stat()
        if stat.S_ISREG(info.st_mode):
            dated.append((info.st_mtime, f, info))
    dated.sort(key=lambda entry: entry[0], reverse=True)
    return [(f, info) for _, f, info in dated]


def list_media() -> list[MediaItem]:
    """Every gallery entry: the bundled defaults first, then user media newest-first.

    A store that cannot be listed lists the defaults alone, so the grid still renders.
    """
    items = [item for item in map(_default_item, DEFAULT_IDS) if item is not None]
    storage = resolve_media_storage_path()
    try:
        files = _stat_user_files(storage)
    except OSError as exc:
        logger.error("Media store %s cannot be listed: %s", storage, exc)
        return items
    items.extend(_user_item(f, size=info.st_size) for f, info in files)
    return items


def resolve(media_id: str) -> MediaItem | None:
    """Look up an id. Returns ``None`` when it cannot be resolved.

    A ``None`` result is the caller's cue to fall back to the Stage default –
    this is what makes a hand-edited / deleted selection degrade silently.
    """
    if not is_valid_id(media_id):
        return None
    if is_default(media_id):
        return _default_item(media_id)
    storage = resolve_media_storage_path()
    for ext in (_IMAGE_EXT, _VIDEO_EXT):
        path = storage / f"{media_id}.{ext}"
        if path.is_file():
            return _user_item(path)
    return None


def thumb_path(media_id: str) -> Path | None:
    """Stored thumbnail path for a user media id, if present."""
    if not _USER_ID_RE.match(media_id):
        return None
    path = resolve_media_storage_path() / f"{media_id}{_THUMB_SUFFIX}"
    return path if path.is_file() else None


def download_path(media_id: str) -> Path | None:
    """Path served by the download route. ``None`` for defaults (not downloadable)."""
    item = resolve(media_id)
    if item is None or item.read_only or item.path is None:
        return None
    return item.path


# -- Capacity -----------------------------------------------------------------


def _current_usage(storage: Path) -> tuple[int, int]:
    """(item count, total bytes) of user media – thumbnails and defaults excluded."""
    files = _stat_user_files(storage)
    return len(files), sum(info.st_size for _, info in files)


def _capacity_refusal(count: int, total: int, incoming_bytes: int) -> str | None:
    """Why one more file of ``incoming_bytes`` does not fit beside ``count`` files of ``total`` bytes, or ``None``."""
    if count + 1 > MAX_ITEMS:
        return f"Gallery is full ({MAX_ITEMS} items). Delete some media first."
    if total + incoming_bytes > MAX_TOTAL_BYTES:
        limit_mb = MAX_TOTAL_BYTES // BYTES_PER_MB
        return f"Gallery storage limit reached ({limit_mb} MB). Delete some media first."
    return None


def _enforce_capacity(storage: Path, incoming_bytes: int) -> None:
    refusal = _capacity_refusal(*_current_usage(storage), incoming_bytes)
    if refusal is not None:
        raise MediaStoreError(refusal)


# -- Format sniffing ----------------------------------------------------------


def _sniff_format(header: bytes) -> str | None:
    """Identify a media container from its leading bytes.

    Only the allowlisted formats are recognised; everything else (GIF, BMP,
    TIFF, SVG, ...) returns ``None`` and is rejected. Never trust the upload's
    extension or Content-Type.
    """
    if header[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if header[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "webp"
    if header[:4] == b"\x1a\x45\xdf\xa3":  # EBML header (Matroska / WebM)
        return "webm"
    return None


def _read_header(path: Path, size: int = 16) -> bytes:
    with path.open("rb") as fh:
        return fh.read(size)


# -- Video validation rules (pure) --------------------------------------------


def validate_video_probe(probe: VideoProbe) -> None:
    """Raise ``MediaStoreError`` if a probed clip violates the gallery limits."""
    if probe.codec != VIDEO_CODEC:
        got = probe.codec or "unknown"
        raise MediaStoreError(f"Video must be VP8 in WebM (got {got}). See the help drawer for an ffmpeg recipe.")
    over = over_limits(probe.width, probe.height, probe.fps)
    if OverLimit.RESOLUTION in over:
        raise MediaStoreError(
            f"Video resolution {probe.width}x{probe.height} exceeds the "
            f"{MAX_LONG_SIDE}x{MAX_SHORT_SIDE} limit (either orientation)."
        )
    if OverLimit.FRAME_RATE in over:
        raise MediaStoreError(f"Video frame rate {probe.fps:.0f} fps exceeds the {MAX_FPS} fps limit.")
    # A non-positive duration means the container declared no length (probe maps
    # the unknown-duration sentinel to 0). Fail closed – an unknown-length clip
    # must not bypass the ≤60 s cap.
    if probe.duration_s <= 0:
        raise MediaStoreError("Could not determine the clip's duration. Re-export it so its length is known.")
    if probe.duration_s > VIDEO_MAX_DURATION_S + _DURATION_TOLERANCE_S:
        raise MediaStoreError(f"Video is {probe.duration_s:.0f} s; the limit is {VIDEO_MAX_DURATION_S} s.")


# -- Save paths ---------------------------------------------------------------


def _part_path(dest: Path) -> Path:
    return dest.with_name(dest.name + ".part")


def _write_atomic(dest: Path, data: bytes) -> None:
    tmp = _part_path(dest)
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def _discard_partial(dest: Path) -> None:
    """Remove what a failed write left behind, so no half-written file lists as media."""
    for path in (dest, _part_path(dest)):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _write_thumb(storage: Path, media_id: str, source: Path) -> None:
    """Render and store the grid thumbnail for a just-saved media file.

    A thumbnail failure must not orphan the main file, so it is best-effort:
    the tile simply renders without a thumbnail until a later refresh.
    """
    try:
        data = _render_jpeg(source, max_dim=THUMB_MAX_DIM)
    except MediaStoreError:
        logger.warning("Thumbnail render failed for %s", media_id)
        return
    thumb = storage / f"{media_id}{_THUMB_SUFFIX}"
    try:
        _write_atomic(thumb, data)
    except OSError as exc:
        _discard_partial(thumb)
        logger.warning("Thumbnail for %s cannot be written: %s", media_id, exc)


def _commit_media(
    storage: Path,
    ext: str,
    incoming_bytes: int,
    writer: Callable[[Path], object],
    *,
    replaces: Callable[[Path, int], list[str]] | None = None,
    keep: Callable[[], str] = str,
    keep_guard: AbstractContextManager[object] | None = None,
) -> MediaItem:
    """Allocate an id and store one media file, then derive its thumbnail.

    The capacity check and the write are serialised under ``_store_lock`` so two
    concurrent uploads can't both pass the check and overshoot the caps.
    ``writer`` performs the kind-specific write (re-encoded image, verbatim
    JPEG, or a clip move) into the ``dest`` path it is handed. ``replaces``,
    in place of the capacity check, names the items that make room; they are
    deleted only once the write succeeded (``_replace``), under ``keep_guard``:
    the lock every writer of the selection, read by ``keep``, holds.
    """
    with _store_lock:
        doomed: list[str] = []
        try:
            if replaces is None:
                _enforce_capacity(storage, incoming_bytes)
            else:
                doomed = replaces(storage, incoming_bytes)
            media_id = _new_user_id(storage)
        except OSError as exc:
            raise _store_failed(storage, exc) from exc
        dest = storage / f"{media_id}.{ext}"
        try:
            writer(dest)
        except OSError as exc:
            _discard_partial(dest)
            raise _store_failed(storage, exc) from exc
        if doomed:
            _replace(storage, media_id, incoming_bytes, doomed, keep, keep_guard)
    _write_thumb(storage, media_id, dest)
    return _user_item(dest)


def _replace(
    storage: Path,
    new_id: str,
    incoming_bytes: int,
    doomed: list[str],
    keep: Callable[[], str],
    keep_guard: AbstractContextManager[object] | None,
) -> None:
    """Delete ``doomed`` to make room for the just-written ``new_id``.

    When the room cannot be freed (one of them was selected meanwhile, the
    selection cannot be read, a delete fails), ``new_id`` is deleted again and
    the capacity refusal raised, so the gallery stays within its caps unless
    that delete fails too.
    """
    with keep_guard or nullcontext():
        try:
            selected: str | None = keep()
        except Exception:
            logger.warning("Media Gallery full: the selection cannot be read, nothing replaced", exc_info=True)
            selected = None
        if selected is not None and selected not in doomed:
            for old_id in doomed:
                try:
                    delete(old_id)
                except MediaStoreError:
                    continue  # deleted by a gallery request meanwhile: its room is free all the same
                except OSError:
                    logger.warning("Media Gallery full: could not delete wizard entry %s", old_id, exc_info=True)
                    continue
                logger.info("Media Gallery full: replaced the oldest Setup Wizard entry %s", old_id)
    count, total = _current_usage(storage)
    refusal = _capacity_refusal(count - 1, total - incoming_bytes, incoming_bytes)
    if refusal is not None:
        try:
            delete(new_id)
        except MediaStoreError:
            pass  # deleted by a gallery request meanwhile
        except OSError:
            logger.warning("Media Gallery full: could not delete the refused entry %s", new_id, exc_info=True)
        raise MediaStoreError(refusal)


def is_jpeg(path: Path) -> bool:
    """True when the file starts as a JPEG."""
    return _sniff_format(_read_header(path)) == "jpeg"


def _wizard_entries_to_replace(storage: Path, incoming_bytes: int, keep: str) -> list[str]:
    """The oldest wizard entries but ``keep`` whose room lets the new one fit; raises when all of them would not.

    Settings left without their picture by an interrupted save are removed first.
    """
    for settings in storage.glob(f"*{_SETTINGS_SUFFIX}"):
        media_id = settings.name.removesuffix(_SETTINGS_SUFFIX)
        if _USER_ID_RE.match(media_id) and not (storage / f"{media_id}.{_IMAGE_EXT}").exists():
            settings.unlink(missing_ok=True)
    files = _stat_user_files(storage)
    count, total = len(files), sum(info.st_size for _, info in files)
    doomed: list[str] = []
    for path, info in reversed(files):
        if _capacity_refusal(count, total, incoming_bytes) is None:
            break
        media_id = path.name.removesuffix(f".{_IMAGE_EXT}")
        if (
            path.suffix == f".{_IMAGE_EXT}"
            and media_id != keep
            and (storage / f"{media_id}{_SETTINGS_SUFFIX}").is_file()
        ):
            doomed.append(media_id)
            count, total = count - 1, total - info.st_size
    refusal = _capacity_refusal(count, total, incoming_bytes)
    if refusal is not None:
        raise MediaStoreError(refusal)
    return doomed


def save_wizard_snapshot(
    staged: Path,
    settings: str,
    *,
    keep: Callable[[], str] = str,
    keep_guard: AbstractContextManager[object] | None = None,
) -> MediaItem:
    """Store the Setup Wizard's snapshot as a gallery image, with ``settings`` beside it as ``<id>.toml``.

    The snapshot is re-encoded like an upload, never stored verbatim. A full
    gallery gives up its oldest wizard entries, never the id ``keep`` returns
    (read again under ``keep_guard`` before anything is deleted), and only
    once the new entry is written; uploads, captures and the bundled defaults
    are never replaced. The settings file is written first, so a listed
    wizard image always has it.
    """
    if staged.stat().st_size > MAX_IMAGE_UPLOAD_BYTES:
        limit_mb = MAX_IMAGE_UPLOAD_BYTES // BYTES_PER_MB
        raise MediaStoreError(f"Snapshot too large (max {limit_mb} MB).")
    if not is_jpeg(staged):
        raise MediaStoreError("The snapshot is not a JPEG.")
    storage = _ensure_storage_dir()
    normalised = _render_jpeg(staged, max_dim=IMAGE_MAX_DIM)

    def write(dest: Path) -> None:
        sidecar = dest.with_suffix(_SETTINGS_SUFFIX)
        _write_atomic(sidecar, settings.encode("utf-8"))
        try:
            _write_atomic(dest, normalised)
        except BaseException:
            sidecar.unlink(missing_ok=True)
            raise

    def replaces(storage: Path, incoming_bytes: int) -> list[str]:
        try:
            selected = keep()
        except Exception:
            # Planned as if nothing were selected: ``_replace`` reads it again before deleting anything.
            logger.warning("Media Gallery: the selection cannot be read", exc_info=True)
            selected = ""
        return _wizard_entries_to_replace(storage, incoming_bytes, selected)

    return _commit_media(
        storage, _IMAGE_EXT, len(normalised), write, replaces=replaces, keep=keep, keep_guard=keep_guard
    )


def save_uploaded_image(staged: Path) -> MediaItem:
    """Validate, normalise, and store an uploaded still image.

    ``staged`` is the raw upload on disk (the caller spools and discards it).
    On success the image is decoded, scaled to ``IMAGE_MAX_DIM``, and re-encoded
    to JPEG; the original staged file is left for the caller to remove.
    """
    size = staged.stat().st_size
    if size > MAX_IMAGE_UPLOAD_BYTES:
        limit_mb = MAX_IMAGE_UPLOAD_BYTES // BYTES_PER_MB
        raise MediaStoreError(f"Image too large (max {limit_mb} MB).")
    # WebP decode rides on gstreamer1.0-plugins-bad (webpdec), a required
    # system dependency the SRT/RTSP plugins also need, so it is always present.
    fmt = _sniff_format(_read_header(staged))
    if fmt not in {"jpeg", "png", "webp"}:
        raise MediaStoreError("Unsupported image format. Use JPEG, PNG, or WebP.")

    storage = _ensure_storage_dir()
    normalised = _render_jpeg(staged, max_dim=IMAGE_MAX_DIM)
    return _commit_media(storage, _IMAGE_EXT, len(normalised), lambda dest: _write_atomic(dest, normalised))


def save_captured_frame(jpeg_bytes: bytes) -> MediaItem:
    """Store a clean frame captured from a live source, verbatim.

    Capture keeps the source's native resolution (no downscale); the bytes are
    already JPEG (from the snapshot provider). Only a thumbnail is derived.
    """
    if _sniff_format(jpeg_bytes[:16]) != "jpeg":
        raise MediaStoreError("Captured frame is not a JPEG.")
    storage = _ensure_storage_dir()
    return _commit_media(storage, _IMAGE_EXT, len(jpeg_bytes), lambda dest: _write_atomic(dest, jpeg_bytes))


def save_uploaded_video(staged: Path) -> MediaItem:
    """Validate and store an uploaded VP8/WebM clip verbatim (no transcode).

    ``staged`` is moved into the store on success, so it must live on a path the
    caller no longer owns afterwards.
    """
    size = staged.stat().st_size
    if size > MAX_VIDEO_UPLOAD_BYTES:
        limit_mb = MAX_VIDEO_UPLOAD_BYTES // BYTES_PER_MB
        raise MediaStoreError(f"Video too large (max {limit_mb} MB).")
    if _sniff_format(_read_header(staged)) != "webm":
        raise MediaStoreError("Unsupported video container. Use WebM (VP8).")

    validate_video_probe(_probe_video(staged))

    # The bytes are moved in unmodified – no transcode. The container check
    # above plus the probe limits are the only normalisation before decodebin
    # sees this file; see the module docstring's "Trust boundary for clips".
    storage = _ensure_storage_dir()
    return _commit_media(storage, _VIDEO_EXT, size, lambda dest: shutil.move(str(staged), str(dest)))


def save_upload(staged: Path) -> MediaItem:
    """Validate and store an uploaded file, dispatching on its sniffed format.

    Images (JPEG/PNG/WebP) are normalised to JPEG; WebM/VP8 clips are stored
    verbatim. Anything else is rejected before any heavy work.
    """
    fmt = _sniff_format(_read_header(staged))
    if fmt in {"jpeg", "png", "webp"}:
        return save_uploaded_image(staged)
    if fmt == "webm":
        return save_uploaded_video(staged)
    raise MediaStoreError("Unsupported file. Upload a JPEG, PNG, or WebP image, or a VP8 WebM clip.")


def delete(media_id: str) -> None:
    """Remove a user media file, its thumbnail and its saved settings. Refuses defaults / unknowns."""
    if is_read_only(media_id):
        raise MediaStoreError("Default media cannot be deleted.")
    item = resolve(media_id)
    if item is None or item.path is None:
        raise MediaStoreError("Media not found.")
    item.path.unlink(missing_ok=True)
    storage = resolve_media_storage_path()
    for suffix in (_THUMB_SUFFIX, _SETTINGS_SUFFIX):
        (storage / f"{media_id}{suffix}").unlink(missing_ok=True)


# -- GStreamer seams ----------------------------------------------------------
#
# These wrap the only GStreamer-dependent work. Tests monkeypatch them; the real
# pipelines below are verified on-device. Each raises ``MediaStoreError`` on
# failure so callers handle media problems uniformly.


def _render_jpeg(source: Path, *, max_dim: int) -> bytes:  # pragma: no cover - GStreamer, verified on-device
    """Decode the first frame of an image/video file to a scaled JPEG.

    Aspect ratio is preserved; the longest side is capped at ``max_dim`` and the
    frame is never upscaled (the capsfilter range lets ``videoscale`` keep a
    smaller source as-is). Used for image normalisation and for image/video
    thumbnails alike – ``decodebin`` handles both.
    """
    pipeline = None
    try:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gst

        Gst.init(None)

        pipeline = Gst.parse_launch(
            "filesrc name=src ! decodebin ! videoconvert ! videoscale ! "
            f"video/x-raw,width=(int)[1,{max_dim}],height=(int)[1,{max_dim}],pixel-aspect-ratio=(fraction)1/1 ! "
            "jpegenc ! appsink name=sink"
        )
        pipeline.get_by_name("src").set_property("location", str(source))
        sink = pipeline.get_by_name("sink")

        pipeline.set_state(Gst.State.PAUSED)
        pipeline.get_state(5 * Gst.SECOND)  # block until preroll / error
        sample = sink.emit("pull-preroll")
        if sample is None:
            raise MediaStoreError("Could not decode media.")
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if not ok:
            raise MediaStoreError("Could not read decoded frame.")
        try:
            return bytes(mapinfo.data)
        finally:
            buf.unmap(mapinfo)
    except MediaStoreError:
        raise
    except Exception as exc:
        raise MediaStoreError("Could not decode media.") from exc
    finally:
        if pipeline is not None:
            try:
                pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass


def _probe_video(source: Path) -> VideoProbe:  # pragma: no cover - GStreamer, verified on-device
    """Read codec / dimensions / fps / duration from a clip via GstDiscoverer."""
    try:
        import gi

        gi.require_version("Gst", "1.0")
        gi.require_version("GstPbutils", "1.0")
        from gi.repository import Gst, GstPbutils

        Gst.init(None)
        discoverer = GstPbutils.Discoverer.new(5 * Gst.SECOND)
        info = discoverer.discover_uri(source.absolute().as_uri())
        streams = info.get_video_streams()
        if not streams:
            raise MediaStoreError("No video stream found in clip.")
        stream = streams[0]
        struct = stream.get_caps().get_structure(0)
        codec = struct.get_name().removeprefix("video/x-")
        denom = stream.get_framerate_denom() or 1
        fps = stream.get_framerate_num() / denom
        raw_duration = info.get_duration()
        # GstDiscoverer returns GST_CLOCK_TIME_NONE (a u64 sentinel) when the
        # container declares no duration. Map it to 0 – ``validate_video_probe``
        # rejects a non-positive duration, so an unknown-length clip fails closed
        # rather than dividing the sentinel into a ~1.8e10 s value (or sneaking
        # under the cap).
        if raw_duration is None or raw_duration == Gst.CLOCK_TIME_NONE:
            duration_s = 0.0
        else:
            duration_s = raw_duration / Gst.SECOND
        return VideoProbe(codec, stream.get_width(), stream.get_height(), fps, duration_s)
    except MediaStoreError:
        raise
    except Exception as exc:
        raise MediaStoreError("Could not read video metadata.") from exc
