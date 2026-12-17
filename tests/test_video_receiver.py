# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for :class:`GstNativeSinkReceiver` in ``openfollow.video.receiver``.

The receiver is a generic pipeline orchestrator that delegates protocol-
specific work to a ``VideoInputBase`` plugin.  All GStreamer / GLib
interaction is indirected through ``Gst`` and ``GLib`` module-level
bindings that we patch with recording fakes, so every test stays hermetic
(no real GStreamer pipelines, no main-loop, no threads that touch real
system state).

Tests cover the receiver's public surface plus its non-trivial private
state transitions:

* module-level ``gst_runtime_available`` / ``discover_sources`` shims
* constructor validation, plugin-driven properties, shared sink creation
* connection lifecycle via ``play()`` / ``start()`` / ``stop()`` for
  inputs with and without source selection, plus pipeline set-state
  failure branches that schedule a reconnect
* ``create_pipeline()`` routing between placeholder (plugin unavailable
  or raises) and the happy path
* source-selection navigation, discovery scheduling, ``confirm_source_
  selection`` round-trip that saves to config
* reconnect logic with backoff and ``fallback_to_selection``
* bus / pad / caps-structure event handlers, including the no-op
  guards (event not CAPS, missing framerate, invalid values)
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from openfollow.runtime.overlay_layout import PictureGeometry, VideoRect, video_rect
from openfollow.runtime.receiver_bus import BusError
from openfollow.video import receiver as receiver_mod
from openfollow.video.connection_status import ConnectionStatus
from openfollow.video.failure import (
    RESOURCE_DOMAIN,
    RESOURCE_NOT_AUTHORIZED,
    RESOURCE_NOT_FOUND,
    RESOURCE_OPEN_READ,
    RESOURCE_SETTINGS,
    STREAM_CODEC_NOT_FOUND,
    STREAM_DOMAIN,
    ConnectionPhase,
    SourceKind,
    VideoFailure,
)
from openfollow.video.inputs import get_registry
from openfollow.video.inputs._base import (
    ConfigField,
    InputCapabilities,
    ReconnectPolicy,
    SourceEndpoint,
    VideoInputBase,
)
from openfollow.video.inputs._pin import PinRefusal
from openfollow.video.inputs.rtsp import RtspInput
from openfollow.video.source_limits import FrameMeter, OverLimit
from tests import _fake_gst as shared_fake_gst

pytestmark = pytest.mark.unit

# --------------------------------------------------------------------------- #
# Hermetic fakes for Gst / GLib
# --------------------------------------------------------------------------- #


class FakeState:
    NULL = "null"
    PLAYING = "playing"
    PAUSED = "paused"


class FakeStateChangeReturn:
    SUCCESS = "success"
    FAILURE = "failure"
    ASYNC = "async"


class FakeMessageType:
    ERROR = "error"
    EOS = "eos"
    ASYNC_DONE = "async_done"
    STATE_CHANGED = "state_changed"


class FakeEventType:
    CAPS = "caps"
    OTHER = "other"


class FakePadProbeType:
    EVENT_DOWNSTREAM = "event_downstream"
    BUFFER = "buffer"


class FakePadProbeReturn:
    OK = "ok"
    REMOVE = "remove"


class FakeElementFactory:
    """Controllable ``Gst.ElementFactory`` stand-in.

    The receiver only uses ``.find()`` and ``.make()``.  ``find()``
    returns truthy when the element is in ``available_elements``;
    ``make()`` returns a :class:`FakeElement`.
    """

    def __init__(
        self,
        *,
        available_elements: set[str] | None = None,
    ) -> None:
        # NB: ``or`` would turn an intentionally-empty set into the
        # default – fall back only when the caller passed ``None``.
        self.available_elements = {"gtksink"} if available_elements is None else available_elements
        self.made: list[tuple[str, str]] = []

    def find(self, name: str) -> object | None:
        return object() if name in self.available_elements else None

    def make(self, kind: str, name: str) -> FakeElement:
        self.made.append((kind, name))
        return FakeElement(name=name)


class FakeElement:
    """Recording element – tracks property writes and parent linkage."""

    def __init__(self, name: str = "elem") -> None:
        self._name = name
        self.properties: dict[str, Any] = {}
        self._parent: Any = None
        self._static_pads: dict[str, FakePad] = {}
        self.links: list[Any] = []

    def get_name(self) -> str:
        return self._name

    def set_property(self, key: str, value: Any) -> None:
        self.properties[key] = value

    def get_property(self, key: str) -> Any:
        return self.properties.get(key)

    def get_parent(self) -> Any:
        return self._parent

    def get_static_pad(self, name: str) -> FakePad:
        return self._static_pads.setdefault(name, FakePad(name))

    def link(self, other: Any) -> bool:
        self.links.append(other)
        return True


class FakePad:
    def __init__(self, name: str, caps: str = "") -> None:
        self._name = name
        self._caps = caps
        self.probes: list[tuple[str, Callable]] = []

    def get_name(self) -> str:
        return self._name

    def add_probe(self, probe_type: Any, callback: Callable) -> None:
        self.probes.append((probe_type, callback))

    def get_current_caps(self) -> FakeCaps | None:
        return FakeCaps(self._caps) if self._caps else None

    def query_caps(self, _filter: Any) -> FakeCaps | None:
        return FakeCaps(self._caps) if self._caps else None


class FakeCaps:
    def __init__(self, value: str) -> None:
        self._value = value

    def to_string(self) -> str:
        return self._value


class FakeBus:
    def __init__(self, pop_message: Any = None) -> None:
        self.signal_watch_added = False
        self.signal_watch_removed = False
        self.remove_count = 0
        self.message_callback: Callable | None = None
        self._pop_message = pop_message

    def add_signal_watch(self) -> None:
        self.signal_watch_added = True

    def remove_signal_watch(self) -> None:
        self.signal_watch_removed = True
        self.remove_count += 1

    def connect(self, signal: str, callback: Callable) -> None:
        assert signal == "message"
        self.message_callback = callback

    def timed_pop_filtered(self, timeout_ns: int, type_mask: str) -> Any:
        return self._pop_message


class FakePipeline:
    """Recording pipeline that returns configurable set_state outcomes."""

    def __init__(
        self,
        name: str = "pipeline",
        *,
        set_state_returns: dict[str, str] | None = None,
        bus: FakeBus | None = None,
        elements: dict[str, FakeElement] | None = None,
    ) -> None:
        self.name = name
        self.state_changes: list[str] = []
        self._return_map = dict(set_state_returns or {})
        self._bus = bus or FakeBus()
        self._elements = dict(elements or {})
        self.raise_on_null = False

    def set_state(self, state: str) -> str:
        self.state_changes.append(state)
        if self.raise_on_null and state == FakeState.NULL:
            raise RuntimeError("pipeline set NULL blew up")
        return self._return_map.get(state, FakeStateChangeReturn.SUCCESS)

    def get_state(self, timeout_ns: int = 0) -> tuple[str, str, str]:
        """Stub for pipeline.get_state(): always reports NULL immediately.

        Returns ``(StateChangeReturn, current_state, pending_state)`` as
        plain strings (FakeStateChangeReturn / FakeState values are strings).
        """
        return (FakeStateChangeReturn.SUCCESS, FakeState.NULL, FakeState.NULL)

    def get_bus(self) -> FakeBus:
        return self._bus

    def get_by_name(self, name: str) -> FakeElement | None:
        return self._elements.get(name)


class FakeGst:
    Gst = None  # filled in below
    State = FakeState
    StateChangeReturn = FakeStateChangeReturn
    MessageType = FakeMessageType
    EventType = FakeEventType
    PadProbeType = FakePadProbeType
    PadProbeReturn = FakePadProbeReturn
    MSECOND = 1_000_000  # nanoseconds per millisecond – used with pipeline bus

    def __init__(self) -> None:
        self.init_calls = 0
        self.ElementFactory = FakeElementFactory()

    def init(self, _args: Any) -> None:
        self.init_calls += 1

    @staticmethod
    def util_set_object_arg(element: Any, key: str, value: str) -> None:
        element.set_property(key, value)


class FakeGLib:
    """Records ``timeout_add`` / ``source_remove`` calls – no real timers."""

    def __init__(self) -> None:
        self.timers: dict[int, tuple[int, Callable]] = {}
        self._counter = 0
        self.removed: list[int] = []
        self.idles: list[tuple[Callable, tuple]] = []

    def timeout_add(self, delay_ms: int, callback: Callable) -> int:
        self._counter += 1
        self.timers[self._counter] = (delay_ms, callback)
        return self._counter

    def source_remove(self, source_id: int) -> None:
        self.removed.append(source_id)
        self.timers.pop(source_id, None)

    def idle_add(self, callback: Callable, *args: Any) -> int:
        self._counter += 1
        self.idles.append((callback, args))
        return self._counter

    def run_idles(self) -> None:
        idles, self.idles = self.idles, []
        for callback, args in idles:
            callback(*args)


# --------------------------------------------------------------------------- #
# Fake VideoInputBase plugin
# --------------------------------------------------------------------------- #


class FakeInput:
    """Pluggable fake input; intentionally not a VideoInputBase to avoid polluting __subclasses__()."""

    input_id = "fake"
    display_name = "Fake"
    source_element_name: str | None = None
    source_kind = SourceKind.REMOTE

    @classmethod
    def flip_method(cls, config: dict[str, Any]) -> str | None:
        return config.get("flip")

    @classmethod
    def orientation_field_name(cls) -> str | None:
        return None

    frame_meter_element_name: str | None = None

    # Defaults – override per-test via subclass.
    _available: tuple[bool, str] = (True, "")
    _capabilities = InputCapabilities(
        has_source_selection=False,
        has_source_discovery=False,
        selection_title="SELECT FAKE",
        hotkey="f",
        discovery_interval=5.0,
        force_zero_latency=False,
    )
    _reconnect_policy = ReconnectPolicy(
        max_attempts=2,
        min_delay=0.1,
        max_delay=1.0,
        backoff_multiplier=2.0,
        connection_timeout=4.0,
        fallback_to_selection=True,
    )
    _config_fields: list[ConfigField] = [
        ConfigField(name="fake_source", type=str, default="", label="Fake Source"),
    ]
    # Pipeline factory / side-effect hooks populated by tests via
    # direct attribute assignment on instances.
    create_pipeline_raises: Exception | None = None
    create_pipeline_result: Any = None
    create_pipeline_call_count: int = 0

    # -- classmethod overrides -----------------------------------------------
    @classmethod
    def config_fields(cls) -> list[ConfigField]:
        return list(cls._config_fields)

    @classmethod
    def capabilities(cls) -> InputCapabilities:
        return cls._capabilities

    @classmethod
    def reconnect_policy(cls) -> ReconnectPolicy:
        # Return a fresh copy each call, mirroring production inputs (which
        # construct a new ``ReconnectPolicy(...)``). The receiver mutates the
        # returned policy to fold in operator overrides; a shared class-level
        # instance would leak those mutations across tests.
        return replace(cls._reconnect_policy)

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        return cls._available

    # A test sets this to have every build refused, as the interface pin would,
    # or to an exception the check raises.
    _refusal: Any = None
    preflight_calls: int = 0

    @classmethod
    def preflight(cls, config: dict[str, Any]) -> Any:
        cls.preflight_calls += 1
        if isinstance(cls._refusal, Exception):
            raise cls._refusal
        return cls._refusal

    # Every config whose name lookup the receiver started.
    prefetched: tuple[dict[str, Any], ...] = ()

    @classmethod
    def prefetch(cls, config: dict[str, Any]) -> None:
        cls.prefetched = (*cls.prefetched, dict(config))

    @classmethod
    def get_source_label(cls, config: dict[str, Any]) -> str:
        return str(config.get("fake_source", "") or "")

    @classmethod
    def source_labels(cls, sources: list[str]) -> list[str]:
        return list(sources)

    # The base's field-apply, as a real input inherits it.
    apply_config_fields = VideoInputBase.__dict__["apply_config_fields"]

    @classmethod
    def web_ui_html(cls, config: dict[str, Any]) -> str:  # pragma: no cover
        return ""

    # -- instance methods ----------------------------------------------------
    def __init__(self) -> None:
        super().__init__()
        self.cleanup_calls = 0
        self.async_done_calls = 0
        self.progress_reporters: list[Any] = []
        self.segment_done_calls = 0
        self.discover_results: list[list[str]] | None = None
        self.discover_calls: list[float] = []
        self.bus_errors: list[BusError] = []

    def create_pipeline(
        self,
        config: dict[str, Any],
        sink: Any,
        build_overlay_tail: Callable,
        prepare_sink: Callable,
    ) -> Any:
        type(self).create_pipeline_call_count += 1
        if self.create_pipeline_raises is not None:
            raise self.create_pipeline_raises
        return self.create_pipeline_result

    def on_bus_async_done(self, pipeline: Any) -> None:
        self.async_done_calls += 1

    def on_bus_segment_done(self, pipeline: Any) -> bool:
        self.segment_done_calls += 1
        return True

    def on_bus_error(self, error: BusError) -> None:
        self.bus_errors.append(error)

    def observe_progress(self, pipeline: Any, report: Any) -> None:
        # Hand the reporter to the test so it can drive protocol progress the
        # way a real plugin's signal handler would.
        self.progress_reporters.append(report)

    @classmethod
    def source_endpoint(cls, config: dict[str, Any]) -> SourceEndpoint | None:
        return None

    def cleanup(self) -> None:
        self.cleanup_calls += 1

    # Note: ``discover_sources`` is a classmethod on the base; we provide
    # an instance-level shim here so tests can program per-receiver
    # results without registry lookup gymnastics.
    def discover_sources(self, timeout: float = 2.0) -> list[str]:  # type: ignore[override]
        self.discover_calls.append(timeout)
        if self.discover_results:
            return self.discover_results.pop(0)
        return []


class FakeInputAlt:
    """Second pluggable fake plugin with a different ``input_id`` and
    ``config_fields``. Used by ``swap_input`` tests to verify a plugin
    swap (RTSP-like → SRT-like) carries over the receiver instance,
    cleans up the old plugin, and rebuilds the pipeline against the
    new one. Same duck-typing rationale as ``FakeInput``."""

    input_id = "fake_alt"
    display_name = "FakeAlt"
    source_element_name: str | None = None
    source_kind = SourceKind.REMOTE
    frame_meter_element_name: str | None = None

    _available: tuple[bool, str] = (True, "")
    _capabilities = InputCapabilities(
        has_source_selection=False,
        has_source_discovery=False,
        selection_title="SELECT FAKE ALT",
        hotkey="g",
        discovery_interval=5.0,
        force_zero_latency=False,
    )
    _reconnect_policy = ReconnectPolicy(
        max_attempts=1,
        min_delay=0.1,
        max_delay=1.0,
        backoff_multiplier=2.0,
        connection_timeout=4.0,
        fallback_to_selection=False,
    )
    _config_fields: list[ConfigField] = [
        ConfigField(
            name="alt_url",
            type=str,
            default="",
            label="Alt URL",
        ),
    ]
    create_pipeline_raises: Exception | None = None
    create_pipeline_result: Any = None
    create_pipeline_call_count: int = 0

    @classmethod
    def config_fields(cls) -> list[ConfigField]:
        return list(cls._config_fields)

    @classmethod
    def capabilities(cls) -> InputCapabilities:
        return cls._capabilities

    @classmethod
    def reconnect_policy(cls) -> ReconnectPolicy:
        # Return a fresh copy each call, mirroring production inputs (which
        # construct a new ``ReconnectPolicy(...)``). The receiver mutates the
        # returned policy to fold in operator overrides; a shared class-level
        # instance would leak those mutations across tests.
        return replace(cls._reconnect_policy)

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        return cls._available

    @classmethod
    def preflight(cls, config: dict[str, Any]) -> None:
        return None

    @classmethod
    def prefetch(cls, config: dict[str, Any]) -> None:
        pass

    @classmethod
    def get_source_label(cls, config: dict[str, Any]) -> str:
        return str(config.get("alt_url", "") or "")

    @classmethod
    def web_ui_html(cls, config: dict[str, Any]) -> str:  # pragma: no cover
        return ""

    def __init__(self) -> None:
        super().__init__()
        self.cleanup_calls = 0
        self.async_done_calls = 0
        self.progress_reporters: list[Any] = []

    def create_pipeline(
        self,
        config: dict[str, Any],
        sink: Any,
        build_overlay_tail: Callable,
        prepare_sink: Callable,
    ) -> Any:
        type(self).create_pipeline_call_count += 1
        if self.create_pipeline_raises is not None:
            raise self.create_pipeline_raises
        return self.create_pipeline_result

    def on_bus_async_done(self, pipeline: Any) -> None:
        self.async_done_calls += 1

    def on_bus_error(self, error: BusError) -> None:
        pass

    def observe_progress(self, pipeline: Any, report: Any) -> None:
        self.progress_reporters.append(report)

    @classmethod
    def source_endpoint(cls, config: dict[str, Any]) -> SourceEndpoint | None:
        return None

    def cleanup(self) -> None:
        self.cleanup_calls += 1


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture
def fake_gst(monkeypatch):
    gst = FakeGst()
    monkeypatch.setattr(receiver_mod, "Gst", gst, raising=False)
    return gst


@pytest.fixture
def fake_glib(monkeypatch):
    glib = FakeGLib()
    monkeypatch.setattr(receiver_mod, "GLib", glib, raising=False)
    return glib


@pytest.fixture
def fake_input_cls(monkeypatch):
    """Registers ``FakeInput`` as the class returned by ``get_input_class``
    and restores every mutable class-level attribute after the test, so
    tests that reassign (e.g.) ``FakeInput.create_pipeline_raises`` can't
    leak state into later tests."""
    # Capture originals.
    originals = {
        name: getattr(FakeInput, name)
        for name in (
            "_available",
            "_capabilities",
            "_reconnect_policy",
            "_config_fields",
            "create_pipeline_raises",
            "create_pipeline_result",
            "create_pipeline_call_count",
            "preflight_calls",
            "prefetched",
        )
    }
    monkeypatch.setattr(
        receiver_mod,
        "get_input_class",
        lambda input_id: FakeInput if input_id == "fake" else None,
    )
    yield FakeInput
    # Restore.
    for name, value in originals.items():
        setattr(FakeInput, name, value)


@pytest.fixture
def fake_input_pair(monkeypatch):
    """Register both ``FakeInput`` and ``FakeInputAlt`` so tests can
    swap between them via ``receiver.swap_input``. Restores every
    mutable class-level attribute on both fakes at teardown."""
    originals = {
        cls: {
            name: getattr(cls, name)
            for name in (
                "_available",
                "_capabilities",
                "_reconnect_policy",
                "_config_fields",
                "create_pipeline_raises",
                "create_pipeline_result",
                "create_pipeline_call_count",
                "preflight_calls",
                "prefetched",
            )
            if hasattr(cls, name)
        }
        for cls in (FakeInput, FakeInputAlt)
    }

    def _resolve(input_id: str) -> Any:
        if input_id == "fake":
            return FakeInput
        if input_id == "fake_alt":
            return FakeInputAlt
        return None

    monkeypatch.setattr(receiver_mod, "get_input_class", _resolve)
    yield FakeInput, FakeInputAlt
    for cls, attrs in originals.items():
        for name, value in attrs.items():
            setattr(cls, name, value)


def _make_receiver(
    *,
    input_config: dict[str, Any] | None = None,
    on_widget_changed: Callable | None = None,
    overlay_renderer: Any = None,
    on_source_picked: Callable[[str, str], None] | None = None,
) -> receiver_mod.GstNativeSinkReceiver:
    return receiver_mod.GstNativeSinkReceiver(
        source_type="fake",
        input_config=dict(input_config or {}),
        reconnect_delay=0.2,
        overlay_renderer=overlay_renderer,
        on_widget_changed=on_widget_changed,
        on_source_picked=on_source_picked,
    )


# --------------------------------------------------------------------------- #
# Module-level helpers
# --------------------------------------------------------------------------- #


class TestModuleHelpers:
    def test_gst_runtime_available_true_when_bindings_present(self, fake_gst) -> None:
        """``gst_runtime_available`` reflects whether the module-level
        ``Gst`` binding is present – a proxy for ``import gi`` having
        succeeded on this host."""
        assert receiver_mod.gst_runtime_available() is True

    def test_gst_runtime_available_false_when_bindings_missing(self, monkeypatch) -> None:
        monkeypatch.setattr(receiver_mod, "Gst", None, raising=False)
        assert receiver_mod.gst_runtime_available() is False

    def test_discover_sources_returns_empty_when_ndi_plugin_missing(self, monkeypatch) -> None:
        monkeypatch.setattr(receiver_mod, "get_input_class", lambda input_id: None)
        assert receiver_mod.discover_sources(timeout=0.5) == []

    def test_discover_sources_delegates_to_ndi_plugin(self, monkeypatch) -> None:
        captured: dict[str, float] = {}

        class SpyPlugin:
            @classmethod
            def discover_sources(cls, timeout: float = 0.1) -> list[str]:
                captured["timeout"] = timeout
                return ["CAM1 (NDI)"]

        monkeypatch.setattr(
            receiver_mod,
            "get_input_class",
            lambda input_id: SpyPlugin if input_id == "ndi" else None,
        )
        assert receiver_mod.discover_sources(timeout=1.25) == ["CAM1 (NDI)"]
        assert captured["timeout"] == 1.25


# --------------------------------------------------------------------------- #
# __init__ / properties
# --------------------------------------------------------------------------- #


class TestConstructor:
    def test_unknown_source_type_raises_value_error(self, monkeypatch) -> None:
        monkeypatch.setattr(receiver_mod, "get_input_class", lambda input_id: None)
        with pytest.raises(ValueError, match="Unknown video input type"):
            receiver_mod.GstNativeSinkReceiver(source_type="nope")

    def test_initial_status_disconnected_with_configured_source(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "my-cam"})
        assert r.connected is False
        # Status marker starts in a neutral "disconnected" state (no
        # reason) because the source IS configured – we're just not
        # receiving yet.
        assert r.status_marker.is_connected is False

    def test_initial_status_disconnected_with_empty_source_sets_reason(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = _make_receiver(input_config={"fake_source": ""})
        # With no configured source, the initial status carries a reason
        # string.  We assert on observable status, not internal flags.
        assert r.connected is False

    def test_source_selection_properties_read_from_plugin_caps(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """``has_source_selection`` / hotkey / title come from the
        plugin's ``InputCapabilities``, not a hard-coded NDI branch."""
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                selection_title="PICK ONE",
                hotkey="n",
                discovery_interval=1.0,
            ),
        )
        r = _make_receiver()
        assert r.has_source_selection is True
        assert r.source_selection_hotkey == "n"
        assert r.source_selection_title == "PICK ONE"

    def test_default_properties_reflect_state_machine(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        assert r.resolution == (0, 0)
        assert r.source_framerate == 0.0
        assert r.discovered_sources == []
        assert r.selected_source_index == 0
        assert r.source_selection_active is False
        assert r.source_name == ""  # empty config → empty label


# --------------------------------------------------------------------------- #
# Shared sink / sink widget
# --------------------------------------------------------------------------- #


class TestSharedSink:
    def test_get_shared_sink_creates_gtksink_when_available(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        sink = r._get_shared_sink()
        assert isinstance(sink, FakeElement)
        assert sink.get_name() == "shared_videosink"
        assert sink.properties.get("sync") is False
        # Gst.init is called as part of shared-sink creation.
        assert fake_gst.init_calls == 1
        # Subsequent calls reuse the same sink (no second creation).
        same = r._get_shared_sink()
        assert same is sink
        assert fake_gst.init_calls == 1

    def test_each_frame_reaching_the_display_tells_the_listener_and_passes_on(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = _make_receiver()
        sink = r._get_shared_sink()
        ((kind, probe),) = sink.get_static_pad("sink").probes
        assert kind == FakePadProbeType.BUFFER
        # No listener yet: the frame passes on.
        assert probe(None, None) == FakePadProbeReturn.OK
        frames: list[None] = []
        r.set_display_frame_listener(lambda: frames.append(None))
        assert probe(None, None) == FakePadProbeReturn.OK
        assert probe(None, None) == FakePadProbeReturn.OK
        assert len(frames) == 2
        r.set_display_frame_listener(None)
        probe(None, None)
        assert len(frames) == 2

    def test_a_frame_listener_is_handed_each_source_frame_with_its_caps_only_while_set(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = _make_receiver()
        ((_kind, probe),) = r._get_shared_sink().get_static_pad("sink").probes
        pad = SimpleNamespace(get_current_caps=lambda: "caps")
        info = SimpleNamespace(get_buffer=lambda: "buffer")
        handed: list[tuple[Any, Any]] = []
        assert probe(pad, info) == FakePadProbeReturn.OK
        r.set_frame_listener(lambda buf, caps: handed.append((buf, caps)))
        assert probe(pad, info) == FakePadProbeReturn.OK
        assert handed == [("buffer", "caps")]
        r.set_frame_listener(None)
        probe(pad, info)
        assert handed == [("buffer", "caps")]

    def test_the_no_signal_placeholder_s_frames_are_not_handed_to_the_frame_listener(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = _make_receiver()
        ((_kind, probe),) = r._get_shared_sink().get_static_pad("sink").probes
        handed: list[Any] = []
        r.set_frame_listener(lambda buf, caps: handed.append(buf))
        r._state.set_placeholder_pipeline(True)
        probe(SimpleNamespace(get_current_caps=lambda: None), SimpleNamespace(get_buffer=lambda: "black"))
        assert handed == []

    def test_every_pipeline_build_counts(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        FakeInput.create_pipeline_result = FakePipeline()
        before = r.pipeline_builds
        r.create_pipeline()
        r.create_pipeline()
        assert r.pipeline_builds == before + 2

    def test_shared_sink_returns_none_when_no_embeddable_sink(self, fake_gst, fake_glib, fake_input_cls) -> None:
        fake_gst.ElementFactory = FakeElementFactory(available_elements=set())
        r = _make_receiver()
        assert r._get_shared_sink() is None

    def test_shared_sink_returns_none_when_factory_make_fails(self, fake_gst, fake_glib, fake_input_cls) -> None:
        class FailingFactory(FakeElementFactory):
            def make(self, kind: str, name: str) -> FakeElement | None:
                return None

        fake_gst.ElementFactory = FailingFactory(available_elements={"gtksink"})
        r = _make_receiver()
        assert r._get_shared_sink() is None

    def test_prepare_sink_detaches_from_previous_parent(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        sink = r._get_shared_sink()

        removed: list[FakeElement] = []

        class FakeParent:
            def remove(self, child: FakeElement) -> None:
                removed.append(child)

        parent = FakeParent()
        sink._parent = parent  # type: ignore[attr-defined]

        result = r._prepare_sink()
        assert result is sink
        assert removed == [sink]

    def test_get_sink_widget_returns_widget_property_when_present(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        sink = r._get_shared_sink()
        sink.set_property("widget", SimpleNamespace(id="gtk-widget"))
        widget = r.get_sink_widget()
        assert widget.id == "gtk-widget"

    def test_get_sink_widget_returns_none_when_sink_creation_fails(self, fake_gst, fake_glib, fake_input_cls) -> None:
        fake_gst.ElementFactory = FakeElementFactory(available_elements=set())
        r = _make_receiver()
        assert r.get_sink_widget() is None

    def test_get_sink_widget_returns_none_when_get_property_raises(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        sink = r._get_shared_sink()

        def boom(_key: str) -> Any:
            raise RuntimeError("widget not ready")

        sink.get_property = boom  # type: ignore[assignment]
        assert r.get_sink_widget() is None

    def test_on_macos_the_gtksink_sits_behind_a_device_scaler_named_as_the_shared_sink(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(receiver_mod.sys, "platform", "darwin")
        factory = FakeElementFactory(available_elements={"gtksink", "videoscale"})
        make = factory.make

        def make_with_widget(kind: str, name: str) -> FakeElement:
            element = make(kind, name)
            element.set_property("widget", "gtk widget")
            return element

        factory.make = make_with_widget  # type: ignore[method-assign]
        fake_gst.ElementFactory = factory
        wrapped: list[tuple[Any, str]] = []
        followed: list[tuple[Any, Any]] = []
        scaler = FakeElement(receiver_mod.SHARED_SINK_NAME)

        def fake_wrap(_gst: Any, inner: Any, name: str) -> Any:
            wrapped.append((inner, name))
            return scaler

        monkeypatch.setattr(receiver_mod, "device_scaled_sink", fake_wrap)
        monkeypatch.setattr(receiver_mod, "follow_widget", lambda _gst, b, w: followed.append((b, w)))
        r = _make_receiver()
        assert r._get_shared_sink() is scaler
        ((inner, name),) = wrapped
        assert name == receiver_mod.SHARED_SINK_NAME
        assert inner.get_name() == f"{receiver_mod.SHARED_SINK_NAME}_gtk"
        assert inner.properties["sync"] is False
        assert followed == [(scaler, "gtk widget")]
        assert r.get_sink_widget() == "gtk widget"

    def test_off_macos_the_gtksink_is_the_shared_sink(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        monkeypatch.setattr(receiver_mod.sys, "platform", "linux")
        fake_gst.ElementFactory = FakeElementFactory(available_elements={"gtksink", "videoscale"})
        monkeypatch.setattr(receiver_mod, "device_scaled_sink", lambda *_a: pytest.fail("wrapped off macOS"))
        sink = _make_receiver()._get_shared_sink()
        assert sink.get_name() == receiver_mod.SHARED_SINK_NAME


# --------------------------------------------------------------------------- #
# _has_configured_source and video-flow connection
# --------------------------------------------------------------------------- #


class TestVideoFlow:
    def test_has_configured_source_respects_primary_config_field(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        assert r._has_configured_source() is True
        r._input_config["fake_source"] = ""
        assert r._has_configured_source() is False
        r._input_config["fake_source"] = "   "  # whitespace-only
        assert r._has_configured_source() is False

    def test_has_configured_source_falls_back_to_label_when_no_fields(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """If a plugin declares no config fields we probe the label."""
        monkeypatch.setattr(FakeInput, "_config_fields", [])
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        # No fields → the label determines configured-ness; our fake's
        # label comes from ``fake_source`` so it's still truthy.
        assert r._has_configured_source() is True

    def test_real_frame_transitions_to_connected(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """A real decoded buffer marks the feed connected."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.set_resolution(1920, 1080)  # CAPS arrives before first frame
        r._on_sink_buffer(object(), object())
        assert r.connected is True
        assert r.resolution == (1920, 1080)
        assert r.status_marker.is_connected is True

    def test_caps_event_alone_does_not_connect(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """CAPS events are sticky and must update resolution without marking feed connected."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.set_placeholder_pipeline(False)
        assert r._state.set_resolution(1280, 720) is True
        assert r.connected is False
        assert r.status_marker.is_connected is False

    def test_real_frame_clears_pending_connection_timeout(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connection_timeout_id = 42
        r._on_sink_buffer(object(), object())
        assert 42 in fake_glib.removed
        assert r._state.connection_timeout_id is None

    def test_placeholder_frame_does_not_connect(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.set_placeholder_pipeline(True)
        r._state.connection_timeout_id = 7
        r._on_sink_buffer(object(), object())
        assert r.connected is False
        assert r.status_marker.is_connected is False
        # A placeholder frame also must not cancel a pending connect timeout.
        assert 7 not in fake_glib.removed


# --------------------------------------------------------------------------- #
# play() – paths for inputs without source selection
# --------------------------------------------------------------------------- #


class TestPlayNoSourceSelection:
    def test_no_configured_source_shows_placeholder_and_plays(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """No URL configured → the receiver builds a placeholder
        (videotestsrc) pipeline and sends it to PLAYING so the
        'No Signal' overlay is shown without ever touching the plugin's
        pipeline builder."""
        widgets: list[Any] = []
        r = _make_receiver(on_widget_changed=widgets.append)
        fake_pipeline = FakePipeline()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: fake_pipeline
        # Sink widget must be present so the widget-callback branch is
        # exercised in addition to placeholder construction.
        sink = r._get_shared_sink()
        sink.set_property("widget", SimpleNamespace(id="gtk-widget"))

        r.play()

        assert FakeState.PLAYING in fake_pipeline.state_changes
        # Observable placeholder effects: the receiver flags the placeholder
        # pipeline, publishes no source geometry for it, and never transitions
        # to connected.
        assert r._state.is_placeholder_pipeline is True
        assert r.resolution == (0, 0)
        assert r.connected is False
        # Widget change callback fires once with the sink widget.
        assert len(widgets) == 1

    def test_configured_source_starts_pipeline_and_waits_for_first_frame(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        fake_pipeline = FakePipeline()
        FakeInput.create_pipeline_result = fake_pipeline
        r._pipeline_assembler.create_placeholder_pipeline = lambda: fake_pipeline

        r.play()

        assert FakeState.PLAYING in fake_pipeline.state_changes
        # Happy path: plugin pipeline was built, not the placeholder, so
        # resolution has not been published yet (awaits first frame).
        assert r.resolution == (0, 0)
        assert r.connected is False  # awaiting first frame
        # And the plugin's create_pipeline was actually invoked exactly once.
        assert FakeInput.create_pipeline_call_count == 1

    def test_set_state_failure_schedules_reconnect(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        fake_pipeline = FakePipeline(
            set_state_returns={FakeState.PLAYING: FakeStateChangeReturn.FAILURE},
            bus=FakeBus(pop_message=None),
        )
        FakeInput.create_pipeline_result = fake_pipeline

        r.play()

        # A reconnect timeout must have been scheduled.
        assert len(fake_glib.timers) >= 1

    def test_set_state_failure_surfaces_bus_error_message(self, fake_gst, fake_glib, fake_input_cls) -> None:
        class FakeError:
            message = "pipeline broke"

        class FakeErrorMessage:
            def parse_error(self) -> tuple[FakeError, str]:
                return FakeError(), "debug-info"

        fake_pipeline = FakePipeline(
            set_state_returns={FakeState.PLAYING: FakeStateChangeReturn.FAILURE},
            bus=FakeBus(pop_message=FakeErrorMessage()),
        )
        FakeInput.create_pipeline_result = fake_pipeline
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        r.play()
        # Reconnect scheduled; the parsed bus-error message is baked
        # into the status marker's reason field.  We only assert the
        # reconnect was scheduled – reason text is a log detail.
        assert fake_glib.timers

    def test_start_alias_delegates_to_play(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        fake_pipeline = FakePipeline()
        FakeInput.create_pipeline_result = fake_pipeline
        r.start()
        assert FakeState.PLAYING in fake_pipeline.state_changes


# --------------------------------------------------------------------------- #
# play() – paths for inputs with source selection
# --------------------------------------------------------------------------- #


class TestPlaySourceSelection:
    @pytest.fixture
    def selection_input_cls(self, monkeypatch, fake_input_cls):
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                discovery_interval=0.5,
                selection_title="SELECT FAKE",
                hotkey="n",
            ),
        )
        return FakeInput

    def test_no_source_activates_selection_and_schedules_discovery(
        self, fake_gst, fake_glib, selection_input_cls
    ) -> None:
        r = _make_receiver(input_config={"fake_source": ""})
        placeholder = FakePipeline()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: placeholder

        r.play()

        assert r.source_selection_active is True
        # Discovery loop was scheduled via GLib.timeout_add.
        assert fake_glib.timers  # non-empty
        assert FakeState.PLAYING in placeholder.state_changes

    def test_configured_source_with_selection_awaits_first_frame(
        self, fake_gst, fake_glib, selection_input_cls
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        fake_pipeline = FakePipeline()
        FakeInput.create_pipeline_result = fake_pipeline

        r.play()
        # No longer in selection mode, pipeline is PLAYING.
        assert r.source_selection_active is False
        assert FakeState.PLAYING in fake_pipeline.state_changes

    def test_configured_source_set_state_failure_triggers_reconnect(
        self, fake_gst, fake_glib, selection_input_cls
    ) -> None:
        fake_pipeline = FakePipeline(
            set_state_returns={FakeState.PLAYING: FakeStateChangeReturn.FAILURE},
        )
        FakeInput.create_pipeline_result = fake_pipeline
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        r.play()
        assert fake_glib.timers  # reconnect scheduled


class TestARefusedStartIsClassified:
    """``set_state(PLAYING)`` can fail before any bus message is handled - a Pi
    Camera with no camera present does. The element's own error is on the bus
    by then, and says what failed; flattening it read as "failed for a reason
    this station does not recognise"."""

    @pytest.fixture(params=[True, False], ids=["with-picker", "without-picker"])
    def picker(self, request, monkeypatch, fake_input_cls):
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=request.param,
                has_source_discovery=request.param,
                discovery_interval=0.5,
                selection_title="SELECT FAKE",
                hotkey="n",
            ),
        )
        return request.param

    @staticmethod
    def _refusing(message: Any) -> FakePipeline:
        return FakePipeline(
            set_state_returns={FakeState.PLAYING: FakeStateChangeReturn.FAILURE},
            bus=FakeBus(pop_message=message),
        )

    def test_the_element_error_names_the_failure(self, fake_gst, fake_glib, picker) -> None:
        class _Err:
            message = "Could not find a camera named '/base/cam@36'."
            domain = RESOURCE_DOMAIN
            code = RESOURCE_NOT_FOUND

        class _Msg:
            def parse_error(self) -> tuple[_Err, str]:
                return _Err(), "gst_libcamera_src_open (): libcamera::CameraMananger::get() returned nullptr"

        FakeInput.create_pipeline_result = self._refusing(_Msg())
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r.play()
        assert r.status_marker.failure == VideoFailure.STREAM_NOT_FOUND
        assert fake_glib.timers  # retries unchanged

    def test_an_empty_bus_stays_this_stations_own_failure(self, fake_gst, fake_glib, picker) -> None:
        FakeInput.create_pipeline_result = self._refusing(None)
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r.play()
        assert r.status_marker.failure == VideoFailure.UNKNOWN
        assert fake_glib.timers

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [(SourceKind.LOCAL, VideoFailure.ACCESS_DENIED), (SourceKind.REMOTE, VideoFailure.UNAUTHORIZED)],
    )
    def test_not_authorised_is_read_by_what_the_input_opens(
        self, fake_gst, fake_glib, picker, monkeypatch, kind: SourceKind, expected: VideoFailure
    ) -> None:
        """A camera the operating system will not open is not a rejected login."""

        class _Err:
            message = "Device video access permission has been explicitly denied before"
            domain = RESOURCE_DOMAIN
            code = RESOURCE_NOT_AUTHORIZED

        class _Msg:
            def parse_error(self) -> tuple[_Err, str]:
                return _Err(), "Authorization status: 2"

        monkeypatch.setattr(FakeInput, "source_kind", kind)
        FakeInput.create_pipeline_result = self._refusing(_Msg())
        r = _make_receiver(input_config={"fake_source": "FaceTime HD Camera (1920x1080@30)"})

        r.play()

        assert r.status_marker.failure is expected
        assert fake_glib.timers

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [(SourceKind.LOCAL, VideoFailure.ACCESS_DENIED), (SourceKind.REMOTE, VideoFailure.UNAUTHORIZED)],
    )
    def test_a_posted_not_authorised_is_read_by_what_the_input_opens(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, kind: SourceKind, expected: VideoFailure
    ) -> None:
        """A permission prompt refused while the camera starts is posted to the
        bus after a start that succeeded, not left there by a refused one."""
        monkeypatch.setattr(FakeInput, "source_kind", kind)
        r = _make_receiver(input_config={"fake_source": "FaceTime HD Camera (1920x1080@30)"})

        r._handle_bus_error(
            BusError(
                "Device video access permission has been denied",
                RESOURCE_DOMAIN,
                RESOURCE_NOT_AUTHORIZED,
                "Authorization status: 2",
            )
        )

        assert r.status_marker.failure is expected
        assert fake_glib.timers


# --------------------------------------------------------------------------- #
# create_pipeline
# --------------------------------------------------------------------------- #


class TestCreatePipeline:
    def test_plugin_unavailable_falls_back_to_placeholder(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(FakeInput, "_available", (False, "SDK missing"))
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        placeholder = FakePipeline()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: placeholder

        r.create_pipeline()

        # Observable effects of the placeholder path:
        #   * status marker is set to disconnected with the reason text
        #   * the placeholder is flagged and publishes no source geometry
        #   * the plugin's create_pipeline is never invoked
        assert r.connected is False
        assert r.status_marker.error_message == "SDK missing"
        assert r._state.is_placeholder_pipeline is True
        assert r.resolution == (0, 0)
        assert FakeInput.create_pipeline_call_count == 0

    def test_plugin_raises_falls_back_to_placeholder(self, fake_gst, fake_glib, fake_input_cls) -> None:
        FakeInput.create_pipeline_raises = RuntimeError("boom")
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        placeholder = FakePipeline()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: placeholder

        r.create_pipeline()

        # The exception text propagates to the public status marker, the
        # placeholder is flagged and publishes no geometry of its own, and the
        # receiver stays disconnected.
        assert r.connected is False
        assert "boom" in r.status_marker.error_message
        assert r._state.is_placeholder_pipeline is True
        assert r.resolution == (0, 0)
        assert FakeInput.create_pipeline_call_count == 1

    def test_happy_path_sets_up_bus_and_pad_probe(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """Happy path: sets up the bus watch and adds pad probes on the
        shared videosink – an EVENT_DOWNSTREAM probe for resolution/caps
        detection and a BUFFER probe feeding the silent-stall watchdog."""
        videosink_elem = FakeElement(name="shared_videosink")
        fake_pipeline = FakePipeline(elements={"shared_videosink": videosink_elem})
        FakeInput.create_pipeline_result = fake_pipeline
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        r.create_pipeline()

        assert r._pipeline is fake_pipeline
        assert fake_pipeline._bus.signal_watch_added is True
        pad = videosink_elem.get_static_pad("sink")
        probe_types = [p[0] for p in pad.probes]
        assert probe_types == [
            FakePadProbeType.EVENT_DOWNSTREAM,
            FakePadProbeType.BUFFER,
        ]
        # The BUFFER probe stamps the last-frame clock for the watchdog.
        buffer_cb = pad.probes[1][1]
        assert buffer_cb.__name__ == "_on_sink_buffer"

    def test_pad_probes_not_duplicated_across_rebuilds(self, fake_gst, fake_glib, fake_input_cls) -> None:
        videosink_elem = FakeElement(name="shared_videosink")
        FakeInput.create_pipeline_result = FakePipeline(elements={"shared_videosink": videosink_elem})
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        r.create_pipeline()
        r.create_pipeline()  # simulate a rebuild on reconnect/heal
        r.create_pipeline()

        pad = videosink_elem.get_static_pad("sink")
        # Exactly one EVENT_DOWNSTREAM + one BUFFER probe, not three of each.
        assert len(pad.probes) == 2
        assert r._sink_probes_added is True


# --------------------------------------------------------------------------- #
# stop()
# --------------------------------------------------------------------------- #


class TestStop:
    def test_stop_sets_null_cancels_timers_and_cleans_up_plugin(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        widget_history: list[Any] = []
        r = _make_receiver(
            input_config={"fake_source": "cam-1"},
            on_widget_changed=widget_history.append,
        )
        # Install a pipeline that logs state transitions.
        fake_pipeline = FakePipeline()
        r._pipeline = fake_pipeline

        # Pretend timers exist so we can assert they're removed.
        r._state.connection_timeout_id = 100
        r._state.reconnect_source_id = 200
        r._discovery_source_id = 300

        # Avoid thread cost / flakiness: replace threading.Thread with a
        # synchronous stand-in that just runs ``target`` immediately.
        class SyncThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                self._target()

            def join(self, timeout: float = 0.0) -> None:
                return None

            def is_alive(self) -> bool:
                return False  # runs synchronously in start(), so always done

        monkeypatch.setattr(threading, "Thread", SyncThread)

        r.stop()

        assert 100 in fake_glib.removed
        assert 200 in fake_glib.removed
        assert 300 in fake_glib.removed
        assert FakeState.NULL in fake_pipeline.state_changes
        assert r._pipeline is None
        # The plugin's ``cleanup()`` method must fire exactly once.
        assert r._input.cleanup_calls == 1  # type: ignore[attr-defined]
        # Widget callback gets a None to signal "no video widget now".
        assert widget_history == [None]

    def test_stop_warns_when_null_transition_thread_is_stuck(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, caplog
    ) -> None:
        """A wedged NULL transition (unresponsive network source) is abandoned
        but logged at WARNING so the leaked pipeline/sockets are diagnosable."""
        r = _make_receiver()
        r._pipeline = FakePipeline()

        class StuckThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                pass

            def start(self) -> None:
                pass  # never runs target – simulates a wedged NULL transition

            def join(self, timeout: float = 0.0) -> None:
                return None

            def is_alive(self) -> bool:
                return True

        monkeypatch.setattr(threading, "Thread", StuckThread)

        with caplog.at_level("WARNING", logger="openfollow.video.receiver"):
            r.stop()

        assert any("did not complete within 2s on stop" in rec.message for rec in caplog.records)


# --------------------------------------------------------------------------- #
# Source-selection navigation
# --------------------------------------------------------------------------- #


class TestSourceSelectionNavigation:
    @pytest.fixture
    def selection_receiver(self, fake_gst, fake_glib, fake_input_cls, monkeypatch):
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(has_source_selection=True, has_source_discovery=True),
        )
        r = _make_receiver()
        # Prime discovered sources and activate selection so the
        # up/down methods aren't no-ops.
        r._discovered_sources = ["a", "b", "c"]
        r._selected_source_index = 1
        r._state.activate_source_selection()
        return r

    def test_select_source_up_clamps_at_zero(self, selection_receiver) -> None:
        selection_receiver.select_source_up()
        assert selection_receiver.selected_source_index == 0
        selection_receiver.select_source_up()
        assert selection_receiver.selected_source_index == 0

    def test_select_source_down_clamps_at_last(self, selection_receiver) -> None:
        selection_receiver.select_source_down()
        assert selection_receiver.selected_source_index == 2
        selection_receiver.select_source_down()
        assert selection_receiver.selected_source_index == 2

    def test_navigation_is_noop_when_selection_inactive(self, selection_receiver) -> None:
        selection_receiver._state.deactivate_source_selection()
        selection_receiver.select_source_down()
        selection_receiver.select_source_up()
        assert selection_receiver.selected_source_index == 1

    def test_confirm_requires_discovered_sources_and_active_selection(self, selection_receiver, monkeypatch) -> None:
        # Prevent the real set_source from executing side-effects; we
        # only care about the boolean contract here.
        monkeypatch.setattr(
            selection_receiver,
            "set_source",
            lambda _s: None,
            raising=True,
        )
        assert selection_receiver.confirm_source_selection() is True

        # Empty discovered list → False.
        selection_receiver._discovered_sources = []
        selection_receiver._state.activate_source_selection()
        assert selection_receiver.confirm_source_selection() is False

        # Selection inactive → False.
        selection_receiver._discovered_sources = ["a"]
        selection_receiver._state.deactivate_source_selection()
        assert selection_receiver.confirm_source_selection() is False

    def test_confirm_out_of_range_index_returns_false(self, selection_receiver) -> None:
        selection_receiver._selected_source_index = 99
        assert selection_receiver.confirm_source_selection() is False

    def test_enter_source_selection_noop_without_capability(self, fake_gst, fake_glib, fake_input_cls) -> None:
        # Default FakeInput capabilities has no source selection.
        r = _make_receiver()
        r.enter_source_selection()
        assert r.source_selection_active is False

    def test_enter_source_selection_resets_index_and_starts_discovery(self, selection_receiver) -> None:
        selection_receiver._selected_source_index = 2
        selection_receiver._discovered_sources = ["old"]
        selection_receiver.enter_source_selection()
        assert selection_receiver.source_selection_active is True
        assert selection_receiver.selected_source_index == 0
        assert selection_receiver.discovered_sources == []

    def test_exit_source_selection_restores_previous_connection(self, selection_receiver, fake_glib) -> None:
        # Simulate "was connected when we entered selection".
        selection_receiver._state.enter_source_selection()
        selection_receiver._state.was_connected_before_selection = True

        selection_receiver.exit_source_selection()
        assert selection_receiver.connected is True
        assert selection_receiver.source_selection_active is False

    def test_exit_source_selection_reconnects_when_source_still_configured(self, selection_receiver, fake_glib) -> None:
        selection_receiver._input_config["fake_source"] = "cam-1"
        selection_receiver._state.was_connected_before_selection = False

        selection_receiver.exit_source_selection()
        assert fake_glib.timers  # reconnect scheduled


# --------------------------------------------------------------------------- #
# set_source
# --------------------------------------------------------------------------- #


class TestSetSource:
    def test_set_source_with_configured_value_creates_pipeline_and_plays(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        widgets: list[Any] = []
        r = _make_receiver(on_widget_changed=widgets.append)
        fake_pipeline = FakePipeline()
        FakeInput.create_pipeline_result = fake_pipeline

        r.set_source("  cam-42  ")  # whitespace trimmed

        assert r._input_config["fake_source"] == "cam-42"
        assert FakeState.PLAYING in fake_pipeline.state_changes

    def test_set_source_empty_falls_through_to_play_placeholder(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        placeholder = FakePipeline()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: placeholder
        r.set_source("")
        assert r._input_config["fake_source"] == ""
        # No plugin create_pipeline was invoked; placeholder took over.
        assert FakeState.PLAYING in placeholder.state_changes

    def test_set_source_exception_in_create_pipeline_schedules_reconnect(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = _make_receiver()
        FakeInput.create_pipeline_raises = RuntimeError("boom")
        # create_pipeline happy-path fallback (raises -> placeholder); we
        # force the outer try/except in set_source instead by making the
        # whole create_pipeline call raise synchronously.
        r.create_pipeline = lambda: (_ for _ in ()).throw(RuntimeError("sync boom"))  # type: ignore[assignment]

        r.set_source("cam-1")
        assert fake_glib.timers  # reconnect scheduled

    def test_set_source_aborts_when_prior_pipeline_stuck(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """If the prior pipeline can't reach NULL, set_source must not hand the
        shared sink to a new pipeline – it aborts (status already surfaced)."""
        from openfollow.video.receiver import PipelineStuckError

        r = _make_receiver(input_config={"fake_source": "old-cam"})
        r._pipeline = FakePipeline()
        FakeInput.create_pipeline_call_count = 0

        def _stuck(*, swap_label):  # noqa: ANN001, ANN202
            raise PipelineStuckError("prior pipeline wedged")

        r._null_transition_current_pipeline = _stuck  # type: ignore[assignment]

        r.set_source("new-cam")

        # Aborted before building a new pipeline.
        assert FakeInput.create_pipeline_call_count == 0


# --------------------------------------------------------------------------- #
# Save source to config
# --------------------------------------------------------------------------- #


class TestSourcePickIsReported:
    """The receiver connects a picked source and hands it to whoever saves it; it writes no file."""

    @pytest.fixture
    def picking(self, fake_gst, fake_glib, fake_input_cls, monkeypatch):  # noqa: ANN001, ANN201
        monkeypatch.setattr(
            FakeInput, "_capabilities", InputCapabilities(has_source_selection=True, has_source_discovery=True)
        )
        FakeInput.create_pipeline_result = FakePipeline()
        picked: list[tuple[str, str]] = []
        r = _make_receiver(on_source_picked=lambda field, value: picked.append((field, value)))
        r._discovered_sources = ["  CAM-1 (Stage)  ", "CAM-2 (Stage)"]
        r._state.activate_source_selection()
        return r, picked

    def test_the_picked_source_is_connected_and_reported_once(self, picking) -> None:  # noqa: ANN001
        r, picked = picking

        assert r.confirm_source_selection() is True

        assert picked == [("fake_source", "CAM-1 (Stage)")]
        assert r._input_config["fake_source"] == "CAM-1 (Stage)"

    def test_nothing_is_reported_when_nothing_was_picked(self, picking) -> None:  # noqa: ANN001
        r, picked = picking
        r._state.deactivate_source_selection()

        assert r.confirm_source_selection() is False

        assert picked == []

    def test_an_input_without_a_source_field_reports_nothing(self, picking, monkeypatch) -> None:  # noqa: ANN001
        r, picked = picking
        monkeypatch.setattr(FakeInput, "_config_fields", [])
        monkeypatch.setattr(r, "set_source", lambda _source: None)

        assert r.confirm_source_selection() is True

        assert picked == []

    def test_a_pick_without_a_listener_still_connects(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        monkeypatch.setattr(
            FakeInput, "_capabilities", InputCapabilities(has_source_selection=True, has_source_discovery=True)
        )
        FakeInput.create_pipeline_result = FakePipeline()
        r = _make_receiver()
        r._discovered_sources = ["CAM-1 (Stage)"]
        r._state.activate_source_selection()

        assert r.confirm_source_selection() is True
        assert r._input_config["fake_source"] == "CAM-1 (Stage)"


# --------------------------------------------------------------------------- #
# Reconnect lifecycle
# --------------------------------------------------------------------------- #


class TestSegmentDoneLoop:
    """``_handle_bus_segment_done`` drives the Media Gallery clip's gapless loop.

    GstPipeline aggregates each sink's segment-done into one message posted by
    the pipeline, so the receiver forwards it without per-sink filtering.
    """

    def test_segment_done_drives_the_loop(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = FakePipeline()
        r._handle_bus_segment_done(object())  # aggregated message; src not inspected
        assert r._input.segment_done_calls == 1  # type: ignore[attr-defined]

    def test_segment_done_without_pipeline_is_noop(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = None
        r._handle_bus_segment_done(object())
        assert r._input.segment_done_calls == 0  # type: ignore[attr-defined]


class TestReconnect:
    def test_schedule_reconnect_uses_glib_timeout_and_updates_status(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._schedule_reconnect("lost link")
        assert fake_glib.timers
        # The one registered callback is ``_do_reconnect``.
        ((_delay, cb),) = list(fake_glib.timers.values())[:1]
        assert cb.__name__ == "_do_reconnect"

    def test_schedule_reconnect_sets_pipeline_to_null(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        pipeline = FakePipeline()
        r._pipeline = pipeline
        r._schedule_reconnect("foo")
        assert FakeState.NULL in pipeline.state_changes

    def test_schedule_reconnect_tears_down_old_bus_to_release_fds(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """Regression for the socket leak: reconnect must remove the
        old pipeline's bus signal watch, otherwise the watch keeps the
        pipeline – and its rtspsrc UDP/TCP sockets – alive across every
        reconnect until the process exhausts its fd limit."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        bus = FakeBus()
        r._pipeline = FakePipeline(bus=bus)
        r._schedule_reconnect("foo")
        assert bus.signal_watch_removed is True

    def test_do_reconnect_tears_down_old_bus_to_release_fds(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """Same leak guard on the rebuild path."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        bus = FakeBus()
        r._pipeline = FakePipeline(bus=bus)
        r._do_reconnect()
        assert bus.signal_watch_removed is True

    def test_schedule_reconnect_drops_pipeline_ref_so_teardown_runs_once(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        bus = FakeBus()
        r._pipeline = FakePipeline(bus=bus)
        r._schedule_reconnect("foo")
        # Ref dropped → _do_reconnect can't tear the same bus down twice.
        assert r._pipeline is None
        # And the watch was removed exactly once, not twice.
        assert bus.remove_count == 1

    def test_schedule_reconnect_swallows_null_failure(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        pipeline = FakePipeline()
        pipeline.raise_on_null = True
        r._pipeline = pipeline
        r._schedule_reconnect("foo")
        # Reconnect timer still armed.
        assert fake_glib.timers

    def test_cancel_reconnect_noop_when_no_source(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        r._cancel_reconnect()  # no-op
        assert fake_glib.removed == []

    def test_cancel_reconnect_removes_registered_source(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        r._state.reconnect_source_id = 7
        r._cancel_reconnect()
        assert fake_glib.removed == [7]
        assert r._state.reconnect_source_id is None

    def test_start_connection_timeout_registers_glib_timer(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._start_connection_timeout()
        assert fake_glib.timers
        # Delay is taken from the plugin's reconnect_policy.connection_timeout
        # (4.0s → 4000ms).
        ((delay, _cb),) = list(fake_glib.timers.values())[:1]
        assert delay == 4000

    def test_start_connection_timeout_skipped_when_policy_zero(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(connection_timeout=0, max_attempts=1, fallback_to_selection=False),
        )
        r = _make_receiver()
        r._start_connection_timeout()
        assert not fake_glib.timers

    def test_cancel_connection_timeout_no_op_without_source(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        r._cancel_connection_timeout()  # no-op
        assert fake_glib.removed == []

    def test_connection_timeout_triggers_reconnect_when_no_video(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connection_timeout_id = 9
        r._state.video_flow_detected = False
        # Should schedule a new reconnect
        result = r._on_connection_timeout()
        assert result is False  # one-shot
        assert fake_glib.timers  # reconnect scheduled
        assert r._state.connection_timeout_id is None

    def test_connection_timeout_noop_when_video_already_flowing(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.video_flow_detected = True
        result = r._on_connection_timeout()
        assert result is False
        assert not fake_glib.timers  # no new reconnect

    def test_do_reconnect_runs_create_and_play(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        fake_pipeline = FakePipeline()
        FakeInput.create_pipeline_result = fake_pipeline
        r._state.reconnect_attempt = 1

        result = r._do_reconnect()

        assert result is False
        assert FakeState.PLAYING in fake_pipeline.state_changes

    def test_fallback_to_placeholder_keeps_the_failure_reason(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """The reason survives giving up, because that is when it is read.

        An RTSP camera refusing a login reports ``Unauthorized (401)`` on every
        attempt and then the retries run out - so by the time an operator looks
        at the panel, a generic "No <input> connection" is all they would see.
        That sentence says no more than the Signal row, and the 401 is the
        whole diagnosis.
        """
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._status_marker.set_reconnecting(3, "Unauthorized (401)")
        r._state.reconnect_attempt = 99  # past max_attempts → fallback path

        r._do_reconnect()

        assert r._state.is_placeholder_pipeline is True
        assert r.status_marker.error_message == "Unauthorized (401)"

    def test_a_progress_note_is_never_published_as_the_failure_reason(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        """Cancelling source selection schedules a reconnect that is progress,
        not a failure. An input with ``max_attempts=1`` (NDI) falls back on the
        very next attempt, so storing that note as the error would have the
        banner say "Reconnecting to previous source" at the moment the receiver
        gave up - worse than the generic it replaced.
        """
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._state.enter_source_selection()
        r.exit_source_selection()
        r._state.reconnect_attempt = 99

        r._do_reconnect()

        assert "Reconnecting" not in r.status_marker.error_message
        assert r.status_marker.error_message == "No Fake connection"

    def test_fallback_falls_back_to_a_generic_reason_when_none_was_recorded(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        """Nothing ever reported a cause – say something rather than nothing."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._state.reconnect_attempt = 99

        r._do_reconnect()

        assert r.status_marker.error_message == "No Fake connection"

    def test_fallback_reason_is_credential_free(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """The carried reason goes back through the marker, so the redaction
        that made it safe on the way in still holds on the way out."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._status_marker.set_reconnecting(3, "Unauthorized: rtsp://operator:hunter2@cam.local:554/s")
        r._state.reconnect_attempt = 99

        r._do_reconnect()

        assert "hunter2" not in r.status_marker.error_message
        assert "cam.local:554/s" in r.status_marker.error_message

    def test_do_reconnect_reschedules_when_build_fails_into_placeholder(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        """create_pipeline swallows a build failure and installs the
        placeholder without raising; a fixed-URL reconnect must reschedule
        rather than play() the placeholder (which would strand the feed)."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        placeholder = FakePipeline()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: placeholder
        FakeInput.create_pipeline_raises = RuntimeError("transient build failure")
        r._state.reconnect_attempt = 1

        result = r._do_reconnect()

        assert result is False
        # A fresh reconnect was scheduled instead of stranding on the placeholder.
        assert fake_glib.timers
        # The placeholder was never started – we rescheduled instead of play()ing it.
        assert FakeState.PLAYING not in placeholder.state_changes

    def test_do_reconnect_exception_triggers_another_reconnect(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        FakeInput.create_pipeline_raises = RuntimeError("still broken")
        # Force the try-block path that *raises* – our receiver's
        # create_pipeline catches plugin errors and swaps to placeholder
        # internally, so we force an error at the next layer up by
        # making the placeholder creation blow up too.
        r.create_pipeline = lambda: (_ for _ in ()).throw(RuntimeError("sync boom"))  # type: ignore[assignment]
        r._state.reconnect_attempt = 1

        result = r._do_reconnect()
        assert result is False
        assert fake_glib.timers  # another reconnect scheduled

    def test_do_reconnect_fallback_to_placeholder_after_max_attempts(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """When ``ReconnectPolicy.max_attempts`` is hit and the input has
        ``fallback_to_selection``, the receiver switches to placeholder
        mode, resets the backoff, and re-enters selection."""
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
            ),
        )
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(
                max_attempts=1,
                fallback_to_selection=True,
                connection_timeout=0,
                min_delay=0.1,
                max_delay=1.0,
            ),
        )
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        placeholder = FakePipeline()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: placeholder
        r._state.reconnect_attempt = 1  # hit the limit
        assert r.source_name == "cam-1"

        result = r._do_reconnect()
        assert result is False
        assert r._state.is_placeholder_pipeline is True
        # Primary config field cleared so selection UI is empty.
        assert r._input_config["fake_source"] == ""
        assert r.source_name == ""
        assert r.source_selection_active is True
        assert FakeState.PLAYING in placeholder.state_changes

    def test_do_reconnect_no_url_falls_through_to_play_placeholder(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        placeholder = FakePipeline()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: placeholder
        r._state.reconnect_attempt = 1
        result = r._do_reconnect()
        assert result is False


class TestEveryOutageGetsTheFullReconnectBudget:
    """A feed whose video ran for its connection timeout starts its next outage at attempt 1.

    Video that stops sooner does not count as working, so a source that flaps
    on its first frames still runs out its attempts and falls back.
    """

    _RAN = 4.0  # the connection timeout of the policy below

    @pytest.fixture
    def clock(self, monkeypatch) -> list[float]:
        now = [1000.0]
        monkeypatch.setattr(receiver_mod, "time", SimpleNamespace(monotonic=lambda: now[0]))
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(
                max_attempts=3,
                min_delay=0.1,
                max_delay=1.0,
                backoff_multiplier=2.0,
                connection_timeout=self._RAN,
                stall_timeout=2.0,
                fallback_to_selection=True,
            ),
        )
        return now

    @staticmethod
    def _fail_twice_before_video(r: Any, fake_glib: Any) -> int:
        """Two refused attempts before the feed ever delivers; returns the base delay."""
        r._handle_bus_error(BusError("refused"))
        base_delay = list(fake_glib.timers.values())[-1][0]
        r._handle_bus_error(BusError("refused"))
        assert r.status_marker.reconnect_attempt == 2
        return base_delay

    def _connect_and_run(self, r: Any, clock: list[float], seconds: float) -> None:
        """Frames from the first one to the last, *seconds* later."""
        r._on_sink_buffer(object(), object())
        assert r.connected is True
        clock[0] += seconds
        r._on_sink_buffer(object(), object())

    @staticmethod
    def _attempts_until_fallback(r: Any, attempt: Any) -> int:
        """Run *attempt* then the scheduled reconnect until the receiver falls back; how many it took."""
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._pipeline_assembler.create_hold_pipeline = lambda: FakePipeline()
        FakeInput.create_pipeline_result = FakePipeline()
        for count in range(1, 10):
            attempt()
            r._do_reconnect()
            if r._state.is_placeholder_pipeline:
                return count
        raise AssertionError("never fell back to the placeholder")

    def test_a_pulled_cable_after_working_video_starts_at_attempt_one(self, fake_gst, fake_glib, fake_input_cls, clock):
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        base_delay = self._fail_twice_before_video(r, fake_glib)

        self._connect_and_run(r, clock, self._RAN)
        r._handle_bus_error(BusError("cable pulled"))

        assert r.status_marker.reconnect_attempt == 1
        assert list(fake_glib.timers.values())[-1][0] == base_delay

    def test_a_stall_after_working_video_starts_at_attempt_one(self, fake_gst, fake_glib, fake_input_cls, clock):
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        self._fail_twice_before_video(r, fake_glib)

        self._connect_and_run(r, clock, 60.0)
        clock[0] += 3.0
        r._do_watchdog()

        assert r.status_marker.reconnect_attempt == 1

    def test_a_working_feed_rebuilt_for_detection_keeps_its_full_budget(
        self, fake_gst, fake_glib, fake_input_cls, clock, monkeypatch
    ):
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        self._fail_twice_before_video(r, fake_glib)
        self._connect_and_run(r, clock, self._RAN)
        r._pipeline = FakePipeline()
        FakeInput.create_pipeline_result = FakePipeline()
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_detection_branch(_FakeDetector())
        r._handle_bus_error(BusError("camera refused a new session"))

        assert r.status_marker.reconnect_attempt == 1

    def test_video_that_stops_before_the_connection_timeout_keeps_counting(
        self, fake_gst, fake_glib, fake_input_cls, clock
    ):
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        self._fail_twice_before_video(r, fake_glib)

        self._connect_and_run(r, clock, self._RAN - 0.1)
        r._handle_bus_error(BusError("dropped after one frame"))

        assert r.status_marker.reconnect_attempt == 3

    def test_a_flapping_source_still_falls_back_to_the_placeholder(self, fake_gst, fake_glib, fake_input_cls, clock):
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        def _flap() -> None:
            self._connect_and_run(r, clock, 0.5)
            r._handle_bus_error(BusError("dropped after a moment"))

        assert self._attempts_until_fallback(r, _flap) == 3

    def test_a_source_that_freezes_after_a_moment_falls_back(self, fake_gst, fake_glib, fake_input_cls, clock):
        """The silence before the watchdog notices is no video, however long the stall timeout."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        def _freeze() -> None:
            self._connect_and_run(r, clock, 0.5)
            clock[0] += self._RAN
            r._do_watchdog()

        assert self._attempts_until_fallback(r, _freeze) == 3

    def test_a_working_feed_that_stays_down_runs_out_its_budget(self, fake_gst, fake_glib, fake_input_cls, clock):
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        self._connect_and_run(r, clock, 60.0)
        r._handle_bus_error(BusError("cable pulled"))

        assert self._attempts_until_fallback(r, lambda: r._handle_bus_error(BusError("still unplugged"))) == 2

    def test_failed_attempts_without_video_keep_counting(self, fake_gst, fake_glib, fake_input_cls, clock):
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        self._fail_twice_before_video(r, fake_glib)
        clock[0] += 60.0

        r._handle_bus_error(BusError("refused"))

        assert r.status_marker.reconnect_attempt == 3

    def test_a_placeholder_frame_is_not_video(self, fake_gst, fake_glib, fake_input_cls, clock):
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        self._fail_twice_before_video(r, fake_glib)

        r._state.set_placeholder_pipeline(True)
        r._on_sink_buffer(object(), object())
        clock[0] += 60.0
        r._on_sink_buffer(object(), object())
        r._state.set_placeholder_pipeline(False)
        r._handle_bus_error(BusError("refused"))

        assert r.status_marker.reconnect_attempt == 3


class TestSourceLabel:
    """The label the Operator Screen reads every frame, worked out only when what it names changes."""

    @pytest.fixture
    def label_calls(self, monkeypatch) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []
        label = FakeInput.get_source_label.__func__

        def counted(cls: type, config: dict[str, Any]) -> str:
            calls.append(dict(config))
            return label(cls, config)

        monkeypatch.setattr(FakeInput, "get_source_label", classmethod(counted))
        return calls

    def test_the_label_is_worked_out_once_while_nothing_changes(
        self, fake_gst, fake_glib, fake_input_cls, label_calls
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        label_calls.clear()
        assert [r.source_name for _ in range(3)] == ["cam-1"] * 3
        assert len(label_calls) == 1

    def test_a_picked_source_renames_the_label(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        assert r.source_name == "cam-1"
        r.set_source("cam-2")
        assert r.source_name == "cam-2"

    def test_a_swapped_input_names_the_label_before_it_builds(
        self, fake_gst, fake_glib, fake_input_pair, monkeypatch
    ) -> None:
        # No source configured: play() starts a placeholder, not the new input's pipeline.
        monkeypatch.setattr(FakeInputAlt, "get_source_label", classmethod(lambda cls, config: "alt"))
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)
        r = _make_receiver()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        assert r.source_name == ""
        r.swap_input("fake_alt", {})
        assert r.source_name == "alt"

    def test_a_source_picked_while_the_label_is_worked_out_is_not_hidden(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        # The stats route reads the label on the web thread while the GTK thread picks a source.
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        def label(cls: type, config: dict[str, Any]) -> str:
            name = config["fake_source"]
            r._input_config["fake_source"] = "cam-2"
            return name

        monkeypatch.setattr(FakeInput, "get_source_label", classmethod(label))
        assert r.source_name == "cam-1"
        assert r.source_name == "cam-2"

    def test_a_rebuilt_pipeline_works_the_label_out_again(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        # An input resolves what it plays as it builds, as the Media Gallery its selection on disk.
        playing = {"name": "Stage"}
        monkeypatch.setattr(FakeInput, "get_source_label", classmethod(lambda cls, config: playing["name"]))
        monkeypatch.setattr(FakeInput, "create_pipeline_result", FakePipeline())
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        assert r.source_name == "Stage"
        playing["name"] = "Concert"
        assert r.source_name == "Stage"
        r.create_pipeline()
        assert r.source_name == "Concert"

    def test_a_rebuild_while_the_label_is_worked_out_is_not_hidden(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        # The stats route reads the label on the web thread while the GTK thread rebuilds.
        playing = {"name": "Stage"}
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        def label(cls: type, config: dict[str, Any]) -> str:
            name = playing["name"]
            if name == "Stage":
                playing["name"] = "Concert"
                r.create_pipeline()
            return name

        monkeypatch.setattr(FakeInput, "get_source_label", classmethod(label))
        monkeypatch.setattr(FakeInput, "create_pipeline_result", FakePipeline())
        assert r.source_name == "Stage"
        assert r.source_name == "Concert"


class TestGlDisplay:
    """A GL display brings the sink the pipeline ends in and the widget the window shows."""

    def test_the_display_s_sink_and_widget_replace_gtksink(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        sinks: list[Any] = []

        def create_pipeline(_self: Any, config: Any, sink: Any, build_overlay_tail: Any, prepare_sink: Any) -> Any:
            sinks.append(sink)
            return FakePipeline()

        monkeypatch.setattr(FakeInput, "create_pipeline", create_pipeline)
        display = SimpleNamespace(sink=FakeElement("shared_videosink"), widget=object())
        r = receiver_mod.GstNativeSinkReceiver(source_type="fake", input_config={}, display=display)
        r.create_pipeline()
        assert sinks == [display.sink]
        assert r.get_sink_widget() is display.widget

    def test_each_frame_reaching_the_display_s_sink_tells_the_listener(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        display = SimpleNamespace(sink=FakeElement("shared_videosink"), widget=object())
        r = receiver_mod.GstNativeSinkReceiver(source_type="fake", input_config={}, display=display)
        frames: list[None] = []
        r.set_display_frame_listener(lambda: frames.append(None))
        assert r._get_shared_sink() is display.sink
        ((kind, probe),) = display.sink.get_static_pad("sink").probes
        assert kind == FakePadProbeType.BUFFER
        assert probe(None, None) == FakePadProbeReturn.OK
        assert frames == [None]

    @pytest.mark.parametrize("teardown", ["stop", "swap", "reconnect", "error"])
    def test_the_display_hands_its_frames_back_before_the_pipeline_stops(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, teardown: str
    ) -> None:
        order: list[str] = []

        class _Pipeline(FakePipeline):
            def set_state(self, state: str) -> str:
                order.append(f"set_state {state}")
                return super().set_state(state)

        class _SyncThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                self._target()

            def join(self, timeout: float = 0.0) -> None:
                return None

            def is_alive(self) -> bool:
                return False

        monkeypatch.setattr(threading, "Thread", _SyncThread)
        display = SimpleNamespace(
            sink=FakeElement("shared_videosink"), widget=object(), release_frames=lambda: order.append("release")
        )
        r = receiver_mod.GstNativeSinkReceiver(source_type="fake", input_config={}, display=display)
        r._pipeline = _Pipeline()
        if teardown == "stop":
            r.stop()
        elif teardown == "swap":
            r._null_transition_current_pipeline(swap_label="test")
        elif teardown == "reconnect":
            monkeypatch.setattr(r, "play", lambda: None)
            r._do_reconnect()
        else:
            r._schedule_reconnect("boom")

        assert order[0] == "release"
        assert f"set_state {FakeState.NULL}" in order

    @staticmethod
    def _receiver_on_a_display(fake_gst, monkeypatch, *, stuck: bool = False) -> tuple[Any, Any, list, list, list]:
        """A configured source playing on a GL display; returns it, the display, sinks, embeds and releases."""
        sinks: list[Any] = []
        embedded: list[Any] = []
        released: list[int] = []

        class _StuckPipeline(FakePipeline):
            def get_state(self, timeout_ns: int = 0) -> tuple[str, str, str]:
                return (FakeStateChangeReturn.ASYNC, FakeState.PLAYING, FakeState.NULL)

        def create_pipeline(_self: Any, config: Any, sink: Any, build_overlay_tail: Any, prepare_sink: Any) -> Any:
            sinks.append(sink)
            elements = {"shared_videosink": sink} if sink is not None else {}
            return _StuckPipeline(elements=elements) if stuck and len(sinks) == 1 else FakePipeline(elements=elements)

        def make(kind: str, name: str) -> FakeElement:
            element = FakeElement(name=name)
            element.set_property("widget", f"{kind} widget")
            return element

        monkeypatch.setattr(FakeInput, "create_pipeline", create_pipeline)
        monkeypatch.setattr(fake_gst.ElementFactory, "make", make)
        display = SimpleNamespace(
            sink=FakeElement("shared_videosink"),
            widget="GL area",
            release_frames=lambda: released.append(1),
            accept_frames=lambda: None,
        )
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake",
            input_config={"fake_source": "cam-1"},
            on_widget_changed=embedded.append,
            display=display,
        )
        monkeypatch.setattr(r, "_select_sink_name", lambda: "gtksink")
        r.create_pipeline()
        embedded.append(r.get_sink_widget())
        r.play()
        return r, display, sinks, embedded, released

    def test_a_picture_held_on_the_display_is_not_claimed_on_the_platform_sink(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r, *_ = self._receiver_on_a_display(fake_gst, monkeypatch)
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline("placeholder")
        r._pipeline_assembler.create_hold_pipeline = lambda: FakePipeline("hold")
        r._state.note_phase(ConnectionPhase.DECODING)
        r._schedule_reconnect("Stream stalled (no frames received)")
        assert r.showing_last_frame is True
        r.drop_display()
        assert r.showing_last_frame is False
        assert r._state.video_seen is True

    def test_a_last_frame_of_the_old_pipeline_does_not_mark_the_platform_sink_drawn(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r, *_ = self._receiver_on_a_display(fake_gst, monkeypatch)
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline("placeholder")
        r._pipeline_assembler.create_hold_pipeline = lambda: FakePipeline("hold")
        r._state.note_phase(ConnectionPhase.DECODING)
        pipeline = r._pipeline
        set_state = pipeline.set_state

        def last_frame_on_teardown(state: str) -> str:
            if state == FakeState.NULL:
                r._state.mark_frame_received()
            return set_state(state)

        pipeline.set_state = last_frame_on_teardown
        r.drop_display()
        r._schedule_reconnect("Stream stalled (no frames received)")
        assert r.showing_last_frame is False

    def test_a_feed_that_fails_before_drawing_on_the_platform_sink_holds_nothing(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r, *_ = self._receiver_on_a_display(fake_gst, monkeypatch)
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline("placeholder")
        r._pipeline_assembler.create_hold_pipeline = lambda: FakePipeline("hold")
        r._state.note_phase(ConnectionPhase.DECODING)
        r.drop_display()
        assert r._state.video_seen is True
        r._schedule_reconnect("Stream stalled (no frames received)")
        assert r.showing_last_frame is False
        r._state.set_placeholder_pipeline(False)
        r._state.mark_frame_received()
        r._schedule_reconnect("Stream stalled (no frames received)")
        assert r.showing_last_frame is True

    def test_a_source_awaited_on_a_held_picture_keeps_waiting_on_the_platform_sink(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(has_source_selection=True, has_source_discovery=True, discovery_interval=5.0),
        )
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(max_attempts=1, fallback_to_selection=True, connection_timeout=0),
        )
        r, *_ = self._receiver_on_a_display(fake_gst, monkeypatch)
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline("placeholder")
        r._pipeline_assembler.create_hold_pipeline = lambda: FakePipeline("hold")
        r._state.note_phase(ConnectionPhase.DECODING)
        r._state.reconnect_attempt = 1
        r._status_marker.set_reconnecting(1, "Stream stalled", failure=VideoFailure.STALLED)
        r._do_reconnect()
        before = r._status_marker.snapshot()
        r.drop_display()
        after = r._status_marker.snapshot()
        assert r.source_selection_active is False
        assert (after.error_message, after.failure) == (before.error_message, VideoFailure.STALLED)
        assert r.showing_last_frame is False
        assert r._pipeline.name == "placeholder"

    def test_dropping_the_display_rebuilds_the_pipeline_on_the_platform_sink(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r, display, sinks, embedded, released = self._receiver_on_a_display(fake_gst, monkeypatch)
        frames: list[None] = []
        r.set_display_frame_listener(lambda: frames.append(None))
        r.drop_display()

        assert released == [1]
        assert sinks[0] is display.sink and sinks[-1] is not display.sink
        # The window shows the platform sink's widget in place of the GL area.
        assert embedded == ["GL area", "gtksink widget"]
        assert FakeState.PLAYING in r._pipeline.state_changes
        # The new sink is watched like the display's was, and its frames still reach the listener.
        pad = sinks[-1].get_static_pad("sink")
        assert len(pad.probes) == len(display.sink.get_static_pad("sink").probes) == 3
        for kind, probe in pad.probes:
            if kind == FakePadProbeType.BUFFER:
                probe(pad, None)
        assert frames == [None]

    def test_a_stuck_pipeline_still_hands_the_window_and_the_next_build_to_the_platform_sink(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r, display, sinks, embedded, released = self._receiver_on_a_display(fake_gst, monkeypatch, stuck=True)

        with pytest.raises(receiver_mod.PipelineStuckError):
            r.drop_display()
        assert released == [1]
        assert embedded == ["GL area", "gtksink widget"]

        r._pipeline = None  # the stuck pipeline stopped at last
        r.create_pipeline()
        assert sinks[-1] is not display.sink and sinks[-1].get_property("widget") == "gtksink widget"

    @pytest.mark.parametrize("timer", ["reconnect", "heal", "watchdog"])
    def test_a_recovery_timer_pending_when_the_display_drops_never_acts_on_the_new_pipeline(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, timer: str
    ) -> None:
        r, _display, _sinks, _embedded, _released = self._receiver_on_a_display(fake_gst, monkeypatch)
        r.set_recovery_timers(stall_timeout=6.0, heal_interval=5.0)
        arm = {
            "reconnect": lambda: r._schedule_reconnect("lost link"),
            "heal": r._schedule_heal,
            "watchdog": r._start_watchdog,
        }
        arm[timer]()
        pending = set(fake_glib.timers)
        assert pending
        r.drop_display()

        assert not pending & set(fake_glib.timers)

    def test_dropping_the_display_with_no_platform_sink_embeds_nothing(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r, display, sinks, embedded, released = self._receiver_on_a_display(fake_gst, monkeypatch)
        monkeypatch.setattr(r, "_select_sink_name", lambda: None)
        r.drop_display()

        assert embedded == ["GL area"]
        assert sinks[-1] is None

    def test_dropping_the_display_of_an_unstarted_receiver_builds_and_plays_nothing(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r, display, sinks, embedded, released = self._receiver_on_a_display(fake_gst, monkeypatch)
        r.drop_display(play=False)

        assert embedded == ["GL area", "gtksink widget"]
        assert r._pipeline is None
        assert sinks == [display.sink]

        r.play()
        assert sinks[-1] is not display.sink

    def test_dropping_no_display_changes_nothing(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = receiver_mod.GstNativeSinkReceiver(source_type="fake", input_config={})
        pipeline = r._pipeline
        r.drop_display()
        assert r._pipeline is pipeline

    def test_the_display_takes_frames_again_only_when_its_sink_joins_the_next_pipeline(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        order: list[str] = []

        def create_pipeline(_self: Any, config: Any, sink: Any, build_overlay_tail: Any, prepare_sink: Any) -> Any:
            prepared = prepare_sink()
            order.append("build")
            return FakePipeline(elements={"shared_videosink": prepared})

        monkeypatch.setattr(FakeInput, "create_pipeline", create_pipeline)
        display = SimpleNamespace(
            sink=FakeElement("shared_videosink"),
            widget=object(),
            release_frames=lambda: order.append("release"),
            accept_frames=lambda: order.append("accept"),
        )
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake", input_config={"fake_source": "cam-1"}, display=display
        )
        r.create_pipeline()
        r._do_reconnect()

        assert order[:2] == ["accept", "build"]
        assert order.index("release") < order.index("accept", 2) < order.index("build", 2)


# --------------------------------------------------------------------------- #
# Bus handling
# --------------------------------------------------------------------------- #


class TestBusHandling:
    def test_on_bus_message_swallows_exceptions(self, fake_gst, fake_glib, fake_input_cls, caplog) -> None:
        r = _make_receiver()

        def boom(_bus, _msg) -> None:
            raise RuntimeError("wedged")

        r._bus_handler.handle_message = boom  # type: ignore[assignment]
        with caplog.at_level(logging.ERROR):
            r._on_bus_message(object(), object())  # must not raise
        assert any("Unhandled error" in rec.message for rec in caplog.records)

    def test_handle_bus_error_marks_disconnected_and_schedules_reconnect(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connected = True
        r._handle_bus_error(BusError("network down"))
        assert r._state.connected is False
        assert fake_glib.timers

    def test_handle_bus_eos_marks_disconnected_and_schedules_reconnect(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connected = True
        r._handle_bus_eos()
        assert r._state.connected is False
        assert fake_glib.timers

    def test_handle_bus_eos_skips_reconnect_when_input_loops(self, fake_gst, fake_glib, fake_input_cls) -> None:
        # A looping clip handles EOS by seeking back to start; the receiver must
        # NOT treat end-of-stream as a disconnect.
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connected = True
        r._pipeline = FakePipeline()
        r._input.on_bus_eos = lambda _pipeline: True  # type: ignore[attr-defined]
        fake_glib.timers.clear()
        r._handle_bus_eos()
        assert r._state.connected is True  # stayed connected
        assert not fake_glib.timers  # no reconnect scheduled

    def test_handle_bus_eos_reconnects_when_input_does_not_handle(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connected = True
        r._pipeline = FakePipeline()
        r._input.on_bus_eos = lambda _pipeline: False  # type: ignore[attr-defined]
        r._handle_bus_eos()
        assert r._state.connected is False
        assert fake_glib.timers

    def test_handle_bus_async_done_delegates_to_input(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        pipeline = FakePipeline()
        r._handle_bus_async_done(pipeline)
        assert r._input.async_done_calls == 1  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# Pad / caps parsing
# --------------------------------------------------------------------------- #


class TestPadEvent:
    def _make_caps_event(
        self,
        width: int,
        height: int,
        fps_num: int = 30,
        fps_den: int = 1,
        fraction_returns: tuple[bool, int, int] = None,
    ):
        structure = SimpleNamespace(
            get_value=lambda key: {"width": width, "height": height}.get(key),
            get_fraction=lambda key: fraction_returns if fraction_returns is not None else (True, fps_num, fps_den),
        )
        caps = SimpleNamespace(
            get_structure=lambda _idx: structure,
            to_string=lambda: _caps_string(width, height),
        )
        event = SimpleNamespace(
            type=FakeEventType.CAPS,
            parse_caps=lambda: caps,
        )
        info = SimpleNamespace(get_event=lambda: event)
        return info, event

    def test_non_caps_event_returns_ok_without_state_change(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        event = SimpleNamespace(type=FakeEventType.OTHER)
        info = SimpleNamespace(get_event=lambda: event)
        result = r._on_pad_event(object(), info)
        assert result == FakePadProbeReturn.OK
        assert r.resolution == (0, 0)

    def test_caps_event_updates_resolution_but_not_connected(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        info, _ = self._make_caps_event(1280, 720)
        r._on_pad_event(object(), info)
        assert r.resolution == (1280, 720)
        assert r.connected is False
        assert r.source_framerate == 30.0

    def test_caps_event_with_invalid_dims_no_state_change(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()
        info, _ = self._make_caps_event(0, 0)
        r._on_pad_event(object(), info)
        assert r.resolution == (0, 0)
        assert r.connected is False

    def test_framerate_invalid_fraction_leaves_framerate_zero(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        info, _ = self._make_caps_event(
            800,
            600,
            fraction_returns=(False, 0, 1),
        )
        r._on_pad_event(object(), info)
        assert r.source_framerate == 0.0

    def test_framerate_exception_silently_ignored(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        structure = SimpleNamespace(
            get_value=lambda key: {"width": 800, "height": 600}.get(key),
            get_fraction=lambda _k: (_ for _ in ()).throw(RuntimeError("bad")),
        )
        caps = SimpleNamespace(get_structure=lambda _i: structure, to_string=lambda: _caps_string(800, 600))
        event = SimpleNamespace(type=FakeEventType.CAPS, parse_caps=lambda: caps)
        info = SimpleNamespace(get_event=lambda: event)
        r._on_pad_event(object(), info)  # must not raise
        assert r.source_framerate == 0.0

    def test_framerate_zero_denominator_ignored(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        info, _ = self._make_caps_event(
            800,
            600,
            fraction_returns=(True, 30, 0),
        )
        r._on_pad_event(object(), info)
        assert r.source_framerate == 0.0

    def test_placeholder_caps_crossing_the_shared_sink_write_no_source_state(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        """The probe is attached once for the shared sink's lifetime, and the
        placeholder feeds that same sink - so its 1920x1080 @ 30 reaches this
        callback. Publishing it would present a source that has never
        delivered a frame as a working 1080p feed.
        """
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.set_placeholder_pipeline(True)

        info, _ = self._make_caps_event(1920, 1080, fps_num=30, fps_den=1)
        r._on_pad_event(object(), info)

        assert r.resolution == (0, 0)
        assert r.source_framerate == 0.0
        assert r.connected is False

    def test_real_caps_after_a_placeholder_publish_normally(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """The gate is the placeholder flag, not a one-way latch: the real
        pipeline that replaces it must still report its own geometry."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.set_placeholder_pipeline(True)
        r._on_pad_event(object(), self._make_caps_event(1920, 1080)[0])

        r._state.set_placeholder_pipeline(False)
        r._on_pad_event(object(), self._make_caps_event(1024, 768, fps_num=25)[0])

        assert r.resolution == (1024, 768)
        assert r.source_framerate == 25.0

    def test_placeholder_caps_leave_the_picture_alone(self, fake_gst, fake_glib, fake_input_cls) -> None:
        # Its black frame is no picture: the scene keeps the last source's box.
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._on_pad_event(object(), self._make_caps_event(704, 576)[0])
        r._state.set_placeholder_pipeline(True)
        r._on_pad_event(object(), self._make_caps_event(1920, 1080)[0])
        assert r.picture_geometry == PictureGeometry(704, 576)


def _caps_string(width: int, height: int) -> str:
    """Caps in the form ``Gst.Caps.to_string`` prints them."""
    return f"video/x-raw, format=(string)I420, width=(int){width}, height=(int){height}, framerate=(fraction)30/1"


def _caps_size_info(width: int, height: int) -> Any:
    """A sink-pad probe info carrying square-pixel caps of ``width`` x ``height``."""
    structure = SimpleNamespace(
        get_value=lambda key: {"width": width, "height": height}.get(key),
        get_fraction=lambda key: (True, 30, 1) if key == "framerate" else (False, 0, 0),
    )
    caps = SimpleNamespace(get_structure=lambda _i: structure, to_string=lambda: _caps_string(width, height))
    event = SimpleNamespace(type=FakeEventType.CAPS, parse_caps=lambda: caps)
    return SimpleNamespace(get_event=lambda: event)


class TestTheHudKeepsTheBoxOfTheFrozenPicture:
    """A rebuild stops the pipeline, but gtksink keeps its last frame up in the
    box it was drawn in until new caps arrive. The HUD must stay on it: the
    whole canvas, for a 4:3 camera on a 16:9 screen, draws the scene and reads
    the mouse a third wider than the picture under it."""

    _CANVAS = (1920, 1080)
    _PILLARBOX_4_3 = VideoRect(240, 0, 1440, 1080)

    def _box(self, r: receiver_mod.GstNativeSinkReceiver) -> VideoRect:
        """The rectangle the renderer boxes the scene into, from what the overlay is fed."""
        picture = r.picture_geometry
        return video_rect(*self._CANVAS, picture.width, picture.height)

    @pytest.mark.parametrize(
        "rebuild",
        ["reconnect", "swap_input", "swap_detection_branch", "release_source", "placeholder"],
    )
    def test_a_rebuild_keeps_the_box_until_new_caps_arrive(
        self, fake_gst, fake_glib, fake_input_pair, monkeypatch, rebuild: str
    ) -> None:
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)
        fake_input, fake_input_alt = fake_input_pair
        fake_input.create_pipeline_result = FakePipeline()
        fake_input_alt.create_pipeline_result = FakePipeline()
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = FakePipeline()
        r._on_pad_event(object(), _caps_size_info(1024, 768))
        assert self._box(r) == self._PILLARBOX_4_3

        if rebuild == "reconnect":
            r._schedule_reconnect("lost link")
        elif rebuild == "swap_input":
            r.swap_input("fake_alt", {"alt_url": "test://x"})
        elif rebuild == "swap_detection_branch":
            r.swap_detection_branch(None)
        elif rebuild == "release_source":
            r.release_source()
        else:
            r._pipeline_assembler.create_placeholder_pipeline = FakePipeline
            r._create_placeholder_pipeline()
            r._on_pad_event(object(), _caps_size_info(1920, 1080))

        # The source's own figures are gone; the picture on screen is not.
        assert r.resolution == (0, 0)
        assert self._box(r) == self._PILLARBOX_4_3

        r._state.set_placeholder_pipeline(False)
        r._on_pad_event(object(), _caps_size_info(1920, 1080))
        assert self._box(r) == VideoRect(0, 0, *self._CANVAS)

    def test_before_any_picture_the_scene_fills_the_canvas(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        assert r.picture_geometry == PictureGeometry()
        assert self._box(r) == VideoRect(0, 0, *self._CANVAS)


# --------------------------------------------------------------------------- #
# Placeholder pipeline wiring
# --------------------------------------------------------------------------- #


class TestTheLastPicture:
    """The display holds a source's last picture while its video is lost, until the source changes."""

    @staticmethod
    def _live(phase: ConnectionPhase = ConnectionPhase.DECODING) -> receiver_mod.GstNativeSinkReceiver:
        FakeInput.create_pipeline_result = FakePipeline()
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline("placeholder")
        r._pipeline_assembler.create_hold_pipeline = lambda: FakePipeline("hold")
        r.create_pipeline()
        r._state.note_phase(phase)
        r._state.connected = True
        return r

    @pytest.mark.parametrize(
        ("phase", "held"),
        [
            pytest.param(ConnectionPhase.DECODING, True, id="seen"),
            pytest.param(ConnectionPhase.DATA_ARRIVING, False, id="never-decoded"),
            pytest.param(ConnectionPhase.STARTING, False, id="never-reached"),
        ],
    )
    def test_a_failure_holds_the_picture_only_of_a_source_whose_video_was_seen(
        self, fake_gst, fake_glib, fake_input_cls, phase, held: bool
    ) -> None:
        r = self._live(phase)
        assert r.showing_last_frame is False
        r._schedule_reconnect("Stream stalled (no frames received)")
        assert r.showing_last_frame is held
        assert r._state.video_seen is (phase is ConnectionPhase.DECODING)

    def test_the_first_new_frame_ends_it(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._live()
        r._schedule_reconnect("Stream stalled (no frames received)")
        r._state.set_placeholder_pipeline(False)
        r._state.mark_frame_received()
        assert r.showing_last_frame is False

    def test_a_deliberate_rebuild_of_a_live_feed_holds_nothing(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._live()
        r.set_source("cam-1")
        assert r._state.video_seen is True
        assert r.showing_last_frame is False

    def test_closing_the_picker_reports_no_loss(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        monkeypatch.setattr(FakeInput, "_capabilities", InputCapabilities(has_source_selection=True))
        r = self._live()
        r._state.connected = False
        r._state.activate_source_selection()
        r.exit_source_selection()
        assert r.showing_last_frame is False

    def test_losing_the_pinned_interface_holds_it_and_stopping_ends_it(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = self._live()
        r.release_for_pin("Management (eth0) has no address")
        assert r.showing_last_frame is True
        r.stop()
        assert r.showing_last_frame is False

    def test_a_pin_outage_ends_a_live_feed_at_once(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """The interface's row appears at once; the card with it, not at the stall timeout."""
        r = self._live()
        pipeline = r._pipeline
        r.mark_pin_down("eth1 has no address")
        assert r.showing_last_frame is True
        assert FakeState.NULL in pipeline.state_changes
        assert r._pipeline is None
        assert r.status_marker.failure is VideoFailure.INTERFACE_DOWN
        assert r.status_marker.error_message == "eth1 has no address"
        assert r._state.reconnect_source_id in fake_glib.timers

    def test_a_last_buffer_as_a_pin_outage_ends_the_feed_does_not_end_the_loss(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = self._live()
        pipeline = r._pipeline
        set_state = pipeline.set_state

        def last_buffer_on_teardown(state: str) -> str:
            if state == FakeState.NULL:
                r._state.mark_frame_received()
            return set_state(state)

        pipeline.set_state = last_buffer_on_teardown
        r.mark_pin_down("eth1 has no address")
        assert r.showing_last_frame is True

    def test_the_reconnect_a_pin_outage_schedules_is_refused_on_the_held_picture(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r = self._live()
        r.mark_pin_down("eth1 has no address")
        monkeypatch.setattr(FakeInput, "_refusal", PinRefusal(VideoFailure.INTERFACE_DOWN, "eth1 has no address"))
        _, reconnect = fake_glib.timers[r._state.reconnect_source_id]
        reconnect()
        assert r._pipeline is None
        assert r.status_marker.failure is VideoFailure.INTERFACE_DOWN
        assert r.showing_last_frame is True

    def test_a_pin_outage_leaves_a_feed_not_yet_live_to_its_attempt(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._live(ConnectionPhase.DATA_ARRIVING)
        r._state.connected = False
        pipeline = r._pipeline
        r.mark_pin_down("eth1 has no address")
        assert r._pipeline is pipeline
        assert FakeState.NULL not in pipeline.state_changes
        assert r.showing_last_frame is False

    def test_a_pin_outage_keeps_a_held_picture_held(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._live()
        r._schedule_reconnect("Stream stalled (no frames received)")
        r._create_placeholder_pipeline()
        hold = r._pipeline
        r.mark_pin_down("eth1 has no address")
        assert r._pipeline is hold
        assert r.showing_last_frame is True

    def test_a_picker_opened_while_live_restores_no_connection_after_the_feed_dropped(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(has_source_selection=True, has_source_discovery=True, discovery_interval=5.0),
        )
        r = self._live()
        r.enter_source_selection()
        r._schedule_reconnect("Stream stalled (no frames received)")
        r.exit_source_selection()
        assert r._state.connected is False
        assert r.showing_last_frame is True

    def test_a_last_buffer_while_the_pipeline_goes_down_does_not_end_the_loss(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = self._live()
        pipeline = r._pipeline
        set_state = pipeline.set_state

        def last_buffer_on_teardown(state: str) -> str:
            if state == FakeState.NULL:
                r._state.mark_frame_received()
            return set_state(state)

        pipeline.set_state = last_buffer_on_teardown
        r._schedule_reconnect("Stream stalled (no frames received)")
        assert r.showing_last_frame is True

    @pytest.mark.parametrize(
        ("source", "seen", "held", "waiting"),
        [
            pytest.param("cam-1", True, True, False, id="same-source"),
            pytest.param("cam-2", False, True, True, id="another-source"),
            pytest.param("", False, False, False, id="source-cleared"),
        ],
    )
    def test_setting_a_source_forgets_the_old_one_s_video_only_when_it_changes(
        self, fake_gst, fake_glib, fake_input_cls, source: str, seen: bool, held: bool, waiting: bool
    ) -> None:
        r = self._live()
        r._schedule_reconnect("Stream stalled (no frames received)")
        FakeInput.create_pipeline_result = FakePipeline()
        r.set_source(source)
        assert r._state.video_seen is seen
        # The held picture stays up until the new source's first frame; a cleared source waits for nothing.
        assert r.showing_last_frame is held
        assert r.awaiting_new_source is waiting

    def test_a_new_source_s_first_frame_ends_the_held_picture(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._live()
        r._schedule_reconnect("Stream stalled (no frames received)")
        FakeInput.create_pipeline_result = FakePipeline()
        r.set_source("cam-2")
        r._state.mark_frame_received()
        assert r.showing_last_frame is False
        assert r.awaiting_new_source is False

    def test_a_new_source_that_fails_keeps_the_held_picture(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._live()
        r._schedule_reconnect("Stream stalled (no frames received)")
        FakeInput.create_pipeline_result = FakePipeline()
        r.set_source("cam-2")
        r._schedule_reconnect("Stream stalled (no frames received)")
        r._create_placeholder_pipeline()
        assert r._pipeline.name == "hold"
        assert r.awaiting_new_source is True

    def test_switching_away_from_a_live_feed_holds_nothing(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._live()
        FakeInput.create_pipeline_result = FakePipeline()
        r.set_source("cam-2")
        r._schedule_reconnect("Stream stalled (no frames received)")
        r._create_placeholder_pipeline()
        assert r.showing_last_frame is False
        assert r._pipeline.name == "placeholder"

    @pytest.mark.parametrize(
        ("source_type", "config", "seen"),
        [
            pytest.param("fake", {"fake_source": "cam-1"}, True, id="same-input"),
            pytest.param("fake", {"fake_source": " cam-1", "password": "new"}, True, id="same-source-new-login"),
            pytest.param("fake", {"fake_source": "cam-2"}, False, id="another-source"),
            pytest.param("fake", {"fake_source": " "}, False, id="source-cleared"),
            pytest.param("other", {"fake_source": "cam-1"}, False, id="another-type"),
        ],
    )
    def test_rebuilding_the_same_input_keeps_its_video_seen(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, source_type: str, config: dict, seen: bool
    ) -> None:
        monkeypatch.setattr(receiver_mod, "get_input_class", lambda _type: FakeInput)
        FakeInput.create_pipeline_result = FakePipeline()
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline("placeholder")
        r._pipeline_assembler.create_hold_pipeline = lambda: FakePipeline("hold")
        r._state.note_phase(ConnectionPhase.DECODING)
        r.swap_input(source_type, config)
        assert r._state.video_seen is seen
        assert r.showing_last_frame is False

    def test_rebuilding_a_camera_on_its_default_device_keeps_its_video_seen(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(receiver_mod, "get_input_class", lambda _type: FakeInput)
        monkeypatch.setattr(FakeInput, "_capabilities", InputCapabilities(has_source_selection=True))
        # A camera names its default device when none is set, so its label is never empty.
        monkeypatch.setattr(FakeInput, "get_source_label", classmethod(lambda cls, config: "Camera (1080p@30)"))
        FakeInput.create_pipeline_result = FakePipeline()
        r = _make_receiver(input_config={"fake_source": ""})
        r._state.note_phase(ConnectionPhase.DECODING)
        r.swap_input("fake", {"fake_source": ""})
        assert r._state.video_seen is True
        assert r.showing_last_frame is False


class TestPlaceholderWiring:
    def test_create_placeholder_clears_source_caps_and_wires_bus(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """The "No Signal" picture is ours, so it publishes no source geometry.

        A prior source's figures must not survive under it either: the panel
        would otherwise keep reporting a resolution and rate for a feed that
        has stopped delivering frames.
        """
        r = _make_receiver()
        fake_pipeline = FakePipeline()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: fake_pipeline
        r._state.set_resolution(1280, 720)
        r._state.set_source_framerate(25.0)

        r._create_placeholder_pipeline()
        assert r._pipeline is fake_pipeline
        assert fake_pipeline._bus.signal_watch_added is True
        assert r._state.is_placeholder_pipeline is True
        assert r.resolution == (0, 0)
        assert r.source_framerate == 0.0

    @pytest.mark.parametrize("seen", [True, False])
    def test_once_its_video_was_seen_the_stand_in_feeds_no_display(
        self, fake_gst, fake_glib, fake_input_cls, seen: bool
    ) -> None:
        r = _make_receiver()
        hold, black = FakePipeline(), FakePipeline()
        r._pipeline_assembler.create_hold_pipeline = lambda: hold
        r._pipeline_assembler.create_placeholder_pipeline = lambda: black
        if seen:
            r._state.note_phase(ConnectionPhase.DECODING)
        r._create_placeholder_pipeline()
        assert r._pipeline is (hold if seen else black)
        assert r._state.is_placeholder_pipeline is True
        assert hold._bus.signal_watch_added is seen

    def test_create_placeholder_returns_early_when_assembler_returns_none(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = _make_receiver()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: None
        r._create_placeholder_pipeline()
        assert r._pipeline is None

    def test_create_placeholder_disposes_an_existing_pipeline(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """An existing pipeline is torn down (bus + NULL) before the placeholder
        overwrites self._pipeline, so it isn't orphaned with its bus watch."""
        r = _make_receiver()
        old = FakePipeline()
        r._pipeline = old
        placeholder = FakePipeline()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: placeholder

        r._create_placeholder_pipeline()

        assert FakeState.NULL in old.state_changes
        assert r._pipeline is placeholder

    def test_create_placeholder_aborts_when_prior_pipeline_stuck(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """If the prior pipeline won't reach NULL, the placeholder is NOT
        installed and the old reference stays attached – the dispose runs on
        the timed guard so an unresponsive source can't wedge the main thread,
        and callers check ``self._pipeline`` before play()ing anything new."""

        class AsyncPipeline(FakePipeline):
            def get_state(self, timeout_ns: int = 0) -> tuple[str, str, str]:
                return (FakeStateChangeReturn.ASYNC, FakeState.PLAYING, FakeState.NULL)

        r = _make_receiver()
        old = AsyncPipeline()
        r._pipeline = old
        placeholder = FakePipeline()
        r._pipeline_assembler.create_placeholder_pipeline = lambda: placeholder
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r._create_placeholder_pipeline()  # must not raise

        assert r._pipeline is old  # placeholder not installed over a stuck pipeline
        assert "did not reach NULL" in r._status_marker.error_message


# --------------------------------------------------------------------------- #
# Source discovery
# --------------------------------------------------------------------------- #


class TestDiscovery:
    @pytest.fixture
    def discovery_receiver(self, fake_gst, fake_glib, fake_input_cls, monkeypatch):
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                discovery_interval=1.0,
            ),
        )
        return _make_receiver()

    def test_schedule_discovery_noop_without_capability(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver()  # default: no discovery capability
        r._schedule_discovery()
        assert not fake_glib.timers

    def test_cancel_discovery_noop_without_id(self, discovery_receiver) -> None:
        discovery_receiver._cancel_discovery()  # no raise

    def test_cancel_discovery_removes_source(self, discovery_receiver, fake_glib) -> None:
        discovery_receiver._discovery_source_id = 77
        discovery_receiver._cancel_discovery()
        assert 77 in fake_glib.removed
        assert discovery_receiver._discovery_source_id is None

    def test_do_discovery_skipped_when_connected_and_not_selecting(self, discovery_receiver) -> None:
        discovery_receiver._state.connected = True
        discovery_receiver._state.deactivate_source_selection()
        assert discovery_receiver._do_discovery() is False

    def test_do_discovery_skipped_when_already_running(self, discovery_receiver) -> None:
        discovery_receiver._discovery_running = True
        result = discovery_receiver._do_discovery()
        assert result is True

    def test_do_discovery_spawns_thread_synchronously(self, discovery_receiver, monkeypatch) -> None:
        """We substitute threading.Thread with a sync stand-in so the
        worker runs on the calling thread – this lets us assert on the
        post-run state without sleeping."""

        class SyncThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                self._target()

            def join(self, timeout: float = 0.0) -> None:
                return None

        monkeypatch.setattr(threading, "Thread", SyncThread)
        discovery_receiver._input.discover_results = [["cam-a", "cam-b"]]

        result = discovery_receiver._do_discovery()
        assert result is True
        assert discovery_receiver.discovered_sources == ["cam-a", "cam-b"]
        assert discovery_receiver._discovery_running is False

    def test_do_discovery_preserves_selection_when_source_still_present(self, discovery_receiver, monkeypatch) -> None:
        class SyncThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                self._target()

            def join(self, timeout: float = 0.0) -> None:
                return None

        monkeypatch.setattr(threading, "Thread", SyncThread)
        discovery_receiver._discovered_sources = ["old-a", "old-b"]
        discovery_receiver._selected_source_index = 1  # was "old-b"
        discovery_receiver._input.discover_results = [["old-a", "old-b", "new-c"]]

        discovery_receiver._do_discovery()
        # ``old-b`` is at index 1 in new list → selection preserved.
        assert discovery_receiver.selected_source_index == 1
        assert discovery_receiver.discovered_sources == ["old-a", "old-b", "new-c"]

    def test_do_discovery_clamps_selection_when_previous_source_missing(self, discovery_receiver, monkeypatch) -> None:
        class SyncThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                self._target()

            def join(self, timeout: float = 0.0) -> None:
                return None

        monkeypatch.setattr(threading, "Thread", SyncThread)
        discovery_receiver._discovered_sources = ["old-a", "old-b", "old-c"]
        discovery_receiver._selected_source_index = 2  # was "old-c"
        discovery_receiver._input.discover_results = [["only-one"]]

        discovery_receiver._do_discovery()
        # Old selection gone → clamp to last available index (0).
        assert discovery_receiver.selected_source_index == 0

    def test_do_discovery_handles_plugin_exception(self, discovery_receiver, monkeypatch, caplog) -> None:
        class SyncThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                self._target()

            def join(self, timeout: float = 0.0) -> None:
                return None

        monkeypatch.setattr(threading, "Thread", SyncThread)

        def bad_discover(timeout: float = 0.0) -> list[str]:
            raise RuntimeError("sdk broken")

        discovery_receiver._input.discover_sources = bad_discover  # type: ignore[assignment]
        with caplog.at_level(logging.WARNING):
            discovery_receiver._do_discovery()
        # The _discovery_running flag was reset so a future call can
        # proceed – this is the real invariant we're protecting.
        assert discovery_receiver._discovery_running is False

    def test_do_discovery_clears_source_id_when_connected_and_not_selecting(
        self, discovery_receiver, fake_glib
    ) -> None:
        """A recurring discovery tick that returns False auto-removes its
        GLib source; the receiver must drop the now-freed id so a later
        ``_cancel_discovery`` doesn't ``source_remove`` a reused id."""
        discovery_receiver._discovery_source_id = 42
        discovery_receiver._state.connected = True
        discovery_receiver._state.deactivate_source_selection()

        assert discovery_receiver._do_discovery() is False
        assert discovery_receiver._discovery_source_id is None

        # The follow-up cancel is a clean no-op – no source_remove on the
        # stale id.
        discovery_receiver._cancel_discovery()
        assert 42 not in fake_glib.removed

    def test_do_discovery_honours_concurrent_navigation(self, discovery_receiver, monkeypatch) -> None:
        """While reconciliation runs, the input thread may navigate the
        selection.  Reconciliation must read+write the index in one locked
        critical section, so navigation that lands mid-discovery isn't
        clobbered – otherwise the operator's highlighted row jumps back."""

        class SyncThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                self._target()

            def join(self, timeout: float = 0.0) -> None:
                return None

        monkeypatch.setattr(threading, "Thread", SyncThread)

        # Instrument the discovery lock so the operator's navigation fires
        # as the *second* lock section is released.  The first release is
        # ``_do_discovery``'s running-flag guard; the second is where
        # ``_run_discovery`` reads source state.  In the buggy two-section
        # version this lands in the gap between reading ``old_idx`` and
        # writing the result; in the fixed single section the index is
        # already committed before the navigation fires.
        real_lock = discovery_receiver._discovery_lock

        class NavOnSecondRelease:
            def __init__(self) -> None:
                self._releases = 0

            def __enter__(self):  # noqa: ANN204
                return real_lock.__enter__()

            def __exit__(self, *exc):  # noqa: ANN002, ANN204
                result = real_lock.__exit__(*exc)
                self._releases += 1
                if self._releases == 2:
                    discovery_receiver._selected_source_index = 1
                return result

        discovery_receiver._discovery_lock = NavOnSecondRelease()
        discovery_receiver._discovered_sources = ["cam-a", "cam-b"]
        discovery_receiver._selected_source_index = 0  # operator on "cam-a"
        discovery_receiver._input.discover_results = [["cam-a", "cam-b"]]

        discovery_receiver._do_discovery()

        # Operator navigated to "cam-b" (still present) → their fresh
        # selection wins; it must not snap back to index 0.
        assert discovery_receiver.selected_source_index == 1
        assert discovery_receiver.discovered_sources == ["cam-a", "cam-b"]


class TestThePickerNamesWhatItLists:
    """A source stored by an opaque key (a camera's unique ID) is listed by name;
    confirming still selects the key."""

    @pytest.fixture
    def picker(self, fake_gst, fake_glib, fake_input_cls, monkeypatch):
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(has_source_selection=True, has_source_discovery=True, discovery_interval=1.0),
        )
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)
        r = _make_receiver()
        r._state.activate_source_selection()
        r._input.discover_results = [["0x14100000", "47B4B64B"]]
        return r

    def _names(self, monkeypatch, names) -> None:  # noqa: ANN001
        monkeypatch.setattr(FakeInput, "source_labels", classmethod(names))

    def test_the_picker_lists_names_and_confirms_the_key(self, picker, monkeypatch) -> None:
        names = {"0x14100000": "Capture Card", "47B4B64B": "FaceTime HD Camera"}
        self._names(monkeypatch, lambda _cls, sources: [names[s] for s in sources])

        picker._do_discovery()

        assert picker.discovered_source_labels == ["Capture Card", "FaceTime HD Camera"]
        assert picker.discovered_sources == ["0x14100000", "47B4B64B"]
        picker.select_source_down()
        assert picker.confirm_source_selection() is True
        assert picker._input_config["fake_source"] == "47B4B64B"

    def test_an_input_that_names_nothing_lists_its_sources(self, picker) -> None:
        picker._do_discovery()

        assert picker.discovered_source_labels == ["0x14100000", "47B4B64B"]

    def test_a_naming_that_fails_lists_the_sources(self, picker, monkeypatch, caplog) -> None:
        def _boom(_cls, _sources):  # noqa: ANN001, ANN202
            raise RuntimeError("no names")

        self._names(monkeypatch, _boom)
        with caplog.at_level(logging.WARNING):
            picker._do_discovery()

        assert picker.discovered_source_labels == ["0x14100000", "47B4B64B"]
        assert "Naming Fake sources failed" in caplog.text

    def test_names_that_do_not_line_up_are_not_shown(self, picker, monkeypatch) -> None:
        """One name short would put every later name beside the wrong source."""
        self._names(monkeypatch, lambda _cls, _sources: ["FaceTime HD Camera"])

        picker._do_discovery()

        assert picker.discovered_source_labels == ["0x14100000", "47B4B64B"]

    def test_a_new_scan_starts_without_the_old_names(self, picker) -> None:
        picker._do_discovery()
        # Hold the next scan back, so only the reopened picker can have cleared them.
        picker._discovery_running = True

        picker.enter_source_selection()

        assert picker.discovered_source_labels == []

    def test_another_input_forgets_the_old_names(self, picker, fake_input_pair) -> None:
        picker._do_discovery()
        FakeInputAlt.create_pipeline_result = FakePipeline()

        picker.swap_input("fake_alt", {"alt_url": "test://x"})

        assert picker.discovered_source_labels == []

    def test_enter_while_the_picker_still_scans_never_stores_the_label(self, picker, monkeypatch) -> None:
        """The label names the camera; storing it as the ID made a connected camera read as not found."""
        from openfollow.configuration import AppConfig
        from openfollow.runtime import app_modes

        monkeypatch.setattr(
            FakeInput, "get_source_label", classmethod(lambda _cls, _cfg: "FaceTime HD Camera (1920x1080@30)")
        )
        picker._input_config["fake_source"] = "47B4B64B"
        app = SimpleNamespace(
            _config=AppConfig(), _button_detection=None, _settings_menu_active=False, _video_receiver=picker
        )

        app_modes.handle_key_press(app, "Enter")

        assert picker._input_config["fake_source"] == "47B4B64B"
        assert picker.source_selection_active is True

    def test_a_source_chosen_elsewhere_closes_the_picker(self, picker) -> None:
        """The web UI choosing a camera must not leave a stale picker over the Operator Screen."""
        FakeInput.create_pipeline_result = FakePipeline()

        picker.swap_input("fake", {"fake_source": "47B4B64B"})

        assert picker.source_selection_active is False
        assert picker._pipeline is FakeInput.create_pipeline_result


# ---------------------------------------------------------------------------
# Shared sink lifecycle: prepare, stop, set source, reconnect
# ---------------------------------------------------------------------------


class TestSharedSinkSyncPropertyExceptions:
    def test_create_shared_sink_swallows_set_property_sync_failure(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:

        class _NoSyncElem(FakeElement):
            def set_property(self, key: str, value: Any) -> None:
                if key == "sync":
                    raise RuntimeError("no such property")
                super().set_property(key, value)

        original_make = fake_gst.ElementFactory.make

        def _make(kind: str, name: str) -> FakeElement | None:
            sink = original_make(kind, name)
            if sink is not None and name == "shared_videosink":
                # Replace with the no-sync variant.
                return _NoSyncElem(name)
            return sink

        fake_gst.ElementFactory.make = _make  # type: ignore[assignment]
        r = _make_receiver()
        sink = r._get_shared_sink()
        assert sink is not None
        # Despite set_property("sync") raising, the sink is returned cleanly.

    def test_prepare_sink_returns_none_when_shared_sink_creation_fails(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:
        fake_gst.ElementFactory = FakeElementFactory(available_elements=set())
        r = _make_receiver()
        assert r._prepare_sink() is None

    def test_prepare_sink_swallows_set_property_sync_failure(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:
        r = _make_receiver()
        sink = r._get_shared_sink()
        assert sink is not None

        # First call set sync=False successfully. Now break set_property
        # for the second call's sync write.
        def _boom(key: str, value: Any) -> None:
            if key == "sync":
                raise RuntimeError("no such property")
            FakeElement.set_property(sink, key, value)

        sink.set_property = _boom  # type: ignore[assignment]
        # Must not raise.
        result = r._prepare_sink()
        assert result is sink


class TestStopWidgetCallback:
    def test_stop_invokes_widget_callback_with_none(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:
        widget_history: list[Any] = []
        r = _make_receiver(on_widget_changed=widget_history.append)
        # No pipeline / threads – exercise just the callback branch.
        r.stop()
        assert widget_history == [None]


class TestSetSourceWidgetCallback:
    def test_set_source_invokes_widget_callback_with_new_widget(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:
        widget_history: list[Any] = []
        r = _make_receiver(
            input_config={"fake_source": "old"},
            on_widget_changed=widget_history.append,
        )
        # Pre-stage a sink with a widget property.
        sink = r._get_shared_sink()
        sink.set_property("widget", SimpleNamespace(id="new-widget"))

        # Pre-stage a pipeline so the cleanup branch fires too. Plugin
        # must return a real (fake) pipeline so create_pipeline doesn't
        # blow up trying to call get_by_name on None.
        prev_pipeline = FakePipeline(
            elements={"shared_videosink": sink},
        )
        r._pipeline = prev_pipeline
        FakeInput.create_pipeline_result = FakePipeline(
            elements={"shared_videosink": sink},
        )

        # Make `play()` a no-op so we don't get distracted by side
        # effects.
        r.play = lambda: None  # type: ignore[assignment]

        r.set_source("new-source")

        # The previous pipeline was set to NULL and cleared.
        assert FakeState.NULL in prev_pipeline.state_changes
        # The widget callback fired (with the staged widget).
        assert any(getattr(w, "id", None) == "new-widget" for w in widget_history)


class TestPlaySourceSelectionPlaceholderFailure:
    def test_play_logs_error_when_initial_placeholder_fails(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        caplog,
        monkeypatch,
    ) -> None:
        """Source-selection mode shows a placeholder while discovery runs.
        If that placeholder pipeline itself fails to start, the operator
        gets a log error rather than a silent black screen."""
        import logging as _logging

        from openfollow.video.inputs._base import InputCapabilities

        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                discovery_interval=5.0,
                selection_title="SELECT FAKE",
                hotkey="f",
                force_zero_latency=False,
            ),
        )
        # Empty source → enters the source-selection branch.
        r = _make_receiver(input_config={"fake_source": ""})
        # Force the placeholder pipeline's set_state to FAILURE.
        placeholder = FakePipeline(
            set_state_returns={FakeState.PLAYING: FakeStateChangeReturn.FAILURE},
        )
        r._pipeline_assembler.create_placeholder_pipeline = lambda: placeholder

        with caplog.at_level(_logging.ERROR, logger="openfollow.video.receiver"):
            r.play()

        assert any("initial placeholder pipeline" in rec.message.lower() for rec in caplog.records)


class TestPlayPlaceholderSuccessLog:
    def test_play_logs_placeholder_info_when_state_already_placeholder(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        caplog,
    ) -> None:
        """When `play()` is invoked with a configured source AND the
        state machine is still flagged ``is_placeholder_pipeline=True``
        (left over from an earlier fallback), the success log fires
        the placeholder-info branch instead of the normal "waiting for
        first frame" line."""
        import logging as _logging

        r = _make_receiver(input_config={"fake_source": "rtsp://x"})
        # Pre-stage a pipeline so play() doesn't try to create one.
        r._pipeline = FakePipeline()  # returns SUCCESS by default
        r._state.set_placeholder_pipeline(True)

        with caplog.at_level(_logging.INFO, logger="openfollow.video.receiver"):
            r.play()

        assert any("Placeholder pipeline started" in rec.message for rec in caplog.records)


class TestDoReconnectPlaceholderFallbackPaths:
    def test_reconnect_invokes_widget_callback_after_placeholder_fallback(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        from openfollow.video.inputs._base import (
            InputCapabilities,
            ReconnectPolicy,
        )

        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=False,
                has_source_discovery=False,
                discovery_interval=5.0,
                selection_title="SELECT FAKE",
                hotkey="f",
                force_zero_latency=False,
            ),
        )
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(
                max_attempts=1,
                min_delay=0.01,
                max_delay=0.1,
                backoff_multiplier=2.0,
                connection_timeout=0.0,
                fallback_to_selection=True,
            ),
        )

        widget_history: list[Any] = []
        r = _make_receiver(
            input_config={"fake_source": "rtsp://x"},
            on_widget_changed=widget_history.append,
        )
        # Drive past max_attempts so should_fallback_to_placeholder fires.
        r._state.reconnect_attempt = 5
        # Pre-set the shared sink to expose a widget.
        sink = r._get_shared_sink()
        sink.set_property("widget", SimpleNamespace(id="placeholder-widget"))

        # Stage a previous pipeline (covers cleanup branch 705-706).
        r._pipeline = FakePipeline()
        # Stage placeholder factory.
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()

        r._do_reconnect()

        # Widget callback fired with the placeholder's widget.
        assert any(getattr(w, "id", None) == "placeholder-widget" for w in widget_history)

    def test_reconnect_logs_error_when_placeholder_set_state_fails(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
        caplog,
    ) -> None:
        """If the placeholder pipeline itself can't enter PLAYING after
        fallback, log an error so the operator sees why no overlay
        appeared."""
        import logging as _logging

        from openfollow.video.inputs._base import (
            InputCapabilities,
            ReconnectPolicy,
        )

        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(
                max_attempts=1,
                min_delay=0.01,
                max_delay=0.1,
                backoff_multiplier=2.0,
                connection_timeout=0.0,
                fallback_to_selection=True,
            ),
        )
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=False,
                has_source_discovery=False,
                discovery_interval=5.0,
                selection_title="SELECT FAKE",
                hotkey="f",
                force_zero_latency=False,
            ),
        )

        r = _make_receiver(input_config={"fake_source": "rtsp://x"})
        r._state.reconnect_attempt = 5
        # Placeholder fails to enter PLAYING.
        failing_pipeline = FakePipeline(
            set_state_returns={FakeState.PLAYING: FakeStateChangeReturn.FAILURE},
        )
        r._pipeline_assembler.create_placeholder_pipeline = lambda: failing_pipeline

        with caplog.at_level(_logging.ERROR, logger="openfollow.video.receiver"):
            r._do_reconnect()
        assert any("Failed to start placeholder pipeline" in rec.message for rec in caplog.records)

    def test_reconnect_invokes_widget_callback_in_normal_reconnect_path(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:
        """Normal reconnect path (not the placeholder fallback): create
        a fresh pipeline and surface its widget through the callback."""
        widget_history: list[Any] = []
        r = _make_receiver(
            input_config={"fake_source": "rtsp://x"},
            on_widget_changed=widget_history.append,
        )
        sink = r._get_shared_sink()
        sink.set_property("widget", SimpleNamespace(id="reconnect-widget"))

        # Default reconnect attempt is 0 – no fallback.
        FakeInput.create_pipeline_result = FakePipeline()
        r.play = lambda: None  # type: ignore[assignment]

        r._do_reconnect()

        assert any(getattr(w, "id", None) == "reconnect-widget" for w in widget_history)


# --------------------------------------------------------------------------- #
# Gap-closing tests for the few branches and lines still missing coverage in
# ``openfollow/video/receiver.py``.  Each test targets a specific source-line
# range called out by ``coverage report -m``; the fixtures and fakes are the
# same ones the rest of this file uses.
# --------------------------------------------------------------------------- #


class TestVideoFlowTransitionBranches:
    """Resolution (CAPS) and connection (frame flow) are independent signals."""

    def test_repeat_caps_same_dims_skips_resolution_log(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        caplog,
    ) -> None:
        import logging as _logging

        r = _make_receiver(input_config={"fake_source": "cam-1"})
        info, _ = self._caps(800, 600)
        r._on_pad_event(object(), info)  # primes resolution

        with caplog.at_level(_logging.INFO, logger="openfollow.video.receiver"):
            r._on_pad_event(object(), self._caps(800, 600)[0])

        assert not any("Video resolution" in rec.message for rec in caplog.records)

    def test_second_frame_after_connected_skips_connect_log(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        caplog,
    ) -> None:
        import logging as _logging

        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._on_sink_buffer(object(), object())  # first frame → connected

        with caplog.at_level(_logging.INFO, logger="openfollow.video.receiver"):
            r._on_sink_buffer(object(), object())

        assert not any("marking as connected" in rec.message for rec in caplog.records)

    @staticmethod
    def _caps(width: int, height: int):
        structure = SimpleNamespace(
            get_value=lambda key: {"width": width, "height": height}.get(key),
            get_fraction=lambda key: (True, 30, 1) if key == "framerate" else (False, 0, 0),
        )
        caps = SimpleNamespace(get_structure=lambda _i: structure, to_string=lambda: _caps_string(width, height))
        event = SimpleNamespace(type=FakeEventType.CAPS, parse_caps=lambda: caps)
        return SimpleNamespace(get_event=lambda: event), event


class TestStopDiscoveryThreadCleanup:
    """``stop()`` must join the background discovery thread when one is
    running.  Without this test the join + clear branch
    (``if self._discovery_thread is not None``) never fires."""

    def test_stop_joins_and_clears_discovery_thread(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        joined: list[float | None] = []

        class FakeDiscoveryThread:
            def join(self, timeout: float | None = None) -> None:
                joined.append(timeout)

        r = _make_receiver()
        r._discovery_thread = FakeDiscoveryThread()  # type: ignore[assignment]

        # Replace threading.Thread (used to call set_state(NULL)) with a
        # synchronous stand-in so the test stays hermetic.
        class SyncThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                self._target()

            def join(self, timeout: float = 0.0) -> None:
                return None

            def is_alive(self) -> bool:
                return False  # runs synchronously in start(), so always done

        monkeypatch.setattr(threading, "Thread", SyncThread)

        r.stop()

        # The discovery thread was joined exactly once with the receiver's
        # timeout, and the slot was cleared.
        assert joined == [3.0]
        assert r._discovery_thread is None


class TestStopWithoutWidgetCallback:
    """When the receiver was constructed without an ``on_widget_changed``
    callback, the corresponding ``stop()`` branch must skip silently
    rather than calling ``None``.  Targets branch 284→286."""

    def test_stop_with_no_widget_callback_does_not_raise(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:
        r = _make_receiver()  # default: on_widget_changed=None
        r.stop()  # no AttributeError, no TypeError


class TestCreatePipelineMissingPad:
    """``create_pipeline`` adds a pad probe to the sink iff the static
    ``sink`` pad exists.  When it doesn't, the function must skip the
    probe wire-up cleanly – branch 339→exit."""

    def test_no_static_pad_skips_probe_wireup(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:
        class _NoPadSink(FakeElement):
            def get_static_pad(self, _name: str):  # type: ignore[override]
                return None

        sink = _NoPadSink(name="videosink")
        FakeInput.create_pipeline_result = FakePipeline(
            elements={"videosink": sink},
        )
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r.create_pipeline()
        # No probe added because get_static_pad returned None.
        assert sink._static_pads == {}


class TestPlayNoSourceSelectionConnectionTimeoutDisabled:
    """``connection_timeout=0`` in the reconnect policy must skip the
    ``_start_connection_timeout`` arm in ``play()`` – branch 401→403."""

    def test_play_with_zero_connection_timeout_skips_timer_setup(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        from openfollow.video.inputs._base import ReconnectPolicy

        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(
                max_attempts=2,
                min_delay=0.01,
                max_delay=0.1,
                backoff_multiplier=2.0,
                connection_timeout=0.0,
                fallback_to_selection=False,
            ),
        )
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        FakeInput.create_pipeline_result = FakePipeline()
        r.play()
        # No GLib timer was scheduled because the policy's timeout is 0.
        assert not fake_glib.timers


class TestPlaySourceSelectionInvokesWidgetCallback:
    """Source-selection mode with no source configured must surface the
    placeholder's widget through ``on_widget_changed``.  Targets line
    421 (the call) and branch 437→439 indirectly by ensuring the
    no-source path returns before set_state."""

    def test_source_selection_no_source_invokes_widget_callback(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                discovery_interval=0.5,
                selection_title="SELECT FAKE",
                hotkey="n",
                force_zero_latency=False,
            ),
        )
        widgets: list[Any] = []
        r = _make_receiver(
            input_config={"fake_source": ""},
            on_widget_changed=widgets.append,
        )
        sink = r._get_shared_sink()
        sink.set_property("widget", SimpleNamespace(id="selection-widget"))
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()

        r.play()

        assert any(getattr(w, "id", None) == "selection-widget" for w in widgets)


class TestPlaySourceSelectionPlaceholderReturnsNone:
    """When the placeholder factory returns ``None`` in source-selection
    mode, ``play()`` must skip the ``set_state(PLAYING)`` call without
    crashing – branch 423→430."""

    def test_placeholder_none_in_selection_mode_skips_set_state(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                discovery_interval=0.5,
                selection_title="SELECT FAKE",
                hotkey="n",
                force_zero_latency=False,
            ),
        )
        r = _make_receiver(input_config={"fake_source": ""})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: None

        r.play()  # must not raise

        assert r._pipeline is None
        # Discovery still gets scheduled even when the placeholder is missing.
        assert fake_glib.timers


class TestPlaySourceSelectionConfiguredPlaceholderInfoLog:
    """When a source IS configured but the receiver is still flagged as
    placeholder (e.g. left over from a prior fallback), the success
    branch must log the placeholder-info line."""

    def test_placeholder_info_log_for_configured_source_in_selection_mode(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        caplog,
        monkeypatch,
    ) -> None:
        import logging as _logging

        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                discovery_interval=0.5,
                selection_title="SELECT FAKE",
                hotkey="n",
                force_zero_latency=False,
            ),
        )
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = FakePipeline()
        r._state.set_placeholder_pipeline(True)

        with caplog.at_level(_logging.INFO, logger="openfollow.video.receiver"):
            r.play()

        assert any("Placeholder pipeline started after source startup failure" in rec.message for rec in caplog.records)


class TestPlaySourceSelectionConfiguredZeroTimeout:
    """The configured-source success branch in source-selection mode must
    skip ``_start_connection_timeout`` when the policy's timeout is 0
    – branch 450→452."""

    def test_zero_timeout_skips_connection_timer(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        from openfollow.video.inputs._base import (
            InputCapabilities,
            ReconnectPolicy,
        )

        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                discovery_interval=0.5,
                selection_title="SELECT FAKE",
                hotkey="n",
                force_zero_latency=False,
            ),
        )
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(
                max_attempts=2,
                min_delay=0.01,
                max_delay=0.1,
                backoff_multiplier=2.0,
                connection_timeout=0.0,
                fallback_to_selection=False,
            ),
        )
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        FakeInput.create_pipeline_result = FakePipeline()
        r.play()
        # Pipeline started, but no GLib timer – timeout was zero.
        assert not fake_glib.timers


class TestSetSourceWithoutConfigFields:
    """Plugins without config fields skip the primary-field assignment in
    ``set_source`` – branch 458→462."""

    def test_set_source_with_empty_config_fields_skips_primary_field_assignment(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        # Plugin reports zero config fields.
        monkeypatch.setattr(FakeInput, "_config_fields", [])
        r = _make_receiver(input_config={"fake_source": "old"})
        # Stage a non-None pipeline so set_source's connect path doesn't
        # accidentally exercise the create_pipeline failure arm – keeps
        # this test focused on the empty-config-fields branch.
        FakeInput.create_pipeline_result = FakePipeline()
        r.set_source("new-cam")
        # The primary field key was NOT touched (still the original value).
        assert r._input_config["fake_source"] == "old"


class TestExitSourceSelectionCancelled:
    """The else-branch of ``exit_source_selection`` fires when the
    receiver was not previously connected AND no source is configured.
    The user-visible side effect is the disconnected status text
    "Source selection cancelled"."""

    def test_exit_with_no_prior_connection_and_no_source_marks_cancelled(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                discovery_interval=0.5,
                selection_title="SELECT FAKE",
                hotkey="n",
                force_zero_latency=False,
            ),
        )
        r = _make_receiver(input_config={"fake_source": ""})
        r._state.enter_source_selection()
        r._state.was_connected_before_selection = False

        r.exit_source_selection()

        # Status reason text records the cancellation.
        assert r._status_marker.error_message == "Source selection cancelled"


class TestBuildOverlayTailDelegation:
    """``_build_overlay_tail`` is a thin pass-through to the assembler.
    A direct test pins the contract."""

    def test_build_overlay_tail_delegates_to_pipeline_assembler(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:
        r = _make_receiver(input_config={"flip": "rotate-180"})
        calls: list[tuple[Any, Any, Any, Any]] = []

        def _record(pipeline, convert, sink, flip=None):  # noqa: ANN001
            calls.append((pipeline, convert, sink, flip))

        r._pipeline_assembler.build_overlay_tail = _record  # type: ignore[assignment]

        sentinel_pipeline = object()
        sentinel_convert = object()
        sentinel_sink = object()
        r._build_overlay_tail(sentinel_pipeline, sentinel_convert, sentinel_sink)

        assert calls == [(sentinel_pipeline, sentinel_convert, sentinel_sink, "rotate-180")]


class TestPadEventCapsAndStructureNoneBranches:
    """``_on_pad_event`` has two defensive nil-checks past the CAPS gate.
    Targets branches 616→629 (caps is None) and 618→629 (structure is
    None)."""

    def test_caps_event_with_parse_caps_returning_none_is_noop(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        event = SimpleNamespace(type=FakeEventType.CAPS, parse_caps=lambda: None)
        info = SimpleNamespace(get_event=lambda: event)
        result = r._on_pad_event(object(), info)
        assert result == FakePadProbeReturn.OK
        assert r.resolution == (0, 0)

    def test_caps_event_with_get_structure_returning_none_is_noop(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        caps = SimpleNamespace(get_structure=lambda _i: None)
        event = SimpleNamespace(type=FakeEventType.CAPS, parse_caps=lambda: caps)
        info = SimpleNamespace(get_event=lambda: event)
        result = r._on_pad_event(object(), info)
        assert result == FakePadProbeReturn.OK
        assert r.resolution == (0, 0)


class TestDoReconnectFallbackVariants:
    """Two remaining ``_do_reconnect`` fallback branches:

    * 725→728: plugin reports no config fields, so the primary-field
      clear arm is skipped.
    * 746→755: the placeholder factory returns ``None`` so the
      ``set_state(PLAYING)`` block is skipped entirely.
    """

    def test_fallback_with_no_config_fields_skips_primary_field_clear(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        from openfollow.video.inputs._base import (
            InputCapabilities,
            ReconnectPolicy,
        )

        monkeypatch.setattr(FakeInput, "_config_fields", [])
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                discovery_interval=0.5,
                selection_title="SELECT FAKE",
                hotkey="n",
                force_zero_latency=False,
            ),
        )
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(
                max_attempts=1,
                min_delay=0.01,
                max_delay=0.1,
                backoff_multiplier=2.0,
                connection_timeout=0.0,
                fallback_to_selection=True,
            ),
        )
        r = _make_receiver(input_config={"fake_source": "stale"})
        r._state.reconnect_attempt = 5  # force fallback
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()

        r._do_reconnect()
        # No config fields → the primary key on the dict is left alone.
        assert r._input_config["fake_source"] == "stale"
        # Source-selection is re-activated (selection-capable plugin).
        assert r.source_selection_active is True

    def test_fallback_with_placeholder_returning_none_skips_set_state(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        from openfollow.video.inputs._base import (
            InputCapabilities,
            ReconnectPolicy,
        )

        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                discovery_interval=0.5,
                selection_title="SELECT FAKE",
                hotkey="n",
                force_zero_latency=False,
            ),
        )
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(
                max_attempts=1,
                min_delay=0.01,
                max_delay=0.1,
                backoff_multiplier=2.0,
                connection_timeout=0.0,
                fallback_to_selection=True,
            ),
        )
        r = _make_receiver(input_config={"fake_source": "ndi-cam"})
        r._state.reconnect_attempt = 5
        r._pipeline_assembler.create_placeholder_pipeline = lambda: None

        r._do_reconnect()  # must not raise
        assert r._pipeline is None


class TestPlayPipelineNoneBranches:
    """``play()`` has three ``if self._pipeline is not None:`` guards on
    the no-selection paths.  When the placeholder factory and / or
    ``create_pipeline`` fail to actually produce a pipeline, those guards
    must skip the ``set_state(PLAYING)`` block – branches 373→375,
    378→408, 439→exit.

    Coverage report shows these as ``→exit`` arms because each block
    ends with a control-flow ``return`` rather than falling through.
    """

    def test_no_source_no_selection_with_placeholder_returning_none(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
    ) -> None:
        """Branch 373→375: ``_pipeline is None`` in the no-source arm of
        ``play()`` after the placeholder factory returned None."""
        r = _make_receiver()  # no fake_source configured
        r._pipeline_assembler.create_placeholder_pipeline = lambda: None

        r.play()  # must not raise

        assert r._pipeline is None

    def test_configured_source_no_selection_with_create_pipeline_returning_none(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        """Branch 378→408: ``_pipeline is None`` in the configured-source
        arm of ``play()`` when ``create_pipeline`` reports the input
        unavailable AND the placeholder factory also returns None."""
        monkeypatch.setattr(FakeInput, "_available", (False, "no backend"))
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: None

        r.play()

        assert r._pipeline is None

    def test_source_selection_configured_with_create_pipeline_returning_none(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        """Branch 439→exit: source-selection mode with a configured source
        but ``create_pipeline`` fails to produce one (input unavailable
        AND placeholder factory returns None)."""
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(
                has_source_selection=True,
                has_source_discovery=True,
                discovery_interval=0.5,
                selection_title="SELECT FAKE",
                hotkey="n",
                force_zero_latency=False,
            ),
        )
        monkeypatch.setattr(FakeInput, "_available", (False, "no backend"))
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: None

        r.play()

        assert r._pipeline is None


# --------------------------------------------------------------------------- #
# swap_input: live video pipeline rebuild
# --------------------------------------------------------------------------- #


class _SyncSwapThread:
    """Synchronous stand-in for ``threading.Thread`` so the NULL
    transition during ``swap_input`` runs inline instead of in a real
    daemon thread. Mirrors the ``SyncThread`` pattern from the
    ``stop()`` tests."""

    def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
        self._target = target

    def start(self) -> None:
        self._target()

    def join(self, timeout: float = 0.0) -> None:
        return None

    def is_alive(self) -> bool:
        # The synchronous ``start`` already ran the target inline, so
        # by the time ``swap_input`` checks ``is_alive`` after
        # ``join``, the "thread" has finished – this happy-path stub
        # always reports False. Tests that exercise the timeout path
        # use ``StuckThread`` instead.
        return False


class TestSwapInput:
    def test_unknown_source_type_raises_before_touching_state(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        original_pipeline = FakePipeline()
        r._pipeline = original_pipeline
        original_input = r._input

        with pytest.raises(ValueError, match="Unknown video input type"):
            r.swap_input("does-not-exist", {})

        # Receiver state untouched: same pipeline, same plugin instance.
        assert r._pipeline is original_pipeline
        assert r._input is original_input
        assert original_pipeline.state_changes == []  # no NULL transition

    def test_swap_to_different_plugin_replaces_input_and_rebuilds(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        """A cross-plugin swap (fake → fake_alt) tears down the old
        pipeline (NULL transition), cleans up the old plugin's
        resources, swaps ``_input`` / ``_input_caps`` /
        ``_reconnect_policy`` / ``_source_type`` / ``_input_config``
        in place, and calls ``create_pipeline`` on the new plugin
        via ``play()``. The shared sink survives – no
        ``on_widget_changed(None)`` notification, since the canvas
        keeps the same widget across the swap."""
        widget_history: list[Any] = []
        r = _make_receiver(
            input_config={"fake_source": "cam-1"},
            on_widget_changed=widget_history.append,
        )
        old_pipeline = FakePipeline(
            set_state_returns={
                FakeState.PLAYING: FakeStateChangeReturn.SUCCESS,
            }
        )
        r._pipeline = old_pipeline
        old_input = r._input
        # Provide a pipeline result for the NEW plugin so create_pipeline
        # returns a real (fake) pipeline rather than None.
        new_pipeline = FakePipeline()
        FakeInputAlt.create_pipeline_result = new_pipeline

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_input("fake_alt", {"alt_url": "test://x"})

        # Old plugin cleaned up exactly once.
        assert old_input.cleanup_calls == 1  # type: ignore[attr-defined]
        # Pipeline transitioned to NULL during the swap.
        assert FakeState.NULL in old_pipeline.state_changes
        # New plugin instance now installed (different class).
        assert isinstance(r._input, FakeInputAlt)
        assert r._source_type == "fake_alt"
        assert r._input_config == {"alt_url": "test://x"}
        assert r._input_caps is FakeInputAlt._capabilities
        # Equality, not identity: ``reconnect_policy()`` returns a fresh copy
        # (as real inputs do) which the receiver may mutate for overrides.
        assert r._reconnect_policy == FakeInputAlt._reconnect_policy
        # New pipeline built (create_pipeline_call_count incremented
        # via the new plugin).
        assert FakeInputAlt.create_pipeline_call_count >= 1
        # Widget callback NOT called with None – the canvas keeps the
        # shared sink's widget across the swap.
        assert None not in widget_history

    def test_swap_resets_discovery_and_placeholder_state(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        """Per-plugin state (discovered sources, selected source index,
        placeholder-pipeline flag) doesn't carry across a swap – it's
        meaningless for a different source. The new ``play()`` call
        re-establishes whatever state the new plugin needs."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._discovered_sources = ["a", "b", "c"]
        r._selected_source_index = 2
        r._state.set_placeholder_pipeline(True)
        FakeInputAlt.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_input("fake_alt", {"alt_url": "x"})

        assert r._discovered_sources == []
        assert r._selected_source_index == 0
        assert r._state.is_placeholder_pipeline is False

    def test_swap_to_same_plugin_with_new_config_rebuilds(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        """A same-plugin swap (e.g. RTSP url change) still tears down
        and rebuilds: ``_input`` is replaced with a fresh instance of
        the same class (so the old instance's per-instance state
        doesn't bleed in), and ``_input_config`` updates to the new
        dict."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        old_pipeline = FakePipeline()
        r._pipeline = old_pipeline
        old_input = r._input
        FakeInput.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_input("fake", {"fake_source": "cam-2"})

        assert r._source_type == "fake"
        assert r._input_config == {"fake_source": "cam-2"}
        # Fresh plugin instance – old one cleaned up.
        assert r._input is not old_input
        assert old_input.cleanup_calls == 1  # type: ignore[attr-defined]
        assert FakeState.NULL in old_pipeline.state_changes

    def test_swap_clears_snapshot_and_preview_caches(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        # A swap must drop any cached frame from the old source so a snapshot
        # during the new source's connect window isn't the stale old frame.
        from openfollow.video.preview import PreviewProvider, SnapshotProvider

        r = _make_receiver(input_config={"fake_source": "cam-1"})
        snap = SnapshotProvider()
        prev = PreviewProvider()
        snap._jpeg_bytes = b"old-stage-frame"
        prev._jpeg_bytes = b"old-stage-frame"
        r._snapshot_provider = snap
        r._preview_provider = prev
        FakeInput.create_pipeline_result = FakePipeline()
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_input("fake", {"fake_source": "cam-2"})

        assert snap._jpeg_bytes is None
        assert prev._jpeg_bytes is None

    def test_the_snapshot_is_told_each_pipelines_orientation(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        from openfollow.video.preview import SnapshotProvider

        monkeypatch.setattr(FakeInput, "orientation_field_name", classmethod(lambda cls: "fake_orientation"))
        snap = SnapshotProvider()
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake",
            input_config={"fake_source": "cam-1", "fake_orientation": "rotate_180"},
            reconnect_delay=0.2,
            snapshot_provider=snap,
        )
        assert snap.get_oriented_snapshot() == (None, "rotate_180")
        FakeInput.create_pipeline_result = FakePipeline()
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_input("fake", {"fake_source": "cam-1", "fake_orientation": "mirror_vertical"})

        assert snap.get_oriented_snapshot() == (None, "mirror_vertical")

    def test_swap_tolerates_old_pipeline_with_no_bus(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        old_pipeline = FakePipeline()
        # Pipeline returns no bus – exercises the
        # ``if old_bus is not None: …`` if-False branch.
        old_pipeline._bus = None  # type: ignore[assignment]
        r._pipeline = old_pipeline
        FakeInput.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        # Must not raise – the bus-cleanup block is gracefully
        # skipped when no bus exists.
        r.swap_input("fake", {"fake_source": "cam-2"})

        assert r._pipeline is not old_pipeline
        assert FakeState.NULL in old_pipeline.state_changes

    def test_swap_cancels_in_flight_timers_and_discovery(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connection_timeout_id = 100
        r._state.reconnect_source_id = 200
        r._discovery_source_id = 300
        FakeInputAlt.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_input("fake_alt", {"alt_url": "x"})

        assert 100 in fake_glib.removed
        assert 200 in fake_glib.removed
        assert 300 in fake_glib.removed

    def test_swap_joins_old_discovery_thread(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        joined: list[float | None] = []

        class FakeDiscoveryThread:
            def join(self, timeout: float | None = None) -> None:
                joined.append(timeout)

            def is_alive(self) -> bool:
                # Happy-path stub: ``join`` "returned in time", thread
                # is no longer alive. Tests for the
                # discovery-stuck path use ``StuckDiscoveryThread``.
                return False

        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._discovery_thread = FakeDiscoveryThread()  # type: ignore[assignment]
        FakeInputAlt.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_input("fake_alt", {"alt_url": "x"})

        assert joined == [3.0]
        assert r._discovery_thread is None

    def test_swap_raises_pipeline_stuck_error_when_old_pipeline_does_not_reach_null(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        from openfollow.video.receiver import PipelineStuckError

        r = _make_receiver(input_config={"fake_source": "cam-1"})
        old_pipeline = FakePipeline()
        r._pipeline = old_pipeline

        # Thread fake whose ``join`` returns without doing anything
        # (the target never ran) and whose ``is_alive()`` reports
        # True – simulates the GstStopPipeline daemon thread still
        # working when the timeout expires.
        class StuckThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                pass  # Simulate a hang.

            def join(self, timeout: float = 0.0) -> None:
                return None

            def is_alive(self) -> bool:
                return True

        monkeypatch.setattr(threading, "Thread", StuckThread)

        old_input = r._input
        with pytest.raises(PipelineStuckError, match="did not reach NULL"):
            r.swap_input("fake_alt", {"alt_url": "x"})

        # ``_input.cleanup()`` lives AFTER the timeout check, so the
        # old plugin reference is still in place when the raise
        # fires (no count mismatch if a rollback later cleans up).
        assert old_input.cleanup_calls == 0  # type: ignore[attr-defined]
        assert r._input is old_input
        # _pipeline is NOT cleared on raise path; stays pointing at old pipeline.
        assert r._pipeline is old_pipeline
        # Status marker carries disconnect reason.
        assert "did not reach NULL" in r._status_marker.error_message
        # ``PipelineStuckError`` IS an ``OSError`` so existing
        # ``except OSError`` callers (e.g. the dispatcher's generic
        # catch) still match.
        assert issubclass(PipelineStuckError, OSError)

    def test_swap_raises_when_get_state_times_out_in_async(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        """Detect stuck pipeline when get_state returns SUCCESS without reaching NULL."""
        from openfollow.video.receiver import PipelineStuckError

        class AsyncPipeline(FakePipeline):
            """``set_state(NULL)`` "returns" ``ASYNC`` and
            ``get_state(2 s)`` reports the timeout – current state
            is still ``PLAYING``, pending is ``NULL``. Mirrors
            real GStreamer behaviour for a pipeline whose
            streaming thread is blocked on I/O."""

            def get_state(self, timeout_ns: int = 0) -> tuple[str, str, str]:
                return (
                    FakeStateChangeReturn.ASYNC,
                    FakeState.PLAYING,
                    FakeState.NULL,
                )

        r = _make_receiver(input_config={"fake_source": "cam-1"})
        old_pipeline = AsyncPipeline()
        r._pipeline = old_pipeline

        # Run swap inline to simulate thread finishing before pipeline reaches NULL.
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        with pytest.raises(PipelineStuckError, match="did not reach NULL"):
            r.swap_input("fake_alt", {"alt_url": "x"})

        # Same recovery contract as the set_state-hung path: leave
        # the pipeline reference attached so a retry re-enters
        # the guard.
        assert r._pipeline is old_pipeline
        assert "did not reach NULL" in r._status_marker.error_message

    def test_swap_raises_when_get_state_returns_non_null_state(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        """Defensive companion to the ASYNC-timeout test: even if
        ``get_state`` reports ``SUCCESS``, the current state could
        still be non-NULL (e.g., a faulty plugin transitioned to
        the wrong state). Treat that as stuck too – the contract is
        ``current_state == NULL`` after the helper returns."""
        from openfollow.video.receiver import PipelineStuckError

        class WrongStatePipeline(FakePipeline):
            def get_state(self, timeout_ns: int = 0) -> tuple[str, str, str]:
                return (
                    FakeStateChangeReturn.SUCCESS,
                    FakeState.PAUSED,
                    FakeState.PAUSED,
                )

        r = _make_receiver(input_config={"fake_source": "cam-1"})
        old_pipeline = WrongStatePipeline()
        r._pipeline = old_pipeline

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        with pytest.raises(PipelineStuckError, match="did not reach NULL"):
            r.swap_input("fake_alt", {"alt_url": "x"})
        assert r._pipeline is old_pipeline

    def test_swap_raises_when_set_state_raises_before_confirm(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        from openfollow.video.receiver import PipelineStuckError

        class RaisingPipeline(FakePipeline):
            def __init__(self) -> None:
                super().__init__()
                self.raise_on_null = True

        # Real daemon threads swallow uncaught target exceptions
        # (sys.excepthook prints to stderr, then the thread exits).
        # ``_SyncSwapThread`` would propagate the exception
        # synchronously instead, masking the empty-confirmed
        # branch we're trying to test. This fake mirrors the
        # production behaviour: exceptions are swallowed and the
        # thread reports ``is_alive=False`` afterwards.
        class SwallowExceptionsThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                try:
                    self._target()
                except Exception:
                    pass

            def join(self, timeout: float = 0.0) -> None:
                return None

            def is_alive(self) -> bool:
                return False

        r = _make_receiver(input_config={"fake_source": "cam-1"})
        old_pipeline = RaisingPipeline()
        r._pipeline = old_pipeline

        monkeypatch.setattr(threading, "Thread", SwallowExceptionsThread)

        with pytest.raises(PipelineStuckError, match="did not reach NULL"):
            r.swap_input("fake_alt", {"alt_url": "x"})
        assert r._pipeline is old_pipeline

    def test_swap_retry_after_stuck_pipeline_re_enters_null_transition(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        from openfollow.video.receiver import PipelineStuckError

        r = _make_receiver(input_config={"fake_source": "cam-1"})
        old_pipeline = FakePipeline()
        r._pipeline = old_pipeline

        class StuckThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                pass

            def join(self, timeout: float = 0.0) -> None:
                return None

            def is_alive(self) -> bool:
                return True

        monkeypatch.setattr(threading, "Thread", StuckThread)

        # First retry: raises.
        with pytest.raises(PipelineStuckError):
            r.swap_input("fake_alt", {"alt_url": "x"})
        assert r._pipeline is old_pipeline

        # Second retry – pipeline still stuck, so the NULL guard
        # re-fires. Without keeping ``_pipeline`` set, the retry
        # would skip the guard and proceed to re-parent the shared
        # sink while the old pipeline is still alive.
        with pytest.raises(PipelineStuckError):
            r.swap_input("fake_alt", {"alt_url": "x"})
        assert r._pipeline is old_pipeline

    def test_swap_raises_when_discovery_thread_does_not_stop(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        """Unstopped discovery thread conflicts with plugin swap; raise PipelineStuckError."""
        from openfollow.video.receiver import PipelineStuckError

        class StuckDiscoveryThread:
            def join(self, timeout: float | None = None) -> None:
                return None

            def is_alive(self) -> bool:
                return True

        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._discovery_thread = StuckDiscoveryThread()  # type: ignore[assignment]
        FakeInputAlt.create_pipeline_result = FakePipeline()

        with pytest.raises(PipelineStuckError, match="discovery thread"):
            r.swap_input("fake_alt", {"alt_url": "x"})

        # Discovery thread reference NOT cleared – keeps the runtime's
        # awareness of the stuck thread (reset would imply we were
        # confident it had finished).
        assert r._discovery_thread is not None
        # Status marker surfaces swap failure.
        assert "discovery thread" in r._status_marker.error_message

    def test_swap_resets_reconnect_backoff(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        """Plugin swap resets reconnect backoff for the new source."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        # Simulate a few prior reconnect attempts on the old plugin.
        r._state.reconnect_attempt = 5
        r._state.current_reconnect_delay = 8.0
        FakeInputAlt.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_input("fake_alt", {"alt_url": "x"})

        assert r._state.reconnect_attempt == 0
        # Back to the policy's base delay (not the inflated value).
        assert r._state.current_reconnect_delay < 8.0

    def test_swap_to_unconfigured_source_sets_disconnected_with_label(
        self,
        fake_gst,
        fake_glib,
        fake_input_pair,
        monkeypatch,
    ) -> None:
        """When the new plugin has no configured source (empty primary
        field), ``swap_input`` sets the status marker to the
        human-readable ``"No <DisplayName> source configured"`` BEFORE
        handing off to ``play()``. Covers the ``not source_label``
        branch in the swap path. ``play()`` itself then takes the
        placeholder-pipeline route, which we stub out here so the
        test stays hermetic against the real ``Gst.Pipeline`` import.
        """
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        # Stub the placeholder-pipeline factory so ``play()`` doesn't
        # reach into the real ``Gst.Pipeline.new`` (FakeGst doesn't
        # model it).
        placeholder = FakePipeline(
            set_state_returns={
                FakeState.PLAYING: FakeStateChangeReturn.SUCCESS,
            }
        )
        r._pipeline_assembler.create_placeholder_pipeline = lambda: placeholder

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        # Empty alt_url → unconfigured.
        r.swap_input("fake_alt", {"alt_url": ""})

        # New plugin in place; status marker reports the
        # display-name-bearing disconnect message.
        assert r._source_type == "fake_alt"
        assert r._input_config == {"alt_url": ""}
        assert "FakeAlt" in r._status_marker.error_message


class TestReleaseSource:
    """Stopping the pipeline so its device can be removed, then building it again."""

    def _armed(self, fake_glib) -> Any:  # noqa: ANN001
        """A receiver streaming, with every timer that could rebuild or poke its pipeline pending."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = FakePipeline()
        r._state.set_resolution(1920, 1080)
        r._state.connection_timeout_id = fake_glib.timeout_add(1000, lambda: False)
        r._state.reconnect_source_id = fake_glib.timeout_add(1000, lambda: False)
        r._heal_source_id = fake_glib.timeout_add(1000, lambda: False)
        r._watchdog_source_id = fake_glib.timeout_add(1000, lambda: False)
        r._discovery_source_id = fake_glib.timeout_add(1000, lambda: False)
        return r

    def test_the_pipeline_reaches_null_and_nothing_restarts_it(
        self, fake_gst, fake_glib, fake_input_pair, monkeypatch
    ) -> None:
        r = self._armed(fake_glib)
        pipeline = r._pipeline
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.release_source()

        assert FakeState.NULL in pipeline.state_changes
        assert r._pipeline is None
        # A timer left pending would start the source again while its device is going away.
        assert fake_glib.timers == {}
        assert r.resolution == (0, 0)
        assert r.connected is False

    def test_swap_input_builds_it_again(self, fake_gst, fake_glib, fake_input_pair, monkeypatch) -> None:
        r = self._armed(fake_glib)
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)
        new_pipeline = FakePipeline()
        FakeInput.create_pipeline_result = new_pipeline

        r.release_source()
        r.swap_input("fake", {"fake_source": "cam-1"})

        assert r._pipeline is new_pipeline

    def test_a_pipeline_that_does_not_stop_raises(self, fake_gst, fake_glib, fake_input_pair, monkeypatch) -> None:
        from openfollow.video.receiver import PipelineStuckError

        class StuckThread(_SyncSwapThread):
            def start(self) -> None:
                pass

            def is_alive(self) -> bool:
                return True

        r = self._armed(fake_glib)
        pipeline = r._pipeline
        monkeypatch.setattr(threading, "Thread", StuckThread)

        with pytest.raises(PipelineStuckError, match="release_source: prior pipeline did not reach NULL"):
            r.release_source()
        assert r._pipeline is pipeline  # kept, so the next swap re-enters the guard

    def test_a_running_discovery_finishes_before_the_pipeline_stops(
        self, fake_gst, fake_glib, fake_input_pair, monkeypatch
    ) -> None:
        r = self._armed(fake_glib)
        pipeline = r._pipeline
        joins: list[tuple[float | None, bool]] = []

        class FinishingDiscovery:
            def join(self, timeout: float | None = None) -> None:
                joins.append((timeout, FakeState.NULL in pipeline.state_changes))

            def is_alive(self) -> bool:
                return False

        r._discovery_thread = FinishingDiscovery()  # type: ignore[assignment]
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.release_source()

        # Joined once, before the pipeline was told to stop.
        assert joins == [(3.0, False)]
        assert FakeState.NULL in pipeline.state_changes
        assert r._discovery_thread is None

    def test_a_discovery_that_does_not_stop_raises_and_keeps_the_pipeline(
        self, fake_gst, fake_glib, fake_input_pair, monkeypatch
    ) -> None:
        from openfollow.video.receiver import PipelineStuckError

        class StuckDiscovery:
            def join(self, timeout: float | None = None) -> None:
                return None

            def is_alive(self) -> bool:
                return True

        r = self._armed(fake_glib)
        pipeline = r._pipeline
        r._discovery_thread = StuckDiscovery()  # type: ignore[assignment]

        with pytest.raises(PipelineStuckError, match="release_source: prior discovery thread did not stop"):
            r.release_source()
        assert r._pipeline is pipeline
        assert FakeState.NULL not in pipeline.state_changes
        assert r._discovery_thread is not None


# --------------------------------------------------------------------------- #
# swap_detection_branch – (live detector pipeline rebuild)
# --------------------------------------------------------------------------- #


class _FakeDetector:
    """Minimal stand-in for ``PersonDetector`` exposing the surface
    ``swap_detection_branch`` reaches: ``stop()`` /  ``start()`` /
    ``available`` / ``input_resolution`` / ``set_appsink``."""

    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.input_resolution = (320, 240)
        self.start_calls = 0
        self.stop_calls = 0
        self.set_appsink_calls: list[Any] = []

    def start(self) -> None:
        self.start_calls += 1

    def stop(self, *, wait: bool = True) -> None:
        self.stop_calls += 1
        self.waited = wait

    def set_appsink(self, appsink: Any) -> None:
        self.set_appsink_calls.append(appsink)


class TestSwapDetectionBranch:
    def test_swap_to_new_detector_tears_down_pipeline_and_rebuilds(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        """Happy path: tear down old pipeline (NULL transition), swap
        detector reference on receiver + assembler, rebuild via
        ``play()``, start the new detector. The shared sink survives
        – no ``on_widget_changed(None)`` call."""
        widget_history: list[Any] = []
        old_detector = _FakeDetector()
        new_detector = _FakeDetector()
        r = _make_receiver(
            input_config={"fake_source": "cam-1"},
            on_widget_changed=widget_history.append,
        )
        r._detector = old_detector
        r._pipeline_assembler.set_detector(old_detector)
        old_pipeline = FakePipeline(
            set_state_returns={
                FakeState.PLAYING: FakeStateChangeReturn.SUCCESS,
            }
        )
        r._pipeline = old_pipeline
        FakeInput.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_detection_branch(new_detector)

        # Old pipeline transitioned to NULL.
        assert FakeState.NULL in old_pipeline.state_changes
        # Detector swapped on receiver AND assembler.
        assert r._detector is new_detector
        assert r._pipeline_assembler._detector is new_detector
        # OLD detector stopped; NEW detector started after rebuild.
        assert old_detector.stop_calls == 1
        # Detached by the NULL transition; an inference in flight finishes off the main thread.
        assert old_detector.waited is False
        assert new_detector.start_calls == 1
        # The widget callback was NOT called with None – canvas keeps
        # the shared sink across the swap.
        assert None not in widget_history

    def test_swap_to_none_drops_detection_branch_without_starting(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        """``new_detector=None`` rebuilds without a detection branch.
        The OLD detector is stopped; nothing is started afterwards."""
        old_detector = _FakeDetector()
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._detector = old_detector
        r._pipeline_assembler.set_detector(old_detector)
        r._pipeline = FakePipeline()
        FakeInput.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_detection_branch(None)

        assert r._detector is None
        assert r._pipeline_assembler._detector is None
        assert old_detector.stop_calls == 1

    def test_swap_from_none_starts_new_detector(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        """Off→on transition: receiver has no prior detector. The
        rebuild wires the new detector and starts it."""
        new_detector = _FakeDetector()
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        assert r._detector is None
        r._pipeline = FakePipeline()
        FakeInput.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_detection_branch(new_detector)

        assert r._detector is new_detector
        assert r._pipeline_assembler._detector is new_detector
        assert new_detector.start_calls == 1

    def test_swap_raises_pipeline_stuck_error_when_old_pipeline_does_not_reach_null(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        from openfollow.video.receiver import PipelineStuckError

        old_detector = _FakeDetector()
        new_detector = _FakeDetector()
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._detector = old_detector
        r._pipeline_assembler.set_detector(old_detector)
        old_pipeline = FakePipeline()
        r._pipeline = old_pipeline

        class StuckThread:
            def __init__(self, target, daemon=False, name=""):  # noqa: ANN001
                self._target = target

            def start(self) -> None:
                pass  # Simulate a hang.

            def join(self, timeout: float = 0.0) -> None:
                return None

            def is_alive(self) -> bool:
                return True

        monkeypatch.setattr(threading, "Thread", StuckThread)

        with pytest.raises(PipelineStuckError, match="did not reach NULL"):
            r.swap_detection_branch(new_detector)

        # Detector swap NEVER happened.
        assert r._detector is old_detector
        assert r._pipeline_assembler._detector is old_detector
        # OLD detector NOT stopped – it's still alive on the
        # still-running pipeline.
        assert old_detector.stop_calls == 0
        # NEW detector NOT started.
        assert new_detector.start_calls == 0
        # Pipeline reference NOT cleared so a retry re-enters the
        # NULL transition guard instead of skipping it.
        assert r._pipeline is old_pipeline
        # Status marker carries the disconnected reason for the HUD.
        assert "did not reach NULL" in r._status_marker.error_message

    def test_swap_tolerates_old_pipeline_with_no_bus(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        old_detector = _FakeDetector()
        new_detector = _FakeDetector()
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._detector = old_detector
        r._pipeline_assembler.set_detector(old_detector)
        old_pipeline = FakePipeline()
        old_pipeline._bus = None  # type: ignore[assignment]
        r._pipeline = old_pipeline
        FakeInput.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        # Must not raise – the bus-cleanup block is gracefully
        # skipped when no bus exists.
        r.swap_detection_branch(new_detector)

        assert r._detector is new_detector
        assert FakeState.NULL in old_pipeline.state_changes

    def test_swap_cancels_in_flight_timers(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._detector = _FakeDetector()
        r._pipeline_assembler.set_detector(r._detector)
        r._state.connection_timeout_id = 100
        r._state.reconnect_source_id = 200
        r._heal_source_id = 300
        FakeInput.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_detection_branch(_FakeDetector())

        assert 100 in fake_glib.removed
        assert 200 in fake_glib.removed
        assert 300 in fake_glib.removed  # heal timer cancelled too
        assert r._heal_source_id is None

    def test_swap_with_no_pipeline_skips_null_transition(
        self,
        fake_gst,
        fake_glib,
        fake_input_cls,
        monkeypatch,
    ) -> None:
        """When the receiver has never built a pipeline (``_pipeline
        is None``, e.g. a swap right after construction), the
        NULL-transition block is skipped and the detector swap +
        rebuild happens directly via ``play()``."""
        new_detector = _FakeDetector()
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = None
        FakeInput.create_pipeline_result = FakePipeline()

        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)

        r.swap_detection_branch(new_detector)

        assert r._detector is new_detector
        assert new_detector.start_calls == 1


# --------------------------------------------------------------------------- #
# Background healing (URL-based inputs with no source discovery)
# --------------------------------------------------------------------------- #


class TestHeal:
    """Slow background retry that lets fixed-URL inputs (RTSP/SRT/RTP)
    recover on their own after parking on the no-signal placeholder –
    e.g. when a camera or router finishes rebooting. Discovery-capable
    inputs use ``_schedule_discovery`` instead; the heal loop fills the
    gap for inputs that have neither discovery nor selection."""

    @pytest.fixture
    def heal_policy(self, monkeypatch):
        """A no-selection, no-discovery input with healing enabled."""
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(
                max_attempts=1,
                min_delay=0.1,
                max_delay=1.0,
                backoff_multiplier=2.0,
                connection_timeout=0,
                fallback_to_selection=True,
                heal_interval=5.0,
            ),
        )

    def test_schedule_heal_noop_without_interval(self, fake_gst, fake_glib, fake_input_cls) -> None:
        # FakeInput's default policy leaves heal_interval at 0.0.
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._schedule_heal()
        assert not fake_glib.timers

    def test_schedule_heal_registers_do_heal_callback(self, fake_gst, fake_glib, fake_input_cls, heal_policy) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._schedule_heal()
        assert len(fake_glib.timers) == 1
        delay_ms, cb = next(iter(fake_glib.timers.values()))
        assert delay_ms == 5000
        assert cb.__name__ == "_do_heal"

    def test_cancel_heal_removes_registered_source(self, fake_gst, fake_glib, fake_input_cls, heal_policy) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._schedule_heal()
        heal_id = r._heal_source_id
        assert heal_id is not None
        r._cancel_heal()
        assert heal_id in fake_glib.removed
        assert r._heal_source_id is None

    def test_cancel_heal_noop_without_id(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._cancel_heal()  # no raise, no removal
        assert not fake_glib.removed

    def test_fallback_schedules_heal_for_url_input(self, fake_gst, fake_glib, fake_input_cls, heal_policy) -> None:
        """The whole point: a no-discovery URL input that exhausts its
        reconnect budget parks on the placeholder AND arms a heal timer
        so it keeps probing the URL in the background."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._state.reconnect_attempt = 1  # hit max_attempts

        r._do_reconnect()

        assert r._state.is_placeholder_pipeline is True
        assert r._heal_source_id is not None
        _, cb = fake_glib.timers[r._heal_source_id]
        assert cb.__name__ == "_do_heal"

    def test_fallback_skips_heal_when_no_configured_source(
        self, fake_gst, fake_glib, fake_input_cls, heal_policy
    ) -> None:
        r = _make_receiver()  # no fake_source configured
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._state.reconnect_attempt = 1

        r._do_reconnect()

        assert r._heal_source_id is None

    def test_do_heal_noop_when_already_connected(self, fake_gst, fake_glib, fake_input_cls, heal_policy) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connected = True
        r._state.set_placeholder_pipeline(False)

        result = r._do_heal()

        assert result is False
        # No reconnect attempt kicked off.
        assert FakeInput.create_pipeline_call_count == 0
        assert r._heal_source_id is None

    def test_do_heal_noop_on_real_pipeline_before_connected(
        self, fake_gst, fake_glib, fake_input_cls, heal_policy
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connected = False
        r._state.set_placeholder_pipeline(False)

        result = r._do_heal()

        assert result is False
        assert FakeInput.create_pipeline_call_count == 0  # no reconnect kicked off
        assert r._heal_source_id is None  # not re-armed

    def test_do_heal_reschedules_when_no_configured_source(
        self, fake_gst, fake_glib, fake_input_cls, heal_policy
    ) -> None:
        r = _make_receiver()  # no source yet
        r._state.set_placeholder_pipeline(True)

        result = r._do_heal()

        assert result is False
        # Re-armed for a later attempt rather than giving up.
        assert r._heal_source_id is not None

    def test_do_heal_rebuilds_pipeline_when_source_configured(
        self, fake_gst, fake_glib, fake_input_cls, heal_policy
    ) -> None:
        """A heal tick on a parked, configured input resets the backoff
        and rebuilds the real pipeline via ``_do_reconnect``."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.set_placeholder_pipeline(True)
        r._state.reconnect_attempt = 99  # would otherwise force fallback
        fake_pipeline = FakePipeline()
        FakeInput.create_pipeline_result = fake_pipeline

        result = r._do_heal()

        assert result is False
        # Backoff was reset so _do_reconnect rebuilt instead of re-parking.
        assert r._state.reconnect_attempt == 0
        assert FakeState.PLAYING in fake_pipeline.state_changes


# --------------------------------------------------------------------------- #
# Silent-stall watchdog (established stream stops delivering frames silently)
# --------------------------------------------------------------------------- #


class TestStallWatchdog:
    """Established URL feeds (RTSP/SRT/RTP) can lose the network mid-stream
    with no bus ERROR or EOS – the picture freezes, the HUD stays green, and
    the error-driven reconnect never fires. The watchdog detects the absence
    of decoded frames and forces a reconnect so the feed self-heals and the
    HUD turns red."""

    @pytest.fixture
    def stall_policy(self, monkeypatch):
        """A no-selection, no-discovery input with the stall watchdog on."""
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(
                max_attempts=2,
                min_delay=0.1,
                max_delay=1.0,
                backoff_multiplier=2.0,
                connection_timeout=4.0,
                fallback_to_selection=True,
                stall_timeout=3.0,
            ),
        )

    def test_on_sink_buffer_stamps_last_frame_clock(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        assert r._last_frame_monotonic == 0.0
        before = time.monotonic()
        result = r._on_sink_buffer(object(), object())
        assert result == FakePadProbeReturn.OK
        assert r._last_frame_monotonic >= before

    def test_start_watchdog_noop_without_stall_timeout(self, fake_gst, fake_glib, fake_input_cls) -> None:
        # FakeInput's default policy leaves stall_timeout at 0.0.
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._start_watchdog()
        assert r._watchdog_source_id is None
        assert not fake_glib.timers

    def test_start_watchdog_registers_do_watchdog_and_seeds_clock(
        self, fake_gst, fake_glib, fake_input_cls, stall_policy
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._start_watchdog()
        assert r._watchdog_source_id is not None
        delay_ms, cb = fake_glib.timers[r._watchdog_source_id]
        # 3s timeout → poll ~3x within the window (every 1000ms).
        assert delay_ms == 1000
        assert cb.__name__ == "_do_watchdog"
        # The clock is seeded so a fresh stream isn't flagged immediately.
        assert r._last_frame_monotonic > 0.0

    def test_cancel_watchdog_removes_registered_source(self, fake_gst, fake_glib, fake_input_cls, stall_policy) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._start_watchdog()
        wd_id = r._watchdog_source_id
        assert wd_id is not None
        r._cancel_watchdog()
        assert wd_id in fake_glib.removed
        assert r._watchdog_source_id is None

    def test_cancel_watchdog_noop_without_id(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._cancel_watchdog()  # no raise, no removal
        assert not fake_glib.removed

    def test_first_frame_arms_watchdog_on_connect(self, fake_gst, fake_glib, fake_input_cls, stall_policy) -> None:
        """Becoming connected (on the first real frame) arms the watchdog;
        the established stream is now monitored for a silent stall."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.set_placeholder_pipeline(False)
        r._on_sink_buffer(object(), object())
        assert r._watchdog_source_id is not None
        _, cb = fake_glib.timers[r._watchdog_source_id]
        assert cb.__name__ == "_do_watchdog"

    def test_do_watchdog_stands_down_when_timeout_disabled(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """With ``stall_timeout`` 0 (FakeInput default), the watchdog is a
        no-op: it clears its id and stops rather than ever reconnecting."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connected = True
        r._watchdog_source_id = 123

        result = r._do_watchdog()

        assert result is False
        assert r._watchdog_source_id is None

    def test_do_watchdog_stays_armed_when_frames_recent(
        self, fake_gst, fake_glib, fake_input_cls, stall_policy
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connected = True
        r._state.set_placeholder_pipeline(False)
        r._last_frame_monotonic = time.monotonic()  # just saw a frame

        result = r._do_watchdog()

        assert result is True  # healthy – keep polling
        assert FakeInput.create_pipeline_call_count == 0

    def test_do_watchdog_reconnects_on_stall(self, fake_gst, fake_glib, fake_input_cls, stall_policy) -> None:
        """No frame for longer than ``stall_timeout`` → tear down and
        reconnect, surfacing the RECONNECTING status (red HUD)."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connected = True
        r._state.set_placeholder_pipeline(False)
        r._last_frame_monotonic = time.monotonic() - 100  # long-dead feed

        result = r._do_watchdog()

        assert result is False  # one-shot stop; reconnect now owns recovery
        assert r._watchdog_source_id is None
        # Reconnect was scheduled and the status reflects it (red HUD).
        assert r._state.reconnect_source_id is not None
        assert r.status_marker.status == ConnectionStatus.RECONNECTING

    def test_do_watchdog_stands_down_when_not_connected(
        self, fake_gst, fake_glib, fake_input_cls, stall_policy
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connected = False
        r._state.set_placeholder_pipeline(False)
        r._last_frame_monotonic = time.monotonic() - 100

        result = r._do_watchdog()

        assert result is False
        # No reconnect kicked off – recovery is owned elsewhere now.
        assert r._state.reconnect_source_id is None

    def test_do_watchdog_stands_down_on_placeholder(self, fake_gst, fake_glib, fake_input_cls, stall_policy) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.connected = True
        r._state.set_placeholder_pipeline(True)
        r._last_frame_monotonic = time.monotonic() - 100

        result = r._do_watchdog()

        assert result is False
        assert r._state.reconnect_source_id is None

    def test_schedule_reconnect_cancels_watchdog(self, fake_gst, fake_glib, fake_input_cls, stall_policy) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._start_watchdog()
        wd_id = r._watchdog_source_id
        assert wd_id is not None

        r._schedule_reconnect("boom")

        assert wd_id in fake_glib.removed
        assert r._watchdog_source_id is None


# --------------------------------------------------------------------------- #
# Recovery-timer overrides (web-UI configurable stall_timeout / heal_interval)
# --------------------------------------------------------------------------- #


class TestRecoveryTimerOverrides:
    """``stall_timeout`` / ``heal_interval`` are operator-configurable. The
    per-plugin ``reconnect_policy()`` supplies defaults; constructor overrides
    (sourced from ``AppConfig``) win and survive a plugin swap, and
    ``set_recovery_timers`` applies a live change without a rebuild."""

    def test_constructor_override_wins_over_policy_default(self, fake_gst, fake_glib, fake_input_cls) -> None:
        # FakeInput's default policy has stall_timeout=0.0, heal_interval=0.0.
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake",
            input_config={"fake_source": "cam-1"},
            stall_timeout=2.5,
            heal_interval=7.0,
        )
        assert r._reconnect_policy.stall_timeout == 2.5
        assert r._reconnect_policy.heal_interval == 7.0

    def test_none_override_keeps_policy_default(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake",
            input_config={"fake_source": "cam-1"},
        )
        # Untouched – whatever the plugin policy declared (0.0 here).
        assert r._reconnect_policy.stall_timeout == 0.0
        assert r._reconnect_policy.heal_interval == 0.0

    def test_override_survives_input_swap(self, fake_gst, fake_glib, fake_input_pair) -> None:
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake",
            input_config={"fake_source": "cam-1"},
            stall_timeout=2.5,
            heal_interval=7.0,
        )
        FakeInputAlt.create_pipeline_result = FakePipeline()
        r.swap_input("fake_alt", {"alt_url": "rtsp://x"})
        assert r._reconnect_policy.stall_timeout == 2.5
        assert r._reconnect_policy.heal_interval == 7.0

    def test_set_recovery_timers_updates_live(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake",
            input_config={"fake_source": "cam-1"},
            stall_timeout=3.0,
        )
        r.set_recovery_timers(stall_timeout=1.0, heal_interval=9.0)
        assert r._reconnect_policy.stall_timeout == 1.0
        assert r._reconnect_policy.heal_interval == 9.0
        # Overrides persist across a later swap too.
        assert r._stall_timeout_override == 1.0
        assert r._heal_interval_override == 9.0

    def test_set_recovery_timers_heal_only_leaves_stall_untouched(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """Passing only ``heal_interval`` updates it and leaves the stall
        override as-is (the ``stall_timeout is None`` skip arm)."""
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake",
            input_config={"fake_source": "cam-1"},
            stall_timeout=3.0,
        )
        r.set_recovery_timers(heal_interval=4.0)
        assert r._reconnect_policy.heal_interval == 4.0
        assert r._heal_interval_override == 4.0
        # Stall override untouched.
        assert r._stall_timeout_override == 3.0
        assert r._reconnect_policy.stall_timeout == 3.0

    def test_set_recovery_timers_rearms_active_watchdog(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake",
            input_config={"fake_source": "cam-1"},
            stall_timeout=3.0,
        )
        r._state.connected = True
        r._start_watchdog()
        old_id = r._watchdog_source_id
        assert old_id is not None

        r.set_recovery_timers(stall_timeout=1.0)

        # Old timer cancelled, a fresh one armed at the new cadence.
        assert old_id in fake_glib.removed
        assert r._watchdog_source_id is not None
        delay_ms, _cb = fake_glib.timers[r._watchdog_source_id]
        assert delay_ms == 500  # max(500, int(1.0*1000/3))

    def test_set_recovery_timers_rearm_preserves_last_frame_clock(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake",
            input_config={"fake_source": "cam-1"},
            stall_timeout=3.0,
        )
        r._state.connected = True
        r._start_watchdog()
        # Simulate a stalled feed: last frame was long ago.
        stale = time.monotonic() - 100
        r._last_frame_monotonic = stale

        r.set_recovery_timers(stall_timeout=1.0)

        # Clock preserved (not reseeded to ~now), so the next _do_watchdog
        # tick still sees the stall and reconnects.
        assert r._last_frame_monotonic == stale
        assert r._do_watchdog() is False
        assert r._state.reconnect_source_id is not None

    def test_a_rebuild_of_the_source_wakes_a_feed_parked_with_healing_off(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        """A detection change that swaps the detector rebuilds the source, as a change to it does."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._state.reconnect_attempt = 2  # hit max_attempts
        r._do_reconnect()
        built = FakePipeline()
        FakeInput.create_pipeline_result = built

        r.swap_detection_branch(None)

        assert r._pipeline is built
        assert FakeState.PLAYING in built.state_changes


# What each input does once its retries run out; a new input is added here and to the help.
_AFTER_THE_RETRIES = {
    "rtsp": "heal",
    "srt": "heal",
    "rtp": "heal",
    "avf": "picker",
    "ndi": "picker",
    "picam": "picker",
    "v4l2": "picker",
    "testpattern": "build again",
}


def _real_input_receiver(monkeypatch: pytest.MonkeyPatch, input_id: str) -> receiver_mod.GstNativeSinkReceiver:
    """A receiver on the real *input_id* plugin with the default recovery timers and its source set."""
    input_cls = get_registry()[input_id]
    monkeypatch.setattr(receiver_mod, "get_input_class", lambda _input_id: input_cls)
    return receiver_mod.GstNativeSinkReceiver(
        source_type=input_id,
        input_config={input_cls.config_fields()[0].name: "source-1"},
        stall_timeout=3.0,
        heal_interval=5.0,
    )


class TestRecoveryTimersByInput:
    """Which inputs each recovery timer covers, as the Video Source help states it."""

    @pytest.mark.parametrize("input_id", sorted(get_registry()))
    def test_the_stall_watchdog_watches_every_input(self, fake_gst, fake_glib, monkeypatch, input_id: str) -> None:
        r = _real_input_receiver(monkeypatch, input_id)

        r._handle_video_connected()

        assert r._watchdog_source_id is not None

    @pytest.mark.parametrize("input_id", sorted(get_registry()))
    def test_only_rtsp_srt_and_rtp_heal_once_their_retries_run_out(
        self, fake_gst, fake_glib, monkeypatch, input_id: str
    ) -> None:
        r = _real_input_receiver(monkeypatch, input_id)
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        builds: list[bool] = []
        monkeypatch.setattr(r, "_schedule_discovery", lambda: None)
        monkeypatch.setattr(r, "create_pipeline", lambda: builds.append(True))
        monkeypatch.setattr(r, "play", lambda: None)
        r._state.reconnect_attempt = r._reconnect_policy.max_attempts

        r._do_reconnect()

        if r._heal_source_id is not None:
            outcome = "heal"
        elif r.source_selection_active:
            outcome = "picker"
        else:
            outcome = "build again" if builds else "nothing"
        assert outcome == _AFTER_THE_RETRIES[input_id]


class TestRecoveryTimersActOnTheFeed:
    """A saved timer acts on the feed as it is now, not only from its next connection."""

    @staticmethod
    def _parked(**receiver) -> receiver_mod.GstNativeSinkReceiver:
        """A fixed-URL feed that used up its reconnects with healing off: on the placeholder, nothing pending."""
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake", input_config={"fake_source": "cam-1"}, heal_interval=0.0, **receiver
        )
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._state.reconnect_attempt = 2  # FakeInput's max_attempts
        r._do_reconnect()
        assert r._state.is_placeholder_pipeline and r._heal_source_id is None
        return r

    def test_a_heal_interval_set_while_parked_starts_healing_at_it(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._parked()
        r.set_recovery_timers(heal_interval=5.0)
        delay_ms, cb = fake_glib.timers[r._heal_source_id]
        assert (delay_ms, cb.__name__) == (5000, "_do_heal")

    def test_a_pending_heal_moves_to_the_new_interval(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._parked()
        r.set_recovery_timers(heal_interval=60.0)
        old = r._heal_source_id
        r.set_recovery_timers(heal_interval=5.0)
        assert old in fake_glib.removed
        assert fake_glib.timers[r._heal_source_id][0] == 5000

    def test_a_heal_interval_of_zero_stops_healing(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._parked()
        r.set_recovery_timers(heal_interval=5.0)
        pending = r._heal_source_id
        r.set_recovery_timers(heal_interval=0.0)
        assert pending in fake_glib.removed
        assert r._heal_source_id is None

    def test_a_save_that_leaves_the_heal_interval_keeps_the_pending_heal(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        """The live-apply passes both timers whichever changed; restarting the heal would put the next probe off."""
        r = self._parked()
        r.set_recovery_timers(stall_timeout=3.0, heal_interval=5.0)
        pending = r._heal_source_id
        r.set_recovery_timers(stall_timeout=4.0, heal_interval=5.0)
        assert r._heal_source_id == pending and pending not in fake_glib.removed
        assert r._watchdog_source_id is None

    @pytest.mark.parametrize("pending", ["reconnect", "connection timeout"])
    def test_a_feed_still_reconnecting_is_not_parked(self, fake_gst, fake_glib, fake_input_cls, pending) -> None:
        """Its own timer brings it back; a heal would cancel that timer."""
        r = self._parked()
        if pending == "reconnect":
            r._schedule_reconnect("lost link")
            timer = r._state.reconnect_source_id
        else:
            r._start_connection_timeout()
            timer = r._state.connection_timeout_id
        r.set_recovery_timers(heal_interval=5.0)
        assert r._heal_source_id is None
        assert timer in fake_glib.timers

    @pytest.mark.parametrize("release", ["release_for_pin", "release_source"])
    def test_a_released_feed_waits_for_whoever_released_it(self, fake_gst, fake_glib, fake_input_cls, release) -> None:
        """The network plane rebuilds a feed whose pinned interface lost its address; a heal must not."""
        r = self._parked()
        getattr(r, release)("eth1 has no address")
        r.set_recovery_timers(heal_interval=5.0)
        assert r._heal_source_id is None

    def test_a_feed_built_again_is_no_longer_parked(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """A rebuild from a saved source setting starts its own connection, whatever comes of it."""
        r = self._parked()
        r._input.create_pipeline_result = FakePipeline()
        r.create_pipeline()
        assert not r._state.is_placeholder_pipeline
        r.set_recovery_timers(heal_interval=5.0)
        assert r._heal_source_id is None

    @pytest.mark.parametrize("source", ["", "cam-2"], ids=["no-source", "another-source"])
    def test_a_feed_swapped_after_parking_is_no_longer_parked(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, source
    ) -> None:
        """A new source starts its own connection; one with nothing to dial would otherwise heal forever."""
        r = self._parked()
        monkeypatch.setattr(FakeInput, "create_pipeline_result", FakePipeline())
        r.swap_input("fake", {"fake_source": source})
        r.set_recovery_timers(heal_interval=5.0)
        assert r._heal_source_id is None

    def test_a_watchdog_armed_as_a_save_lands_reads_the_saved_timeout(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        """The first frame arms it on the streaming thread while a save writes the timeout on the main loop."""
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake", input_config={"fake_source": "cam-1"}, stall_timeout=0.0
        )
        lock = r._watchdog_lock

        class _SaveLandsFirst:
            def __enter__(self):
                r._reconnect_policy.stall_timeout = 3.0  # the save, landing as the arm waits for the lock
                return lock.__enter__()

            def __exit__(self, *exc):
                return lock.__exit__(*exc)

        r._watchdog_lock = _SaveLandsFirst()
        r._start_watchdog()
        assert fake_glib.timers[r._watchdog_source_id][0] == 1000

    def test_a_build_that_failed_from_the_start_is_not_healed(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """Only the fallback parks a feed; a failed first build keeps its own reason on screen."""
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake", input_config={"fake_source": "cam-1"}, heal_interval=0.0
        )
        r._input.create_pipeline_raises = RuntimeError("element missing")
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r.create_pipeline()
        assert r._state.is_placeholder_pipeline
        r.set_recovery_timers(heal_interval=5.0)
        assert r._heal_source_id is None

    def test_a_source_found_by_discovery_is_not_healed(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        """A selectable, discoverable input (NDI) is brought back when it is announced again."""
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            replace(FakeInput._capabilities, has_source_selection=True, has_source_discovery=True),
        )
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake", input_config={"fake_source": "cam-1"}, heal_interval=0.0
        )
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._state.reconnect_attempt = 2
        r._do_reconnect()
        r.set_recovery_timers(heal_interval=5.0)
        assert r._heal_source_id is None

    def test_a_running_feed_gets_no_heal(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._parked()
        r._state.connected = True
        r.set_recovery_timers(heal_interval=5.0)
        assert r._heal_source_id is None

    def test_a_stall_timeout_of_zero_stops_the_watchdog_on_save(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake", input_config={"fake_source": "cam-1"}, stall_timeout=3.0
        )
        r._state.connected = True
        r._start_watchdog()
        armed = r._watchdog_source_id
        r.set_recovery_timers(stall_timeout=0.0)
        assert armed in fake_glib.removed and r._watchdog_source_id is None

    def test_a_stall_timeout_switched_on_arms_the_running_feed(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """Judged by the frame clock every buffer stamps, so a feed that already stalled is caught."""
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake", input_config={"fake_source": "cam-1"}, stall_timeout=0.0
        )
        r._state.connected = True
        r._start_watchdog()
        assert r._watchdog_source_id is None
        r._last_frame_monotonic = time.monotonic() - 100

        r.set_recovery_timers(stall_timeout=3.0)

        assert fake_glib.timers[r._watchdog_source_id][0] == 1000
        assert r._do_watchdog() is False
        assert r._state.reconnect_source_id is not None

    def test_a_feed_that_is_not_running_gets_no_watchdog(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake", input_config={"fake_source": "cam-1"}, stall_timeout=0.0
        )
        r.set_recovery_timers(stall_timeout=3.0)
        assert r._watchdog_source_id is None


# --------------------------------------------------------------------------- #
# Failure diagnosis: how far it got decides what the operator is told
# --------------------------------------------------------------------------- #


class TestFailureDiagnosis:
    """The four outcomes an operator has to tell apart, which all produced the
    identical "no video received after 8s" before this."""

    def _receiver(self) -> receiver_mod.GstNativeSinkReceiver:
        return _make_receiver(input_config={"fake_source": "cam-1"})

    def test_a_nothing_ever_answered_is_unreachable(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._receiver()
        r._handle_bus_error(BusError("Could not open resource for reading", RESOURCE_DOMAIN, RESOURCE_OPEN_READ))
        assert r.status_marker.failure == VideoFailure.UNREACHABLE

    def test_b_transport_up_but_no_media_is_no_data(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """Answered and described its media, then sent none. Same silence as A."""
        r = self._receiver()
        r._state.note_phase(ConnectionPhase.STREAM_DESCRIBED)
        r._on_connection_timeout()
        assert r.status_marker.failure == VideoFailure.NO_DATA

    def test_c_media_arrives_but_never_decodes(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._receiver()
        r._state.note_phase(ConnectionPhase.DATA_ARRIVING)
        r._handle_bus_error(BusError("no decoder", STREAM_DOMAIN, STREAM_CODEC_NOT_FOUND))
        assert r.status_marker.failure == VideoFailure.UNSUPPORTED_FORMAT

    def test_d_a_feed_that_was_working_and_stopped_is_stalled(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """Frames flowed, then stopped, with no error posted at all - only the
        watchdog notices, and only the phase makes it a dropout."""
        monkeypatch.setattr(FakeInput, "_reconnect_policy", replace(FakeInput._reconnect_policy, stall_timeout=2.0))
        r = self._receiver()
        r._state.mark_frame_received()  # a real frame reached the sink
        r._state.connected = True
        r._last_frame_monotonic = time.monotonic() - 3.0

        assert r._do_watchdog() is False  # fired and disarmed
        assert r.status_marker.failure == VideoFailure.STALLED

    def test_the_same_gstreamer_error_before_and_after_video_differ(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """One error, two verdicts, decided only by how far the attempt got."""
        error = BusError("Could not read from resource", RESOURCE_DOMAIN, RESOURCE_OPEN_READ)

        cold = self._receiver()
        cold._handle_bus_error(error)

        warm = self._receiver()
        warm._state.mark_frame_received()
        warm._handle_bus_error(error)

        assert cold.status_marker.failure == VideoFailure.UNREACHABLE
        assert warm.status_marker.failure == VideoFailure.STALLED

    def test_classification_survives_the_reconnect_reset(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """The per-attempt state is torn down between retries; the feed's
        phase is what has to outlive it, or every retry reads as a cold
        start."""
        r = self._receiver()
        r._state.mark_frame_received()
        r._schedule_reconnect("dropped")

        assert r._state.video_flow_detected is False  # attempt state reset
        assert r._state.phase == ConnectionPhase.DECODING  # feed history survived
        assert r.status_marker.failure == VideoFailure.STALLED

    def test_a_connect_clears_the_previous_failure(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._receiver()
        r._handle_bus_error(BusError("boom", RESOURCE_DOMAIN, RESOURCE_OPEN_READ))
        assert r.status_marker.failure != VideoFailure.NONE

        r._state.mark_frame_received()
        r._handle_video_connected()
        assert r.status_marker.failure == VideoFailure.NONE

    def test_an_unconfigured_source_says_so_rather_than_unreachable(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """Nothing was dialled, so nothing failed to answer."""
        r = _make_receiver(input_config={"fake_source": ""})
        assert r.status_marker.failure == VideoFailure.NOT_CONFIGURED


class TestSourceByteObservation:
    """The probe that makes "never reached" separable from "reached, sent
    nothing" - the one observation the whole taxonomy turns on."""

    def test_no_declared_source_element_leaves_the_phase_alone(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = FakePipeline()
        r._attach_source_probe()
        assert r._state.phase == ConnectionPhase.STARTING

    def test_a_static_src_pad_gets_a_one_shot_buffer_probe(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(FakeInput, "source_element_name", "fakesrc", raising=False)
        element = FakeElement(name="fakesrc")
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = FakePipeline(elements={"fakesrc": element})

        r._attach_source_probe()
        pad = element.get_static_pad("src")
        assert [cb.__name__ for _type, cb in pad.probes] == ["_on_source_buffer"]

        result = r._on_source_buffer(pad, object())
        assert r._state.phase == ConnectionPhase.DATA_ARRIVING
        # One byte is the whole signal; the sink probe carries the per-frame work.
        assert result == fake_gst.PadProbeReturn.REMOVE

    @pytest.mark.parametrize(
        ("caps", "expected"),
        [
            ("video/x-raw, format=(string)I420, width=(int)1920, height=(int)1080", "I420"),
            ("video/x-raw(memory:DMABuf), format=(string)NV12, width=(int)1920", "NV12"),
            # What a Pi Camera left to choose negotiates: reported as delivered,
            # whatever was asked for.
            ("video/x-raw, format=(string)GRAY8, width=(int)1920", "GRAY8"),
            ("image/jpeg, width=(int)1920, height=(int)1080", "image/jpeg"),
            ("application/x-rtp, media=(string)video, encoding-name=(string)H264", "application/x-rtp"),
            ("video/x-raw, width=(int)1920", "video/x-raw"),
        ],
    )
    def test_the_first_buffer_records_the_format_the_source_delivered(
        self, fake_gst, fake_glib, fake_input_cls, caps: str, expected: str
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._on_source_buffer(FakePad("src", caps), object())
        assert r.source_format == expected

    @pytest.mark.parametrize("caps", ["", "ANY", "EMPTY"])
    def test_caps_that_name_nothing_record_nothing(self, fake_gst, fake_glib, fake_input_cls, caps: str) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._on_source_buffer(FakePad("src", caps), object())
        assert r.source_format == ""
        assert r._state.phase == ConnectionPhase.DATA_ARRIVING  # the byte still counts

    def test_the_format_is_logged_once_per_connection(self, fake_gst, fake_glib, fake_input_cls, caplog) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        pad = FakePad("src", "video/x-raw, format=(string)I420, width=(int)1920")
        with caplog.at_level(logging.INFO, logger="openfollow.video.receiver"):
            r._on_source_buffer(pad, object())
            r._on_source_buffer(pad, object())
            r._reset_video_flow_state()  # the next attempt forgets it
            assert r.source_format == ""
            r._on_source_buffer(pad, object())
        lines = [rec.getMessage() for rec in caplog.records if "source format" in rec.getMessage()]
        assert lines == ["Video source format: I420", "Video source format: I420"]

    def test_the_placeholder_publishes_no_source_format(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.is_placeholder_pipeline = True
        r._on_source_buffer(FakePad("src", "video/x-raw, format=(string)I420"), object())
        assert r.source_format == ""

    def test_a_dynamic_pad_source_is_followed_via_pad_added(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """rtspsrc has no src pad until the server describes the stream."""
        monkeypatch.setattr(FakeInput, "source_element_name", "fakesrc", raising=False)
        element = _DynamicPadElement("fakesrc")
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = FakePipeline(elements={"fakesrc": element})

        r._attach_source_probe()
        assert [name for name, _cb in element.connected] == ["pad-added"]

        late_pad = FakePad("src_0")
        element.connected[0][1](element, late_pad)
        assert [cb.__name__ for _type, cb in late_pad.probes] == ["_on_source_buffer"]

    def test_a_missing_element_is_survivable(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        monkeypatch.setattr(FakeInput, "source_element_name", "absent", raising=False)
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = FakePipeline()
        r._attach_source_probe()  # must not raise
        assert r._state.phase == ConnectionPhase.STARTING

    def test_a_build_without_the_signal_is_survivable(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        """Losing the observation must not cost the pipeline."""
        monkeypatch.setattr(FakeInput, "source_element_name", "fakesrc", raising=False)
        element = _DynamicPadElement("fakesrc", connect_raises=TypeError("unknown signal"))
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = FakePipeline(elements={"fakesrc": element})

        r._attach_source_probe()  # must not raise
        assert r._state.phase == ConnectionPhase.STARTING

    def test_a_plugin_hook_that_raises_does_not_cost_the_pipeline(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """A protocol nicety failing must not leave the station with no video."""

        def _boom(self, pipeline, report) -> None:
            raise RuntimeError("signal wiring failed")

        monkeypatch.setattr(FakeInput, "observe_progress", _boom, raising=False)
        FakeInput.create_pipeline_result = FakePipeline(elements={"shared_videosink": FakeElement("shared_videosink")})
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        r.create_pipeline()

        assert r._pipeline is not None
        assert r._state.is_placeholder_pipeline is False

    def test_the_phase_is_published_with_the_verdict_it_explains(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """Seen on hardware: a feed pulled mid-stream published ``stalled``
        with ``phase: starting``, because each retry republished its own
        freshly-reset phase. The published value has to be the feed's."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.mark_frame_received()

        r._schedule_reconnect("stalled")
        assert r.status_marker.phase == ConnectionPhase.DECODING

        # The retry that follows knows nothing, and must not overwrite it.
        r._handle_bus_error(BusError("Could not open resource", RESOURCE_DOMAIN, RESOURCE_OPEN_READ))
        assert r.status_marker.phase == ConnectionPhase.DECODING


class _DynamicPadElement:
    """A source whose ``src`` pad does not exist until the peer answers."""

    def __init__(self, name: str, *, connect_raises: Exception | None = None) -> None:
        self._name = name
        self._connect_raises = connect_raises
        self.connected: list[tuple[str, Callable]] = []

    def get_name(self) -> str:
        return self._name

    def get_static_pad(self, _name: str) -> None:
        return None

    def connect(self, signal: str, callback: Callable) -> None:
        if self._connect_raises is not None:
            raise self._connect_raises
        self.connected.append((signal, callback))


class TestTheDiagnosisSurvivesToTheStateTheOperatorSees:
    """Every path that ends in a visible "no video" state carries a reading.

    A classification computed during retries and dropped at the terminal state
    is worse than none: the panel reverts to a bare "Disconnected" and
    ``/api/stats`` publishes "Video is arriving." beside ``connected: false``.
    """

    def test_giving_up_keeps_the_diagnosis_from_the_attempts(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._handle_bus_error(BusError("Unauthorized", RESOURCE_DOMAIN, RESOURCE_NOT_AUTHORIZED))
        assert r.status_marker.failure == VideoFailure.UNAUTHORIZED

        r._state.reconnect_attempt = r._reconnect_policy.max_attempts
        r._do_reconnect()

        assert r.status_marker.status == ConnectionStatus.DISCONNECTED
        assert r.status_marker.failure == VideoFailure.UNAUTHORIZED

    def test_an_unavailable_backend_is_not_reported_as_unreachable(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """Nothing was dialled; the plugin cannot run on this host at all."""
        monkeypatch.setattr(FakeInput, "_available", (False, "v4l2src is Linux-only"))
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()

        r.create_pipeline()

        assert r.status_marker.failure == VideoFailure.UNKNOWN
        assert "Linux-only" in r.status_marker.error_message

    def test_a_pipeline_that_cannot_be_built_is_not_reported_as_unreachable(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        FakeInput.create_pipeline_raises = RuntimeError("rtspsrc GStreamer element not found")
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()

        r.create_pipeline()

        assert r.status_marker.failure == VideoFailure.UNKNOWN
        assert "rtspsrc" in r.status_marker.error_message

    def test_a_pipeline_that_cannot_be_started_is_not_reported_as_unreachable(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        """``set_state(PLAYING)`` failing is a local fault - no packet left the
        box, so "Nothing answered at rtsp://..." names the wrong equipment."""
        FakeInput.create_pipeline_result = FakePipeline(
            set_state_returns={FakeState.PLAYING: FakeStateChangeReturn.FAILURE},
            bus=FakeBus(pop_message=None),
        )
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        r.play()

        assert r.status_marker.failure == VideoFailure.UNKNOWN

    def test_a_local_fault_that_follows_a_working_feed_is_still_local(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        """The override wins over the phase: the phase describes a connection,
        and this failure never got as far as making one."""
        FakeInput.create_pipeline_result = FakePipeline(
            set_state_returns={FakeState.PLAYING: FakeStateChangeReturn.FAILURE},
            bus=FakeBus(pop_message=None),
        )
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.mark_frame_received()

        r.play()

        assert r.status_marker.failure == VideoFailure.UNKNOWN

    def test_a_start_failure_classifies_from_the_error_on_the_bus(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """A failed ``set_state`` leaves the real error on the bus rather than
        posting it. Flattening it to a string loses the only fields that can
        tell a rejected login from an unreachable host."""

        class _Err:
            message = "Could not open resource for reading and writing."
            domain = RESOURCE_DOMAIN
            code = RESOURCE_NOT_AUTHORIZED

        class _Msg:
            @staticmethod
            def parse_error() -> tuple[_Err, str]:
                return _Err(), "gstrtspsrc.c(7469): Unauthorized (401)"

        FakeInput.create_pipeline_result = FakePipeline(
            set_state_returns={FakeState.PLAYING: FakeStateChangeReturn.FAILURE},
            bus=FakeBus(pop_message=_Msg()),
        )
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        r.play()

        assert r.status_marker.failure == VideoFailure.UNAUTHORIZED


class TestAFailedAttemptReachesTheInputBeforeTheRetry:
    """The input reads what failed before it builds the next attempt."""

    def test_the_error_is_handed_to_the_input(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        error = BusError("Could not open resource", RESOURCE_DOMAIN, RESOURCE_OPEN_READ, "debug text")

        r._handle_bus_error(error)

        assert r._input.bus_errors == [error]

    def test_a_failure_with_no_error_hands_nothing_over(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._on_connection_timeout()
        assert r._input.bus_errors == []

    def test_an_input_that_raises_still_gets_its_retry(
        self, fake_gst, fake_glib, fake_input_cls, caplog: pytest.LogCaptureFixture
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})

        def _boom(_error: BusError) -> None:
            raise RuntimeError("input bug")

        r._input.on_bus_error = _boom
        with caplog.at_level(logging.ERROR, logger=receiver_mod.__name__):
            r._handle_bus_error(BusError("Could not open resource", RESOURCE_DOMAIN, RESOURCE_OPEN_READ))

        assert r._state.reconnect_source_id is not None
        assert r.status_marker.failure == VideoFailure.UNREACHABLE
        assert "input bug" in caplog.text


class _PlayablePipeline(shared_fake_gst.FakePipeline):
    """The plugin-side fake pipeline, with the bus and state calls the receiver makes."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.bus = FakeBus()

    def get_bus(self) -> FakeBus:
        return self.bus

    def set_state(self, state: str) -> str:
        return FakeStateChangeReturn.SUCCESS

    def get_state(self, timeout_ns: int = 0) -> tuple[str, str, str]:
        return (FakeStateChangeReturn.SUCCESS, FakeState.NULL, FakeState.NULL)

    def get_by_name(self, name: str) -> Any:
        # Holds the receiver's own sink, a different fake, beside the plugin's elements.
        return next((elem for elem in self.elements if elem.get_name() == name), None)


class TestAnRtspAddressFamilyFailureRetriesOverTcp:
    """The real RTSP input behind the receiver: the server described its
    stream, then rtspsrc's UDP ports turned out to be of the other IP family
    than the address the connection reached. The retry has to run over TCP
    interleaved, and the operator is told what was observed, not the
    element's own wording."""

    _ERROR = BusError(
        message="Could not get/set settings from/on resource.",
        domain=RESOURCE_DOMAIN,
        code=RESOURCE_SETTINGS,
        debug=(
            "../gst/udp/gstmultiudpsink.c(1229): gst_multiudpsink_configure_client (): "
            "/GstPipeline:rtsp-sink/GstRTSPSrc:rtspsrc/GstUDPSink:udpsink0:\nInvalid address family (got 10)"
        ),
    )

    @pytest.fixture
    def receiver(self, fake_gst, fake_glib, monkeypatch: pytest.MonkeyPatch) -> receiver_mod.GstNativeSinkReceiver:
        from gi.repository import Gst  # noqa: F401 - loads the attribute patched below

        plugin_gst = shared_fake_gst.make_fake_gst()
        plugin_gst.Pipeline = SimpleNamespace(new=_PlayablePipeline)
        monkeypatch.setattr("gi.repository.Gst", plugin_gst)
        monkeypatch.setattr(receiver_mod, "get_input_class", lambda input_id: RtspInput if input_id == "rtsp" else None)
        # An IPv6 literal still fails on the address family: the UDP family follows the server's session description.
        return receiver_mod.GstNativeSinkReceiver(
            source_type="rtsp", input_config={"rtsp_url": "rtsp://[2001:db8::10]:554/stream"}, reconnect_delay=0.2
        )

    @staticmethod
    def _protocols(r: receiver_mod.GstNativeSinkReceiver) -> object:
        return r._pipeline.get_by_name("rtspsrc").properties["protocols"]

    @staticmethod
    def _describe(r: receiver_mod.GstNativeSinkReceiver) -> None:
        rtspsrc = r._pipeline.get_by_name("rtspsrc")
        for signal, callback in rtspsrc.signals:
            if signal == "on-sdp":
                callback(rtspsrc, None)

    @staticmethod
    def _retry(r: receiver_mod.GstNativeSinkReceiver, fake_glib: FakeGLib) -> None:
        _delay, callback = fake_glib.timers[r._state.reconnect_source_id]
        callback()

    def test_the_retry_runs_over_tcp_interleaved(self, receiver, fake_glib) -> None:
        receiver.play()
        assert self._protocols(receiver) == 0x7
        self._describe(receiver)

        receiver._handle_bus_error(self._ERROR)
        self._retry(receiver, fake_glib)

        assert self._protocols(receiver) == 0x4

    def test_the_failure_is_classified_not_shown_raw(self, receiver) -> None:
        receiver.play()
        self._describe(receiver)

        receiver._handle_bus_error(self._ERROR)

        assert receiver.status_marker.failure == VideoFailure.NO_DATA

    def test_a_saved_change_to_the_source_tries_every_transport_again(self, receiver, fake_glib) -> None:
        """The input is built anew, so the host the failed attempt moved to TCP is forgotten."""
        receiver.play()
        self._describe(receiver)
        receiver._handle_bus_error(self._ERROR)
        self._retry(receiver, fake_glib)
        assert self._protocols(receiver) == 0x4

        receiver.swap_input("rtsp", {"rtsp_url": "rtsp://[2001:db8::10]:554/stream", "rtsp_user": "operator"})

        assert self._protocols(receiver) == 0x7

    def test_a_failed_tcp_retry_is_classified_and_the_next_stays_on_tcp(self, receiver, fake_glib) -> None:
        receiver.play()
        self._describe(receiver)
        receiver._handle_bus_error(self._ERROR)
        self._retry(receiver, fake_glib)

        receiver._on_connection_timeout()

        assert receiver.status_marker.failure == VideoFailure.NO_DATA
        self._retry(receiver, fake_glib)
        assert self._protocols(receiver) == 0x4


class TestRefusalReachesTheClassifier:
    """GStreamer puts the OS wording in the debug string, so a receiver that
    forwarded only ``message`` left REFUSED unreachable for every plugin."""

    def test_a_refusal_in_the_debug_string_classifies_as_refused(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._handle_bus_error(
            BusError(
                message="Could not open resource for reading and writing.",
                domain=RESOURCE_DOMAIN,
                code=RESOURCE_OPEN_READ,
                debug="gstrtspsrc.c(7469): gst_rtspsrc_send (): Connection refused",
            )
        )
        assert r.status_marker.failure == VideoFailure.REFUSED


class TestAFeedThatDroppedIsNeverReportedAsNeverReachable:
    """Found on hardware, not in the unit suite.

    A camera decoding 1920x1080 was pulled mid-stream. The stall watchdog
    classified it STALLED correctly, then the very next reconnect attempt
    reclassified it UNREACHABLE - because ``_reset_video_flow_state`` clears
    the evidence between attempts. The operator was told nothing answered,
    about a camera that had been on screen a second earlier.
    """

    def _receiver(self) -> receiver_mod.GstNativeSinkReceiver:
        return _make_receiver(input_config={"fake_source": "cam-1"})

    def test_the_verdict_survives_the_retry_that_follows_it(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._receiver()
        r._state.mark_frame_received()  # the feed was decoding

        r._schedule_reconnect("Stream stalled (no frames received)")
        assert r.status_marker.failure == VideoFailure.STALLED

        # The retry fails the way an unreachable host does. It must not
        # redescribe a feed that demonstrably worked.
        r._handle_bus_error(BusError("Could not open resource", RESOURCE_DOMAIN, RESOURCE_OPEN_READ))
        assert r.status_marker.failure == VideoFailure.STALLED

    def test_repeated_retries_never_drift_to_unreachable(self, fake_gst, fake_glib, fake_input_cls) -> None:
        r = self._receiver()
        r._state.mark_frame_received()

        for _ in range(5):
            r._handle_bus_error(BusError("Could not open resource", RESOURCE_DOMAIN, RESOURCE_OPEN_READ))
            assert r.status_marker.failure != VideoFailure.UNREACHABLE

    def test_a_source_that_never_worked_still_reads_as_unreachable(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """The latch must not make every failure a stall."""
        r = self._receiver()
        r._handle_bus_error(BusError("Could not open resource", RESOURCE_DOMAIN, RESOURCE_OPEN_READ))
        assert r.status_marker.failure == VideoFailure.UNREACHABLE

    def test_repointing_the_input_forgets_the_old_feed(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """A new source inherits nothing from the old one's history."""
        r = self._receiver()
        r._state.mark_frame_received()
        assert r._state.phase == ConnectionPhase.DECODING

        r.set_source("cam-2")
        assert r._state.phase == ConnectionPhase.STARTING


class TestProgressIsNotDiagnosedAsFailure:
    """``_schedule_reconnect`` classifies whatever it is handed, and one caller
    uses it to *resume* rather than to report a fault."""

    def test_leaving_source_selection_publishes_no_verdict(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """Cancelling the NDI picker restarts the previous source. Nothing has
        been attempted, so "Nothing answered at ..." names a failure that has
        not happened - and it would reach the HUD badge."""
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.enter_source_selection()
        r._state.was_connected_before_selection = False

        r.exit_source_selection()

        assert r.status_marker.failure == VideoFailure.NONE
        assert r.status_marker.error_message == ""


class TestTheTerminalStateIsOneGeneration:
    """``set_connected`` fires from a GStreamer streaming thread, so composing
    the give-up state from separate property reads can mix two of them."""

    def test_the_reason_failure_and_phase_come_from_one_snapshot(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._handle_bus_error(BusError("Unauthorized", RESOURCE_DOMAIN, RESOURCE_NOT_AUTHORIZED))

        # A marker that changes on every bare property read but is stable
        # through snapshot() - the two reading styles are distinguishable.
        stable = r.status_marker.snapshot()
        reads: list[str] = []

        def _explode(_name: str) -> object:
            reads.append(_name)
            raise AssertionError(f"terminal state read {_name} outside snapshot()")

        monkeypatch.setattr(type(r.status_marker), "failure", property(lambda _s: _explode("failure")), raising=True)
        monkeypatch.setattr(type(r.status_marker), "phase", property(lambda _s: _explode("phase")), raising=True)
        monkeypatch.setattr(
            type(r.status_marker), "error_message", property(lambda _s: _explode("error_message")), raising=True
        )

        r._state.reconnect_attempt = r._reconnect_policy.max_attempts
        r._do_reconnect()

        assert reads == []
        assert r.status_marker.snapshot().failure == stable.failure


class TestTheInputDeclaresWhatItGetsVideoFrom:
    """Picks the wording for failures whose advice would otherwise name a
    setting the operator cannot find."""

    def test_the_receiver_reports_the_active_plugin_s_kind(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(FakeInput, "source_kind", SourceKind.NAMED, raising=False)
        assert _make_receiver(input_config={"fake_source": "cam-1"}).source_kind is SourceKind.NAMED

    def test_every_registered_plugin_declares_one(self) -> None:
        """The kind picks the wording and how "not authorised" is read, so every
        plugin carries one; ``test_every_plugin_declares_its_source_kind`` holds
        each to declaring it rather than inheriting LOCAL."""
        from openfollow.video.inputs import get_registry

        for plugin in get_registry().values():
            assert isinstance(plugin.source_kind, SourceKind)

    def test_only_the_inputs_that_dial_a_host_are_remote(self) -> None:
        """REMOTE is what selects "Nothing answered at X", which is false for
        anything that never sent a request."""
        from openfollow.video.inputs import get_registry

        remote = {i for i, c in get_registry().items() if c.source_kind is SourceKind.REMOTE}
        assert remote == {"rtsp", "srt"}


class TestOnlyTheVideoPadIsObserved:
    """``rtspsrc`` exposes one pad per SDP media track.

    The RTSP plugin links only the video one. Probing every pad would let an
    audio-first or audio-only stream advance the phase on audio bytes, so a
    timeout would then read as video that arrived and failed to decode.
    """

    def _receiver_with_dynamic_source(self, monkeypatch) -> tuple[Any, Any]:
        monkeypatch.setattr(FakeInput, "source_element_name", "fakesrc", raising=False)
        element = _DynamicPadElement("fakesrc")
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline = FakePipeline(elements={"fakesrc": element})
        r._attach_source_probe()
        return r, element.connected[0][1]

    def test_an_audio_pad_is_not_probed(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        r, on_pad_added = self._receiver_with_dynamic_source(monkeypatch)
        audio = FakePad("recv_rtp_src_1", caps="application/x-rtp, media=(string)audio, encoding-name=(string)PCMA")

        on_pad_added(None, audio)

        assert audio.probes == []
        assert r._state.phase == ConnectionPhase.STARTING

    def test_the_video_pad_is(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        _r, on_pad_added = self._receiver_with_dynamic_source(monkeypatch)
        video = FakePad("recv_rtp_src_0", caps="application/x-rtp, media=(string)video, encoding-name=(string)H264")

        on_pad_added(None, video)

        assert [cb.__name__ for _t, cb in video.probes] == ["_on_source_buffer"]

    def test_unreadable_caps_are_probed_rather_than_skipped(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """Caps not yet negotiated carry no media field. Skipping those would
        miss the only pad some sources ever expose."""
        _r, on_pad_added = self._receiver_with_dynamic_source(monkeypatch)
        unknown = FakePad("src_0")

        on_pad_added(None, unknown)

        assert unknown.probes


class TestTheInterfacePinRefusesABuild:
    """A pinned input that may not dial is never built, so nothing leaves on
    another interface; it shows why and keeps retrying on the normal backoff."""

    _REFUSAL = PinRefusal(VideoFailure.WRONG_INTERFACE, "192.0.2.20 is reached through eth0, not eth1")

    @pytest.fixture(autouse=True)
    def _addresses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(receiver_mod, "get_iface_ipv4", {"eth1": "198.51.100.10"}.get)

    def _refused(self, monkeypatch: pytest.MonkeyPatch) -> receiver_mod.GstNativeSinkReceiver:
        monkeypatch.setattr(FakeInput, "_refusal", self._REFUSAL)
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})
        self.placeholders: list[FakePipeline] = []

        def _placeholder() -> FakePipeline:
            self.placeholders.append(FakePipeline())
            return self.placeholders[-1]

        r._pipeline_assembler.create_placeholder_pipeline = _placeholder
        return r

    def test_a_refused_build_builds_nothing_and_shows_the_verdict(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r = self._refused(monkeypatch)
        r._state.set_resolution(1920, 1080)

        r.create_pipeline()

        assert FakeInput.create_pipeline_call_count == 0
        # A placeholder here would only be torn down by the retry that follows.
        assert self.placeholders == []
        assert r._pipeline is None
        assert r.status_marker.failure is VideoFailure.WRONG_INTERFACE
        assert r.status_marker.error_message == self._REFUSAL.detail
        assert r.connected is False
        # The previous feed's geometry is not this input's.
        assert r.resolution == (0, 0)

    def test_a_refusal_names_the_pinned_interface_by_its_label(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """The same outage reads "Video (eth1)" from the observer; a refusal at build
        time and on every retry must not say bare eth1 beside it."""
        from openfollow.video.inputs._pin import _naming

        refusal = _naming(VideoFailure.INTERFACE_DOWN, "{pin} has no address", "eth1")
        monkeypatch.setattr(FakeInput, "_refusal", refusal)
        labels = {"eth1": "Video"}
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake",
            input_config={"fake_source": "cam-1", "video_input_iface": "eth1"},
            reconnect_delay=0.2,
            iface_name=lambda name: f"{labels[name]} ({name})" if name in labels else name,
        )
        r._pipeline_assembler.create_placeholder_pipeline = FakePipeline
        r.create_pipeline()
        assert r.status_marker.error_message == "Video (eth1) has no address"
        r.play()
        assert r.status_marker.error_message == "Video (eth1) has no address"
        # The refusal itself still reads plainly, for the bundle and the log of record.
        assert refusal.detail == "eth1 has no address"

    def test_play_retries_a_refused_build_on_the_backoff(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r = self._refused(monkeypatch)

        r.play()

        assert self.placeholders == []
        callbacks = [cb.__name__ for _delay, cb in fake_glib.timers.values()]
        assert callbacks == ["_do_reconnect"]
        assert r.status_marker.failure is VideoFailure.WRONG_INTERFACE
        assert r.status_marker.reconnect_attempt == 1

    def test_a_refused_build_starts_the_lookup_its_retry_reads(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """A refused build looks the name up again during its backoff, so the retry's check finds a current answer."""
        r = self._refused(monkeypatch)

        r.play()

        assert FakeInput.prefetched == ({"fake_source": "cam-1", "video_input_iface": "eth1"},)

    def test_a_dropped_feed_refreshes_the_lookup_before_its_retry(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """An answer older than its lifetime is looked up again during the backoff, not on the retry."""
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})

        r._handle_bus_error(BusError("Could not open resource for reading", RESOURCE_DOMAIN, RESOURCE_OPEN_READ))

        assert FakeInput.prefetched == ({"fake_source": "cam-1", "video_input_iface": "eth1"},)
        assert [cb.__name__ for _delay, cb in fake_glib.timers.values()] == ["_do_reconnect"]

    _RESOLVING = PinRefusal(VideoFailure.NONE, "camera.example is still resolving", retry_s=0.2)

    def test_a_name_still_resolving_reads_as_connecting(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, caplog
    ) -> None:
        """A first build that beats its own lookup is no failure: no verdict, no error text, no warning."""
        monkeypatch.setattr(FakeInput, "_refusal", self._RESOLVING)
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})

        with caplog.at_level(logging.DEBUG, logger="openfollow.video.receiver"):
            r.play()

        assert FakeInput.create_pipeline_call_count == 0
        status = r.status_marker.snapshot()
        assert status.status is ConnectionStatus.CONNECTING
        assert status.failure is VideoFailure.NONE
        assert status.error_message == ""
        assert status.reconnect_attempt == 0
        assert [rec for rec in caplog.records if rec.levelno >= logging.WARNING] == []
        # Checked again once its time is up, without spending a backoff step.
        assert [(delay, cb.__name__) for delay, cb in fake_glib.timers.values()] == [(200, "_recheck_name")]
        assert r._state.reconnect_attempt == 0
        assert r._state.is_placeholder_pipeline is True

    def test_a_name_check_replaces_a_reconnect_already_pending(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """Two timers would build twice; the later one would tear down the first one's pipeline."""
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})
        r._schedule_reconnect("Stream stalled (no frames received)")
        assert [cb.__name__ for _delay, cb in fake_glib.timers.values()] == ["_do_reconnect"]
        monkeypatch.setattr(FakeInput, "_refusal", self._RESOLVING)

        r.play()

        assert [(delay, cb.__name__) for delay, cb in fake_glib.timers.values()] == [(200, "_recheck_name")]

    def test_a_name_check_is_logged_quietly(self, fake_gst, fake_glib, fake_input_cls, monkeypatch, caplog) -> None:
        """It is no reconnect: the attempt count would read 0 at startup and repeat mid-sequence."""
        monkeypatch.setattr(FakeInput, "_refusal", self._RESOLVING)
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})
        r.play()
        (_delay, recheck), *_ = fake_glib.timers.values()

        with caplog.at_level(logging.DEBUG, logger="openfollow.video.receiver"):
            recheck()

        assert [rec for rec in caplog.records if rec.levelno >= logging.INFO] == []
        assert "Checking the Fake source's name again" in caplog.text

    def test_a_name_that_answers_in_its_time_builds_on_the_next_check(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(FakeInput, "_refusal", self._RESOLVING)
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})
        r.play()
        built = FakePipeline()
        FakeInput.create_pipeline_result = built
        monkeypatch.setattr(FakeInput, "_refusal", None)
        ((_delay, recheck),) = fake_glib.timers.values()
        assert recheck.__name__ == "_recheck_name"
        fake_glib.timers.clear()

        recheck()

        assert r._pipeline is built
        assert r.status_marker.failure is VideoFailure.NONE
        assert r.status_marker.error_message == ""

    def test_a_name_unanswered_past_its_time_is_the_failure_it_was(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(FakeInput, "_refusal", self._RESOLVING)
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})
        r.play()
        late = PinRefusal(VideoFailure.UNKNOWN, "camera.example did not resolve in time to check it against eth1")
        monkeypatch.setattr(FakeInput, "_refusal", late)
        ((_delay, recheck),) = fake_glib.timers.values()
        assert recheck.__name__ == "_recheck_name"
        fake_glib.timers.clear()

        recheck()

        assert r.status_marker.failure is VideoFailure.UNKNOWN
        assert r.status_marker.error_message == late.detail
        assert r.status_marker.reconnect_attempt == 1

    def test_a_retry_that_is_still_refused_keeps_the_verdict(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r = self._refused(monkeypatch)
        r.play()
        fake_glib.timers.clear()

        r._do_reconnect()

        assert FakeInput.create_pipeline_call_count == 0
        assert [cb.__name__ for _delay, cb in fake_glib.timers.values()] == ["_do_reconnect"]
        assert r.status_marker.failure is VideoFailure.WRONG_INTERFACE
        assert r.status_marker.error_message == self._REFUSAL.detail

    def test_a_retry_the_pin_now_allows_builds_the_input(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r = self._refused(monkeypatch)
        r.play()
        built = FakePipeline()
        FakeInput.create_pipeline_result = built
        monkeypatch.setattr(FakeInput, "_refusal", None)

        r._do_reconnect()

        assert r._pipeline is built
        assert r._state.is_placeholder_pipeline is False
        assert FakeState.PLAYING in built.state_changes

    def test_the_build_records_the_address_it_was_checked_against(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})
        FakeInput.create_pipeline_result = FakePipeline()

        r.create_pipeline()
        assert r.pinned_to == "198.51.100.10"

        r.release_source()
        assert r.pinned_to is None

    def test_a_pin_with_no_address_records_nothing_running(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """Its build is refused, so nothing runs: stopped, never a socket bound to no one address."""
        monkeypatch.setattr(receiver_mod, "get_iface_ipv4", lambda _iface: "")
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})
        FakeInput.create_pipeline_result = FakePipeline()

        r.create_pipeline()

        assert r.pinned_to is None

    @pytest.mark.parametrize("config", [{}, {"video_input_iface": ""}], ids=["absent", "blank"])
    def test_an_unpinned_build_records_no_address(
        self, fake_gst, fake_glib, fake_input_cls, config: dict[str, Any]
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1", **config})
        FakeInput.create_pipeline_result = FakePipeline()

        r.create_pipeline()

        assert r.pinned_to is None
        assert FakeInput.create_pipeline_call_count == 1

    def test_an_input_with_no_url_records_the_pin(self, fake_gst, fake_glib, fake_input_cls) -> None:
        """Nothing dials, but the network plane compares against this; left unset
        it would rebuild the input on every poll."""
        r = _make_receiver(input_config={"fake_source": "", "video_input_iface": "eth1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()

        r.play()

        assert r.status_marker.failure is VideoFailure.NOT_CONFIGURED
        assert r.pinned_to == "198.51.100.10"

    def test_an_unavailable_input_records_the_pin(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        monkeypatch.setattr(FakeInput, "_available", (False, "SDK missing"))
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()

        r.create_pipeline()

        assert r.pinned_to == "198.51.100.10"

    def test_releasing_for_a_down_pin_stops_the_input_and_says_why(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})
        pipeline = FakePipeline()
        FakeInput.create_pipeline_result = pipeline
        r.play()

        r.release_for_pin("eth1 has no address")

        assert FakeState.NULL in pipeline.state_changes
        assert r._pipeline is None
        assert fake_glib.timers == {}
        assert r.status_marker.failure is VideoFailure.INTERFACE_DOWN
        assert r.status_marker.error_message == "eth1 has no address"
        assert r.pinned_to is None

    def test_releasing_for_a_down_pin_never_shows_the_verdict_cleared(
        self, fake_gst, fake_glib, fake_input_cls
    ) -> None:
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})
        FakeInput.create_pipeline_result = FakePipeline()
        r.play()
        seen: list[VideoFailure] = []
        r.status_marker.add_callback(lambda _status, _name, _attempt, _error, failure: seen.append(failure))

        r.release_for_pin("eth1 has no address")

        assert seen == [VideoFailure.INTERFACE_DOWN]

    def test_a_refusal_names_the_source_it_refused(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        """The verdict reads "<source> is not reached through ...", so a source
        never dialled must not borrow the previous one's name."""
        r = self._refused(monkeypatch)
        r.status_marker.set_connecting("cam-0")
        r._input_config["fake_source"] = "cam-2"

        r.play()

        assert r.status_marker.source_name == "cam-2"

    def test_a_start_checks_the_pin_once(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        """Startup builds before it plays; the play must not check again."""
        r = self._refused(monkeypatch)
        monkeypatch.setattr(FakeInput, "preflight_calls", 0)

        r.create_pipeline()
        r.start()

        assert FakeInput.preflight_calls == 1
        assert [cb.__name__ for _delay, cb in fake_glib.timers.values()] == ["_do_reconnect"]

    def test_a_check_that_fails_for_another_reason_does_not_dial(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """An unchecked pin is not a pin: the input waits and retries rather than dial on any interface."""
        monkeypatch.setattr(FakeInput, "_refusal", OSError("Too many open files"))
        FakeInput.create_pipeline_result = FakePipeline()
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})

        r.play()

        assert FakeInput.create_pipeline_call_count == 0
        assert r.status_marker.error_message == "the interface pin could not be checked: Too many open files"
        assert [cb.__name__ for _delay, cb in fake_glib.timers.values()] == ["_do_reconnect"]

    def test_a_check_that_raises_leaves_the_build_to_report(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        """A URL the check cannot read must not escape startup; the element says what is wrong with it."""
        monkeypatch.setattr(FakeInput, "_refusal", ValueError("Invalid IPv6 URL"))
        FakeInput.create_pipeline_result = FakePipeline()
        r = _make_receiver(input_config={"fake_source": "cam-1", "video_input_iface": "eth1"})

        r.create_pipeline()

        assert FakeInput.create_pipeline_call_count == 1


# --------------------------------------------------------------------------- #
# A lost source that is announced again
# --------------------------------------------------------------------------- #


class TestReturningSource:
    """An input with a picker that gave up returns to its source once discovery announces it again."""

    @pytest.fixture
    def lost(self, unseen, fake_glib):
        """A source lost mid-show: it was showing video when it went away."""
        unseen._state.note_phase(ConnectionPhase.DECODING)
        self._give_up(unseen, fake_glib)
        return unseen

    @pytest.fixture
    def unseen(self, fake_gst, fake_glib, fake_input_cls, monkeypatch):
        """A source that went away before any of its video was seen; the picker opens."""
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(has_source_selection=True, has_source_discovery=True, discovery_interval=5.0),
        )
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(max_attempts=1, fallback_to_selection=True, connection_timeout=0),
        )
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._pipeline_assembler.create_hold_pipeline = lambda: FakePipeline()
        return r

    @staticmethod
    def _give_up(r, glib, *listed: str) -> None:
        """Run out of attempts; the discovery pass that follows lists *listed*."""
        r._state.reconnect_attempt = 1
        r._input.discover_results = [list(listed)]
        r._do_reconnect()
        assert r._state.is_placeholder_pipeline and r._input_config["fake_source"] == ""
        # The picker opens by itself only for a source whose video was never seen.
        assert r.source_selection_active is not r._state.video_seen
        glib.run_idles()

    @staticmethod
    def _announce(r, glib, *sources: str) -> None:
        r._input.discover_results = [list(sources)]
        r._do_discovery()
        glib.run_idles()

    def test_the_source_is_reconnected_once_announced_again(self, lost, fake_glib) -> None:
        FakeInput.create_pipeline_result = FakePipeline()
        self._announce(lost, fake_glib, "cam-2", "cam-1")
        assert lost.source_name == "cam-1"
        assert lost.source_selection_active is False
        assert lost._pipeline is FakeInput.create_pipeline_result

    def test_nothing_happens_while_it_stays_away(self, lost, fake_glib) -> None:
        self._announce(lost, fake_glib, "cam-2")
        assert lost.source_name == ""
        assert lost._state.is_placeholder_pipeline
        assert lost.source_selection_active is False

    def test_a_source_lost_mid_show_waits_on_its_last_picture(self, lost) -> None:
        assert lost.showing_last_frame is True
        assert lost._discovery_source_id is not None

    def test_its_return_is_the_same_source_so_another_loss_holds_the_picture_again(self, lost, fake_glib) -> None:
        FakeInput.create_pipeline_result = FakePipeline()
        self._announce(lost, fake_glib, "cam-1")
        assert lost.source_name == "cam-1"
        assert lost._state.video_seen is True
        self._give_up(lost, fake_glib)
        assert lost.showing_last_frame is True

    def test_a_picker_the_operator_opened_stays_open_when_the_source_is_given_up(self, unseen, fake_glib) -> None:
        unseen._state.note_phase(ConnectionPhase.DECODING)
        unseen.enter_source_selection()
        unseen._state.reconnect_attempt = 1
        unseen._do_reconnect()
        assert unseen.source_selection_active is True
        assert unseen.showing_last_frame is True

    def test_a_camera_on_its_default_device_is_built_again_on_the_heal_interval(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(has_source_selection=True, has_source_discovery=True, discovery_interval=5.0),
        )
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(max_attempts=1, fallback_to_selection=True, connection_timeout=0, heal_interval=5.0),
        )
        r = _make_receiver(input_config={"fake_source": ""})
        r._pipeline_assembler.create_hold_pipeline = lambda: FakePipeline()
        r._state.note_phase(ConnectionPhase.DECODING)
        r._state.reconnect_attempt = 1
        r._do_reconnect()
        assert r.source_selection_active is False
        assert r._discovery_source_id is None
        assert r._heal_source_id is not None
        builds = FakeInput.create_pipeline_call_count
        FakeInput.create_pipeline_result = FakePipeline()
        r._do_heal()
        assert FakeInput.create_pipeline_call_count == builds + 1

    def test_a_picker_the_operator_opened_is_not_closed_by_a_reconnect(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(FakeInput, "_capabilities", InputCapabilities(has_source_selection=True))
        monkeypatch.setattr(FakeInput, "_reconnect_policy", ReconnectPolicy(max_attempts=3, connection_timeout=0))
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._state.note_phase(ConnectionPhase.DECODING)
        r._schedule_reconnect("Stream stalled (no frames received)")
        r.enter_source_selection()
        builds = FakeInput.create_pipeline_call_count
        r._do_reconnect()
        assert r.source_selection_active is True
        assert FakeInput.create_pipeline_call_count == builds
        assert fake_glib.timers[r._state.reconnect_source_id] == (receiver_mod._PICKER_RECHECK_MS, r._do_reconnect)
        # A check that only waited on the name stays one.
        r._recheck_name()
        assert fake_glib.timers[r._state.reconnect_source_id] == (receiver_mod._PICKER_RECHECK_MS, r._recheck_name)
        r.exit_source_selection()
        FakeInput.create_pipeline_result = FakePipeline()
        r._do_reconnect()
        assert FakeInput.create_pipeline_call_count == builds + 1

    @pytest.mark.parametrize("held", [True, False])
    def test_closing_a_picker_over_a_held_picture_keeps_its_verdict(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, held: bool
    ) -> None:
        monkeypatch.setattr(FakeInput, "_capabilities", InputCapabilities(has_source_selection=True))
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        if held:
            r._state.note_phase(ConnectionPhase.DECODING)
        r._schedule_reconnect("Stream stalled (no frames received)", failure=VideoFailure.STALLED)
        r.enter_source_selection()
        r.exit_source_selection()
        status = r._status_marker.snapshot()
        assert status.failure == (VideoFailure.STALLED if held else VideoFailure.NONE)
        assert r.showing_last_frame is held

    def test_a_camera_picker_the_operator_opened_is_not_closed_by_the_heal(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(has_source_selection=True, has_source_discovery=True, discovery_interval=5.0),
        )
        monkeypatch.setattr(
            FakeInput,
            "_reconnect_policy",
            ReconnectPolicy(max_attempts=1, fallback_to_selection=True, connection_timeout=0, heal_interval=5.0),
        )
        r = _make_receiver(input_config={"fake_source": ""})
        r._pipeline_assembler.create_hold_pipeline = lambda: FakePipeline()
        r._state.note_phase(ConnectionPhase.DECODING)
        r._state.reconnect_attempt = 1
        r._do_reconnect()
        r.enter_source_selection()
        builds = FakeInput.create_pipeline_call_count
        r._do_heal()
        assert r.source_selection_active is True
        assert FakeInput.create_pipeline_call_count == builds
        assert r._heal_source_id is not None

    def test_a_moved_selection_in_the_open_picker_does_not_hold_it_back(self, lost, fake_glib) -> None:
        lost.enter_source_selection()
        self._announce(lost, fake_glib, "cam-2", "cam-3")
        lost.select_source_down()
        self._announce(lost, fake_glib, "cam-2", "cam-3", "cam-1")
        assert lost.source_name == "cam-1"
        assert lost.source_selection_active is False

    def test_closing_the_picker_keeps_the_wait_and_the_verdict(self, lost, fake_glib) -> None:
        lost.enter_source_selection()
        before = lost._status_marker.snapshot()
        lost.exit_source_selection()
        after = lost._status_marker.snapshot()
        assert after.error_message == before.error_message
        assert after.failure == before.failure
        assert lost._discovery_source_id in fake_glib.timers
        self._announce(lost, fake_glib, "cam-1")
        assert lost.source_name == "cam-1"

    def test_a_source_the_operator_picks_ends_the_wait(self, lost, fake_glib) -> None:
        lost.enter_source_selection()
        self._announce(lost, fake_glib, "cam-2")
        assert lost.confirm_source_selection() is True
        assert lost.source_name == "cam-2"
        assert lost._state.video_seen is False
        lost._state.set_placeholder_pipeline(True)  # cam-2 failed too: back on No Signal
        self._announce(lost, fake_glib, "cam-1", "cam-2")
        assert lost.source_name == "cam-2"

    def test_a_return_queued_before_the_operator_picked_is_dropped(self, lost, fake_glib) -> None:
        lost._input.discover_results = [["cam-1", "cam-2"]]
        lost._do_discovery()
        assert len(fake_glib.idles) == 1
        lost.set_source("cam-2")
        lost._state.set_placeholder_pipeline(True)
        fake_glib.run_idles()
        assert lost.source_name == "cam-2"

    def test_a_new_source_from_the_config_ends_the_wait(self, lost, fake_glib) -> None:
        lost.swap_input("fake", {"fake_source": ""})
        assert lost._state.video_seen is False
        # No source is left to wait for: the picker asks for one over black.
        assert lost.source_selection_active is True
        assert lost.showing_last_frame is False
        lost._state.set_placeholder_pipeline(True)
        self._announce(lost, fake_glib, "cam-1")
        assert lost.source_name == ""

    def test_a_running_pipeline_is_not_replaced(self, lost, fake_glib) -> None:
        lost._state.set_placeholder_pipeline(False)
        self._announce(lost, fake_glib, "cam-1")
        assert lost.source_name == ""

    def test_without_discovery_nothing_is_awaited(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        monkeypatch.setattr(FakeInput, "_capabilities", InputCapabilities(has_source_selection=True))
        monkeypatch.setattr(FakeInput, "_reconnect_policy", ReconnectPolicy(max_attempts=1, fallback_to_selection=True))
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._state.reconnect_attempt = 1
        r._do_reconnect()
        r.exit_source_selection()
        assert r._status_marker.snapshot().error_message == "Source selection cancelled"

    def test_closing_a_camera_picker_keeps_the_wait(self, lost, fake_glib, monkeypatch) -> None:
        # A camera names its default device when none is set, so its label is never empty.
        monkeypatch.setattr(FakeInput, "get_source_label", classmethod(lambda cls, config: "Camera (1080p@30)"))
        lost.enter_source_selection()
        before = lost._status_marker.snapshot()
        lost.exit_source_selection()
        assert lost._state.reconnect_source_id is None
        assert lost._status_marker.snapshot().error_message == before.error_message
        self._announce(lost, fake_glib, "cam-1")
        assert lost._input_config["fake_source"] == "cam-1"

    def test_giving_up_again_keeps_the_name(self, lost, fake_glib) -> None:
        self._give_up(lost, fake_glib)
        self._announce(lost, fake_glib, "cam-1")
        assert lost.source_name == "cam-1"

    def test_a_source_back_before_the_give_up_returns_on_the_first_pass(self, lost, fake_glib) -> None:
        FakeInput.create_pipeline_result = FakePipeline()
        self._announce(lost, fake_glib, "cam-1")
        lost._handle_video_connected()
        self._give_up(lost, fake_glib, "cam-1")
        assert lost.source_name == "cam-1"
        assert lost.source_selection_active is False

    def test_a_listed_source_that_sent_no_video_is_tried_again_after_a_hold(self, unseen, fake_glib) -> None:
        FakeInput.create_pipeline_result = FakePipeline()
        self._give_up(unseen, fake_glib)
        self._announce(unseen, fake_glib, "cam-1")
        assert unseen.source_name == "cam-1"
        # Announced but sending nothing: the picker stays up for a while before the next try.
        self._give_up(unseen, fake_glib, "cam-1")
        for _ in range(receiver_mod._LISTED_RETRY_PASSES - 1):
            self._announce(unseen, fake_glib, "cam-1")
        assert unseen.source_name == ""
        assert unseen.source_selection_active is True
        self._announce(unseen, fake_glib, "cam-1")
        assert unseen.source_name == "cam-1"

    def test_a_source_lost_mid_show_and_back_without_video_is_tried_again_after_a_hold(self, lost, fake_glib) -> None:
        FakeInput.create_pipeline_result = FakePipeline()
        self._announce(lost, fake_glib, "cam-1")
        assert lost.source_name == "cam-1"
        self._give_up(lost, fake_glib, "cam-1")
        for _ in range(receiver_mod._LISTED_RETRY_PASSES - 1):
            self._announce(lost, fake_glib, "cam-1")
        assert lost.source_name == ""
        assert lost.showing_last_frame is True
        self._announce(lost, fake_glib, "cam-1")
        assert lost.source_name == "cam-1"

    def test_a_first_frame_while_its_return_starts_lets_the_next_loss_return_at_once(self, lost, fake_glib) -> None:
        pipeline = FakeInput.create_pipeline_result = FakePipeline()
        set_state = pipeline.set_state

        def first_frame_on_play(state: str) -> str:
            if state == FakeState.PLAYING:
                lost._handle_video_connected()
            return set_state(state)

        pipeline.set_state = first_frame_on_play
        self._announce(lost, fake_glib, "cam-1")
        self._give_up(lost, fake_glib, "cam-1")
        assert lost.source_name == "cam-1"

    def test_a_source_the_operator_picks_again_is_not_held_back(self, lost, fake_glib) -> None:
        FakeInput.create_pipeline_result = FakePipeline()
        self._announce(lost, fake_glib, "cam-1")
        lost.set_source("cam-1")
        self._give_up(lost, fake_glib, "cam-1")
        assert lost.source_name == "cam-1"

    def test_a_rebuild_while_it_is_awaited_opens_no_picker_and_keeps_the_verdict(self, lost) -> None:
        before = lost._status_marker.snapshot()
        lost.play()
        after = lost._status_marker.snapshot()
        assert lost.source_selection_active is False
        assert (after.error_message, after.failure) == (before.error_message, before.failure)
        assert lost.showing_last_frame is True

    def test_a_rebuild_while_a_new_source_is_awaited_keeps_the_held_picture(self, lost, fake_glib) -> None:
        FakeInput.create_pipeline_result = FakePipeline()
        lost.set_source("cam-2")
        self._give_up(lost, fake_glib)
        assert lost.awaiting_new_source is True
        before = lost._status_marker.snapshot()
        lost.play()
        after = lost._status_marker.snapshot()
        assert (after.error_message, after.failure) == (before.error_message, before.failure)
        assert lost.awaiting_new_source is True

    def test_a_rebuild_while_a_source_never_seen_is_awaited_opens_the_picker(self, unseen, fake_glib) -> None:
        self._give_up(unseen, fake_glib)
        unseen.exit_source_selection()
        unseen.play()
        assert unseen.source_selection_active is True

    def test_a_source_that_sent_no_video_returns_once_announced_again(self, unseen, fake_glib) -> None:
        FakeInput.create_pipeline_result = FakePipeline()
        self._give_up(unseen, fake_glib)
        self._announce(unseen, fake_glib, "cam-1")
        self._give_up(unseen, fake_glib, "cam-1")
        self._announce(unseen, fake_glib, "cam-2")
        assert unseen.source_name == ""
        self._announce(unseen, fake_glib, "cam-1")
        assert unseen.source_name == "cam-1"
        assert unseen.showing_last_frame is False

    @pytest.mark.parametrize(
        "end",
        [
            pytest.param(lambda r: r.release_source("Camera released"), id="release_source"),
            pytest.param(lambda r: r.stop(), id="stop"),
        ],
    )
    def test_a_return_queued_before_the_source_was_released_is_dropped(self, lost, fake_glib, end) -> None:
        lost._input.discover_results = [["cam-1"]]
        lost._do_discovery()
        assert len(fake_glib.idles) == 1
        end(lost)
        lost._state.set_placeholder_pipeline(True)
        builds = FakeInput.create_pipeline_call_count
        fake_glib.run_idles()
        assert FakeInput.create_pipeline_call_count == builds
        assert lost._input_config["fake_source"] == ""


class TestARememberedDeviceThatIsAbsent:
    """An input with a picker whose remembered device is absent builds nothing
    and retries, like a refused pin, rather than standing still or opening another."""

    _ABSENT = PinRefusal(VideoFailure.STREAM_NOT_FOUND, "no camera with unique ID 0x14100000 is connected")

    @pytest.fixture
    def absent(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> receiver_mod.GstNativeSinkReceiver:
        monkeypatch.setattr(
            FakeInput,
            "_capabilities",
            InputCapabilities(has_source_selection=True, has_source_discovery=True, discovery_interval=5.0),
        )
        monkeypatch.setattr(FakeInput, "_refusal", self._ABSENT)
        monkeypatch.setattr(threading, "Thread", _SyncSwapThread)
        r = _make_receiver(input_config={"fake_source": "Capture Card (1920x1080@30)"})
        r._pipeline_assembler.create_placeholder_pipeline = FakePipeline
        return r

    def test_play_builds_nothing_and_retries(self, absent, fake_glib) -> None:
        absent.play()

        assert FakeInput.create_pipeline_call_count == 0
        assert absent._pipeline is None
        assert [cb.__name__ for _delay, cb in fake_glib.timers.values()] == ["_do_reconnect"]
        assert absent.status_marker.failure is VideoFailure.STREAM_NOT_FOUND
        assert absent.status_marker.source_name == "Capture Card (1920x1080@30)"
        assert absent.source_selection_active is False

    def test_a_start_checks_once(self, absent, fake_glib, monkeypatch) -> None:
        monkeypatch.setattr(FakeInput, "preflight_calls", 0)

        absent.create_pipeline()
        absent.start()

        assert FakeInput.preflight_calls == 1
        assert [cb.__name__ for _delay, cb in fake_glib.timers.values()] == ["_do_reconnect"]

    def test_the_device_returning_is_picked_up(self, absent, monkeypatch) -> None:
        absent.play()
        built = FakePipeline()
        FakeInput.create_pipeline_result = built
        monkeypatch.setattr(FakeInput, "_refusal", None)

        absent._do_reconnect()

        assert absent._pipeline is built
        assert FakeState.PLAYING in built.state_changes

    def test_retries_that_run_out_hand_over_to_the_picker(self, absent, fake_glib) -> None:
        absent.play()
        for _ in range(FakeInput._reconnect_policy.max_attempts):
            fake_glib.timers.clear()
            absent._do_reconnect()

        assert absent.source_selection_active is True
        assert absent.status_marker.failure is VideoFailure.STREAM_NOT_FOUND
        assert FakeInput.create_pipeline_call_count == 0

    def _usb_camera(self, monkeypatch, listing) -> tuple[receiver_mod.GstNativeSinkReceiver, list[Any]]:  # noqa: ANN001
        """The real macOS USB camera input, built from a config that remembers a capture card."""
        from openfollow.configuration import AppConfig
        from openfollow.video.inputs import avf

        monkeypatch.setattr(avf.AvfInput, "is_available", classmethod(lambda _cls: (True, "")))
        monkeypatch.setattr(avf, "_list_avf_devices", listing)
        monkeypatch.setattr(avf, "_camera_names", {})
        monkeypatch.setattr(receiver_mod, "get_input_class", lambda _input_id: avf.AvfInput)
        built: list[Any] = []
        monkeypatch.setattr(avf.AvfInput, "create_pipeline", lambda *args, **kwargs: built.append(args))
        cfg = AppConfig(video_source_type="avf", avf_unique_id="0x14100000")
        r = receiver_mod.GstNativeSinkReceiver(source_type="avf", input_config=avf.AvfInput.runtime_config(cfg))
        return r, built

    def test_a_usb_camera_missing_since_startup_is_reported_not_replaced(
        self, fake_gst, fake_glib, monkeypatch
    ) -> None:
        """The capture card is reported as not found; the laptop camera is never opened in its place."""
        from openfollow.runtime.overlay_layout import format_source_text
        from openfollow.video.failure import SourceKind, failure_sentence

        r, built = self._usb_camera(
            monkeypatch, lambda: [{"unique_id": "47B4B64B", "name": "FaceTime HD Camera", "index": "0"}]
        )

        r.create_pipeline()
        r.start()

        assert built == []
        status = r.status_marker.snapshot()
        assert status.failure is VideoFailure.STREAM_NOT_FOUND
        assert failure_sentence(status.failure, where=status.source_name, kind=SourceKind.LOCAL) == (
            "0x14100000 (1920x1080@30) was not found."
        )
        assert format_source_text("avf", r.source_name) == "AVF: 0x14100000 (1920x1080@30)"

    def test_a_camera_list_that_cannot_be_read_is_not_reported_as_a_missing_camera(
        self, fake_gst, fake_glib, monkeypatch, caplog
    ) -> None:
        def _broken() -> list[dict[str, str]]:
            raise RuntimeError("the device monitor did not start")

        r, built = self._usb_camera(monkeypatch, _broken)

        with caplog.at_level(logging.WARNING):
            r.create_pipeline()
            r.start()

        assert built == []
        status = r.status_marker.snapshot()
        assert status.failure is VideoFailure.UNKNOWN
        assert status.error_message == "the camera list could not be read: the device monitor did not start"
        assert "the camera list could not be read" in caplog.text
        assert [cb.__name__ for _delay, cb in fake_glib.timers.values()] == ["_do_reconnect"]

    def test_a_connected_camera_the_system_denies_reads_as_access_by_name(
        self, fake_gst, fake_glib, monkeypatch
    ) -> None:
        """Listing works while camera access is denied, so the build goes ahead
        and the element's refusal names the camera, not "not found"."""
        from openfollow.video.failure import SourceKind, failure_sentence
        from openfollow.video.inputs import avf

        class _Err:
            message = "Device video access permission has been explicitly denied before"
            domain = RESOURCE_DOMAIN
            code = RESOURCE_NOT_AUTHORIZED

        class _Msg:
            def parse_error(self) -> tuple[_Err, str]:
                return _Err(), "Authorization status: 2"

        r, _built = self._usb_camera(
            monkeypatch, lambda: [{"unique_id": "0x14100000", "name": "Capture Card", "index": "0"}]
        )
        avf._camera_names["0x14100000"] = "Capture Card"  # the real listing records the name it lists
        refusing = FakePipeline(
            set_state_returns={FakeState.PLAYING: FakeStateChangeReturn.FAILURE}, bus=FakeBus(pop_message=_Msg())
        )
        monkeypatch.setattr(avf.AvfInput, "create_pipeline", lambda *args, **kwargs: refusing)

        r.create_pipeline()
        r.start()

        status = r.status_marker.snapshot()
        assert status.failure is VideoFailure.ACCESS_DENIED
        assert failure_sentence(status.failure, where=status.source_name, kind=SourceKind.LOCAL) == (
            "This station was denied access to Capture Card (1920x1080@30)."
        )


# --------------------------------------------------------------------------- #
# Source limits
# --------------------------------------------------------------------------- #

_UHD = "video/x-raw, format=(string)NV12, width=(int)3840, height=(int)2160"
_FHD = "video/x-raw, width=(int)1920, height=(int)1080"


def _caps_info(caps: str | None) -> SimpleNamespace:
    event = SimpleNamespace(type=FakeEventType.CAPS, parse_caps=lambda: FakeCaps(caps) if caps is not None else None)
    return SimpleNamespace(get_event=lambda: event)


def _metered_pipeline() -> tuple[FakePipeline, FakeElement]:
    queue = FakeElement(name="post_queue")
    return FakePipeline(elements={"shared_videosink": FakeElement("shared_videosink"), "post_queue": queue}), queue


class TestTheSourceIsMeasuredAgainstItsLimits:
    """The frames that arrive are counted on the plugin's first frame-dropping
    queue, per attempt, and never the placeholder's."""

    @pytest.fixture
    def clock(self, monkeypatch) -> list[float]:
        now = [1000.0]
        monkeypatch.setattr(receiver_mod, "FrameMeter", lambda: FrameMeter(clock=lambda: now[0]))
        return now

    def _build(self, monkeypatch, name: str | None = "post_queue") -> tuple[Any, FakePad]:
        monkeypatch.setattr(FakeInput, "frame_meter_element_name", name, raising=False)
        pipeline, queue = _metered_pipeline()
        FakeInput.create_pipeline_result = pipeline
        r = _make_receiver(input_config={"fake_source": "cam-1"})
        r.create_pipeline()
        return r, queue.get_static_pad("sink")

    @staticmethod
    def _probe(pad: FakePad, kind: str) -> Callable:
        (callback,) = [cb for probe_type, cb in pad.probes if probe_type == kind]
        return callback

    def _deliver(self, pad: FakePad, clock: list[float], caps: str, fps: float, seconds: float) -> None:
        self._probe(pad, FakePadProbeType.EVENT_DOWNSTREAM)(pad, _caps_info(caps))
        frame = self._probe(pad, FakePadProbeType.BUFFER)
        start = clock[0]
        for i in range(int(fps * seconds)):
            clock[0] = start + i / fps
            assert frame(pad, object()) == FakePadProbeReturn.OK

    def test_the_metered_queue_carries_a_caps_and_a_frame_probe(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        _r, pad = self._build(monkeypatch)
        assert sorted(kind for kind, _cb in pad.probes) == [FakePadProbeType.BUFFER, FakePadProbeType.EVENT_DOWNSTREAM]

    def test_nothing_is_read_before_a_frame(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        r, _pad = self._build(monkeypatch)
        assert r.source_limits is None

    def test_an_oversized_frame_is_named(self, fake_gst, fake_glib, fake_input_cls, monkeypatch, clock) -> None:
        r, pad = self._build(monkeypatch)
        self._deliver(pad, clock, _UHD, 30.0, 1.0)
        assert r.source_limits is not None
        assert r.source_limits.over == (OverLimit.RESOLUTION,)
        assert (r.source_limits.width, r.source_limits.height) == (3840, 2160)

    def test_the_arrival_rate_is_judged_not_the_declared_one(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, clock
    ) -> None:
        r, pad = self._build(monkeypatch)
        self._deliver(pad, clock, _FHD + ", framerate=(fraction)0/1", 60.0, 12.0)
        assert r.source_limits is not None
        assert r.source_limits.over == (OverLimit.FRAME_RATE,)
        assert r.source_limits.fps == pytest.approx(60.0, abs=0.01)

    def test_a_portrait_feed_at_thirty_reads_within(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, clock
    ) -> None:
        r, pad = self._build(monkeypatch)
        self._deliver(pad, clock, "video/x-raw, width=(int)1080, height=(int)1920", 30.0, 12.0)
        assert r.source_limits is not None and r.source_limits.over == ()

    @pytest.mark.parametrize(
        "info",
        [
            pytest.param(SimpleNamespace(get_event=lambda: None), id="no-event"),
            pytest.param(SimpleNamespace(get_event=lambda: SimpleNamespace(type=FakeEventType.OTHER)), id="not-caps"),
            pytest.param(_caps_info(None), id="no-caps"),
            pytest.param(_caps_info("video/x-raw, format=(string)I420"), id="no-size"),
        ],
    )
    def test_an_event_without_a_size_leaves_it_unknown(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, clock, info
    ) -> None:
        r, pad = self._build(monkeypatch)
        assert self._probe(pad, FakePadProbeType.EVENT_DOWNSTREAM)(pad, info) == FakePadProbeReturn.OK
        self._probe(pad, FakePadProbeType.BUFFER)(pad, object())
        assert r.source_limits is not None
        assert (r.source_limits.width, r.source_limits.height, r.source_limits.over) == (0, 0, ())

    def test_the_placeholder_is_never_measured(self, fake_gst, fake_glib, fake_input_cls, monkeypatch, clock) -> None:
        r, pad = self._build(monkeypatch)
        self._deliver(pad, clock, _UHD, 30.0, 1.0)
        r._pipeline_assembler.create_placeholder_pipeline = lambda: FakePipeline()
        r._create_placeholder_pipeline()
        assert r.source_limits is None
        # A late frame of the old pipeline does not bring it back.
        self._deliver(pad, clock, _UHD, 30.0, 1.0)
        assert r.source_limits is None

    def test_dropping_the_display_measures_afresh(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch, clock
    ) -> None:
        monkeypatch.setattr(receiver_mod.threading, "Thread", _SyncSwapThread)
        monkeypatch.setattr(FakeInput, "frame_meter_element_name", "post_queue", raising=False)
        display = SimpleNamespace(
            sink=FakeElement("shared_videosink"),
            widget="GL area",
            release_frames=lambda: None,
            accept_frames=lambda: None,
        )
        pipeline, queue = _metered_pipeline()
        FakeInput.create_pipeline_result = pipeline
        r = receiver_mod.GstNativeSinkReceiver(
            source_type="fake", input_config={"fake_source": "cam-1"}, display=display
        )
        monkeypatch.setattr(r, "_select_sink_name", lambda: "gtksink")
        r.create_pipeline()
        self._deliver(queue.get_static_pad("sink"), clock, _UHD, 30.0, 1.0)
        assert r.source_limits is not None

        FakeInput.create_pipeline_result = FakePipeline(elements={"shared_videosink": FakeElement("shared_videosink")})
        r.drop_display()
        assert r.source_limits is None

    def test_a_reconnect_measures_afresh(self, fake_gst, fake_glib, fake_input_cls, monkeypatch, clock) -> None:
        r, old_pad = self._build(monkeypatch)
        self._deliver(old_pad, clock, _UHD, 30.0, 1.0)
        r._schedule_reconnect("Stream stalled")
        assert r.source_limits is None

        pipeline, queue = _metered_pipeline()
        FakeInput.create_pipeline_result = pipeline
        r.create_pipeline()
        # The old pipeline's probe writes only to its own meter.
        self._deliver(old_pad, clock, _UHD, 30.0, 1.0)
        assert r.source_limits is None
        self._deliver(queue.get_static_pad("sink"), clock, _FHD, 30.0, 1.0)
        assert r.source_limits is not None and r.source_limits.over == ()

    def test_a_source_change_clears_the_verdict(self, fake_gst, fake_glib, fake_input_cls, monkeypatch, clock) -> None:
        monkeypatch.setattr(receiver_mod.threading, "Thread", _SyncSwapThread)
        r, pad = self._build(monkeypatch)
        self._deliver(pad, clock, _UHD, 30.0, 1.0)
        FakeInput.create_pipeline_result = FakePipeline(elements={"shared_videosink": FakeElement("shared_videosink")})
        r.set_source("cam-2")
        assert r.source_limits is None

    def test_an_input_that_declares_no_queue_is_not_measured(
        self, fake_gst, fake_glib, fake_input_cls, monkeypatch
    ) -> None:
        r, pad = self._build(monkeypatch, name=None)
        assert pad.probes == []
        assert r.source_limits is None

    def test_a_missing_queue_is_survivable(self, fake_gst, fake_glib, fake_input_cls, monkeypatch) -> None:
        r, pad = self._build(monkeypatch, name="absent_queue")
        assert pad.probes == []
        assert r.source_limits is None
        assert r._pipeline is not None


class TestCapsDimensions:
    @pytest.mark.parametrize(
        ("caps", "expected"),
        [
            ("video/x-raw, format=(string)I420, width=(int)1920, height=(int)1080", (1920, 1080)),
            ("video/x-raw,width=3840,height=2160", (3840, 2160)),
            ("image/jpeg, width=(int)1280, height=(int)720, framerate=(fraction)30/1", (1280, 720)),
            ("video/x-raw(memory:DMABuf), height=(int)1920, width=(int)1080", (1080, 1920)),
            ("video/x-raw, width=(int)1920", None),
            ("video/x-raw, height=(int)1080", None),
            ("video/x-raw, width=(int)0, height=(int)1080", None),
            ("video/x-raw, max-width=(int)1920, height=(int)1080", None),
            ("", None),
            ("ANY", None),
        ],
    )
    def test_it_reads_both_sides_or_nothing(self, caps: str, expected: tuple[int, int] | None) -> None:
        assert receiver_mod._caps_dimensions(caps) == expected


class TestThePictureIsCorrectedBehindTheRealInput:
    """The real RTSP input's orientation reaches the pipeline it builds, and a saved change rebuilds it."""

    @pytest.fixture
    def receiver(self, fake_gst, fake_glib, monkeypatch: pytest.MonkeyPatch) -> receiver_mod.GstNativeSinkReceiver:
        from gi.repository import Gst  # noqa: F401 - loads the attribute patched below

        plugin_gst = shared_fake_gst.make_fake_gst()
        plugin_gst.Pipeline = SimpleNamespace(new=_PlayablePipeline)
        monkeypatch.setattr("gi.repository.Gst", plugin_gst)
        monkeypatch.setattr(receiver_mod, "get_input_class", lambda input_id: RtspInput if input_id == "rtsp" else None)
        return receiver_mod.GstNativeSinkReceiver(
            source_type="rtsp",
            input_config={"rtsp_url": "rtsp://192.0.2.20:554/stream1", "rtsp_orientation": "rotate_180"},
            reconnect_delay=0.2,
        )

    def test_the_inputs_orientation_flips_the_picture(self, receiver) -> None:
        receiver.play()
        flip = receiver._pipeline.get_by_name("orientation_flip")
        assert flip is not None
        assert flip.properties["method"] == "rotate-180"

    def test_it_reports_the_orientation_it_is_built_with(self, receiver) -> None:
        assert receiver.picture_orientation == "rotate_180"
        receiver.swap_input("rtsp", {"rtsp_url": "rtsp://192.0.2.20:554/stream1"})
        assert receiver.picture_orientation == "normal"
        receiver.swap_input(
            "rtsp", {"rtsp_url": "rtsp://192.0.2.20:554/stream1", "rtsp_orientation": "mirror_vertical"}
        )
        assert receiver.picture_orientation == "mirror_vertical"

    def test_an_input_without_an_orientation_reports_normal(self, fake_gst, fake_glib, fake_input_cls) -> None:
        assert _make_receiver(input_config={"fake_orientation": "rotate_180"}).picture_orientation == "normal"

    def test_a_saved_normal_orientation_takes_the_flip_out(self, receiver) -> None:
        receiver.play()
        receiver.swap_input("rtsp", {"rtsp_url": "rtsp://192.0.2.20:554/stream1", "rtsp_orientation": "normal"})
        assert receiver._pipeline.get_by_name("rtspsrc") is not None
        assert receiver._pipeline.get_by_name("orientation_flip") is None
