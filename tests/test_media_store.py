# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Unit tests for the Media Gallery store.

The GStreamer seams (``_render_jpeg``, ``_probe_video``) are monkeypatched, so
the storage layout, id rules, hard caps, format allowlist, and video-limit
checks are all exercised without a live pipeline. ``_render_jpeg`` itself is
run on real pictures at the end of the file.
"""

from __future__ import annotations

import errno
import os
import random
import struct
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from openfollow.video import media_store as ms
from openfollow.video.source_limits import over_limits
from tests._real_gst import real_gst

pytestmark = pytest.mark.unit

# Leading bytes for each container the sniffer recognises (or rejects).
_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 12
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
_WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 4
_WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 12
_GIF = b"GIF89a" + b"\x00" * 10


@pytest.fixture
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the store at a temp dir."""
    media_dir = tmp_path / "media"
    monkeypatch.setattr(ms, "resolve_media_storage_path", lambda: media_dir)
    return media_dir


def _fake_render(source: Path, *, max_dim: int) -> bytes:
    return f"jpeg-{max_dim}".encode()


def _staged(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _valid_probe(**overrides: object) -> ms.VideoProbe:
    base = {"codec": "vp8", "width": 1280, "height": 720, "fps": 30.0, "duration_s": 10.0}
    base.update(overrides)
    return ms.VideoProbe(**base)  # type: ignore[arg-type]


# -- storage path -------------------------------------------------------------


def test_storage_path_uses_nvme_when_mounted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms.os.path, "ismount", lambda p: p == ms._NVME_MOUNTPOINT)
    assert ms.resolve_media_storage_path() == Path(ms._NVME_MEDIA_STORAGE)


def test_storage_path_falls_back_to_workdir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms.os.path, "ismount", lambda p: False)
    assert ms.resolve_media_storage_path().name == "media"


# -- id rules -----------------------------------------------------------------


@pytest.mark.parametrize(
    "media_id",
    [ms.DEFAULT_STAGE_ID, ms.DEFAULT_CONCERT_ID, ms.DEFAULT_FESTIVAL_ID, ms.DEFAULT_GREY_ID, "0123456789abcdef"],
)
def test_valid_ids(media_id: str) -> None:
    assert ms.is_valid_id(media_id)


@pytest.mark.parametrize(
    "media_id",
    [
        "..",
        "../etc/passwd",
        "a/b",
        "abc",
        "0123456789ABCDEF",  # uppercase not generated
        "0123456789abcde",  # 15 chars
        "0123456789abcdef0",  # 17 chars
        "0123456789abcdef\n",  # trailing newline - rejected by \Z, not $
        "\n0123456789abcdef",  # leading newline
        "0123456789abcdef\nx",  # embedded newline
        "",
        "default:bogus",
    ],
)
def test_invalid_ids(media_id: str) -> None:
    assert not ms.is_valid_id(media_id)


def test_defaults_are_read_only() -> None:
    assert ms.is_read_only(ms.DEFAULT_STAGE_ID)
    assert ms.is_read_only(ms.DEFAULT_CONCERT_ID)
    assert ms.is_read_only(ms.DEFAULT_FESTIVAL_ID)
    assert ms.is_read_only(ms.DEFAULT_GREY_ID)
    assert not ms.is_read_only("0123456789abcdef")


# -- listing / resolution -----------------------------------------------------


def test_list_media_defaults_only_when_empty(storage: Path) -> None:
    items = ms.list_media()
    assert [i.media_id for i in items] == [
        ms.DEFAULT_STAGE_ID,
        ms.DEFAULT_CONCERT_ID,
        ms.DEFAULT_FESTIVAL_ID,
        ms.DEFAULT_GREY_ID,
    ]
    assert all(i.read_only for i in items)


def test_resolve_defaults(storage: Path) -> None:
    stage = ms.resolve(ms.DEFAULT_STAGE_ID)
    grey = ms.resolve(ms.DEFAULT_GREY_ID)
    assert stage is not None and stage.kind == "stage" and stage.path is not None
    assert grey is not None and grey.kind == "grey" and grey.path is None


_BUNDLED_PICTURES = [
    pytest.param(ms.DEFAULT_CONCERT_ID, "CONCERT_ASSET_JPG", "Concert", id="concert"),
    pytest.param(ms.DEFAULT_FESTIVAL_ID, "FESTIVAL_ASSET_JPG", "Festival", id="festival"),
]


@pytest.mark.parametrize(("media_id", "asset", "label"), _BUNDLED_PICTURES)
def test_resolve_a_bundled_picture(storage: Path, media_id: str, asset: str, label: str) -> None:
    path = getattr(ms, asset)
    item = ms.resolve(media_id)
    assert item is not None and item.label == label and item.kind == "image" and item.read_only
    assert item.path == path and item.size_bytes == path.stat().st_size


@pytest.mark.parametrize(("media_id", "asset", "label"), _BUNDLED_PICTURES)
def test_a_bundled_picture_ships_as_a_full_hd_jpeg(media_id: str, asset: str, label: str) -> None:
    data = getattr(ms, asset).read_bytes()
    assert data[:3] == b"\xff\xd8\xff"
    # The frame header (baseline SOF0 or progressive SOF2) carries height, then width.
    at = next(i for i in range(2, len(data) - 9) if data[i] == 0xFF and data[i + 1] in (0xC0, 0xC2))
    assert struct.unpack(">HH", data[at + 5 : at + 9]) == (1080, 1920)


@pytest.mark.parametrize(("media_id", "asset", "label"), _BUNDLED_PICTURES)
def test_without_its_file_a_bundled_picture_is_not_offered(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, media_id: str, asset: str, label: str
) -> None:
    monkeypatch.setattr(ms, asset, tmp_path / "missing.jpg")
    offered = [i.media_id for i in ms.list_media()]
    assert media_id not in offered and len(offered) == len(ms.DEFAULT_IDS) - 1
    assert ms.resolve(media_id) is None


def test_resolve_unknown_and_invalid_return_none(storage: Path) -> None:
    assert ms.resolve("0123456789abcdef") is None  # well-formed but absent
    assert ms.resolve("../secret") is None  # traversal rejected by id rule


# -- image upload -------------------------------------------------------------


def test_save_uploaded_image_normalises_and_thumbnails(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    item = ms.save_uploaded_image(_staged(tmp_path, "u.png", _PNG))

    assert item.kind == "image" and not item.read_only
    main = storage / f"{item.media_id}.jpg"
    thumb = storage / f"{item.media_id}.thumb.jpg"
    assert main.read_bytes() == f"jpeg-{ms.IMAGE_MAX_DIM}".encode()  # normalised, not the raw upload
    assert thumb.read_bytes() == f"jpeg-{ms.THUMB_MAX_DIM}".encode()
    assert item in [i for i in ms.list_media() if not i.read_only] or ms.resolve(item.media_id) is not None


def test_save_uploaded_image_accepts_webp(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # webpdec ships in gstreamer1.0-plugins-bad (a required dependency).
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    assert ms.save_uploaded_image(_staged(tmp_path, "a.webp", _WEBP)).kind == "image"


@pytest.mark.parametrize("data", [_GIF, _WEBM, b"not-an-image"])
def test_save_uploaded_image_rejects_disallowed_formats(storage: Path, tmp_path: Path, data: bytes) -> None:
    with pytest.raises(ms.MediaStoreError, match="Unsupported image format"):
        ms.save_uploaded_image(_staged(tmp_path, "x.bin", data))


def test_save_uploaded_image_rejects_oversize(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "MAX_IMAGE_UPLOAD_BYTES", 8)
    with pytest.raises(ms.MediaStoreError, match="Image too large"):
        ms.save_uploaded_image(_staged(tmp_path, "big.png", _PNG + b"x" * 32))


def test_save_uploaded_image_propagates_decode_failure(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(source: Path, *, max_dim: int) -> bytes:
        raise ms.MediaStoreError("Could not decode media.")

    monkeypatch.setattr(ms, "_render_jpeg", boom)
    with pytest.raises(ms.MediaStoreError, match="decode"):
        ms.save_uploaded_image(_staged(tmp_path, "u.png", _PNG))


# -- capture ------------------------------------------------------------------


def test_save_captured_frame_stores_verbatim(storage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    payload = _JPEG + b"native-resolution-frame"
    item = ms.save_captured_frame(payload)

    assert item.kind == "image"
    # Capture keeps original resolution: the main file is the raw frame, untouched.
    assert (storage / f"{item.media_id}.jpg").read_bytes() == payload
    assert (storage / f"{item.media_id}.thumb.jpg").exists()


def test_save_captured_frame_rejects_non_jpeg(storage: Path) -> None:
    with pytest.raises(ms.MediaStoreError, match="not a JPEG"):
        ms.save_captured_frame(_PNG)


# -- video upload -------------------------------------------------------------


def test_save_uploaded_video_stores_verbatim(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "_probe_video", lambda src: _valid_probe())
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    staged = _staged(tmp_path, "clip.webm", _WEBM + b"vp8-payload")
    item = ms.save_uploaded_video(staged)

    assert item.kind == "video"
    assert (storage / f"{item.media_id}.webm").read_bytes() == _WEBM + b"vp8-payload"
    assert not staged.exists()  # moved into the store
    assert (storage / f"{item.media_id}.thumb.jpg").exists()


def test_an_upload_the_disk_cuts_short_leaves_no_clip(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The staged clip comes from another disk, so the move copies it: a full one ends that half way."""
    monkeypatch.setattr(ms, "_probe_video", lambda src: _valid_probe())

    def half(_src: str, dst: str) -> None:
        Path(dst).write_bytes(_WEBM)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ms.shutil, "move", half)
    with pytest.raises(OSError, match="No space left"):
        ms.save_uploaded_video(_staged(tmp_path, "clip.webm", _WEBM + b"vp8-payload"))
    assert list(storage.iterdir()) == []


def test_save_uploaded_video_rejects_non_webm_container(storage: Path, tmp_path: Path) -> None:
    with pytest.raises(ms.MediaStoreError, match="Unsupported video container"):
        ms.save_uploaded_video(_staged(tmp_path, "clip.webm", _JPEG))


def test_save_uploaded_video_rejects_oversize(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "MAX_VIDEO_UPLOAD_BYTES", 8)
    with pytest.raises(ms.MediaStoreError, match="Video too large"):
        ms.save_uploaded_video(_staged(tmp_path, "clip.webm", _WEBM + b"x" * 32))


# -- video limit rules --------------------------------------------------------


def test_validate_video_probe_accepts_within_limits() -> None:
    assert ms.validate_video_probe(_valid_probe(fps=30.4, duration_s=60.4)) is None


@pytest.mark.parametrize(("width", "height"), [(1920, 1080), (1080, 1920), (720, 1280), (1080, 1080)])
def test_a_clip_up_to_full_hd_uploads_in_either_orientation(width: int, height: int) -> None:
    assert ms.validate_video_probe(_valid_probe(width=width, height=height)) is None


@pytest.mark.parametrize(("width", "height"), [(2560, 1080), (1080, 2560), (1200, 1920), (1440, 1440)])
def test_a_clip_past_full_hd_in_either_orientation_is_refused(width: int, height: int) -> None:
    with pytest.raises(
        ms.MediaStoreError, match=rf"{width}x{height} exceeds the 1920x1080 limit \(either orientation\)"
    ):
        ms.validate_video_probe(_valid_probe(width=width, height=height))


@pytest.mark.parametrize(
    ("width", "height", "fps"), [(1080, 1920, 30.0), (2560, 1080, 30.0), (1920, 1080, 30.5), (1920, 1080, 31.0)]
)
def test_the_upload_check_and_the_live_feed_share_one_rule(width: int, height: int, fps: float) -> None:
    """A clip the gallery accepts never raises the live feed's error, and the other way round."""
    live_over = bool(over_limits(width, height, fps))
    try:
        ms.validate_video_probe(_valid_probe(width=width, height=height, fps=fps))
        refused = False
    except ms.MediaStoreError:
        refused = True
    assert refused is live_over


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"codec": "h264"}, "must be VP8"),
        ({"codec": ""}, "unknown"),
        ({"width": 3840, "height": 2160}, "resolution"),
        ({"width": 1921}, "resolution"),
        ({"fps": 60.0}, "frame rate"),
        ({"duration_s": 90.0}, "limit is 60"),
        # Unknown duration (probe maps the sentinel to 0) must fail closed, not
        # sneak under the ≤60 s cap.
        ({"duration_s": 0.0}, "determine the clip"),
        ({"duration_s": -1.0}, "determine the clip"),
    ],
)
def test_validate_video_probe_rejects(overrides: dict[str, object], match: str) -> None:
    with pytest.raises(ms.MediaStoreError, match=match):
        ms.validate_video_probe(_valid_probe(**overrides))


def test_save_uploaded_video_rejects_bad_codec(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "_probe_video", lambda src: _valid_probe(codec="h264"))
    with pytest.raises(ms.MediaStoreError, match="must be VP8"):
        ms.save_uploaded_video(_staged(tmp_path, "clip.webm", _WEBM))


# -- upload dispatch ----------------------------------------------------------


def test_save_upload_dispatches_image(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    assert ms.save_upload(_staged(tmp_path, "u.png", _PNG)).kind == "image"


def test_save_upload_dispatches_video(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "_probe_video", lambda src: _valid_probe())
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    assert ms.save_upload(_staged(tmp_path, "clip.webm", _WEBM + b"vp8")).kind == "video"


def test_save_upload_rejects_unknown_format(storage: Path, tmp_path: Path) -> None:
    with pytest.raises(ms.MediaStoreError, match="Unsupported file"):
        ms.save_upload(_staged(tmp_path, "x.gif", _GIF))


# -- capacity -----------------------------------------------------------------


def test_capacity_blocks_on_item_count(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)
    ms.save_uploaded_image(_staged(tmp_path, "one.png", _PNG))
    with pytest.raises(ms.MediaStoreError, match="full"):
        ms.save_uploaded_image(_staged(tmp_path, "two.png", _PNG))


def test_capacity_blocks_on_total_bytes(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    monkeypatch.setattr(ms, "MAX_TOTAL_BYTES", 4)  # smaller than any normalised payload
    with pytest.raises(ms.MediaStoreError, match="storage limit"):
        ms.save_uploaded_image(_staged(tmp_path, "one.png", _PNG))


# -- delete -------------------------------------------------------------------


def test_delete_removes_file_and_thumbnail(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    item = ms.save_uploaded_image(_staged(tmp_path, "u.png", _PNG))
    ms.delete(item.media_id)
    assert not (storage / f"{item.media_id}.jpg").exists()
    assert not (storage / f"{item.media_id}.thumb.jpg").exists()
    assert ms.resolve(item.media_id) is None


def test_delete_refuses_defaults(storage: Path) -> None:
    with pytest.raises(ms.MediaStoreError, match="cannot be deleted"):
        ms.delete(ms.DEFAULT_STAGE_ID)


def test_delete_unknown_raises(storage: Path) -> None:
    with pytest.raises(ms.MediaStoreError, match="not found"):
        ms.delete("0123456789abcdef")


# -- download / thumb paths ---------------------------------------------------


def test_download_path_excludes_defaults(storage: Path) -> None:
    assert ms.download_path(ms.DEFAULT_STAGE_ID) is None
    assert ms.download_path(ms.DEFAULT_GREY_ID) is None


def test_download_and_thumb_paths_for_user_media(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    item = ms.save_uploaded_image(_staged(tmp_path, "u.png", _PNG))
    assert ms.download_path(item.media_id) == storage / f"{item.media_id}.jpg"
    assert ms.thumb_path(item.media_id) == storage / f"{item.media_id}.thumb.jpg"
    assert ms.thumb_path(ms.DEFAULT_STAGE_ID) is None


# -- listing order ------------------------------------------------------------


def test_list_media_orders_user_files_newest_first(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    first = ms.save_uploaded_image(_staged(tmp_path, "a.png", _PNG))
    second = ms.save_uploaded_image(_staged(tmp_path, "b.png", _PNG))
    os.utime(storage / f"{first.media_id}.jpg", (1000, 1000))
    os.utime(storage / f"{second.media_id}.jpg", (2000, 2000))

    user_ids = [i.media_id for i in ms.list_media() if not i.read_only]
    assert user_ids == [second.media_id, first.media_id]


def test_list_media_skips_vanished_file(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A matching-named entry whose stat() raises models a file removed between
    # the directory listing and its stat by a concurrent delete. It must be
    # skipped, not raise FileNotFoundError and 500 the grid render.
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    item = ms.save_uploaded_image(_staged(tmp_path, "u.png", _PNG))
    dangling = storage / "0123456789abcdef.jpg"
    dangling.symlink_to(storage / "missing-target.jpg")  # stat() -> FileNotFoundError
    user_ids = [i.media_id for i in ms.list_media() if not i.read_only]
    assert user_ids == [item.media_id]


def test_list_media_ignores_non_regular_entry(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A matching-named entry that stats fine but isn't a regular file (here a
    # directory) is not media and must not appear in the gallery.
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    item = ms.save_uploaded_image(_staged(tmp_path, "u.png", _PNG))
    (storage / "1111111111111111.jpg").mkdir()
    user_ids = [i.media_id for i in ms.list_media() if not i.read_only]
    assert user_ids == [item.media_id]


# -- concurrency --------------------------------------------------------------


def test_concurrent_saves_respect_item_cap(storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The store lock serialises the capacity-check-then-write: with MAX_ITEMS=1
    # exactly one of two simultaneous saves wins; the other sees the gallery
    # already full. Without the lock both could observe count 0 and overshoot.
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)
    ms._ensure_storage_dir()  # create the dir before the threads race
    start = threading.Barrier(2)
    results: list[object] = []
    lock = threading.Lock()

    def worker(name: str) -> None:
        staged = _staged(tmp_path, name, _PNG)
        start.wait()  # release both threads together to force contention
        try:
            outcome: object = ms.save_uploaded_image(staged)
        except ms.MediaStoreError as exc:
            outcome = exc
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(f"{i}.png",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    saved = [r for r in results if isinstance(r, ms.MediaItem)]
    errors = [r for r in results if isinstance(r, ms.MediaStoreError)]
    assert len(saved) == 1
    assert len(errors) == 1
    stored = [p for p in storage.iterdir() if p.suffix == ".jpg" and ".thumb" not in p.name]
    assert len(stored) == 1


# -- stage asset fallback -----------------------------------------------------


def test_stage_asset_path_prefers_jpg_then_svg_then_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jpg = tmp_path / "s.jpg"
    svg = tmp_path / "s.svg"
    monkeypatch.setattr(ms, "STAGE_ASSET_JPG", jpg)
    monkeypatch.setattr(ms, "STAGE_ASSET_SVG", svg)

    assert ms.stage_asset_path() is None
    svg.write_bytes(b"x")
    assert ms.stage_asset_path() == svg
    jpg.write_bytes(b"x")
    assert ms.stage_asset_path() == jpg


# -- id collision -------------------------------------------------------------


@pytest.mark.parametrize("taken", ["aaaaaaaaaaaaaaaa.jpg", "aaaaaaaaaaaaaaaa.webm", "aaaaaaaaaaaaaaaa.toml"])
def test_new_user_id_retries_on_collision(storage: Path, monkeypatch: pytest.MonkeyPatch, taken: str) -> None:
    storage.mkdir(parents=True, exist_ok=True)
    (storage / taken).write_bytes(b"x")
    ids = iter(["aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"])
    monkeypatch.setattr(ms.secrets, "token_hex", lambda n: next(ids))
    assert ms._new_user_id(storage) == "bbbbbbbbbbbbbbbb"


# -- best-effort thumbnail ----------------------------------------------------


def test_thumbnail_failure_does_not_orphan_main_file(storage: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(source: Path, *, max_dim: int) -> bytes:
        raise ms.MediaStoreError("thumb render failed")

    monkeypatch.setattr(ms, "_render_jpeg", boom)
    item = ms.save_captured_frame(_JPEG + b"frame")  # only renders the thumbnail

    assert (storage / f"{item.media_id}.jpg").exists()  # main survives
    assert not (storage / f"{item.media_id}.thumb.jpg").exists()  # thumb skipped, not orphaned


# -- format sniffer -----------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (_JPEG, "jpeg"),
        (_PNG, "png"),
        (_WEBP, "webp"),
        (_WEBM, "webm"),
        (_GIF, None),
        (b"BM" + b"\x00" * 14, None),  # BMP
        (b"", None),
    ],
)
def test_sniff_format(data: bytes, expected: str | None) -> None:
    assert ms._sniff_format(data) == expected


# -- Setup Wizard entries -----------------------------------------------------

_SETTINGS = "[camera]\nfov = 61.0\n\n[grid]\nwidth = 12.0\n"


def _wizard_entry(storage: Path, tmp_path: Path, mtime: int, settings: str = _SETTINGS) -> str:
    item = ms.save_wizard_snapshot(_staged(tmp_path, f"snap-{mtime}.jpg", _JPEG), settings)
    os.utime(storage / f"{item.media_id}.jpg", (mtime, mtime))
    return item.media_id


def _upload(storage: Path, tmp_path: Path, mtime: int) -> str:
    item = ms.save_uploaded_image(_staged(tmp_path, f"up-{mtime}.png", _PNG))
    os.utime(storage / f"{item.media_id}.jpg", (mtime, mtime))
    return item.media_id


def test_a_wizard_snapshot_is_re_encoded_with_its_settings_beside_it(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    item = ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG + b"trailing"), _SETTINGS)
    assert (item.kind, item.read_only) == ("image", False)
    assert (storage / f"{item.media_id}.jpg").read_bytes() == f"jpeg-{ms.IMAGE_MAX_DIM}".encode()
    assert (storage / f"{item.media_id}.toml").read_text(encoding="utf-8") == _SETTINGS
    assert (storage / f"{item.media_id}.thumb.jpg").exists()


def test_a_wizard_entry_is_listed_once_and_its_settings_are_not_downloadable(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    item = ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)
    assert [i.media_id for i in ms.list_media() if not i.read_only] == [item.media_id]
    assert ms.download_path(item.media_id) == storage / f"{item.media_id}.jpg"


@pytest.mark.parametrize("data", [_PNG, _WEBP, _GIF, b"not-an-image"], ids=["png", "webp", "gif", "text"])
def test_a_wizard_snapshot_that_is_not_a_jpeg_is_refused_before_any_write(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    with pytest.raises(ms.MediaStoreError, match="not a JPEG"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.bin", data), _SETTINGS)
    assert not storage.exists() or list(storage.iterdir()) == []


def test_an_oversized_wizard_snapshot_is_refused_before_any_write(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    monkeypatch.setattr(ms, "MAX_IMAGE_UPLOAD_BYTES", 8)
    with pytest.raises(ms.MediaStoreError, match="too large"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)
    assert not storage.exists() or list(storage.iterdir()) == []


def test_a_failed_picture_write_leaves_no_settings_behind(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    real_write = ms._write_atomic

    def refuse_the_picture(dest: Path, data: bytes) -> None:
        if dest.suffix == ".jpg":
            raise OSError("disk full")
        real_write(dest, data)

    monkeypatch.setattr(ms, "_write_atomic", refuse_the_picture)
    with pytest.raises(OSError, match="disk full"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)
    assert list(storage.glob("*.toml")) == []


def test_delete_removes_a_wizard_entry_s_settings(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    item = ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)
    ms.delete(item.media_id)
    assert list(storage.iterdir()) == []


@pytest.mark.parametrize("limit", ["MAX_ITEMS", "MAX_TOTAL_BYTES"])
def test_a_full_gallery_replaces_its_oldest_wizard_entry_and_keeps_uploads(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    oldest_upload = _upload(storage, tmp_path, 1000)
    oldest_wizard = _wizard_entry(storage, tmp_path, 2000)
    newer_wizard = _wizard_entry(storage, tmp_path, 3000)
    payload = len(f"jpeg-{ms.IMAGE_MAX_DIM}".encode())
    monkeypatch.setattr(ms, limit, 3 if limit == "MAX_ITEMS" else 3 * payload)

    newest = ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)

    kept = {i.media_id for i in ms.list_media() if not i.read_only}
    assert kept == {oldest_upload, newer_wizard, newest.media_id}
    assert not (storage / f"{oldest_wizard}.toml").exists()
    assert not (storage / f"{oldest_wizard}.thumb.jpg").exists()


def test_a_gallery_full_of_uploads_refuses_a_wizard_snapshot_and_deletes_nothing(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    uploads = {_upload(storage, tmp_path, 1000), _upload(storage, tmp_path, 2000)}
    monkeypatch.setattr(ms, "MAX_ITEMS", 2)
    with pytest.raises(ms.MediaStoreError, match="full"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)
    assert {i.media_id for i in ms.list_media() if not i.read_only} == uploads
    assert list(storage.glob("*.toml")) == []


def test_a_full_gallery_never_replaces_a_bundled_default(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    # A bundled picture shaped like a wizard entry: a picture with a ``.toml`` beside it.
    assets = tmp_path / "assets"
    assets.mkdir()
    for name in ("stage_default", "concert_default", "festival_default"):
        (assets / f"{name}.jpg").write_bytes(_JPEG)
        (assets / f"{name}.toml").write_text(_SETTINGS, encoding="utf-8")
    monkeypatch.setattr(ms, "STAGE_ASSET_JPG", assets / "stage_default.jpg")
    monkeypatch.setattr(ms, "CONCERT_ASSET_JPG", assets / "concert_default.jpg")
    monkeypatch.setattr(ms, "FESTIVAL_ASSET_JPG", assets / "festival_default.jpg")
    upload = _upload(storage, tmp_path, 1000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)

    with pytest.raises(ms.MediaStoreError, match="full"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)

    assert sorted(p.name for p in assets.iterdir()) == sorted(
        f"{n}.{ext}" for n in ("stage_default", "concert_default", "festival_default") for ext in ("jpg", "toml")
    )
    assert all(ms.resolve(media_id) is not None for media_id in ms.DEFAULT_IDS)
    assert [i.media_id for i in ms.list_media() if not i.read_only] == [upload]


def test_is_jpeg(tmp_path: Path) -> None:
    assert ms.is_jpeg(_staged(tmp_path, "a.jpg", _JPEG))
    assert not ms.is_jpeg(_staged(tmp_path, "a.png", _PNG))


def test_a_snapshot_that_would_not_fit_even_without_the_wizard_entries_deletes_none(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = len(f"jpeg-{ms.IMAGE_MAX_DIM}".encode())
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    wizard = {_wizard_entry(storage, tmp_path, 1000), _wizard_entry(storage, tmp_path, 2000)}
    # Uploads hold all but one byte of what a new picture needs once both wizard entries are gone.
    (storage / "ffffffffffffffff.jpg").write_bytes(b"x" * payload)
    os.utime(storage / "ffffffffffffffff.jpg", (3000, 3000))
    monkeypatch.setattr(ms, "MAX_TOTAL_BYTES", 2 * payload - 1)

    with pytest.raises(ms.MediaStoreError, match="storage limit"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)

    assert wizard <= {i.media_id for i in ms.list_media() if not i.read_only}
    assert {p.stem for p in storage.glob("*.toml")} == wizard


def test_a_full_gallery_keeps_the_selected_wizard_entry(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    selected = _wizard_entry(storage, tmp_path, 1000)
    next_oldest = _wizard_entry(storage, tmp_path, 2000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 2)

    newest = ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS, keep=lambda: selected)

    assert {i.media_id for i in ms.list_media() if not i.read_only} == {selected, newest.media_id}
    assert not (storage / f"{next_oldest}.toml").exists()


def test_a_full_gallery_whose_only_wizard_entry_is_selected_refuses_and_keeps_it(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    selected = _wizard_entry(storage, tmp_path, 1000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)
    with pytest.raises(ms.MediaStoreError, match="full"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS, keep=lambda: selected)
    assert [i.media_id for i in ms.list_media() if not i.read_only] == [selected]


def test_a_wizard_entry_deleted_by_a_gallery_request_meanwhile_still_makes_room(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    oldest = _wizard_entry(storage, tmp_path, 1000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)
    real_delete = ms.delete

    def raced(media_id: str) -> None:
        real_delete(media_id)  # the gallery's own delete lands first
        real_delete(media_id)

    monkeypatch.setattr(ms, "delete", raced)
    newest = ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)
    assert [i.media_id for i in ms.list_media() if not i.read_only] == [newest.media_id]
    assert not (storage / f"{oldest}.toml").exists()


def test_a_selection_made_while_the_snapshot_is_encoded_is_kept(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    oldest = _wizard_entry(storage, tmp_path, 1000)
    next_oldest = _wizard_entry(storage, tmp_path, 2000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 2)
    selection = {"id": ""}

    def select_while_encoding(source: Path, *, max_dim: int) -> bytes:
        selection["id"] = oldest  # the gallery's Select lands during the slow part of the save
        return _fake_render(source, max_dim=max_dim)

    monkeypatch.setattr(ms, "_render_jpeg", select_while_encoding)
    newest = ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS, keep=lambda: selection["id"])
    assert {i.media_id for i in ms.list_media() if not i.read_only} == {oldest, newest.media_id}
    assert not (storage / f"{next_oldest}.jpg").exists()


def test_a_snapshot_that_cannot_be_written_replaces_nothing(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    oldest = _wizard_entry(storage, tmp_path, 1000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)
    real_write = ms._write_atomic

    def disk_full(dest: Path, data: bytes) -> None:
        if dest.suffix == ".toml":
            raise OSError("disk full")
        real_write(dest, data)

    monkeypatch.setattr(ms, "_write_atomic", disk_full)
    with pytest.raises(OSError, match="disk full"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)
    assert [i.media_id for i in ms.list_media() if not i.read_only] == [oldest]
    assert (storage / f"{oldest}.toml").read_text(encoding="utf-8") == _SETTINGS


def test_an_old_entry_that_cannot_be_deleted_refuses_the_new_one_and_keeps_the_gallery_in_its_caps(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    oldest = _wizard_entry(storage, tmp_path, 1000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)
    real_delete = ms.delete

    def stuck(media_id: str) -> None:
        if media_id == oldest:
            raise PermissionError("read-only file")
        real_delete(media_id)

    monkeypatch.setattr(ms, "delete", stuck)
    with pytest.raises(ms.MediaStoreError, match="full"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)
    assert [i.media_id for i in ms.list_media() if not i.read_only] == [oldest]
    assert {p.stem for p in storage.glob("*.toml")} == {oldest}


def test_an_entry_selected_while_the_new_one_is_written_is_kept_and_the_new_one_refused(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    oldest = _wizard_entry(storage, tmp_path, 1000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)
    answers = iter(["", oldest])  # unselected when the room is planned, selected once the entry is written
    with pytest.raises(ms.MediaStoreError, match="full"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS, keep=lambda: next(answers))
    assert [i.media_id for i in ms.list_media() if not i.read_only] == [oldest]
    assert sorted(p.name for p in storage.iterdir()) == sorted(f"{oldest}{x}" for x in (".jpg", ".thumb.jpg", ".toml"))


def test_a_selection_that_cannot_be_read_once_the_entry_is_written_replaces_nothing(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    oldest = _wizard_entry(storage, tmp_path, 1000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)
    reads = iter([""])

    def selection() -> str:
        return next(reads)  # the second read, after the write, fails

    with pytest.raises(ms.MediaStoreError, match="full"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS, keep=selection)
    assert [i.media_id for i in ms.list_media() if not i.read_only] == [oldest]
    assert {p.stem for p in storage.glob("*.toml")} == {oldest}


def test_a_thumbnail_that_cannot_be_written_still_keeps_the_entry(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    oldest = _wizard_entry(storage, tmp_path, 1000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)
    real_write = ms._write_atomic

    def no_thumbnail(dest: Path, data: bytes) -> None:
        if dest.name.endswith(".thumb.jpg"):
            raise OSError("disk full")
        real_write(dest, data)

    monkeypatch.setattr(ms, "_write_atomic", no_thumbnail)
    newest = ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)
    assert [i.media_id for i in ms.list_media() if not i.read_only] == [newest.media_id]
    assert not (storage / f"{oldest}.toml").exists()


def test_the_selection_is_read_again_and_the_replaced_entries_deleted_under_the_guard(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    oldest = _wizard_entry(storage, tmp_path, 1000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)
    guard = threading.Lock()
    held: list[bool] = []
    real_delete = ms.delete

    def watched_delete(media_id: str) -> None:
        held.append(guard.locked())
        real_delete(media_id)

    monkeypatch.setattr(ms, "delete", watched_delete)
    ms.save_wizard_snapshot(
        _staged(tmp_path, "snap.jpg", _JPEG),
        _SETTINGS,
        keep=lambda: held.append(guard.locked()) or "",
        keep_guard=guard,
    )
    # Planning reads the selection without the guard; the second read and the delete run under it.
    assert held == [False, True, True]
    assert not (storage / f"{oldest}.jpg").exists()


def test_settings_left_without_their_picture_are_removed_by_the_next_wizard_save(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    kept = _wizard_entry(storage, tmp_path, 1000)
    (storage / "aaaaaaaaaaaaaaaa.toml").write_text(_SETTINGS, encoding="utf-8")  # power lost before its picture
    (storage / "notes.toml").write_text("operator's own", encoding="utf-8")
    newest = ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)
    assert sorted(p.name for p in storage.glob("*.toml")) == sorted(
        [f"{kept}.toml", f"{newest.media_id}.toml", "notes.toml"]
    )


def test_a_refused_entry_that_cannot_be_deleted_still_raises_the_refusal(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    _wizard_entry(storage, tmp_path, 1000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)

    def stuck(media_id: str) -> None:
        raise PermissionError("read-only file")

    monkeypatch.setattr(ms, "delete", stuck)
    with pytest.raises(ms.MediaStoreError, match="full"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS)


def test_a_selection_that_cannot_be_read_never_refuses_a_snapshot_that_fits(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)

    def unreadable() -> str:
        raise OSError("config being rewritten")

    item = ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS, keep=unreadable)
    assert [i.media_id for i in ms.list_media() if not i.read_only] == [item.media_id]


def test_a_refused_entry_a_gallery_request_deleted_meanwhile_still_raises_the_refusal(
    storage: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ms, "_render_jpeg", _fake_render)
    oldest = _wizard_entry(storage, tmp_path, 1000)
    monkeypatch.setattr(ms, "MAX_ITEMS", 1)
    real_delete = ms.delete

    def raced(media_id: str) -> None:
        real_delete(media_id)  # the gallery's own delete of the new tile lands first
        real_delete(media_id)

    monkeypatch.setattr(ms, "delete", raced)
    answers = iter(["", oldest])
    with pytest.raises(ms.MediaStoreError, match="full"):
        ms.save_wizard_snapshot(_staged(tmp_path, "snap.jpg", _JPEG), _SETTINGS, keep=lambda: next(answers))
    assert [i.media_id for i in ms.list_media() if not i.read_only] == [oldest]


# -- decoding real pictures ---------------------------------------------------


def _picture(tmp_path: Path, encoder: str) -> bytes:
    gst = real_gst()
    path = tmp_path / f"whole.{encoder}"
    pipeline = gst.parse_launch(
        f"videotestsrc num-buffers=1 ! video/x-raw,width=640,height=360 ! {encoder} ! filesink location={path}"
    )
    pipeline.set_state(gst.State.PLAYING)
    done = pipeline.get_bus().timed_pop_filtered(10 * gst.SECOND, gst.MessageType.EOS | gst.MessageType.ERROR)
    pipeline.set_state(gst.State.NULL)
    assert done is not None and done.type == gst.MessageType.EOS
    return path.read_bytes()


def _in_time(call: Callable[[], object]) -> object:
    """What *call* returned or raised; fails instead of hanging with it."""
    outcome: list[object] = []

    def run() -> None:
        try:
            outcome.append(call())
        except Exception as exc:  # noqa: BLE001
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(10)
    assert outcome, "still waiting for the picture"
    return outcome[0]


@pytest.mark.parametrize("encoder", ["jpegenc", "pngenc"])
def test_a_whole_picture_is_scaled_to_a_jpeg(tmp_path: Path, encoder: str) -> None:
    source = _staged(tmp_path, "up", _picture(tmp_path, encoder))
    data = _in_time(lambda: ms._render_jpeg(source, max_dim=320))
    assert isinstance(data, bytes) and data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9"
    frame = data.index(b"\xff\xc0")
    assert struct.unpack(">HH", data[frame + 5 : frame + 9]) == (180, 320)


@pytest.mark.parametrize(
    ("encoder", "kept"),
    [
        pytest.param("jpegenc", lambda whole: whole[:-2], id="jpeg without its end"),
        pytest.param("jpegenc", lambda whole: whole[: len(whole) // 2], id="half a jpeg"),
        pytest.param("jpegenc", lambda whole: whole[:20], id="only a jpeg header"),
        pytest.param("pngenc", lambda whole: whole[: len(whole) // 2], id="half a png"),
    ],
)
def test_a_damaged_picture_is_refused(
    storage: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture, encoder: str, kept: Callable[[bytes], bytes]
) -> None:
    staged = _staged(tmp_path, "up", kept(_picture(tmp_path, encoder)))
    refusal = _in_time(lambda: ms.save_upload(staged))
    assert isinstance(refusal, ms.MediaStoreError)
    assert "damaged" in str(refusal)
    assert "Decoding a file failed" in caplog.text  # with GStreamer's own reason
    assert [item for item in ms.list_media() if not item.read_only] == []


def test_a_picture_with_data_behind_it_is_taken(storage: Path, tmp_path: Path) -> None:
    """As in a phone's motion photo, a JPEG with a clip behind it."""
    staged = _staged(tmp_path, "up", _picture(tmp_path, "jpegenc") + random.Random(0).randbytes(2_000_000))
    item = _in_time(lambda: ms.save_upload(staged))
    assert isinstance(item, ms.MediaItem), item


def test_no_hardware_decoder_takes_an_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One may still be at work when the parser refuses what follows the picture, and then loses it."""
    gst = real_gst()
    launch, used = gst.parse_launch, []

    def watched(description: str) -> Any:
        pipeline = launch(description)
        pipeline.connect("deep-element-added", lambda _pipeline, _bin, element: used.append(element.get_factory()))
        return pipeline

    monkeypatch.setattr(gst, "parse_launch", watched)
    _in_time(lambda: ms._render_jpeg(_staged(tmp_path, "up", _picture(tmp_path, "jpegenc")), max_dim=320))
    decoders = [factory.get_metadata("klass") for factory in used if "Decoder" in factory.get_metadata("klass")]
    assert decoders and not [kind for kind in decoders if "Hardware" in kind]


def test_a_picture_that_arrives_after_an_error_is_taken(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gst = real_gst()
    late = gst.parse_launch("filesrc name=src ! fakesink appsrc name=decoder ! appsink name=sink")
    decoder = late.get_by_name("decoder")

    def fail_then_deliver() -> None:
        late.get_bus().post(gst.Message.new_error(decoder, GLib.Error("behind the picture"), ""))
        time.sleep(0.2)
        decoder.emit("push-buffer", gst.Buffer.new_wrapped(b"the picture"))

    from gi.repository import GLib

    monkeypatch.setattr(gst, "parse_launch", lambda _description: late)
    threading.Timer(0.1, fail_then_deliver).start()
    source = _staged(tmp_path, "up", _JPEG)
    assert _in_time(lambda: ms._render_jpeg(source, max_dim=320)) == b"the picture"


def test_a_decoder_that_says_nothing_is_given_up_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gst = real_gst()
    source = _staged(tmp_path, "up", _JPEG)
    silent = gst.parse_launch("filesrc name=src ! fakesink appsrc ! appsink name=sink")
    monkeypatch.setattr(gst, "parse_launch", lambda _description: silent)
    monkeypatch.setattr(ms, "_DECODE_LIMIT_S", 0.2)
    refusal = _in_time(lambda: ms._render_jpeg(source, max_dim=320))
    assert isinstance(refusal, ms.MediaStoreError)
    assert "too long" in str(refusal)
    assert silent.get_state(0)[1] == gst.State.NULL


def test_a_file_that_ends_before_its_first_picture_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gst = real_gst()
    empty = gst.parse_launch("filesrc name=src ! fakesink fakesrc num-buffers=0 ! appsink name=sink")
    monkeypatch.setattr(gst, "parse_launch", lambda _description: empty)
    source = _staged(tmp_path, "up", _JPEG)
    refusal = _in_time(lambda: ms._render_jpeg(source, max_dim=320))
    assert isinstance(refusal, ms.MediaStoreError)
    assert "damaged" in str(refusal)


def test_a_missing_decoder_element_is_a_media_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(_description: str) -> None:
        raise RuntimeError('no element "jpegenc"')

    monkeypatch.setattr(real_gst(), "parse_launch", missing)
    with pytest.raises(ms.MediaStoreError, match="This station cannot"):
        ms._render_jpeg(_staged(tmp_path, "up", _JPEG), max_dim=320)
