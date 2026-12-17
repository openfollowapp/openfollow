# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for the RTP video input plugin.

Covers ``_parse_rtp_url`` classification, ``_prefer_hardware_decoders``,
``create_pipeline`` in both multicast and unicast modes, jitterbuffer
absence, and the decoder/depayloader/parser ``element-added`` hook.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from openfollow.video.inputs._base import RECORD_TAP
from openfollow.video.inputs.rtp import RtpInput, _parse_rtp_url
from tests._fake_gst import FakeElement, FakePad, FakePipeline, make_fake_gst

pytestmark = pytest.mark.unit

# --------------------------------------------------------------------------- #
# _parse_rtp_url
# --------------------------------------------------------------------------- #


class TestParseRtpUrl:
    def test_empty_yields_listen_all(self) -> None:
        assert _parse_rtp_url("") == ("0.0.0.0", 5004, False)

    def test_unicast_without_scheme(self) -> None:
        assert _parse_rtp_url("10.0.0.5:5006") == ("10.0.0.5", 5006, False)

    def test_multicast_within_range_detected(self) -> None:
        assert _parse_rtp_url("rtp://232.0.0.1:4000") == ("232.0.0.1", 4000, True)

    def test_multicast_at_lower_boundary(self) -> None:
        assert _parse_rtp_url("rtp://224.0.0.1:5004") == ("224.0.0.1", 5004, True)

    def test_ipv6_multicast_detected(self) -> None:
        assert _parse_rtp_url("rtp://[ff15::1]:5004") == ("ff15::1", 5004, True)

    def test_multicast_at_upper_boundary(self) -> None:
        assert _parse_rtp_url("rtp://239.255.255.255:5004") == (
            "239.255.255.255",
            5004,
            True,
        )

    def test_above_multicast_range_is_unicast(self) -> None:
        assert _parse_rtp_url("rtp://240.0.0.1:5004") == ("240.0.0.1", 5004, False)

    def test_below_multicast_range_is_unicast(self) -> None:
        assert _parse_rtp_url("rtp://192.168.1.1:5004") == (
            "192.168.1.1",
            5004,
            False,
        )

    def test_hostname_without_numeric_octet_falls_back_to_unicast(self) -> None:
        host, port, is_multicast = _parse_rtp_url("rtp://mcast.local:5004")
        assert host == "mcast.local"
        assert port == 5004
        assert is_multicast is False


# --------------------------------------------------------------------------- #
# _prefer_hardware_decoders (same as SRT/RTSP but keep explicit coverage)
# --------------------------------------------------------------------------- #


class _RecordingFactory:
    def __init__(self, name: str) -> None:
        self.name = name
        self.ranks: list[int] = []

    def set_rank(self, value: int) -> None:
        self.ranks.append(value)


class TestPreferHardwareDecoders:
    def test_bumps_v4l2_ranks(self) -> None:
        from gi.repository import Gst  # noqa: F401

        v4l2h264 = _RecordingFactory("v4l2h264dec")
        v4l2h265 = _RecordingFactory("v4l2h265dec")
        openh264 = _RecordingFactory("openh264dec")
        fake = make_fake_gst(
            known_factories={
                "v4l2h264dec": v4l2h264,
                "v4l2h265dec": v4l2h265,
                "openh264dec": openh264,
            },
        )
        with patch("gi.repository.Gst", fake):
            RtpInput._prefer_hardware_decoders()
        assert v4l2h264.ranks == [fake.Rank.PRIMARY + 1]
        assert openh264.ranks == [fake.Rank.MARGINAL]


# --------------------------------------------------------------------------- #
# create_pipeline
# --------------------------------------------------------------------------- #


def _build(config=None, *, fake=None) -> FakePipeline:
    from gi.repository import Gst  # noqa: F401

    fake = fake or make_fake_gst()
    sink = FakeElement("shared_videosink")
    with patch("gi.repository.Gst", fake):
        pipeline = RtpInput().create_pipeline(
            config=config or {},
            sink=sink,
            build_overlay_tail=lambda *a: None,
            prepare_sink=lambda: sink,
        )
    return pipeline


class TestCreatePipelineUnicast:
    def test_configures_udpsrc_for_unicast_url(self) -> None:
        pipeline = _build({"rtp_url": "rtp://10.0.0.5:5006", "rtp_encoding": "H264"})
        udpsrc = pipeline.get_by_name("udpsrc")
        assert udpsrc is not None
        assert udpsrc.properties["address"] == "10.0.0.5"
        assert udpsrc.properties["port"] == 5006
        assert "multicast-group" not in udpsrc.properties
        # Caps string encodes chosen encoding / clock rate
        caps = udpsrc.properties["caps"]
        assert "encoding-name=(string)H264" in str(caps.to_string())
        assert "clock-rate=(int)90000" in str(caps.to_string())


def test_the_queue_before_the_decoder_holds_300_ms_of_stream() -> None:
    q = _build().get_by_name("pre_queue")
    assert q is not None
    assert (q.properties["max-size-buffers"], q.properties["max-size-bytes"]) == (0, 8 * 1024 * 1024)
    assert (q.properties["max-size-time"], q.properties["leaky"]) == (300_000_000, 2)


class TestCreatePipelineMulticast:
    def test_sets_multicast_group_and_auto_multicast(self) -> None:
        pipeline = _build({"rtp_url": "rtp://232.255.255.255:4000"})
        udpsrc = pipeline.get_by_name("udpsrc")
        assert udpsrc is not None
        assert udpsrc.properties["multicast-group"] == "232.255.255.255"
        assert udpsrc.properties["auto-multicast"] is True
        assert udpsrc.properties["port"] == 4000
        assert "address" not in udpsrc.properties


class TestCreatePipelineJitterbuffer:
    def test_configures_jitterbuffer_when_available(self) -> None:
        pipeline = _build()
        jitter = pipeline.get_by_name("jitterbuf")
        assert jitter is not None
        assert jitter.properties["latency"] == 0
        assert jitter.properties["drop-on-latency"] is True

    def test_skips_jitterbuffer_when_missing(self) -> None:
        fake = make_fake_gst(missing_elements={"rtpjitterbuffer"})
        pipeline = _build(fake=fake)
        # If jitterbuf is missing the element is never added
        assert pipeline.get_by_name("jitterbuf") is None
        # udpsrc feeds the record tee directly
        udpsrc, tee = pipeline.get_by_name("udpsrc"), pipeline.get_by_name(RECORD_TAP)
        assert udpsrc is not None and udpsrc.links == [tee]

    def test_the_bounded_queue_sits_after_the_jitterbuffer(self) -> None:
        pipeline = _build()
        udpsrc, jitter = pipeline.get_by_name("udpsrc"), pipeline.get_by_name("jitterbuf")
        tee, pre_queue = pipeline.get_by_name(RECORD_TAP), pipeline.get_by_name("pre_queue")
        decodebin = pipeline.get_by_name("decodebin")
        assert udpsrc is not None and jitter is not None and tee is not None and pre_queue is not None
        assert (udpsrc.links, jitter.links, tee.links, pre_queue.links) == ([jitter], [tee], [pre_queue], [decodebin])


class TestCreatePipelineFailures:
    def test_missing_udpsrc_raises(self) -> None:
        fake = make_fake_gst(missing_elements={"udpsrc"})
        with pytest.raises(RuntimeError, match="udpsrc"):
            _build(fake=fake)

    def test_prepare_sink_none_raises(self) -> None:
        from gi.repository import Gst  # noqa: F401

        with patch("gi.repository.Gst", make_fake_gst()):
            with pytest.raises(RuntimeError, match="No video sink"):
                RtpInput().create_pipeline(
                    config={},
                    sink=FakeElement("shared_videosink"),
                    build_overlay_tail=lambda *a: None,
                    prepare_sink=lambda: None,
                )


class TestUnknownEncoding:
    def test_unknown_encoding_falls_back_to_90kHz(self) -> None:
        pipeline = _build({"rtp_encoding": "totally-made-up"})
        udpsrc = pipeline.get_by_name("udpsrc")
        caps = udpsrc.properties["caps"].to_string()
        # Clock rate defaults to 90000
        assert "clock-rate=(int)90000" in caps

    def test_caps_metacharacter_injection_is_rejected(self) -> None:
        # A crafted config (caps-injecting encoding) must not leak raw
        # metacharacters into the caps string; it falls back to H264 so
        # the embedded token is exactly the known encoding name.
        pipeline = _build({"rtp_encoding": "H264, foo=(int)1"})
        udpsrc = pipeline.get_by_name("udpsrc")
        caps = udpsrc.properties["caps"].to_string()
        assert caps.endswith("encoding-name=(string)H264")
        assert "FOO=(INT)1" not in caps
        assert "clock-rate=(int)90000" in caps

    def test_valid_encoding_passes_through(self) -> None:
        pipeline = _build({"rtp_encoding": "h265"})
        udpsrc = pipeline.get_by_name("udpsrc")
        caps = udpsrc.properties["caps"].to_string()
        assert "encoding-name=(string)H265" in caps


# --------------------------------------------------------------------------- #
# Decodebin callbacks
# --------------------------------------------------------------------------- #


class TestDecodebinCallbacks:
    def _setup(self, fake=None):
        from gi.repository import Gst  # noqa: F401

        fake = fake or make_fake_gst()
        pipeline = _build(fake=fake)
        decodebin = pipeline.get_by_name("decodebin")
        pad_cb = next(cb for sig, cb in decodebin.signals if sig == "pad-added")
        element_cb = next(cb for sig, cb in decodebin.signals if sig == "element-added")
        return pipeline, decodebin, pad_cb, element_cb

    def test_pad_added_links_into_post_queue(self) -> None:
        pipeline, decodebin, pad_cb, _ = self._setup()
        pad = FakePad("src")
        pad_cb(decodebin, pad)
        post_sink = pipeline.get_by_name("post_queue").get_static_pad("sink")
        assert pad.linked_to is post_sink

    def test_pad_added_ignores_second_pad(self) -> None:
        pipeline, decodebin, pad_cb, _ = self._setup()
        pad_cb(decodebin, FakePad("src_0"))
        pad2 = FakePad("src_1")
        pad_cb(decodebin, pad2)
        assert pad2.linked_to is None

    def test_element_added_sets_decoder_properties(self) -> None:
        _, decodebin, _, element_cb = self._setup()
        dec = FakeElement("v4l2h264dec")

        class _Factory:
            @staticmethod
            def get_metadata(key: str) -> str:
                return "Video/Decoder" if key == "klass" else ""

            @staticmethod
            def get_name() -> str:
                return "v4l2h264dec"

        dec.get_factory = lambda: _Factory()  # type: ignore[method-assign]
        element_cb(decodebin, dec)
        assert dec.properties["max-threads"] == 2
        assert dec.properties["output-corrupt"] is False

    def test_element_added_handles_parser(self) -> None:
        _, decodebin, _, element_cb = self._setup()
        parser = FakeElement("h264parse")

        class _Factory:
            @staticmethod
            def get_metadata(key: str) -> str:
                return "Codec/Parser/Converter/Video" if key == "klass" else ""

            @staticmethod
            def get_name() -> str:
                return "h264parse"

        parser.get_factory = lambda: _Factory()  # type: ignore[method-assign]
        element_cb(decodebin, parser)
        assert parser.properties["config-interval"] == -1

    def test_element_added_handles_depay(self) -> None:
        _, decodebin, _, element_cb = self._setup()
        depay = FakeElement("rtph264depay")

        class _Factory:
            @staticmethod
            def get_metadata(key: str) -> str:
                return "Codec/Depayloader" if key == "klass" else ""

            @staticmethod
            def get_name() -> str:
                return "rtph264depay"

        depay.get_factory = lambda: _Factory()  # type: ignore[method-assign]
        # No property updates – just log. Must not raise.
        element_cb(decodebin, depay)

    def test_element_added_without_factory_is_skipped(self) -> None:
        _, decodebin, _, element_cb = self._setup()
        elem = FakeElement("weird")
        elem.get_factory = lambda: None  # type: ignore[method-assign]
        element_cb(decodebin, elem)

    def test_pad_added_skips_when_post_queue_static_sink_missing(self) -> None:
        pipeline, decodebin, pad_cb, _ = self._setup()
        post_queue = pipeline.get_by_name("post_queue")
        post_queue.get_static_pad = lambda _name: None  # type: ignore[method-assign]
        pad = FakePad("src_x")
        pad_cb(decodebin, pad)
        assert pad.linked_to is None

    def test_pad_added_other_failure_logs_error(self) -> None:
        """A non-OK / non-NOFORMAT / non-REFUSED link result hits the
        error arm – covers the 228→232 elif body."""
        _, decodebin, pad_cb, _ = self._setup()
        pad = FakePad("src_err", link_returns="some_error")
        pad_cb(decodebin, pad)  # must not raise

    def test_pad_added_noformat_swallowed(self) -> None:
        _, decodebin, pad_cb, _ = self._setup()
        pad = FakePad("src_nf", link_returns="noformat")
        pad_cb(decodebin, pad)

    def test_element_added_decoder_swallows_typeerror(self) -> None:
        _, decodebin, _, element_cb = self._setup()
        dec = FakeElement("v4l2h264dec")

        def _raising(key: str, value: object) -> None:
            raise TypeError(f"no property {key}")

        dec.set_property = _raising  # type: ignore[method-assign]

        class _Factory:
            @staticmethod
            def get_metadata(key: str) -> str:
                return "Video/Decoder" if key == "klass" else ""

            @staticmethod
            def get_name() -> str:
                return "v4l2h264dec"

        dec.get_factory = lambda: _Factory()  # type: ignore[method-assign]
        element_cb(decodebin, dec)  # must not raise

    def test_element_added_parser_swallows_typeerror(self) -> None:
        """A parser without ``config-interval`` – TypeError swallowed."""
        _, decodebin, _, element_cb = self._setup()
        parser = FakeElement("legacyparse")

        def _raising(key: str, value: object) -> None:
            raise TypeError(f"no property {key}")

        parser.set_property = _raising  # type: ignore[method-assign]

        class _Factory:
            @staticmethod
            def get_metadata(key: str) -> str:
                return "Codec/Parser/Converter/Video" if key == "klass" else ""

            @staticmethod
            def get_name() -> str:
                return "legacyparse"

        parser.get_factory = lambda: _Factory()  # type: ignore[method-assign]
        element_cb(decodebin, parser)  # must not raise

    def test_element_added_unknown_klass_falls_through(self) -> None:
        """An element that's neither decoder/depay/parser falls through
        all three arms silently – covers the 253→exit partial branch."""
        _, decodebin, _, element_cb = self._setup()
        elem = FakeElement("typefind")

        class _Factory:
            @staticmethod
            def get_metadata(key: str) -> str:
                return "Generic" if key == "klass" else ""

            @staticmethod
            def get_name() -> str:
                return "typefind"

        elem.get_factory = lambda: _Factory()  # type: ignore[method-assign]
        element_cb(decodebin, elem)
        assert "max-threads" not in elem.properties
        assert "config-interval" not in elem.properties


class TestRtpCreatePipelineLinkFailures:
    """Each link in the RTP chain has its own RuntimeError arm."""

    def _build_with(self, link_fail_kinds: set[str], **extra) -> None:
        from gi.repository import Gst  # noqa: F401

        fake = make_fake_gst(link_fail_kinds=link_fail_kinds, **extra)
        sink = FakeElement("shared_videosink")
        with patch("gi.repository.Gst", fake):
            RtpInput().create_pipeline(
                config={},
                sink=sink,
                build_overlay_tail=lambda *a: None,
                prepare_sink=lambda: sink,
            )

    def test_udpsrc_link_failure_raises(self) -> None:
        with pytest.raises(RuntimeError, match="udpsrc"):
            self._build_with({"udpsrc"})

    def test_jitterbuf_to_record_tee_link_failure_raises(self) -> None:
        with pytest.raises(RuntimeError, match="jitterbuf → record tee"):
            self._build_with({"rtpjitterbuffer"})

    def test_record_tee_to_pre_queue_link_failure_raises(self) -> None:
        with pytest.raises(RuntimeError, match="record tee → pre_queue"):
            self._build_with({"tee"})

    def test_pre_queue_to_decodebin_link_failure_raises(self) -> None:
        with pytest.raises(RuntimeError, match="pre_queue → decodebin"):
            self._build_with({"queue"})

    def test_udpsrc_to_record_tee_link_failure_without_jitterbuf_raises(self) -> None:
        from gi.repository import Gst  # noqa: F401

        fake = make_fake_gst(
            missing_elements={"rtpjitterbuffer"},
            link_fail_kinds={"udpsrc"},
        )
        sink = FakeElement("shared_videosink")
        with patch("gi.repository.Gst", fake):
            with pytest.raises(RuntimeError, match="udpsrc → record tee"):
                RtpInput().create_pipeline(
                    config={},
                    sink=sink,
                    build_overlay_tail=lambda *a: None,
                    prepare_sink=lambda: sink,
                )

    def test_post_queue_link_failure_raises(self) -> None:
        # Make only the post_queue (second queue created) fail.
        from gi.repository import Gst  # noqa: F401

        fake = make_fake_gst()
        original_make = fake.ElementFactory.make
        queue_count = {"n": 0}

        def _make(kind: str, name: str):
            elem = original_make(kind, name)
            if kind == "queue":
                queue_count["n"] += 1
                if queue_count["n"] == 2:
                    elem._link_ok = False
            return elem

        fake.ElementFactory.make = staticmethod(_make)  # type: ignore[assignment]
        sink = FakeElement("shared_videosink")
        with patch("gi.repository.Gst", fake):
            with pytest.raises(RuntimeError, match="post_queue"):
                RtpInput().create_pipeline(
                    config={},
                    sink=sink,
                    build_overlay_tail=lambda *a: None,
                    prepare_sink=lambda: sink,
                )


# --------------------------------------------------------------------------- #
# Lifecycle + labels
# --------------------------------------------------------------------------- #


class TestOnBusAsyncDone:
    def test_forces_zero_latency(self) -> None:
        pipeline = FakePipeline("rtp")
        RtpInput().on_bus_async_done(pipeline)
        assert pipeline.latency_values == [0]


class TestGetSourceLabel:
    def test_multicast_label(self) -> None:
        label = RtpInput.get_source_label(
            {"rtp_url": "rtp://232.0.0.1:4000", "rtp_encoding": "H265"},
        )
        assert "mcast" in label
        assert "H265" in label
        assert "232.0.0.1:4000" in label

    def test_unicast_label(self) -> None:
        label = RtpInput.get_source_label({"rtp_url": "10.0.0.5:5006"})
        assert "unicast" in label
        assert "H264" in label

    @pytest.mark.parametrize("url", ["rtp://0.0.0.0:70000", "rtp://[::1:5004"])
    def test_an_unreadable_url_is_labelled_not_raised(self, url: str) -> None:
        """Startup labels the source before building it; a raise there stops the station."""
        assert RtpInput.get_source_label({"rtp_url": url}) == f"RTP {url}"


class TestRtpInterfacePin:
    @pytest.fixture(autouse=True)
    def _addresses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from openfollow.video.inputs import rtp

        monkeypatch.setattr(rtp, "get_iface_ipv4", {"eth1": "198.51.100.10"}.get)

    def test_a_pin_sets_the_multicast_membership(self) -> None:
        udpsrc = _build({"rtp_url": "rtp://232.1.1.1:4000", "video_input_iface": "eth1"}).get_by_name("udpsrc")
        assert udpsrc is not None
        assert udpsrc.properties["multicast-iface"] == "eth1"

    def test_a_pinned_unicast_listener_binds_the_pinned_address(self) -> None:
        udpsrc = _build({"rtp_url": "rtp://0.0.0.0:5004", "video_input_iface": "eth1"}).get_by_name("udpsrc")
        assert udpsrc is not None
        assert udpsrc.properties["address"] == "198.51.100.10"

    def test_a_pinned_ipv6_wildcard_binds_the_pinned_address(self) -> None:
        udpsrc = _build({"rtp_url": "rtp://[::]:5004", "video_input_iface": "eth1"}).get_by_name("udpsrc")
        assert udpsrc is not None
        assert udpsrc.properties["address"] == "198.51.100.10"

    def test_a_local_address_in_the_url_is_kept(self) -> None:
        udpsrc = _build({"rtp_url": "rtp://192.0.2.10:5004", "video_input_iface": "eth1"}).get_by_name("udpsrc")
        assert udpsrc is not None
        assert udpsrc.properties["address"] == "192.0.2.10"

    def test_a_down_pin_leaves_the_wildcard(self) -> None:
        """The preflight refuses a down pin before a build; never bind to nothing."""
        udpsrc = _build({"rtp_url": "rtp://0.0.0.0:5004", "video_input_iface": "eth9"}).get_by_name("udpsrc")
        assert udpsrc is not None
        assert udpsrc.properties["address"] == "0.0.0.0"

    @pytest.mark.parametrize("url", ["rtp://232.1.1.1:4000", "rtp://0.0.0.0:5004"])
    def test_nothing_pinned_without_a_pin(self, url: str) -> None:
        udpsrc = _build({"rtp_url": url}).get_by_name("udpsrc")
        assert udpsrc is not None
        assert "multicast-iface" not in udpsrc.properties
        assert udpsrc.properties.get("address", "") != "198.51.100.10"

    def test_the_preflight_checks_the_pin_has_an_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from openfollow.video.inputs import rtp

        asked: list[tuple] = []
        monkeypatch.setattr(rtp, "check_video_pin", lambda *a, **kw: asked.append((a, kw)))
        RtpInput.preflight({"rtp_url": "rtp://232.1.1.1:4000", "video_input_iface": "eth1"})
        assert asked == [(("eth1",), {})]

    @pytest.fixture()
    def _owned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import socket
        from types import SimpleNamespace

        from openfollow import net_egress
        from openfollow.video.inputs import _pin

        table = {"eth0": "192.0.2.10", "eth1": "198.51.100.10"}
        monkeypatch.setattr(net_egress, "get_iface_ipv4", lambda iface: table.get(iface, ""))
        monkeypatch.setattr(
            _pin.psutil,
            "net_if_addrs",
            lambda: {n: [SimpleNamespace(family=socket.AF_INET, address=a)] for n, a in table.items()},
        )

    @pytest.mark.usefixtures("_owned")
    @pytest.mark.parametrize(
        "url",
        [
            "rtp://198.51.100.10:5004",
            "rtp://0.0.0.0:5004",
            "rtp://[::]:5004",
            "rtp://127.0.0.1:5004",
            "rtp://232.1.1.1:4000",
            "rtp://[ff15::1]:5004",
        ],
        ids=["pinned-address", "wildcard", "ipv6-wildcard", "loopback", "multicast", "ipv6-multicast"],
    )
    def test_a_listen_address_the_pin_honours_is_accepted(self, url: str) -> None:
        assert RtpInput.preflight({"rtp_url": url, "video_input_iface": "eth1"}) is None

    @pytest.mark.usefixtures("_owned")
    @pytest.mark.parametrize("address", ["192.0.2.10", "203.0.113.9"], ids=["other-interface", "not-local"])
    def test_a_listen_address_off_the_pin_is_refused(self, address: str) -> None:
        """The URL's address is bound as given, so it would receive off the pin."""
        from openfollow.video.failure import VideoFailure
        from openfollow.video.inputs._pin import PinRefusal

        refusal = RtpInput.preflight({"rtp_url": f"rtp://{address}:5004", "video_input_iface": "eth1"})
        assert refusal == PinRefusal(VideoFailure.WRONG_INTERFACE, f"{address} is not an address of eth1")

    @pytest.mark.usefixtures("_owned")
    def test_an_unpinned_listener_is_never_refused(self) -> None:
        assert RtpInput.preflight({"rtp_url": "rtp://192.0.2.10:5004", "video_input_iface": ""}) is None

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("rtp://0.0.0.0:5004", True),
            ("rtp://[::]:5004", True),
            ("rtp://192.0.2.10:5004", False),
            ("rtp://232.1.1.1:4000", False),
            ("rtp://0.0.0.0:70000", False),
        ],
        ids=["wildcard", "ipv6-wildcard", "listen-address", "multicast", "unreadable"],
    )
    def test_only_a_readable_wildcard_receives_on_every_interface(self, url: str, expected: bool) -> None:
        assert RtpInput.receives_on_every_interface({"rtp_url": url}) is expected

    def test_the_pin_is_a_config_field_the_panel_owns(self) -> None:
        field = next(f for f in RtpInput.config_fields() if f.name == "video_input_iface")
        assert field.device_editable is False
        assert RtpInput.config_fields()[0].name == "rtp_url"
        assert RtpInput.pins_interface is True


class TestRtpRouteTarget:
    @pytest.mark.parametrize(
        ("url", "target"),
        [
            ("rtp://239.1.1.1:5004", "239.1.1.1"),
            ("rtp://192.0.2.10:5004", "192.0.2.10"),
            ("rtp://0.0.0.0:5004", ""),
            ("rtp://[::]:5004", ""),
            ("rtp://0.0.0.0:70000", ""),
            ("rtp://rx.example:5004", "rx.example"),
        ],
        ids=["group", "named-address", "wildcard", "ipv6-wildcard", "unreadable", "name"],
    )
    def test_the_address_whose_route_picks_the_interface(self, url: str, target: str) -> None:
        """A group is joined where its route points; the wildcard receives everywhere."""
        assert RtpInput.route_target({"rtp_url": url}) == target


class TestRtpFollowsTheStation:
    """A blank pin follows the station interface only for a multicast membership:
    the wildcard and a listen address say where to receive themselves."""

    @pytest.mark.parametrize(
        ("url", "own", "expected"),
        [
            ("rtp://239.1.1.1:5004", "", "eth0"),
            ("rtp://[ff15::1]:5004", "", "eth0"),
            ("rtp://192.0.2.10:5004", "", ""),
            ("rtp://192.0.2.10:5004", "eth1", "eth1"),
            ("rtp://0.0.0.0:5004", "", ""),
            ("rtp://[::]:5004", "", ""),
            ("rtp://0.0.0.0:5004", "eth1", "eth1"),
            ("rtp://127.0.0.1:5004", "eth1", ""),
            ("rtp://0.0.0.0:70000", "", "eth0"),
        ],
        ids=[
            "group",
            "ipv6-group",
            "listen-address",
            "own-pin-listen-address",
            "wildcard",
            "ipv6-wildcard",
            "own-pin-wildcard",
            "loopback",
            "unreadable-url-keeps-the-pin",
        ],
    )
    def test_the_pin_the_listener_runs_with(self, url: str, own: str, expected: str) -> None:
        from openfollow.configuration import AppConfig

        cfg = AppConfig(network_mode="advanced", rtp_url=url, video_input_iface=own, psn_source_iface="eth0")
        assert RtpInput.runtime_config(cfg)["video_input_iface"] == expected
