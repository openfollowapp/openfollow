# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""State machine helpers for GstNativeSinkReceiver connection lifecycle."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from openfollow.video.failure import ConnectionPhase
from openfollow.video.inputs._base import ReconnectPolicy

# Waits after one, two, ... rejected logins in a row. Cameras lock the login after a handful of them.
LOGIN_RETRY_S = (30.0, 60.0, 120.0, 240.0, 300.0)


@dataclass(frozen=True)
class ReconnectSchedule:
    """Computed reconnect timer schedule."""

    attempt: int
    delay_ms: int


class ReceiverStateMachine:
    """Owns receiver connection/reconnect/state transitions."""

    def __init__(self, reconnect_delay: float) -> None:
        self._base_reconnect_delay = max(0.1, reconnect_delay)
        self.current_reconnect_delay = self._base_reconnect_delay
        self.reconnect_attempt = 0
        self.reconnect_source_id: int | None = None
        self.connection_timeout_id: int | None = None

        # Rejected logins since a frame arrived or the source was set.
        self.login_rejections = 0

        self.connected = False
        self.video_flow_detected = False
        # The furthest this *feed* has ever reached, not this attempt. Survives
        # reconnects so a feed that dropped is not re-diagnosed as one that was
        # never there; only a source change clears it.
        self.phase = ConnectionPhase.STARTING
        # Guards the read-modify-write in ``note_phase`` against the streaming
        # threads the probes run on. Uncontended in the steady state: once the
        # feed reaches DECODING every later call compares equal and writes
        # nothing.
        self._phase_lock = threading.Lock()
        self.resolution: tuple[int, int] = (0, 0)
        # Width to height of one pixel, as the caps declare it.
        self.pixel_aspect: tuple[int, int] = (1, 1)
        self.source_framerate: float = 0.0
        # What the source element itself delivered: a pixel format for raw
        # video, else the media type.
        self.source_format = ""
        self.is_placeholder_pipeline = False
        # The display holds a picture no feed is updating: a failure ended its video. A
        # source change keeps it until the new source's first frame or the black placeholder.
        self.video_lost = False
        # A new display sink that has drawn nothing yet.
        self.sink_undrawn = False
        self.source_selection_active = False
        self.was_connected_before_selection = False

    def reset_video_flow(self) -> None:
        """Start a fresh connection attempt.

        ``phase`` deliberately survives: it describes the *feed*, not the
        attempt, so a retry that fails is still reported by how far the feed
        got rather than as a source that was never reachable.
        """
        self.connected = False
        self.video_flow_detected = False
        # A picker closed after this attempt began has no connection to restore.
        self.was_connected_before_selection = False
        self.clear_source_caps()

    def forget_video_history(self) -> None:
        """Drop how far the old feed got, because the source changed.

        Nothing about the old source's history describes the new one.
        """
        with self._phase_lock:
            self.phase = ConnectionPhase.STARTING

    @property
    def picture_on_sink(self) -> bool:
        """Whether the display shows a picture: this source's, or one held across a source change."""
        return (self.video_seen or self.video_lost) and not self.sink_undrawn

    def mark_video_lost(self) -> None:
        """A failure ended the feed: lost only while the display shows a picture."""
        self.video_lost = self.picture_on_sink

    def replace_sink(self) -> None:
        """A new display sink: it shows nothing until a frame reaches it."""
        self.sink_undrawn = True
        self.video_lost = False

    def note_phase(self, phase: ConnectionPhase) -> None:
        """Record that the feed reached *phase*, keeping the furthest.

        Probes fire from separate streaming threads and arrive out of order; a
        lesser late observation must not walk a live feed back to a
        reachability failure. The compare-and-assign is locked because that is
        precisely what it would do if two probes interleaved: a thread reading
        the old value, pausing while a higher phase is stored, then overwriting
        it.
        """
        with self._phase_lock:
            if phase > self.phase:
                self.phase = phase

    @property
    def video_seen(self) -> bool:
        """Whether a frame of this source was decoded since it last changed."""
        return self.phase is ConnectionPhase.DECODING

    def clear_source_caps(self) -> None:
        """Forget the negotiated resolution / frame rate / format of the last source."""
        self.resolution = (0, 0)
        self.pixel_aspect = (1, 1)
        self.source_framerate = 0.0
        self.source_format = ""

    def set_resolution(self, width: int, height: int, pixel_aspect: tuple[int, int] = (1, 1)) -> bool:
        """Record the source's negotiated resolution and pixel aspect; ``True`` when the resolution changed.

        Placeholder caps are refused for the same reason placeholder buffers
        can't connect (see ``mark_frame_received``): the "No Signal" pipeline
        feeds the *shared* sink, whose caps probe is attached once for the
        sink's lifetime, so its 1920x1080 would otherwise be published as the
        source's own geometry and pin the window's aspect hint to 16:9 for a
        source that has never delivered a frame.
        """
        if self.is_placeholder_pipeline:
            return False
        previous = self.resolution
        # Before the resolution: the frame loop reads both and acts once it has a resolution.
        self.pixel_aspect = pixel_aspect
        self.resolution = (width, height)
        return previous != self.resolution

    def set_source_framerate(self, fps: float) -> None:
        if self.is_placeholder_pipeline:
            return
        self.source_framerate = float(fps)

    def set_source_format(self, source_format: str) -> bool:
        """Record the format the source delivered; ``True`` when it changed."""
        if self.is_placeholder_pipeline:
            return False
        previous = self.source_format
        self.source_format = source_format
        return previous != source_format

    def mark_frame_received(self) -> bool:
        """Record that a real decoded frame reached the sink.

        Returns ``True`` only on the disconnected→connected transition (the
        first real frame from a non-placeholder pipeline). Connection is
        driven by actual frame flow, NOT by CAPS events: CAPS is a *sticky*
        event that GStreamer re-delivers to the shared-sink probe whenever a
        new pipeline starts on that sink, so keying "connected" off CAPS made
        reconnect flash the HUD green before actual frames arrived.

        Placeholder frames are ignored entirely: they must neither connect
        nor set ``video_flow_detected`` – a stray placeholder buffer crossing
        the shared sink after ``is_placeholder_pipeline`` flips False would
        otherwise also suppress the real pipeline's connection timeout
        (which gates on ``video_flow_detected``). Only real frames count.
        """
        if self.is_placeholder_pipeline:
            return False
        self.video_lost = False
        self.sink_undrawn = False
        self.video_flow_detected = True
        self.note_phase(ConnectionPhase.DECODING)
        if not self.connected:
            self.connected = True
            self.login_rejections = 0
            return True
        return False

    def mark_disconnected(self) -> None:
        self.connected = False

    def set_placeholder_pipeline(self, is_placeholder: bool) -> None:
        self.is_placeholder_pipeline = is_placeholder

    def activate_source_selection(self) -> None:
        self.source_selection_active = True

    def deactivate_source_selection(self) -> None:
        self.source_selection_active = False

    def enter_source_selection(self) -> None:
        self.was_connected_before_selection = self.connected
        self.source_selection_active = True

    def restore_connection_after_selection(self) -> bool:
        if not self.was_connected_before_selection:
            return False
        self.connected = True
        self.was_connected_before_selection = False
        return True

    def reset_reconnect_backoff(self) -> None:
        self.reconnect_attempt = 0
        self.current_reconnect_delay = self._base_reconnect_delay

    def build_reconnect_schedule(self, policy: ReconnectPolicy) -> ReconnectSchedule:
        self.reconnect_attempt += 1
        delay_ms = int(self.current_reconnect_delay * 1000)
        self.current_reconnect_delay = min(
            self.current_reconnect_delay * policy.backoff_multiplier,
            policy.max_delay,
        )
        return ReconnectSchedule(attempt=self.reconnect_attempt, delay_ms=delay_ms)

    def note_login_rejected(self, policy: ReconnectPolicy) -> None:
        """Count the rejection and end the quick attempts: the background retry waits ``login_retry_s``."""
        self.login_rejections += 1
        if policy.heal_interval > 0:
            self.reconnect_attempt = max(self.reconnect_attempt, policy.max_attempts - 1)

    @property
    def login_retry_s(self) -> float:
        """The least wait before the login is offered again, 0 for none."""
        # A camera that showed video may refuse the login once while it restarts.
        counted = self.login_rejections - self.video_seen
        return LOGIN_RETRY_S[min(counted, len(LOGIN_RETRY_S)) - 1] if counted > 0 else 0.0

    def should_fallback_to_placeholder(self, policy: ReconnectPolicy) -> bool:
        max_attempts = policy.max_attempts
        return max_attempts > 0 and self.reconnect_attempt >= max_attempts and policy.fallback_to_selection

    def clear_reconnect_source(self) -> None:
        self.reconnect_source_id = None

    def clear_connection_timeout(self) -> None:
        self.connection_timeout_id = None
