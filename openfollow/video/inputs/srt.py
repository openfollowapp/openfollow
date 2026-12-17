# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""SRT video input plugin with automatic reconnect and background healing."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from openfollow.uri_redaction import redact_uri, set_uri_query_key, strip_uri_query_key
from openfollow.video.failure import SourceKind
from openfollow.video.inputs._base import (
    RECORD_TAP,
    ConfigField,
    InputCapabilities,
    ReconnectPolicy,
    SourceEndpoint,
    VideoInputBase,
    configure_pre_decode_queue,
    orientation_field,
    video_input_pin_field,
)
from openfollow.video.inputs._hevc_guard import guard_hevc_decoder
from openfollow.video.inputs._pin import (
    FORCES_DEVICE,
    PinRefusal,
    binds_device,
    check_video_pin,
    config_pin,
)

logger = logging.getLogger(__name__)


def _resolve_srt_uri(srt_host: str) -> str:
    """Return an SRT URI, allowing ``host:port`` shorthand."""
    raw = srt_host.strip()
    if not raw:
        return "srt://0.0.0.0:5000"
    if raw.lower().startswith("srt://"):
        return raw
    return f"srt://{raw}"


class SrtInput(VideoInputBase):
    """SRT video input – caller mode; fast reconnect then background self-heal."""

    input_id = "srt"
    display_name = "SRT"
    source_element_name = "srtsrc"
    record_tap_element_name = RECORD_TAP
    frame_meter_element_name = "post_queue"
    source_kind = SourceKind.REMOTE
    pins_interface = True

    # -- Declarations ---------------------------------------------------------

    @classmethod
    def config_fields(cls) -> list[ConfigField]:
        return [
            ConfigField("srt_host", str, "srt://0.0.0.0:5000", "SRT URL"),
            # Web-only – see the note on the RTSP credential fields.
            ConfigField("srt_passphrase", str, "", "Passphrase", device_editable=False, strip=False),
            video_input_pin_field(),
            orientation_field(cls.input_id),
        ]

    @classmethod
    def capabilities(cls) -> InputCapabilities:
        return InputCapabilities(
            has_source_discovery=False,
            has_source_selection=False,
            force_zero_latency=False,
        )

    @classmethod
    def reconnect_policy(cls) -> ReconnectPolicy:
        return ReconnectPolicy(
            max_attempts=3,
            min_delay=0.5,
            max_delay=3.0,
            backoff_multiplier=1.5,
            connection_timeout=8.0,
            fallback_to_selection=True,
            heal_interval=5.0,
            stall_timeout=3.0,
        )

    # -- Pipeline -------------------------------------------------------------

    @staticmethod
    def _prefer_hardware_decoders() -> None:
        """Boost hardware decoder ranks so decodebin prefers them over software.

        openh264dec is pure software and extremely slow on ARM – demote it
        below avdec_h264 (FFmpeg) and any V4L2 hardware decoder.
        """
        from gi.repository import Gst

        for name in ("v4l2h264dec", "v4l2h265dec"):
            factory = Gst.ElementFactory.find(name)
            if factory:
                factory.set_rank(Gst.Rank.PRIMARY + 1)
                logger.info("Decoder priority: %s → PRIMARY+1", name)
        factory = Gst.ElementFactory.find("openh264dec")
        if factory:
            factory.set_rank(Gst.Rank.MARGINAL)
            logger.info("Decoder priority: openh264dec → MARGINAL")
        guard_hevc_decoder(Gst)

    def create_pipeline(
        self,
        config: dict[str, Any],
        sink: Any,
        build_overlay_tail: Callable[..., Any],
        prepare_sink: Callable[..., Any],
    ) -> Any:
        """Build an SRT receive pipeline.

        ``srtsrc → record tee → pre_queue → decodebin → post_queue → videoconvert
          → [overlay tail] → sink``
        """
        from gi.repository import Gst

        self._prefer_hardware_decoders()

        srt_uri = _resolve_srt_uri(str(config.get("srt_host", "srt://0.0.0.0:5000")))
        passphrase = str(config.get("srt_passphrase", "") or "")
        if passphrase:
            # Drop any passphrase carried in the URL so the explicit field is
            # the single answer to "which key is this stream encrypted with".
            srt_uri = strip_uri_query_key(srt_uri, "passphrase")
        # The panel owns the interface: a device typed into the URL would pin the
        # socket behind its back.
        srt_uri = strip_uri_query_key(srt_uri, "bindtodevice")
        pin = config_pin(config)
        endpoint = self.source_endpoint(config)
        if pin and FORCES_DEVICE and binds_device(endpoint.host if endpoint else ""):
            # libsrt binds the socket to the device (SRTO_BINDTODEVICE).
            srt_uri = set_uri_query_key(srt_uri, "bindtodevice", quote(pin, safe=""))

        pipeline = Gst.Pipeline.new("srt-sink")

        srtsrc = Gst.ElementFactory.make("srtsrc", "srtsrc")
        if srtsrc is None:
            raise RuntimeError("srtsrc GStreamer element not found – install gst-plugins-bad")
        srtsrc.set_property("uri", srt_uri)
        if passphrase:
            srtsrc.set_property("passphrase", passphrase)
        srtsrc.set_property("mode", "caller")
        srtsrc.set_property("wait-for-connection", True)
        # Left on, srtsrc retries internally and the failure never reaches the bus.
        srtsrc.set_property("auto-reconnect", False)
        srtsrc.set_property("latency", 125)
        logger.info(
            "SRT source: %s (latency=125, passphrase=%s)",
            redact_uri(srt_uri),
            "set" if passphrase else "none",
        )

        pre_queue = Gst.ElementFactory.make("queue", "pre_queue")
        configure_pre_decode_queue(pre_queue)

        record_tee = Gst.ElementFactory.make("tee", RECORD_TAP)
        decodebin = Gst.ElementFactory.make("decodebin", "decodebin")

        post_queue = Gst.ElementFactory.make("queue", "post_queue")
        post_queue.set_property("max-size-buffers", 2)
        post_queue.set_property("max-size-bytes", 0)
        post_queue.set_property("max-size-time", 0)
        post_queue.set_property("leaky", 2)

        convert = Gst.ElementFactory.make("videoconvert", "convert")

        sink = prepare_sink()
        if sink is None:
            raise RuntimeError("No video sink available for SRT pipeline")

        for elem in (srtsrc, record_tee, pre_queue, decodebin, post_queue, convert, sink):
            pipeline.add(elem)

        if not srtsrc.link(record_tee):
            raise RuntimeError("Failed to link srtsrc → record tee")
        if not record_tee.link(pre_queue):
            raise RuntimeError("Failed to link record tee → pre_queue")
        if not pre_queue.link(decodebin):
            raise RuntimeError("Failed to link pre_queue → decodebin")
        if not post_queue.link(convert):
            raise RuntimeError("Failed to link post_queue → videoconvert")

        def on_pad_added(element: Any, pad: Any) -> None:
            sink_pad = post_queue.get_static_pad("sink")
            if sink_pad is None:
                logger.error("post_queue sink pad missing for decodebin linkage")
                return

            caps = pad.get_current_caps() or pad.query_caps(None)
            caps_str = caps.to_string() if caps else "unknown"
            if caps_str and not caps_str.startswith("video/"):
                logger.debug("Ignoring non-video decodebin pad %s (%s)", pad.get_name(), caps_str)
                return

            if sink_pad.is_linked():
                logger.debug(
                    "Decodebin produced additional video pad %s after video already linked",
                    pad.get_name(),
                )
                return

            result = pad.link(sink_pad)
            if result == Gst.PadLinkReturn.OK:
                logger.info("Linked decodebin pad %s → post_queue", pad.get_name())
            elif result in (
                Gst.PadLinkReturn.NOFORMAT,
                Gst.PadLinkReturn.REFUSED,
            ):
                logger.warning(
                    "Decodebin video pad %s rejected by post_queue (%s, caps=%s)",
                    pad.get_name(),
                    result,
                    caps_str,
                )
            else:
                logger.error("Failed to link decodebin pad %s: %s", pad.get_name(), result)

        def on_element_added(_bin: Any, element: Any) -> None:
            factory = element.get_factory()
            if factory is not None:
                klass = factory.get_metadata("klass") or ""
                name = factory.get_name()
                if "Video" in klass and "Decoder" in klass:
                    logger.info("SRT pipeline using: %s (%s)", name, klass)
                    for prop, value in (("max-threads", 2), ("output-corrupt", True)):
                        try:
                            element.set_property(prop, value)
                            logger.info("  %s: %s=%s", name, prop, value)
                        except TypeError:
                            pass
                elif "Depay" in klass:
                    logger.info("SRT pipeline using: %s (%s)", name, klass)

        decodebin.connect("pad-added", on_pad_added)
        decodebin.connect("element-added", on_element_added)
        build_overlay_tail(pipeline, convert, sink)
        return pipeline

    # -- Lifecycle hooks ------------------------------------------------------

    def on_bus_async_done(self, pipeline: Any) -> None:
        """SRT: preserve decoder latency – do nothing."""
        logger.debug("Pipeline ASYNC_DONE (SRT) – preserving decoder latency")

    # -- Web UI ---------------------------------------------------------------

    @classmethod
    def web_ui_html(cls, config: dict[str, Any]) -> str:
        srt_host = cls._esc(config.get("srt_host", "srt://0.0.0.0:5000"))
        srt_passphrase = cls._esc(config.get("srt_passphrase", ""))
        return (
            '<div class="row">'
            '    <div class="field wide">'
            "        <label>SRT URL</label>"
            f'        <input type="text" name="srt_host" value="{srt_host}"'
            '               placeholder="srt://192.168.0.182:1600?streamid=r=0">'
            "    </div>"
            "</div>"
            '<div class="row">'
            '    <div class="field wide">'
            "        <label>Passphrase (optional)</label>"
            f'        <input type="password" name="srt_passphrase" value="{srt_passphrase}"'
            '               autocomplete="off">'
            "    </div>"
            "</div>"
        )

    # -- Config ---------------------------------------------------------------

    @classmethod
    def preflight(cls, config: dict[str, Any]) -> PinRefusal | None:
        endpoint = cls.source_endpoint(config)
        if endpoint is None:
            return check_video_pin(config_pin(config))
        return check_video_pin(config_pin(config), endpoint.host, endpoint.port)

    @classmethod
    def source_endpoint(cls, config: dict[str, Any]) -> SourceEndpoint | None:
        # Caller mode dials out, but over UDP - so the address analysis stands
        # and a connect probe would prove nothing.
        from openfollow.video.inputs.rtsp import _endpoint_from_url

        endpoint: SourceEndpoint | None = _endpoint_from_url(
            str(config.get("srt_host", "") or ""),
            scheme="srt",
            default_port=5000,
            connection_oriented=False,
        )
        return endpoint

    @classmethod
    def get_source_label(cls, config: dict[str, Any]) -> str:
        host = config.get("srt_host", "srt://0.0.0.0:5000")
        return f"SRT {redact_uri(_resolve_srt_uri(host))}"
