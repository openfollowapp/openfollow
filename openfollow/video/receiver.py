# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""GStreamer receiver ending in a shared video sink: gtksink, or the GL display's own."""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol, cast

from openfollow.net_utils import get_iface_ipv4
from openfollow.picture_orientation import DEFAULT_ORIENTATION
from openfollow.runtime import free_memory
from openfollow.runtime.receiver_bus import BusError, ReceiverBusHandler
from openfollow.runtime.receiver_pipeline import ReceiverPipelineAssembler
from openfollow.runtime.receiver_state import ReceiverStateMachine
from openfollow.video.connection_status import NdiStatusMarker
from openfollow.video.failure import ConnectionPhase, SourceKind, VideoFailure, classify_failure
from openfollow.video.inputs import get_input_class
from openfollow.video.inputs._base import InputCapabilities, ReconnectPolicy
from openfollow.video.inputs._pin import PinRefusal, config_pin
from openfollow.video.source_limits import FrameMeter, SourceReading

if TYPE_CHECKING:
    from openfollow.video.detection import PersonDetector
    from openfollow.video.inputs._base import VideoInputBase
    from openfollow.video.overlay import CairoOverlayRenderer
    from openfollow.video.preview import PreviewProvider, SnapshotProvider

try:
    import gi

    gi.require_version("Gst", "1.0")
    gi.require_version("GstApp", "1.0")
    from gi.repository import GLib, Gst, GstApp  # noqa: F401
except Exception:  # pragma: no cover - depends on system gstreamer bindings
    Gst = None
    GLib = None

logger = logging.getLogger(__name__)

# Timeout passed to ``pipeline.get_state()`` inside the swap worker thread
# (nanoseconds). Must be long enough for a healthy NULL transition to
# complete; if exceeded the thread stays alive past ``t.join(2.0)`` and
# ``swap_input`` raises ``PipelineStuckError``.
_NULL_CONFIRM_TIMEOUT_NS: int = 2_000_000_000  # 2 s in nanoseconds

# How many discovery passes may list an awaited source that sent no video before
# it is tried again: about 30 s at the 5 s interval, so the picker stays usable.
_LISTED_RETRY_PASSES = 6
# How often a reconnect due while the operator's picker is open looks again.
_PICKER_RECHECK_MS = 1000


def gst_runtime_available() -> bool:
    return Gst is not None


class RecordingHook(Protocol):
    """What the receiver tells a recording; every call is on the GTK main loop."""

    def pipeline_built(
        self, pipeline: Any, tee: Any
    ) -> None: ...  # pragma: no cover - Protocol method body, never executed

    def pipeline_closing(self) -> None: ...  # pragma: no cover - Protocol method body, never executed

    def owns(self, element: Any) -> bool: ...  # pragma: no cover - Protocol method body, never executed

    def branch_error(self, text: str) -> None: ...  # pragma: no cover - Protocol method body, never executed


class PipelineStuckError(OSError):
    """Pipeline NULL transition/discovery stuck (timeout exceeded).

    Do NOT rollback – old pipeline still owns gtksink. Keep receiver
    attached and revert config; retry or restart to resolve.
    """


# Backward-compat shim – callers that import ``discover_sources`` from here
# (e.g. the ``/ndi/sources`` web route) will continue to work.
def discover_sources(timeout: float = 0.1) -> list[str]:  # noqa: D401
    """Scan for available NDI sources (delegates to the NDI plugin)."""
    cls = get_input_class("ndi")
    if cls is None:
        return []
    return cls.discover_sources(timeout=timeout)


class GstNativeSinkReceiver:
    """Displays video via GStreamer gtksink with Cairo overlay.

    Satisfies the ``VideoReceiver`` protocol.  Delegates protocol-specific
    work to the active :class:`VideoInputBase` plugin.
    """

    def __init__(
        self,
        source_type: str = "ndi",
        input_config: dict[str, Any] | None = None,
        reconnect_delay: float = 1.0,
        overlay_renderer: CairoOverlayRenderer | None = None,
        on_widget_changed: Callable[..., Any] | None = None,
        on_source_picked: Callable[[str, str], None] | None = None,
        detector: PersonDetector | None = None,
        preview_provider: PreviewProvider | None = None,
        snapshot_provider: SnapshotProvider | None = None,
        stall_timeout: float | None = None,
        heal_interval: float | None = None,
        iface_name: Callable[[str], str] | None = None,
        display: Any = None,
    ) -> None:
        # A GL display brings its own sink and widget in place of gtksink.
        self._display = display
        self._recorder: RecordingHook | None = None
        # Resolve the active video input plugin
        input_cls = get_input_class(source_type)
        if input_cls is None:
            raise ValueError(f"Unknown video input type: {source_type!r}")

        # User overrides for the recovery timers (from AppConfig). ``None``
        # keeps the per-plugin policy default. Stored so they survive a
        # ``swap_input`` (which re-reads the new plugin's policy).
        self._stall_timeout_override = stall_timeout
        self._heal_interval_override = heal_interval

        self._input: VideoInputBase = input_cls()
        self._input_caps: InputCapabilities = input_cls.capabilities()
        self._reconnect_policy: ReconnectPolicy = input_cls.reconnect_policy()
        self._apply_policy_overrides()
        self._source_type = source_type
        self._input_config: dict[str, Any] = input_config or {}
        # source_name's label, keyed on (pipeline builds, input class, config copy).
        self._pipeline_builds = 0
        self._source_label: tuple[tuple[int, type, dict[str, Any]], str] | None = None

        self._on_source_picked = on_source_picked
        self._reconnect_delay = max(0.1, reconnect_delay)
        self._state = ReceiverStateMachine(reconnect_delay=self._reconnect_delay)
        self._overlay_renderer = overlay_renderer
        self._on_widget_changed = on_widget_changed
        self._detector = detector
        self._preview_provider = preview_provider
        self._snapshot_provider = snapshot_provider
        if snapshot_provider is not None:
            snapshot_provider.clear_cache(self.picture_orientation)

        self._pipeline = None
        self._discovery_source_id: int | None = None
        self._heal_source_id: int | None = None
        # Parked on the placeholder by the reconnect fallback, which a heal brings back from.
        self._parked = False
        self._watchdog_source_id: int | None = None
        # The streaming thread arms the watchdog on the first frame while a save may re-arm it here.
        self._watchdog_lock = threading.RLock()
        # Monotonic timestamp of the last decoded frame seen at the sink,
        # written by the BUFFER pad probe (streaming thread) and read by the
        # silent-stall watchdog (main thread). 0.0 until the first frame.
        self._last_frame_monotonic: float = 0.0
        # When the running attempt's first frame arrived; None before it.
        self._video_since: float | None = None
        # This attempt's frames against the source limits. A new attempt gets a
        # new meter, so an old pipeline's late probe only writes to its own.
        self._frame_meter: FrameMeter | None = None

        # Source discovery and selection
        self._discovered_sources: list[str] = []
        self._selected_source_index: int = 0
        self._discovery_thread: threading.Thread | None = None
        self._discovery_lock = threading.Lock()
        # The configured source an input with a picker gave up on: reconnected
        # by itself once discovery announces it again, until another is picked.
        self._awaited_source = ""
        # Listed passes to let by before returning to it; a pass that does not list it clears them.
        self._passes_before_return = 0
        # Reconnected on its return and no frame since: held back again like a source never seen.
        self._back_without_video = False
        # Why the last build was refused under the interface pin, if it was.
        self._pin_refusal: PinRefusal | None = None
        # How a refusal names the pinned interface: "Lighting (eth1)" when labelled.
        self._iface_name: Callable[[str], str] = iface_name or str
        # The pinned interface's address the input was last checked against.
        self._pinned_to: str | None = None
        self._discovery_running = False

        # Status tracking for UI feedback
        self._status_marker = NdiStatusMarker()
        source_label = self._input.get_source_label(self._input_config)
        if not source_label:
            self._status_marker.set_disconnected(
                f"No {self._input.display_name} source configured", failure=VideoFailure.NOT_CONFIGURED
            )
        else:
            self._status_marker.set_disconnected()

        # Shared sink created lazily
        self._shared_sink = None
        # Told of every frame that reaches the display sink, from its streaming thread.
        self._display_frame_listener: Callable[[], None] | None = None
        # Handed each source frame reaching the display sink, with its caps, only while set.
        self._frame_listener: Callable[[Any, Any], None] | None = None
        # The gtksink is shared across pipeline rebuilds, and pad probes live
        # on its (persistent) sink pad – so attach them exactly once. Without
        # this guard every reconnect/heal rebuild would stack another pair of
        # probes, multiplying per-buffer/CAPS callbacks over a long run.
        self._sink_probes_added = False
        self._pipeline_assembler = ReceiverPipelineAssembler(
            gst=Gst,
            logger=logger,
            overlay_renderer=self._overlay_renderer,
            detector=self._detector,
            prepare_sink=self._prepare_sink,
            preview_provider=self._preview_provider,
            snapshot_provider=self._snapshot_provider,
        )
        self._bus_handler = ReceiverBusHandler(
            gst=Gst,
            logger=logger,
            get_pipeline=lambda: self._pipeline,
            on_async_done=self._handle_bus_async_done,
            on_error=self._handle_bus_error,
            on_eos=self._handle_bus_eos,
            on_segment_done=self._handle_bus_segment_done,
            is_placeholder_pipeline=lambda: self._state.is_placeholder_pipeline,
            get_input_display_name=lambda: self._input.display_name,
        )

    # -- Plugin-driven properties ---------------------------------------------

    @property
    def picture_orientation(self) -> str:
        """The picture orientation the input in use is built with."""
        name = self._input.orientation_field_name()
        return str(self._input_config.get(name) or DEFAULT_ORIENTATION) if name else DEFAULT_ORIENTATION

    @property
    def has_source_selection(self) -> bool:
        """Whether the active input supports source selection."""
        return self._input_caps.has_source_selection

    @property
    def source_selection_hotkey(self) -> str:
        """Keyboard shortcut to enter source selection (empty = none)."""
        return self._input_caps.hotkey

    @property
    def source_selection_title(self) -> str:
        """Title for the source-selection overlay."""
        return self._input_caps.selection_title

    # -- Shared sink management -----------------------------------------------

    def _create_shared_sink(self) -> Any:
        """The sink every pipeline ends in, the GL display's or a gtksink, watched for the frames reaching it."""
        Gst.init(None)
        sink = self._display.sink if self._display is not None else self._create_platform_sink()
        if sink is not None:
            sink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._on_display_frame)
        return sink

    def _create_platform_sink(self) -> Any:
        sink_name = self._select_sink_name()
        if sink_name is None:
            logger.error("No embeddable video sink available")
            return None

        sink = Gst.ElementFactory.make(sink_name, "shared_videosink")
        if sink is None:
            logger.error("Failed to create %s video sink", sink_name)
            return None

        try:
            sink.set_property("sync", False)
        except Exception:
            pass

        logger.info("Created shared %s element for all pipelines", sink_name)
        return sink

    def set_display_frame_listener(self, listener: Callable[[], None] | None) -> None:
        """Call ``listener`` (from the sink's streaming thread) for each frame that reaches the display."""
        self._display_frame_listener = listener

    def set_frame_listener(self, listener: Callable[[Any, Any], None] | None) -> None:
        """Hand ``listener`` (on the sink's streaming thread) each source frame's buffer and caps; None stops.

        The No Signal placeholder's frames are not handed over.
        """
        self._frame_listener = listener

    def _on_display_frame(self, pad: Any, info: Any) -> Any:
        listener = self._display_frame_listener
        if listener is not None:
            listener()
        frames = self._frame_listener
        if frames is not None and not self._state.is_placeholder_pipeline:
            frames(info.get_buffer(), pad.get_current_caps())
        return Gst.PadProbeReturn.OK

    def _get_shared_sink(self) -> Any:
        """Get the shared sink, creating it if needed."""
        if self._shared_sink is None:
            self._shared_sink = self._create_shared_sink()
        return self._shared_sink

    def _prepare_sink(self) -> Any:
        """Detach the shared sink from any previous pipeline and return it."""
        sink = self._get_shared_sink()
        if sink is None:
            return None
        parent = sink.get_parent()
        if parent is not None:
            parent.remove(sink)
        # Every build passes here after its old pipeline stopped, so none of that pipeline's frames are shown.
        if self._display is not None:
            self._display.accept_frames()
        try:
            sink.set_property("sync", False)
        except Exception:
            pass
        return sink

    @staticmethod
    def _select_sink_name() -> str | None:
        """Select a video sink that can be embedded in our GTK window."""
        if Gst.ElementFactory.find("gtksink"):
            return "gtksink"
        return None

    # -- VideoReceiver protocol -----------------------------------------------

    @property
    def connected(self) -> bool:
        return self._state.connected

    @property
    def resolution(self) -> tuple[int, int]:
        return self._state.resolution

    @property
    def picture_shape(self) -> tuple[int, int]:
        """Width to height of the picture as the display shows it; (0, 0) before the source's caps.

        gtksink stretches frames with non-square pixels to their real shape, the GL display shows them as square.
        """
        w, h = self._state.resolution
        num, den = (1, 1) if self._display is not None else self._state.pixel_aspect
        return w * num, h * den

    @property
    def source_framerate(self) -> float:
        """Return framerate declared in the negotiated video caps (0.0 if unknown)."""
        return self._state.source_framerate

    @property
    def source_format(self) -> str:
        """What the source element delivered: pixel format for raw video, else the media type."""
        return self._state.source_format

    @property
    def source_limits(self) -> SourceReading | None:
        """This attempt's arriving frames against the source limits; None before the first or on the placeholder."""
        meter = self._frame_meter
        if meter is None or self._state.is_placeholder_pipeline:
            return None
        return meter.reading

    @property
    def status_marker(self) -> NdiStatusMarker:
        return self._status_marker

    @property
    def pipeline_builds(self) -> int:
        """How many pipelines this receiver has built; a reconnect, heal or source swap counts one more."""
        return self._pipeline_builds

    @property
    def source_name(self) -> str:
        """The active source's label; read every frame, so worked out only when input, config or pipeline change."""
        current = (self._pipeline_builds, type(self._input), self._input_config)
        cached = self._source_label
        if cached is None or cached[0] != current:
            # Key and label from one snapshot: the GTK thread may rebuild, swap or edit the config meanwhile.
            builds, input_cls, config = current[0], current[1], dict(current[2])
            cached = self._source_label = ((builds, input_cls, config), input_cls.get_source_label(config))
        return cached[1]

    @property
    def source_kind(self) -> SourceKind:
        """What this input gets its video from, for wording its failures."""
        return self._input.source_kind

    def _has_configured_source(self) -> bool:
        """Return True when the active input has a non-empty primary source value."""
        fields = self._input.config_fields()
        if not fields:
            return bool(self._input.get_source_label(self._input_config).strip())
        primary_field = fields[0].name
        value = self._input_config.get(primary_field, "")
        return bool(str(value).strip())

    def _is_current_source(self, name: str) -> bool:
        """Whether *name* is the source playing now, or the one awaited since it was lost."""
        fields = self._input.config_fields()
        current = str(self._input_config.get(fields[0].name) or "").strip() if fields else ""
        return name == (self._awaited_source or current)

    def _reset_video_flow_state(self) -> None:
        since = self._video_since
        # Up to the last frame, so the silence before a stall is caught does not count as video.
        if since is not None and self._last_frame_monotonic - since >= self._reconnect_policy.connection_timeout:
            # Video ran long enough to count as working, so its outage gets the policy's full budget.
            self._state.reset_reconnect_backoff()
        self._video_since = None
        self._state.reset_video_flow()
        self._pin_refusal = None
        self._frame_meter = None

    def _handle_video_connected(self) -> None:
        """Mark feed connected on first real frame from non-placeholder pipeline.

        Driven by actual buffer flow, not CAPS events, to avoid false
        connections from sticky CAPS re-delivery on the shared sink.
        """
        self._video_since = time.monotonic()
        self._cancel_connection_timeout()
        self._back_without_video = False
        self._status_marker.set_connected(self.source_name)
        width, height = self._state.resolution
        logger.info("Video flowing – marking as connected (%dx%d)", width, height)
        self._start_watchdog()

    @property
    def discovered_sources(self) -> list[str]:
        with self._discovery_lock:
            return list(self._discovered_sources)

    @property
    def selected_source_index(self) -> int:
        with self._discovery_lock:
            return self._selected_source_index

    @property
    def source_selection_active(self) -> bool:
        return self._state.source_selection_active

    @property
    def showing_last_frame(self) -> bool:
        """Whether the display holds a last picture because a failure ended its video."""
        return self._state.video_lost

    @property
    def awaiting_new_source(self) -> bool:
        """Whether the held picture is an earlier source's, kept until the new one's first frame."""
        return self._state.video_lost and not self._state.video_seen

    def start(self) -> None:
        self.play()

    def _release_display_frames(self) -> None:
        """Before a NULL transition: a decoder may not stop while the display holds its frames.

        A recording's file is closed here too, while the stream can still finish it,
        and the pipeline's memory is asked back for once its threads have ended.
        """
        free_memory.give_back_soon()
        if self._recorder is not None:
            try:
                self._recorder.pipeline_closing()
            except Exception:
                logger.exception("Error closing the recording")
        if self._display is not None:
            self._display.release_frames()

    def stop(self) -> None:
        self._awaited_source = ""
        self._state.video_lost = False
        self._cancel_connection_timeout()
        self._cancel_reconnect()
        self._cancel_heal()
        self._cancel_watchdog()
        self._cancel_discovery()
        if self._discovery_thread is not None:
            self._discovery_thread.join(timeout=3.0)
            self._discovery_thread = None
        if self._on_widget_changed is not None:
            self._on_widget_changed(None)
        if self._pipeline is not None:
            pipeline = self._pipeline
            self._pipeline = None
            # Drop the bus signal watch so the pipeline (and its sockets) is
            # freed once NULL completes – otherwise stop() leaks fds.
            self._bus_handler.teardown_bus(pipeline)
            self._release_display_frames()
            # set_state(NULL) can block indefinitely on network pipelines (RTSP/SRT)
            # when the remote end is unresponsive. Run in a daemon thread with a
            # timeout so shutdown never enters an uninterruptible kernel wait.
            t = threading.Thread(
                target=lambda: pipeline.set_state(Gst.State.NULL),
                daemon=True,
                name="GstStopPipeline",
            )
            t.start()
            t.join(timeout=2.0)
            if t.is_alive():
                # The NULL transition is wedged (unresponsive network source).
                # We abandon the daemon thread so shutdown isn't blocked, but it
                # keeps the pipeline + its sockets/fds alive until the process
                # exits – log it so a flapping source's accumulated leak is
                # visible in the diagnostics bundle.
                logger.warning(
                    "%s: pipeline NULL transition did not complete within 2s on stop – "
                    "abandoning thread; its pipeline/sockets stay alive until process exit.",
                    self._input.display_name,
                )
        self._reset_video_flow_state()
        self._state.deactivate_source_selection()
        self._status_marker.set_disconnected("Stopped")
        self._input.cleanup()

    def _null_transition_current_pipeline(self, *, swap_label: str) -> None:
        """Tear down current pipeline via NULL transition with 2s timeout.

        Used by swap_input and swap_detection_branch to guarantee the prior
        pipeline reaches NULL before handing the shared sink to a new one.

        On success: ``self._pipeline`` is cleared. On stuck pipeline: raises
        ``PipelineStuckError`` with ``self._pipeline`` still set so retries
        re-enter the guard. Updates ``status_marker`` on failure.
        """
        if self._pipeline is None:
            return
        pipeline = self._pipeline
        self._release_display_frames()

        confirmed: list[bool] = []

        def _null_and_confirm() -> None:
            pipeline.set_state(Gst.State.NULL)
            state_result, current_state, _pending = pipeline.get_state(
                _NULL_CONFIRM_TIMEOUT_NS,
            )
            confirmed.append(state_result == Gst.StateChangeReturn.SUCCESS and current_state == Gst.State.NULL)

        t = threading.Thread(
            target=_null_and_confirm,
            daemon=True,
            name=f"GstSwap-{swap_label}",
        )
        t.start()
        t.join(timeout=2.0)
        # Three failure modes converge on the same recovery –
        # leave ``self._pipeline`` attached so a retry re-enters
        # this guard, raise ``PipelineStuckError`` so the
        # orchestrator skips its rollback (a rollback would race
        # on the still-alive shared sink):
        #   1. ``set_state`` itself hung →   t.is_alive() is True.
        #   2. ``get_state`` budget expired with the pipeline
        #      still in ASYNC → t.is_alive() is False but the
        #      thread appended ``False``.
        #   3. ``set_state`` raised before reaching ``get_state``
        #      (extremely rare – daemon threads silently drop
        #      uncaught exceptions) → ``confirmed`` stays empty.
        if t.is_alive() or not confirmed or not confirmed[0]:
            error_message = (
                f"{swap_label}: prior pipeline did not reach NULL "
                "within 2 s – refusing to hand the shared sink to "
                "a new pipeline while the old one may still be "
                "running"
            )
            self._status_marker.set_disconnected(error_message)
            raise PipelineStuckError(error_message)
        # Stop late messages from the old pipeline bus being dispatched into
        # the next play/swap cycle after ``self._pipeline`` is repointed.
        self._bus_handler.teardown_bus(pipeline)
        self._pipeline = None

    def release_source(self, error_message: str = "", *, failure: VideoFailure = VideoFailure.NONE) -> None:
        """Stop the pipeline so its device can be removed; ``swap_input`` builds it again.

        A device that vanishes under a running pipeline leaves it unable to
        reach NULL. Raises ``PipelineStuckError`` when this one does not.
        Only runs on GTK main thread.
        """
        self._awaited_source = ""
        self._parked = False
        self._cancel_connection_timeout()
        self._cancel_reconnect()
        self._cancel_heal()
        self._cancel_watchdog()
        self._cancel_discovery()
        self._stop_discovery_thread("release_source")
        self._null_transition_current_pipeline(swap_label="release_source")
        self._reset_video_flow_state()
        self._pinned_to = None
        self._status_marker.set_disconnected(error_message, failure=failure)

    def _note_pin(self) -> None:
        pin = config_pin(self._input_config)
        # A pin with no address builds nothing: stopped, not running unbound.
        self._pinned_to = (get_iface_ipv4(pin) or None) if pin else None

    @property
    def pinned_to(self) -> str | None:
        """The pinned interface's address the input was last checked against, or None."""
        return self._pinned_to

    def _refusal_text(self, refusal: PinRefusal) -> str:
        return refusal.text(self._iface_name(refusal.pin)) if refusal.pin else refusal.detail

    def release_for_pin(self, detail: str) -> None:
        """Stop the input because its pinned interface has no address; the network plane rebuilds it."""
        self.release_source(detail, failure=VideoFailure.INTERFACE_DOWN)
        self._state.mark_video_lost()

    def mark_pin_down(self, detail: str) -> None:
        """The pinned interface lost its address: a live feed ends now, as a stall would."""
        if self._state.connected:
            self._schedule_reconnect(detail, failure=VideoFailure.INTERFACE_DOWN)

    def swap_input(
        self,
        source_type: str,
        input_config: dict[str, Any],
    ) -> None:
        """Hot-swap the active input plugin and rebuild the pipeline.

        Tears down current pipeline, cleans up prior plugin resources,
        swaps to the new plugin, and rebuilds the chain. The shared
        ``gtksink`` widget survives in the canvas (brief blackout
        instead of full re-embed). Only runs on GTK main thread.

        Raises ``ValueError`` if ``source_type`` is unknown.
        """
        new_input_cls = get_input_class(source_type)
        if new_input_cls is None:
            raise ValueError(f"Unknown video input type: {source_type!r}")

        # Tear down the current pipeline + plugin without detaching
        # the shared sink's widget – keeps it embedded across the
        # swap so the canvas doesn't flash.
        self._cancel_connection_timeout()
        self._cancel_reconnect()
        self._cancel_heal()
        self._cancel_watchdog()
        self._cancel_discovery()
        self._stop_discovery_thread("swap_input")
        self._null_transition_current_pipeline(swap_label="swap_input")
        self._reset_video_flow_state()
        fields = self._input.config_fields()
        primary = str(input_config.get(fields[0].name) or "").strip() if fields else ""
        if source_type != self._source_type or not self._is_current_source(primary):
            self._state.forget_video_history()
        self._state.reset_reconnect_backoff()
        self._state.login_rejections = 0
        self._state.deactivate_source_selection()
        self._input.cleanup()

        # Only plugin-specific state; bus handler/assembler auto-pick up identity.
        self._input = new_input_cls()
        self._input_caps = new_input_cls.capabilities()
        self._reconnect_policy = new_input_cls.reconnect_policy()
        self._apply_policy_overrides()
        self._source_type = source_type
        self._input_config = dict(input_config)

        # Drop any cached preview/snapshot frame from the old source so a
        # request during the new source's connect window returns "no feed"
        # instead of the previous source's stale frame (e.g. the Setup Wizard
        # preview after switching the video source).
        if self._snapshot_provider is not None:
            self._snapshot_provider.clear_cache(self.picture_orientation)
        if self._preview_provider is not None:
            self._preview_provider.clear_cache()

        # Reset per-plugin state that doesn't carry over across a
        # plugin swap (sources discovered for the old type are
        # meaningless for the new one; the placeholder flag will be
        # re-set by ``play()`` if the new plugin needs a placeholder).
        with self._discovery_lock:
            self._discovered_sources = []
            self._selected_source_index = 0
        self._awaited_source = ""
        self._state.set_placeholder_pipeline(False)

        source_label = self._input.get_source_label(self._input_config)
        if not source_label:
            self._status_marker.set_disconnected(
                f"No {self._input.display_name} source configured", failure=VideoFailure.NOT_CONFIGURED
            )
        else:
            self._status_marker.set_disconnected()

        # Build the new pipeline + start it. ``play()`` handles every
        # input-type-specific case (no source configured, source-
        # selection placeholder, ready-to-go) and (re-)embeds the
        # shared sink widget via ``on_widget_changed`` when needed.
        # ``embed_widget`` no-ops when the widget is already parented,
        # so re-embedding is free during a swap that lands on the
        # same shared sink.
        self.play()

    def drop_display(self, *, play: bool = True) -> None:
        """Fall back from the GL display to the platform sink: rebuild the pipeline on it.

        The platform sink's widget replaces the display's in the window even when
        the old pipeline does not stop (``PipelineStuckError``); the next rebuild
        then lands on the platform sink. With ``play`` False a receiver not yet
        started stays so. GTK main thread only, like ``swap_input``.
        """
        if self._display is None:
            return
        self._cancel_connection_timeout()
        self._cancel_reconnect()
        self._cancel_heal()
        self._cancel_watchdog()
        self._release_display_frames()
        self._display = None
        self._shared_sink = None
        # The flow probes sit on the old sink's pad; the new sink gets its own.
        self._sink_probes_added = False
        try:
            self._null_transition_current_pipeline(swap_label="drop_display")
        finally:
            # Once the old pipeline is down: a last frame through the old sink would mark the new one drawn.
            self._state.replace_sink()
            # ``play`` embeds a widget only for a placeholder; a configured source keeps the display's.
            widget = self.get_sink_widget()
            if self._on_widget_changed is not None and widget is not None:
                self._on_widget_changed(widget)
        self._reset_video_flow_state()
        if play:
            self.play()

    def swap_detection_branch(
        self,
        new_detector: PersonDetector | None,
    ) -> None:
        """Hot-swap the person detector and rebuild the pipeline.

        Symmetric to ``swap_input`` but only the detector changes.
        The shared ``gtksink`` widget survives. Stops old detector's
        worker after NULL transition (when appsink is detached), then
        starts new detector's worker after rebuild succeeds.

        Raises ``PipelineStuckError`` if pipeline doesn't reach NULL
        within 2s (pipeline reference NOT cleared on failure).
        """
        self._cancel_connection_timeout()
        self._cancel_reconnect()
        self._cancel_heal()
        self._cancel_watchdog()

        self._null_transition_current_pipeline(
            swap_label="swap_detection_branch",
        )
        self._reset_video_flow_state()

        old_detector = self._detector
        if old_detector is not None:
            old_detector.stop(wait=False)

        self._detector = new_detector
        self._pipeline_assembler.set_detector(new_detector)

        self.play()

        if new_detector is not None:
            new_detector.start()

    # -- Public API (main thread) ---------------------------------------------

    def create_pipeline(self) -> None:
        """Build the GStreamer pipeline via the active input plugin."""
        Gst.init(None)
        self._parked = False
        # The input resolves what it plays as it builds; the label follows it.
        self._pipeline_builds += 1
        self._reset_video_flow_state()
        self._note_pin()
        available, reason = self._input.__class__.is_available()
        if not available:
            logger.warning("%s is not available: %s", self._input.display_name, reason)
            self._status_marker.set_disconnected(reason, failure=VideoFailure.UNKNOWN)
            self._state.set_placeholder_pipeline(True)
            self._create_placeholder_pipeline()
            return
        try:
            refusal = self._input.__class__.preflight(self._input_config)
        except ValueError as e:
            # The build reports a URL the check cannot read, in the element's own words.
            logger.warning("%s interface check could not read the URL: %s", self._input.display_name, e)
            refusal = None
        except Exception as e:  # noqa: BLE001 - an unchecked pin must not dial
            logger.exception("%s interface check failed", self._input.display_name)
            refusal = PinRefusal(VideoFailure.UNKNOWN, f"the interface pin could not be checked: {e}")
        if refusal is not None and refusal.retry_s > 0:
            # No failure yet: the source's name is still within its time to resolve.
            logger.debug("%s waits for its name: %s", self._input.display_name, refusal.detail)
            self._pin_refusal = refusal
            self._status_marker.set_connecting(self._input.get_source_label(self._input_config))
            self._state.set_placeholder_pipeline(True)
            return
        if refusal is not None:
            # Nothing is built, so nothing leaves on another interface; the
            # caller schedules the retry.
            logger.warning("%s not started: %s", self._input.display_name, self._refusal_text(refusal))
            self._pin_refusal = refusal
            self._status_marker.set_disconnected(
                self._refusal_text(refusal),
                failure=refusal.failure,
                source_name=self._input.get_source_label(self._input_config),
            )
            self._state.set_placeholder_pipeline(True)
            return
        try:
            self._pipeline = self._input.create_pipeline(
                config=self._input_config,
                sink=self._get_shared_sink(),
                build_overlay_tail=self._build_overlay_tail,
                prepare_sink=self._prepare_sink,
            )
        except Exception as e:
            logger.warning(
                "Failed to create %s pipeline: %s – falling back to placeholder",
                self._input.display_name,
                e,
            )
            self._status_marker.set_disconnected(str(e), failure=VideoFailure.UNKNOWN)
            self._state.set_placeholder_pipeline(True)
            self._create_placeholder_pipeline()
            return
        self._state.set_placeholder_pipeline(False)
        self._setup_bus()
        # Pad probe for resolution detection (backup for non-overlay mode)
        # ``create_pipeline`` either returned a Gst pipeline (assigned to
        # ``self._pipeline`` above) or raised, in which case the except
        # branch already returned. Strict typing can't track the success
        # path of the try across statements; assert documents the invariant.
        assert self._pipeline is not None
        # Attach the resolution/flow probes once for the shared sink's
        # lifetime – the sink (and its sink pad) survive every rebuild, so
        # re-adding here each time would accumulate duplicate probes.
        if not self._sink_probes_added:
            sink = self._pipeline.get_by_name("videosink") or self._pipeline.get_by_name("shared_videosink")
            if sink is not None:
                pad = sink.get_static_pad("sink")
                if pad is not None:
                    pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self._on_pad_event)
                    # Stamp each decoded frame's arrival so the silent-stall
                    # watchdog can tell a frozen feed (no buffers, no error)
                    # from a healthy one.
                    pad.add_probe(Gst.PadProbeType.BUFFER, self._on_sink_buffer)
                    self._sink_probes_added = True
        # Per pipeline, unlike the sink probes: the source element is rebuilt
        # on every reconnect.
        self._attach_source_probe()
        self._attach_frame_meter()
        try:
            self._input.observe_progress(self._pipeline, self._state.note_phase)
        except Exception:
            logger.exception("Error observing %s connection progress", self._input.display_name)
        self._hand_to_recorder()

    def set_recorder(self, recorder: RecordingHook | None) -> None:
        """Hand every pipeline built from now on to *recorder*, and the current one at once."""
        self._recorder = recorder
        if recorder is not None and self._pipeline is not None and not self._state.is_placeholder_pipeline:
            self._hand_to_recorder()

    def record_tap(self) -> tuple[Any, Any] | None:
        """The live pipeline and its record tee, or ``None`` when nothing can be recorded now."""
        name = self._input.record_tap_element_name
        if name is None or self._pipeline is None or self._state.is_placeholder_pipeline:
            return None
        tee = self._pipeline.get_by_name(name)
        return (self._pipeline, tee) if tee is not None else None

    @property
    def recordable(self) -> bool:
        """Whether the active input can be recorded at all."""
        return self._input.record_tap_element_name is not None

    def _hand_to_recorder(self) -> None:
        if self._recorder is None or self._pipeline is None:
            return
        tap = self.record_tap()
        try:
            self._recorder.pipeline_built(self._pipeline, tap[1] if tap is not None else None)
        except Exception:
            logger.exception("Error handing the pipeline to the recording")

    def _attach_source_probe(self) -> None:
        """Watch for the first bytes out of the plugin's source element.

        An input declaring none goes unobserved; classification then falls back
        to what the error itself says.
        """
        name = self._input.source_element_name
        if name is None or self._pipeline is None:
            return
        element = self._pipeline.get_by_name(name)
        if element is None:
            logger.debug("No element named %r to observe %s source bytes", name, self._input.display_name)
            return
        pad = element.get_static_pad("src")
        if pad is not None:
            pad.add_probe(Gst.PadProbeType.BUFFER, self._on_source_buffer)
            return
        # rtspsrc exposes no src pad until the server describes the stream.
        try:
            element.connect("pad-added", self._on_source_pad_added)
        except Exception:
            logger.debug("Cannot observe source bytes from %r", name, exc_info=True)

    def _on_source_pad_added(self, _element: Any, pad: Any) -> None:
        """Probe a late-arriving source pad, if it is the video one.

        ``rtspsrc`` exposes one pad per SDP media track, and the RTSP plugin
        deliberately links only the video track. Probing every pad would let an
        audio-first or audio-only stream advance the phase on audio bytes, so a
        timeout would then be diagnosed as video that arrived and failed to
        decode. Caps we cannot read yet carry no media field; probe those rather
        than miss the only pad we get.
        """
        caps = pad.get_current_caps() or pad.query_caps(None)
        caps_str = caps.to_string() if caps is not None else ""
        if "media=(string)" in caps_str and "media=(string)video" not in caps_str:
            logger.debug("Not observing non-video source pad %s (%s)", pad.get_name(), caps_str)
            return
        pad.add_probe(Gst.PadProbeType.BUFFER, self._on_source_buffer)

    def _on_source_buffer(self, pad: Any, _info: Any) -> int:
        """First buffer out of the source element; runs on a streaming thread.

        Removes itself - one byte is the whole signal. Its caps are the format
        the source itself delivered, which the sink probe, downstream of the
        conversion, never sees.
        """
        self._state.note_phase(ConnectionPhase.DATA_ARRIVING)
        caps = pad.get_current_caps()
        source_format = _source_format(caps.to_string()) if caps is not None else ""
        if source_format and self._state.set_source_format(source_format):
            logger.info("Video source format: %s", source_format)
        return cast(int, Gst.PadProbeReturn.REMOVE)

    def _attach_frame_meter(self) -> None:
        """Measure this attempt's frames on the sink pad of the plugin's first frame-dropping queue."""
        name = self._input.frame_meter_element_name
        if name is None or self._pipeline is None:
            return
        element = self._pipeline.get_by_name(name)
        pad = element.get_static_pad("sink") if element is not None else None
        if pad is None:
            logger.debug("No %r sink pad to measure %s frames on", name, self._input.display_name)
            return
        meter = FrameMeter()
        pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, _meter_caps_probe(meter))
        pad.add_probe(Gst.PadProbeType.BUFFER, _meter_frame_probe(meter))
        self._frame_meter = meter

    def _handle_refused_start(self, pipeline: Any) -> None:
        """``set_state(PLAYING)`` failed: classify from the error the element posted, if any."""
        msg = pipeline.get_bus().timed_pop_filtered(200 * Gst.MSECOND, Gst.MessageType.ERROR)
        if msg:
            err, dbg = msg.parse_error()
            # The bus carries the same identity a posted ERROR would, so it is
            # classified the same way rather than flattened into a string the
            # taxonomy cannot read.
            bus_error = BusError(
                message=getattr(err, "message", "") or "Unknown error",
                domain=str(getattr(err, "domain", "") or ""),
                code=int(getattr(err, "code", 0) or 0),
                debug=str(dbg or ""),
            )
            error_msg = f"{bus_error.message} – {bus_error.debug}"
            logger.error("%s pipeline error: %s", self._input.display_name, error_msg)
            self._schedule_reconnect(error_msg, bus_error)
            return
        # Nothing on the bus: the failure is this station's own.
        error_msg = f"{self._input.display_name} pipeline failed to start"
        logger.error("%s pipeline error: %s", self._input.display_name, error_msg)
        self._schedule_reconnect(error_msg, failure=VideoFailure.UNKNOWN)

    def get_sink_widget(self) -> Any:
        """Return the GTK widget from shared gtksink."""
        if self._display is not None:
            return self._display.widget
        sink = self._get_shared_sink()
        if sink is None:
            return None
        try:
            return sink.get_property("widget")
        except Exception:
            return None

    def play(self) -> None:
        """Set pipeline to PLAYING state."""
        caps = self._input_caps
        source_label = self._input.get_source_label(self._input_config)
        source_configured = self._has_configured_source()

        if not caps.has_source_selection:
            # Inputs without source selection (e.g. SRT, RTSP): start directly,
            # but show placeholder when no URL is configured.
            self._state.deactivate_source_selection()
            if not source_configured:
                # Recorded even though nothing dials, or the network plane rebuilds this forever.
                self._note_pin()
                self._state.video_lost = False
                self._status_marker.set_disconnected(
                    f"No {self._input.display_name} URL configured", failure=VideoFailure.NOT_CONFIGURED
                )
                self._state.set_placeholder_pipeline(True)
                self._create_placeholder_pipeline()
                widget = self.get_sink_widget()
                if self._on_widget_changed is not None and widget is not None:
                    self._on_widget_changed(widget)
                if self._pipeline is not None:
                    self._pipeline.set_state(Gst.State.PLAYING)
                return
            if self._pipeline is None and self._pin_refusal is None:
                self.create_pipeline()
            if self._pin_refusal is not None:
                # Retried on the backoff, so a returning interface is picked up.
                self._retry_refused(self._pin_refusal)
                return
            if self._pipeline is not None:
                result = self._pipeline.set_state(Gst.State.PLAYING)
                if result == Gst.StateChangeReturn.FAILURE:
                    self._handle_refused_start(self._pipeline)
                else:
                    if self._state.is_placeholder_pipeline:
                        logger.info(
                            "Placeholder pipeline started for %s input.",
                            self._input.display_name,
                        )
                    else:
                        self._status_marker.set_connecting(source_label)
                        timeout = self._reconnect_policy.connection_timeout
                        if timeout > 0:
                            self._start_connection_timeout()
                        logger.info(
                            "%s pipeline started – waiting for first frame from %s.",
                            self._input.display_name,
                            source_label,
                        )
            return

        # Input with source selection (e.g. NDI)
        if not source_label:
            # No source configured – show placeholder and start discovery
            if not (self._state.video_seen or (self._awaited_source and self._state.video_lost)):
                # A source awaited on a held picture keeps it, and the verdict that lost it.
                self._state.video_lost = False
                self._state.activate_source_selection()
                self._status_marker.set_disconnected(
                    f"Select a {self._input.display_name} source", failure=VideoFailure.NOT_CONFIGURED
                )
            self._create_placeholder_pipeline()

            widget = self.get_sink_widget()
            if self._on_widget_changed is not None and widget is not None:
                self._on_widget_changed(widget)

            if self._pipeline is not None:
                result = self._pipeline.set_state(Gst.State.PLAYING)
                if result == Gst.StateChangeReturn.FAILURE:
                    logger.error("Failed to start initial placeholder pipeline")
                else:
                    logger.info("Initial placeholder pipeline started")

            self._schedule_discovery()
            return

        self._state.deactivate_source_selection()
        self._cancel_discovery()
        self._status_marker.set_connecting(source_label)

        if self._pipeline is None:
            self.create_pipeline()
        if self._pipeline is not None:
            result = self._pipeline.set_state(Gst.State.PLAYING)
            if result == Gst.StateChangeReturn.FAILURE:
                self._handle_refused_start(self._pipeline)
            else:
                if self._state.is_placeholder_pipeline:
                    logger.info("Placeholder pipeline started after source startup failure.")
                else:
                    self._state.deactivate_source_selection()
                    timeout = self._reconnect_policy.connection_timeout
                    if timeout > 0:
                        self._start_connection_timeout()
                    logger.info("Native sink pipeline started – waiting for first frame.")

    def set_source(self, source_name: str, *, returning: bool = False) -> None:
        """Change the source and attempt to connect; *returning* when it is the awaited source announced again."""
        source_name = source_name.strip()
        same_source = self._is_current_source(source_name)
        self._awaited_source = ""
        self._back_without_video = returning
        # Update the primary config field
        if fields := self._input.config_fields():
            self._input_config[fields[0].name] = source_name

        self._state.reset_reconnect_backoff()
        self._state.login_rejections = 0
        self._state.deactivate_source_selection()

        self._cancel_connection_timeout()
        self._cancel_reconnect()
        self._cancel_heal()
        self._cancel_watchdog()
        self._cancel_discovery()
        # Tear down the prior pipeline through the same timed-thread +
        # NULL-confirmation guard as swap_input, so a network source whose
        # remote end is unresponsive can't block the main thread on
        # set_state(NULL), and we never hand the shared sink to the new
        # pipeline while the old one may still be running. The callers of
        # set_source don't handle PipelineStuckError, so abort the source
        # change here (status already surfaced) rather than propagating.
        try:
            self._null_transition_current_pipeline(swap_label="set_source")
        except PipelineStuckError:
            logger.warning("set_source: prior pipeline did not reach NULL – aborting source change")
            return
        self._reset_video_flow_state()
        if not same_source:
            self._state.forget_video_history()

        source_label = self._input.get_source_label(self._input_config)
        if self._has_configured_source():
            logger.info(
                "Switching to %s source: %s",
                self._input.display_name,
                source_label,
            )
            try:
                self.create_pipeline()
                widget = self.get_sink_widget()
                if self._on_widget_changed is not None and widget is not None:
                    self._on_widget_changed(widget)
                self.play()
            except Exception as e:
                logger.warning("Failed to connect to source %s: %s", source_label, e)
                self._schedule_reconnect(str(e), failure=VideoFailure.UNKNOWN)
        else:
            self.play()

    # -- Source selection (controller navigation) -----------------------------

    def select_source_up(self) -> None:
        with self._discovery_lock:
            if self._discovered_sources and self._state.source_selection_active:
                self._selected_source_index = max(0, self._selected_source_index - 1)

    def select_source_down(self) -> None:
        with self._discovery_lock:
            if self._discovered_sources and self._state.source_selection_active:
                self._selected_source_index = min(
                    len(self._discovered_sources) - 1,
                    self._selected_source_index + 1,
                )

    def confirm_source_selection(self) -> bool:
        """Confirm the selected source and connect.  Returns True on success."""
        with self._discovery_lock:
            if not self._discovered_sources or not self._state.source_selection_active:
                return False
            if 0 <= self._selected_source_index < len(self._discovered_sources):
                source = self._discovered_sources[self._selected_source_index]
            else:
                return False
        logger.info("User selected %s source: %s", self._input.display_name, source)
        self.set_source(source)
        fields = self._input.config_fields()
        if fields and self._on_source_picked is not None:
            primary_field = fields[0].name
            self._on_source_picked(primary_field, self._input_config[primary_field])
        return True

    def enter_source_selection(self) -> None:
        """Enter source selection mode (only for inputs with discovery)."""
        if not self._input_caps.has_source_selection:
            return
        self._state.enter_source_selection()
        with self._discovery_lock:
            self._selected_source_index = 0
            self._discovered_sources = []
        self._schedule_discovery()

    def exit_source_selection(self) -> None:
        """Exit source selection mode without selecting a source."""
        self._state.deactivate_source_selection()
        self._cancel_discovery()

        source_label = self._input.get_source_label(self._input_config)
        if self._state.restore_connection_after_selection():
            self._status_marker.set_connected(source_label)
        elif self._awaited_source:
            # Closing the picker keeps the wait for the lost source, and its verdict.
            self._schedule_discovery()
        elif source_label:
            # No message and no verdict: this is progress, not a failure.
            # A message would be stored as the error, and an input with
            # ``max_attempts=1`` (NDI) falls back on the very next attempt and
            # would publish "Reconnecting to previous source" as the terminal
            # reason - saying it is still trying at the moment it gave up. A
            # classification would be just as wrong: nothing has been tried yet,
            # so there is nothing to diagnose. Over a held picture the failure that lost it still stands.
            prior = self._status_marker.snapshot()
            if self._state.video_lost:
                self._schedule_reconnect(prior.error_message, failure=prior.failure, lost=False)
            else:
                self._schedule_reconnect(failure=VideoFailure.NONE, lost=False)
        else:
            self._status_marker.set_disconnected("Source selection cancelled")

    # -- Overlay tail (shared) ------------------------------------------------

    def _build_overlay_tail(self, pipeline: Any, convert: Any, sink: Any) -> None:
        """Link the display tail (with optional detection/preview tees), the input's picture corrected first."""
        flip = self._input.flip_method(self._input_config)
        self._pipeline_assembler.build_overlay_tail(pipeline, convert, sink, flip=flip)

    # -- Placeholder pipeline -------------------------------------------------

    def _create_placeholder_pipeline(self) -> None:
        """Build the pipeline that stands in for the source: black frames, or none once its video was seen."""
        # Only the fallback parks a feed, and it marks it after this.
        self._parked = False
        # Dispose any live pipeline first: ``self._pipeline`` is overwritten
        # below, so without this an existing pipeline (and its bus signal watch
        # + sockets) would be orphaned – a file-descriptor leak. Route through
        # the timed NULL-confirmation guard so an unresponsive network source
        # can't block the GTK main thread here (the same hazard set_source and
        # the swap paths guard against). If the prior pipeline is stuck, abort
        # rather than overwrite it – every caller checks ``self._pipeline`` is
        # not None before play()ing, so leaving the old reference attached is
        # safe. Most callers already cleared it, so this is usually a no-op.
        try:
            self._null_transition_current_pipeline(swap_label="placeholder")
        except PipelineStuckError:
            logger.warning("placeholder: prior pipeline did not reach NULL – aborting placeholder creation")
            return

        if self._state.picture_on_sink:
            # Standing in for a source while the display shows a picture is losing it, however it came about.
            self._state.mark_video_lost()
            pipeline = self._pipeline_assembler.create_hold_pipeline()
        else:
            pipeline = self._pipeline_assembler.create_placeholder_pipeline()
        if pipeline is None:
            return

        self._pipeline = pipeline
        self._setup_bus()
        self._state.set_placeholder_pipeline(True)
        # The "No Signal" frame is ours, not the source's: report no geometry
        # and no rate while it is up rather than the black pattern's.
        self._state.clear_source_caps()

    # -- Bus handling ---------------------------------------------------------

    def _setup_bus(self) -> None:
        self._bus_handler.setup_bus(self._pipeline, self._on_bus_message)

    def _on_bus_message(self, bus: Any, message: Any) -> None:
        try:
            if self._recorder_error(message):
                return
            self._bus_handler.handle_message(bus, message)
        except Exception:
            logger.exception("Unhandled error in GStreamer bus handler")

    def _recorder_error(self, message: Any) -> bool:
        """An error from the recording branch stops the recording, never the video."""
        recorder = self._recorder
        if recorder is None or message.type != Gst.MessageType.ERROR or not recorder.owns(message.src):
            return False
        err, debug = message.parse_error()
        text = (getattr(err, "message", "") or "") if err else ""
        logger.warning("Recording branch error: %s (%s)", text or "unknown", debug or "")
        recorder.branch_error(text or "the recording could not be written")
        return True

    def _handle_bus_async_done(self, pipeline: Any) -> None:
        self._input.on_bus_async_done(pipeline)

    def _handle_bus_error(self, error: BusError) -> None:
        self._state.mark_disconnected()
        self._schedule_reconnect(error.message, error)

    def _handle_bus_eos(self) -> None:
        # A looping input (Media Gallery clip) seeks back to start on EOS and
        # reports it handled, so end-of-stream is not a disconnect for it.
        if self._pipeline is not None and self._input.on_bus_eos(self._pipeline):
            return
        self._state.mark_disconnected()
        self._schedule_reconnect("End of stream")

    def _handle_bus_segment_done(self, message: Any) -> None:
        # Drives a looping input's gapless loop. GstPipeline aggregates the
        # segment-done from every sink (the video sink plus any detection /
        # snapshot appsink) into ONE message posted by the pipeline, so this
        # fires exactly once per loop pass regardless of sink count - no
        # per-sink filtering is needed or wanted.
        if self._pipeline is not None:
            self._input.on_bus_segment_done(self._pipeline)

    def _on_pad_event(self, pad: Any, info: Any) -> int:
        event = info.get_event()
        if event is not None and event.type == Gst.EventType.CAPS:
            caps = event.parse_caps()
            if caps is not None:
                structure = caps.get_structure(0)
                if structure is not None:
                    w = structure.get_value("width")
                    h = structure.get_value("height")
                    if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
                        if self._state.set_resolution(w, h, self._pixel_aspect(structure)):
                            logger.info("Video resolution: %dx%d", w, h)
                    self._apply_framerate_from_structure(structure)
        return cast(int, Gst.PadProbeReturn.OK)  # mypy narrowing

    @staticmethod
    def _pixel_aspect(structure: Any) -> tuple[int, int]:
        """The caps' pixel aspect; square where they carry none that can be used."""
        try:
            ok, num, den = structure.get_fraction("pixel-aspect-ratio")
        except Exception:
            return 1, 1
        return (num, den) if ok and num > 0 and den > 0 else (1, 1)

    def _on_sink_buffer(self, pad: Any, info: Any) -> int:
        """Record frame arrival time; detect connection on real buffer flow.

        Runs on GStreamer streaming thread (float write is GIL-atomic).
        Stray placeholder buffers can't fake connection since placeholder
        pipeline is NULL before real pipeline starts.
        """
        self._last_frame_monotonic = time.monotonic()
        if self._state.mark_frame_received():
            self._handle_video_connected()
        return cast(int, Gst.PadProbeReturn.OK)

    def _apply_framerate_from_structure(self, structure: Any) -> None:
        """Parse negotiated framerate (Gst.Fraction) from a caps structure."""
        try:
            ok, num, den = structure.get_fraction("framerate")
        except Exception:
            return
        if not ok or den <= 0 or num < 0:
            return
        self._state.set_source_framerate(num / den)

    # -- Reconnection ---------------------------------------------------------

    def _classify(self, error: BusError | None) -> VideoFailure:
        """Name the current failure from how far this feed has ever got."""
        return classify_failure(
            phase=self._state.phase,
            domain=error.domain if error else "",
            code=error.code if error else 0,
            message=error.message if error else "",
            debug=error.debug if error else "",
        )

    def _schedule_reconnect(
        self,
        error_message: str = "",
        error: BusError | None = None,
        *,
        failure: VideoFailure | None = None,
        lost: bool = True,
    ) -> None:
        # Classify first: ``_reset_video_flow_state`` below clears the phase and
        # flow flag this reads. An explicit *failure* is for faults on this
        # station, which never dialled anything and so cannot be classified from
        # how far a connection got. The phase is captured here for the same
        # reason, and published with the verdict it explains.
        failure = self._classify(error) if failure is None else failure
        phase = self._state.phase
        if error is not None:
            try:
                self._input.on_bus_error(error)
            except Exception:
                logger.exception("Error handing the failure to the %s input", self._input.display_name)
        self._cancel_connection_timeout()
        self._cancel_reconnect()
        self._cancel_heal()
        self._cancel_watchdog()
        self._reset_video_flow_state()
        if self._pipeline is not None:
            try:
                self._bus_handler.teardown_bus(self._pipeline)
                self._release_display_frames()
                self._pipeline.set_state(Gst.State.NULL)
            except Exception:
                logger.exception("Error setting pipeline to NULL during reconnect")
            finally:
                self._pipeline = None
        # Only once the pipeline is down, or a last buffer would end the loss as it starts.
        if lost:
            self._state.mark_video_lost()

        if failure is VideoFailure.UNAUTHORIZED:
            self._state.note_login_rejected(self._reconnect_policy)
        # Looked up again during the backoff when the answer has expired.
        self._input.__class__.prefetch(self._input_config)
        schedule = self._state.build_reconnect_schedule(self._reconnect_policy)
        self._status_marker.set_reconnecting(schedule.attempt, error_message, failure=failure, phase=phase)

        max_attempts = self._reconnect_policy.max_attempts
        logger.info(
            "Scheduling reconnect attempt %d in %.1fs (max attempts: %s)",
            schedule.attempt,
            schedule.delay_ms / 1000,
            max_attempts if max_attempts > 0 else "unlimited",
        )
        self._state.reconnect_source_id = GLib.timeout_add(schedule.delay_ms, self._do_reconnect)

    def _retry_refused(self, refusal: PinRefusal) -> None:
        """Retry a refused build; one still waiting on its name is checked again unannounced."""
        if refusal.retry_s > 0:
            self._cancel_reconnect()
            delay_ms = math.ceil(refusal.retry_s * 1000)
            self._state.reconnect_source_id = GLib.timeout_add(delay_ms, self._recheck_name)
            return
        self._schedule_reconnect(self._refusal_text(refusal), failure=refusal.failure)

    def _recheck_name(self) -> bool:
        return self._do_reconnect(quiet=True)

    def _cancel_reconnect(self) -> None:
        if self._state.reconnect_source_id is not None:
            GLib.source_remove(self._state.reconnect_source_id)
            self._state.clear_reconnect_source()

    def _start_connection_timeout(self) -> None:
        self._cancel_connection_timeout()
        timeout = self._reconnect_policy.connection_timeout
        if timeout <= 0:
            return
        delay_ms = int(timeout * 1000)
        self._state.connection_timeout_id = GLib.timeout_add(delay_ms, self._on_connection_timeout)

    def _cancel_connection_timeout(self) -> None:
        if self._state.connection_timeout_id is not None:
            GLib.source_remove(self._state.connection_timeout_id)
            self._state.clear_connection_timeout()

    def _on_connection_timeout(self) -> bool:
        self._state.clear_connection_timeout()
        if not self._state.video_flow_detected and not self._state.is_placeholder_pipeline:
            source_label = self._input.get_source_label(self._input_config)
            timeout = self._reconnect_policy.connection_timeout
            logger.warning(
                "%s source '%s': no video received after %.0fs – reconnecting",
                self._input.display_name,
                source_label,
                timeout,
            )
            self._schedule_reconnect("No video received (connection timeout)")
        return False  # one-shot

    def _do_reconnect(self, *, quiet: bool = False) -> bool:
        """Build again; *quiet* for a check that only waited on the source's name, which is no reconnect."""
        self._state.clear_reconnect_source()

        if self._pipeline is not None:
            self._bus_handler.teardown_bus(self._pipeline)
            self._release_display_frames()
            self._pipeline.set_state(Gst.State.NULL)
            self._pipeline = None

        max_attempts = self._reconnect_policy.max_attempts
        should_fallback = self._state.should_fallback_to_placeholder(self._reconnect_policy)

        if should_fallback:
            self._state.reset_reconnect_backoff()
            # Keep the reason that actually got us here. The last attempt's
            # error is what tells the operator whether to check the password,
            # the cable or the encoder - an RTSP camera refusing a login
            # reports "Unauthorized (401)" on every attempt, and replacing that
            # with "No RTSP connection" discards the whole diagnosis for a
            # sentence that says no more than the Signal row already does.
            # One generation: ``set_connected`` fires from a GStreamer streaming
            # thread, so three property reads could compose the terminal state
            # out of two different ones.
            prior = self._status_marker.snapshot()
            source_label = self._input.get_source_label(self._input_config)
            if prior.failure is VideoFailure.UNAUTHORIZED:
                logger.warning("Source '%s' rejected the login. Falling back to no-signal placeholder.", source_label)
            else:
                logger.warning(
                    "Max reconnect attempts (%d) reached for source '%s'. Falling back to no-signal placeholder.",
                    max_attempts,
                    source_label,
                )
            reason = prior.error_message or f"No {self._input.display_name} connection"
            held = self._state.video_seen
            if self._input_caps.has_source_selection:
                # Clear primary config field for selection-based inputs.
                if self._input.config_fields():
                    primary_field = self._input.config_fields()[0].name
                    lost = str(self._input_config.get(primary_field) or "")
                    if self._input_caps.has_source_discovery and lost:
                        self._awaited_source = lost
                        at_once = self._state.video_seen and not self._back_without_video
                        self._passes_before_return = 0 if at_once else _LISTED_RETRY_PASSES
                    self._input_config[primary_field] = ""
                # A source lost mid-show is waited for on its last picture; the picker opens only on request.
                if not held:
                    self._state.activate_source_selection()
            else:
                self._state.deactivate_source_selection()
            # Carry the classification for the same reason ``reason`` is carried:
            # giving up is not a new diagnosis, and this is the state the
            # operator is left staring at.
            self._status_marker.set_disconnected(reason, failure=prior.failure, phase=prior.phase)

            self._create_placeholder_pipeline()
            if self._input_caps.has_source_discovery and (self._awaited_source or not held):
                self._schedule_discovery()
            elif held or self._has_configured_source():
                # Fixed-URL input with no discovery: keep probing the URL
                # in the background so the feed self-heals when it returns.
                self._parked = True
                self._schedule_heal()

            widget = self.get_sink_widget()
            if self._on_widget_changed is not None and widget is not None:
                self._on_widget_changed(widget)

            if self._pipeline is not None:
                result = self._pipeline.set_state(Gst.State.PLAYING)
                if result == Gst.StateChangeReturn.FAILURE:
                    logger.error("Failed to start placeholder pipeline")
                elif self._state.video_lost:
                    logger.info("Placeholder pipeline started - holding the last picture")
                else:
                    logger.info("Placeholder pipeline started - showing 'No Signal' overlay")

            return False

        if self._state.source_selection_active:
            # The operator is choosing; a build would close the picker under them.
            again = self._recheck_name if quiet else self._do_reconnect
            self._state.reconnect_source_id = GLib.timeout_add(_PICKER_RECHECK_MS, again)
            return False

        source_label = self._input.get_source_label(self._input_config)
        if not self._input_caps.has_source_selection and not self._has_configured_source():
            logger.info("Reconnect skipped – no URL configured for %s", self._input.display_name)
            self.play()  # play() will show placeholder
            return False

        if quiet:
            logger.debug("Checking the %s source's name again", self._input.display_name)
        else:
            logger.info("Reconnecting pipeline (attempt %d)...", self._state.reconnect_attempt)
        try:
            self.create_pipeline()
            # ``create_pipeline`` swallows a build failure and installs the
            # no-signal placeholder without re-raising – so the ``except`` below
            # never fires for that case. For a fixed-URL feed, ``play()`` on the
            # placeholder arms neither a connection timeout nor a reconnect, and
            # this (non-fallback) path schedules no heal either, stranding the
            # feed permanently. Detect the placeholder and reschedule the
            # reconnect so the source keeps being retried (and eventually falls
            # through to the max-attempts heal path).
            if self._pin_refusal is not None:
                self._retry_refused(self._pin_refusal)
                return False
            if self._state.is_placeholder_pipeline:
                logger.warning("Pipeline build failed during reconnect – rescheduling")
                self._schedule_reconnect("Pipeline build failed during reconnect", failure=VideoFailure.UNKNOWN)
                return False
            widget = self.get_sink_widget()
            if self._on_widget_changed is not None and widget is not None:
                self._on_widget_changed(widget)
            self.play()
        except Exception as exc:
            logger.warning("Reconnect failed: %s", exc)
            self._schedule_reconnect(str(exc))
        return False

    # -- Background healing ----------------------------------------------------

    def _schedule_heal(self) -> None:
        """Slow background retry for URL-based inputs on no-signal placeholder."""
        interval = self._reconnect_policy.heal_interval
        if interval <= 0:
            return
        if self._status_marker.failure is VideoFailure.UNAUTHORIZED:
            interval = max(interval, self._state.login_retry_s)
            logger.info("The login is offered again in %.0f s.", interval)
        # Mirror _schedule_reconnect's full cancel set so a heal tick starts
        # from a known-clean timer state. _do_heal calls _do_reconnect, which
        # arms a connection timeout; without cancelling the connection-timeout
        # and reconnect timers here, a heal re-armed from the max-attempts
        # fallback could overlap a still-pending one from the prior cycle.
        self._cancel_connection_timeout()
        self._cancel_reconnect()
        self._cancel_heal()
        self._cancel_watchdog()
        delay_ms = int(interval * 1000)
        self._heal_source_id = GLib.timeout_add(delay_ms, self._do_heal)

    def _cancel_heal(self) -> None:
        if self._heal_source_id is not None:
            GLib.source_remove(self._heal_source_id)
            self._heal_source_id = None

    def _do_heal(self) -> bool:
        self._heal_source_id = None

        if not self._state.is_placeholder_pipeline:
            return False
        if self._state.source_selection_active:
            # The operator is choosing; a rebuild would close the picker under them.
            self._schedule_heal()
            return False
        # A camera on its default device has no name, and is built all the same.
        if not (self._input_caps.has_source_selection or self._has_configured_source()):
            self._schedule_heal()
            return False

        logger.debug(
            "Auto-heal: re-attempting %s connection to %s",
            self._input.display_name,
            self._input.get_source_label(self._input_config),
        )
        self._state.reset_reconnect_backoff()
        self._do_reconnect()
        return False

    # -- Recovery-timer overrides ----------------------------------------------

    def _apply_policy_overrides(self) -> None:
        """Apply user's stall_timeout/heal_interval overrides to plugin policy."""
        if self._stall_timeout_override is not None:
            self._reconnect_policy.stall_timeout = self._stall_timeout_override
        if self._heal_interval_override is not None:
            self._reconnect_policy.heal_interval = self._heal_interval_override

    def set_recovery_timers(
        self,
        *,
        stall_timeout: float | None = None,
        heal_interval: float | None = None,
    ) -> None:
        """Live-update stall_timeout and heal_interval without pipeline rebuild.

        Acts on the feed as it is now: a running feed is watched at the new
        timeout (armed if it was off, stopped at 0), and a feed the fallback
        parked heals at a changed interval.
        """
        heal_changed = heal_interval is not None and heal_interval != self._reconnect_policy.heal_interval
        if stall_timeout is not None:
            self._stall_timeout_override = stall_timeout
            self._reconnect_policy.stall_timeout = stall_timeout
        if heal_interval is not None:
            self._heal_interval_override = heal_interval
            self._reconnect_policy.heal_interval = heal_interval
        if self._state.connected:
            # Every buffer stamps the frame clock, so a watchdog armed now judges the feed as it is.
            self._start_watchdog(reseed=False)
        elif heal_changed and self._waiting_on_heal():
            # Cancelled first: an interval of 0 schedules nothing, and stops the healing.
            self._cancel_heal()
            self._schedule_heal()

    def _waiting_on_heal(self) -> bool:
        """Parked by the fallback, with no reconnect or connection timeout pending to bring it back first."""
        return self._parked and self._state.reconnect_source_id is None and self._state.connection_timeout_id is None

    # -- Silent-stall watchdog -------------------------------------------------

    def _start_watchdog(self, *, reseed: bool = True) -> None:
        """Arm watchdog to detect silently stalled network feeds.

        reseed=True sets last-frame clock to now (skip false positives on
        fresh connect); reseed=False preserves timestamp (live config changes).
        """
        with self._watchdog_lock:
            # Read under the lock: a save may change it between the first frame and this arm.
            timeout = self._reconnect_policy.stall_timeout
            self._cancel_watchdog()
            if timeout <= 0:
                return
            if reseed:
                self._last_frame_monotonic = time.monotonic()
            check_ms = max(500, int(timeout * 1000 / 3))
            self._watchdog_source_id = GLib.timeout_add(check_ms, self._do_watchdog)

    def _cancel_watchdog(self) -> None:
        with self._watchdog_lock:
            if self._watchdog_source_id is not None:
                GLib.source_remove(self._watchdog_source_id)
                self._watchdog_source_id = None

    def _do_watchdog(self) -> bool:
        """Periodic check for stalled live feeds."""
        timeout = self._reconnect_policy.stall_timeout
        if timeout <= 0:
            self._watchdog_source_id = None
            return False
        if not self._state.connected or self._state.is_placeholder_pipeline:
            self._watchdog_source_id = None
            return False
        elapsed = time.monotonic() - self._last_frame_monotonic
        if elapsed < timeout:
            return True  # healthy – stay armed
        source_label = self._input.get_source_label(self._input_config)
        logger.warning(
            "%s source '%s': no frame for %.1fs (>= %.1fs stall timeout) – "
            "feed stalled with no error; tearing down and reconnecting",
            self._input.display_name,
            source_label,
            elapsed,
            timeout,
        )
        self._watchdog_source_id = None
        self._schedule_reconnect("Stream stalled (no frames received)")
        return False

    # -- Source discovery ------------------------------------------------------

    def _schedule_discovery(self) -> None:
        if not self._input_caps.has_source_discovery:
            return
        self._cancel_discovery()
        self._do_discovery()
        interval = self._input_caps.discovery_interval
        delay_ms = int(interval * 1000)
        self._discovery_source_id = GLib.timeout_add(delay_ms, self._do_discovery)

    def _stop_discovery_thread(self, caller: str) -> None:
        """Wait for a running discovery; ``PipelineStuckError`` if it outlives 3 s.

        ``_cancel_discovery`` only removes the timer, so a pass already inside
        ``discover_sources`` would otherwise keep using the source.
        """
        discovery_thread = self._discovery_thread
        if discovery_thread is None:
            return
        discovery_thread.join(timeout=3.0)
        if discovery_thread.is_alive():
            error_message = (
                f"{caller}: prior discovery thread did not stop within 3 s – "
                "refusing to go on while discovery may still be using the source"
            )
            self._status_marker.set_disconnected(error_message)
            raise PipelineStuckError(error_message)
        self._discovery_thread = None

    def _cancel_discovery(self) -> None:
        if self._discovery_source_id is not None:
            GLib.source_remove(self._discovery_source_id)
            self._discovery_source_id = None

    def _do_discovery(self) -> bool:
        if self._state.connected and not self._state.source_selection_active:
            self._discovery_source_id = None
            return False

        with self._discovery_lock:
            if self._discovery_running:
                return True
            self._discovery_running = True

        self._discovery_thread = threading.Thread(target=self._run_discovery, daemon=True, name="SourceDiscovery")
        self._discovery_thread.start()
        return True

    def _run_discovery(self) -> None:
        try:
            try:
                sources = self._input.discover_sources(timeout=2.0)
            except Exception as e:
                logger.warning("Source discovery failed: %s", e)
                return

            with self._discovery_lock:
                old_sources = self._discovered_sources
                old_idx = self._selected_source_index

                new_idx = 0
                if sources and old_sources and old_idx < len(old_sources):
                    old_selected = old_sources[old_idx]
                    if old_selected in sources:
                        new_idx = sources.index(old_selected)
                    else:
                        new_idx = min(old_idx, len(sources) - 1)

                self._discovered_sources = sources
                self._selected_source_index = new_idx

            if sources:
                logger.debug("Discovered %d source(s): %s", len(sources), sources)
            else:
                logger.debug("No sources discovered")
            awaited = self._awaited_source
            if awaited:
                GLib.idle_add(self._on_awaited_pass, awaited, awaited in sources)
        finally:
            with self._discovery_lock:
                self._discovery_running = False

    def _on_awaited_pass(self, source: str, listed: bool) -> bool:
        """Main loop: a discovery pass while *source* is awaited; reconnects once it is announced again."""
        if self._awaited_source != source:
            return False
        if not listed:
            self._passes_before_return = 0
        elif self._passes_before_return > 0:
            self._passes_before_return -= 1
        elif self._state.is_placeholder_pipeline:
            logger.info("%s source '%s' is back – reconnecting", self._input.display_name, source)
            self.set_source(source, returning=True)
        return False


def _source_format(caps: str) -> str:
    """A pixel format for raw video (``I420``), else the media type (``image/jpeg``).

    Read from the caps string: the structure getters are what GStreamer 1.26.2
    broke.
    """
    media, _, fields = caps.partition(",")
    media = media.strip()
    if media in ("", "ANY", "EMPTY"):
        return ""
    if media.split("(", 1)[0] == "video/x-raw":
        match = re.search(r"\bformat=(?:\(string\))?([A-Za-z0-9_]+)", fields)
        if match:
            return match.group(1)
    return media


def _caps_dimensions(caps: str) -> tuple[int, int] | None:
    """``width`` and ``height`` from a caps string; ``None`` unless both are positive."""
    width = re.search(r"[\s,]width=(?:\(int\))?(\d+)", caps)
    height = re.search(r"[\s,]height=(?:\(int\))?(\d+)", caps)
    if width is None or height is None:
        return None
    w, h = int(width.group(1)), int(height.group(1))
    return (w, h) if w > 0 and h > 0 else None


def _meter_caps_probe(meter: FrameMeter) -> Callable[[Any, Any], int]:
    """A pad probe telling *meter* the size of the frames that follow a CAPS event."""

    def on_event(_pad: Any, info: Any) -> int:
        event = info.get_event()
        if event is not None and event.type == Gst.EventType.CAPS:
            caps = event.parse_caps()
            dims = _caps_dimensions(caps.to_string()) if caps is not None else None
            if dims is not None:
                meter.note_caps(*dims)
        return cast(int, Gst.PadProbeReturn.OK)

    return on_event


def _meter_frame_probe(meter: FrameMeter) -> Callable[[Any, Any], int]:
    """A pad probe counting each frame into *meter*; runs per buffer, so it does nothing else."""
    note_frame = meter.note_frame
    ok = cast(int, Gst.PadProbeReturn.OK)

    def on_buffer(_pad: Any, _info: Any) -> int:
        note_frame()
        return ok

    return on_buffer
