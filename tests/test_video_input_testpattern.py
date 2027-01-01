# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for the Media Gallery input plugin (``input_id = "testpattern"``).

Covers ``_resolve_stage_asset`` selection, the grey / stage / image / clip
``create_pipeline`` chains, the Stage fallback for an unresolvable selection,
the EOS loop hook, missing-element handling, and the source label.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from openfollow.configuration import AppConfig
from openfollow.video import media_store
from openfollow.video.inputs.testpattern import MediaGalleryInput, _resolve_stage_asset
from tests._fake_gst import FakeCaps, FakeElement, FakePad, FakePipeline, make_fake_gst
from tests._real_gst import real_gst

pytestmark = pytest.mark.unit


def _build(config=None, *, fake=None, plugin=None) -> FakePipeline:
    from gi.repository import Gst  # noqa: F401

    fake = fake or make_fake_gst()
    sink = FakeElement("shared_videosink")
    plugin = plugin or MediaGalleryInput()
    with patch("gi.repository.Gst", fake):
        return plugin.create_pipeline(
            config=config or {},
            sink=sink,
            build_overlay_tail=lambda *a: None,
            prepare_sink=lambda: sink,
        )


def _fake_gst_patch() -> Any:
    """Patch ``gi.repository.Gst`` with a fake, importing the real submodule
    first so the attribute exists before ``patch`` (the package lazy-loads
    submodules; matches ``_build``)."""
    from gi.repository import Gst  # noqa: F401

    return patch("gi.repository.Gst", make_fake_gst())


def _user_item(media_id: str, kind: str, path: Path) -> media_store.MediaItem:
    return media_store.MediaItem(media_id, kind, False, path, path.stat().st_size if path.exists() else 0, media_id)


# --------------------------------------------------------------------------- #
# _resolve_stage_asset
# --------------------------------------------------------------------------- #


class TestResolveStageAsset:
    def test_prefers_jpg(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        jpg = tmp_path / "stage_default.jpg"
        jpg.write_bytes(b"jpeg")
        monkeypatch.setattr(media_store, "STAGE_ASSET_JPG", jpg)
        monkeypatch.setattr(media_store, "STAGE_ASSET_SVG", tmp_path / "stage_default.svg")
        assert _resolve_stage_asset() == (jpg, "jpegdec")

    def test_falls_back_to_svg(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        svg = tmp_path / "stage_default.svg"
        svg.write_text("<svg/>")
        monkeypatch.setattr(media_store, "STAGE_ASSET_JPG", tmp_path / "stage_default.jpg")
        monkeypatch.setattr(media_store, "STAGE_ASSET_SVG", svg)
        assert _resolve_stage_asset() == (svg, "rsvgdec")

    def test_neither_present_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(media_store, "STAGE_ASSET_JPG", tmp_path / "missing.jpg")
        monkeypatch.setattr(media_store, "STAGE_ASSET_SVG", tmp_path / "missing.svg")
        with pytest.raises(RuntimeError, match="Stage asset not found"):
            _resolve_stage_asset()


# --------------------------------------------------------------------------- #
# Grey chain (default:grey)
# --------------------------------------------------------------------------- #


class TestGreyChain:
    def test_builds_grey_chain(self) -> None:
        pipeline = _build({"testpattern_selected_media": media_store.DEFAULT_GREY_ID})
        src = pipeline.get_by_name("media_source")
        assert src is not None
        assert src.properties["pattern"] == "solid-color"
        assert src.properties["foreground-color"] == 0xFF808080
        assert src.properties["is-live"] is True
        assert pipeline.get_by_name("capsfilter") is not None
        assert pipeline.get_by_name("convert") is not None

    def test_missing_videotestsrc_raises(self) -> None:
        fake = make_fake_gst(missing_elements={"videotestsrc"})
        with pytest.raises(RuntimeError, match="videotestsrc"):
            _build({"testpattern_selected_media": media_store.DEFAULT_GREY_ID}, fake=fake)

    def test_capsfilter_link_failure_raises(self) -> None:
        fake = make_fake_gst(link_fail_kinds={"videotestsrc"})
        with pytest.raises(RuntimeError, match="Failed to link videotestsrc"):
            _build({"testpattern_selected_media": media_store.DEFAULT_GREY_ID}, fake=fake)

    def test_capsfilter_to_convert_link_failure_raises(self) -> None:
        fake = make_fake_gst(link_fail_kinds={"capsfilter"})
        with pytest.raises(RuntimeError, match="capsfilter → videoconvert"):
            _build({"testpattern_selected_media": media_store.DEFAULT_GREY_ID}, fake=fake)


# --------------------------------------------------------------------------- #
# Image chain (stage default + user image)
# --------------------------------------------------------------------------- #


class TestImageChain:
    def test_stage_default_builds_image_chain(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        jpg = tmp_path / "stage_default.jpg"
        jpg.write_bytes(b"fake")
        monkeypatch.setattr(media_store, "STAGE_ASSET_JPG", jpg)
        pipeline = _build({"testpattern_selected_media": media_store.DEFAULT_STAGE_ID})
        assert pipeline.get_by_name("media_source").properties["location"] == str(jpg)
        assert pipeline.get_by_name("imagedecode") is not None
        assert pipeline.get_by_name("image_imagefreeze") is not None
        assert pipeline.get_by_name("image_scale_caps") is not None
        assert pipeline.get_by_name("convert") is not None

    @pytest.mark.parametrize(
        ("media_id", "asset"),
        [
            (media_store.DEFAULT_CONCERT_ID, "CONCERT_ASSET_JPG"),
            (media_store.DEFAULT_FESTIVAL_ID, "FESTIVAL_ASSET_JPG"),
        ],
    )
    def test_a_bundled_picture_plays_its_jpeg(self, media_id: str, asset: str) -> None:
        pipeline = _build({"testpattern_selected_media": media_id})
        assert pipeline.get_by_name("media_source").properties["location"] == str(getattr(media_store, asset))
        assert pipeline.get_by_name("image_imagefreeze") is not None
        with pytest.raises(RuntimeError, match="jpegdec"):
            _build({"testpattern_selected_media": media_id}, fake=make_fake_gst(missing_elements={"jpegdec"}))

    @pytest.mark.parametrize(
        ("media_id", "asset"),
        [
            (media_store.DEFAULT_CONCERT_ID, "CONCERT_ASSET_JPG"),
            (media_store.DEFAULT_FESTIVAL_ID, "FESTIVAL_ASSET_JPG"),
        ],
    )
    def test_a_bundled_picture_without_its_file_plays_stage(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, media_id: str, asset: str
    ) -> None:
        jpg = tmp_path / "stage_default.jpg"
        jpg.write_bytes(b"fake")
        monkeypatch.setattr(media_store, "STAGE_ASSET_JPG", jpg)
        monkeypatch.setattr(media_store, asset, tmp_path / "missing.jpg")
        pipeline = _build({"testpattern_selected_media": media_id})
        assert pipeline.get_by_name("media_source").properties["location"] == str(jpg)

    def test_image_chain_forces_fixed_1080p_output(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # A fixed output size (not a range) keeps the picture crisp on the HDMI
        # display; a range lets the sink negotiate a tiny default (640x360).
        jpg = tmp_path / "stage_default.jpg"
        jpg.write_bytes(b"fake")
        monkeypatch.setattr(media_store, "STAGE_ASSET_JPG", jpg)
        pipeline = _build({"testpattern_selected_media": media_store.DEFAULT_STAGE_ID})
        caps = pipeline.get_by_name("image_scale_caps").properties["caps"].to_string()
        assert "width=1920" in caps and "height=1080" in caps
        assert "[1," not in caps  # not a range
        assert pipeline.get_by_name("imagevideoscale").properties["add-borders"] is True

    def test_user_image_builds_image_chain(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        img = tmp_path / "pic.jpg"
        img.write_bytes(b"jpeg")
        monkeypatch.setattr(media_store, "resolve", lambda mid: _user_item("0123456789abcdef", "image", img))
        pipeline = _build({"testpattern_selected_media": "0123456789abcdef"})
        assert pipeline.get_by_name("media_source").properties["location"] == str(img)
        assert pipeline.get_by_name("image_imagefreeze") is not None

    def test_user_image_requires_jpegdec(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        img = tmp_path / "pic.jpg"
        img.write_bytes(b"jpeg")
        monkeypatch.setattr(media_store, "resolve", lambda mid: _user_item("0123456789abcdef", "image", img))
        fake = make_fake_gst(missing_elements={"jpegdec"})
        with pytest.raises(RuntimeError, match="jpegdec"):
            _build({"testpattern_selected_media": "0123456789abcdef"}, fake=fake)

    def test_missing_imagefreeze_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        jpg = tmp_path / "stage_default.jpg"
        jpg.write_bytes(b"fake")
        monkeypatch.setattr(media_store, "STAGE_ASSET_JPG", jpg)
        fake = make_fake_gst(missing_elements={"imagefreeze"})
        with pytest.raises(RuntimeError, match="imagefreeze"):
            _build({"testpattern_selected_media": media_store.DEFAULT_STAGE_ID}, fake=fake)

    def test_image_chain_link_failure_names_pair(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        jpg = tmp_path / "stage_default.jpg"
        jpg.write_bytes(b"fake")
        monkeypatch.setattr(media_store, "STAGE_ASSET_JPG", jpg)
        fake = make_fake_gst(link_fail_kinds={"filesrc"})
        with pytest.raises(RuntimeError, match="Failed to link"):
            _build({"testpattern_selected_media": media_store.DEFAULT_STAGE_ID}, fake=fake)

    def test_image_missing_filesrc_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        jpg = tmp_path / "stage_default.jpg"
        jpg.write_bytes(b"fake")
        monkeypatch.setattr(media_store, "STAGE_ASSET_JPG", jpg)
        fake = make_fake_gst(missing_elements={"filesrc"})
        with pytest.raises(RuntimeError, match="filesrc"):
            _build({"testpattern_selected_media": media_store.DEFAULT_STAGE_ID}, fake=fake)

    def test_unresolvable_selection_falls_back_to_stage(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Empty store -> a valid-but-absent user id does not resolve.
        monkeypatch.setattr(media_store, "resolve_media_storage_path", lambda: tmp_path / "empty")
        jpg = tmp_path / "stage_default.jpg"
        jpg.write_bytes(b"fake")
        monkeypatch.setattr(media_store, "STAGE_ASSET_JPG", jpg)
        pipeline = _build({"testpattern_selected_media": "ffffffffffffffff"})
        # Rendered the Stage default image chain, not a blank/error pipeline.
        assert pipeline.get_by_name("media_source").properties["location"] == str(jpg)

    def test_a_default_this_version_does_not_ship_plays_stage(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A reserved id this version offers no default for, as a config from another version may hold.
        jpg = tmp_path / "stage_default.jpg"
        jpg.write_bytes(b"fake")
        monkeypatch.setattr(media_store, "STAGE_ASSET_JPG", jpg)
        pipeline = _build({"testpattern_selected_media": "default:arena"})
        assert pipeline.get_by_name("media_source").properties["location"] == str(jpg)
        assert MediaGalleryInput.get_source_label({"testpattern_selected_media": "default:arena"}) == (
            "Media Gallery (Stage)"
        )


# --------------------------------------------------------------------------- #
# Clip chain (user video)
# --------------------------------------------------------------------------- #


class TestClipChain:
    def test_builds_clip_chain_and_marks_video(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        clip = tmp_path / "loop.webm"
        clip.write_bytes(b"webm")
        monkeypatch.setattr(media_store, "resolve", lambda mid: _user_item("0123456789abcdef", "video", clip))
        plugin = MediaGalleryInput()
        pipeline = _build({"testpattern_selected_media": "0123456789abcdef"}, plugin=plugin)

        assert pipeline.get_by_name("media_source").properties["location"] == str(clip)
        assert pipeline.get_by_name("clipdecode") is not None
        assert pipeline.get_by_name("clip_scale_caps") is not None
        assert pipeline.get_by_name("convert") is not None
        # decodebin's dynamic pad is linked on pad-added.
        assert any(sig == "pad-added" for sig, _cb in pipeline.get_by_name("clipdecode").signals)
        assert plugin._is_video is True

    @pytest.mark.parametrize(
        ("declared", "played"),
        [("0/1", "framerate=30/1"), ("25/1", "framerate=[1/1,30/1]"), (None, "framerate=[1/1,30/1]")],
    )
    def test_a_decoded_pad_is_linked_and_an_undeclared_rate_pinned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declared: str | None, played: str
    ) -> None:
        class _DecodedPad(FakePad):
            def get_current_caps(self) -> FakeCaps | None:
                return FakeCaps(f"video/x-raw, framerate=(fraction){declared}") if declared else None

        clip = tmp_path / "loop.webm"
        clip.write_bytes(b"webm")
        monkeypatch.setattr(media_store, "resolve", lambda mid: _user_item("0123456789abcdef", "video", clip))
        pipeline = _build({"testpattern_selected_media": "0123456789abcdef"})
        decode = pipeline.get_by_name("clipdecode")
        pad = _DecodedPad("src_0")
        with _fake_gst_patch():
            next(callback for signal, callback in decode.signals if signal == "pad-added")(decode, pad)
        assert pad.linked_to is pipeline.get_by_name("clipvideoscale").get_static_pad("sink")
        assert pipeline.get_by_name("clip_scale_caps").properties["caps"].to_string().endswith(played)

    def test_missing_decodebin_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        clip = tmp_path / "loop.webm"
        clip.write_bytes(b"webm")
        monkeypatch.setattr(media_store, "resolve", lambda mid: _user_item("0123456789abcdef", "video", clip))
        fake = make_fake_gst(missing_elements={"decodebin"})
        with pytest.raises(RuntimeError, match="decodebin"):
            _build({"testpattern_selected_media": "0123456789abcdef"}, fake=fake)

    @pytest.mark.parametrize("element", ["videorate", "clocksync"])
    def test_missing_pacing_element_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, element: str) -> None:
        clip = tmp_path / "loop.webm"
        clip.write_bytes(b"webm")
        monkeypatch.setattr(media_store, "resolve", lambda mid: _user_item("0123456789abcdef", "video", clip))
        fake = make_fake_gst(missing_elements={element})
        with pytest.raises(RuntimeError, match=element):
            _build({"testpattern_selected_media": "0123456789abcdef"}, fake=fake)

    def test_missing_filesrc_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        clip = tmp_path / "loop.webm"
        clip.write_bytes(b"webm")
        monkeypatch.setattr(media_store, "resolve", lambda mid: _user_item("0123456789abcdef", "video", clip))
        fake = make_fake_gst(missing_elements={"filesrc"})
        with pytest.raises(RuntimeError, match="filesrc"):
            _build({"testpattern_selected_media": "0123456789abcdef"}, fake=fake)

    @pytest.mark.parametrize(
        ("fail_kind", "msg"),
        [
            ("filesrc", "Failed to link filesrc"),
            ("videoscale", "videoscale → videorate"),
            ("videorate", "videorate → capsfilter"),
            ("capsfilter", "capsfilter → clocksync"),
            ("clocksync", "clocksync → videoconvert"),
        ],
    )
    def test_link_failures_name_the_pair(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_kind: str, msg: str
    ) -> None:
        clip = tmp_path / "loop.webm"
        clip.write_bytes(b"webm")
        monkeypatch.setattr(media_store, "resolve", lambda mid: _user_item("0123456789abcdef", "video", clip))
        fake = make_fake_gst(link_fail_kinds={fail_kind})
        with pytest.raises(RuntimeError, match=msg):
            _build({"testpattern_selected_media": "0123456789abcdef"}, fake=fake)


class TestLinkVideoPad:
    def test_links_video_pad_to_scaler(self) -> None:
        with _fake_gst_patch():
            pad = FakePad("src_0")  # FakePad caps are "video/..." -> linked
            scale = FakeElement("scale")
            MediaGalleryInput._link_video_pad(pad, scale)
        assert pad.linked_to is scale.get_static_pad("sink")

    def test_ignores_audio_pad(self) -> None:
        class _AudioPad(FakePad):
            def get_current_caps(self) -> FakeCaps:
                return FakeCaps("audio/x-raw")

        with _fake_gst_patch():
            pad = _AudioPad("audio_0")
            scale = FakeElement("scale")
            MediaGalleryInput._link_video_pad(pad, scale)
        assert pad.linked_to is None

    def test_links_unnegotiated_pad_when_caps_unresolved(self) -> None:
        # A pad whose caps aren't resolved at pad-added time (no current caps,
        # an ANY query result) is the clip's only video pad and must still be
        # linked - skipping it would leave the clip with no video.
        class _AnyPad(FakePad):
            def get_current_caps(self) -> FakeCaps | None:
                return None

            def query_caps(self, _filter: object) -> FakeCaps:
                return FakeCaps("ANY")

        with _fake_gst_patch():
            pad = _AnyPad("src_0")
            scale = FakeElement("scale")
            MediaGalleryInput._link_video_pad(pad, scale)
        assert pad.linked_to is scale.get_static_pad("sink")

    def test_skips_when_sink_already_linked(self) -> None:
        with _fake_gst_patch():
            pad = FakePad("src_1")
            scale = FakeElement("scale")
            scale.get_static_pad("sink")._linked_into = True  # already linked
            MediaGalleryInput._link_video_pad(pad, scale)
        assert pad.linked_to is None

    def test_logs_when_link_fails(self, caplog: pytest.LogCaptureFixture) -> None:
        # A refused link must be logged, not silently swallowed (a mute
        # reconnect loop is the worst diagnostic outcome).
        with _fake_gst_patch():
            pad = FakePad("src_0", link_returns="refused")
            scale = FakeElement("scale")
            with caplog.at_level("WARNING"):
                MediaGalleryInput._link_video_pad(pad, scale)
        assert "failed to link" in caplog.text.lower()


# --------------------------------------------------------------------------- #
# Shared / hooks
# --------------------------------------------------------------------------- #


class TestSharedAndHooks:
    def test_prepare_sink_none_raises(self) -> None:
        from gi.repository import Gst  # noqa: F401

        fake = make_fake_gst()
        with patch("gi.repository.Gst", fake), pytest.raises(RuntimeError, match="No video sink"):
            MediaGalleryInput().create_pipeline(
                config={},
                sink=FakeElement("shared_videosink"),
                build_overlay_tail=lambda *a: None,
                prepare_sink=lambda: None,
            )

    def test_on_bus_async_done_forces_zero_latency(self) -> None:
        pipeline = FakePipeline("media-gallery")
        MediaGalleryInput().on_bus_async_done(pipeline)
        assert pipeline.latency_values == [0]

    def test_on_bus_async_done_arms_segment_loop_once_for_a_clip(self) -> None:
        # The arming seek must be SEGMENT (so the clip posts SEGMENT_DONE, not
        # EOS) and must fire exactly once even though ASYNC_DONE repeats.
        fake = make_fake_gst()
        plugin = MediaGalleryInput()
        plugin._is_video = True
        pipeline = FakePipeline("clip")
        with patch("gi.repository.Gst", fake):
            plugin.on_bus_async_done(pipeline)
            plugin.on_bus_async_done(pipeline)  # second preroll must not re-arm
        assert plugin._loop_armed is True
        assert len(pipeline.segment_seeks) == 1
        flags = pipeline.segment_seeks[0][2]
        assert flags & fake.SeekFlags.SEGMENT
        assert flags & fake.SeekFlags.FLUSH  # arming flushes once at startup

    def test_on_bus_async_done_does_not_arm_for_a_still(self) -> None:
        fake = make_fake_gst()
        plugin = MediaGalleryInput()  # _is_video defaults False
        pipeline = FakePipeline("img")
        with patch("gi.repository.Gst", fake):
            plugin.on_bus_async_done(pipeline)
        assert plugin._loop_armed is False
        assert pipeline.segment_seeks == []

    def test_on_bus_async_done_stays_unarmed_if_arming_seek_fails(self) -> None:
        # A failed arming seek must not flip the armed flag (so the next
        # ASYNC_DONE retries), but latency is still set.
        fake = make_fake_gst()
        plugin = MediaGalleryInput()
        plugin._is_video = True
        pipeline = FakePipeline("clip")
        pipeline.seek_ok = False
        with patch("gi.repository.Gst", fake):
            plugin.on_bus_async_done(pipeline)
        assert plugin._loop_armed is False
        assert pipeline.latency_values == [0]

    def test_on_bus_segment_done_loops_a_clip_without_flushing(self) -> None:
        # The seamless loop: a non-flushing segment seek back to the start.
        fake = make_fake_gst()
        plugin = MediaGalleryInput()
        plugin._is_video = True
        pipeline = FakePipeline("clip")
        with patch("gi.repository.Gst", fake):
            handled = plugin.on_bus_segment_done(pipeline)
        assert handled is True
        _rate, _fmt, flags, _st, start, _stop_t, _stop = pipeline.segment_seeks[0]
        assert flags & fake.SeekFlags.SEGMENT
        assert not flags & fake.SeekFlags.FLUSH  # must not flush -> no frame gap
        assert start == 0

    def test_on_bus_segment_done_ignores_non_video(self) -> None:
        plugin = MediaGalleryInput()  # _is_video defaults False
        pipeline = FakePipeline("img")
        assert plugin.on_bus_segment_done(pipeline) is False
        assert pipeline.segment_seeks == []

    def test_segment_seek_falls_back_to_open_stop_when_duration_unknown(self) -> None:
        fake = make_fake_gst()
        plugin = MediaGalleryInput()
        plugin._is_video = True
        pipeline = FakePipeline("clip")
        pipeline.duration_ok = False  # demuxer hasn't reported duration yet
        with patch("gi.repository.Gst", fake):
            plugin.on_bus_segment_done(pipeline)
        stop_type = pipeline.segment_seeks[0][5]
        assert stop_type == fake.SeekType.NONE

    def test_on_bus_eos_rearms_loop_for_a_clip(self) -> None:
        # A stray EOS (before the loop armed) re-arms via a flushing segment
        # seek rather than reading as a disconnect.
        fake = make_fake_gst()
        plugin = MediaGalleryInput()
        plugin._is_video = True
        pipeline = FakePipeline("clip")
        with patch("gi.repository.Gst", fake):
            handled = plugin.on_bus_eos(pipeline)
        assert handled is True and plugin._loop_armed is True
        flags = pipeline.segment_seeks[0][2]
        assert flags & fake.SeekFlags.SEGMENT and flags & fake.SeekFlags.FLUSH

    def test_on_bus_eos_ignores_non_video(self) -> None:
        plugin = MediaGalleryInput()  # _is_video defaults False
        pipeline = FakePipeline("img")
        assert plugin.on_bus_eos(pipeline) is False
        assert pipeline.segment_seeks == []

    def test_on_bus_eos_seek_failure_reports_unhandled(self) -> None:
        # If the recovery seek fails, report unhandled so the receiver can
        # fall back to a reconnect instead of freezing on a dead clip.
        fake = make_fake_gst()
        plugin = MediaGalleryInput()
        plugin._is_video = True
        pipeline = FakePipeline("clip")
        pipeline.seek_ok = False
        with patch("gi.repository.Gst", fake):
            assert plugin.on_bus_eos(pipeline) is False
        assert plugin._loop_armed is False

    def test_base_on_bus_eos_and_segment_done_default_unhandled(self) -> None:
        # A non-looping input inherits the VideoInputBase defaults -> False.
        from openfollow.video.inputs import get_input_class

        cls = get_input_class("rtsp")
        assert cls is not None
        assert cls().on_bus_eos(None) is False
        assert cls().on_bus_segment_done(None) is False


# --------------------------------------------------------------------------- #
# Config field + labels + web UI
# --------------------------------------------------------------------------- #


class TestConfigAndLabels:
    def test_selection_field_is_web_only(self) -> None:
        fields = {f.name: f for f in MediaGalleryInput.config_fields()}
        field = fields["testpattern_selected_media"]
        assert field.device_editable is False  # on-device picker/editor skip it
        assert field.default == media_store.DEFAULT_SELECTED_MEDIA
        assert field.choices == ()

    def test_display_name_is_media_gallery(self) -> None:
        assert MediaGalleryInput.display_name == "Media Gallery"

    @pytest.mark.parametrize(
        ("media_id", "expected"),
        [
            (media_store.DEFAULT_STAGE_ID, "Media Gallery (Stage)"),
            (media_store.DEFAULT_CONCERT_ID, "Media Gallery (Concert)"),
            (media_store.DEFAULT_FESTIVAL_ID, "Media Gallery (Festival)"),
            (media_store.DEFAULT_GREY_ID, "Media Gallery (Grey)"),
        ],
    )
    def test_label_for_defaults(self, media_id: str, expected: str) -> None:
        assert MediaGalleryInput.get_source_label({"testpattern_selected_media": media_id}) == expected

    def test_label_for_user_media(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        img = tmp_path / "p.jpg"
        img.write_bytes(b"x")
        monkeypatch.setattr(media_store, "resolve", lambda mid: _user_item("0123456789abcdef", "image", img))
        assert MediaGalleryInput.get_source_label({"testpattern_selected_media": "0123456789abcdef"}) == (
            "Media Gallery (Image)"
        )
        monkeypatch.setattr(media_store, "resolve", lambda mid: _user_item("0123456789abcdef", "video", img))
        assert MediaGalleryInput.get_source_label({"testpattern_selected_media": "0123456789abcdef"}) == (
            "Media Gallery (Clip)"
        )

    def test_label_unresolvable_returns_bare_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(media_store, "resolve", lambda mid: None)
        assert MediaGalleryInput.get_source_label({"testpattern_selected_media": "whatever"}) == "Media Gallery"

    def test_web_ui_html_renders_grid_and_upload(self) -> None:
        html = MediaGalleryInput.web_ui_html({"testpattern_selected_media": "default:grey"})
        assert 'id="gallery-grid"' in html
        assert 'hx-get="/video-input/testpattern/list"' in html  # grid loads via HTMX
        # Must pin its own target; otherwise it inherits the parent video-source
        # form's hx-target and replaces the whole form on load.
        assert 'hx-target="this"' in html
        assert "openfollowGalleryUpload" in html  # upload control + handler
        # The upload trigger is a real button, not a <label> (which the form's
        # label CSS would render as an uppercase header).
        assert '<button type="button" class="btn-link gallery-upload-btn"' in html
        # The selection is NOT round-tripped through a form field: it is managed
        # only via /video-input/testpattern/select. A hidden field would let a
        # video-source form Save post a stale render-time value and revert a
        # selection made via the grid.
        assert 'name="testpattern_selected_media"' not in html

    def test_form_save_without_selection_field_preserves_selection(self) -> None:
        # The Media Gallery form carries no selection field, so a video-source
        # Save (which posts only the fields the form renders) must leave a
        # selection made via the grid untouched – it can't revert it.
        cfg = AppConfig(video_source_type="testpattern", testpattern_selected_media="0123456789abcdef")
        MediaGalleryInput.apply_config_fields(cfg, {"video_source_type": "testpattern"})
        assert cfg.testpattern_selected_media == "0123456789abcdef"

    def test_upload_handler_guards_oversize_client_side(self) -> None:
        # A browser streams the whole body before reading the response, so an
        # over-cap file must be rejected client-side BEFORE the fetch - otherwise
        # the server returns early without draining the body, wsgiref resets the
        # socket mid-upload, and the fetch rejects with no banner (silent fail).
        html = MediaGalleryInput.web_ui_html({"testpattern_selected_media": "default:grey"})
        cap = media_store.MAX_VIDEO_UPLOAD_BYTES
        cap_mb = cap // (1024 * 1024)
        # The cap is injected so the guard and the server stay in lockstep.
        assert str(cap) in html
        # The client guard surfaces the same wording the server uses.
        assert f"File too large (max {cap_mb} MB)." in html

    def test_upload_handler_never_fails_silently(self) -> None:
        # Any fetch rejection (connection reset, server down) must surface a
        # banner - the catch path must not merely clear the loading spinner.
        html = MediaGalleryInput.web_ui_html({"testpattern_selected_media": "default:grey"})
        catch = html.split(".catch(", 1)[1]
        # The error helper is invoked from the catch, not a bare spinner reset.
        assert "openfollowGalleryError(" in catch.split("}", 1)[0]

    def test_upload_handler_guards_non_grid_response(self) -> None:
        # A non-2xx status or a non-grid body (login redirect, proxy error)
        # must NOT be swapped into #gallery-grid - that would wipe the grid
        # container. The success handler checks r.ok and the node id first.
        html = MediaGalleryInput.web_ui_html({"testpattern_selected_media": "default:grey"})
        assert "res.ok" in html
        assert "node.id!=='gallery-grid'" in html


# --------------------------------------------------------------------------- #
# Frames on a real GStreamer pipeline
# --------------------------------------------------------------------------- #


def _run_to_eos(gst: Any, description: str) -> None:
    pipeline = gst.parse_launch(description)
    pipeline.set_state(gst.State.PLAYING)
    _wait_for_eos(gst, pipeline)


def _wait_for_eos(gst: Any, pipeline: Any) -> None:
    try:
        msg = pipeline.get_bus().timed_pop_filtered(10 * gst.SECOND, gst.MessageType.EOS | gst.MessageType.ERROR)
        assert msg is not None, "no end of stream within 10 s"
        assert msg.type == gst.MessageType.EOS, msg.parse_error()[0].message
    finally:
        pipeline.set_state(gst.State.NULL)


def _select_white_four_three_media(gst: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> str:
    """Write a white 640x480 still or clip and make it the item the gallery resolves; returns its id."""
    src = "videotestsrc pattern=white num-buffers={n} ! video/x-raw,width=640,height=480,framerate=30/1"
    if kind == "image":
        path = tmp_path / "four_three.jpg"
        _run_to_eos(gst, f"{src.format(n=1)} ! jpegenc ! filesink location={path}")
    else:
        path = tmp_path / "four_three.webm"
        _run_to_eos(gst, f"{src.format(n=15)} ! vp8enc ! webmmux ! filesink location={path}")
    monkeypatch.setattr(media_store, "resolve", lambda _mid: _user_item("0123456789abcdef", kind, path))
    return "0123456789abcdef"


def _first_frame(gst: Any, selected: str) -> tuple[Any, bytes]:
    """The caps and GRAY8 bytes of the first frame the gallery plays for ``selected``."""
    sink = gst.ElementFactory.make("appsink", "frames")
    sink.set_property("caps", gst.Caps.from_string("video/x-raw,format=GRAY8"))
    sink.set_property("sync", False)
    pipeline = MediaGalleryInput().create_pipeline(
        config={"testpattern_selected_media": selected},
        sink=sink,
        build_overlay_tail=lambda _pipeline, head, prepared: head.link(prepared),
        prepare_sink=lambda: sink,
    )
    pipeline.set_state(gst.State.PLAYING)
    try:
        sample = sink.emit("try-pull-sample", 10 * gst.SECOND)
        assert sample is not None, "no frame within 10 s"
        buffer = sample.get_buffer()
        return sample.get_caps().get_structure(0), buffer.extract_dup(0, buffer.get_size())
    finally:
        pipeline.set_state(gst.State.NULL)


def _write_clip(gst: Any, tmp_path: Path, rate: str, stamps_ms: list[int], *, last_ms: int = 40) -> Path:
    """A clip that declares *rate* with one picture at each of *stamps_ms*, the last one lasting *last_ms*."""
    clip = tmp_path / "clip.webm"
    writer = gst.parse_launch(
        f"appsrc name=src format=time caps=video/x-raw,format=I420,width=64,height=48,framerate={rate}"
        f" ! vp8enc ! webmmux ! filesink location={clip}"
    )
    writer.set_state(gst.State.PLAYING)
    src = writer.get_by_name("src")
    for stamp in stamps_ms:
        picture = gst.Buffer.new_wrapped(bytes(64 * 48 * 3 // 2))
        picture.pts = stamp * gst.MSECOND
        picture.duration = last_ms * gst.MSECOND
        src.emit("push-buffer", picture)
    src.emit("end-of-stream")
    _wait_for_eos(gst, writer)
    return clip


def _clip_pipeline(
    gst: Any, clip: Path, monkeypatch: pytest.MonkeyPatch, plugin: MediaGalleryInput | None = None
) -> tuple[Any, Any]:
    """The gallery's pipeline for *clip* and the appsink it ends in."""
    monkeypatch.setattr(media_store, "resolve", lambda _mid: _user_item("0123456789abcdef", "video", clip))
    sink = gst.ElementFactory.make("appsink", "frames")
    sink.set_property("sync", False)
    pipeline = (plugin or MediaGalleryInput()).create_pipeline(
        config={"testpattern_selected_media": "0123456789abcdef"},
        sink=sink,
        build_overlay_tail=lambda _pipeline, head, prepared: head.link(prepared),
        prepare_sink=lambda: sink,
    )
    return pipeline, sink


def _played_stamps(gst: Any, clip: Path, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The timestamp of every frame the gallery plays for *clip* until its end."""
    pipeline, sink = _clip_pipeline(gst, clip, monkeypatch)
    pipeline.set_state(gst.State.PLAYING)
    try:
        stamps = []
        while (sample := sink.emit("try-pull-sample", 10 * gst.SECOND)) is not None:
            stamps.append(sample.get_buffer().pts)
        return stamps
    finally:
        pipeline.set_state(gst.State.NULL)


class TestFramesOnRealGstreamer:
    @pytest.mark.parametrize("kind", ["grey", "image", "video"])
    def test_every_item_plays_square_pixel_1080p_frames(
        self, kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gst = real_gst()
        if kind == "grey":
            selected = media_store.DEFAULT_GREY_ID
        else:
            selected = _select_white_four_three_media(gst, tmp_path, monkeypatch, kind)
        caps, _frame = _first_frame(gst, selected)
        assert (caps.get_value("width"), caps.get_value("height")) == (1920, 1080)
        assert caps.get_fraction("pixel-aspect-ratio")[1:] == (1, 1)

    @pytest.mark.parametrize("kind", ["image", "video"])
    def test_four_three_media_is_pillarboxed(self, kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        gst = real_gst()
        _caps, frame = _first_frame(gst, _select_white_four_three_media(gst, tmp_path, monkeypatch, kind))
        rows = [frame[y * 1920 : (y + 1) * 1920] for y in range(1080)]
        # A 4:3 picture fills the 1080 rows and is 1440 columns wide, centred between black bars.
        lit = [x for x, value in enumerate(rows[540]) if value > 128]
        assert lit, "no picture in the middle row"
        assert abs(lit[0] - 240) <= 2
        assert abs(lit[-1] - 1679) <= 2
        assert all(max(row[:236]) < 32 and max(row[1684:]) < 32 for row in rows)
        assert rows[0][960] > 128 and rows[-1][960] > 128

    def test_a_clip_plays_at_its_own_rate_into_a_sink_that_does_not_sync(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gst = real_gst()
        selected = _select_white_four_three_media(gst, tmp_path, monkeypatch, "video")
        sink = gst.ElementFactory.make("fakesink", "frames")
        sink.set_property("sync", False)
        pipeline = MediaGalleryInput().create_pipeline(
            config={"testpattern_selected_media": selected},
            sink=sink,
            build_overlay_tail=lambda _pipeline, head, prepared: head.link(prepared),
            prepare_sink=lambda: sink,
        )
        pipeline.set_state(gst.State.PLAYING)
        try:
            msg = pipeline.get_bus().timed_pop_filtered(20 * gst.SECOND, gst.MessageType.EOS | gst.MessageType.ERROR)
            assert msg is not None and msg.type == gst.MessageType.EOS
            # A busy host can only make this longer, never shorter.
            played = pipeline.get_clock().get_time() - pipeline.get_base_time()
        finally:
            pipeline.set_state(gst.State.NULL)
        # 15 frames at 30 fps: the last one is due 467 ms after the first.
        assert played >= 460 * gst.MSECOND

    def test_a_picture_the_clip_holds_is_repeated(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A screen recording may hold one picture for longer than the stall timeout."""
        gst = real_gst()
        # One picture a second in a clip that says 30 fps.
        clip = _write_clip(gst, tmp_path, "30/1", [0, 1000, 2000])
        stamps = _played_stamps(gst, clip, monkeypatch)
        assert stamps[-1] >= gst.SECOND
        assert max(b - a for a, b in zip(stamps, stamps[1:], strict=False)) <= 50 * gst.MSECOND

    def test_the_last_picture_of_a_clip_is_repeated_up_to_its_end(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gst = real_gst()
        clip = _write_clip(gst, tmp_path, "1/3", [0], last_ms=3000)
        plugin = MediaGalleryInput()
        pipeline, sink = _clip_pipeline(gst, clip, monkeypatch, plugin=plugin)
        pipeline.set_state(gst.State.PLAYING)
        try:
            assert pipeline.get_bus().timed_pop_filtered(10 * gst.SECOND, gst.MessageType.ASYNC_DONE) is not None
            plugin.on_bus_async_done(pipeline)  # the loop, as the receiver arms it
            stamps: list[int] = []
            while (not stamps or stamps[-1] < 2 * gst.SECOND) and len(stamps) < 10:
                sample = sink.emit("try-pull-sample", 5 * gst.SECOND)
                assert sample is not None, f"no picture within 5 s after {stamps}"
                stamps.append(sample.get_buffer().pts)
        finally:
            pipeline.set_state(gst.State.NULL)
        assert stamps[-1] == 2 * gst.SECOND

    def test_a_clip_that_declares_no_rate_keeps_its_pictures(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gst = real_gst()
        clip = _write_clip(gst, tmp_path, "0/1", list(range(0, 1000, 40)))
        stamps = _played_stamps(gst, clip, monkeypatch)
        assert len(stamps) >= 25
