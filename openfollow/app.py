# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""OpenFollowApp: top-level GTK application object.

Owns config load/hot-reload, the marker catalog, and all on-screen modal
state (settings menu, source/iface/URL pickers, Pi network editor). Wires
``AppRuntimeServices`` for subsystem startup and the per-frame loop, and
delegates input/mode handling to ``openfollow.runtime.app_modes`` and
orchestration to ``openfollow.runtime.app_orchestration``.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openfollow.config_restore import recover_interrupted_restore
from openfollow.configuration import (
    AppConfig,
    bootstrap_config_if_missing,
    config_write_lock,
    load_config,
    load_config_for_save,
    network_mode_unsaved,
    parked_within,
    restore_empty_config,
    save_config,
)
from openfollow.input.touch_remote import TouchRemote
from openfollow.logging_setup import ThrottledExceptionLogger
from openfollow.marker_catalog import (
    MarkerCatalog,
    derive_station_name,
    load_catalog,
    save_catalog,
)
from openfollow.palette import AUTO_PICK_ORDER as _PALETTE_AUTO_PICK_ORDER
from openfollow.paths.engine import PathEngine
from openfollow.restore_hold import HeldForRestartError, release_all
from openfollow.runtime.app_commands import (
    check_button_detection_request as runtime_check_button_detection_request,
)
from openfollow.runtime.app_commands import (
    check_camera_setup_requests as runtime_check_camera_setup_requests,
)
from openfollow.runtime.app_commands import (
    check_controller_slot_actions as runtime_check_controller_slot_actions,
)
from openfollow.runtime.app_commands import (
    check_latency_requests as runtime_check_latency_requests,
)
from openfollow.runtime.app_commands import (
    check_restart_request as runtime_check_restart_request,
)
from openfollow.runtime.app_commands import (
    check_update_request as runtime_check_update_request,
)
from openfollow.runtime.app_commands import (
    restart_app as runtime_restart_app,
)
from openfollow.runtime.app_modes import (
    adjust_move_speed as runtime_adjust_move_speed,
)
from openfollow.runtime.app_modes import (
    cancel_field_choice_picker as runtime_cancel_field_choice_picker,
)
from openfollow.runtime.app_modes import (
    cancel_url_editor as runtime_cancel_url_editor,
)
from openfollow.runtime.app_modes import (
    check_video_disconnect_banner as runtime_check_video_disconnect_banner,
)
from openfollow.runtime.app_modes import (
    confirm_field_choice_picker as runtime_confirm_field_choice_picker,
)
from openfollow.runtime.app_modes import (
    confirm_source_type_selection as runtime_confirm_source_type_selection,
)
from openfollow.runtime.app_modes import (
    confirm_url_editor as runtime_confirm_url_editor,
)
from openfollow.runtime.app_modes import (
    enter_browser as runtime_enter_browser,
)
from openfollow.runtime.app_modes import (
    enter_button_detection as runtime_enter_button_detection,
)
from openfollow.runtime.app_modes import (
    enter_field_choice_picker as runtime_enter_field_choice_picker,
)
from openfollow.runtime.app_modes import (
    enter_settings_menu as runtime_enter_settings_menu,
)
from openfollow.runtime.app_modes import (
    enter_source_selection as runtime_enter_source_selection,
)
from openfollow.runtime.app_modes import (
    enter_source_type_selection as runtime_enter_source_type_selection,
)
from openfollow.runtime.app_modes import (
    enter_url_editor as runtime_enter_url_editor,
)
from openfollow.runtime.app_modes import (
    exit_browser as runtime_exit_browser,
)
from openfollow.runtime.app_modes import (
    exit_button_detection as runtime_exit_button_detection,
)
from openfollow.runtime.app_modes import (
    exit_field_choice_picker as runtime_exit_field_choice_picker,
)
from openfollow.runtime.app_modes import (
    exit_settings_menu as runtime_exit_settings_menu,
)
from openfollow.runtime.app_modes import (
    exit_source_type_selection as runtime_exit_source_type_selection,
)
from openfollow.runtime.app_modes import (
    exit_url_editor as runtime_exit_url_editor,
)
from openfollow.runtime.app_modes import (
    get_default_marker_position as runtime_get_default_marker_position,
)
from openfollow.runtime.app_modes import (
    handle_key_press as runtime_handle_key_press,
)
from openfollow.runtime.app_modes import (
    normalize_key as runtime_normalize_key,
)
from openfollow.runtime.app_modes import (
    on_key_down as runtime_on_key_down,
)
from openfollow.runtime.app_modes import (
    on_key_up as runtime_on_key_up,
)
from openfollow.runtime.app_modes import (
    on_pointer_down as runtime_on_pointer_down,
)
from openfollow.runtime.app_modes import (
    on_pointer_move as runtime_on_pointer_move,
)
from openfollow.runtime.app_modes import (
    on_pointer_up as runtime_on_pointer_up,
)
from openfollow.runtime.app_modes import (
    on_resize as runtime_on_resize,
)
from openfollow.runtime.app_modes import (
    on_wheel as runtime_on_wheel,
)
from openfollow.runtime.app_modes import (
    process_browser_input as runtime_process_browser_input,
)
from openfollow.runtime.app_modes import (
    process_button_detection as runtime_process_button_detection,
)
from openfollow.runtime.app_modes import (
    process_field_choice_picker_input as runtime_process_field_choice_picker_input,
)
from openfollow.runtime.app_modes import (
    process_input as runtime_process_input,
)
from openfollow.runtime.app_modes import (
    process_settings_menu_input as runtime_process_settings_menu_input,
)
from openfollow.runtime.app_modes import (
    process_source_selection_input as runtime_process_source_selection_input,
)
from openfollow.runtime.app_modes import (
    process_source_type_selection_input as runtime_process_source_type_selection_input,
)
from openfollow.runtime.app_orchestration import (
    animate as runtime_animate,
)
from openfollow.runtime.app_orchestration import (
    check_config_reload as runtime_check_config_reload,
)
from openfollow.runtime.app_orchestration import (
    check_frame_loop_stall as runtime_check_frame_loop_stall,
)
from openfollow.runtime.app_orchestration import (
    check_marker_speeds_persist as runtime_check_marker_speeds_persist,
)
from openfollow.runtime.app_orchestration import (
    get_config_mtime as runtime_get_config_mtime,
)
from openfollow.runtime.app_orchestration import (
    housekeeping as runtime_housekeeping,
)
from openfollow.runtime.app_orchestration import (
    network_wait_tick as runtime_network_wait_tick,
)
from openfollow.runtime.app_orchestration import (
    publish_control_values as runtime_publish_control_values,
)
from openfollow.runtime.app_orchestration import (
    run_frame as runtime_run_frame,
)
from openfollow.runtime.app_orchestration import (
    run_native_loop as runtime_run_native_loop,
)
from openfollow.runtime.app_orchestration import (
    web_listener_tick as runtime_web_listener_tick,
)
from openfollow.runtime.config_writer import ConfigWriter
from openfollow.runtime.deb_update import (
    run_deb_update as runtime_run_deb_update,
)
from openfollow.runtime.deb_update import (
    run_local_update as runtime_run_local_update,
)
from openfollow.services import AppRuntimeServices, WebCommandQueue
from openfollow.surface_lock import SurfaceLock

if TYPE_CHECKING:
    from openfollow.diagnostics_archive import DiagnosticsArchive
    from openfollow.input import InputManager
    from openfollow.input.button_detection import ButtonDetectionWizard
    from openfollow.logging_setup import RingBufferLogHandler
    from openfollow.net_adapters import Adapter
    from openfollow.net_utils import SourceIpWait
    from openfollow.network.adapter import SavedInterface
    from openfollow.otp import OtpServer
    from openfollow.psn import Marker, PsnReceiver, PsnServer
    from openfollow.rttrpm import RttrpmServer
    from openfollow.runtime.marker_velocity import MarkerVelocityState
    from openfollow.runtime.removable_media import MediaWatch
    from openfollow.runtime.services_detection_pin import DetectionPinState
    from openfollow.scene.camera import Camera
    from openfollow.video.receiver import GstNativeSinkReceiver
    from openfollow.web import ConfigWebServer
    from openfollow.window import GtkNativeSinkWindow

logger = logging.getLogger(__name__)

# Outlasts the .deb's own network wait (20 s); elsewhere it only delays the outputs on a station with no network.
STARTUP_NETWORK_WAIT_S = 25.0
NETWORK_WAIT_FLAG = "network_wait"


def _held_until_restart(cfg: AppConfig) -> str:
    """What binds once at startup and so cannot follow an address that appears later."""
    from openfollow.net_utils import plane_source_iface

    held = []
    osc = cfg.osc
    if osc.enabled and osc.multicast_group and not plane_source_iface(osc.listen_iface, cfg.psn_source_iface):
        held.append(f"OSC input stays out of multicast group {osc.multicast_group}")
    return f" Until a restart, {' and '.join(held)}." if held else ""


class OpenFollowApp:
    """Main GUI application: video input + 3D marker overlay."""

    def __init__(
        self,
        config_path: str = "config.toml",
        *,
        log_ring: RingBufferLogHandler | None = None,
        crash_restarts: int = 0,
        diagnostics_archive: DiagnosticsArchive | None = None,
    ) -> None:
        self._config_path: str = os.path.abspath(config_path)
        self._log_ring = log_ring
        self._diagnostics_archive = diagnostics_archive
        # Crash-respawns already counted by the supervisor's circuit breaker
        # when it built this generation. Surfaced in the diagnostics bundle:
        # a station that has silently respawned several times reads exactly
        # like a healthy one in every other section.
        self._crash_restarts: int = crash_restarts
        # A respawn in this process is the restart a restore held its files for.
        release_all()
        # Before anything reads the config: a restore cut short is finished or undone as a whole.
        recover_interrupted_restore(Path(self._config_path))
        restore_empty_config(self._config_path)
        bootstrap_config_if_missing(self._config_path)
        self._config: AppConfig = load_config(self._config_path)
        self._bootstrap_station_identity()
        self._marker_catalog: MarkerCatalog = self._load_or_seed_marker_catalog()
        self._marker_catalog_sync: Any = None
        self._config_mtime: float = self._get_config_mtime()
        # Saves what the frame loop changes, so no save holds up the markers.
        self._config_writer: ConfigWriter = ConfigWriter()
        self._last_config_check: float = 0.0
        self._config_blank_warned_mtime: float | None = None
        self._config_error_warned_mtime: float | None = None
        self._web_commands: WebCommandQueue = WebCommandQueue()
        self._runtime_services: AppRuntimeServices = AppRuntimeServices(self)
        # Markers locked onto paths; rebuilt whenever the paths or the Paths feature change.
        self._paths: PathEngine = PathEngine()
        self._paths.reload(self._config.paths, enabled=self._config.ui.feature_on("paths"))
        # Browser sessions of the web touch remote and the markers they hold.
        self._touch_remote: TouchRemote = TouchRemote()
        # Survives a restart: a station locked backstage comes back locked.
        self._surface_lock: SurfaceLock = SurfaceLock(self._config.surface_locked)
        if self._surface_lock.locked:
            logger.info("Surface locked (restored at startup).")

        self._canvas: GtkNativeSinkWindow | None = None
        self._camera: Camera | None = None
        self._video_receiver: GstNativeSinkReceiver | None = None
        # A live video swap failed and is retried on the next config pass.
        self._video_swap_owed = False
        self._video_logged: bool = False
        self._video_aspect: tuple[int, int] | None = None
        self._server: PsnServer | None = None
        self._otp_server: OtpServer | None = None
        self._rttrpm_server: RttrpmServer | None = None
        self._controlled_ids: list[int] = []
        self._viewer_ids: list[int] = []
        self._selected_id: int | None = None
        # Controlled markers no relative input moves (``input/parking.py``).
        self._parked_ids: frozenset[int] = frozenset()
        # The selection moved off a marker that parked; a pin following the selection waits for the operator.
        self._pin_waits_for_selection = False
        # Assist-mode manual anchor markers, keyed by the pinned marker id.
        # These are operator-steered "ghosts" that are never registered with
        # ``_server`` (so never broadcast) – the detection pin reads them as the
        # clip anchor and writes the corrected position to the registered marker.
        self._assist_manual: dict[int, Marker] = {}
        # Per-marker detection-pin smoothing state, keyed by marker id. Assist
        # mode drives every controlled marker (one entry each); replace mode
        # drives the single resolved marker (one entry). Created lazily and
        # pruned when a marker leaves the driven set.
        self._detection_pin_states: dict[int, DetectionPinState] = {}
        # The pin mode those states were built under; a switch prunes them all.
        self._detection_pin_mode: str | None = None
        # Per-controlled-marker velocity estimate behind the PSN speed field.
        # Created lazily by the frame loop and pruned when a marker leaves the
        # controlled set.
        self._marker_velocity_states: dict[int, MarkerVelocityState] = {}
        self._psn_receiver: PsnReceiver | None = None
        self._web_server: ConfigWebServer | None = None
        self._input_manager: InputManager | None = None

        # ``time.perf_counter()`` of the previous animate call (monotonic, not
        # wall clock); drives the real-elapsed frame dt and the stall watchdog.
        self._last_animate_time: float | None = None
        self._frame_err_log = ThrottledExceptionLogger(logger, "Unhandled exception in frame clock")
        # Frame-clock liveness, maintained by the housekeeping watchdog and read
        # by ``/api/stats``. The frame loop can't report its own stall.
        # Stamped only by a frame that ran to completion, so a raising or hung
        # frame reads as stopped rather than healthy.
        self._last_frame_completed: float | None = None
        self._frame_stalled: bool = False
        self._frame_stall_since: float = 0.0

        self._source_type_selection_active: bool = False
        self._available_source_types: list[tuple[str, str]] = []
        self._selected_source_type_index: int = 0

        self._url_editor_active: bool = False
        self._url_editor_field_name: str = ""
        self._url_editor_field_label: str = ""
        self._url_editor_value: str = ""
        self._url_editor_banner: str = ""
        self._url_editor_source_type: str = ""

        self._field_choice_active: bool = False
        self._field_choice_field_name: str = ""
        self._field_choice_field_label: str = ""
        self._field_choice_options: list[tuple[str, str]] = []
        self._field_choice_items: list[str] = []
        self._field_choice_selected_index: int = 0
        self._field_choice_source_type: str = ""

        self._browser_active: bool = False
        self._browser_overlay: Any | None = None
        self._browser_hidden_sink: Any | None = None

        self._video_disconnect_deadline: float = float("inf")
        # Set by run() until the network-bound parts start.
        self._network_wait: SourceIpWait | None = None
        # The same wait, kept by the network start while the web UI's listen address is missing.
        self._web_listener_wait: SourceIpWait | None = None
        # A network video input that failed to start; run() raises it once the main loop ends.
        self._startup_failure: Exception | None = None
        self._video_disconnect_banner_shown: bool = False
        self._video_was_connected: bool = False
        # Settings menu is the one the startup disconnect check auto-opened.
        self._video_disconnect_menu_open: bool = False

        self._psn_source_resolved_ip: str = ""
        self._psn_source_status: str = ""
        self._psn_source_banner: str = ""

        self._settings_menu_active: bool = False
        self._settings_menu_index: int = 0
        self._settings_menu_banner: str = ""
        self._settings_menu_banner_action: str = ""
        # Newest pushed-settings warning pending when the Settings menu opened.
        self._settings_pushed_upto: int | None = None
        self._settings_key_pressed: bool = False
        # The station actions the menu lists, as found when it opened, and its Restart / Shut Down screen.
        self._settings_power_offered: frozenset[str] = frozenset()
        self._power_menu: bool = False
        self._power_menu_index: int = 0
        # True while a modal/overlay suspends direct marker control; drives the
        # one-shot keyboard clear when control RETURNS to the marker (the
        # modal->marker-control edge, see app_modes).
        self._marker_control_suspended: bool = False

        self._about_active: bool = False

        # Drive picker + diagnostics export screen (runtime/app_modes_media.py).
        self._media_picker_active: bool = False
        self._media_picker_title: str = ""
        self._media_picker_action: str = ""
        self._media_picker_selected: str = ""
        self._media_watch: MediaWatch | None = None
        self._media_export_active: bool = False
        self._media_export_seen: int = 0
        self._media_export_badge_at: float | None = None

        from openfollow.network.adapter import (
            Ipv4Config as _Ipv4Config,
        )
        from openfollow.network.adapter import (
            NetworkInterface as _NetworkInterface,
        )
        from openfollow.network.adapter import (
            NetworkState as _NetworkState,
        )

        self._pi_network_active: bool = False
        self._pi_network_index: int = 0
        self._pi_network_interfaces: list[_NetworkInterface] = []
        self._pi_network_active_iface: str = ""
        # Interface name -> "DHCP" / "Static", read on refresh because the
        # rows are rebuilt every frame and this costs an adapter call each.
        self._pi_network_methods: dict[str, str] = {}
        # Interface name -> which adapter it is, read with the methods.
        self._pi_network_adapters: dict[str, Adapter] = {}
        # Interfaces that are not present but have saved settings, read with the methods.
        self._pi_network_saved: tuple[SavedInterface, ...] = ()
        # Read only because NetworkManager is not installed, read with the methods.
        self._pi_network_nm_missing = False
        # Which interface's own screen is open; "" is the interface list.
        # Separate from ``_pi_network_active_iface``, which says whose state is
        # loaded from the adapter and has to stay set for the static editor.
        self._pi_network_open_iface: str = ""
        # Simple network mode: the picker open over the screen ("interface",
        # "method"), and the interface an Automatic station resolves to.
        self._pi_network_picker: str = ""
        self._pi_network_auto_iface: str = ""
        # The station interface the screen's values were read for; None when read in Advanced.
        self._pi_network_read_station: str | None = None
        # A re-read overran its budget and has not been answered yet.
        self._pi_network_reading: bool = False
        # The DNS servers as read, against which an edit is told apart.
        self._pi_network_read_dns: tuple[str, ...] = ()
        # Whether the operator edited a DNS server; untouched, a DHCP apply sends none.
        self._pi_network_dns_edited: bool = False
        # Interface-address enumeration for the screen's rows, held briefly so
        # the frame loop isn't walking every NIC on every tick.
        self._pi_network_addr_cache: dict[str, str] = {}
        self._pi_network_addr_ts: float = 0.0
        self._pi_network_state_cache: _NetworkState | None = None
        self._pi_network_pending_config: _Ipv4Config | None = None
        # True while the static-address fields are revealed on the screen.
        self._pi_network_static_edit: bool = False
        self._pi_network_field_edit_active: bool = False
        self._pi_network_field_name: str = ""
        self._pi_network_field_value: str = ""
        # The value is the editor's own starting digits, not the operator's.
        self._pi_network_field_seeded: bool = False
        # Cursor into the field editor's digit grid, for d-pad entry.
        self._pi_network_field_digit_index: int = 0
        self._pi_network_banner: str = ""
        self._pi_network_banner_level: str = ""
        self._pi_network_busy: bool = False
        self._pi_network_worker: threading.Thread | None = None
        # Generation counter to drop results from orphaned worker threads
        self._pi_network_worker_generation: int = 0
        # Hand-off slot for a finished network worker, drained on the main tick.
        self._pi_network_worker_lock = threading.Lock()
        self._pi_network_pending_result: tuple[Any, str, str, int, Any] | None = None

        self._show_hud_help: bool = False

        # Tap-streak acceleration per marker (avoids leaking multiplier between controllers).
        self._speed_key_streak: dict[int, int] = {}
        self._speed_key_last_t: dict[int, float] = {}
        self._speed_key_last_dir: dict[int, int] = {}

        # Debounced persistence of the runtime-authoritative per-marker move speeds.
        self._marker_speeds_dirty: bool = False
        self._marker_speeds_dirty_since: float = 0.0

        self._button_detection: ButtonDetectionWizard | None = None
        # ``seq`` of the HUD prompt an armed Pin here shows.
        self._slot_pin_prompt: int | None = None

        self._update_worker: threading.Thread | None = None

    def run(self) -> None:
        """Start the window and video, then the main loop; the network-bound parts start from it."""
        svc = self._runtime_services
        svc.init_canvas()
        svc.init_camera()
        svc.init_video()

        from openfollow.net_utils import SourceIpWait

        svc.init_automatic_interface()
        # Polled from the main loop, so the Operator Screen paints while the network comes up.
        cfg = self._config
        self._network_wait = SourceIpWait(
            iface=cfg.psn_source_iface,
            timeout_s=STARTUP_NETWORK_WAIT_S,
            web_bind=cfg.web_bind,
            web_bind_iface=cfg.web_bind_iface,
        )
        svc._status_flags[NETWORK_WAIT_FLAG] = ("info", "Waiting for network…")
        self._config_writer.start()
        self._run_native_loop()
        if self._startup_failure is not None:
            raise self._startup_failure

    def _poll_network_wait(self) -> bool:
        """Main loop, until the wait ends: True while waiting, then starts the network-bound parts."""
        wait = self._network_wait
        if wait is None:
            return False
        resolved_ip = wait.poll()
        if resolved_ip is None:
            return True
        self._network_wait = None
        self._web_listener_wait = wait
        self._runtime_services._status_flags[NETWORK_WAIT_FLAG] = None
        self._start_network_services(resolved_ip)
        return False

    def _poll_web_listener_wait(self) -> bool:
        """True while the web UI waits for its listen address; then starts it."""
        wait = self._web_listener_wait
        if wait is None:
            return False
        ready = wait.web_listener_ready()
        if not ready and not wait.expired:
            return True
        self._web_listener_wait = None
        if not ready:
            cfg = self._config
            if cfg.web_bind:
                logger.warning(
                    "Web UI address %s is not on this station after %.0f s.", cfg.web_bind, STARTUP_NETWORK_WAIT_S
                )
            else:
                logger.warning(
                    "Web UI interface %s has no settled address after %.0f s. Until a restart, the web UI keeps "
                    "the bind it starts with.",
                    cfg.web_bind_iface,
                    STARTUP_NETWORK_WAIT_S,
                )
        self._runtime_services.init_web_server()
        return False

    def _start_network_services(self, resolved_ip: str) -> None:
        """Start everything that binds an address, in order, on the main loop."""
        svc = self._runtime_services
        if not resolved_ip:
            logger.warning(
                "Starting without a network address after %.0f s. Outputs, peer discovery and catalog sync "
                "follow one once it appears.%s",
                STARTUP_NETWORK_WAIT_S,
                _held_until_restart(self._config),
            )
        else:
            logger.info("Network ready for startup – local IP %s", resolved_ip)

        # PSN is foundational: the group below registers markers on it. If PSN
        # failed (``_server`` None), skip them and surface a badge.
        server_dependent = {"markers", "OTP output", "RTTrPM output", "OSC transmitters"}
        try:
            svc.start_deferred_video()
        except Exception as exc:
            # Fatal, as for a local input in run(): the session ends and is started again.
            self._startup_failure = exc
            assert self._canvas is not None, "init_canvas runs before the network start"
            self._canvas.close()
            return

        for init_fn, name in (
            (self._poll_web_listener_wait, "web server"),
            (svc.init_psn, "PSN output"),
            (svc.init_markers, "markers"),
            (svc.init_otp, "OTP output"),
            (svc.init_rttrpm, "RTTrPM output"),
            (svc.init_osc_transmitters, "OSC transmitters"),
            (svc.init_psn_receiver, "PSN receiver"),
            (svc.init_zone_engine, "zone engine"),
            (svc.init_input_manager, "input manager"),
            (svc.init_midi, "MIDI subsystem"),
            (svc.init_virtual_faders, "virtual fader bus"),
            (self._init_marker_catalog_sync, "marker catalog sync"),
            (self._sync_system_hostname, "hostname sync"),
            (self._reconcile_station_fqdn, "station FQDN reconcile"),
            (svc.init_clock_sync, "clock sync"),
            (svc.init_online_sync, "online sync"),
            (svc.init_station_power, "station power"),
        ):
            if name in server_dependent and self._server is None:
                logger.error("Skipping %s – PSN output unavailable.", name)
                svc._status_flags["psn_init_failed"] = (
                    "error",
                    "PSN output unavailable – outputs disabled",
                )
                continue
            try:
                init_fn()
            except Exception:
                logger.exception("Failed to initialize %s – continuing without it.", name)

        # Arm the disconnect prompt (a receiver that never connects) before the advisory, which can raise.
        import time as _time

        from openfollow.runtime import app_modes as _modes

        self._video_disconnect_deadline = _time.monotonic() + _modes.VIDEO_DISCONNECT_BANNER_DELAY

        # Re-resolve with fallback to decide whether to prompt.
        pinned_iface = self._config.psn_source_iface
        if pinned_iface:
            banner = self._refresh_psn_source_advisory()
            if banner:
                from openfollow.net_utils import list_iface_ipv4, offered_loopback

                # Loopback is a deliberate choice, never one of the station's network candidates.
                candidates = [(name, ip) for name, ip in list_iface_ipv4() if not offered_loopback(name)]
                resolved = self._psn_source_resolved_ip
                logger.warning(
                    "Pinned PSN source iface=%r unavailable – %s",
                    pinned_iface,
                    f"auto-detected {resolved}" if resolved else "no usable IP",
                )
                # Prompt only when ambiguous (≥2 candidates); single-NIC has one answer.
                if len(candidates) >= 2 and not self._surface_lock.locked:
                    self._enter_settings_menu(banner=banner)

    def _refresh_psn_source_advisory(self) -> str:
        """Recompute PSN-source advisory from active iface pin (single source of truth)."""
        from openfollow.net_utils import resolve_source_ip

        pinned_iface = self._config.psn_source_iface
        if not pinned_iface:
            # Auto-detect: nothing pinned, nothing to surface.
            self._psn_source_resolved_ip = ""
            self._psn_source_status = ""
            self._psn_source_banner = ""
            return ""
        resolved, status = resolve_source_ip(pinned_iface)
        self._psn_source_resolved_ip = resolved
        self._psn_source_status = status
        if status == "iface":
            # Pin honoured; clear any stale advisory.
            self._psn_source_banner = ""
            return ""
        banner = f"Pinned network interface '{pinned_iface}' is not available. "
        if resolved:
            banner += f"Using auto-detected {resolved}."
        else:
            banner += "No usable interface."
        self._psn_source_banner = banner
        return banner

    def _run_native_loop(self) -> None:
        runtime_run_native_loop(self)

    def _run_frame(self) -> bool:
        return runtime_run_frame(self)

    def _animate(self) -> None:
        runtime_animate(self)

    def _poll_recording(self) -> None:
        self._runtime_services.poll_recording()

    def _observe_network_planes(self) -> None:
        """Keep each network plane on its configured interface (polled)."""
        self._runtime_services.observe_network_planes()

    def _run_housekeeping(self) -> bool:
        return runtime_housekeeping(self)

    def _run_network_wait(self) -> bool:
        return runtime_network_wait_tick(self)

    def _run_web_listener_wait(self) -> bool:
        return runtime_web_listener_tick(self)

    def _check_restart_request(self) -> None:
        runtime_check_restart_request(self)

    def _check_marker_speeds_persist(self) -> None:
        runtime_check_marker_speeds_persist(self)

    def _publish_control_values(self) -> None:
        runtime_publish_control_values(self)

    def _check_frame_loop_stall(self) -> None:
        runtime_check_frame_loop_stall(self)

    def _check_pi_network_worker(self) -> None:
        from openfollow.runtime.app_modes_network import drain_pi_network_worker

        drain_pi_network_worker(self)

    def _check_diagnostics_export(self) -> None:
        from openfollow.runtime.app_modes_media import check_diagnostics_export

        check_diagnostics_export(self)

    def _check_pushed_settings(self) -> None:
        from openfollow.runtime.pushed_settings_hud import check_pushed_settings

        check_pushed_settings(self)

    def _check_update_request(self) -> None:
        runtime_check_update_request(self)

    def _check_button_detection_request(self) -> None:
        runtime_check_button_detection_request(self)

    def _check_controller_slot_actions(self) -> None:
        runtime_check_controller_slot_actions(self)

    def _check_camera_setup_requests(self) -> None:
        runtime_check_camera_setup_requests(self)

    def _check_latency_requests(self) -> None:
        runtime_check_latency_requests(self)

    def _run_deb_update(self, request: dict[str, str]) -> None:
        runtime_run_deb_update(self, request)

    def _run_local_update(self, request: dict[str, str]) -> None:
        runtime_run_local_update(self, request)

    def _process_input(self, dt: float) -> None:
        runtime_process_input(self, dt)

    def _process_source_selection_input(self) -> None:
        runtime_process_source_selection_input(self)

    def _process_browser_input(self) -> None:
        runtime_process_browser_input(self)

    @staticmethod
    def _normalize_key(key: str) -> str:
        return runtime_normalize_key(key)

    def adjust_move_speed(
        self,
        direction: int,
        marker_id: int | None = None,
    ) -> None:
        runtime_adjust_move_speed(self, direction, marker_id=marker_id)

    def get_marker_move_speed(self, marker_id: int | None) -> float:
        """Resolve the per-marker move speed.

        Falls back to the global ``MarkerConfig.move_speed`` default when the
        marker has no override (or no marker_id is given). Reads always go
        through this accessor so per-marker storage stays a single source of
        truth across the keyboard, gamepad, and HUD paths. Never above
        ``MarkerConfig.max_speed``, so lowering that applies at once; the
        stored value stays and returns when the maximum is raised again.
        """
        marker_cfg = self._config.marker
        speed = marker_cfg.move_speed
        if marker_id is not None:
            speed = self._config.marker_move_speeds.get(marker_id, speed)
        return min(speed, marker_cfg.max_speed)

    def _clear_operator_messages(self) -> None:
        """Clear all operator-message cards. Idempotent."""
        self._runtime_services._operator_message_store.clear_all()

    def _handle_key_press(self, key: str) -> None:
        runtime_handle_key_press(self, key)

    def _on_key_down(self, event: dict[str, Any]) -> None:
        runtime_on_key_down(self, event)

    def _on_key_up(self, event: dict[str, Any]) -> None:
        runtime_on_key_up(self, event)

    def _on_wheel(self, event: dict[str, Any]) -> None:
        runtime_on_wheel(self, event)

    def _on_pointer_down(self, event: dict[str, Any]) -> None:
        runtime_on_pointer_down(self, event)

    def _on_pointer_move(self, event: dict[str, Any]) -> None:
        runtime_on_pointer_move(self, event)

    def _on_pointer_up(self, event: dict[str, Any]) -> None:
        runtime_on_pointer_up(self, event)

    def _on_resize(self, event: dict[str, Any]) -> None:
        runtime_on_resize(self, event)

    def _on_close(self, _event: dict[str, Any]) -> None:
        self._runtime_services.shutdown()

    def _on_blur(self, _event: dict[str, Any]) -> None:
        # Window lost keyboard focus – clear held keys so a key whose release
        # can't be delivered to an unfocused window doesn't keep driving the
        # marker. No-op if input isn't initialised yet.
        if self._input_manager is not None:
            self._input_manager.keyboard_handler.clear()

    def _restart_app(self) -> None:
        runtime_restart_app(self)

    def _enter_source_selection(self) -> None:
        runtime_enter_source_selection(self)

    def _enter_button_detection(self) -> None:
        runtime_enter_button_detection(self)

    def _process_button_detection(self) -> None:
        runtime_process_button_detection(self)

    def _exit_button_detection(self) -> None:
        runtime_exit_button_detection(self)

    def _enter_source_type_selection(self) -> None:
        runtime_enter_source_type_selection(self)

    def _exit_source_type_selection(self) -> None:
        runtime_exit_source_type_selection(self)

    def _process_source_type_selection_input(self) -> None:
        runtime_process_source_type_selection_input(self)

    def _confirm_source_type_selection(self) -> None:
        runtime_confirm_source_type_selection(self)

    def _check_video_disconnect_banner(self) -> None:
        runtime_check_video_disconnect_banner(self)

    def _enter_browser(self) -> None:
        runtime_enter_browser(self)

    def _exit_browser(self) -> None:
        runtime_exit_browser(self)

    def _enter_url_editor(
        self,
        *,
        banner: str = "",
        source_type: str = "",
    ) -> None:
        runtime_enter_url_editor(self, banner=banner, source_type=source_type)

    def _exit_url_editor(self) -> None:
        runtime_exit_url_editor(self)

    def _cancel_url_editor(self) -> None:
        runtime_cancel_url_editor(self)

    def _confirm_url_editor(self) -> None:
        runtime_confirm_url_editor(self)

    def _enter_field_choice_picker(self, *, source_type: str = "") -> None:
        runtime_enter_field_choice_picker(self, source_type=source_type)

    def _exit_field_choice_picker(self) -> None:
        runtime_exit_field_choice_picker(self)

    def _cancel_field_choice_picker(self) -> None:
        runtime_cancel_field_choice_picker(self)

    def _confirm_field_choice_picker(self) -> None:
        runtime_confirm_field_choice_picker(self)

    def _process_field_choice_picker_input(self) -> None:
        runtime_process_field_choice_picker_input(self)

    def _enter_settings_menu(self, *, banner: str = "", action: str = "") -> None:
        runtime_enter_settings_menu(self, banner=banner, action=action)

    def _exit_settings_menu(self) -> None:
        runtime_exit_settings_menu(self)

    def _process_settings_menu_input(self) -> None:
        runtime_process_settings_menu_input(self)

    def _get_default_marker_position(self) -> tuple[float, float, float]:
        return runtime_get_default_marker_position(self)

    def _get_config_mtime(self) -> float:
        return runtime_get_config_mtime(self)

    def _check_config_reload(self) -> None:
        runtime_check_config_reload(self)

    def _bootstrap_station_identity(self) -> None:
        """Seed ``station_id`` (UUID) and a derived ``psn_system_name``, and save the starting network mode.

        Runs once per install: only when the operator hasn't already
        configured a station name (``"OpenFollow"`` is the historical
        default the loader exposes when the field is blank or
        unrecognised – anything else is operator intent and we leave
        it alone).
        """
        dirty = False
        if not self._config.station_id:
            self._config.station_id = uuid.uuid4().hex
            dirty = True
        if self._config.psn_system_name in ("", "OpenFollow"):
            self._config.psn_system_name = derive_station_name(self._config.station_id)
            dirty = True
        # The starting network mode is decided once, then kept.
        if network_mode_unsaved(self._config_path):
            dirty = True
        if dirty:
            try:
                save_config(self._config, self._config_path)
            except OSError:
                logger.exception(
                    "Failed to persist seeded station identity to %s",
                    self._config_path,
                )

    def _marker_catalog_path(self) -> str:
        """Resolve the catalog path relative to ``config.toml``'s dir."""
        raw = self._config.markers_catalog_path or "markers.toml"
        p = Path(raw)
        if p.is_absolute():
            return str(p)
        return str(Path(self._config_path).parent / p)

    def _apply_catalog_names(self, marker_ids: list[int]) -> None:
        """Rename controlled markers in the running outputs from the catalog, as a restart would name them.

        OTP and RTTrPM share PsnServer's Marker objects, so one rename reaches all three.
        """
        server = self._server
        if server is None:
            return
        # The server holds only controlled markers, including one still being added; a tombstone is left to the prune.
        server.rename_markers([i for i in marker_ids if self._marker_catalog.get(i) is not None])

    def _prune_selection_ids(self, ids: list[int]) -> None:
        """Drop ids from persisted selection (on-disk config for race-free hot-reload)."""
        drop = set(ids)
        with config_write_lock:
            try:
                cfg = load_config_for_save(self._config_path)
                new_controlled = [t for t in cfg.controlled_marker_ids if t not in drop]
                new_viewer = [t for t in cfg.viewer_marker_ids if t not in drop]
                if new_controlled == cfg.controlled_marker_ids and new_viewer == cfg.viewer_marker_ids:
                    return  # none of the deleted ids were in our selection
                cfg.controlled_marker_ids = new_controlled
                cfg.viewer_marker_ids = new_viewer
                cfg.parked_marker_ids = parked_within(new_controlled, cfg.parked_marker_ids)
                save_config(cfg, self._config_path)
            except HeldForRestartError:
                logger.info(
                    "Selection after a peer deleted markers %s not saved: OpenFollow is restarting after a restore.",
                    sorted(drop),
                )
            except OSError:
                logger.exception(
                    "Failed to persist selection after a peer deleted markers %s",
                    sorted(drop),
                )

    def _sync_system_hostname(self) -> None:
        """Self-name the device after its station identity so it advertises a
        memorable ``<slug>.local`` over mDNS (avahi), off-thread."""
        self._runtime_services.sync_system_hostname(self._config.psn_system_name)

    def _reconcile_station_fqdn(self) -> None:
        """Bring the DHCP side in line with the configured FQDN, off-thread, reconnecting nothing."""
        self._runtime_services.reconcile_station_fqdn(self._config.station_fqdn)

    def _init_marker_catalog_sync(self) -> None:
        """Start the multicast catalog sync (mirrors the discovery beacon)."""
        from openfollow.marker_catalog.sync import MarkerCatalogSync

        def _on_change(changed_ids: list[int]) -> None:
            # Background sync receiver: save, prune deletions, then rename the running outputs.
            catalog = self._marker_catalog
            # get() hides tombstones; None with a stored entry means a peer deleted it.
            tombstoned = [i for i in changed_ids if catalog.get(i) is None and catalog.get_any(i) is not None]
            # Persist remote changes.
            try:
                save_catalog(self._marker_catalog, self._marker_catalog_path())
            except HeldForRestartError:
                logger.info("Catalog changes from a peer not saved: OpenFollow is restarting after a restore.")
            except OSError:
                logger.exception(
                    "Failed to persist catalog updates from peer",
                )
            if tombstoned:
                self._prune_selection_ids(tombstoned)
            try:
                self._apply_catalog_names(changed_ids)
            except Exception:
                logger.exception("Catalog changes from a peer saved, but the running outputs did not take the names")

        def _selection_provider() -> tuple[list[int], list[int]]:
            return (
                list(self._controlled_ids),
                list(self._viewer_ids),
            )

        # Sync follows the station interface, and stops with it: an empty
        # iface_ip joins the multicast group on whatever the OS picks, so a
        # station whose interface was down would trade marker names with peers
        # over a network nobody chose. A dark interface yields None, which the
        # sync holds as "stay silent" - constructed either way, because the
        # observer's recovery path can only repoint a sync that exists.
        iface_ip = self._runtime_services.station_source_ip_or_none()
        sync = MarkerCatalogSync(
            self._marker_catalog,
            self._config.station_id,
            station_name_provider=lambda: self._config.psn_system_name,
            selection_provider=_selection_provider,
            on_change=_on_change,
            iface_ip=iface_ip,
            iface=self._config.psn_source_iface,
        )
        # Track before start so a mid-``start`` thread-launch failure still
        # leaves the partially-started sync visible to shutdown().
        self._marker_catalog_sync = sync
        sync.start()

    def _load_or_seed_marker_catalog(self) -> MarkerCatalog:
        """Load catalog from disk; seed from selection on first run. Tombstone deleted markers."""
        path = self._marker_catalog_path()
        catalog = load_catalog(path)
        seeded = False
        controlled = list(self._config.controlled_marker_ids)
        viewer = list(self._config.viewer_marker_ids)
        for marker_id in controlled + viewer:
            if marker_id < 1:
                continue
            # Use get_any to skip tombstoned entries
            if catalog.get_any(marker_id) is not None:
                continue
            catalog.seed(
                marker_id,
                f"Marker {marker_id}",
                _PALETTE_AUTO_PICK_ORDER[marker_id % len(_PALETTE_AUTO_PICK_ORDER)],
            )
            seeded = True
        if seeded:
            try:
                save_catalog(catalog, path)
            except OSError:
                logger.exception("Failed to persist seeded catalog to %s", path)

        # Prune selection for deleted markers (persisted to avoid re-seeding).
        def _is_tombstoned(marker_id: int) -> bool:
            return catalog.get_any(marker_id) is not None and catalog.get(marker_id) is None

        new_controlled = [t for t in controlled if not _is_tombstoned(t)]
        new_viewer = [t for t in viewer if not _is_tombstoned(t)]
        if new_controlled != controlled or new_viewer != viewer:
            self._config.controlled_marker_ids = new_controlled
            self._config.viewer_marker_ids = new_viewer
            self._config.parked_marker_ids = parked_within(new_controlled, self._config.parked_marker_ids)
            try:
                save_config(self._config, self._config_path)
            except OSError:
                logger.exception(
                    "Failed to persist selection after pruning deleted markers from %s",
                    self._config_path,
                )
        return catalog
