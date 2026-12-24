# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Diagnostics bundles the station takes by itself, when something goes wrong and at every stop.

A worker thread looks at the runtime stats once a second. It is not on the main
loop, so it also sees a main loop that hangs. Collecting takes up to ~20 s and
shares ``collecting`` with a manual export: only one of them runs at a time.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from openfollow import diagnostics_archive
from openfollow.diagnostics_archive import DiagnosticsArchive

logger = logging.getLogger(__name__)

# What a bundle was taken for: part of its file name.
VIDEO_LOST = "video-lost"
NO_SIGNAL = "no-signal"
FRAME_STALL = "frame-stall"
OUTPUT_FAILING = "output-failing"
INTERFACE_LOST = "interface-lost"
ERROR = "error"
STOP = "stop"
RESTART = "restart"
UPDATE = "update"

_UNCLEAN_REASONS = {
    diagnostics_archive.CRASH: "OpenFollow had ended without a stop (a crash or a kill)",
    diagnostics_archive.POWER_LOSS: "the station had lost power or was reset",
    diagnostics_archive.UNCLEAN: "the last run did not end in order",
}

THROTTLE_S = 600.0
_POLL_S = 1.0
# What follows a fault within this time is in the same bundle.
SETTLE_S = 3.0
_MAX_KNOWN_ERRORS = 500
# Building the services holds the main loop for seconds after a cold boot: no fault until this long.
START_STALL_S = 15.0

# How long a stop waits: first for the running services to be read, then, once they are stopped, for the
# rest. Both count from the stop request and stay inside the unit's ``TimeoutStopSec``.
LIVE_WAIT_S = 6.0
STOP_WAIT_S = 28.0

# Collects a bundle: why it was taken, and what to call once the running services have been read.
Build = Callable[[str, Callable[[], None] | None], str]


class FaultWatch:
    """Turns successive readings into the faults that began since the last one."""

    def __init__(self) -> None:
        self._video_source: object = None
        self._video_connected = False
        self._video_gave_up = False
        self._stalled = False
        self._frames_ran = False
        self._failing: set[str] = set()
        self._planes_down: set[str] = set()

    def check(self, stats: Mapping[str, Any], planes: Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
        return [*self._video(stats), *self._frame_clock(stats), *self._outputs(stats), *self._interfaces(planes)]

    def _video(self, stats: Mapping[str, Any]) -> list[tuple[str, str]]:
        video = stats.get("video") or {}
        source = video.get("source_type")
        if source != self._video_source:
            self._video_source, self._video_connected, self._video_gave_up = source, False, False
        if video.get("connected"):
            self._video_connected, self._video_gave_up = True, False
            return []
        # A source the operator changed, switched off or never set is no fault.
        if video.get("failure", "none") in ("none", "not_configured"):
            self._video_connected = False
            return []
        why = video.get("failure_text") or video.get("error_message") or str(video["failure"])
        faults = []
        if self._video_connected:
            self._video_connected = False
            faults.append((VIDEO_LOST, f"the video feed dropped: {why}"))
        if video.get("pipeline_state") == "disconnected" and not self._video_gave_up:
            self._video_gave_up = True
            faults.append((NO_SIGNAL, f"the video source gave no signal and retries ran out: {why}"))
        return faults

    def _frame_clock(self, stats: Mapping[str, Any]) -> list[tuple[str, str]]:
        playback = stats.get("playback") or {}
        age, limit = playback.get("seconds_since_last_frame"), playback.get("stale_after_s")
        if age is None or limit is None:
            self._stalled = False
            return []
        self._frames_ran = self._frames_ran or age < limit
        if not self._frames_ran:
            limit = max(limit, START_STALL_S)
        was, self._stalled = self._stalled, age >= limit
        if was or not self._stalled:
            return []
        return [(FRAME_STALL, f"the frame clock had stood still for {age:.1f} s")]

    def _outputs(self, stats: Mapping[str, Any]) -> list[tuple[str, str]]:
        senders = (stats.get("network") or {}).get("senders") or []
        failing = {str(s.get("label")) for s in senders if s.get("state") == "failing"}
        new, self._failing = failing - self._failing, failing
        return [(OUTPUT_FAILING, f"sends failed: {', '.join(sorted(new))}")] if new else []

    def _interfaces(self, planes: Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
        # "down" is an outage that may still be an Apply or a renewed lease; "stopped" is one that lasted.
        down = {str(p.get("label")): str(p.get("detail")) for p in planes if p.get("state") in ("stopped", "failing")}
        new, self._planes_down = set(down) - self._planes_down, set(down)
        return [(INTERFACE_LOST, "; ".join(f"{label}: {down[label]}" for label in sorted(new)))] if new else []


class StopBundle:
    """The bundle of an orderly stop, collected while the services are being stopped."""

    def __init__(self, take: Callable[[Callable[[], None]], None], clock: Callable[[], float] = time.monotonic) -> None:
        self._take = take
        self._clock = clock
        self._began = clock()
        self._live_read = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="StopDiagnostics")
        self._thread.start()

    def _run(self) -> None:
        try:
            self._take(self._live_read.set)
        finally:
            self._live_read.set()

    def _left(self, wait_s: float) -> float:
        return max(0.0, self._began + wait_s - self._clock())

    def wait_live_read(self) -> None:
        """Until the running services have been read, so they can be stopped."""
        self._live_read.wait(self._left(LIVE_WAIT_S))

    def finish(self) -> None:
        self._thread.join(self._left(STOP_WAIT_S))
        if self._thread.is_alive():
            logger.warning("The diagnostics bundle of this stop was not collected in time.")


class AutoDiagnostics:
    """Decides when the station takes a bundle by itself, and takes it."""

    def __init__(
        self,
        archive: DiagnosticsArchive,
        build: Build,
        stats: Callable[[], Mapping[str, Any]],
        planes: Callable[[], Sequence[Mapping[str, Any]]],
        collecting: threading.Lock,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._archive = archive
        self._build = build
        self._stats = stats
        self._planes = planes
        self._collecting = collecting
        self._clock = clock
        self._watch = FaultWatch()
        self._pending: dict[str, str] = {}
        self._pending_since = 0.0
        # What the bundle being collected is for; a stop would end it half way.
        self._taking: dict[str, str] = {}
        self._taken_at: dict[str, float] = {}
        self._known_errors: set[tuple[str, str]] = set()
        self._stop: threading.Event | None = None

    def start(self, *, crash_restarts: int = 0) -> None:
        """Start watching. A run before this one that did not end in order is the first reason for a bundle."""
        if crash_restarts:
            self.trigger(diagnostics_archive.CRASH, "OpenFollow had crashed and started again")
        elif self._archive.unclean is not None:
            self.trigger(self._archive.unclean, _UNCLEAN_REASONS[self._archive.unclean])
        stop = self._stop = threading.Event()
        threading.Thread(target=self._run, args=(stop,), daemon=True, name="AutoDiagnostics").start()

    def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()

    def trigger(self, kind: str, reason: str) -> bool:
        """Ask for a bundle; ``False`` when one of this *kind* is too recent."""
        if self._too_recent(kind):
            return False
        if not self._pending:
            self._pending_since = self._clock()
        self._pending.setdefault(kind, reason)
        return True

    def _too_recent(self, kind: str) -> bool:
        taken = self._taken_at.get(kind)
        if taken is not None:
            return self._clock() - taken < THROTTLE_S
        # Taken by a run before this one, as in a crash loop. A clock set back since makes the age negative.
        age = self._archive.bundle_age_s(kind)
        return age is not None and 0 <= age < THROTTLE_S

    def _run(self, stop: threading.Event) -> None:
        while not stop.wait(_POLL_S):
            try:
                self.poll(stop)
            except Exception:  # noqa: BLE001 - a failed look must not end the watch
                logger.warning("Watching for faults failed", exc_info=True)

    def poll(self, stop: threading.Event | None = None) -> None:
        """One look at the station, and the bundle for what was found once it has settled."""
        for kind, reason in self._watch.check(self._stats(), self._planes()):
            self.trigger(kind, reason)
        for error in self._archive.handler.take_errors():
            # Once per error and run: one that repeats all day must not push the logs out.
            if error in self._known_errors or len(self._known_errors) >= _MAX_KNOWN_ERRORS:
                continue
            if self.trigger(ERROR, f"an error was logged by {error[0]}"):
                self._known_errors.add(error)
        if not self._pending or self._clock() - self._pending_since < SETTLE_S:
            return
        with self._collecting:
            if stop is not None and stop.is_set():
                return  # the stop takes its own bundle
            self._taking, self._pending = self._pending, {}
            self._take(self._taking, None)
            self._taking = {}

    def _take(self, pending: Mapping[str, str], on_live_read: Callable[[], None] | None) -> None:
        for kind in pending:
            self._taken_at[kind] = self._clock()
        # Named by what happened first.
        kind = next(iter(pending))
        try:
            text = self._build("; ".join(pending.values()), on_live_read)
        except Exception:  # noqa: BLE001 - a bundle that fails costs only the bundle
            logger.warning("The station could not collect a diagnostics bundle (%s)", kind, exc_info=True)
            return
        if self._archive.save_bundle(text, kind) is not None:
            logger.info("Saved a diagnostics bundle: %s.", "; ".join(pending.values()))

    def begin_stop(self, kind: str, reason: str) -> StopBundle | None:
        """Start the bundle of an orderly stop, beside whatever else is being collected.

        ``None`` when one of this *kind* is too recent and no fault is left without a bundle.
        """
        self.stop()
        unsaved = {**self._taking, **self._pending}
        if not unsaved and self._too_recent(kind):
            return None
        # The process ends before a fault still waiting for its bundle gets one.
        pending = {kind: reason, **unsaved}
        return StopBundle(lambda on_live_read: self._take(pending, on_live_read))
