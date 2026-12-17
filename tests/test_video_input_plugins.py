# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Contract tests for every ``VideoInputBase`` subclass.

Each built-in input plugin must honour the base-class contract regardless
of which backend it wraps.  These tests are parametrized over the live
plugin registry so that dropping a new file into ``openfollow/video/inputs``
is automatically covered.
"""

from __future__ import annotations

import gc
from typing import Any

import pytest

from openfollow.configuration import AppConfig
from openfollow.video.failure import SourceKind
from openfollow.video.inputs import get_registry
from openfollow.video.inputs._base import (
    PRE_DECODE_QUEUE_NS,
    ConfigField,
    InputCapabilities,
    ReconnectPolicy,
    VideoInputBase,
    WebRoute,
)

pytestmark = pytest.mark.unit

# --------------------------------------------------------------------------- #
# Plugin discovery
# --------------------------------------------------------------------------- #


def _plugin_params() -> list[pytest.param]:
    return [pytest.param(cls, id=cls.input_id) for cls in sorted(get_registry().values(), key=lambda c: c.input_id)]


def _build_pipeline(plugin: type[VideoInputBase]) -> Any:
    """Build one plugin's pipeline against the hermetic GStreamer fake."""
    from unittest.mock import patch

    from tests._fake_gst import FakeElement, make_fake_gst

    available, _reason = plugin.is_available()
    if not available:
        pytest.skip("Backend is not available on this host")
    fake = make_fake_gst()
    sink = FakeElement("shared_videosink")
    config = {f.name: f.default for f in plugin.config_fields()}
    with patch("gi.repository.Gst", fake):
        return plugin().create_pipeline(
            config=config, sink=sink, build_overlay_tail=lambda *a: None, prepare_sink=lambda: sink
        )


# --------------------------------------------------------------------------- #
# Class-level metadata
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("plugin", _plugin_params())
class TestPluginMetadata:
    def test_input_id_is_nonempty(self, plugin: type[VideoInputBase]) -> None:
        assert plugin.input_id, f"{plugin.__name__} has empty input_id"

    def test_display_name_is_nonempty(self, plugin: type[VideoInputBase]) -> None:
        assert plugin.display_name, f"{plugin.__name__} has empty display_name"

    def test_registered_under_input_id(self, plugin: type[VideoInputBase]) -> None:
        assert get_registry()[plugin.input_id] is plugin


# --------------------------------------------------------------------------- #
# Config fields
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("plugin", _plugin_params())
class TestConfigFields:
    def test_returns_list_of_config_fields(self, plugin: type[VideoInputBase]) -> None:
        fields = plugin.config_fields()
        assert isinstance(fields, list)
        assert fields, f"{plugin.__name__} declared no config fields"
        for field in fields:
            assert isinstance(field, ConfigField)

    def test_every_field_exists_on_appconfig(self, plugin: type[VideoInputBase]) -> None:
        cfg = AppConfig()
        for field in plugin.config_fields():
            assert hasattr(cfg, field.name), (
                f"{plugin.__name__} declares config field {field.name!r} not present on AppConfig"
            )

    def test_defaults_match_declared_type(self, plugin: type[VideoInputBase]) -> None:
        for field in plugin.config_fields():
            if field.default is None:
                continue
            if field.type is int:
                assert isinstance(field.default, int)
            elif field.type is float:
                assert isinstance(field.default, (int, float))
            elif field.type is bool:
                assert isinstance(field.default, bool)
            elif field.type is str:
                assert isinstance(field.default, str)

    def test_labels_are_human_readable(self, plugin: type[VideoInputBase]) -> None:
        for field in plugin.config_fields():
            assert field.label
            assert field.label.strip() == field.label


# --------------------------------------------------------------------------- #
# Capabilities + reconnect policy
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("plugin", _plugin_params())
class TestCapabilities:
    def test_returns_input_capabilities(self, plugin: type[VideoInputBase]) -> None:
        caps = plugin.capabilities()
        assert isinstance(caps, InputCapabilities)

    def test_source_selection_without_discovery_is_disallowed(self, plugin: type[VideoInputBase]) -> None:
        """Source-selection overlay is driven by discovery – the combination
        ``has_source_selection=True`` + ``has_source_discovery=False`` would
        open the picker over an empty list and wedge the UI."""
        caps = plugin.capabilities()
        if caps.has_source_selection:
            assert caps.has_source_discovery, f"{plugin.__name__} selects sources but has no discovery"


@pytest.mark.parametrize("plugin", _plugin_params())
class TestReconnectPolicy:
    def test_returns_reconnect_policy(self, plugin: type[VideoInputBase]) -> None:
        policy = plugin.reconnect_policy()
        assert isinstance(policy, ReconnectPolicy)

    def test_backoff_values_are_sane(self, plugin: type[VideoInputBase]) -> None:
        policy = plugin.reconnect_policy()
        assert policy.min_delay >= 0
        assert policy.max_delay >= policy.min_delay
        assert policy.backoff_multiplier >= 1.0
        assert policy.connection_timeout >= 0


# --------------------------------------------------------------------------- #
# Web UI
# --------------------------------------------------------------------------- #


# Fields a plugin's fragment leaves to a block it loads into the same form, by
# the route that renders them (its own suite covers the markup).
_RENDERED_BY_A_LOADED_BLOCK = {
    "picam": {"picam_camera_name": 'hx-get="/section/video_source/camera-setup"'},
}


@pytest.mark.parametrize("plugin", _plugin_params())
class TestWebUI:
    def test_returns_html_string(self, plugin: type[VideoInputBase]) -> None:
        html = plugin.web_ui_html({})
        assert isinstance(html, str)
        assert html.strip(), f"{plugin.__name__} produced empty HTML"

    def test_references_every_config_field(self, plugin: type[VideoInputBase]) -> None:
        """Each plugin's form must expose every field it persists, except
        ``device_editable=False`` fields. Those are managed out-of-band (the
        Media Gallery selection is set via its grid ``/select`` route, not a
        form input, so it is deliberately absent from the standard form)."""
        values = {f.name: f.default for f in plugin.config_fields()}
        html = plugin.web_ui_html(values)
        elsewhere = _RENDERED_BY_A_LOADED_BLOCK.get(plugin.input_id, {})
        for loader in set(elsewhere.values()):
            assert loader in html, f"{plugin.__name__}.web_ui_html no longer loads {loader!r}"
        for field in plugin.config_fields():
            if not field.device_editable or field.name in elsewhere:
                continue
            assert field.name in html, f"{plugin.__name__}.web_ui_html omits field {field.name!r}"

    def test_escapes_malicious_string_values(self, plugin: type[VideoInputBase]) -> None:
        payload = '<script>alert("xss")</script>'
        values = {f.name: payload if f.type is str else f.default for f in plugin.config_fields()}
        html = plugin.web_ui_html(values)
        assert "<script>alert" not in html, f"{plugin.__name__} failed to escape user-controlled value"

    def test_web_routes_returns_list(self, plugin: type[VideoInputBase]) -> None:
        routes = plugin.web_routes()
        assert isinstance(routes, list)
        for route in routes:
            assert isinstance(route, WebRoute)
            assert route.method in {"GET", "POST"}
            assert route.path.startswith("/")

    def test_web_route_handlers_resolve(self, plugin: type[VideoInputBase]) -> None:
        instance = plugin()
        for route in plugin.web_routes():
            handler = instance.get_web_route_handler(route.handler_name)
            assert callable(handler), (
                f"{plugin.__name__} declared route {route.path} with missing handler {route.handler_name!r}"
            )


# --------------------------------------------------------------------------- #
# Config round-tripping
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("plugin", _plugin_params())
class TestConfigRoundTrip:
    def test_get_values_from_default_appconfig(self, plugin: type[VideoInputBase]) -> None:
        cfg = AppConfig()
        values = plugin.get_config_field_values(cfg)
        assert set(values.keys()) == {f.name for f in plugin.config_fields()}

    def test_apply_config_fields_roundtrip_through_web_form(self, plugin: type[VideoInputBase]) -> None:
        cfg = AppConfig()
        form: dict[str, object] = {}
        for field in plugin.config_fields():
            if field.type is str:
                form[field.name] = "roundtrip-value"
            elif field.type is int:
                form[field.name] = 123
            elif field.type is float:
                form[field.name] = 1.5

        plugin.apply_config_fields(cfg, form)

        for field in plugin.config_fields():
            if field.name not in form:
                continue
            if field.type is str:
                assert getattr(cfg, field.name) == "roundtrip-value"
            elif field.type is int:
                assert getattr(cfg, field.name) == 123
            elif field.type is float:
                assert getattr(cfg, field.name) == pytest.approx(1.5)

    def test_apply_config_fields_ignores_unparseable_numbers(self, plugin: type[VideoInputBase]) -> None:
        cfg = AppConfig()
        before = plugin.get_config_field_values(cfg)
        form = {f.name: "not-a-number" for f in plugin.config_fields() if f.type in (int, float)}
        if not form:
            pytest.skip("Plugin has no numeric fields")
        plugin.apply_config_fields(cfg, form)
        after = plugin.get_config_field_values(cfg)
        for name in form:
            assert after[name] == before[name]

    def test_apply_config_fields_restores_the_default_for_a_null_string(self, plugin: type[VideoInputBase]) -> None:
        """A web form always delivers a string, but the JSON config API passes
        a decoded ``null`` straight through. Coercing it would store the text
        "None" as the stream URL or the NDI source name."""
        cfg = AppConfig()
        str_fields = [f for f in plugin.config_fields() if f.type is str]
        if not str_fields:
            pytest.skip("Plugin has no string fields")
        for field in str_fields:
            setattr(cfg, field.name, "value-to-be-cleared")

        plugin.apply_config_fields(cfg, {f.name: None for f in str_fields})

        for field in str_fields:
            assert getattr(cfg, field.name) == field.default

    def test_config_changed_false_for_identical_configs(self, plugin: type[VideoInputBase]) -> None:
        cfg = AppConfig()
        assert plugin.config_changed(cfg, cfg) is False

    def test_config_changed_detects_per_field_mutation(self, plugin: type[VideoInputBase]) -> None:
        for field in plugin.config_fields():
            old = AppConfig()
            new = AppConfig()
            if field.type is str:
                setattr(new, field.name, "different-value")
            elif field.type is int:
                setattr(new, field.name, int(field.default or 0) + 7)
            elif field.type is float:
                setattr(new, field.name, float(field.default or 0) + 0.5)
            elif field.type is bool:
                setattr(new, field.name, not bool(field.default))
            else:
                continue
            assert plugin.config_changed(old, new) is True, (
                f"{plugin.__name__}.config_changed missed mutation of {field.name}"
            )


def test_the_config_holds_every_inputs_orientation_and_no_other() -> None:
    """What a save compares, an import coerces and the Setup Wizard turns from is the inputs' own fields."""
    from openfollow.configuration import ORIENTATION_FIELDS

    declared = {cls.orientation_field_name() for cls in get_registry().values()} - {None}
    assert set(ORIENTATION_FIELDS) == declared
    assert len(ORIENTATION_FIELDS) == len(declared)


@pytest.mark.parametrize("plugin", _plugin_params())
class TestPictureOrientation:
    """Every camera input carries its own correction; the Media Gallery plays its own media as it is."""

    def test_an_input_declares_its_orientation_field_unless_it_is_the_gallery(
        self, plugin: type[VideoInputBase]
    ) -> None:
        fields = {f.name: f for f in plugin.config_fields()}
        name = f"{plugin.input_id}_orientation"
        if plugin.input_id == "testpattern":
            assert (name in fields, plugin.orientation_field_name()) == (False, None)
        else:
            self._assert_the_four_choices(plugin, fields[name])

    @staticmethod
    def _assert_the_four_choices(plugin: type[VideoInputBase], field: ConfigField) -> None:
        name = field.name
        assert plugin.orientation_field_name() == name
        assert (field.type, field.default, field.label) == (str, "normal", "Picture orientation")
        assert [value for value, _label in field.choices] == [
            "normal",
            "rotate_180",
            "mirror_horizontal",
            "mirror_vertical",
        ]
        assert field.device_editable is False

    @pytest.mark.parametrize(
        ("orientation", "method"),
        [("normal", None), ("rotate_180", "rotate-180"), ("mirror_horizontal", "horizontal-flip"), ("bogus", None)],
    )
    def test_the_flip_follows_the_inputs_own_orientation(
        self, plugin: type[VideoInputBase], orientation: str, method: str | None
    ) -> None:
        config = {f"{plugin.input_id}_orientation": orientation}
        expected = None if plugin.input_id == "testpattern" else method
        assert plugin.flip_method(config) == expected

    def test_another_inputs_orientation_is_not_this_ones(self, plugin: type[VideoInputBase]) -> None:
        other = "srt" if plugin.input_id != "srt" else "rtsp"
        assert plugin.flip_method({f"{other}_orientation": "rotate_180"}) is None


# --------------------------------------------------------------------------- #
# Source-label + lifecycle hooks
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("plugin", _plugin_params())
class TestSourceLabel:
    def test_label_from_defaults_is_string(self, plugin: type[VideoInputBase]) -> None:
        # NDI's default source name is empty so an empty label is legitimate
        # – we only assert that the return contract (str) holds.
        values = {f.name: f.default for f in plugin.config_fields()}
        label = plugin.get_source_label(values)
        assert isinstance(label, str)

    def test_label_with_populated_config_is_nonempty(self, plugin: type[VideoInputBase]) -> None:
        values: dict[str, object] = {}
        for field in plugin.config_fields():
            if field.type is str:
                values[field.name] = "my-source"
            else:
                values[field.name] = field.default
        label = plugin.get_source_label(values)
        assert label.strip()


@pytest.mark.parametrize("plugin", _plugin_params())
class TestOptionalHooks:
    def test_is_available_returns_tuple(self, plugin: type[VideoInputBase]) -> None:
        available, reason = plugin.is_available()
        assert isinstance(available, bool)
        assert isinstance(reason, str)

    def test_discover_sources_returns_list(self, plugin: type[VideoInputBase]) -> None:
        if plugin.capabilities().has_source_discovery:
            pytest.skip(
                "Plugin-provided source discovery may touch real system "
                "boundaries (subprocess, /dev, NDI ctypes); per-plugin "
                "tests cover those cases hermetically."
            )
        assert isinstance(plugin.discover_sources(timeout=0.0), list)

    def test_cleanup_and_lifecycle_hooks_are_no_op_by_default(self, plugin: type[VideoInputBase]) -> None:
        instance = plugin()
        # None of the optional hooks should raise for a plain dummy value.
        instance.on_caps_changed(1920, 1080)
        instance.cleanup()


# A source every networked input's pin governs: RTP's default wildcard is narrowed only by a pin of its own.
_RTP_GROUP = "rtp://239.1.1.1:5004"


@pytest.mark.parametrize("plugin", _plugin_params())
class TestInterfacePinContract:
    """Every input that dials or listens on the network honours the video
    input pin; every other one ignores it and never refuses."""

    def test_the_network_inputs_are_the_ones_that_pin(self, plugin: type[VideoInputBase]) -> None:
        networked = plugin.source_kind in {SourceKind.REMOTE, SourceKind.LISTENER}
        assert plugin.pins_interface is networked

    def test_a_pinning_input_declares_the_pin_after_its_source(self, plugin: type[VideoInputBase]) -> None:
        fields = {f.name: f for f in plugin.config_fields()}
        if plugin.pins_interface:
            assert plugin.config_fields()[0].name != "video_input_iface", "field 0 is the source the receiver reads"
            assert fields["video_input_iface"].device_editable is False
        else:
            assert "video_input_iface" not in fields

    def test_a_pin_change_rebuilds_a_pinning_input(self, plugin: type[VideoInputBase]) -> None:
        old, new = AppConfig(), AppConfig()
        new.video_input_iface = "eth1"
        assert plugin.config_changed(old, new) is plugin.pins_interface

    def test_a_blank_pin_runs_on_the_station_interface(self, plugin: type[VideoInputBase]) -> None:
        cfg = AppConfig(psn_source_iface="eth0", rtp_url=_RTP_GROUP)
        if plugin.pins_interface:
            assert plugin.runtime_config(cfg)["video_input_iface"] == "eth0"
            cfg.video_input_iface = "eth1"
            assert plugin.runtime_config(cfg)["video_input_iface"] == "eth1"
        else:
            assert "video_input_iface" not in plugin.runtime_config(cfg)
        assert plugin.runtime_config(cfg) == {**plugin.get_config_field_values(cfg), **plugin.runtime_config(cfg)}

    def test_a_station_change_rebuilds_an_input_whose_pin_is_blank(self, plugin: type[VideoInputBase]) -> None:
        old, new = AppConfig(rtp_url=_RTP_GROUP), AppConfig(psn_source_iface="eth0", rtp_url=_RTP_GROUP)
        assert plugin.config_changed(old, new) is plugin.pins_interface
        # With its own pin the station does not reach it.
        old.video_input_iface = new.video_input_iface = "eth1"
        assert plugin.config_changed(old, new) is False

    def test_a_source_on_this_box_takes_no_pin(self, plugin: type[VideoInputBase]) -> None:
        """Its traffic never leaves the box, so no interface carries it."""
        cfg = AppConfig(
            psn_source_iface="eth0",
            video_input_iface="eth1",
            srt_host="srt://127.0.0.1:5000",
            rtsp_url="rtsp://127.0.0.1:8554/relay",
            rtp_url="rtp://127.0.0.1:5004",
        )
        assert plugin.runtime_config(cfg).get("video_input_iface", "") == ""

    def test_an_input_that_does_not_pin_never_refuses(
        self, plugin: type[VideoInputBase], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow import net_egress

        if plugin.pins_interface:
            pytest.skip("covered per plugin")
        monkeypatch.setattr(net_egress, "get_iface_ipv4", lambda iface: "")
        assert plugin.preflight({"video_input_iface": "eth9"}) is None


# --------------------------------------------------------------------------- #
# Base-class behaviour (not plugin-specific)
# --------------------------------------------------------------------------- #


class TestVideoInputBaseContract:
    def test_subclass_without_input_id_raises(self) -> None:
        with pytest.raises(TypeError, match="must define input_id"):

            class _BadPlugin(VideoInputBase):  # noqa: D401 – local fixture
                """Intentionally missing input_id."""

                @classmethod
                def config_fields(cls):
                    return []

                @classmethod
                def capabilities(cls):
                    return InputCapabilities()

                @classmethod
                def reconnect_policy(cls):
                    return ReconnectPolicy()

                def create_pipeline(self, config, sink, build_overlay_tail, prepare_sink):
                    return None

                @classmethod
                def web_ui_html(cls, config):
                    return ""

        # Force GC to clean up the half-built subclass from the exception
        # traceback; prevents it from lingering in __subclasses__() and
        # affecting other tests on the same worker process.
        gc.collect()

    def test_esc_helper_escapes_and_handles_falsy(self) -> None:
        assert VideoInputBase._esc("<b>&") == "&lt;b&gt;&amp;"
        assert VideoInputBase._esc("") == ""
        assert VideoInputBase._esc(None) == ""
        # Falsy-but-meaningful values escape to their text – only None is dropped.
        assert VideoInputBase._esc(0) == "0"
        assert VideoInputBase._esc(0.0) == "0.0"
        assert VideoInputBase._esc(False) == "False"

    def test_get_web_route_handler_returns_none_for_missing_method(self) -> None:
        # Plain object – NOT a ``VideoInputBase`` subclass – to avoid
        # leaking into ``VideoInputBase.__subclasses__()`` and from
        # there into ``_registry`` on any later test that resets
        # ``_discovered``. The method body is just
        # ``getattr(self, name, None)``, so any object works as ``self``.
        class _Stub:
            pass

        handler = VideoInputBase.get_web_route_handler(_Stub(), "does_not_exist")
        assert handler is None

    def test_default_get_source_label_returns_display_name(self) -> None:
        # Plain class – NOT a ``VideoInputBase`` subclass – see comment
        # on ``test_get_web_route_handler_returns_none_for_missing_method``.
        # ``get_source_label`` is a classmethod returning ``cls.display_name``;
        # invoke its underlying function with this duck-typed namespace.
        class _Stub:
            display_name = "Stubby"

        label = VideoInputBase.get_source_label.__func__(_Stub, {})
        assert label == "Stubby"


class TestApplyConfigFieldsFloatBranch:
    """No real plugin currently declares a float-type config field, so the
    base-class ``apply_config_fields`` float arm needs synthetic coverage.
    The non-float arms are exercised by every plugin's roundtrip test."""

    def _make_float_namespace(self) -> type:
        # Plain class – NOT a ``VideoInputBase`` subclass – so it can't
        # leak into the plugin registry via
        # ``VideoInputBase.__subclasses__()`` after a later test that
        # resets ``_discovered``. The base class's ``__init_subclass__``
        # rejects ``input_id = ""`` for concrete subclasses, and we
        # need ``apply_config_fields``'s logic intact, so we invoke its
        # underlying function directly with this duck-typed namespace.
        class _FloatNS:
            @classmethod
            def config_fields(cls):
                # Two fields so the post-float-assignment ``continue``
                # back to the loop head is exercised. Field zero is bool
                # – a type ``apply_config_fields`` doesn't handle, which
                # makes the ``elif f.type is float`` evaluate False on
                # the first iteration and drop into the next loop step
                # (covers the 185→175 partial branch).
                return [
                    ConfigField("debug_logging", bool, False, "Debug"),
                    ConfigField("v4l2_framerate", float, 30.0, "Frame rate"),
                    ConfigField("v4l2_device", str, "/dev/video0", "Device"),
                ]

        return _FloatNS

    @staticmethod
    def _apply(cls_namespace, cfg, form):
        # ``apply_config_fields`` is a ``@classmethod`` on
        # ``VideoInputBase``; ``__func__`` reaches its underlying
        # function so we can invoke it with an arbitrary ``cls``
        # without subclassing the abstract base.
        return VideoInputBase.apply_config_fields.__func__(cls_namespace, cfg, form)

    def test_float_value_is_assigned(self) -> None:
        ns = self._make_float_namespace()
        cfg = AppConfig()
        # All fields present so the loop iterates: bool (skipped by all
        # if/elif arms → 185→175), float (assigned), str (assigned).
        self._apply(
            ns,
            cfg,
            {
                "debug_logging": True,
                "v4l2_framerate": "59.94",
                "v4l2_device": "/dev/video1",
            },
        )
        assert cfg.v4l2_framerate == pytest.approx(59.94)
        assert cfg.v4l2_device == "/dev/video1"

    def test_unparseable_float_is_swallowed(self) -> None:
        ns = self._make_float_namespace()
        cfg = AppConfig()
        before = cfg.v4l2_framerate
        self._apply(ns, cfg, {"v4l2_framerate": "definitely-not-a-float"})
        # The except (TypeError, ValueError): pass arm fires.
        assert cfg.v4l2_framerate == before


# --------------------------------------------------------------------------- #
# Source-byte observation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("plugin", _plugin_params())
class TestSourceElementDeclaration:
    """``source_element_name`` is a claim about the built pipeline.

    A rename inside ``create_pipeline`` would silently detach the receiver's
    probe, leaving every failure classified from a phase that never advances.
    """

    def test_declared_source_element_is_actually_built(self, plugin: type[VideoInputBase]) -> None:
        name = plugin.source_element_name
        if name is None:
            pytest.skip("Input declares no source element")

        available, _reason = plugin.is_available()
        if not available:
            pytest.skip("Backend is not available on this host")

        # Build failures are not swallowed: doing so would turn a regression in
        # ``create_pipeline`` into a skipped test that never checks the element.
        pipeline = _build_pipeline(plugin)

        assert pipeline.get_by_name(name) is not None, (
            f"{plugin.input_id} declares source_element_name={name!r} but builds no element with that name"
        )

    def test_declared_name_is_not_blank(self, plugin: type[VideoInputBase]) -> None:
        name = plugin.source_element_name
        assert name is None or (name and name == name.strip())


_RECORDABLE = {"rtsp", "rtp", "srt"}


def _downstream_names(element: Any) -> set[str]:
    names: set[str] = set()
    pending, seen = list(element.links), set()
    while pending:
        nxt = pending.pop()
        if id(nxt) in seen:
            continue
        seen.add(id(nxt))
        names.add(nxt.name)
        pending.extend(nxt.links)
    return names


@pytest.mark.parametrize("plugin", _plugin_params())
class TestRecordTapDeclaration:
    """A recording hangs off ``record_tap_element_name``: the stream as received, ahead of any decoder."""

    def test_only_the_network_streams_can_be_recorded(self, plugin: type[VideoInputBase]) -> None:
        assert (plugin.record_tap_element_name is not None) == (plugin.input_id in _RECORDABLE)

    def test_the_tap_feeds_the_decoder_and_is_not_fed_by_it(self, plugin: type[VideoInputBase]) -> None:
        name = plugin.record_tap_element_name
        if name is None:
            pytest.skip("this input cannot be recorded")
        pipeline = _build_pipeline(plugin)
        tap = pipeline.get_by_name(name)
        assert tap is not None, f"{plugin.input_id} records from {name!r} but builds no element with that name"
        assert "decodebin" in _downstream_names(tap)
        assert name not in _downstream_names(pipeline.get_by_name("decodebin"))

    def test_the_tap_is_a_real_tee(self, plugin: type[VideoInputBase]) -> None:
        name = plugin.record_tap_element_name
        if name is None:
            pytest.skip("this input cannot be recorded")
        from openfollow.video.receiver import gst_runtime_available

        if not gst_runtime_available():
            pytest.skip("GStreamer runtime not available")
        from gi.repository import Gst

        Gst.init(None)
        if Gst.ElementFactory.find(plugin.source_element_name or "") is None:
            pytest.skip("source element not installed")
        sink = Gst.ElementFactory.make("fakesink", "shared_videosink")
        config = {f.name: f.default for f in plugin.config_fields()}
        pipeline = plugin().create_pipeline(
            config=config, sink=sink, build_overlay_tail=lambda *a: None, prepare_sink=lambda: sink
        )
        try:
            assert pipeline.get_by_name(name).get_factory().get_name() == "tee"
        finally:
            pipeline.set_state(Gst.State.NULL)


@pytest.mark.parametrize("plugin", _plugin_params())
class TestFrameMeterDeclaration:
    """``frame_meter_element_name`` names the queue the source limits are measured
    on. A rename would leave a 4K feed unreported; a queue that never drops would
    let a station that cannot keep up read under the limit."""

    def test_every_plugin_declares_it(self, plugin: type[VideoInputBase]) -> None:
        """Inherited, it is None and the input is silently never measured."""
        assert "frame_meter_element_name" in vars(plugin)

    def test_the_metered_element_is_a_leaky_queue_in_the_built_pipeline(self, plugin: type[VideoInputBase]) -> None:
        name = plugin.frame_meter_element_name
        if name is None:
            # Only the Media Gallery, which plays nothing past the limits.
            assert plugin.input_id == "testpattern"
            pytest.skip("the Media Gallery is not metered")
        element = _build_pipeline(plugin).get_by_name(name)
        assert element is not None, f"{plugin.input_id} meters {name!r} but builds no element with that name"
        assert element.properties.get("leaky") == 2

    def test_the_metered_element_holds_whole_frames(self, plugin: type[VideoInputBase]) -> None:
        """SRT's and RTP's queue before ``decodebin`` is leaky too, but holds stream
        bytes: metered there, packets would be counted as frames. A buffer of an
        MJPEG camera before ``jpegdec`` is one whole frame, so that is fine."""
        name = plugin.frame_meter_element_name
        if name is None:
            pytest.skip("the Media Gallery is not metered")
        element = _build_pipeline(plugin).get_by_name(name)
        assert element is not None
        assert element.properties.get("max-size-time") != PRE_DECODE_QUEUE_NS
        downstream, seen = list(element.links), set()
        while downstream:
            nxt = downstream.pop()
            if id(nxt) in seen:
                continue
            seen.add(id(nxt))
            assert nxt.name != "decodebin", f"{plugin.input_id} meters {name!r}, upstream of decodebin"
            downstream.extend(nxt.links)


# --------------------------------------------------------------------------- #
# Element timeouts vs our own
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("plugin", _plugin_params())
class TestTheElementGivesUpFirst:
    """Our watchdog must outlast the element's own clock, or its error is never
    posted and the failure gets classified from the phase alone.

    Keyed on ``source_element_name`` rather than on whatever instance names a
    pipeline happens to use, and on the declared ``SourceKind``, so a plugin
    that dials or listens over the network cannot sit outside the rule by
    naming its element something new or reaching for a source not listed here.
    """

    # Source element -> the deadline properties it must set, with the divisor
    # bringing each into seconds. ``0`` disables a deadline in GStreamer, so it
    # fails the same way a missing property does.
    _DEADLINES: dict[str, dict[str, int]] = {
        "rtspsrc": {"tcp-timeout": 1_000_000},
        # srtsrc has no connect deadline to set; it is covered by the
        # internal-retry rule below instead.
        "srtsrc": {},
        # udpsrc is a listener with nothing to dial, and its silence is the
        # stall watchdog's business, which honours the operator's own timeout.
        "udpsrc": {},
        # ndisrc discovers by name rather than dialling an address. Listed so
        # the coverage rule passes deliberately rather than by omission; if the
        # element gains a connect deadline it belongs here.
        "ndisrc": {},
    }
    # Source element -> a property that must be present and False, because the
    # element would otherwise retry internally and never post the failure.
    _NO_INTERNAL_RETRY: dict[str, str] = {"srtsrc": "auto-reconnect"}

    # Kinds that reach the network and are therefore covered by the rule.
    _NETWORKED = {SourceKind.REMOTE, SourceKind.LISTENER, SourceKind.NAMED}

    def test_every_plugin_declares_its_source_kind(self, plugin: type[VideoInputBase]) -> None:
        """The declaration is asserted rather than the value: the base default is
        LOCAL, which exempts a plugin from the rule below, so an omission reads as
        a deliberate exemption."""
        assert "source_kind" in vars(plugin), (
            f"{plugin.input_id} inherits source_kind instead of declaring it, so it counts as LOCAL "
            "and every check below skips it. Declare it, even where LOCAL is the right answer."
        )

    def test_a_networked_plugin_is_covered_by_this_rule(self, plugin: type[VideoInputBase]) -> None:
        """Without this, an input reaching the network through an element nothing
        here knows about makes every assertion below a no-op that still reports as
        passed."""
        if plugin.source_kind not in self._NETWORKED:
            pytest.skip(f"{plugin.input_id} is a local source, so it reaches no network to be slow")
        element = plugin.source_element_name
        assert element in self._DEADLINES, (
            f"{plugin.input_id} reaches the network through {element!r}, which this rule does not "
            "cover. Add its deadline properties, or an empty mapping if it genuinely has none."
        )

    def test_every_declared_deadline_is_set_and_shorter_than_our_budget(self, plugin: type[VideoInputBase]) -> None:
        required = self._DEADLINES.get(plugin.source_element_name or "")
        if not required:
            pytest.skip(f"{plugin.input_id} declares no deadline property to check")
        pipeline = _build_pipeline(plugin)
        budget = plugin.reconnect_policy().connection_timeout
        element = pipeline.get_by_name(plugin.source_element_name)
        assert element is not None

        for prop, divisor in required.items():
            assert prop in element.properties, (
                f"{plugin.input_id}: {plugin.source_element_name}.{prop} is not set, so GStreamer's "
                f"own default applies and it outlasts our {budget:.1f}s connection timeout"
            )
            value = element.properties[prop]
            assert isinstance(value, int) and value > 0, (
                f"{plugin.input_id}: {plugin.source_element_name}.{prop} is {value!r}; "
                "0 disables the deadline entirely, which is worse than the default"
            )
            seconds = value / divisor
            assert seconds < budget, (
                f"{plugin.input_id}: {plugin.source_element_name}.{prop} is {seconds:.1f}s against a "
                f"{budget:.1f}s connection timeout, so we tear it down before it reports"
            )

    def test_a_network_input_does_not_retry_behind_our_back(self, plugin: type[VideoInputBase]) -> None:
        """An element that reconnects internally never posts the failure, so the
        receiver's own retry layer has nothing to classify."""
        prop = self._NO_INTERNAL_RETRY.get(plugin.source_element_name or "")
        if prop is None:
            pytest.skip(f"{plugin.input_id} has no internal-retry property to disable")
        pipeline = _build_pipeline(plugin)
        element = pipeline.get_by_name(plugin.source_element_name)
        assert element is not None
        assert prop in element.properties, (
            f"{plugin.input_id}: {plugin.source_element_name}.{prop} is not set, so its default "
            "applies and a connect failure is retried internally instead of reaching the bus"
        )
        assert element.properties[prop] is False, (
            f"{plugin.input_id}: {plugin.source_element_name} retries internally, so a connect "
            "failure is swallowed and every cause reads as one timeout"
        )
