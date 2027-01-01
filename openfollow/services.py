# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Runtime services for OpenFollow application.

- WebCommandQueue: thread-safe command queue for web-triggered runtime commands
- AppRuntimeServices: grouped startup and per-frame services for OpenFollowApp
"""

from __future__ import annotations

import contextlib
import copy
import functools
import gc
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import numpy as np

from openfollow import kiosk_display, platform_support
from openfollow.auto_interface import STATE_FILE as AUTOMATIC_INTERFACE_FILE
from openfollow.auto_interface import AutomaticInterface
from openfollow.axes import psn_axes_row
from openfollow.configuration import (
    ControllerButtonTrigger,
    HotkeyTrigger,
    effective_lens,
    feature_gated,
    is_simple_mode,
    marker_name_for_runtime,
    parked_within,
    viewed_with_controlled,
)
from openfollow.input import InputManager
from openfollow.input.controller_identity import port_label, usb_host_paths
from openfollow.input.mouse3d import idle_mouse3d_status
from openfollow.input.parking import set_parked
from openfollow.marker_catalog.control_conflicts import (
    ControlConflict,
    find_control_conflicts,
    remote_control_values,
    single_remote_controllers,
)
from openfollow.marker_catalog.sync import ControlValues
from openfollow.marker_limits import MAX_REACH_M
from openfollow.net_adapters import display_name
from openfollow.net_egress import LOOPBACK_ONLY, Egress, is_loopback_host, resolve_egress, strands
from openfollow.net_utils import (
    ResolveStatus,
    interface_present,
    multicast_ipv4,
    plane_source_iface,
    unpinned_multicast_iface,
)
from openfollow.network.adapter import format_lease_remaining
from openfollow.osc.egress import OscEgressTable
from openfollow.otp import OtpServer
from openfollow.power_health import PowerState, system_power_monitor
from openfollow.psn import MARKER_STALE_AFTER_S, PsnReceiver, PsnServer
from openfollow.psn.marker import Vec3
from openfollow.psn.receiver import MARKER_TTL_S
from openfollow.psn.server import _UNCHANGED, _Unchanged
from openfollow.recording import store as recording_store
from openfollow.recording.service import RecordingRefused, RecordingService
from openfollow.recording.track import marker_snapshot
from openfollow.rttrpm import RttrpmServer
from openfollow.runtime.clock_sync import STATE_FILE as CLOCK_STATE_FILE
from openfollow.runtime.clock_sync import ClockSync
from openfollow.runtime.frame_timing import NOMINAL_FRAME_DT
from openfollow.runtime.latency_probe import MEDIA_GALLERY, FailureReason, LatencyProbe, monotonic_us
from openfollow.runtime.latency_warning import LatencyWarning
from openfollow.runtime.network_observer import DOWN_POLLS_BEFORE_SUSPEND, NetworkPlaneObserver, Plane
from openfollow.runtime.services_detection_pin import (
    UnprojectCache,
)
from openfollow.runtime.services_detection_pin import (
    apply_detection_pin as apply_detection_pin_helper,
)
from openfollow.runtime.services_frame import (
    update_video as update_video_helper,
)
from openfollow.runtime.services_marker_visuals import (
    build_initial_overlay_state,
    build_marker_visual_state,
)
from openfollow.runtime.station_power import (
    FAILED,
    NOT_OFFERED,
    RESTART,
    STARTED,
    UPDATE_RUNNING,
    Refusal,
    StationPower,
)
from openfollow.runtime.still_image import RecoveryNotice
from openfollow.runtime_metrics import FrameMetrics
from openfollow.scene.camera import Camera
from openfollow.send_health import OSC_SEND_FAILING_ACTION, SendAlert, SendHealth, SendHealthStatus, send_alerts
from openfollow.surface_lock import SOURCE_OSC, is_surface_locked
from openfollow.system_stats import SystemStatsCollector
from openfollow.video.failure import ConnectionPhase, SourceKind, VideoFailure, failure_action, failure_sentence
from openfollow.video.hud_render import HudRenderThread
from openfollow.video.overlay import CairoOverlayRenderer
from openfollow.video.receiver import GstNativeSinkReceiver, gst_runtime_available
from openfollow.video.source_limits import limits_snapshot
from openfollow.window import GtkNativeSinkWindow

if TYPE_CHECKING:
    from collections.abc import Callable

    from openfollow.app import OpenFollowApp
    from openfollow.configuration import (
        AppConfig,
        DetectionConfig,
        MidiPatch,
        OscDestinationConfig,
        OscDestinationsConfig,
        OscTransmittersConfig,
        OtpOutputConfig,
        RttrpmOutputConfig,
        TriggerZonesConfig,
    )
    from openfollow.diagnostics_archive import DiagnosticsArchive
    from openfollow.input.midi import StatusFlagValue
    from openfollow.network.adapter import (  # noqa: F401
        ApplyResult,
        Ipv4Config,
        NetworkAdapter,
        NetworkReading,
    )
    from openfollow.osc.transmitter import GridExtent
    from openfollow.privilege import PrivilegeBroker  # noqa: F401
    from openfollow.privilege.readiness import PrivilegeWarning
    from openfollow.psn.marker import Marker
    from openfollow.runtime.auto_diagnostics import AutoDiagnostics, StopBundle
    from openfollow.runtime.diagnostics_export import DiagnosticsExport
    from openfollow.video.detection import PersonDetector
    from openfollow.web import ConfigWebServer  # noqa: F401
    from openfollow.web.discovery import PeerInfo

# The Operator Screen row for an RTTrPM output stranded on loopback.
_RTTRPM_LOOPBACK_FLAG = "rttrpm_loopback"
PSN_AXES_FLAG = "psn_axes"


def _psn_streams_meet(own_group: str, peer_group: str) -> bool:
    """Whether two stations share a PSN group, and so read each other; an unknown group may."""
    return not own_group or not peer_group or own_group == peer_group


logger = logging.getLogger(__name__)


# Cap on the flattened most-recent-first recent-OSC-send list the
# diagnostics bundle shows; bounds output rather than dumping every row's
# full per-row ring.
_RECENT_OSC_SENDS_LIMIT = 100

# The controllers block's Pin here state before an InputManager exists.
_IDLE_PIN_CAPTURE: dict[str, Any] = {"slot": None, "seconds_left": 0.0, "result": None}

# Per-request budget for the web 3D-Mouse button-detect poll. Kept short so a
# Detect click never pins its request thread for seconds; the browser widget
# (detect-input.js) re-polls until the operator presses a button or gives up.
_MOUSE3D_WEB_DETECT_BUDGET_S = 0.35

# How long one network backend reading serves the web UI after it completes, so
# every section one render asks for shares it.
_NETWORK_READING_MAX_AGE_S = 1.0
# The OSC listener binds the wildcard; the plane's address while no pin governs it.
_OSC_LISTENER_ANY = "0.0.0.0"
# The window hooks the GL Operator Screen needs: one to show it, the rest to fall back to Cairo.
_GL_CANVAS_HOOKS = ("attach_gl_display", "detach_gl_display", "attach_hud", "gdk_window")
# Set to "1" by every Cage launcher: the app is the kiosk session.
KIOSK_ENV = "OPENFOLLOW_KIOSK"


# ---------------------------------------------------------------------------
# Web Command Queue
# ---------------------------------------------------------------------------

# Progress of the detached installer (apply-update.sh), polled by the web UI.
# In the openfollow-owned state dir so this (openfollow-user) process can clear
# it. Keep this path in sync with apply-update.sh's STATE_FILE.
_DETACHED_UPDATE_STATE_FILE = "/var/lib/openfollow/update-state.json"


def _read_detached_update_state() -> dict[str, str] | None:
    """Return the detached installer's status, or None if absent/unreadable."""
    try:
        with open(_DETACHED_UPDATE_STATE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "state" not in data:
        return None
    return {
        "state": str(data.get("state", "")),
        "message": str(data.get("message", "")),
        "error": str(data.get("error", "")),
    }


def clear_detached_update_state() -> None:
    """Remove the detached installer's status file (best-effort)."""
    try:
        os.unlink(_DETACHED_UPDATE_STATE_FILE)
    except OSError:
        pass


# The installer publishes ``running`` before apt starts this version and
# ``restarting`` after; finding either at startup means that install started us.
_UPDATE_INSTALLING_STATES = frozenset({"running", "restarting"})
# An update between queueing and the end of its install; no restart may cut in.
_UPDATE_BUSY_STATES = frozenset({"queued", "running", "restarting"})
# Version whose What's new was last dismissed. ``restarting`` can be written
# after this process already cleared the file, so the next start would read the
# same install again without it.
_WHATS_NEW_SEEN_FILE = "/var/lib/openfollow/whats-new-seen"


def _read_whats_new_seen() -> str:
    try:
        with open(_WHATS_NEW_SEEN_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _write_whats_new_seen(version: str) -> None:
    try:
        with open(_WHATS_NEW_SEEN_FILE, "w", encoding="utf-8") as fh:
            fh.write(version)
    except OSError:
        logger.warning("Could not record that What's new was seen", exc_info=True)


_AUTOSTART_NOT_APPLIED = "The station accepted the change but did not apply it."
_AUTOSTART_CHANGE_FAILED = "The setting could not be changed."


_NO_BROKER = "Elevated actions are not available on this build."
_CAMERA_RELEASE_TIMEOUT_S = 5.0


def _camera_setup_view(state: Any) -> dict[str, Any]:
    """A :class:`CameraSetupState` as the plain dict the web layer renders."""
    return {
        "available": state.available,
        "reason": state.reason,
        "sensors": list(state.sensors),
        "configured": state.configured.token() if state.configured is not None else "",
        "managed": state.managed,
        "active": [camera.token() for camera in state.active],
        "live": state.live.token() if state.live is not None else "",
        "pending": state.pending,
    }


def _autostart_failure_text(exc: Exception) -> str:
    """Operator-facing sentence for a failed autostart change.

    The broker prefixes its message with the capability's technical
    description; that names internal plumbing, so only the reason after it is
    shown. A dismissed password prompt is the one failure that can promise
    nothing changed - a command timeout may have applied the setting, and
    saying otherwise would sit above a switch showing the new state.
    """
    from openfollow.privilege.broker import PROMPT_CANCELLED_DETAIL

    raw = str(exc)
    if PROMPT_CANCELLED_DETAIL in raw:
        return "Cancelled - the setting was not changed."
    _head, sep, tail = raw.partition(": ")
    return (tail.strip() if sep else raw) or _AUTOSTART_CHANGE_FAILED


class WebCommandQueue:
    """Thread-safe command queue for web-triggered runtime commands."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._restart_lock = threading.Lock()
        self._restart_requested_at: float | None = None
        # Set once a restart is taken: the process is going down, so no update may start.
        self._restart_taken = False
        # The station restart or shutdown under way, if any: no update and no second one may start.
        self._power_action: str | None = None
        self._update_requested = threading.Event()
        self._button_detection_requested = threading.Event()
        self._button_detection_cancel_requested = threading.Event()
        self._button_detection_active = threading.Event()
        # Controller-slot actions from the web (identify / forget, by slot
        # index plus the slot reference the row showed), drained on the main
        # loop, which owns the slots.
        self._slot_actions_lock = threading.Lock()
        self._slot_actions: list[tuple[str, int, str]] = []
        self._slot_marker_picks: list[tuple[int, str, int]] = []
        # The web camera setup changes a Pi camera live: the main loop stops the
        # Pi Camera pipeline before an overlay is unloaded, and rebuilds it after.
        self._camera_release_requested = threading.Event()
        self._camera_released = threading.Event()
        self._video_rebuild_requested = threading.Event()
        # Camera latency: a Start not taken yet, and the run as the main loop last reported it.
        self._latency_lock = threading.Lock()
        self._latency_requested = False
        self._latency_status: dict[str, Any] = {"state": "idle"}
        # The Operator Screen's warning card, held up by Measure dialogs showing their warnings.
        self.latency_warning = LatencyWarning(clock=clock)
        self._update_lock = threading.Lock()
        self._update_request: dict[str, str] | None = None
        self._update_status: dict[str, str] = {
            "state": "idle",
            "message": "",
            "error": "",
        }
        import openfollow

        # Fresh boot: clear a completed/failed detached update, noting first
        # whether that install is what started this process, or failed.
        detached = _read_detached_update_state()
        self._whats_new_pending = threading.Event()
        if (
            detached is not None
            and detached["state"] in _UPDATE_INSTALLING_STATES
            and _read_whats_new_seen() != openfollow.__version__
        ):
            self._whats_new_pending.set()
        # The installer restarts the station after a failed install too; left
        # ``idle``, the updater dialog would take the restart for success.
        if detached is not None and detached["state"] == "failed":
            self._update_status = detached
        clear_detached_update_state()
        # Generic privilege-password prompt. The PrivilegeBroker uses this
        # any time a sudoers grant is missing and a password is needed to
        # elevate. Not tied to the update state machine – any subsystem
        # (network apply, camera setup) can park
        # on it. ``_privilege_request`` is the active prompt payload
        # (capability name, operator-facing reason); the web modal is the
        # sole consumer.
        self._privilege_lock = threading.Lock()
        self._privilege_request: dict[str, str] | None = None
        self._privilege_password_event = threading.Event()
        self._privilege_password: str | None = None
        self._privilege_password_cancelled = False
        # Detection install/uninstall job state. The web section
        # auto-refreshes every second while ``state == "running"``.
        # ``state`` transitions: idle → running → success | error → idle
        # (back to idle on the render after the operator sees the terminal
        # state).
        self._detection_install_lock = threading.Lock()
        self._detection_install_status: dict[str, str] = {
            "state": "idle",
            "extra": "",
            "action": "",
            "message": "",
            "tail": "",
        }
        # Latest newer release the background online-sync worker has found
        # (version tag without the ``v`` prefix), or "" when none / up to date.
        # Drives the Software Update box + footer flag; independent of the install
        # state machine above so a published release shows even while no
        # install is running.
        self._update_available_lock = threading.Lock()
        self._update_available = ""

    def request_restart(self) -> None:
        with self._restart_lock:
            self._restart_requested_at = self._clock()

    def is_update_busy(self) -> bool:
        """True while an update is queued or running; no restart may cut in."""
        with self._update_lock:
            return self._update_status.get("state", "idle") in _UPDATE_BUSY_STATES

    def request_restart_unless_updating(self) -> bool:
        """Request a restart unless an update is queued or running.

        Decided under the update lock, so a restart and an update queued at
        the same moment cannot both go ahead.
        """
        with self._update_lock:
            if self._update_status.get("state", "idle") in _UPDATE_BUSY_STATES:
                return False
            self.request_restart()
            return True

    def restart_after(self, change: Callable[[], None]) -> bool:
        """Run ``change`` and request a restart, unless an update is queued or running.

        One decision under the update lock, so an update queued meanwhile waits
        for both and never lands between the change and its restart. The main
        loop takes this lock too: keep ``change`` short.
        """
        with self._update_lock:
            if self._update_status.get("state", "idle") in _UPDATE_BUSY_STATES:
                return False
            change()
            self.request_restart()
            return True

    def take_power(self, action: str) -> Refusal | None:
        """Claim the station for ``action``, a restart or shutdown of the computer; why not, or ``None``.

        From then on no update and no second action may start, until :meth:`release_power`.
        """
        with self._update_lock:
            if self._update_status.get("state", "idle") in _UPDATE_BUSY_STATES:
                return UPDATE_RUNNING
            with self._restart_lock:
                if self._power_action is not None:
                    return STARTED[self._power_action]
                self._power_action = action
            return None

    def release_power(self) -> None:
        """The claimed action did not start: updates and another action may start again."""
        with self._restart_lock:
            self._power_action = None

    def power_action(self) -> str | None:
        """The station restart or shutdown under way, if any."""
        with self._restart_lock:
            return self._power_action

    def is_restart_pending(self) -> bool:
        """True from a restart request until the process goes down; no update may start."""
        with self._restart_lock:
            return self._restart_requested_at is not None or self._restart_taken

    def consume_restart_requested(self, *, grace_s: float = 0.0) -> bool:
        """Take a restart request made at least ``grace_s`` ago; a newer request restarts the wait.

        Held while an update is queued or running, so a restart never cuts into one.
        """
        with self._update_lock, self._restart_lock:
            at = self._restart_requested_at
            if at is None or self._clock() - at < grace_s:
                return False
            if self._update_status.get("state", "idle") in _UPDATE_BUSY_STATES:
                return False
            self._restart_requested_at = None
            self._restart_taken = True
            return True

    def request_button_detection(self) -> None:
        self._button_detection_requested.set()

    def request_slot_action(self, action: str, index: int, ref: str) -> None:
        """Queue a Controller Slots action for the slot at ``index`` that showed ``ref``."""
        with self._slot_actions_lock:
            self._slot_actions.append((action, index, ref))

    def consume_slot_actions(self) -> list[tuple[str, int, str]]:
        """Take every queued controller-slot action, oldest first."""
        with self._slot_actions_lock:
            actions, self._slot_actions = self._slot_actions, []
        return actions

    def request_slot_marker(self, index: int, ref: str, marker_id: int) -> None:
        """Queue a marker picked for the slot at ``index`` that showed ``ref``."""
        with self._slot_actions_lock:
            self._slot_marker_picks.append((index, ref, marker_id))

    def consume_slot_marker_picks(self) -> list[tuple[int, str, int]]:
        """Take every queued marker pick, oldest first."""
        with self._slot_actions_lock:
            picks, self._slot_marker_picks = self._slot_marker_picks, []
        return picks

    def release_camera(self, timeout: float) -> bool:
        """Web thread: have the main loop stop the Pi Camera pipeline; ``True`` once it has.

        A rebuild an earlier change left pending is dropped: served in the same
        pass as this release, it would restart the camera this change is about
        to unload. The change asking for the release requests its own rebuild.
        """
        self._video_rebuild_requested.clear()
        self._camera_released.clear()
        self._camera_release_requested.set()
        return self._camera_released.wait(timeout)

    def consume_camera_release_requested(self) -> bool:
        if self._camera_release_requested.is_set():
            self._camera_release_requested.clear()
            return True
        return False

    def confirm_camera_released(self) -> None:
        self._camera_released.set()

    def request_video_rebuild(self) -> None:
        self._video_rebuild_requested.set()

    def consume_video_rebuild_requested(self) -> bool:
        if self._video_rebuild_requested.is_set():
            self._video_rebuild_requested.clear()
            return True
        return False

    def request_latency(self) -> None:
        """Web thread: start a camera latency run; it reads as running at once, so the dialog polls it."""
        with self._latency_lock:
            self._latency_requested = True
            if self._latency_status.get("state") != "running":
                self._latency_status = {"state": "running", "measured": 0}

    def consume_latency_requested(self) -> bool:
        with self._latency_lock:
            requested, self._latency_requested = self._latency_requested, False
        return requested

    def set_latency_status(self, status: dict[str, Any]) -> None:
        """Main loop: the run as it stands; a Start not taken yet keeps what it set."""
        with self._latency_lock:
            if not self._latency_requested:
                self._latency_status = dict(status)

    def get_latency_status(self) -> dict[str, Any]:
        with self._latency_lock:
            return dict(self._latency_status)

    def consume_button_detection_requested(self) -> bool:
        if self._button_detection_requested.is_set():
            self._button_detection_requested.clear()
            return True
        return False

    def request_button_detection_cancel(self) -> None:
        """Web-triggered cancel of the in-progress wizard. The main loop
        drains this and calls ``exit_button_detection`` so a keyboardless
        operator isn't stranded once the wizard has grabbed exclusive input."""
        self._button_detection_cancel_requested.set()

    def consume_button_detection_cancel_requested(self) -> bool:
        if self._button_detection_cancel_requested.is_set():
            self._button_detection_cancel_requested.clear()
            return True
        return False

    def set_button_detection_active(self, active: bool) -> None:
        if active:
            self._button_detection_active.set()
        else:
            self._button_detection_active.clear()

    def is_button_detection_active(self) -> bool:
        return self._button_detection_active.is_set()

    def request_deb_update(self, service_name: str) -> bool:
        """Queue a GitHub-release .deb update. Returns False if another update is running or a restart is pending."""
        return self._queue_update_request("deb", service_name=service_name)

    def request_local_update(self, service_name: str, *, deb_path: str | None = None) -> bool:
        """Queue an offline install of an operator-uploaded ``.deb``.

        Returns False if another update is running or a restart is pending (same guard as
        :meth:`request_deb_update`).
        """
        return self._queue_update_request("deb-local", service_name=service_name, deb_path=deb_path or "")

    def _queue_update_request(self, kind: str, **fields: str) -> bool:
        """Shared guard and enqueue logic for all update kinds."""
        with self._update_lock:
            if self._update_status.get("state", "idle") in _UPDATE_BUSY_STATES:
                return False
            if self.is_restart_pending() or self.power_action() is not None:
                return False
            # Clear the detached installer's status file only once we've
            # committed to queueing – a rejected duplicate must not wipe a
            # live installer's progress.
            clear_detached_update_state()
            self._update_request = {
                "kind": kind,
                "service_name": (fields.get("service_name") or "").strip() or "openfollow",
                **{k: v for k, v in fields.items() if k != "service_name"},
            }
            self._update_status = {"state": "queued", "message": "Update queued.", "error": ""}
            self._update_requested.set()
            return True

    def consume_update_requested(self) -> dict[str, str] | None:
        """Consume and return pending update request payload, if any."""
        with self._update_lock:
            if not self._update_requested.is_set():
                return None
            self._update_requested.clear()
            request = self._update_request
            self._update_request = None
            if request is None:
                return None
            return dict(request)

    def set_update_status(self, state: str, message: str = "", error: str = "") -> None:
        """Update status shown in the web UI."""
        with self._update_lock:
            self._update_status = {
                "state": state,
                "message": message,
                "error": error,
            }

    def settle_finished_install(self) -> dict[str, str]:
        """The detached installer ended without stopping this process: end the busy state.

        Its own ``failed`` record is kept; otherwise the install either finished
        without restarting this process or ended before it reported anything.
        Returns the status now shown.
        """
        detached = _read_detached_update_state()
        state = detached["state"] if detached else ""
        if detached is not None and state == "failed":
            settled = detached
        elif state == "restarting":
            settled = {
                "state": "failed",
                "message": "Update installed, but OpenFollow was not restarted.",
                "error": "Restart OpenFollow to run it.",
            }
        else:
            settled = {"state": "failed", "message": "Update failed.", "error": "The installer ended without a result."}
        with self._update_lock:
            # Only the install it waited for: a status set since then stands.
            if self._update_status.get("state") == "restarting":
                self._update_status = dict(settled)
            return dict(self._update_status)

    def get_update_status(self) -> dict[str, str]:
        """Return update status.

        While a detached installer is expected (in-memory state
        ``restarting``), its on-disk status file wins so the root-owned
        installer's progress/failure surfaces. Gating on ``restarting``
        keeps a stale terminal file from a prior run from shadowing a
        fresh in-memory status.
        """
        with self._update_lock:
            status = dict(self._update_status)
        if status.get("state") == "restarting":
            detached = _read_detached_update_state()
            if detached is not None:
                return detached
        return status

    def set_update_available(self, latest: str | None) -> None:
        """Record the newest available release tag ("" / None clears the box)."""
        with self._update_available_lock:
            self._update_available = (latest or "").strip()

    def get_update_available(self) -> str:
        """Return the newest available release tag, or "" when up to date."""
        with self._update_available_lock:
            return self._update_available

    def whats_new_pending(self) -> bool:
        """True from an in-app update's first start until What's new is dismissed."""
        return self._whats_new_pending.is_set()

    def dismiss_whats_new(self, version: str) -> None:
        """Mark What's new seen for ``version``, so no later start shows it again."""
        if self._whats_new_pending.is_set():
            self._whats_new_pending.clear()
            _write_whats_new_seen(version)

    # ----- generic privilege password prompt -----------

    def request_privilege_password(
        self,
        *,
        reason: str,
        capability_name: str,
    ) -> bool:
        """Park a new privilege-password prompt for the operator.

        Returns False when another prompt is already in flight (callers
        serialise on a single in-flight prompt; two concurrent workers
        racing would confuse the operator). On success, the web modal
        renders the prompt on its next poll.
        """
        with self._privilege_lock:
            if self._privilege_request is not None:
                return False
            self._privilege_request = {
                "reason": reason,
                "capability_name": capability_name,
            }
            # Reset the result slot so a stale prior submit can't
            # leak into this prompt.
            self._privilege_password = None
            self._privilege_password_cancelled = False
            self._privilege_password_event.clear()
            return True

    def pending_privilege_password_request(self) -> dict[str, str] | None:
        """Snapshot of the active prompt (or ``None`` when idle).

        Returned dict is a copy so callers can render from it without
        risking a concurrent clear from the consume path.
        """
        with self._privilege_lock:
            if self._privilege_request is None:
                return None
            return dict(self._privilege_request)

    def submit_privilege_password(self, password: str) -> None:
        """Hand the operator-typed password to the parked worker."""
        with self._privilege_lock:
            self._privilege_password = password
            self._privilege_password_cancelled = False
            self._privilege_password_event.set()

    def cancel_privilege_password(self) -> None:
        """Operator dismissed the modal. Wake the worker so it can
        surface a clean cancellation error instead of timing out."""
        with self._privilege_lock:
            self._privilege_password = None
            self._privilege_password_cancelled = True
            self._privilege_password_event.set()

    def consume_privilege_password(self, timeout: float) -> str | None:
        """Block until submit/cancel/timeout. Returns the password on
        success, ``None`` on cancel/timeout.

        Clears ``_privilege_request`` after consumption so the next
        :func:`pending_privilege_password_request` poll sees idle
        state – both UI surfaces then dismiss the prompt overlay.
        """
        signaled = self._privilege_password_event.wait(timeout=timeout)
        with self._privilege_lock:
            # Race window: ``wait`` returned False but the producer
            # set the event before we acquired the lock. Re-check
            # under the lock so a late submission isn't dropped.
            if not signaled and self._privilege_password_event.is_set():
                signaled = True
            if not signaled:
                # Timeout – clear the active prompt so the UI dismisses
                # the modal. The caller of ``consume`` raises a clean
                # "cancelled or timed out" PrivilegeError.
                self._privilege_request = None
                return None
            password = self._privilege_password
            cancelled = self._privilege_password_cancelled
            self._privilege_password = None
            self._privilege_password_cancelled = False
            self._privilege_password_event.clear()
            self._privilege_request = None
        if cancelled:
            return None
        return password

    # ----- detection install/uninstall -------------------------------

    def try_claim_detection_install(
        self,
        *,
        action: str,
        extra: str,
        message: str = "",
    ) -> bool:
        """Atomically transition the detection-install slot to ``running``.

        Returns True when the caller claimed the slot and should kick off
        the worker; False when another install is already in flight.
        Combines lock acquisition + state mutation so a double-click can't
        race two threads past the same check.

        Rejects only the ``running`` state. A new claim is permitted
        directly from ``success`` / ``error``: the polling endpoint
        dismisses terminal states within ~1 s, and a fresh claim before
        that tick is itself an implicit dismissal of the prior result.
        """
        with self._detection_install_lock:
            if self._detection_install_status.get("state") == "running":
                return False
            self._detection_install_status = {
                "state": "running",
                "extra": extra,
                "action": action,
                "message": message,
                "tail": "",
            }
            return True

    def set_detection_install_status(
        self,
        *,
        state: str,
        message: str = "",
        tail: str = "",
        extra: str | None = None,
        action: str | None = None,
    ) -> None:
        """Update the detection install/uninstall job status.

        The worker thread calls this to publish its terminal state
        (``success`` / ``error``) plus the trailing pip output for the UI
        tail block. ``extra`` and ``action`` default to whatever the
        running job recorded – except when transitioning to ``idle``,
        where omitted values reset to empty so the post-dismissal snapshot
        matches the initial-state shape instead of carrying stale ids.
        """
        with self._detection_install_lock:
            current = self._detection_install_status
            default_extra = "" if state == "idle" else current.get("extra", "")
            default_action = "" if state == "idle" else current.get("action", "")
            self._detection_install_status = {
                "state": state,
                "extra": extra if extra is not None else default_extra,
                "action": action if action is not None else default_action,
                "message": message,
                "tail": tail,
            }

    def get_detection_install_status(self) -> dict[str, str]:
        """Return a copy of detection install/uninstall job status."""
        with self._detection_install_lock:
            return dict(self._detection_install_status)


# ---------------------------------------------------------------------------
# Application Runtime Services
# ---------------------------------------------------------------------------


def _start_daemon(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True, name="PersonDetector-Build").start()


# How long a web request waits for the main loop to start or stop a recording.
_RECORDING_ANSWER_S = 5.0
# How long an Apply waits for the web UI to serve at its new address before it answers.
_WEB_REBIND_WAIT_S = 3.0
# How long a stop waits for a change that is still being saved; inside the unit's ``TimeoutStopSec``.
_SAVE_WAIT_S = 20.0
# How often the same refusal of an OSC start is logged while a sender repeats it.
_OSC_REFUSAL_REPEAT_S = 5.0
# How old the answer which detection packages are missing may get.
_DETECTION_DEPS_TTL_S = 5.0


def _idle_add_once(work: Callable[[], None]) -> None:
    """Run ``work`` once on the GTK main loop, at the frame timeout's priority so a busy loop still runs it."""
    from gi.repository import GLib

    def run() -> bool:
        work()
        return False

    GLib.idle_add(run, priority=GLib.PRIORITY_DEFAULT)


class AppRuntimeServices:
    """Grouped startup and per-frame services for OpenFollowApp."""

    def __init__(self, app: OpenFollowApp) -> None:
        self._app = app
        self._shutdown_in_progress = False
        self._is_pi = self._is_raspberry_pi()
        support = platform_support.current()
        if not support.supported:
            logger.warning("%s. %s", support.title, support.step)
        fallback = kiosk_display.current()
        if fallback is not None:
            logger.warning("%s. %s", fallback.title, fallback.step)
        # The kiosk runs on a virtual display: the Operator Screen draws, and nobody can see it.
        self._no_screen = fallback is not None and not fallback.screen
        self._camera_setup_lock = threading.Lock()
        # Central registry of input-binding ownership, pre-populated with
        # the movement-key reservations under owner "system:movement".
        from openfollow.configuration import RESERVED_MOVEMENT_KEYS
        from openfollow.input.conflicts import default_registry

        self._conflict_registry = default_registry(RESERVED_MOVEMENT_KEYS)
        # How the web UI's interface pin resolved, recorded by
        # ``_resolve_web_bind`` and read back by the panel's advisory.
        self._web_bind_status = ""
        self._web_bind_banner = ""
        self._web_bind_resolved_ip = ""
        self._web_bind_pin_at_start: tuple[str, str] = ("", "")
        self._web_bind_down_polls = 0
        self._overlay_renderer: CairoOverlayRenderer | None = None  # set in init_video
        self._hud_render: HudRenderThread | None = None  # set in init_video when there is a screen
        self._recording: RecordingService | None = None  # set in init_video
        # The last OSC start refused, and when it was logged.
        self._osc_refusal = ("", 0.0)
        self._latency_probe = LatencyProbe()
        # The display's monotonic clock in µs; the probe's frames, flashes and steps all read it.
        self._monotonic_us: Callable[[], int] = monotonic_us
        self._system_stats: SystemStatsCollector | None = None  # set in init_video
        self._person_detector: PersonDetector | None = None  # set in init_video if enabled
        # The interface an unpinned OSC multicast group belongs on, by index, as of the last network poll,
        # and whether there was none since it was last joined.
        self._osc_group_index = 0
        self._osc_group_lost = False
        self._deferred_video: tuple[GstNativeSinkReceiver, PersonDetector | None, Callable[[], None]] | None = None
        # A detector is built off the frame loop and wired back on it; tests run both in place.
        self._off_main_thread: Callable[[Callable[[], None]], None] = _start_daemon
        self._on_main_thread: Callable[[Callable[[], None]], None] = _idle_add_once
        # Bumped by every detection change, so a build a later change overtook is dropped.
        self._detector_builds = 0
        # One build at a time: the one in flight, and the newest request waiting for it.
        self._detector_building: int | None = None
        self._queued_detector_build: tuple[int, DetectionConfig, Callable[[], None] | None] | None = None

        self._frame_metrics = FrameMetrics()
        self._frame_start_time = 0.0
        self._runtime_stats_interval = 0.25
        self._last_runtime_stats_publish = 0.0
        self._runtime_stats_lock = threading.Lock()
        self._runtime_stats_snapshot: dict[str, Any] = self._default_runtime_stats_snapshot()
        # Decided at each stats publish; the HUD, /api/stats and the web marker table all read this.
        self._control_conflicts: tuple[ControlConflict, ...] = ()
        # Viewed markers one peer controls, by marker id: that peer's address, decided with the conflicts.
        self._remote_controllers: dict[int, str] = {}
        # Markers this station gave up: their own position, lift and when (monotonic).
        self._released_markers: dict[int, tuple[Vec3, float, float]] = {}
        # From the same publish: how the one peer controlling a marker drives it, for that marker's card.
        self._remote_control_values: dict[int, ControlValues] = {}
        # What the last detection-deps probe found, and when it started; None before the first.
        self._detection_deps: list[str] = []
        self._detection_deps_probed_at: float | None = None
        self._detection_deps_probe: threading.Thread | None = None

        self._setup_gc_tuning()

        # Pre-allocated NumPy buffers (reduce array allocation churn)
        self._cam_params_buffer = np.zeros(7, dtype=np.float64)
        self._unproject_cam_buffer = np.zeros(7, dtype=np.float64)
        self._screen_point_buffer = np.zeros((1, 2), dtype=np.float64)
        # Detection pin points and feet heights between detector steps.
        self._pin_unproject_cache = UnprojectCache()

        # Unified OSC service: one shared client cache and listener for
        # zone OSC output, marker OSC input, and the transmitter system.
        # Created eagerly because the constructor opens no sockets – all
        # I/O happens on first send / listener start.
        from openfollow.operator_messages import OperatorMessageStore
        from openfollow.osc.service import OscService
        from openfollow.osc.transmitter import OscTransmitterManager
        from openfollow.zones.engine import ZoneEngine
        from openfollow.zones.heights import ZoneHeights

        self._osc_service: OscService = OscService()
        # Where each OSC destination's pinned interface sends from.
        self._osc_egress = OscEgressTable()
        # Store for OSC-driven operator messages; written by the OSC adapter,
        # read by the overlay builder. Created eagerly – it owns no I/O.
        self._operator_message_store = OperatorMessageStore()
        self._osc_transmitter_manager: OscTransmitterManager | None = None
        self._zone_engine: ZoneEngine | None = None
        self._last_zone_eval: float = 0.0
        self._zone_heights = ZoneHeights()
        # Reused buffers for detection-to-world unprojection during zone eval
        self._zone_cam_buffer = np.zeros(7, dtype=np.float64)
        self._zone_screen_buffer = np.zeros((1, 2), dtype=np.float64)

        # Shared status flags surfaced by the operator-screen badge. A
        # subsystem writes, per key, one of:
        #   * a ``str``                          -> "error" row (red),
        #   * a ``(level, message)`` tuple, ``level`` one of the status
        #     levels: ``"error"``, ``"caution"``, ``"info"``, ``"success"``,
        #   * ``None`` to clear the condition.
        # The badge consumer filters falsy values. Created eagerly so
        # subsystem constructors can write into it before init_* runs.
        self._status_flags: dict[str, StatusFlagValue] = {}
        self.video_recovery = RecoveryNotice()

        # MIDI subsystem. Constructed eagerly (no I/O); ``init_midi``
        # opens listener ports for each configured alias later.
        from openfollow.input.midi import MidiSubsystem

        self._midi: MidiSubsystem = MidiSubsystem(
            status_flags=self._status_flags,
            locked=lambda: is_surface_locked(self._app),
        )

        # Virtual fader bus: eight normalised 0-1 faders bridging gamepad
        # / MIDI / unsourced inputs to downstream consumers. Constructed
        # eagerly with the persisted config so subscribers can register
        # before init runs and reads see coherent defaults from frame one.
        from openfollow.input.faders import VirtualFaderBus

        self._virtual_faders: VirtualFaderBus = VirtualFaderBus(
            faders_config=self._app._config.virtual_faders,
        )

        # MIDI → virtual-fader dispatch: bridges the MIDI event stream
        # onto the fader bus for any fader with ``source_kind == "midi"``.
        # The subscription is wired in ``init_midi`` so it tracks the
        # subsystem lifecycle and re-attaches idempotently on hot-reload.
        from openfollow.input.fader_dispatch import MidiFaderDispatcher

        self._midi_fader_dispatcher: MidiFaderDispatcher = MidiFaderDispatcher(self._virtual_faders)

        # MIDI Learn broker for the OSC binding form's Capture button.
        # Constructed eagerly so the route layer can read the idle state
        # from the first request without a startup race; arms a one-shot
        # subscription on each Capture click.
        from openfollow.web.midi_capture import MidiCaptureBroker

        self._midi_capture_broker: MidiCaptureBroker = MidiCaptureBroker(
            self._midi,
        )

        # Privilege broker: owns the ``sudo -n -l`` probe + per-action
        # password prompt for every subsystem that needs root. Created
        # before the network adapter so adapter constructors can take it.
        # The prompter is wired to the WebCommandQueue's
        # ``request_privilege_password`` slot; the web modal is the only
        # surface that consumes it.
        from openfollow.privilege import PrivilegeBroker
        from openfollow.privilege.broker import Prompter
        from openfollow.privilege.capabilities import Capability

        web_commands = getattr(app, "_web_commands", None)

        def _prompt_for_password(capability: Capability, reason: str) -> str | None:
            # The ``web_commands is None`` case sets ``prompter=None`` at
            # the broker constructor below, so this closure only runs when
            # web_commands is real; the assert narrows for mypy.
            assert web_commands is not None
            if not web_commands.request_privilege_password(
                reason=reason,
                capability_name=capability.name,
            ):
                # Another prompt is already in flight. Refuse rather than
                # blocking on a queue serving a different worker – the
                # operator would otherwise see the wrong reason text.
                return None
            password: str | None = web_commands.consume_privilege_password(
                timeout=300.0,
            )
            return password

        self._privilege_broker = PrivilegeBroker(
            prompter=_prompt_for_password if web_commands is not None else None,
        )
        self.station_power = StationPower(self._privilege_broker)
        self.clock_sync = ClockSync(self._privilege_broker, self._discovered_stations, self._hears_stations)
        # Saving the diagnostics bundle to a drive; built with the web server it collects through.
        self.diagnostics_export: DiagnosticsExport | None = None
        self.auto_diagnostics: AutoDiagnostics | None = None
        # What ends this run, for the bundle its stop takes; empty after a crash, whose bundle the next run takes.
        self.stop_kind = "stop"
        _ = Prompter  # keep import alive for typing.TYPE_CHECKING readers

        # Network adapter: auto-detect NM / dhcpcd / psutil at startup.
        # Lazy import so the optional subprocess probing runs once per
        # app launch.
        from openfollow.network.detect import select_adapter as _select_network_adapter

        # Built lazily on the first housekeeping poll so construction stays
        # free of interface enumeration.
        self._network_observer: NetworkPlaneObserver | None = None
        self._automatic_interface: AutomaticInterface | None = None
        # Whether the station interface has been seen without an address since
        # the followers were last repointed.
        self._station_saw_outage = False
        # Consecutive polls the station interface has looked addressless, and
        # whether the followers have already been told to go quiet for it.
        self._station_down_polls = 0
        self._station_suspended = False
        # Whether the station interface lost its address since PSN output last opened on it.
        self._psn_output_stale = False

        backend_choice = self._network_backend_choice(app)
        self._network_adapter = _select_network_adapter(
            backend_choice,
            broker=self._privilege_broker,
        )
        # Serialise web-driven apply / renew so two concurrent requests
        # can't race the host's network state.
        self._network_op_lock = threading.Lock()
        # The backend reading the web UI's network sections render from, as
        # (ticket, when it completed, reading). Each read takes a ticket as it
        # starts; one started before the stored reading, or before a network
        # change or a Scan (the floor), is not kept.
        self._network_reading_lock = threading.Lock()
        self._network_reading: tuple[int, float, NetworkReading] | None = None
        self._network_reading_ticket = 0
        self._network_reading_floor = 0
        self._hostname_lock = threading.Lock()
        self._hostname_wanted = ""
        self._fqdn_lock = threading.Lock()
        self._fqdn_generation = 0
        # The name the DHCP side was last set to and what came of it, replaced whole.
        self._fqdn_last: tuple[str, ApplyResult] | None = None
        # Lets the save's response leave before the links it travels on drop.
        self._fqdn_reconnect_delay_s = 1.0

        if not gst_runtime_available():
            logger.critical("GStreamer not available. Native sink mode requires GStreamer.")
            sys.exit(1)

    @property
    def network_adapter(self) -> NetworkAdapter:
        """Host-network adapter (NM / dhcpcd / psutil)."""
        return self._network_adapter

    @contextlib.contextmanager
    def network_change(self) -> Iterator[None]:
        """Held around every change to the host's network configuration, from the
        web UI and the Operator Screen alike; the web UI reads the network again after."""
        with self._network_op_lock:
            try:
                yield
            finally:
                self._forget_network_reading()

    @property
    def privilege_broker(self) -> PrivilegeBroker:
        """Per-capability sudo probe + on-demand password prompt."""
        return self._privilege_broker

    @staticmethod
    def _network_backend_choice(app: OpenFollowApp) -> str:
        """Read ``[network] backend`` from config, default ``"auto"``."""
        cfg = getattr(app, "_config", None)
        if cfg is None:
            return "auto"
        network_section = getattr(cfg, "network", None)
        if network_section is None:
            return "auto"
        return str(getattr(network_section, "backend", "auto") or "auto")

    @staticmethod
    def _is_raspberry_pi() -> bool:
        for path in (
            Path("/proc/device-tree/model"),
            Path("/sys/firmware/devicetree/base/model"),
            Path("/proc/cpuinfo"),
        ):
            try:
                text = path.read_text(encoding="utf-8", errors="ignore").strip("\x00").lower()
            except OSError:
                continue
            if "raspberry pi" in text:
                return True
        return False

    @staticmethod
    def _setup_gc_tuning() -> None:
        """Configure Python GC for real-time performance.

        Raises the gen-0 threshold from the default 700 to 2000
        allocations, trading rarer GC runs for slightly longer pauses.
        """
        current_threshold = gc.get_threshold()
        gc.set_threshold(2000, 15, 15)
        new_threshold = gc.get_threshold()
        logger.info(
            "GC tuning: threshold increased from %s to %s",
            current_threshold,
            new_threshold,
        )

    def init_canvas(self) -> None:
        cfg = self._app._config
        win = GtkNativeSinkWindow(
            max(1, int(cfg.window_width)),
            max(1, int(cfg.window_height)),
        )
        if self._is_pi or os.environ.get(KIOSK_ENV) == "1":
            win.fullscreen()
        self._app._canvas = win

        # Hide the pointer at startup unless mouse input is enabled. A
        # desktop compositor would otherwise park a cursor over the video
        # with no mouse attached; Cage draws none, so it's a no-op there.
        win.set_pointer_base_visible(cfg.controller.mouse_enabled)

        self._apply_window_title(cfg.psn_system_name)

        self._app._canvas.add_event_handler(self._app._on_key_down, "key_down")
        self._app._canvas.add_event_handler(self._app._on_key_up, "key_up")
        self._app._canvas.add_event_handler(self._app._on_wheel, "wheel")
        self._app._canvas.add_event_handler(self._app._on_resize, "resize")
        self._app._canvas.add_event_handler(self._app._on_pointer_down, "pointer_down")
        self._app._canvas.add_event_handler(self._app._on_pointer_move, "pointer_move")
        self._app._canvas.add_event_handler(self._app._on_pointer_up, "pointer_up")
        self._app._canvas.add_event_handler(self._app._on_close, "close")
        self._app._canvas.add_event_handler(self._app._on_blur, "blur")

    def _apply_window_title(self, title: str) -> None:
        window_title = title.strip() or "OpenFollow"
        canvas = self._app._canvas
        if canvas is not None and hasattr(canvas, "set_title"):
            canvas.set_title(window_title)

    def init_camera(self) -> None:
        self._app._camera = Camera.from_config(self._app._config.camera)

    def _seed_bundled_detection_models(self, cfg: AppConfig) -> None:
        """Copy bundled tier models into the resolved storage ``models/`` folder.

        No-op when nothing is bundled (a source checkout) or on any I/O error –
        seeding is best-effort and must never block startup.
        """
        from openfollow.model_seed import bundled_models_dir, seed_bundled_models
        from openfollow.video.detection import resolve_detection_storage_path

        source = bundled_models_dir()
        if source is None:
            return
        storage_root = Path(resolve_detection_storage_path(cfg.detection.storage_path))
        seed_bundled_models(source, storage_root / "models")

    def _choose_gl_display(self, canvas: Any) -> Any:
        """The GL Operator Screen where the platform supports it, else None for the Cairo one."""
        if not all(hasattr(canvas, name) for name in _GL_CANVAS_HOOKS):
            return None
        from openfollow.video import gl_display

        setting = self._app._config.display.operator_screen
        reason = gl_display.gl_display_blocker(setting) or gl_display.probe_gl_context(canvas.gdk_window())
        if reason is not None:
            logger.info("Operator Screen: Cairo (%s)", reason)
            return None
        try:
            display = gl_display.GlDisplay()
        except Exception as exc:
            # Say a desktop GStreamer without plugins-bad, which has the display's fakevideosink.
            logger.warning("Operator Screen: Cairo (the GL display could not be built: %s)", exc)
            return None
        logger.info("Operator Screen: GL display")
        # Before the area is embedded: embedding a widget in the shown window realizes it there and then.
        display.on_unavailable = self._fall_back_to_cairo
        return display

    def _fall_back_to_cairo(self, reason: str) -> None:
        """The GL display failed while running: hand the Operator Screen to Cairo without a restart."""
        from openfollow.video.receiver import PipelineStuckError

        logger.warning("GL display unavailable (%s): the Operator Screen falls back to Cairo", reason)
        canvas, hud = self._app._canvas, self._hud_render
        if canvas is None or hud is None:
            return
        canvas.detach_gl_display()
        hud.set_layered(False)
        canvas.attach_hud(hud.paint, tick=hud.tick)
        receiver = self._app._video_receiver
        if receiver is None:
            return
        try:
            # A held network input is still waiting for the station's address.
            receiver.drop_display(play=self._deferred_video is None)
        except PipelineStuckError:
            logger.error(
                "GL display fallback: the video pipeline did not stop; its next rebuild uses the platform sink"
            )

    def init_video(self) -> None:
        overlay = CairoOverlayRenderer()
        self._overlay_renderer = overlay
        self._init_overlay_state(overlay)

        # System stats collector (CPU, RAM, temperature). Pass the
        # resolved-source-IP as a callable, not a literal: ``init_video``
        # runs BEFORE the startup network wait ends, so a literal
        # would often capture ``""`` (DHCP pending) or a transient fallback
        # and stick with it for the whole session. The lazy form
        # re-resolves on each ~1 s update tick.
        self._system_stats = SystemStatsCollector(
            update_interval=1.0,
            preferred_ip=self._resolved_source_ip,
            power=system_power_monitor(),
        )

        canvas = self._app._canvas
        # ``init_canvas`` runs before ``init_video``, so canvas is non-None
        # at runtime; the assert is a strict-mode narrowing aid.
        assert canvas is not None, "init_canvas must run before init_video"
        cfg = self._app._config

        from openfollow.video.inputs import get_input_class

        input_cls = get_input_class(cfg.video_source_type)
        input_config = input_cls.runtime_config(cfg) if input_cls else {}
        # A network input would look up, check its pin and dial before the station has an address,
        # so it is built and started with the network services.
        held = input_cls is not None and input_cls.source_kind is not SourceKind.LOCAL
        # Resolves while detection and the display are set up, so the first build reads the answer.
        if input_cls is not None and not held:
            input_cls.prefetch(input_config)

        # Seed the pre-shipped quality-tier models into the storage folder so
        # detection (and the web tier picker) works offline out of the box.
        # No-op on a source checkout. Runs before the web server starts.
        self._seed_bundled_detection_models(cfg)

        # Optional person detection (lazy import, zero cost when disabled)
        detector = None
        if self.detection_config().enabled:
            from openfollow.video.detection import (
                PersonDetector,
                check_detection_dependencies,
            )

            missing = check_detection_dependencies(cfg.detection)
            if missing:
                logger.warning(
                    "Person detection enabled but required packages are missing: %s. "
                    "Install with: pip install openfollow[detection]",
                    ", ".join(missing),
                )
            else:
                detector = PersonDetector(cfg.detection)

        # Video preview for web UI
        from openfollow.video.preview import PreviewProvider, SnapshotProvider

        self._preview_provider = PreviewProvider()
        self._snapshot_provider = SnapshotProvider()

        from openfollow.runtime.app_modes import save_source_pick

        gl_display = self._choose_gl_display(canvas)
        receiver = GstNativeSinkReceiver(
            display=gl_display,
            source_type=cfg.video_source_type,
            input_config=input_config,
            overlay_renderer=overlay,
            on_widget_changed=canvas.embed_widget,
            on_source_picked=lambda field, value: save_source_pick(self._app, field, value),
            detector=detector,
            preview_provider=self._preview_provider,
            snapshot_provider=self._snapshot_provider,
            stall_timeout=cfg.stall_timeout,
            heal_interval=cfg.heal_interval,
            iface_name=self._iface_display_name,
        )
        if gst_runtime_available():
            from gi.repository import Gst

            self._recording = RecordingService(Gst)
            self._recording.mark_interrupted()
            receiver.set_recorder(self._recording)

        # Create pipeline - may fail if no source, but receiver handles this gracefully
        try:
            if not held:
                receiver.create_pipeline()
            widget = receiver.get_sink_widget()
            if widget is not None:
                canvas.embed_widget(widget)
        except Exception as e:
            logger.warning("Failed to create video pipeline: %s", e)

        # The display tick, not video buffer flow, paces the HUD, so a 0 fps source cannot freeze it.
        # The tick starts and shows pictures drawn on the HUD render thread; the draw callback only pastes.
        if hasattr(canvas, "attach_hud"):
            self._hud_render = HudRenderThread(overlay, layered=gl_display is not None, refresh_us=self._monotonic_us)
            self._hud_render.on_flash_shown = self._latency_probe.presented
            if gl_display is not None:
                from openfollow.video.gl_display import ScreenFlash

                gl_display.flash = ScreenFlash(self._latency_probe.screen_level, self._latency_probe.presented)
                gl_display.set_hud(self._hud_render)
                canvas.attach_gl_display(gl_display, tick=self._hud_render.tick)
            else:
                canvas.attach_hud(self._hud_render.paint, tick=self._hud_render.tick)
            receiver.set_display_frame_listener(self._hud_render.video_frame)

        self._app._video_receiver = receiver
        if held:
            assert input_cls is not None
            self._deferred_video = (receiver, detector, functools.partial(input_cls.prefetch, input_config))
        else:
            self._start_video(receiver, detector)
        # Started only once nothing above can raise: a failed start would strand the thread.
        if self._hud_render is not None:
            self._hud_render.start()

    def start_deferred_video(self) -> None:
        """Start the network video input ``init_video`` held back; a no-op when it held none."""
        deferred, self._deferred_video = self._deferred_video, None
        if deferred is not None:
            receiver, detector, prefetch = deferred
            prefetch()
            # play() builds the pipeline it was not given.
            self._start_video(receiver, detector)

    def _start_video(self, receiver: GstNativeSinkReceiver, detector: PersonDetector | None) -> None:
        # Tear the already-started receiver/detector down before re-raising, so a failed start leaks no threads.
        try:
            receiver.start()
            self._app._video_logged = False
            self._app._video_aspect = None

            # Adopt the detector only once the receiver is up; the receiver
            # holds its own ``detector`` ref and tears it down on ``stop()``.
            self._person_detector = detector
            if self._person_detector is not None:
                self._person_detector.start()
        except Exception:
            try:
                receiver.stop()
            except Exception:
                logger.exception("Video receiver stop after failed init raised.")
            self._app._video_receiver = None
            self._person_detector = None
            raise

    def _init_overlay_state(self, overlay: CairoOverlayRenderer) -> None:
        """Populate initial overlay state from config."""
        state = build_initial_overlay_state(self._app._config)
        overlay.state = state

    def _resolved_source_ip(self) -> str:
        """Return the concrete IP to bind the station's own sockets to.

        Central resolution point for the iface-pin model: ``init_psn`` /
        ``init_psn_receiver`` / the marker-catalog sync all route through here
        so they agree on the same validated address.

        **Not fail-closed, and not for binding.** A configured station
        interface with no address collapses to ``""`` here, and every socket
        reads an empty source as *auto-detect* - so binding to this value puts
        the station on whatever interface happens to be up, which is the
        outcome the pin exists to prevent.

        Use it only where an unknown address is harmless: a displayed IP, or a
        worker that skips when there is no address. Anything that **binds** -
        PSN in and out, marker-catalog sync - must call
        :meth:`station_source_ip_or_none` and not start on ``None``.
        """
        return self.station_source_ip_or_none() or ""

    def station_source_ip_or_none(self) -> str | None:
        """Station bind address, or ``None`` when its interface has no address.

        ``None`` and ``""`` are different: ``""`` means nothing is configured
        and auto-detect found nothing, while ``None`` means the operator chose
        an interface that is currently down - which must stop the plane, not
        move it.
        """
        from openfollow.net_utils import resolve_plane_source_ip

        resolved, status = resolve_plane_source_ip("", self._app._config.psn_source_iface)
        if status == "down":
            # Deliberately quiet. This is a query, called once a second by the
            # stats collector and again by the online-sync and beacon providers,
            # so logging here put an identical ERROR line in the journal every
            # second for the whole outage - burying the one thing an operator
            # reading it is looking for. ``init_psn`` logs the startup decision
            # and the network observer logs the down and up edges.
            return None
        return resolved

    def _build_network_planes(self) -> list[Plane]:
        """Every plane the observer follows, in report order.

        Later PRs add a row each (web UI, RTTrPM, OSC destinations, video
        input); each is one entry here and needs no observer changes.
        """
        from openfollow.net_utils import resolve_plane_source_ip

        def _resolver(
            pin_getter: Callable[[], str],
            *,
            follows_station: bool,
        ) -> Callable[[], tuple[str, ResolveStatus, str]]:
            def _resolve() -> tuple[str, ResolveStatus, str]:
                pin = pin_getter()
                station = self._app._config.psn_source_iface if follows_station else ""
                address, status = resolve_plane_source_ip(pin, station)
                return address, status, plane_source_iface(pin, station)

            return _resolve

        def _psn_outage() -> None:
            self._psn_output_stale = True

        def _apply_psn(address: str) -> None:
            server = self._app._server
            receiver = self._app._psn_receiver
            if receiver is not None:
                if server is not None and server.bound_source_ip() == address and not self._psn_output_stale:
                    # Only the input is missing: its retries must not interrupt the output.
                    receiver.rebind(address, source_iface=self._app._config.psn_source_iface)
                    return
                # Its old binding died with the address, so there is none to hold the output back for.
                receiver.stop()
            input_failure = self.apply_psn_source_ip_change(address)
            if input_failure is not None:
                raise input_failure

        def _current_psn() -> str | None:
            # The output's address; the input's alone when the output never started.
            server = self._app._server
            if server is not None:
                return server.bound_source_ip()
            receiver = self._app._psn_receiver
            return receiver.bound_source_ip() if receiver is not None else None

        def _psn_complete() -> bool:
            # PSN input belongs to the plane: one that did not bind beside the output is a failure to retry.
            receiver = self._app._psn_receiver
            return receiver is None or not receiver.enabled or receiver.bound_source_ip() == _current_psn()

        def _suspend_psn() -> None:
            # Both directions, and both attempted even if the first raises:
            # leaving the receiver joined on a dead address would keep viewer
            # markers showing stale positions, which is the thing this exists
            # to prevent.
            errors: list[Exception] = []
            for service in (self._app._server, self._app._psn_receiver):
                if service is None:
                    continue
                try:
                    service.stop()
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
            if errors:
                raise errors[0]

        def _apply_otp(_address: str) -> None:
            # The orchestrator re-resolves the pin itself, so it always binds
            # the address this poll just observed.
            self.apply_otp_output_change(self.otp_config())

        def _current_otp() -> str | None:
            server = self._app._otp_server
            return server.bound_source_ip() if server is not None else None

        def _suspend_otp() -> None:
            if self._app._otp_server is not None:
                self._app._otp_server.stop()

        def _apply_rttrpm(_address: str) -> None:
            self.apply_rttrpm_output_change(self.rttrpm_config())

        def _current_rttrpm() -> str | None:
            server = self._app._rttrpm_server
            return server.bound_source_ip() if server is not None else None

        def _suspend_rttrpm() -> None:
            if self._app._rttrpm_server is not None:
                self._app._rttrpm_server.stop()

        def _video_runtime() -> tuple[str, str]:
            # The pin the running input is built from (the station's for a
            # blank pin, nothing where none governs it) and the host it reaches.
            from openfollow.video.inputs import get_input_class
            from openfollow.video.inputs._pin import config_pin

            input_cls = get_input_class(self._app._config.video_source_type)
            if input_cls is None or not input_cls.pins_interface:
                return "", ""
            config = input_cls.runtime_config(self._app._config)
            return config_pin(config), input_cls.route_target(config)

        def _video_pin() -> str:
            return _video_runtime()[0]

        def _video_is_local() -> bool:
            from openfollow.video.inputs._pin import is_local_destination

            return is_local_destination(_video_runtime()[1])

        def _video_pinned() -> bool:
            # Nothing pinned at all leaves the camera to the routing table: nothing to follow.
            return bool(_video_pin() and self._app._video_receiver is not None)

        def _current_video() -> str | None:
            receiver = self._app._video_receiver
            return receiver.pinned_to if receiver is not None else None

        def _apply_video(address: str) -> None:
            receiver = self._app._video_receiver
            # A source on this station kept running through the outage.
            if receiver is not None and receiver.pinned_to == address and _video_is_local():
                return
            from openfollow.video.inputs import _pin

            # A lookup made while the interface had no address may have failed for want of a route.
            _pin.forget_failure(_video_runtime()[1])
            self.swap_video(self._app._config)

        def _suspend_video() -> None:
            receiver = self._app._video_receiver
            # Traffic to this station never leaves the box, so no outage stops it.
            if receiver is not None and not _video_is_local():
                receiver.release_for_pin(f"{self._iface_display_name(_video_pin())} has no address")

        def _video_outage() -> None:
            receiver = self._app._video_receiver
            if receiver is not None and not _video_is_local():
                receiver.mark_pin_down(f"{self._iface_display_name(_video_pin())} has no address")

        def _rttrpm_pinned() -> bool:
            # Unpinned, the OS routes it: no interface to follow, and the
            # auto-detected address would never match its unbound socket.
            cfg = self.rttrpm_config()
            if not cfg.enabled or is_loopback_host(cfg.host):
                return False
            iface = plane_source_iface(cfg.source_iface, self._app._config.psn_source_iface)
            # Stranded on loopback, no address it gains can make it send: nothing for the observer to follow.
            return bool(iface) and strands(iface, cfg.host) is None

        def _start_osc_listener() -> None:
            # A failed restart leaves no listener: rebuild it from the config, raising while it cannot bind.
            if self._osc_service.listener_status()["port"] is None and self._app._input_manager is not None:
                self._app._input_manager.resume_osc()

        _resolve_osc_input_iface = _resolver(lambda: self._app._config.osc.listen_iface, follows_station=True)

        def _osc_input_follows_iface() -> bool:
            # Config only. Unpinned, the membership is the routing table's to
            # choose; with no group configured the pin governs nothing. Either
            # way the plane follows the wildcard listener instead, which with a
            # group rejoins when the routing table names another interface.
            cfg = self._app._config.osc
            pinned = plane_source_iface(cfg.listen_iface, self._app._config.psn_source_iface)
            return bool(cfg.multicast_group and pinned)

        def _osc_group_moved() -> bool:
            # With no address there is nothing to join on. Once one is back the group is joined anew even on
            # the same index: an adapter that was away may have kept it and lost the membership.
            index = self._osc_group_index
            held = self._osc_service.listener_status()["multicast_index"]
            return bool(index) and (self._osc_group_lost or held != index)

        def _resolve_osc_input() -> tuple[str, ResolveStatus, str]:
            if _osc_input_follows_iface():
                return _resolve_osc_input_iface()
            # Bound on every interface: nothing to resolve and never down.
            group = self._app._config.osc.multicast_group
            self._osc_group_index = unpinned_multicast_iface(group)[1] if group else 0
            if group and not self._osc_group_index:
                self._osc_group_lost = True
            return _OSC_LISTENER_ANY, "primary", ""

        def _apply_osc_input(address: str) -> None:
            if not _osc_input_follows_iface():
                _start_osc_listener()
                if _osc_group_moved() and not self._osc_service.set_multicast_iface("", rejoin=True):
                    raise OSError("could not join the OSC multicast group")
                if self._osc_group_index:
                    self._osc_group_lost = False
                return
            # Rebinds the listener so the group follows the interface. The
            # membership cannot be dropped once the address it was taken on is
            # gone - the kernel calls that drop a success and releases nothing
            # - so closing the socket is what releases it.
            #
            # A refused join has to raise. The observer reads a returning apply
            # as success - it clears the outage, logs that the output resumed
            # and starts the poll again with no backoff - so swallowing the
            # False would retry once a second forever while reporting health.
            _start_osc_listener()
            cfg = self._app._config
            if not self._osc_service.set_multicast_iface(
                address, plane_source_iface(cfg.osc.listen_iface, cfg.psn_source_iface)
            ):
                raise OSError(f"could not join the OSC multicast group via {address}")

        def _current_osc_input() -> str | None:
            status = self._osc_service.listener_status()
            if not _osc_input_follows_iface():
                return None if status["port"] is None or _osc_group_moved() else _OSC_LISTENER_ANY
            if not status["multicast_joined"]:
                return None
            iface = status["multicast_iface"]
            return None if iface is None else str(iface)

        def _suspend_osc_input() -> None:
            # Unicast and broadcast keep arriving without the membership.
            _start_osc_listener()
            self._osc_service.set_multicast_iface(None)

        return [
            Plane(
                label="PSN",
                resolve=_resolver(lambda: self._app._config.psn_source_iface, follows_station=False),
                current=_current_psn,
                apply=_apply_psn,
                suspend=_suspend_psn,
                outage=_psn_outage,
                complete=_psn_complete,
            ),
            Plane(
                label="OTP output",
                resolve=_resolver(lambda: self._app._config.otp_output.source_iface, follows_station=True),
                current=_current_otp,
                apply=_apply_otp,
                suspend=_suspend_otp,
                # A switched-off output is not broken; alerting on it would put
                # a second fault on the HUD for a protocol nobody enabled.
                enabled=lambda: self.otp_config().enabled,
            ),
            Plane(
                label="RTTrPM output",
                resolve=_resolver(lambda: self._app._config.rttrpm_output.source_iface, follows_station=True),
                current=_current_rttrpm,
                apply=_apply_rttrpm,
                suspend=_suspend_rttrpm,
                enabled=_rttrpm_pinned,
            ),
            Plane(
                label="OSC input",
                resolve=_resolve_osc_input,
                current=_current_osc_input,
                apply=_apply_osc_input,
                suspend=_suspend_osc_input,
                # A listener that is not running stays a plane, pinned or not,
                # so its failure is reported and retried.
                enabled=lambda: self._app._config.osc.enabled,
            ),
            Plane(
                label="Video input",
                resolve=_resolver(lambda: self._app._config.video_input_iface, follows_station=True),
                current=_current_video,
                apply=_apply_video,
                suspend=_suspend_video,
                outage=_video_outage,
                enabled=_video_pinned,
            ),
            *self._osc_output_planes(),
        ]

    @property
    def recording(self) -> RecordingService | None:
        return self._recording

    def poll_recording(self) -> None:
        """Housekeeping: a recording stops before its disk fills, and when the feature is switched off."""
        manager = self._app._input_manager
        commands = manager.take_osc_recording() if manager is not None else []
        recording = self._recording
        if recording is None:
            return
        if not self._app._config.ui.feature_on("recording"):
            if recording.active:
                recording.stop()
            commands = []
        for start in commands:
            self._apply_osc_recording(start)
        recording.poll()

    def _apply_osc_recording(self, start: bool) -> None:
        """An OSC start or stop; one that asks for what is already so changes nothing."""
        assert self._recording is not None
        if not start:
            self._stop_recording_now(by=SOURCE_OSC)
        elif not self._recording.active:
            try:
                self._start_recording_now(None, by=SOURCE_OSC)
            except RecordingRefused as exc:
                self._log_osc_refusal(f"{exc} ({exc.__cause__})" if exc.__cause__ else str(exc), key=str(exc))

    def _log_osc_refusal(self, reason: str, *, key: str) -> None:
        # A sender that repeats its message must not fill the log.
        now = time.monotonic()
        last_key, last_at = self._osc_refusal
        if key != last_key or now - last_at >= _OSC_REFUSAL_REPEAT_S:
            logger.warning("Recording not started over OSC: %s", reason)
            self._osc_refusal = (key, now)

    def start_recording(self, started_at: str | None, *, by: str) -> str:
        """Web thread: start a recording on the main loop; its name, or ``RecordingRefused`` with the reason.

        *started_at* is the caller's clock time, ``None`` for the station's; *by* names the caller in the log.
        """
        try:
            return cast(str, self._answer_from_main_loop(lambda: self._start_recording_now(started_at, by=by)))
        except RecordingRefused as exc:
            if exc.__cause__ is not None:
                logger.warning("Recording not started: %s", exc.__cause__)
            raise

    def stop_recording(self, *, by: str) -> bool:
        """Web thread: stop the running recording on the main loop; ``False`` when none was running."""
        return cast(bool, self._answer_from_main_loop(lambda: self._stop_recording_now(by=by)))

    def _start_recording_now(self, started_at: str | None, *, by: str) -> str:
        recording, receiver = self._recording, self._app._video_receiver
        if recording is None or receiver is None:
            raise RecordingRefused("This station has no video pipeline to record from.")
        cfg = self._app._config
        # Housekeeping would stop a recording the running config does not have switched on yet.
        if not cfg.ui.feature_on("recording"):
            raise RecordingRefused("Recording is still being switched on. Start again in a moment.")
        if started_at is None:
            started_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
        try:
            name = recording.start(
                started_at,
                station=cfg.psn_system_name,
                source_type=cfg.video_source_type,
                source=receiver.source_name,
                config=asdict(cfg),
                tap=receiver.record_tap(),
                recordable=receiver.recordable,
                diagnostics=self._recording_diagnostics(),
            )
        except OSError as exc:
            raise RecordingRefused("The recording folder could not be written.") from exc
        logger.info("Recording %s was started by: %s", name, by)
        return name

    def _recording_diagnostics(self) -> Callable[[], str] | None:
        """What builds the diagnostics bundle a recording keeps, when there is a web server to build it from."""
        server = self._app._web_server
        if server is None:
            return None

        def build() -> str:
            from openfollow.web.routes import build_diagnostics_text

            return build_diagnostics_text(server)

        return build

    def _stop_recording_now(self, reason: str = recording_store.END_OPERATOR, *, by: str = "") -> bool:
        if self._recording is None or not self._recording.active:
            return False
        if by:
            logger.info("Recording is being stopped by: %s", by)
        self._recording.stop(reason)
        return True

    def _answer_from_main_loop(self, work: Callable[[], Any]) -> Any:
        done = threading.Event()
        lock = threading.Lock()
        outcome: list[tuple[bool, Any]] = []
        abandoned = [False]

        def run() -> None:
            # Work the web has given up on must not happen after it was reported as not done.
            with lock:
                if abandoned[0]:
                    return
                try:
                    outcome.append((True, work()))
                except Exception as exc:
                    outcome.append((False, exc))
                done.set()

        self._on_main_thread(run)
        if not done.wait(_RECORDING_ANSWER_S):
            with lock:
                if not outcome:
                    abandoned[0] = True
                    raise RecordingRefused("The station did not answer in time, so nothing was changed.")
        ok, value = outcome[0]
        if not ok:
            raise value
        return value

    def _iface_display_name(self, iface: str) -> str:
        return display_name(iface, self._app._config.interface_labels)

    def observe_network_planes(self) -> None:
        """Follow every plane's configured interface. Called from housekeeping.

        Also repoints the station-followers that have no plane of their own -
        the web self-row, the discovery beacon and marker-catalog sync. Those
        were previously repointed from a web request path, so they only healed
        while somebody had a browser tab open.
        """
        observer = self._network_observer
        if observer is None:
            # A provider: OSC destinations and their pins change at runtime.
            observer = NetworkPlaneObserver(
                planes=self._build_network_planes,
                clock=time.monotonic,
                describe_iface=self._iface_display_name,
                iface_present=interface_present,
            )
            self._network_observer = observer
        # Inside the same throttle: resolving the station address enumerates
        # every adapter, and housekeeping runs at 100 ms.
        if observer.poll():
            if self._automatic_interface is not None:
                self._automatic_interface.observe(self._app._config.psn_source_iface)
            self._follow_station_ip()
            self._follow_web_bind()

    def _follow_station_ip(self) -> None:
        """Repoint the services that track the station address rather than pin one.

        Resolved fail-closed, like every other plane: the station interface
        being down must not move catalog sync or the discovery beacon onto
        whatever else happens to be up. Doing so would put this station's
        identity - its name, marker names and colours, its selection - on a
        network the operator never chose, at the exact moment the observer is
        stopping PSN for that same reason.
        """
        from openfollow.net_utils import resolve_plane_source_ip

        address, status = resolve_plane_source_ip("", self._app._config.psn_source_iface)
        if status in ("down", "none"):
            self._station_saw_outage = True
            self._station_down_polls += 1
            # Debounced on the same count as the observer's own planes, and for
            # the same reason: Apply and Renew DHCP lease take the interface
            # down for ~1-5 s, so reacting to the first missing sample would
            # mean the Network page's own buttons drop this station out of every
            # peer's list. Resumption stays undebounced.
            if (
                status == "down"
                and not self._station_suspended
                and self._station_down_polls >= DOWN_POLLS_BEFORE_SUSPEND
            ):
                self._station_suspended = True
                # Every station-follower stops on the same edge: each one
                # carries this station's identity, so a survivor would put it
                # on a network nobody chose while PSN is being stopped for
                # exactly that reason.
                server = self._app._web_server
                if server is not None:
                    server.suspend_beacons()
                sync = getattr(self._app, "_marker_catalog_sync", None)
                if sync is not None:
                    sync.update_iface_ip(None)
            return

        # The observer forces its own planes to rebuild after an outage even at
        # an unchanged address; these followers need the same treatment, and
        # both of their entry points short-circuit on an unchanged IP. Without
        # this a replug that returns the same DHCP lease leaves catalog sync
        # and the beacon joined to memberships the kernel already dropped -
        # still looking healthy, converging with nobody.
        #
        # Exactly one rebuild per plane either way: each entry point reports
        # (or is told) whether it has already done it, because a forced reopen
        # stacked on top of a repoint tears down sockets the worker may have
        # just opened.
        recovered = self._station_saw_outage
        self._station_saw_outage = False
        self._station_down_polls = 0
        self._station_suspended = False

        server = self._app._web_server
        if server is not None:
            repointed = server.refresh_local_ip()
            if recovered and not repointed:
                server.reopen_beacons()
        sync = getattr(self._app, "_marker_catalog_sync", None)
        if sync is not None:
            sync.update_iface_ip(address, iface=self._app._config.psn_source_iface, force=recovered)
        # The startup advisory names a pin that was missing; recheck it once one resolves.
        app = self._app
        stale = getattr(app, "_psn_source_banner", "")
        if stale and not app._refresh_psn_source_advisory() and getattr(app, "_settings_menu_banner", "") == stale:
            app._settings_menu_banner = ""
            app._settings_menu_banner_action = ""

    def network_alerts(self) -> list[str]:
        """Outputs not sending (no address, a failed rebind or stop, refused sends), worded for the HUD."""
        return [alert.hud_text for alert in self.network_alert_rows()]

    def network_alert_rows(self) -> list[SendAlert]:
        """``network_alerts`` with the next step the web shows under each."""
        return self._alert_rows(self._fixed_sender_statuses(), self._osc_sender_statuses())

    def _alert_rows(
        self,
        fixed: list[tuple[str, SendHealthStatus]],
        osc: list[tuple[str, SendHealthStatus]],
    ) -> list[SendAlert]:
        observer = self._network_observer
        planes = observer.alert_rows() if observer is not None else []
        rows = [SendAlert(plane.text, plane.action) for plane in planes]
        # A plane already reported down explains its senders' failures.
        explained = {plane.key for plane in planes}
        statuses = [status for key, status in [*fixed, *osc] if key not in explained]
        rows.extend(send_alerts(statuses, actions={status.label: OSC_SEND_FAILING_ACTION for _key, status in osc}))
        return rows

    def _fixed_sender_statuses(self) -> list[tuple[str, SendHealthStatus]]:
        """PSN, OTP, RTTrPM, the discovery beacon and marker sync.

        The beacon and marker sync follow the station interface, which is PSN's.
        """
        app = self._app
        web = getattr(app, "_web_server", None)
        senders = [
            ("PSN", getattr(app, "_server", None)),
            ("PSN", getattr(getattr(app, "_server", None), "viewer", None)),
            ("OTP output", getattr(app, "_otp_server", None)),
            ("RTTrPM output", getattr(app, "_rttrpm_server", None)),
            ("PSN", getattr(web, "beacon_sender", None)),
            ("PSN", getattr(app, "_marker_catalog_sync", None)),
        ]
        out = []
        for key, sender in senders:
            health = getattr(sender, "send_health", None)
            if isinstance(health, SendHealth):
                out.append((key, health.status()))
        return out

    def _osc_sender_statuses(self) -> list[tuple[str, SendHealthStatus]]:
        """One record per OSC target a destination in use sends to, named after its destinations.

        Read through the config, not the client cache: a cached client outlives
        the row that used it and the destination's previous address, and its
        last streak would otherwise stay on screen for good.
        """
        named: dict[int, tuple[str, SendHealth, list[str]]] = {}
        for dest in self._osc_destinations_in_use():
            egress = self._osc_egress.for_destination(dest)
            health = self._osc_service.send_health_for(dest.host, dest.port, dest.protocol, dest.framing, egress)
            if health is None:
                continue
            key = f"osc_out:{egress.iface}" if egress is not None else ""
            names = named.setdefault(id(health), (key, health, []))[2]
            names.append(dest.name or f"{dest.host}:{dest.port}")
        return [
            (key, replace(health.status(), label=f"OSC to {', '.join(names)}")) for key, health, names in named.values()
        ]

    def forget_idle_osc_send_records(self) -> None:
        """Clear the streak of every OSC target nothing sends to now. Called on each OSC routing or zones change.

        A cached client outlives the row that used it, so its last streak
        would otherwise come back on screen with the row, unsent and stale.
        """
        self._osc_service.reset_send_health_except(
            (dest.host, dest.port, dest.protocol, dest.framing, self._osc_egress.for_destination(dest))
            for dest in self._osc_destinations_in_use()
        )

    def _network_stats(self) -> dict[str, Any]:
        """The ``network`` block of the runtime stats: the rows, and every sender's record."""
        # Each record is read once, so the rows and the senders describe the same moment.
        fixed, osc = self._fixed_sender_statuses(), self._osc_sender_statuses()
        return {
            "alerts": [{"text": alert.text, "action": alert.action} for alert in self._alert_rows(fixed, osc)],
            "senders": [status.to_dict() for _key, status in [*fixed, *osc]],
        }

    def network_plane_status(self) -> list[dict[str, Any]]:
        """Every network plane as the observer last left it, for the diagnostics bundle."""
        observer = self._network_observer
        return [asdict(status) for status in observer.snapshot()] if observer is not None else []

    def _discovered_stations(self) -> list[PeerInfo]:
        web = getattr(self._app, "_web_server", None)
        return web.get_peers() if web is not None else []

    def _hears_stations(self) -> bool:
        web = getattr(self._app, "_web_server", None)
        return web is not None and web.beacon_receiver.is_alive

    def init_automatic_interface(self) -> None:
        """Before anything resolves the station's address; the choice is kept beside the config file."""
        path = Path(self._app._config_path).resolve().parent / AUTOMATIC_INTERFACE_FILE
        self._automatic_interface = AutomaticInterface(path)
        self._automatic_interface.load()

    def init_clock_sync(self) -> None:
        """Start keeping the clock in step; its source is kept beside the config file across a restart."""
        self.clock_sync.start(Path(self._app._config_path).resolve().parent / CLOCK_STATE_FILE)

    def init_online_sync(self) -> None:
        """Start the background online-sync worker.

        On startup / IP change, when the LAN has internet, it asks the NTP
        server for the time and checks GitHub for a newer release. Fails
        silently offline; never prompts for a password.
        """
        import openfollow
        from openfollow.runtime.online_sync import OnlineSyncWorker

        app = self._app
        self._online_sync = OnlineSyncWorker(
            config_provider=lambda: app._config,
            ip_provider=self._resolved_source_ip,
            ntp_answer=self.clock_sync.ntp_answer,
            web_commands=app._web_commands,
            version=openfollow.__version__,
        )
        self._online_sync.start()

    def init_station_power(self) -> None:
        """Find out off the main loop whether the Settings menu offers restarting and shutting down the station."""
        threading.Thread(target=self.station_power.refresh, daemon=True, name="StationPowerProbe").start()

    def _online_sync_status_provider(self) -> dict[str, Any]:
        """Uplink observation for the diagnostics bundle.

        Dereferenced lazily: the web server may be built before
        ``init_online_sync``, so the worker need not exist yet when it is
        constructed. ``{}`` reads as "not wired" in the bundle.
        """
        worker = getattr(self, "_online_sync", None)
        if worker is None:
            return {}
        return dict(worker.health())

    def _resolve_web_bind(self) -> str:
        """Resolve the web UI listen address.

        ``web_bind`` set → that explicit address. Else ``web_bind_iface``
        resolved to that interface's current IPv4. Neither → ``0.0.0.0`` (all
        interfaces) so the UI stays reachable across an interface IP change
        without a restart. When ``web_pin`` is set, access is gated by session
        auth plus the CSRF / DNS-rebind guards; with it empty those are
        disabled.

        A pin naming an interface with no address falls back to the wildcard
        bind and records an advisory. This is the one plane that fails **open**:
        a silent output plane is diagnosable from any other station, whereas an
        unreachable config UI leaves nobody able to correct the pin that caused
        it. The on-screen Network screen is the second escape.

        The advisory records what the bind did last: ``_follow_web_bind`` moves
        it with the interface's address.
        """
        from openfollow.net_utils import resolve_web_bind

        cfg = self._app._config
        host, status = resolve_web_bind(cfg.web_bind, cfg.web_bind_iface)
        # The pin as it stood when the socket was opened. The panel compares
        # the saved config against this to tell whether a restart is still
        # owed - comparing resolved addresses instead would miss a pin whose
        # interface is down, because that resolves to the same wildcard the
        # server is already on.
        self._web_bind_pin_at_start = (cfg.web_bind, cfg.web_bind_iface)
        self._note_web_bind(cfg.web_bind_iface, host, status)
        return host

    def _follow_web_bind(self, *, wait_s: float = 0.0) -> None:
        """Move the web UI with the address of the interface it was started on, or to every interface without one.

        A pin saved since then waits for the restart. A missing address counts once it lasts, as for every
        other plane, so an Apply or a DHCP renewal does not open the web UI to every interface in between.
        """
        from openfollow.net_utils import WEB_BIND_ALL, get_iface_ipv4

        bind, iface = self._web_bind_pin_at_start
        if bind or not iface:
            return
        server = self._app._web_server
        if server is None:
            return
        if not self._app._config.web_bind_iface and server.bind_host == WEB_BIND_ALL:
            # The pin was cleared, and the web UI already answers everywhere.
            self._note_web_bind("", WEB_BIND_ALL, "none")
            return
        address = get_iface_ipv4(iface)
        self._web_bind_down_polls = 0 if address else self._web_bind_down_polls + 1
        if not address and self._web_bind_down_polls < DOWN_POLLS_BEFORE_SUSPEND:
            return
        host = address or WEB_BIND_ALL
        if host != server.bind_host:
            logger.info("Web UI follows %s: serving on %s", iface, address or "every interface")
            self._note_web_bind(iface, host, "iface" if address else "down")
        elif not wait_s:
            return
        server.rebind(host, wait_s=wait_s)

    def _note_web_bind(self, iface: str, host: str, status: str) -> None:
        self._web_bind_status = "" if status == "none" else status
        self._web_bind_resolved_ip = host if status == "iface" else ""
        self._web_bind_banner = (
            f"Web UI is pinned to {self._iface_display_name(iface)}, which has no address. "
            "Serving on all interfaces instead so the UI stays reachable."
            if status == "down"
            else ""
        )

    def _web_bind_advisory(self) -> dict[str, str]:
        """Web provider: how the web UI's interface pin was resolved at bind
        time. ``status`` is ``"iface"`` (pin honoured), ``"down"`` (pin
        unresolvable, wildcard bind substituted) or blank (no pin)."""
        return {
            "status": self._web_bind_status,
            "banner": self._web_bind_banner,
            "resolved_ip": self._web_bind_resolved_ip,
            # What the running server was started with, so a caller can tell a
            # pending restart from an applied one.
            "bind_at_start": self._web_bind_pin_at_start[0],
            "iface_at_start": self._web_bind_pin_at_start[1],
        }

    def init_psn(self) -> None:
        source_ip = self.station_source_ip_or_none()
        server = PsnServer(
            system_name=self._app._config.psn_system_name,
            mcast_ip=self._app._config.psn_mcast_ip,
            source_ip=source_ip or "",
            source_iface=self._app._config.psn_source_iface,
            name_of=lambda marker_id: marker_name_for_runtime(self._app, marker_id),
            axes=self._app._config.psn_axis_map,
            viewer_stream=True,
        )
        if source_ip is None:
            # Down means silent, not absent. The server is built but never
            # started, so nothing is sent - binding "" would send PSN via the
            # OS routing table, which is the outcome the pin exists to prevent.
            #
            # Returning here instead left ``_server`` None, which skips markers
            # and every dependent output for the life of the process, and the
            # observer's recovery only repoints a server that already exists -
            # so a station booted with its interface dark never sent a packet
            # again, while the recovery logged that output had resumed.
            logger.error(
                "Configured psn_source_iface %s has no address; PSN output stays silent "
                "until it returns (it will not be sent on another interface).",
                self._iface_display_name(self._app._config.psn_source_iface),
            )
            self._app._server = server
            return
        # Assign only after start() succeeds: a failed start must leave
        # ``_server`` None so the dependent init group is skipped, not run
        # against a server whose send threads never came up.
        try:
            server.start()
        except Exception:
            try:
                server.stop()
            except Exception:
                logger.exception("PSN server stop after failed start raised.")
            raise
        self._app._server = server

    def init_markers(self) -> None:
        # Defense in depth against loader bypass (test fixture, in-place
        # config edit). ``load_config`` already drops id 0 (the reserved
        # "ignored" id on the PSN wire); without this, 0 would reach
        # ``Marker.__init__`` and raise at startup.
        #
        # ``bool`` rejected explicitly: ``bool`` is an ``int`` subclass,
        # so ``controlled_marker_ids = [True]`` would pass ``marker_id >= 1``
        # (``True >= 1``) and then crash ``Marker.__init__``.
        #
        # Dedup preserving first-seen order, matching the ``load_config``
        # and ``/api/markers/selection`` normalisations. Duplicates would
        # render extra cards and double-register with PSN / RTTrPM, since
        # ``build_marker_visual_state`` iterates these lists directly.
        def _normalise(ids: list[Any]) -> list[int]:
            seen: set[int] = set()
            out: list[int] = []
            for marker_id in ids:
                if not (isinstance(marker_id, int) and not isinstance(marker_id, bool) and marker_id >= 1):
                    continue
                if marker_id in seen:
                    continue
                seen.add(marker_id)
                out.append(marker_id)
            return out

        self._app._controlled_ids = _normalise(self._app._config.controlled_marker_ids)
        self._app._viewer_ids = viewed_with_controlled(
            self._app._controlled_ids, _normalise(self._app._config.viewer_marker_ids)
        )
        tc = self._app._config.marker
        default_pos = (tc.default_pos_x, tc.default_pos_y, tc.default_pos_z)
        # ``init_psn`` runs before ``init_markers``; narrow once for the
        # strict checker instead of guarding every loop.
        server = self._app._server
        assert server is not None, "init_psn must run before init_markers"
        for marker_id in self._app._controlled_ids:
            server.add_marker(marker_id, marker_name_for_runtime(self._app, marker_id)).set_pos(*default_pos)
        # No selection yet, so the first unparked marker is chosen as a start, not as a park moving it.
        self._app._selected_id = None
        parked = parked_within(self._app._controlled_ids, self._app._config.parked_marker_ids)
        self._app._config.parked_marker_ids = parked
        set_parked(self._app, parked)

    def _resolved_plane_source_ip(self, pin: str, *, label: str) -> str | None:
        """Resolve one plane's configured interface to a concrete bind IP.

        A blank *pin* follows ``psn_source_iface`` (the station-wide default),
        which in turn auto-detects – inheritance for an *unset* value only.
        Once an interface is configured it is the only one this plane may use.
        When it has no address the result is ``None`` and the caller must not
        start the service at all - an empty string would be wrong, because
        every downstream socket reads "" as *auto-detect* and would send on
        whatever interface the OS picks. *label* names the config field in the
        error.
        """
        from openfollow.net_utils import resolve_plane_source_ip

        resolved, status = resolve_plane_source_ip(
            pin,
            self._app._config.psn_source_iface,
        )
        if status == "down":
            configured = plane_source_iface(pin, self._app._config.psn_source_iface)
            logger.error(
                "Configured %s %s has no address; %s stays down until it returns "
                "(it will not be sent on another interface).",
                label,
                self._iface_display_name(configured),
                label,
            )
            return None
        return resolved

    def init_otp(self, *, retry_open: bool = True) -> None:
        cfg = self.otp_config()
        if not cfg.enabled:
            return
        source_ip = self._resolved_plane_source_ip(cfg.source_iface, label="otp_output.source_iface")
        if source_ip is None:
            # Configured interface has no address. Starting with "" would bind
            # via the OS routing table, i.e. send stage data on whatever NIC
            # happens to be up - the outcome the pin exists to prevent.
            return
        self._app._otp_server = OtpServer(
            system_name=self._app._config.psn_system_name,
            system_number=cfg.system_number,
            port=cfg.port,
            source_ip=source_ip,
            priority=cfg.priority,
            source_iface=plane_source_iface(cfg.source_iface, self._app._config.psn_source_iface),
            axes=cfg.axis_map,
        )
        server = self._app._server
        # Share Marker objects with PsnServer – no duplicated state.
        # ``init_psn`` runs before ``init_otp``, so the None arm is
        # unreachable; the guard exists only for the strict checker.
        if server is not None:  # pragma: no branch
            for marker_id in self._app._controlled_ids:
                marker = server.get_marker(marker_id)
                if marker is not None:
                    self._app._otp_server.register_marker(marker)
        self._app._otp_server.start(retry_open=retry_open)

    def _rttrpm_egress(self, cfg: RttrpmOutputConfig) -> Egress | None:
        """RTTrPM's egress: None leaves the route to the OS, ``.down`` means its interface has no address."""
        self._status_flags[_RTTRPM_LOOPBACK_FLAG] = None
        if is_loopback_host(cfg.host):
            # A socket pinned to a NIC cannot reach this box's own loopback.
            return None
        egress = resolve_egress(cfg.source_iface, self._app._config.psn_source_iface)
        stranded = strands(egress.iface, cfg.host) if egress is not None else None
        if stranded is not None:
            self._status_flags[_RTTRPM_LOOPBACK_FLAG] = ("error", f"RTTrPM: {LOOPBACK_ONLY}")
            logger.error(
                "RTTrPM destination %s is not on this Mac and RTTrPM is on %s; %s, so RTTrPM output stays down.",
                cfg.host,
                self._iface_display_name(stranded.iface),
                LOOPBACK_ONLY.lower(),
            )
            return stranded
        if egress is not None and egress.down:
            logger.error(
                "Configured rttrpm_output.source_iface %s has no address; RTTrPM output stays down until it "
                "returns (it will not be sent on another interface).",
                self._iface_display_name(egress.iface),
            )
        return egress

    def midi_patches(self) -> list[MidiPatch]:
        """The MIDI patches to open: none while the MIDI feature is off."""
        return self._app._config.midi.patches if self._app._config.ui.feature_on("midi") else []

    def detection_config(self) -> DetectionConfig:
        """``detection`` as the detector runs it: off while the Person detection feature is off."""
        return feature_gated(self._app._config.detection, self._app._config, "detection")

    def otp_config(self) -> OtpOutputConfig:
        """``otp_output`` as the sender runs it: off while the OTP feature is off."""
        return feature_gated(self._app._config.otp_output, self._app._config, "otp")

    def rttrpm_config(self) -> RttrpmOutputConfig:
        """``rttrpm_output`` as the sender runs it: off while the RTTrPM feature is off."""
        return feature_gated(self._app._config.rttrpm_output, self._app._config, "rttrpm")

    def zones_config(self) -> TriggerZonesConfig:
        """``trigger_zones`` as the engine runs it: off while the Zones feature is off."""
        return feature_gated(self._app._config.trigger_zones, self._app._config, "zones")

    def init_rttrpm(self, *, retry_open: bool = True) -> None:
        cfg = self.rttrpm_config()
        if not cfg.enabled:
            return
        egress = self._rttrpm_egress(cfg)
        if egress is not None and egress.down:
            return
        self._app._rttrpm_server = RttrpmServer(
            host=cfg.host,
            port=cfg.port,
            fps=float(cfg.fps),
            context=cfg.context,
            egress=egress,
            axes=cfg.axis_map,
        )
        server = self._app._server
        # Same lifecycle guarantee as ``init_otp``; ``init_psn`` runs first.
        if server is not None:  # pragma: no branch
            for marker_id in self._app._controlled_ids:
                marker = server.get_marker(marker_id)
                if marker is not None:
                    self._app._rttrpm_server.register_marker(marker)
        self._app._rttrpm_server.start(retry_open=retry_open)

    def init_psn_receiver(self) -> None:
        # Same resolution as ``init_psn`` so input and output land on the same
        # interface, and the same refusal: a configured station interface with
        # no address means bind nothing. Passing "" would join the multicast
        # group on whatever interface the OS picks, so the station would answer
        # on a network the operator did not choose while its output was stopped.
        source_ip = self.station_source_ip_or_none()
        # No server when PSN output failed to start.
        server = self._app._server
        viewer = server.viewer if server is not None else None
        receiver = PsnReceiver(
            ignore_ids=self._app._controlled_ids,
            source_ip=source_ip or "",
            source_iface=self._app._config.psn_source_iface,
            group=self._app._config.psn_mcast_ip,
            enabled=self._app._config.ui.feature_on("psn_input"),
            own_source=server.source_address if server is not None else lambda: None,
            axes=self._app._config.psn_axis_map,
            viewer_stream=True,
            viewer_own_source=viewer.source_address if viewer is not None else lambda: None,
        )
        # Built either way, started only with an address, for the same reason
        # as the server: the recovery path can only rebind one that exists.
        if source_ip is not None:
            receiver.start()
        self._app._psn_receiver = receiver

    def apply_psn_input_change(self) -> None:
        """Start or stop the PSN receiver for the PSN input feature; raises when it cannot bind."""
        receiver = self._app._psn_receiver
        if receiver is None:
            return
        on = self._app._config.ui.feature_on("psn_input")
        receiver.set_enabled(on)
        if not on or receiver.bound_source_ip() is not None:
            return
        source_ip = self.station_source_ip_or_none()
        if source_ip is not None:
            receiver.rebind(source_ip, source_iface=self._app._config.psn_source_iface)

    def init_virtual_faders(self) -> None:
        """Re-apply the persisted virtual-fader config and provision the
        per-controlled-marker faders (one per id in
        ``controlled_marker_ids``).

        The bus was already constructed in ``__init__``, so re-applying
        config is a no-op on a clean boot; hot-reload reuses this path.
        ``init_markers`` runs earlier so ``_controlled_ids`` is populated.
        """
        self._virtual_faders.apply_config(self._app._config.virtual_faders)
        self._virtual_faders.provision_marker_faders(
            self._app._controlled_ids,
        )

    def init_midi(self) -> None:
        """Open MIDI listener ports for each configured patch.

        The :class:`MidiSubsystem` was constructed in ``__init__`` so
        subscribers can register before init runs; this opens the actual
        rtmidi ports. ``apply_config`` does the discover + match + open
        work and writes the ``midi_patch_missing`` status flag for any
        patch whose target device isn't connected.

        Re-callable on hot-reload (``apply_config`` is idempotent – same
        patch on the same port is a no-op).
        """
        self._midi.apply_config(self.midi_patches())
        # (Re)subscribe the MIDI → fader dispatcher. ``attach`` drops any
        # previous subscription first, so reload passes can't leak
        # duplicate callbacks.
        self._midi_fader_dispatcher.attach(self._midi)

    def init_osc_transmitters(self) -> None:
        """Spin up the OSC transmitter manager.

        The manager always exists once initialised – even with zero rows
        – because the rest of the lifecycle (hot-reload, shutdown) assumes
        a non-None reference. Skipping construction when the config has no
        rows would force a later row-add to bootstrap from scratch.
        """
        from openfollow.osc.transmitter import OscTransmitterManager

        self._restage_osc_egress(self._app._config.osc_destinations)
        manager = OscTransmitterManager(
            osc_service=self._osc_service,
            egress_provider=self._osc_egress.for_destination,
            marker_provider=self._marker_provider,
            grid_provider=self._grid_provider,
            # Fader placeholders resolve through the bus. The MIDI / fader
            # subscriptions are attached just below (after ``restart``
            # populates the row list) so an early event never arrives at
            # an empty manager. The MIDI subsystem and fader bus were
            # constructed eagerly in ``__init__``, so attaching here is
            # safe – unlike the input event bus, attached later in
            # :meth:`init_input_manager` because ``InputManager`` doesn't
            # exist yet.
            fader_provider=self._fader_provider,
            marker_fader_provider=self._marker_fader_provider,
            # ``:cN`` controller reference. Reads ``_input_manager``
            # lazily – it's constructed after this manager (see
            # :meth:`init_input_manager`), so the closure tolerates ``None``
            # until it's populated, long before any 60 Hz render.
            controller_marker_provider=self._controller_marker_provider,
            # ``markers`` field's ``all`` token + controlled-only validity
            # filter. Reads the live controlled-id list each tick so a
            # hot-reload of ``controlled_marker_ids`` re-expands ``all``
            # without a manager restart.
            controlled_markers_provider=self._controlled_markers_provider,
        )
        manager.restart(
            self._app._config.osc_transmitters,
            self._app._config.osc_destinations,
        )
        manager.start()
        self._osc_transmitter_manager = manager
        self._sync_osc_binding_conflicts()
        # Subscribe after ``restart`` populates the row list so an early
        # event can't reach a manager with no rows configured yet.
        manager.attach_midi_subsystem(self._midi)
        manager.attach_virtual_fader_bus(self._virtual_faders)
        # Re-attach the input event bus when the InputManager already
        # exists. At startup this is a no-op – ``init_input_manager`` runs
        # later and does the attach – but on a hot-reload re-init (manager
        # was None and is rebuilt here, after ``init_input_manager`` already
        # ran) it restores the HotkeyTrigger / ControllerButtonTrigger
        # dispatch the fresh manager would otherwise silently lose.
        if self._app._input_manager is not None:
            manager.attach_event_bus(self._app._input_manager.event_bus)

    def _sync_osc_binding_conflicts(self) -> None:
        """Mirror the current OSC-binding triggers into the
        :class:`ConflictRegistry` under the ``osc:hotkey`` /
        ``osc:controller_button`` owner names, so the web UI's blur
        validator sees the operator's Hotkey / ControllerButton claims.

        Called from :meth:`init_osc_transmitters` and
        :meth:`apply_osc_transmitters_change` so boot, CRUD edits, and
        TOML reloads converge to the same registry state.
        ``replace_owner_bindings`` swaps the owner's claim set atomically
        under the registry lock – readers never see a transient gap.

        These owners are distinct from ``system:movement``, so a movement
        key plus a Hotkey row claiming the same key surfaces as a conflict
        (different owners on the same binding = collision).
        """
        from openfollow.input.conflicts import InputBinding

        key_bindings: list[InputBinding] = []
        button_bindings: list[InputBinding] = []
        for row in self._app._config.osc_transmitters.transmitters:
            trigger = row.trigger
            if isinstance(trigger, HotkeyTrigger) and trigger.key:
                key_bindings.append(
                    InputBinding(kind="key", identifier=trigger.key),
                )
            elif isinstance(trigger, ControllerButtonTrigger) and trigger.button:
                button_bindings.append(
                    InputBinding(
                        kind="controller_button",
                        identifier=trigger.button,
                    ),
                )
        self._conflict_registry.replace_owner_bindings(
            "osc:hotkey",
            key_bindings,
        )
        self._conflict_registry.replace_owner_bindings(
            "osc:controller_button",
            button_bindings,
        )

    def _marker_provider(self, marker_id: int) -> Marker | None:
        """Look up a marker on the running PSN server. ``None`` when
        the id has no matching marker – the manager treats that as
        skip-on-no-data."""
        server = self._app._server
        if server is None:  # pragma: no cover - init_psn always runs first
            return None
        return server.get_marker(marker_id)

    def _fader_provider(self, fader_index: int) -> float | None:
        """Look up a virtual fader's current value (0..1). ``None`` when
        the index isn't registered (e.g. ``[fader:9]`` on the eight-fader
        bus). Bounds-check up front rather than relying on
        :meth:`VirtualFaderBus.value`'s ``IndexError`` so the defensive
        path is unit-testable without provoking an exception in the bus."""
        if 1 <= fader_index <= self._virtual_faders.fader_count:
            return self._virtual_faders.value(fader_index)
        return None

    def _marker_fader_provider(self, marker_id: int) -> float | None:
        """Look up a marker's gamepad fader value (0..1) for the
        ``[markerfader]`` placeholder. ``None`` when the marker has no
        provisioned fader (it isn't in ``controlled_marker_ids``), which
        the renderer turns into a ring-buffer skip."""
        return self._virtual_faders.marker_fader_value(marker_id)

    def _controller_marker_provider(self, controller_idx: int) -> int | None:
        """Map a 0-based controller index to the marker it currently drives,
        for the OSC ``:cN`` reference. ``None`` when no marker is driven –
        the renderer turns that into a ring-buffer skip.

        Reads ``_input_manager`` lazily: the transmitter manager is built in
        :meth:`init_osc_transmitters`, before :meth:`init_input_manager`, so
        a render before the input manager exists must tolerate ``None``
        rather than crash. ``_gamepad_marker_id`` snapshots the rebindable
        controlled-id list so a concurrent hot-reload can't raise."""
        im = self._app._input_manager
        if im is None:
            return None
        return im.controller_marker_id(controller_idx)

    def _controlled_markers_provider(self) -> list[int]:
        """Snapshot of ``controlled_marker_ids`` for the OSC transmitter
        ``markers`` field's ``all`` token + controlled-only validity filter.

        Reads ``app._controlled_ids`` (the same list the gamepad routing and
        marker-fader provisioning use), copied so a concurrent hot-reload
        swapping the list can't tear a mid-tick read."""
        return list(self._app._controlled_ids)

    def _marker_fader_values_provider(self) -> list[dict[str, Any]]:
        """Snapshot of the per-controlled-marker faders for the MIDI
        page's read-only live viz. One entry per id in
        ``controlled_marker_ids`` (those are exactly the markers with a
        provisioned fader); ``name`` falls back to ``""`` (the template
        renders ``M<id>``). Pulled per poll, like the virtual-fader
        snapshot. A controlled id without a provisioned fader yet (a
        transient between a ``controlled_marker_ids`` edit and the
        re-provision) is skipped so the viz never shows a phantom row."""
        from openfollow.runtime.services_marker_visuals import (
            _resolve_marker_color,
            _resolve_marker_name,
        )

        out: list[dict[str, Any]] = []
        for marker_id in self._app._controlled_ids:
            value = self._virtual_faders.marker_fader_value(marker_id)
            if value is None:
                continue
            out.append(
                {
                    "marker_id": marker_id,
                    "name": _resolve_marker_name(self._app, marker_id),
                    "value": value,
                    # Marker catalog colour so the read-only fader strip can
                    # tint itself to match its marker on the overlay.
                    "color": _resolve_marker_color(self._app, marker_id),
                }
            )
        return out

    def _midi_discovered_devices_provider(self) -> list[dict[str, Any]]:
        """Currently-connected MIDI devices for the MIDI page's Devices
        table. Bridges :meth:`MidiSubsystem.discover` into the plain-dict
        shape the route layer consumes.

        ``identifier`` is the substrate's stable matching key
        (serial, else USB socket, else port+product) –
        the alias-edit form posts it back so :func:`~openfollow.input.midi.match_patches`
        can resolve the operator's choice to a port. Empty list while
        ``discover`` returns nothing (no devices, or broken backend)."""
        out: list[dict[str, Any]] = []
        for device in self._midi.discover():
            out.append(
                {
                    "identifier": device.identifier,
                    "port_name": device.port_name,
                    "product": device.product,
                    "serial": device.serial,
                    "usb_socket": device.usb_socket,
                    "usb_label": port_label(device.usb_socket, usb_host_paths()) if device.usb_socket else "",
                }
            )
        return out

    def _midi_fader_values_provider(self) -> list[dict[str, Any]]:
        """Snapshot of the eight virtual faders for the live-poll
        endpoint. Pulled from the bus's read methods rather than pushed on
        every change, because the poll cadence (500 ms while Show live runs)
        is much coarser than the bus event rate (a fader sweep is ~127 events/sec).
        Avoids maintaining a separate snapshot cache + invalidation."""
        out: list[dict[str, Any]] = []
        for index in range(1, self._virtual_faders.fader_count + 1):
            out.append(
                {
                    "index": index,
                    "name": self._virtual_faders.name(index),
                    "value": self._virtual_faders.value(index),
                    "picked_up": self._virtual_faders.is_picked_up(index),
                    "show_on_display": (self._virtual_faders.show_on_display(index)),
                }
            )
        return out

    def _grid_provider(self) -> GridExtent:
        """Snapshot the current grid for the fractional placeholders.
        Read on every tick so a hot-reload of ``GridConfig`` takes effect
        without a manager restart."""
        from openfollow.osc.transmitter import GridExtent

        grid = self._app._config.grid
        return GridExtent(
            width=float(grid.width),
            depth=float(grid.depth),
            max_height=float(grid.max_height),
            z_offset=float(grid.z_offset),
            x_offset=float(grid.x_offset),
            y_offset=float(grid.y_offset),
        )

    # -- Live config-apply orchestrators -----------------

    def apply_otp_output_change(self, new_cfg: OtpOutputConfig) -> None:
        """Apply an ``otp_output`` config change live, covering all four
        enabled-state transitions:

        - on  → on  (different cfg) : in-place ``OtpServer.restart(...)``
        - on  → off                 : ``stop()`` + drop the reference
        - off → on                  : full ``init_otp()``
        - off → off                 : no-op
        """
        server = self._app._otp_server
        if server is not None and new_cfg.enabled:
            # Snapshot only otp_output-owned fields so a failed restart can
            # be rolled back. ``system_name`` is NOT captured: it's owned by
            # ``psn_system_name``, applied earlier in the same hot-reload
            # pass. Capturing it would freeze it at the prior value and, on
            # rollback, silently undo an unrelated ``psn_system_name``
            # change. Both forward and rollback restarts pull ``system_name``
            # from the current config, so rollback only undoes its own fields.
            old_system_number = server._system_number
            old_port = server._port
            old_source_ip = server._source_ip
            old_source_iface = server._source_iface
            old_priority = server._priority
            new_source_ip = self._resolved_plane_source_ip(new_cfg.source_iface, label="otp_output.source_iface")
            if new_source_ip is None:
                # Configured interface has no address: stop rather than
                # restart, because "" would rebind via the OS routing table.
                server.stop()
                return
            try:
                server.restart(
                    system_name=self._app._config.psn_system_name,
                    system_number=new_cfg.system_number,
                    port=new_cfg.port,
                    source_ip=new_source_ip,
                    priority=new_cfg.priority,
                    source_iface=plane_source_iface(new_cfg.source_iface, self._app._config.psn_source_iface),
                )
            except Exception:
                # Best-effort rollback to the prior cfg so output stays
                # alive on the old interface. If rollback also fails, log
                # and re-raise the original (more informative) error. Only
                # null the reference when the server is genuinely dead
                # (rollback raised), so rollback-success doesn't orphan a
                # still-running server.
                try:
                    server.restart(
                        system_name=self._app._config.psn_system_name,
                        system_number=old_system_number,
                        port=old_port,
                        source_ip=old_source_ip,
                        priority=old_priority,
                        source_iface=old_source_iface,
                    )
                except Exception:
                    logger.exception(
                        "OTP server rollback to prior config failed; output is stopped",
                    )
                    self._app._otp_server = None
                raise
        elif server is not None and not new_cfg.enabled:
            server.stop()
            self._app._otp_server = None
        elif server is None and new_cfg.enabled:
            # A live enable must raise: the dispatcher reverts on it, the observer shows its row and backs off.
            try:
                self.init_otp(retry_open=False)
            except OSError:
                self._app._otp_server = None
                raise
        # else: off → off, no-op

    def apply_rttrpm_output_change(self, new_cfg: RttrpmOutputConfig) -> None:
        """Apply an ``rttrpm_output`` config change live; same four-state
        matrix as ``apply_otp_output_change``."""
        if not new_cfg.enabled:
            self._status_flags[_RTTRPM_LOOPBACK_FLAG] = None
        server = self._app._rttrpm_server
        if server is not None and new_cfg.enabled:
            # Same transactional-rollback rationale as
            # ``apply_otp_output_change``: capture prior cfg so a
            # failed restart can be undone, keeping runtime aligned
            # with the dispatcher's config-revert.
            old_host = server._host
            old_port = server._port
            old_fps = float(server._fps)
            old_context = server._context
            old_egress = server._egress
            new_egress = self._rttrpm_egress(new_cfg)
            if new_egress is not None and new_egress.down:
                # Stop rather than restart: unpinned it would leave on another NIC.
                server.stop()
                return
            try:
                server.restart(
                    host=new_cfg.host,
                    port=new_cfg.port,
                    fps=float(new_cfg.fps),
                    context=new_cfg.context,
                    egress=new_egress,
                )
            except Exception:
                # Mirror the OTP rationale: only null the reference
                # when rollback also failed (server is genuinely
                # dead), so a successful rollback preserves the
                # running server for the dispatcher's config-revert.
                try:
                    server.restart(
                        host=old_host,
                        port=old_port,
                        fps=old_fps,
                        context=old_context,
                        egress=old_egress,
                    )
                except Exception:
                    logger.exception(
                        "RTTrPM server rollback to prior config failed; output is stopped",
                    )
                    self._app._rttrpm_server = None
                raise
        elif server is not None and not new_cfg.enabled:
            server.stop()
            self._app._rttrpm_server = None
        elif server is None and new_cfg.enabled:
            # A live enable must raise: the dispatcher reverts on it, the observer shows its row and backs off.
            try:
                self.init_rttrpm(retry_open=False)
            except OSError:
                self._app._rttrpm_server = None
                raise
        # else: off → off, no-op

    def apply_osc_transmitters_change(
        self,
        new_cfg: OscTransmittersConfig,
        destinations: OscDestinationsConfig | None = None,
    ) -> None:
        """Apply an ``osc_transmitters`` (or destinations) change live.

        Two-state matrix instead of OTP/RTTrPM's four-state because the
        manager always exists once :meth:`init_osc_transmitters` has run:

        - **Manager not yet initialised** (pre-init or post-shutdown):
          run :meth:`init_osc_transmitters` to construct + populate +
          start it.
        - **Manager exists**: hand the new config to ``manager.restart``.
          Rows are diffed by id; the scheduler thread keeps running
          throughout. An all-rows-deleted config leaves an idle manager
          that wakes up cheaply if rows return on the next reload.

        ``destinations`` stages the current OSC destination profiles so a
        destination-only edit (e.g. an IP change) re-resolves every row;
        ``None`` falls back to the app's current set.
        """
        if destinations is None:
            destinations = self._app._config.osc_destinations
        self._restage_osc_egress(destinations)
        manager = self._osc_transmitter_manager
        if manager is None:
            self.init_osc_transmitters()
            return
        manager.restart(new_cfg, destinations)
        # ``init_osc_transmitters`` syncs conflicts in its own body; this
        # hot-reload branch needs a parallel sync. Keeping it outside
        # ``manager.restart`` keeps the manager registry-agnostic.
        self._sync_osc_binding_conflicts()

    def apply_station_iface_change(self) -> None:
        """Rebind every plane that inherits the station interface.

        A plane with a blank pin follows ``psn_source_iface``, so changing only
        the Station default row moves it – but the hot-reload dispatcher gates
        each plane on its *own* dataclass differing, which it doesn't here.
        Without this the panel would immediately render the new address for a
        plane still sending from the old interface until a restart.

        PSN itself is not included: the dispatcher pairs this with
        ``apply_psn_source_ip_change``, which owns the receiver/server rebind.
        """
        # Each follower is tried even when an earlier one raises: one output
        # failing to move must not leave the others on the old interface.
        errors: list[Exception] = []
        for follow in (
            self._follow_station_otp,
            self._follow_station_rttrpm,
            self._follow_station_osc_input,
            self._follow_station_osc_output,
        ):
            try:
                follow()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if errors:
            raise errors[0]

    def _follow_station_otp(self) -> None:
        otp_cfg = self.otp_config()
        if self._app._otp_server is not None and otp_cfg.enabled and not otp_cfg.source_iface:
            self.apply_otp_output_change(otp_cfg)

    def _follow_station_rttrpm(self) -> None:
        # Unlike OTP it may not be running: a station interface that was down
        # at boot left nothing to restart.
        cfg = self.rttrpm_config()
        if cfg.enabled and not cfg.source_iface:
            self.apply_rttrpm_output_change(cfg)

    def _follow_station_osc_output(self) -> None:
        self._restage_osc_egress(self._app._config.osc_destinations)

    def _restage_osc_egress(self, destinations: OscDestinationsConfig) -> None:
        """Resolve the interfaces OSC destinations send from; close clients pinned elsewhere."""
        self._osc_egress.restage(self._app._config.psn_source_iface, destinations.destinations)
        self._osc_service.retain_egress(self._osc_egress.live())

    def _mark_osc_egress(self, iface: str, address: str) -> None:
        # Evicting rebuilds even at the same address after an outage, which
        # dropped whatever the old sockets were bound to.
        self._osc_egress.mark(iface, address)
        self._osc_service.evict_egress(iface)

    def _osc_output_planes(self) -> list[Plane]:
        """One plane per interface an enabled transmitter row or zone sends from.

        Per interface, not per destination: two destinations on one NIC can't
        disagree about its address, and the HUD lists each outage once.
        """
        from openfollow.net_utils import resolve_plane_source_ip

        cfg = self._app._config
        ifaces = sorted(
            {
                plane_source_iface(dest.source_iface, cfg.psn_source_iface)
                for dest in self._osc_destinations_in_use()
                if not is_loopback_host(dest.host)
            }
            - {""}
        )
        table = self._osc_egress

        def _plane(iface: str) -> Plane:
            def _resolve() -> tuple[str, ResolveStatus, str]:
                address, status = resolve_plane_source_ip(iface, "")
                return address, status, iface

            return Plane(
                label="OSC output",
                key=f"osc_out:{iface}",
                resolve=_resolve,
                current=lambda: table.address_for(iface),
                apply=lambda address: self._mark_osc_egress(iface, address),
                suspend=lambda: self._mark_osc_egress(iface, ""),
            )

        return [_plane(iface) for iface in ifaces]

    def _osc_destinations_in_use(self) -> list[OscDestinationConfig]:
        """Destinations an enabled transmitter row or an armed zone that sends OSC sends to, in config order."""
        cfg = self._app._config
        ids = {row.destination_id for row in cfg.osc_transmitters.transmitters if row.enabled}
        if self.zones_config().enabled:
            ids |= {zone.destination_id for zone in cfg.trigger_zones.zones if zone.send_osc}
        return [dest for dest in cfg.osc_destinations.destinations if dest.id in ids]

    def _follow_station_osc_input(self) -> None:
        # The OSC membership inherits the station pin the same way, and the
        # observer cannot cover it: clearing the Station default row leaves the
        # plane unpinned, so it stops being followed while the socket still
        # holds a membership on the interface that was just given up.
        osc_cfg = self._app._config.osc
        if osc_cfg.enabled and osc_cfg.multicast_group and not osc_cfg.listen_iface:
            from openfollow.input.input_manager import resolve_osc_multicast_iface

            station = self._app._config.psn_source_iface
            self._osc_service.set_multicast_iface(resolve_osc_multicast_iface("", station), station)

    def suspend_psn_planes(self, *, mcast_ip: str | _Unchanged = _UNCHANGED) -> None:
        """Stop PSN output and input because the station interface has no address.

        The counterpart to ``init_psn`` declining to start: a live pin change to
        an interface that is currently down must leave PSN sending nowhere, not
        rebind it to whatever the OS routing table picks. Both sides stop so the
        station cannot answer on one interface while advertising another. A group
        given with it is where both resume once the interface returns.
        """
        logger.error(
            "Configured psn_source_iface %s has no address; PSN input and output are stopped "
            "(they will not be moved to another interface).",
            self._iface_display_name(self._app._config.psn_source_iface),
        )
        server = self._app._server
        if server is not None:
            server.stop()
        receiver = self._app._psn_receiver
        if receiver is not None:
            receiver.stop()
        if isinstance(mcast_ip, _Unchanged):
            return
        if server is not None:
            server.set_mcast_ip(mcast_ip)
        if receiver is not None:
            receiver.set_group(mcast_ip)

    def apply_psn_source_ip_change(
        self,
        new_source_ip: str,
        *,
        new_mcast_ip: str | _Unchanged = _UNCHANGED,
    ) -> Exception | None:
        """Apply a ``psn_source_ip`` change live by rebinding both the
        PSN input (receiver) and PSN output (server) sockets.

        ``psn_source_ip`` is read by both ``init_psn_receiver`` and
        ``init_psn`` at startup, so a live change must propagate to
        both – otherwise the output keeps sending from the old
        interface and operators see a one-way effect (input bound to
        the new IP, output stuck on the old one).

        ``new_mcast_ip`` is optional: pass it together with
        ``new_source_ip`` to apply both changes in a single stop/start
        cycle of each side. Without it, the first rebind would briefly
        bind one new value against the other's old value before a second
        rebind corrected it.

        Receiver is rebound first because its ``rebind`` raises on
        failure: if the new interface IP is bad, ``_apply_with_fallback``
        catches the exception before we touch the working server.

        **An input that was not listening never holds the output back**:
        its failure is returned instead of raised once the output has
        moved, and the receiver keeps the new values for the network
        observer to retry. Only an output that cannot move, or none to
        move, then fails the change.

        **Transactional rollback**: a successful receiver rebind makes
        a server rebind extremely likely to succeed too (same kernel
        routing tables) – but if it doesn't, we'd be left with input
        on the new IP and output dead while the dispatcher reverts
        ``app._config.psn_source_ip`` to the old value, leaving runtime
        state inconsistent with the stored config. To avoid that, on
        any partial-failure we best-effort restore each side that was
        attempted to its prior IP (and prior mcast_ip when that was
        also being changed) so the receiver, server, and config end
        up agreeing again. The roll-back is best-effort: if it also
        fails, log and re-raise the original failure so the
        dispatcher's degrade-on-fail wiring still kicks in.

        Note: ``PsnServer.rebind`` does ``stop()`` → set source (and
        optionally mcast_ip) → ``start()`` and raises if start fails.
        On its raise the server is stopped with the new values set
        internally, so the rollback rebind needs to restore both
        fields when both were changed – without it,
        ``app._config.psn_source_ip`` reverts to old but PSN output
        stays bound to the new (broken) values until the operator
        re-saves.
        """
        receiver = self._app._psn_receiver
        server = self._app._server
        old_recv_ip = receiver._source_ip if receiver is not None else None
        old_recv_iface = receiver._source_iface if receiver is not None else ""
        old_recv_group = receiver.group if receiver is not None else None
        new_group = None if isinstance(new_mcast_ip, _Unchanged) else new_mcast_ip
        old_srv_ip = server._source_ip if server is not None else None
        old_srv_iface = server._source_iface if server is not None else ""
        old_srv_mcast = server._mcast_ip if server is not None else None
        new_iface = self._app._config.psn_source_iface
        listening = receiver is not None and receiver.bound_source_ip() is not None
        input_failure: Exception | None = None
        receiver_attempted = False
        server_attempted = False
        try:
            if receiver is not None:
                receiver_attempted = True
                try:
                    receiver.rebind(new_source_ip, source_iface=new_iface, group=new_group)
                except Exception as exc:
                    if listening or server is None:
                        raise
                    input_failure = exc
            if server is not None:
                server_attempted = True
                if isinstance(new_mcast_ip, _Unchanged):
                    server.rebind(new_source_ip, source_iface=new_iface)
                else:
                    server.rebind(new_source_ip, source_iface=new_iface, mcast_ip=new_mcast_ip)
                self._psn_output_stale = False
        except Exception:
            if receiver_attempted and receiver is not None and old_recv_ip is not None:
                try:
                    receiver.rebind(old_recv_ip, source_iface=old_recv_iface, group=old_recv_group)
                except Exception:
                    logger.exception(
                        "PSN receiver rollback to source_ip=%r failed",
                        old_recv_ip,
                    )
            if server_attempted and server is not None and old_srv_ip is not None:
                try:
                    if isinstance(new_mcast_ip, _Unchanged):
                        server.rebind(old_srv_ip, source_iface=old_srv_iface)
                    else:
                        server.rebind(old_srv_ip, source_iface=old_srv_iface, mcast_ip=old_srv_mcast)
                except Exception:
                    logger.exception(
                        "PSN server rollback to source_ip=%r failed",
                        old_srv_ip,
                    )
            raise
        if input_failure is not None:
            logger.warning("PSN output is on source_ip=%r without PSN input: %s", new_source_ip, input_failure)
        return input_failure

    def apply_psn_mcast_ip_change(self, new_mcast_ip: str) -> None:
        """Move PSN input and output to another multicast group, live.

        Both sockets are recycled in place; marker registrations survive. A
        side that is stopped only takes the group for its next start: the
        network observer starts it on the right interface, and an input that
        could not bind must not keep the output off the new group.

        When a side cannot move, both go back to the group they were on and the
        failure is raised, so the dispatcher keeps the old group in the config.
        The input goes first: one that cannot join leaves the output untouched.
        """
        receiver = self._app._psn_receiver
        server = self._app._server
        listening = receiver.bound_source_ip() if receiver is not None else None

        def _move_input(group: str) -> None:
            if receiver is None:
                return
            if listening is None:
                receiver.set_group(group)
            else:
                receiver.rebind(listening, group=group)

        old_group = receiver.group if receiver is not None else ""
        old_mcast_ip = server._mcast_ip if server is not None else None
        server_attempted = False
        try:
            _move_input(new_mcast_ip)
            if server is None:
                return
            if server.bound_source_ip() is None:
                server.set_mcast_ip(new_mcast_ip)
                return
            server_attempted = True
            server.rebind_mcast_ip(new_mcast_ip)
        except Exception:
            try:
                _move_input(old_group)
            except Exception:
                logger.exception("PSN receiver rollback to group=%r failed", old_group)
            if server_attempted and server is not None:
                try:
                    server.rebind_mcast_ip(old_mcast_ip)
                except Exception:
                    logger.exception("PSN server rollback to mcast_ip=%r failed", old_mcast_ip)
            raise

    def apply_psn_axes_change(self) -> None:
        """Send and read PSN through the configured axes from the next packet on."""
        axes = self._app._config.psn_axis_map
        if self._app._server is not None:
            self._app._server.set_axes(axes)
        if self._app._psn_receiver is not None:
            self._app._psn_receiver.set_axes(axes)
        if self._app._web_server is not None:
            self._app._web_server.update_psn_axes(axes.code)

    def advertise_psn_group(self) -> None:
        """Name the configured PSN group in the beacon, so peers on another group raise no axes caution."""
        if self._app._web_server is not None:
            self._app._web_server.update_psn_group(multicast_ipv4(self._app._config.psn_mcast_ip))

    def apply_output_axes_change(self) -> None:
        """Send OTP and RTTrPM through their configured axes from the next packet on."""
        if self._app._otp_server is not None:
            self._app._otp_server.set_axes(self._app._config.otp_output.axis_map)
        if self._app._rttrpm_server is not None:
            self._app._rttrpm_server.set_axes(self._app._config.rttrpm_output.axis_map)

    def apply_psn_system_name_change(self, new_name: str) -> threading.Thread:
        """Propagate a ``psn_system_name`` change into running services.

        Touches:

        - ``PsnServer._system_name`` (info packet name field)
        - ``OtpServer._system_name`` (the Component Name field every
          transform and advertisement packet carries, Section 6.12)
        - ``ConfigWebServer.update_system_name`` (web beacon)
        - the GTK window title via ``_apply_window_title``

        Computes the canonical name (strip + fall back to ``"OpenFollow"``
        on empty) once and reuses it for every update so all services
        agree – otherwise an empty/whitespace name would land as
        ``"OpenFollow"`` on the title but the raw string elsewhere.

        No socket recycle: each callee mutates an attribute under its own
        lock so the next outbound packet announces the new name.
        """
        canonical = new_name.strip() or "OpenFollow"
        self._apply_window_title(canonical)
        if self._app._server is not None:
            self._app._server.update_system_name(canonical)
        if self._app._otp_server is not None:
            self._app._otp_server.update_system_name(canonical)
        if self._app._web_server is not None:
            self._app._web_server.update_system_name(canonical)

        # Keep the OS hostname (and thus the ``<slug>.local`` mDNS name) in
        # step with the station name, so renaming the unit in the web UI also
        # renames it on the network.
        return self.sync_system_hostname(canonical)

    def sync_system_hostname(self, station_name: str) -> threading.Thread:
        """Name the system, and its ``<slug>.local``, after the station. The latest name wins.

        Off the calling thread: each ``sudo`` can wait for a DNS server that is not there.
        Best-effort and passwordless-gated: a no-op off-appliance or when the name matches.
        """
        self._hostname_wanted = station_name
        worker = threading.Thread(
            target=self._sync_system_hostname, args=(station_name,), name="station-hostname", daemon=True
        )
        worker.start()
        return worker

    def _sync_system_hostname(self, station_name: str) -> None:
        from openfollow.privilege.device_repair import sync_station_hostname

        with self._hostname_lock:
            if station_name == self._hostname_wanted:
                sync_station_hostname(self._privilege_broker, station_name, self._app._config.station_fqdn)

    def apply_station_fqdn_change(self, fqdn: str) -> threading.Thread:
        """List ``fqdn`` in /etc/hosts and send it by DHCP on every interface, reconnecting each.

        Off the calling thread: a reconnect waits on every interface, and the save
        that asked for it is answered over one of them. The latest name wins.
        """
        with self._fqdn_lock:
            self._fqdn_generation += 1
            generation = self._fqdn_generation
        worker = threading.Thread(
            target=self._apply_station_fqdn,
            args=(fqdn, generation),
            name="station-fqdn",
            daemon=True,
        )
        worker.start()
        return worker

    def _apply_station_fqdn(self, fqdn: str, generation: int) -> None:
        from openfollow.privilege.device_repair import sync_running_hostname_hosts

        time.sleep(self._fqdn_reconnect_delay_s)
        with self.network_change():
            if generation != self._fqdn_generation:
                return
            # The 127.0.1.1 line is a Debian convention; elsewhere it maps a name to nothing.
            if sys.platform.startswith("linux"):
                sync_running_hostname_hosts(self._privilege_broker, fqdn)
            adapter = getattr(self, "_network_adapter", None)
            if adapter is None or not adapter.is_writable():
                return
            result = adapter.set_dhcp_fqdn(fqdn)
            # Published under the lock, so an older change cannot land after a newer one.
            self._fqdn_last = (fqdn, result)
        change = f"Station FQDN {fqdn!r}" if fqdn else "Station FQDN removal"
        if not result.ok:
            logger.warning("%s not applied to DHCP: %s", change, result.message)
        elif not result.partial_failures:
            logger.info("%s applied to DHCP; every interface with a link reconnected", change)
        for failure in result.partial_failures:
            logger.warning("Station FQDN: %s", failure)

    def reconcile_station_fqdn(self, fqdn: str) -> threading.Thread:
        """At startup, bring every interface's DHCP name in line with ``fqdn``, reconnecting nothing.

        A profile changed while the station was stopped, an adapter added since, or a change a
        restart cut short would otherwise keep sending a name the config no longer has.
        """
        with self._fqdn_lock:
            generation = self._fqdn_generation
        worker = threading.Thread(
            target=self._reconcile_station_fqdn,
            args=(fqdn, generation),
            name="station-fqdn-reconcile",
            daemon=True,
        )
        worker.start()
        return worker

    def _reconcile_station_fqdn(self, fqdn: str, generation: int) -> None:
        with self.network_change():
            # A save since startup has its own worker with the newer name; writing ours after it would undo it.
            if generation != self._fqdn_generation:
                return
            adapter = getattr(self, "_network_adapter", None)
            if adapter is None or not adapter.is_writable():
                return
            result = adapter.set_dhcp_fqdn(fqdn, reconnect=False)
            self._fqdn_last = (fqdn, result)
        change = f"Station FQDN {fqdn!r}" if fqdn else "Station FQDN removal"
        if not result.ok:
            logger.warning("%s not brought in line with DHCP: %s", change, result.message)
        elif result.message == "Applied.":
            logger.info("%s brought in line with DHCP; it goes out at each interface's next connect", change)
        for failure in result.partial_failures:
            logger.warning("Station FQDN: %s", failure)

    def station_fqdn_problems(self) -> tuple[str, ...]:
        """What the last DHCP change for the configured name could not do; empty when it did it all."""
        last = self._fqdn_last
        if last is None or last[0] != self._app._config.station_fqdn:
            return ()
        result = last[1]
        return ((result.message,) if not result.ok else ()) + result.partial_failures

    def apply_detection_change(self, new_cfg: DetectionConfig) -> None:
        """Apply a ``detection`` config change live for the three
        transitions the detector worker can handle in-process:

        - on  → on  (different cfg) : ``PersonDetector.reload_config``
          stages the swap; the worker drains it between frames and
          rebuilds the backend session if model / backend / device /
          storage_path changed.
        - on  → off                 : ``stop()`` + drop the reference.
        - off → off                 : no-op.

        The fourth state – ``off → on`` – needs the receiver pipeline to
        wire the appsink into a freshly-constructed detector; the
        dispatcher routes it to ``swap_detector``.

        The detector reference lives on ``AppRuntimeServices`` (set in
        ``init_video``), not on ``OpenFollowApp``, so read/write
        ``self._person_detector`` – ``self._app._person_detector`` does
        not exist on the real app and would raise ``AttributeError`` in
        production while still passing ``SimpleNamespace`` tests.
        """
        detector = self._person_detector
        if not new_cfg.enabled:
            # A detector still being built for an earlier change is dropped when it lands.
            self._detector_builds += 1
        if detector is not None and new_cfg.enabled:
            detector.reload_config(new_cfg)
        elif detector is not None and not new_cfg.enabled:
            # An inference in flight finishes off the frame loop.
            detector.stop(wait=False)
            self._person_detector = None
        # else: detector is None – the dispatcher routes off→on to
        # ``swap_detector``; off→off is a genuine no-op.

    def swap_detector(self, new_cfg: DetectionConfig, on_failure: Callable[[], None] | None = None) -> None:
        """Apply a ``detection`` config change live for the three
        transitions ``apply_detection_change`` cannot serve: off→on,
        unavailable→on (re-probed backend), and ``inference_size``
        change while detection is enabled.

        Each case reduces to the same primitive: rebuild the receiver
        pipeline so the detection branch matches the new detector's
        appsink caps. Building the detector loads its ONNX session, which
        takes seconds on a large model, so it runs off the frame loop and
        the branch is wired back on it (``_install_detector``). One build
        runs at a time; the newest change waiting for it is built next, and
        a build a later detection change overtook is dropped. A wiring failure calls
        ``on_failure``, as the dispatcher reverts the stored config on a
        raise. Backend-init failures land as ``available=False``; the
        reason surfaces via runtime-stats ``missing_deps``.

        Raises at once only without a video receiver, so the dispatcher
        reverts rather than committing the new cfg against a missing runtime.
        """
        if self._app._video_receiver is None:
            raise RuntimeError(
                "swap_detector: no video receiver to swap – runtime is not initialised",
            )
        self._detector_builds += 1
        self._queued_detector_build = (self._detector_builds, new_cfg, on_failure)
        if self._detector_building is None:
            self._build_next_detector()

    @property
    def detector_build_pending(self) -> bool:
        """Whether the newest detection change is a detector still to be built and wired."""
        queued = self._queued_detector_build
        return self._detector_builds in (self._detector_building, queued[0] if queued else None)

    def _build_next_detector(self) -> None:
        queued, self._queued_detector_build = self._queued_detector_build, None
        if queued is None or queued[0] != self._detector_builds:
            return
        build, new_cfg, on_failure = queued
        self._detector_building = build

        def construct() -> None:
            try:
                # Its first import loads cv2 and onnxruntime, too slow for the frame loop.
                from openfollow.video.detection import PersonDetector

                detector = PersonDetector(new_cfg)
            except Exception:
                logger.exception("detection: the person detector could not be built")
                self._on_main_thread(lambda: self._detector_built(None, build, on_failure))
                return
            self._on_main_thread(lambda: self._detector_built(detector, build, on_failure))

        self._off_main_thread(construct)

    def _detector_built(
        self, detector: PersonDetector | None, build: int, on_failure: Callable[[], None] | None
    ) -> None:
        self._detector_building = None
        try:
            if detector is None:
                self._detector_swap_failed(build, on_failure)
            else:
                self._install_detector(detector, build, on_failure)
        finally:
            self._build_next_detector()

    def _detector_swap_failed(self, build: int, on_failure: Callable[[], None] | None) -> None:
        if build == self._detector_builds and on_failure is not None:
            on_failure()

    def _install_detector(
        self, new_detector: PersonDetector, build: int, on_failure: Callable[[], None] | None
    ) -> None:
        """Wire a built detector into the pipeline on the main thread, unless a later change overtook it."""
        if build != self._detector_builds:
            new_detector.stop(wait=False)
            return
        try:
            self._wire_detector(new_detector)
        except Exception:
            logger.exception("detection: the new person detector could not be wired in")
            self._detector_swap_failed(build, on_failure)

    def _wire_detector(self, new_detector: PersonDetector) -> None:
        """Rebuild the pipeline around ``new_detector``.

        Skip-rebuild fast path: when **both** old and new detector are
        unavailable (or there's no old detector) the prior pipeline never
        wired a detection appsink, so a rebuild would just blackout for no
        observable change. Replacing the reference is enough.

        **Transactional rollback** mirrors ``swap_video``: on
        ``swap_detection_branch`` failure, rebuild against the
        prior detector, then raise. Receiver reference stays attached
        across every failure mode – runtime / UI paths read
        ``app._video_receiver.<x>`` every frame. ``PipelineStuckError``
        is the one failure mode where rollback is unsafe (the rollback
        would re-attach the shared sink to a new pipeline while the old
        one is still alive); re-raise WITHOUT a rollback attempt.
        """
        from openfollow.video.receiver import PipelineStuckError

        receiver = self._app._video_receiver
        # The runtime went away while the detector was built.
        if receiver is None:
            raise RuntimeError(
                "swap_detector: no video receiver to swap – runtime is not initialised",
            )

        old_detector = self._person_detector
        old_was_available = old_detector is not None and old_detector.available

        # ``self._person_detector`` and the receiver's own ``_detector``
        # can diverge: ``apply_detection_change`` (on→off) and the
        # rollback-failure path below clear the orchestrator reference
        # without touching the receiver, which may still have a detector
        # wired into the pipeline. Treat the receiver's view as
        # authoritative for whether a detection branch exists, else the
        # skip-rebuild fast path would strand an orphan branch on the next
        # swap that also lands on an unavailable detector.
        receiver_detector = getattr(receiver, "_detector", None)
        if receiver_detector is not None and getattr(receiver_detector, "available", False):
            old_was_available = True

        if not new_detector.available and not old_was_available:
            # Both ends unavailable: neither pipeline has a detection
            # branch. Skip the NULL transition and just refresh the
            # reference so runtime stats publish the new ``missing_deps``.
            # ``stop()`` is no-op-safe when the outgoing detector never
            # started (its worker thread was never created).
            if old_detector is not None:
                old_detector.stop(wait=False)
            self._person_detector = new_detector
            return

        # Either the new detector is available (needs fresh
        # appsink wiring) or the old one was (need to drop the
        # now-orphaned detection branch). Either way the pipeline
        # has to be rebuilt.
        try:
            receiver.swap_detection_branch(new_detector)
        except PipelineStuckError:
            # ``logger.error`` (not ``logger.exception``): the caller
            # ``_install_detector`` already runs ``logger.exception``,
            # so a traceback here would just duplicate the stack frame.
            # The new detector was never wired, so there's nothing to
            # clean up – its backend session is alive in the unreferenced
            # instance, but its worker thread never started.
            logger.error(
                "detection swap blocked by stuck prior pipeline; "
                "keeping detector attached on prior cfg – next "
                "reload or restart will retry",
            )
            raise
        except Exception:
            # Best-effort rollback to the prior detector. Surface the
            # PRIMARY (forward-swap) exception even when rollback also
            # raises – the rollback failure is logged and silenced so the
            # operator sees the original cause.
            #
            # If rollback also raises, the receiver is in a known-bad
            # state – drop the detector reference so subsequent passes
            # route through off→on again instead of calling
            # ``reload_config`` on a half-applied detector.
            try:
                receiver.swap_detection_branch(old_detector)
            except Exception:
                logger.error(
                    "detection receiver rollback to prior detector failed; clearing reference",
                )
                self._person_detector = None
            else:
                self._person_detector = old_detector
            raise

        # ``swap_detection_branch`` already stopped the OLD
        # detector and started the NEW one inside the same call;
        # the orchestrator only owns the reference update.
        self._person_detector = new_detector

    def swap_video(self, new_cfg: AppConfig) -> None:
        """Apply a video-source config change live by swapping the
        receiver's input plugin in place.

        Routed via the dispatcher when the active plugin's
        ``config_changed(old, new)`` returns True or the
        ``video_source_type`` itself changes.

        Snapshots the receiver's current plugin/config before the swap so
        a failed forward swap can be rolled back to the prior runtime
        state, keeping the receiver alive on the old source.

        The receiver reference STAYS attached across every failure mode:
        runtime / UI paths assume a non-None ``app._video_receiver`` (e.g.
        ``build_marker_visual_state`` reads ``video_receiver.status_marker``
        every tick with no guard), so dropping it would crash the next
        frame. Re-raising without dropping lets the dispatcher revert
        config; the receiver stays on whatever state the failed swap left
        it in (typically the OLD plugin, since ``swap_input`` only assigns
        ``self._input`` AFTER teardown succeeds).
        """
        from openfollow.video.receiver import PipelineStuckError

        receiver = self._app._video_receiver
        # The animation tick runs after ``init_video`` populates
        # ``_video_receiver``; ``None`` here means the receiver was never
        # initialised. Raise so ``_apply_with_fallback`` reverts the
        # committed config instead of leaving stored cfg out of sync with
        # a missing runtime.
        if receiver is None:
            raise RuntimeError(
                "swap_video: no video receiver to swap – runtime is not initialised",
            )

        from openfollow.video.inputs import get_input_class

        new_input_cls = get_input_class(new_cfg.video_source_type)
        if new_input_cls is None:
            raise ValueError(
                f"Unknown video input type: {new_cfg.video_source_type!r}",
            )
        new_input_config = new_input_cls.runtime_config(new_cfg)

        old_source_type = receiver._source_type
        old_input_config = dict(receiver._input_config)

        try:
            receiver.swap_input(new_cfg.video_source_type, new_input_config)
        except PipelineStuckError:
            # A stuck old pipeline / discovery thread is the one failure
            # mode where rollback is unsafe – the rollback ``swap_input``
            # would re-attach the shared sink to a new pipeline while the
            # old one is still alive, racing on the resource we just
            # refused to hand over. Re-raise WITHOUT rollback; the receiver
            # stays attached reading its (still-old) ``_input`` and the
            # stuck thread finishes in the background.
            #
            # ``logger.error`` (not ``logger.exception``): the caller
            # ``_apply_with_fallback`` already logs the traceback.
            logger.error(
                "video swap blocked by stuck prior pipeline; keeping "
                "receiver attached on old plugin – next reload or "
                "restart will retry",
            )
            raise
        except Exception:
            # Best-effort rollback to the prior plugin/config. If rollback
            # ALSO raises, the receiver is in a known-bad state, but keep
            # the reference attached so runtime code reading
            # ``app._video_receiver.<x>`` on the next tick doesn't
            # AttributeError. The HUD surfaces the error via the status
            # marker; an explicit restart re-runs ``init_video`` cleanly.
            try:
                receiver.swap_input(old_source_type, old_input_config)
            except Exception:
                # ``logger.error``: ``_apply_with_fallback`` already
                # provides the primary stack trace.
                logger.error(
                    "video receiver rollback to prior cfg failed; leaving receiver attached in degraded state",
                )
            raise
        # A swap that succeeds settles a rebuild a failed reload left owed.
        self._app._video_swap_owed = False

    def init_web_server(self) -> None:
        from openfollow.runtime.diagnostics_export import DiagnosticsExport
        from openfollow.runtime.removable_media import list_media, scan_media, write_file
        from openfollow.web import ConfigWebServer  # noqa: F811
        from openfollow.web.routes import build_diagnostics_bundle

        archive = self._app._diagnostics_archive
        broker = self._privilege_broker
        server = ConfigWebServer(
            config_path=self._app._config_path,
            host=self._resolve_web_bind(),
            port=self._app._config.web_port,
            system_name=self._app._config.psn_system_name,
            psn_axes=self._app._config.psn_axis_map.code,
            psn_group=multicast_ipv4(self._app._config.psn_mcast_ip),
            command_queue=self._app._web_commands,
            # Resolved PSN bind IP for the web UI header so iface-pinned
            # boxes don't display empty/stale. The provider re-resolves it
            # live so a runtime IP change (static → DHCP) updates the
            # self-row + beacon interface without a restart.
            local_ip=self._resolved_source_ip(),
            station_ip=self.station_source_ip_or_none(),
            local_ip_provider=self.station_source_ip_or_none,
            station_iface_provider=lambda: self._app._config.psn_source_iface,
            runtime_stats_provider=self.get_runtime_stats_snapshot,
            crash_restarts_provider=lambda: int(getattr(self._app, "_crash_restarts", 0)),
            online_sync_status_provider=self._online_sync_status_provider,
            clock_sync=self.clock_sync,
            preview_snapshot_provider=self._preview_provider.get_snapshot,
            zone_state_provider=self._get_zone_states_snapshot,
            zone_diagnostics_provider=self._get_zone_diagnostics_snapshot,
            zone_test_send=self._zone_test_send,
            marker_positions_provider=self._get_marker_positions_snapshot,
            marker_position_provider=self._marker_position,
            path_state_provider=self._path_state,
            path_recorder=self._record_path,
            path_renamer=self._stage_path_rename,
            touch_remote=self._app._touch_remote,
            recording=self,
            surface_lock=self._app._surface_lock,
            # Live per-marker move speeds; the ``dict(...)`` copy is the
            # mutation-isolation boundary so the web thread never holds the live dict.
            marker_move_speeds_provider=lambda: dict(self._app._config.marker_move_speeds),
            update_source_provider=lambda: (
                self._app._config.update_github_repo,
                self._app._config.update_include_prereleases,
            ),
            full_snapshot_provider=self._snapshot_provider.get_snapshot,
            oriented_snapshot_provider=lambda: self._snapshot_provider.get_oriented_snapshot(),
            mouse3d_button_provider=self._mouse3d_latest_button,
            # Diagnostics + conflict-probe hooks. The web server may be built
            # before ``init_osc_transmitters``, so the manager can be ``None``
            # at construction time. These providers dereference
            # ``self._osc_transmitter_manager`` lazily on each call so they
            # pick it up once initialised and report ``None`` (not raise)
            # while it's still absent (boot, mid-restart).
            osc_binding_status_provider=self._osc_binding_status_provider,
            osc_binding_preview_provider=self._osc_binding_preview_provider,
            osc_binding_test_send=self._osc_binding_test_send,
            osc_binding_conflicts_provider=self._osc_binding_conflicts_provider,
            osc_manager_attached_provider=lambda: self._osc_transmitter_manager is not None,
            # MIDI Learn for the OSC binding form's Capture button. Pass
            # the broker's methods directly so the web layer doesn't import
            # the broker class.
            midi_capture_arm=self._midi_capture_broker.arm,
            midi_capture_poll=self._midi_capture_broker.poll,
            # MIDI page reads. Provider closures bridge the substrate's
            # typed shapes into plain dicts. Both substrates are eagerly
            # constructed in ``__init__``, so they exist by now.
            midi_discovered_devices_provider=(self._midi_discovered_devices_provider),
            midi_fader_values_provider=self._midi_fader_values_provider,
            marker_fader_values_provider=self._marker_fader_values_provider,
            # Log fallback so the diagnostics bundle has a source on
            # non-systemd hosts.
            log_ring=self._app._log_ring,
            # Read-only host-network snapshot for the Overview block.
            # Lazy-deferred so the adapter is queried only on Overview open.
            network_state_provider=self._network_state_provider,
            station_fqdn_problems_provider=self.station_fqdn_problems,
            # Web write path: raw editable config snapshot for the form +
            # apply / renew handlers (broker-elevated, serialised).
            network_config_provider=self._network_config_provider,
            network_interfaces_provider=self._network_interfaces_provider,
            network_address_sources_provider=self._network_address_sources_provider,
            network_apply_handler=self._handle_network_apply,
            network_renew_handler=self._handle_network_renew,
            network_vlan_provider=self._network_vlan_provider,
            network_vlan_create_handler=self._handle_network_vlan_create,
            network_vlan_delete_handler=self._handle_network_vlan_delete,
            network_saved_provider=self._network_saved_provider,
            network_forget_handler=self._handle_network_forget,
            network_rescan_handler=self._forget_network_reading,
            # Privilege capability snapshot for the diagnostics bundle.
            privilege_states_provider=self._privilege_states_provider,
            privilege_warning_provider=self._privilege_warning_provider,
            # Boot-autostart switch: host state on read, broker-elevated write.
            autostart_state_provider=self._autostart_state_provider,
            autostart_apply_handler=self._handle_autostart_apply,
            # Pi camera setup: config.txt read as itself, changed through the broker.
            camera_setup_state_provider=self._camera_setup_state_provider,
            camera_setup_apply_handler=self._handle_camera_setup_apply,
            camera_setup_restart_handler=self._handle_camera_setup_restart,
            station_power_provider=self.station_power.refresh,
            station_power_handler=self.power_station,
            marker_catalog_provider=lambda: self._app._marker_catalog,
            marker_catalog_sync_provider=lambda: self._app._marker_catalog_sync,
            marker_rename_handler=lambda marker_ids: self._app._apply_catalog_names(marker_ids),
            # Live gamepad snapshot for the diagnostics bundle's E9 section.
            gamepad_runtime_provider=self._gamepad_runtime_snapshot,
            # Diagnostics I/O providers (recent I/O + USB visibility).
            # Deferred closures so they read fresh state per bundle and
            # degrade gracefully while a subsystem is booting.
            recent_osc_sends_provider=self._recent_osc_sends_provider,
            osc_listener_status_provider=self._osc_listener_status_provider,
            network_planes_provider=self.network_plane_status,
            recent_midi_events_provider=self._recent_midi_events_provider,
            midi_port_names_provider=self._midi_port_names_provider,
            camera_names_provider=self._camera_names_provider,
            # Startup PSN-source advisory for the PSN section.
            psn_source_advisory_provider=self._psn_source_advisory,
            media_list_provider=lambda: list_media(broker),
            media_scan_provider=lambda: scan_media(broker),
            web_bind_advisory_provider=self._web_bind_advisory,
            diagnostics_archive=archive,
        )
        self.diagnostics_export = DiagnosticsExport(
            build=lambda: build_diagnostics_bundle(server),
            write=lambda media_id, filename, data: write_file(media_id, filename, data, broker),
        )
        server.diagnostics_export = self.diagnostics_export
        self._app._web_server = server
        server.start()
        if archive is not None:
            self._start_auto_diagnostics(server, archive, self.diagnostics_export.collecting)

    def _start_auto_diagnostics(
        self, server: ConfigWebServer, archive: DiagnosticsArchive, collecting: threading.Lock
    ) -> None:
        from openfollow.runtime.auto_diagnostics import AutoDiagnostics
        from openfollow.web.routes import build_diagnostics_text

        self.auto_diagnostics = AutoDiagnostics(
            archive,
            lambda reason, on_live_read: build_diagnostics_text(server, reason=reason, on_live_read=on_live_read),
            self.get_runtime_stats_snapshot,
            self.network_plane_status,
            collecting,
        )
        self.auto_diagnostics.start(crash_restarts=self._app._crash_restarts)

    def _begin_stop_bundle(self) -> StopBundle | None:
        """The bundle of this stop; returns once the running services have been read."""
        auto = self.auto_diagnostics
        if auto is None:
            return None
        if not self.stop_kind:
            auto.stop()
            return None
        kind, reason = self.stop_kind, "OpenFollow was stopped"
        if self._app._web_commands.is_update_busy():
            kind, reason = "update", "OpenFollow was stopped by an update"
        elif kind == "restart":
            reason = "OpenFollow was restarted"
        bundle = auto.begin_stop(kind, reason)
        if bundle is not None:
            bundle.wait_live_read()
        return bundle

    def _psn_source_advisory(self) -> dict[str, str]:
        """Web provider: the PSN-source advisory recorded by the network start
        when the pinned ``psn_source_iface`` could not be honoured. Read live (not snapshotted) so the PSN section
        reflects the current degraded state.
        """
        return {
            "status": str(getattr(self._app, "_psn_source_status", "")),
            "banner": str(getattr(self._app, "_psn_source_banner", "")),
            "resolved_ip": str(getattr(self._app, "_psn_source_resolved_ip", "")),
        }

    def _gamepad_runtime_snapshot(self) -> list[dict[str, Any]]:
        """Diagnostics provider: live per-controller SDL state as plain dicts.

        Deferred (called per bundle generation) so it picks up the input
        manager once it's initialised and degrades to an empty list while
        it's still absent (boot / mid-restart) rather than raising."""
        im = self._app._input_manager
        if im is None:
            return []
        return [asdict(info) for info in im.gamepad_handler.runtime_snapshot()]

    def _osc_listener_status_provider(self) -> dict[str, Any]:
        """Diagnostics provider: live OSC inbound-listener status (bound port,
        multicast group + whether the join actually succeeded, sender
        allowlist). Deferred so it reads the running ``OscService`` per
        bundle."""
        return self._osc_service.listener_status()

    def _recent_osc_sends_provider(self) -> list[dict[str, Any]]:
        """Diagnostics provider: recent OSC send / skip events across every
        transmitter row, most-recent-first, in the dict shape the bundle
        renders (``age_s`` / ``status`` / ``address`` / ``args``).

        Flattens each row's
        :class:`~openfollow.osc.transmitter.BindingRingBuffer`. Deferred so
        it picks up the manager once ``init_osc_transmitters`` runs and
        degrades to ``[]`` while the manager is still absent."""
        manager = self._osc_transmitter_manager
        if manager is None:
            return []
        now = time.monotonic()
        flattened: list[dict[str, Any]] = []
        for row_id in manager.row_ids():
            entries = manager.ring_buffer_for(row_id)
            if not entries:
                continue
            for entry in entries:
                flattened.append(
                    {
                        "age_s": max(0.0, now - entry.ts),
                        "status": entry.status,
                        # A skip often has an empty address (the address
                        # template may be what failed to render); fold the
                        # skip reason in so the line is self-explanatory.
                        # ``error`` is "" on every ``sent`` entry, so this
                        # only folds for skips without a status guard.
                        "address": entry.address or entry.error,
                        "args": tuple(entry.args),
                    }
                )
        # Smallest age == most recent; ``ts`` is monotonic so the ordering is
        # comparable across rows. Truncate to keep the bundle bounded.
        flattened.sort(key=lambda d: d["age_s"])
        return flattened[:_RECENT_OSC_SENDS_LIMIT]

    def _recent_midi_events_provider(self) -> list[dict[str, Any]]:
        """Diagnostics provider: recent MIDI events in the dict shape the
        bundle renders (``age_s`` / ``patch_id`` / ``type`` / ``channel``
        / ``number`` / ``value``).

        Reads :meth:`MidiSubsystem.recent_events` – the always-on receive
        ring, distinct from the one-shot MIDI-Learn capture broker, so the
        bundle reflects activity outside learn mode. The subsystem is
        constructed eagerly in ``__init__`` so this never sees a ``None``."""
        now = time.monotonic()
        # Newest-first to match the adjacent most-recent-first OSC list;
        # ``recent_events()`` returns the ring oldest-first.
        return [
            {"age_s": max(0.0, now - event.timestamp), **event.as_dict()}
            for event in reversed(self._midi.recent_events())
        ]

    def _midi_port_names_provider(self) -> list[str]:
        """Diagnostics provider: names of the connected MIDI input devices,
        for the USB-visibility cross-reference. Reads
        :meth:`MidiSubsystem.connected_port_names` – the hotplug-tracked
        cache – rather than a live ``discover()``, so a bundle download
        never blocks the web thread on an ALSA enumeration or flips the
        ``midi_unavailable`` badge as a side effect. The normalised name
        substring-matches the USB device string."""
        return self._midi.connected_port_names()

    def _camera_names_provider(self) -> list[str]:
        """Diagnostics provider: OS-enumerated USB camera names for the
        USB-visibility cross-reference. Thin bridge to
        :func:`openfollow.video.inputs.usb_camera_names` (V4L2 on Linux,
        AVFoundation on macOS); never raises."""
        from openfollow.video import inputs

        return inputs.usb_camera_names()

    def _read_network(self) -> NetworkReading | None:
        """The backend reading the web UI's network sections render from; ``None`` without an adapter.

        Shared while younger than :data:`_NETWORK_READING_MAX_AGE_S`.
        """
        adapter = getattr(self, "_network_adapter", None)
        if adapter is None:
            return None
        with self._network_reading_lock:
            held = self._network_reading
            if held is not None and time.monotonic() - held[1] < _NETWORK_READING_MAX_AGE_S:
                return held[2]
            self._network_reading_ticket += 1
            ticket = self._network_reading_ticket
        reading = cast("NetworkReading", adapter.read_network())
        with self._network_reading_lock:
            held = self._network_reading
            if ticket > self._network_reading_floor and (held is None or ticket > held[0]):
                self._network_reading = (ticket, time.monotonic(), reading)
        return reading

    def _forget_network_reading(self) -> None:
        """Drop the shared reading, and any read already under way: after a change to the network, or for Scan."""
        with self._network_reading_lock:
            self._network_reading = None
            self._network_reading_floor = self._network_reading_ticket

    def _network_state_provider(self) -> dict[str, Any] | None:
        """Snapshot the active adapter's state for the web Overview.

        Returns:
            ``None`` only when no adapter is wired (boot mid-stream).
            ``{"interfaces": [], "writable": bool}`` when the adapter
            reports no non-loopback interfaces – the Overview partial
            and tests rely on this empty-dict shape.
            Otherwise a full snapshot dict with ``active_interface``,
            ``method``, ``address``, etc.

        The Overview partial degrades gracefully on every shape –
        renders the "configure from the device" banner when the dict
        is empty / missing fields.
        """
        reading = self._read_network()
        if reading is None:
            return None
        adapter = self._network_adapter
        interfaces = reading.interfaces
        if not interfaces:
            return {"interfaces": [], "writable": adapter.is_writable()}
        # Pick the first interface that's up; fall back to the first.
        chosen = next((i for i in interfaces if i.is_up), interfaces[0])
        state = reading.states.get(chosen.name)
        if state is None:
            return {
                "interfaces": [i.name for i in interfaces],
                "writable": adapter.is_writable(),
                "backend": adapter.backend_name,
            }
        method_label = {
            "dhcp": "DHCP",
            "dhcp_manual": "DHCP with manual address",
            "static": "Static",
        }.get(state.ipv4.method.value, state.ipv4.method.value)
        lease = state.lease
        # Pre-format the dotted subnet mask and lease label server-side
        # so the template doesn't need to import network helpers.
        # ``prefix`` and ``lease_remaining`` stay in the payload as
        # numeric fields for any future API caller that wants the raw
        # values.
        from openfollow.network.validate import prefix_to_mask

        lease_seconds = lease.lease_seconds_remaining if lease and lease.lease_seconds_remaining is not None else None
        return {
            "interfaces": [i.name for i in interfaces],
            "active_interface": state.interface.name,
            "method": method_label,
            "address": state.ipv4.address or "–",
            "prefix": state.ipv4.prefix,
            "subnet_mask": prefix_to_mask(state.ipv4.prefix),
            "router": state.ipv4.router or "–",
            "dns": list(state.ipv4.dns),
            "lease_remaining": lease_seconds,
            "lease_remaining_display": format_lease_remaining(lease_seconds),
            "writable": adapter.is_writable(),
            "backend": adapter.backend_name,
        }

    def _network_config_provider(
        self,
        iface: str | None = None,
    ) -> dict[str, Any] | None:
        """Raw editable snapshot of host network config for the web write
        form.

        Like :meth:`_network_state_provider`, but returns the IPv4 *method
        value* (``"dhcp"`` / ``"dhcp_manual"`` / ``"static"``) and raw
        address / prefix / router / dns (empty string / ``None`` / ``[]``,
        not the ``"–"`` display dashes) so the form can pre-fill its inputs.
        ``iface`` selects a specific interface; ``None`` picks the first one
        that's up (else the first). Returns ``None`` when no adapter is wired.
        """
        reading = self._read_network()
        if reading is None:
            return None
        adapter = self._network_adapter
        interfaces = reading.interfaces
        names = [i.name for i in interfaces]
        base: dict[str, Any] = {
            "interfaces": names,
            "writable": adapter.is_writable(),
            "backend": adapter.backend_name,
        }
        if not interfaces:
            return base
        chosen_name = iface if iface in names else None
        if chosen_name is None:
            chosen = next((i for i in interfaces if i.is_up), interfaces[0])
            chosen_name = chosen.name
        base["active_interface"] = chosen_name
        state = reading.states.get(chosen_name)
        if state is None:
            base.update(
                method="dhcp",
                address="",
                prefix=None,
                subnet_mask="",
                router="",
                dns=[],
                lease_display=None,
            )
            return base
        lease = state.lease
        lease_seconds = lease.lease_seconds_remaining if lease and lease.lease_seconds_remaining is not None else None
        from openfollow.network.validate import prefix_to_mask

        base.update(
            method=state.ipv4.method.value,
            address=state.ipv4.address or "",
            prefix=state.ipv4.prefix,
            subnet_mask=prefix_to_mask(state.ipv4.prefix) or "",
            router=state.ipv4.router or "",
            dns=list(state.ipv4.dns),
            lease_display=format_lease_remaining(lease_seconds),
        )
        return base

    def _network_interfaces_provider(self) -> list[dict[str, Any]]:
        """Every non-loopback interface with its full IPv4 detail and up-state.

        Each row carries router / DNS / lease as well as the address, so the
        card can render every interface's editor without a second read.
        """
        from openfollow.network.validate import prefix_to_mask

        reading = self._read_network()
        if reading is None:
            return []
        rows: list[dict[str, Any]] = []
        for iface in reading.interfaces:
            row: dict[str, Any] = {
                "name": iface.name,
                "kind": iface.kind,
                "is_up": iface.is_up,
                "address": "",
                "prefix": None,
                "subnet_mask": "",
                "method": "dhcp",
                "router": "",
                "dns": [],
                "lease_display": None,
            }
            state = reading.states.get(iface.name)
            if state is not None:
                lease = state.lease
                seconds = lease.lease_seconds_remaining if lease and lease.lease_seconds_remaining is not None else None
                row.update(
                    address=state.ipv4.address or "",
                    prefix=state.ipv4.prefix,
                    subnet_mask=prefix_to_mask(state.ipv4.prefix) or "",
                    method=state.ipv4.method.value,
                    router=state.ipv4.router or "",
                    dns=list(state.ipv4.dns),
                    lease_display=format_lease_remaining(seconds),
                )
            rows.append(row)
        return rows

    def _network_saved_provider(self) -> list[dict[str, Any]]:
        """Every interface that is not present but has saved settings, as the card shows them."""
        from openfollow.network.validate import prefix_to_mask

        reading = self._read_network()
        if reading is None:
            return []
        return [
            {
                "name": saved.name,
                "kind": "vlan" if saved.vlan_id is not None else None,
                "address": saved.ipv4.address or "",
                "prefix": saved.ipv4.prefix,
                "subnet_mask": prefix_to_mask(saved.ipv4.prefix) or "",
                "method": saved.ipv4.method.value,
                "router": saved.ipv4.router or "",
                "dns": list(saved.ipv4.dns),
                "lease_display": None,
                "vlan_parent": saved.vlan_parent,
                "vlan_id": saved.vlan_id,
            }
            for saved in reading.saved
        ]

    def _network_address_sources_provider(self) -> list[dict[str, Any]] | None:
        """Every interface's address and its source, read now for the diagnostics bundle.

        The backend's strict read, not the panel's: a failure raises rather than
        reading as DHCP or as no interfaces. ``None`` when the backend cannot say.
        """
        adapter = getattr(self, "_network_adapter", None)
        if adapter is None:
            return None
        readings = adapter.read_address_sources()
        return None if readings is None else [asdict(r) for r in readings]

    def _handle_network_apply(
        self,
        iface: str,
        config: Ipv4Config,
    ) -> ApplyResult:
        """Apply an IPv4 config to ``iface`` via the adapter.

        Serialised with the renew path (``_network_op_lock``) so concurrent
        web requests can't race the host's network state. Validation is the
        caller's job – the route runs :func:`validate_apply` first.
        """
        from openfollow.network.adapter import ApplyResult

        adapter = getattr(self, "_network_adapter", None)
        if adapter is None:
            return ApplyResult(ok=False, message="No network adapter available.")
        if not adapter.is_writable():
            return ApplyResult(ok=False, message="Read-only host – cannot apply.")
        with self.network_change():
            result = cast(ApplyResult, adapter.apply_ipv4(iface, config))
        if result.ok and not result.pending:
            # The answer sends the browser to the new address, so the web UI serves there first.
            self._follow_web_bind(wait_s=_WEB_REBIND_WAIT_S)
        return result

    def _handle_network_renew(self, iface: str) -> ApplyResult:
        """Renew the DHCP lease on ``iface`` via the adapter, serialised
        with apply (see :meth:`_handle_network_apply`)."""
        from openfollow.network.adapter import ApplyResult

        adapter = getattr(self, "_network_adapter", None)
        if adapter is None:
            return ApplyResult(ok=False, message="No network adapter available.")
        if not adapter.is_writable():
            return ApplyResult(ok=False, message="Read-only host – cannot renew.")
        with self.network_change():
            return cast(ApplyResult, adapter.renew_lease(iface))

    def _network_vlan_provider(self) -> dict[str, Any]:
        """Whether this backend owns VLAN links, and the ones that exist."""
        adapter = getattr(self, "_network_adapter", None)
        if adapter is None or not adapter.supports_vlans():
            return {"supported": False, "vlans": []}
        try:
            reading = self._read_network()
        except Exception:  # noqa: BLE001
            logger.exception("VLAN list read failed")
            return {"supported": True, "vlans": []}
        vlans = reading.vlans if reading is not None else ()
        return {
            "supported": True,
            "vlans": [{"name": v.name, "parent": v.parent, "vlan_id": v.vlan_id} for v in vlans],
        }

    def _handle_network_vlan_create(self, parent: str, vlan_id: int) -> ApplyResult:
        """Create a VLAN sub-interface, serialised with the other network
        writes (see :meth:`_handle_network_apply`)."""
        from openfollow.network.adapter import ApplyResult

        adapter = getattr(self, "_network_adapter", None)
        if adapter is None:
            return ApplyResult(ok=False, message="No network adapter available.")
        if not adapter.is_writable():
            return ApplyResult(ok=False, message="Read-only host – cannot create a VLAN.")
        with self.network_change():
            return cast(ApplyResult, adapter.create_vlan(parent, vlan_id))

    def _handle_network_vlan_delete(self, name: str) -> ApplyResult:
        """Delete a VLAN sub-interface, serialised with the other network
        writes (see :meth:`_handle_network_apply`)."""
        from openfollow.network.adapter import ApplyResult

        adapter = getattr(self, "_network_adapter", None)
        if adapter is None:
            return ApplyResult(ok=False, message="No network adapter available.")
        if not adapter.is_writable():
            return ApplyResult(ok=False, message="Read-only host – cannot delete a VLAN.")
        with self.network_change():
            return cast(ApplyResult, adapter.delete_vlan(name))

    def _handle_network_forget(self, name: str) -> ApplyResult:
        """Delete the saved settings of an interface that is not present, serialised
        with the other network writes (see :meth:`_handle_network_apply`)."""
        from openfollow.network.adapter import ApplyResult

        adapter = getattr(self, "_network_adapter", None)
        if adapter is None:
            return ApplyResult(ok=False, message="No network adapter available.")
        if not adapter.is_writable():
            return ApplyResult(ok=False, message="Read-only host – cannot delete saved settings.")
        with self.network_change():
            return cast(ApplyResult, adapter.forget_interface(name))

    def _privilege_warning_provider(self) -> PrivilegeWarning | None:
        """The web UI's page banner when privileged actions can't run."""
        from openfollow.privilege.readiness import current

        return current(getattr(self, "_privilege_broker", None))

    def _privilege_states_provider(self) -> dict[str, str]:
        """Snapshot every capability's state for the web UI.

        Returns ``{name: state.value}`` so the template can compare
        against string literals without an enum import.
        """
        broker = getattr(self, "_privilege_broker", None)
        if broker is None:
            return {}
        return {name: state.value for name, state in broker.states().items()}

    def _camera_setup_state_provider(self) -> dict[str, Any]:
        """Web provider: the Pi camera the boot configuration names, and the cameras libcamera sees."""
        from openfollow.privilege.camera_config import read_camera_setup
        from openfollow.video.inputs.picam import discover_cameras

        return {**_camera_setup_view(read_camera_setup()), "detected": discover_cameras()}

    def _handle_camera_setup_apply(self, token: str) -> dict[str, Any]:
        """Web write path: name the camera in config.txt and start it now where possible."""
        from openfollow.privilege.broker import PrivilegeError
        from openfollow.privilege.camera_config import parse_token, read_camera_setup
        from openfollow.privilege.camera_setup import apply_camera

        broker = getattr(self, "_privilege_broker", None)
        if broker is None:
            return {"ok": False, "error": _NO_BROKER, **_camera_setup_view(read_camera_setup())}
        try:
            choice = parse_token(token)
        except ValueError:
            return {
                "ok": False,
                "error": "That is not a camera this station offers.",
                **_camera_setup_view(read_camera_setup()),
            }
        web_commands = self._app._web_commands
        released = False

        def _release() -> bool:
            nonlocal released
            released = True
            return bool(web_commands.release_camera(_CAMERA_RELEASE_TIMEOUT_S))

        # One change at a time: two interleaved would each unload what the other loaded.
        with self._camera_setup_lock:
            try:
                state, changed = apply_camera(broker, choice, release=_release)
            except PrivilegeError as exc:
                if released:
                    web_commands.request_video_rebuild()
                return {"ok": False, "error": _autostart_failure_text(exc), **_camera_setup_view(read_camera_setup())}
            if changed or released:
                web_commands.request_video_rebuild()
        return {"ok": True, **_camera_setup_view(state)}

    def _handle_camera_setup_restart(self) -> dict[str, Any]:
        """Web write path: reboot so a camera change that could not be made live applies."""
        from openfollow.privilege.broker import PrivilegeError
        from openfollow.privilege.camera_setup import restart_station

        broker = getattr(self, "_privilege_broker", None)
        if broker is None:
            return {"ok": False, "error": _NO_BROKER}
        try:
            restart_station(broker)
        except PrivilegeError as exc:
            return {"ok": False, "error": _autostart_failure_text(exc)}
        return {"ok": True}

    def power_station(self, action: str) -> Refusal | None:
        """Off the main loop: restart or shut down the computer; why it did not, or ``None`` once started.

        A running recording ends first, with the action as its reason; systemd then stops
        OpenFollow like any orderly stop.
        """
        from openfollow.privilege.broker import PrivilegeError

        if action not in self.station_power.refresh():
            return NOT_OFFERED
        web_commands = self._app._web_commands
        refusal = web_commands.take_power(action)
        if refusal is not None:
            return refusal
        reason = recording_store.END_STATION_RESTART if action == RESTART else recording_store.END_STATION_SHUTDOWN
        try:
            self._answer_from_main_loop(lambda: self._stop_recording_now(reason))
        except RecordingRefused:
            # A main loop that does not answer is a reason to restart, not to refuse it.
            logger.warning("Recording not ended before the station %s: the main loop did not answer", action)
        except BaseException:
            web_commands.release_power()
            raise
        try:
            # Outside every queue lock: the main loop takes them too, and sudo can take seconds.
            self.station_power.run(action)
        except PrivilegeError as exc:
            web_commands.release_power()
            logger.warning("Station %s refused: %s", action, exc)
            return Refusal(FAILED[action], "Details in Logs.")
        except BaseException:
            web_commands.release_power()
            raise
        logger.info("Station %s started", action)
        return None

    def _autostart_state_provider(self, service_name: str) -> dict[str, Any]:
        """Web provider: does ``service_name`` start at boot?

        Reads the host every time, so the switch in the browser cannot disagree
        with what systemd will do at the next boot.
        """
        from openfollow.privilege.autostart import read_autostart

        state = read_autostart(service_name)
        return {
            "available": state.available,
            "enabled": state.enabled,
            "reason": state.reason,
        }

    def _handle_autostart_apply(self, service_name: str, enabled: bool) -> dict[str, Any]:
        """Web write path: flip the unit's boot enablement through the broker.

        Returns the post-write host state so a failed elevation still re-renders
        the switch where systemd actually left it.
        """
        from openfollow.privilege.autostart import set_autostart
        from openfollow.privilege.broker import PrivilegeError

        broker = getattr(self, "_privilege_broker", None)
        if broker is None:
            message = "Elevated actions are not available on this build."
            return {"ok": False, "error": message, "available": False, "enabled": False, "reason": message}
        try:
            state = set_autostart(broker, service_name, enabled=enabled)
        except PrivilegeError as exc:
            return {
                "ok": False,
                "error": _autostart_failure_text(exc),
                **self._autostart_state_provider(service_name),
            }
        # A zero exit from systemctl is not the same as the setting having
        # taken: report success only where the host now agrees, or the banner
        # would announce the opposite of the state rendered beside it.
        applied = state.available and state.enabled == enabled
        return {
            "ok": applied,
            "error": "" if applied else (state.reason or _AUTOSTART_NOT_APPLIED),
            "available": state.available,
            "enabled": state.enabled,
            "reason": state.reason,
        }

    def _osc_binding_status_provider(
        self,
        row_id: str,
    ) -> dict[str, Any] | None:
        """Bridge from the web layer's status hook to the live
        :class:`OscTransmitterManager`. ``None`` while the manager
        isn't attached so the route surfaces ``available=False``."""
        manager = self._osc_transmitter_manager
        if manager is None:
            return None
        return manager.status_for(row_id)

    def _osc_binding_preview_provider(
        self,
        row_id: str,
    ) -> dict[str, Any] | None:
        """Render the row's templates against current marker state
        without sending. ``None`` while the manager isn't attached."""
        manager = self._osc_transmitter_manager
        if manager is None:
            return None
        return manager.preview_for(row_id)

    def _osc_binding_test_send(self, row_id: str) -> dict[str, Any]:
        """One-shot send for the row, bypassing its ``enabled`` flag.
        Empty dict when the manager isn't attached or the row is
        unknown – both collapse to ``available=False`` in the route
        layer's contract."""
        manager = self._osc_transmitter_manager
        if manager is None:
            return {}
        result = manager.test_send(row_id)
        return result or {}

    def _osc_binding_conflicts_provider(
        self,
        kind: str,
        identifier: str,
        owner: str,
    ) -> list[str]:
        """Conflict-probe bridge for the on-blur validator. Wraps
        :meth:`ConflictRegistry.conflicts_for` with the
        ``InputBinding`` construction so the web layer doesn't have
        to reach into the input subsystem's types."""
        from openfollow.input.conflicts import InputBinding

        return self._conflict_registry.conflicts_for(
            InputBinding(kind=kind, identifier=identifier),  # type: ignore[arg-type]
            owner=owner,
        )

    def init_input_manager(self) -> None:
        self._app._input_manager = InputManager(self._app)
        # Wire the OSC transmitter manager's Hotkey / ControllerButton
        # trigger dispatch to the input event bus. ``init_osc_transmitters``
        # ran before the InputManager's bus existed, so this late-binding
        # ``attach_event_bus`` is the seam where both halves meet. ``None``
        # means it was skipped or failed – that run just gets no OSC trigger
        # dispatch; the rest of the input system still works.
        if self._osc_transmitter_manager is not None:
            self._osc_transmitter_manager.attach_event_bus(
                self._app._input_manager.event_bus,
            )

    def update_video(self) -> None:
        update_video_helper(self._app, logger)

    def update_marker_visuals(self, dt: float) -> None:
        """Push current marker + camera state to the Cairo overlay renderer.

        Builds a new OverlayState every frame and swaps it in whole: the HUD
        render thread may still be drawing the previous one, so a state is never
        changed or reused once handed over. ``dt`` is the real seconds since the previous
        animate frame; it feeds the velocity estimate each controlled marker
        broadcasts, so it carries no default - a wrong step silently rescales
        every velocity on the wire.
        """
        self._step_latency_probe()
        state = build_marker_visual_state(
            self._app,
            system_stats=self._system_stats,
            person_detector=self._person_detector,
            cam_params_buffer=self._cam_params_buffer,
            dt=dt,
            network_alerts=self.network_alerts(),
            control_conflicts=self._control_conflicts,
            remote_controllers=self._remote_controllers,
            remote_values=self._remote_control_values,
            latency_flash=self._latency_probe.screen_level(),
        )

        recording = self._recording
        if recording is not None and recording.writing:
            recording.note_markers(marker_snapshot(self._app, self._remote_controllers, self._remote_control_values))

        # Replaced on the main thread; a state the render thread received at a refresh is never changed.
        # ``init_video`` assigns ``self._overlay_renderer`` before this path
        # runs (the frame clock is gated by canvas readiness), so the None arm is
        # unreachable at runtime.
        if self._overlay_renderer is not None:  # pragma: no branch
            self._overlay_renderer.state = state

    # -- Camera latency ------------------------------------------------------

    def _latency_feed(self) -> tuple[str, int] | None:
        """What a run measures: the source and the pipeline it plays through, None while no video is decoded."""
        receiver = self._app._video_receiver
        if receiver is None or not receiver.status_marker.snapshot().is_connected:
            return None
        return (self._app._config.video_source_type, receiver.pipeline_builds)

    def start_latency_run(self) -> None:
        """Start a camera latency run (GTK main thread); a run already going carries on."""
        probe = self._latency_probe
        if probe.active:
            return
        source_type = self._app._config.video_source_type
        if self._hud_render is None or self._no_screen:
            probe.refuse(FailureReason.NO_DISPLAY)
        elif source_type == MEDIA_GALLERY:
            probe.refuse(FailureReason.MEDIA_GALLERY)
        else:
            probe.start(self._monotonic_us(), self._latency_feed(), source_type)
        receiver = self._app._video_receiver
        if probe.active and receiver is not None:
            receiver.set_frame_listener(self._on_latency_frame)
            logger.info("Camera latency run started.")

    def latency_status(self) -> dict[str, Any]:
        """The latency run for the web UI, see ``LatencyProbe.status``."""
        return self._latency_probe.status(self._monotonic_us())

    def latency_last_success(self) -> dict[str, Any] | None:
        """The last successful run, kept until a later one succeeds; failures never replace it."""
        result = self._latency_probe.last_success
        return result.to_dict(self._monotonic_us()) if result is not None else None

    def _on_latency_frame(self, buffer: Any, caps: Any) -> None:
        # Streaming thread: stamp the arrival before the read. A raise would drop the frame from the display.
        from openfollow.video.frame_luma import frame_mean_luma

        arrival = self._monotonic_us()
        try:
            luma = frame_mean_luma(buffer, caps)
        except Exception:
            logger.exception("Camera latency: a frame could not be read; the run ends.")
            luma = None
        self._latency_probe.feed(arrival, luma)

    def _step_latency_probe(self) -> None:
        """Frame loop: move a run on; nothing while idle."""
        probe = self._latency_probe
        if not probe.active:
            return
        probe.step(self._monotonic_us(), self._latency_feed())
        if not probe.active:
            self._end_latency_run()

    def _end_latency_run(self) -> None:
        """The receiver stops handing frames over, and the outcome is logged."""
        receiver = self._app._video_receiver
        if receiver is not None:
            receiver.set_frame_listener(None)
        status = self._latency_probe.status()
        if (result := status["result"]) is not None:
            logger.info(
                "Camera latency: median %.0f ms (%.0f to %.0f ms) over %d changes.",
                result["median_ms"],
                result["min_ms"],
                result["max_ms"],
                result["samples"],
            )
        else:
            logger.info("Camera latency run ended: %s", (status["failure"] or {}).get("reason"))

    def apply_detection_pin(self, dt: float = NOMINAL_FRAME_DT) -> None:
        """Drive controlled marker(s) from detection with EMA smoothing.

        ``dt`` (seconds since the previous animate frame) keeps the smoothing /
        prediction frame-rate-independent.
        """
        apply_detection_pin_helper(
            self._app,
            person_detector=self._person_detector,
            unproject_cam_buffer=self._unproject_cam_buffer,
            screen_point_buffer=self._screen_point_buffer,
            dt=dt,
            unproject_cache=self._pin_unproject_cache,
        )

    def init_zone_engine(self) -> None:
        """Create the zone engine from config, wired to the shared OSC service."""
        from openfollow.zones import ZoneEngine

        cfg = self.zones_config()
        self._restage_osc_egress(self._app._config.osc_destinations)
        self._zone_engine = ZoneEngine(
            cfg,
            self._osc_service,
            self._app._config.osc_destinations,
            egress_provider=self._osc_egress.for_destination,
        )

    def update_zone_triggers(self, dt: float) -> None:
        """Lift each controlled marker inside a raising zone, every frame; then evaluate zone
        membership and emit OSC, throttled by ``eval_fps``.

        ``dt`` is the frame's motion step, the time the lift's ramp advances by.
        """
        self._update_zone_heights(dt)
        if self._zone_engine is None:
            return
        cfg = self.zones_config()
        if not cfg.enabled:
            return

        now = time.monotonic()
        interval = 1.0 / max(1, int(cfg.eval_fps))
        if now - self._last_zone_eval < interval:
            return
        self._last_zone_eval = now

        marker_positions = self._collect_marker_positions()
        detection_positions = self._collect_detection_positions()
        self._zone_engine.update(marker_positions, detection_positions)

    def note_released_marker(self, marker_id: int) -> None:
        """Keep where this station sent a marker it gives up, for a prompt return to it."""
        server = self._app._server
        marker = server.get_marker(marker_id) if server is not None else None
        if marker is not None:
            self._released_markers[marker_id] = (marker.pos, marker.lift, time.monotonic())

    def place_taken_over_marker(self, marker: Marker) -> bool:
        """Start ``marker``, newly controlled here, where it was last sent; False when nobody sent it lately.

        The position received last counts, else the one this station sent
        before it released the marker. What goes out does not move.
        """
        start = self._received_start(marker.marker_id)
        if start is None:
            released = self._released_markers.get(marker.marker_id)
            if released is None or time.monotonic() - released[2] > MARKER_TTL_S:
                return False
            start = released[0], released[1]
        pos, lift = start
        self._zone_heights.begin(marker.marker_id, lift)
        marker.set_lift(lift)
        marker.set_pos(*pos)
        return True

    def _received_start(self, marker_id: int) -> tuple[Vec3, float] | None:
        """A received marker's own position and the zone height its Z holds, or None without a usable one.

        No stream says how much of a Z is a zone's height, so the height of the zone here counts.
        """
        from openfollow.zones.heights import height_at, raising_zones, zone_outlines

        receiver = self._app._psn_receiver
        received = receiver.get_marker(marker_id) if receiver is not None else None
        if received is None:
            return None
        x, y, z = received.pos
        never_placed = received.status == 0.0 and (x, y, z) == (0.0, 0.0, 0.0)
        if never_placed or not all(abs(value) <= MAX_REACH_M for value in (x, y, z)):
            return None
        lift = height_at(zone_outlines(raising_zones(self._app._config)), x, y)
        return (x, y, z - lift), lift

    def _update_zone_heights(self, dt: float) -> None:
        """Set each controlled marker's lift; it rides on what is sent, never on ``marker.pos``."""
        from openfollow.zones.heights import raising_zones

        app = self._app
        server = app._server
        markers = {
            marker_id: marker
            for marker_id in app._controlled_ids
            if server is not None and (marker := server.get_marker(marker_id)) is not None
        }
        positions = {marker_id: marker.pos[:2] for marker_id, marker in markers.items()}
        lifts = self._zone_heights.step(positions, raising_zones(app._config), dt)
        for marker_id, marker in markers.items():
            marker.set_lift(lifts[marker_id])

    def _collect_marker_positions(self) -> list[tuple[tuple[str, int], float, float]]:
        """PSN-absolute XY positions of all viewable markers (controlled + remote).

        ``marker.pos`` is the single canonical frame for marker state:
        PSN-absolute world coordinates, the frame PSN carries on its default axes,
        the frame the renderer projects from, and the frame zone vertices
        are stored in. No grid-offset translation here.
        """
        app = self._app
        controlled = set(app._controlled_ids)
        result: list[tuple[tuple[str, int], float, float]] = []
        for marker_id in app._viewer_ids:
            if marker_id in controlled:
                marker = app._server.get_marker(marker_id) if app._server is not None else None
            else:
                marker = app._psn_receiver.get_marker(marker_id) if app._psn_receiver is not None else None
            if marker is None:
                continue
            if marker_id not in controlled and app._psn_receiver is not None:
                if not app._psn_receiver.is_marker_online(marker_id):
                    continue
            pos = marker.pos
            result.append(
                (
                    ("marker", int(marker_id)),
                    float(pos[0]),
                    float(pos[1]),
                )
            )
        return result

    def _collect_detection_positions(self) -> list[tuple[tuple[str, int], float, float]]:
        """World-XY foot positions of every visible AI detection."""
        app = self._app
        detector = self._person_detector
        if detector is None:
            return []
        detections = detector.detections
        if not detections:
            return []
        receiver = app._video_receiver
        if receiver is None:
            return []
        w, h = receiver.resolution
        if w <= 0 or h <= 0:
            return []
        if app._camera is None:
            return []

        from openfollow.scene.solver import invert_overlay_distortion, unproject_to_plane

        cam_cfg = app._camera.to_config()
        # The lens lives on the config (the pinhole Camera doesn't carry it),
        # so read it straight from there.
        lens = effective_lens(app._config)
        params = self._zone_cam_buffer
        params[0] = cam_cfg.pos_x
        params[1] = cam_cfg.pos_y
        params[2] = cam_cfg.pos_z
        params[3] = cam_cfg.pitch
        params[4] = cam_cfg.yaw
        params[5] = cam_cfg.roll
        params[6] = cam_cfg.fov

        plane_z = app._config.grid.z_offset
        screen_pt = self._zone_screen_buffer
        result: list[tuple[tuple[str, int], float, float]] = []
        for det in detections:
            screen_pt[0, 0] = (det.x1 + det.x2) / 2.0 * w
            screen_pt[0, 1] = det.y2 * h  # foot position
            # The detection sits on the (lens-distorted) video, so undistort the
            # foot point back to the pinhole frame before unprojecting. Identity
            # when no lens distortion is configured.
            undistorted = invert_overlay_distortion(screen_pt, float(w), float(h), *lens)
            world = unproject_to_plane(params, undistorted, float(w), float(h), plane_z)
            if not np.all(np.isfinite(world[0])):
                continue
            # unproject_to_plane returns PSN-absolute world coords, matching
            # the zone vertex frame.
            wx = float(world[0, 0])
            wy = float(world[0, 1])
            # Detections without an assigned track_id use a negative index; that
            # works for a single-frame classification but prevents enter/exit
            # tracking across evaluations. Use -1 for all untracked boxes and
            # rely on the stable track_id otherwise.
            #
            # Consequence: simultaneous untracked boxes collapse to a single
            # ("detection", -1) entity in the engine's occupant set. Do not
            # "fix" this by generating synthetic per-box IDs – that would
            # make every frame look like a full enter/exit cycle.
            track_id = int(det.track_id) if det.track_id >= 0 else -1
            result.append((("detection", track_id), wx, wy))
        return result

    def _get_zone_states_snapshot(self) -> list[tuple[int, bool, int]]:
        """Return zone occupancy for web API – safe to call from web thread."""
        if self._zone_engine is None:
            return []
        return self._zone_engine.get_zone_states()

    # Diagnostics tab providers. Both run on the web thread; the engine's
    # underlying reads are GIL-atomic per ``ZoneEngine.get_zone_diagnostics``.
    def _get_zone_diagnostics_snapshot(
        self,
        index: int,
    ) -> dict[str, Any] | None:
        if self._zone_engine is None:
            return None
        return self._zone_engine.get_zone_diagnostics(index)

    def _zone_test_send(self, index: int, which: str) -> dict[str, Any]:
        """Force a one-shot OSC send for the zone at ``index`` on the
        ``which`` field (``"first"`` / ``"additional"`` / ``"partial"``
        / ``"final"``). Routed through the same ``OscService.send``
        path the engine uses so the operator hears in the test exactly
        what they'd hear in production. An empty / unconfigured field
        returns ``{"skipped": True}`` instead of an error – same
        lenient contract the engine applies on real transitions."""
        from openfollow.osc.parser import coerce_osc_args, tokenize_osc_message

        # Field-name lookup mirrors the route layer; keep in sync. The
        # route validates ``which`` first, but this guard makes the helper
        # safe to call directly from tests.
        field_map = {
            "first": "osc_address_first_entry",
            "additional": "osc_address_additional_entry",
            "partial": "osc_address_partial_exit",
            "final": "osc_address_final_exit",
        }
        field_name = field_map.get(which)
        if field_name is None:
            return {"error": f"unknown which: {which}"}
        cfg = self._app._config.trigger_zones
        if index < 0 or index >= len(cfg.zones):
            return {"error": "Zone index out of range"}
        zone = cfg.zones[index]
        raw = getattr(zone, field_name)
        if not raw:
            return {"skipped": True, "reason": "field is empty"}
        try:
            address, str_args = tokenize_osc_message(raw)
        except ValueError as exc:
            return {"error": f"unclosed quote in field: {exc}"}
        if not address:
            return {"skipped": True, "reason": "field has no address"}
        dest = self._app._config.osc_destinations.get(zone.destination_id)
        if dest is None:
            return {"skipped": True, "reason": "no destination selected"}
        egress = self._osc_egress.for_destination(dest)
        if egress is not None and egress.down:
            return {"skipped": True, "reason": egress.reason(self._iface_display_name(egress.iface))}
        typed_args = coerce_osc_args(str_args)
        sent = self._osc_service.send(
            address,
            args=typed_args,
            host=dest.host,
            port=dest.port,
            protocol=dest.protocol,
            framing=dest.framing,
            egress=egress,
        )
        if not sent:
            if egress is None:
                return {"error": "send failed"}
            return {"error": f"could not send on interface {self._iface_display_name(egress.iface)}"}
        return {
            "success": True,
            "address": address,
            "args": list(typed_args),
            "host": dest.host,
            "port": dest.port,
        }

    def _get_marker_positions_snapshot(self) -> list[tuple[int, float, float]]:
        """Return PSN-absolute marker positions for the zone editor."""
        try:
            positions = self._collect_marker_positions()
        except Exception:  # noqa: BLE001
            return []
        return [(marker_id, x, y) for (_kind, marker_id), x, y in positions]

    def _marker_position(self, marker_id: int) -> tuple[float, float, float] | None:
        """A marker's own X/Y/Z, without a zone's lift: a controlled one's, or an online remote one's."""
        app = self._app
        if marker_id in app._controlled_ids:
            marker = app._server.get_marker(marker_id) if app._server is not None else None
        elif app._psn_receiver is not None and app._psn_receiver.is_marker_online(marker_id):
            marker = app._psn_receiver.get_marker(marker_id)
        else:
            marker = None
        if marker is None:
            return None
        x, y, z = marker.pos
        return float(x), float(y), float(z)

    def _path_state(self) -> dict[str, Any]:
        recording, locks = self._app._paths.web_state()
        return {"recording": recording, "locks": locks}

    def _record_path(self, name: str | None) -> bool:
        from openfollow.configuration import ConfigFileUnreadableError, read_config_whole

        # The web UI may have created the path a moment ago; the file is ahead of the running config.
        try:
            on_disk = read_config_whole(self._app._config_path)
        except ConfigFileUnreadableError:
            on_disk = None
        return bool(self._app._paths.record(name, (on_disk or self._app._config).paths))

    def _stage_path_rename(self, old: str, new: str) -> None:
        self._app._paths.stage_rename(old, new)

    def _mouse3d_latest_button(self) -> int | None:
        """Watch briefly for a 3D Mouse button press, for the web bind helper.

        Polls on a short per-request budget so the web request thread returns
        promptly; the browser widget re-polls until the operator presses a
        button (or gives up), so a press landing after the click is still
        caught without any single request blocking for seconds.
        """
        im = self._app._input_manager
        if im is None:
            return None
        return im.mouse3d_manager.detect_pressed_button(timeout=_MOUSE3D_WEB_DETECT_BUDGET_S)

    def update_window_title(self, title: str) -> None:
        self._apply_window_title(title)

    def apply_window_size_change(self, width: int, height: int) -> None:
        """Resize the live GTK window to ``(width, height)`` pixels.

        Mirrors the ``max(1, int(...))`` clamp ``init_canvas`` applies
        at startup so a hand-edited zero/negative TOML value doesn't
        propagate into a Gdk geometry call. Caller is on the GTK main
        thread (hot-reload runs from the animation tick, which already
        asserts ``app._canvas is not None``).
        """
        canvas = self._app._canvas
        if canvas is None:  # pragma: no cover
            return
        canvas.apply_window_size(
            max(1, int(width)),
            max(1, int(height)),
        )

    def _canvas_resolution(self, hud_fps: float) -> dict[str, int] | None:
        """Return the live HUD canvas size, or ``None`` when nothing is drawing.

        Read from the window's allocation rather than ``window_width`` /
        ``window_height``: those are the *requested* size, and under Cage
        fullscreen the real canvas is the display's resolution instead. The
        HUD redraw rate gates it because the GTK window exists on a headless
        station too - with no compositor frame clock it never draws, and its
        allocation falls back to exactly that requested pair.
        """
        if hud_fps <= 0.0 or self._no_screen:
            return None
        getter = getattr(self._app._canvas, "get_canvas_size", None)
        if getter is None:
            return None
        try:
            width, height = getter()
        except Exception:
            # ``publish_runtime_stats`` runs on the frame loop *ahead* of the
            # liveness stamp, so a raising GTK read would stop
            # ``_last_frame_completed`` advancing and report a permanent stall
            # for a loop that is in fact running - while freezing every other
            # figure on the page with it. One unreadable row is the cheap loss.
            logger.debug("Canvas size unavailable for runtime stats", exc_info=True)
            return None
        if width <= 0 or height <= 0:
            return None
        return {"width": int(width), "height": int(height)}

    def _default_runtime_stats_snapshot(self) -> dict[str, Any]:
        cfg = self._app._config
        return {
            "timestamp": float(time.time()),
            "system": {
                "cpu_percent": 0.0,
                "ram_percent": 0.0,
                "temperature_c": None,
                "ip": "N/A",
                "hud_fps": 0.0,
                "output_resolution": None,
                "power": PowerState().to_dict(),
                "platform": platform_support.stats_entry(cfg),
                "kiosk_display": kiosk_display.stats_entry(),
            },
            "video": {
                "source_type": cfg.video_source_type,
                "source_label": "",
                "pipeline_state": "disconnected",
                "connected": False,
                "reconnect_attempt": 0,
                "error_message": "",
                "resolution": {"width": 0, "height": 0},
                "source_selection_active": False,
                "source_fps": 0.0,
                "source_format": "",
                "limits": limits_snapshot(None),
            },
            "controllers": {
                "connected_count": 0,
                "missing_count": 0,
                "mapped_count": 0,
                "items": [],
                "pin_capture": dict(_IDLE_PIN_CAPTURE),
                "marker_choices": [],
            },
            "mouse3d": idle_mouse3d_status(cfg.mouse3d.enabled).to_dict(),
            "keyboard": {"poller": None, "devices": None},
            "network": {"alerts": [], "senders": []},
            "playback": self._frame_metrics.snapshot(),
            "tracking": {
                "enabled": bool(self.detection_config().enabled),
                "available": False,
                "running": False,
                "model": cfg.detection.model,
                "interval_ms": int(cfg.detection.interval_ms),
                "inference_count": 0,
                "inference_hz": 0.0,
                "inference_avg_ms": 0.0,
                "inference_p95_ms": 0.0,
                "inference_max_ms": 0.0,
                "inference_last_ms": 0.0,
                "inference_errors": 0,
                "sample_timeouts": 0,
                "sample_failures": 0,
                "detections_last": 0,
                "detections_avg": 0.0,
                "tracked_people": 0,
                "pinned_track_id": None,
                "pin_status": None,
                "last_inference_age_ms": None,
                "missing_deps": [],
            },
            # Filled once the Operator Screen has drawn for a window (``HudMetrics``); None headless.
            "hud": None,
            "marker_conflicts": [],
            "psn_axes": {
                "code": self._app._config.psn_axis_map.code,
                "group": multicast_ipv4(self._app._config.psn_mcast_ip),
                "differing_peers": [],
            },
            "latency": None,
        }

    def _psn_axes_stats(self) -> dict[str, Any]:
        """This station's PSN axes, and every station whose PSN meets ours on other axes (one reads the other wrong)."""
        own = self._app._config.psn_axis_map.code
        own_group = multicast_ipv4(self._app._config.psn_mcast_ip)
        web = getattr(self._app, "_web_server", None)
        peers = web.get_peers() if web is not None else []
        differing = sorted(
            (
                peer
                for peer in peers
                if peer.psn_axes and peer.psn_axes != own and _psn_streams_meet(own_group, peer.psn_group)
            ),
            key=lambda peer: (peer.name.lower(), peer.ip),
        )
        return {
            "code": own,
            "group": own_group,
            "differing_peers": [
                {"name": peer.name, "ip": peer.ip, "code": peer.psn_axes, "group": peer.psn_group} for peer in differing
            ],
        }

    def _find_marker_controllers(
        self,
    ) -> tuple[tuple[ControlConflict, ...], dict[int, str], dict[int, ControlValues]]:
        """From the peers' catalog-sync beacons: the markers two or more stations control, this one
        included, and for each marker exactly one peer controls, that peer's address and control values."""
        sync = getattr(self._app, "_marker_catalog_sync", None)
        if sync is None:
            return (), {}, {}
        peers = sync.get_peer_selections()
        controlled = self._app._controlled_ids
        return (
            find_control_conflicts(controlled, peers),
            single_remote_controllers(controlled, peers),
            remote_control_values(controlled, peers),
        )

    def _detection_pin_status(self) -> float | None:
        """The PSN tracker status the detection pin last wrote, or None when it drives nothing.

        Replace mode keeps at most one pin state carrying a status, so this is
        the pin's own view of the one marker it drives, for /api/stats to set
        beside what the wire carries.
        """
        for state in self._app._detection_pin_states.values():
            if state.status is not None:
                return float(state.status)
        return None

    def _detection_missing_deps(self, now_monotonic: float) -> list[str]:
        """The packages detection misses, as last probed; an old answer has a thread probe again.

        The probe lists directories, one of them the folder the config is saved in, so it can wait for the
        card as long as a save does. It never runs on the frame loop.
        """
        probing = self._detection_deps_probe is not None and self._detection_deps_probe.is_alive()
        probed_at = self._detection_deps_probed_at
        if not probing and (probed_at is None or now_monotonic - probed_at >= _DETECTION_DEPS_TTL_S):
            self._detection_deps_probed_at = now_monotonic
            self._detection_deps_probe = threading.Thread(
                target=self._probe_detection_deps, daemon=True, name="DetectionDepsProbe"
            )
            self._detection_deps_probe.start()
        return list(self._detection_deps)

    def _probe_detection_deps(self) -> None:
        from openfollow.video.detection import check_detection_dependencies

        self._detection_deps = check_detection_dependencies(self._app._config.detection)

    def publish_runtime_stats(self, *, force: bool = False) -> None:
        """Publish a thread-safe runtime telemetry snapshot for the web UI."""
        now_monotonic = time.monotonic()
        if (
            not force
            and self._last_runtime_stats_publish > 0.0
            and now_monotonic - self._last_runtime_stats_publish < self._runtime_stats_interval
        ):
            return
        self._last_runtime_stats_publish = now_monotonic

        app = self._app
        cfg = app._config
        simple = is_simple_mode(cfg)
        system_stats = self._system_stats.stats if self._system_stats is not None else None

        cpu_percent = float(system_stats.cpu_percent) if system_stats is not None else 0.0
        ram_percent = float(system_stats.ram_percent) if system_stats is not None else 0.0
        temperature = (
            float(system_stats.temperature)
            if system_stats is not None and system_stats.temperature is not None
            else None
        )
        ip_address = system_stats.ip_address if system_stats is not None else "N/A"
        power = system_stats.power if system_stats is not None else PowerState()

        hud_fps = 0.0
        if self._overlay_renderer is not None:
            hud_fps = float(self._overlay_renderer.measured_fps())

        video_snapshot: dict[str, Any] = {
            "source_type": cfg.video_source_type,
            "source_label": "",
            "pipeline_state": "disconnected",
            "connected": False,
            "reconnect_attempt": 0,
            "error_message": "",
            "failure": VideoFailure.NONE.value,
            "failure_text": "",
            "failure_action": "",
            "phase": ConnectionPhase.STARTING.name.lower(),
            "resolution": {"width": 0, "height": 0},
            "source_selection_active": False,
            "source_fps": 0.0,
            "source_format": "",
            "limits": limits_snapshot(None),
        }
        receiver = getattr(app, "_video_receiver", None)
        if receiver is not None:
            # One consistent unit, per ``NdiStatusMarker.snapshot``: four
            # separate property reads can each land in a different generation,
            # and the Video panel reads ``connected`` and ``error_message``
            # together to decide whether to raise the failure banner.
            status = receiver.status_marker.snapshot()
            width, height = receiver.resolution
            # Only a classified failure gets a sentence. NONE's ("Video is
            # arriving.") would otherwise be published beside ``connected:
            # false`` during a connect attempt, and UNKNOWN's contradicts the
            # element wording next to it - the same rule every renderer applies.
            #
            # The name comes from the snapshot, not the live receiver: falling
            # back to the source picker clears the selection from the input's
            # config, so a live read loses which source failed and the sentence
            # degrades to "the video source". The snapshot kept the name it had
            # when it connected. Already credential-free; this route is exempt
            # from the web PIN.
            failure_text = (
                ""
                if status.failure in (VideoFailure.NONE, VideoFailure.UNKNOWN)
                else failure_sentence(
                    status.failure, where=status.source_name, kind=receiver.source_kind, simple=simple
                )
            )
            video_snapshot = {
                "source_type": cfg.video_source_type,
                "source_label": receiver.source_name,
                "pipeline_state": status.status.name.lower(),
                "connected": bool(status.is_connected),
                "reconnect_attempt": int(status.reconnect_attempt),
                "error_message": status.error_message,
                "failure": status.failure.value,
                "failure_text": failure_text,
                "failure_action": (
                    ""
                    if status.failure is VideoFailure.NONE
                    else failure_action(status.failure, kind=receiver.source_kind, simple=simple)
                ),
                # The phase the verdict was formed at, not the in-flight one:
                # the attempt is reset before each retry, so a live read
                # reports every failure as a cold start.
                "phase": status.phase.name.lower(),
                "resolution": {"width": int(width), "height": int(height)},
                "source_selection_active": bool(receiver.source_selection_active),
                "source_fps": float(getattr(receiver, "source_framerate", 0.0)),
                "source_format": str(getattr(receiver, "source_format", "") or ""),
                "limits": limits_snapshot(getattr(receiver, "source_limits", None), receiver.source_kind),
            }

        controller_items: list[dict[str, Any]] = []
        input_manager = getattr(app, "_input_manager", None)
        pin_capture = input_manager.pin_capture_status() if input_manager is not None else dict(_IDLE_PIN_CAPTURE)
        mouse3d_status = (
            input_manager.mouse3d_manager.status()
            if input_manager is not None
            else idle_mouse3d_status(cfg.mouse3d.enabled)
        )
        keyboard_status = (
            input_manager.keyboard_status() if input_manager is not None else {"poller": None, "devices": None}
        )
        if input_manager is not None:
            for item in input_manager.get_controller_info():
                since = item.get("seconds_since_input")
                controller_items.append(
                    {
                        "controller_index": int(item["controller_index"]),
                        "name": str(item["name"]),
                        "kind": str(item.get("kind", "")),
                        "state": str(item.get("state", "connected" if item["connected"] else "missing")),
                        "connected": bool(item["connected"]),
                        "marker_id": (int(item["marker_id"]) if item["marker_id"] is not None else None),
                        "parked": bool(item.get("parked", False)),
                        "effective_speed": float(item["effective_speed"]),
                        "backend": str(item["backend"]),
                        "port_label": str(item.get("port_label", "")),
                        "port_key": item.get("port_key"),
                        "pinned": bool(item.get("pinned", False)),
                        "all_markers": bool(item.get("all_markers", False)),
                        "slot_ref": str(item.get("slot_ref", "")),
                        "seconds_since_input": None if since is None else float(since),
                        "notes": [str(note) for note in item.get("notes") or ()],
                    }
                )

        playback_snapshot = self._frame_metrics.snapshot()
        self._control_conflicts, self._remote_controllers, self._remote_control_values = self._find_marker_controllers()
        psn_axes = self._psn_axes_stats()
        self._status_flags[PSN_AXES_FLAG] = psn_axes_row(psn_axes["differing_peers"])

        detection_snapshot: dict[str, Any] = {
            "enabled": bool(self.detection_config().enabled),
            "available": False,
            "running": False,
            "model": cfg.detection.model,
            "interval_ms": int(cfg.detection.interval_ms),
            "inference_count": 0,
            "inference_hz": 0.0,
            "inference_avg_ms": 0.0,
            "inference_p95_ms": 0.0,
            "inference_max_ms": 0.0,
            "inference_last_ms": 0.0,
            "inference_errors": 0,
            "sample_timeouts": 0,
            "sample_failures": 0,
            "detections_last": 0,
            "detections_avg": 0.0,
            "tracked_people": 0,
            "pinned_track_id": None,
            "last_inference_age_ms": None,
        }
        if self._person_detector is not None:
            detection_snapshot = dict(self._person_detector.performance_stats)
        detection_snapshot["pin_status"] = self._detection_pin_status()
        detection_snapshot["missing_deps"] = self._detection_missing_deps(now_monotonic)

        snapshot = {
            "timestamp": float(time.time()),
            "system": {
                "cpu_percent": cpu_percent,
                "ram_percent": ram_percent,
                "temperature_c": temperature,
                "ip": ip_address,
                "hud_fps": hud_fps,
                "output_resolution": self._canvas_resolution(hud_fps),
                "power": power.to_dict(),
                "platform": platform_support.stats_entry(cfg),
                "kiosk_display": kiosk_display.stats_entry(),
            },
            "video": video_snapshot,
            "controllers": {
                "connected_count": int(sum(1 for item in controller_items if item["connected"])),
                "missing_count": int(sum(1 for item in controller_items if item["state"] == "missing")),
                "mapped_count": int(
                    sum(1 for item in controller_items if item["connected"] and item["marker_id"] is not None)
                ),
                "items": controller_items,
                "pin_capture": pin_capture,
                # What a slot's marker picker offers: this station's controlled markers.
                "marker_choices": [int(mid) for mid in getattr(app, "_controlled_ids", ())],
            },
            "mouse3d": mouse3d_status.to_dict(),
            "keyboard": keyboard_status,
            "network": self._network_stats(),
            "playback": playback_snapshot,
            "tracking": detection_snapshot,
            "hud": self._hud_render.stats() if self._hud_render is not None else None,
            "marker_conflicts": [conflict.to_dict() for conflict in self._control_conflicts],
            "psn_axes": psn_axes,
            # The last successful camera latency run; a failed run never replaces it.
            "latency": self.latency_last_success(),
        }

        with self._runtime_stats_lock:
            self._runtime_stats_snapshot = snapshot

    def get_runtime_stats_snapshot(self) -> dict[str, Any]:
        """Return a defensive copy of the latest runtime telemetry snapshot.

        Frame-clock liveness is overlaid at *read* time: the snapshot itself is
        published from the frame loop, so a stalled loop freezes every other
        figure in it.
        """
        with self._runtime_stats_lock:
            snapshot = copy.deepcopy(self._runtime_stats_snapshot)
        playback = snapshot["playback"]
        last_frame = self._app._last_frame_completed
        playback["seconds_since_last_frame"] = (
            float(time.perf_counter() - last_frame) if last_frame is not None else None
        )
        playback["stalled"] = bool(self._app._frame_stalled)
        # Published so the UI compares against the same threshold the outputs
        # use, rather than a literal that drifts when the constant moves.
        playback["stale_after_s"] = float(MARKER_STALE_AFTER_S)
        snapshot["surface_lock"] = {"locked": is_surface_locked(self._app)}
        snapshot["clock"] = self.clock_sync.status()
        return snapshot

    def _safe_stop(self, name: str, fn: Callable[[], Any]) -> None:
        """Run one teardown step, logging and swallowing any exception.

        ``shutdown`` is a flat sequence of subsystem stops; without this a
        single raising ``stop()`` (GStreamer/GTK teardown can throw) would
        skip every later teardown – most importantly the final
        ``_osc_service.shutdown()`` drain and ``_midi.shutdown()`` port
        close – and, on the ``os.execv`` re-exec path, leak threads still
        holding sockets / multicast groups / rtmidi ports into the new
        process (``address already in use`` / doubly-opened ports).
        """
        try:
            fn()
        except Exception:
            logger.exception("Error stopping %s during shutdown", name)

    def _stop_osc_transmitter_manager(self) -> None:
        """Stop the transmitter's threads before draining the OSC service
        so they can finish a send rather than racing with socket close. On
        a join timeout (wedged in a slow TCP send) log and proceed – we're
        on the app-exit path, they are daemon threads, and any sockets they
        hold are reaped at process exit. Keep the reference on timeout so
        a still-alive thread stays observable.
        """
        if self._osc_transmitter_manager is None:  # pragma: no cover - caller guards
            return
        stopped = self._osc_transmitter_manager.stop()
        if stopped:
            self._osc_transmitter_manager = None
        else:
            logger.warning(
                "OSC transmitter did not stop in time; "
                "draining OSC service anyway – any in-flight sends "
                "may now race with socket close (sockets are reclaimed "
                "at process exit).",
            )

    def shutdown(self) -> None:
        if self._shutdown_in_progress:
            return
        self._shutdown_in_progress = True
        app = self._app
        # Before anything is stopped: the bundle carries the state the station ran with.
        stop_bundle: StopBundle | None = None
        try:
            stop_bundle = self._begin_stop_bundle()
        except Exception:
            logger.exception("Error starting the diagnostics bundle of this stop")
        # A detector still being built is dropped when it lands.
        self._detector_builds += 1
        # Each step is isolated (see ``_safe_stop``) so one failing
        # teardown can't strand the rest – the OSC-service drain and MIDI
        # close at the end must always run.
        if self._hud_render is not None:
            self._safe_stop("HUD render", self._hud_render.stop)
        recording = self._recording
        if recording is not None:
            # Ended with its reason before the receiver closes the file.
            self._safe_stop("recording", lambda: recording.stop(recording_store.END_APP_STOP))
            self._safe_stop("recording files", recording.wait_finished)
        online_sync = getattr(self, "_online_sync", None)
        if online_sync is not None:
            self._safe_stop("online sync", online_sync.stop)
        self._safe_stop("clock sync", self.clock_sync.stop)
        if self._person_detector is not None:
            self._safe_stop("person detector", self._person_detector.stop)
        if self._system_stats is not None:
            self._safe_stop("system stats", self._system_stats.stop)
        if app._input_manager is not None:
            self._safe_stop("input manager", app._input_manager.stop)
        # Stop catalog sync before the web server so the receive
        # thread doesn't keep buffering packets while the rest of
        # the app is tearing down.
        sync = getattr(app, "_marker_catalog_sync", None)
        if sync is not None:
            self._safe_stop("marker catalog sync", sync.stop)
        if app._web_server is not None:
            self._safe_stop("web server", app._web_server.stop)
        if app._video_receiver is not None:
            self._safe_stop("video receiver", app._video_receiver.stop)
        if app._otp_server is not None:
            self._safe_stop("OTP server", app._otp_server.stop)
        if app._rttrpm_server is not None:
            self._safe_stop("RTTrPM server", app._rttrpm_server.stop)
        if app._server is not None:
            self._safe_stop("PSN server", app._server.stop)
        if app._psn_receiver is not None:
            self._safe_stop("PSN receiver", app._psn_receiver.stop)
        if self._osc_transmitter_manager is not None:
            self._safe_stop("OSC transmitter scheduler", self._stop_osc_transmitter_manager)
        # Drain the shared OSC service before MIDI so final cleanup-time
        # sends from OSC-using subsystems (transmitter manager, zone
        # engine) still go out. MIDI is closed afterwards because nothing
        # feeds it on shutdown – the rtmidi listener threads only deliver
        # inbound events, so dropping them last loses no observer.
        self._safe_stop("OSC service", self._osc_service.shutdown)
        # Drop the MIDI → fader subscription before teardown. ``shutdown``
        # clears all subscribers anyway, but detaching explicitly keeps the
        # dispatcher's own state honest.
        self._safe_stop("MIDI fader dispatcher", self._midi_fader_dispatcher.detach)
        self._safe_stop("MIDI", self._midi.shutdown)
        self._safe_stop("settings writer", lambda: app._config_writer.stop(_SAVE_WAIT_S))
        if stop_bundle is not None:
            self._safe_stop("diagnostics bundle", stop_bundle.finish)
