# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Main GTK loop, the display-independent frame clock, housekeeping timer, and
config-file hot-reload polling for ``OpenFollowApp``."""

from __future__ import annotations

import logging
import os
import time
from typing import TYPE_CHECKING

from openfollow.configuration import (
    ConfigFileEmptyError,
    apply_runtime_config_changes,
    load_config,
    save_config_fields,
)
from openfollow.psn.marker import MARKER_STALE_AFTER_S
from openfollow.restore_hold import HeldForRestartError
from openfollow.runtime.app_modes import _exclusive_mode_active
from openfollow.runtime.app_surface_lock import apply_surface_lock_request
from openfollow.runtime.services_marker_visuals import control_values
from openfollow.surface_lock import is_surface_locked

if TYPE_CHECKING:
    from openfollow.app import OpenFollowApp

logger = logging.getLogger(__name__)

# Web-driven housekeeping (update, config reload, restart, button-detection) polls
# at 10 Hz on its own GLib timeout.
_HOUSEKEEPING_INTERVAL_MS = 100

# The startup network wait: often enough that the first address starts the network-bound parts at once.
_NETWORK_WAIT_POLL_MS = 250

# A GLib timeout, deliberately not the display's ``add_tick_callback``: that
# tick never fires with no display attached, and the outputs do not stop with it.
_FRAME_INTERVAL_MS = 16

# A timeout's cadence drifts with main-loop load, so velocity integrates against
# real elapsed time rather than a fixed 1/60.
_DEFAULT_FRAME_DT = 1.0 / 60.0  # first-frame fallback before a real delta exists
_MAX_FRAME_DT = 0.1  # clamp the step after a stall so a marker can't teleport

# Derived, not a second constant: the operator-facing indicator and what the
# outputs put on the wire must agree on when a position stops counting.
_FRAME_STALL_AFTER_S = MARKER_STALE_AFTER_S

# Quiet window after the last per-marker speed edit before it's flushed to disk,
# so a tap-streak / held bumper coalesces into a single write.
_SPEED_PERSIST_SETTLE_S = 2.5


def run_native_loop(app: OpenFollowApp) -> None:
    """Event loop for native_sink mode – GTK main loop, no RenderCanvas."""
    import signal as _signal

    from gi.repository import GLib, Gtk

    # Handle SIGTERM as well as SIGINT: in the kiosk deploy the app runs under
    # systemd (Type=simple, default KillSignal=SIGTERM), so `systemctl
    # stop`/`restart` sends SIGTERM. Without this, the interpreter's default
    # disposition kills the process immediately, Gtk.main() never returns, and
    # the ordered graceful teardown in the finally below is skipped on every
    # stop/restart. SIGINT only ever fires on a dev terminal Ctrl-C.
    #
    # At GDK's own priority: an iteration that dispatches anything above it leaves GDK's
    # read of the Wayland socket begun, and the sync at the end of Gtk.main() then waits
    # for that read for ever.
    def quit_once() -> bool:
        if Gtk.main_level():
            Gtk.main_quit()
        # Kept: without the source a second SIGTERM would kill the process in the middle of the teardown.
        return bool(GLib.SOURCE_CONTINUE)

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, _signal.SIGINT, Gtk.main_quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, _signal.SIGTERM, quit_once)

    assert app._canvas is not None
    # start_hud_tick / timeout_add are inside the try so a failure there still
    # runs shutdown() – the window and video were already started by app.run().
    try:
        app._canvas.start_hud_tick()
        GLib.timeout_add(_FRAME_INTERVAL_MS, app._run_frame)
        GLib.timeout_add(_NETWORK_WAIT_POLL_MS, app._run_network_wait)
        Gtk.main()
    except Exception:
        app._runtime_services.stop_kind = ""
        raise
    finally:
        app._runtime_services.shutdown()


def network_wait_tick(app: OpenFollowApp) -> bool:
    """Startup timeout: poll the network wait; once it ends, the network-bound parts and housekeeping start."""
    from gi.repository import GLib

    canvas = app._canvas
    if canvas is None or canvas.is_closing:
        return False  # closing: start nothing that shutdown() has no chance to stop
    try:
        if app._poll_network_wait():
            return True
    except Exception:
        logger.exception("Startup network wait raised; continuing.")
        if app._network_wait is not None:
            return True
    if canvas.is_closing:
        return False  # the start failed and ended the session
    # Housekeeping drives the web commands, the network observer and config reload, which the start just built.
    GLib.timeout_add(_HOUSEKEEPING_INTERVAL_MS, app._run_housekeeping)
    if app._web_listener_wait is not None:
        GLib.timeout_add(_NETWORK_WAIT_POLL_MS, app._run_web_listener_wait)
    return False


def web_listener_tick(app: OpenFollowApp) -> bool:
    """Startup timeout: once the web UI's listen address exists, or at the deadline, start the web UI."""
    canvas = app._canvas
    if canvas is None or canvas.is_closing:
        return False
    try:
        return app._poll_web_listener_wait()
    except Exception:
        logger.exception("Starting the web UI raised; continuing without it.")
        return False


def run_frame(app: OpenFollowApp) -> bool:
    """Frame-clock timeout callback. Returns True so the timeout re-arms.

    Guarded because PyGObject does not reliably keep a source whose callback
    raised: an unguarded exception would kill the frame loop and freeze marker
    state exactly as a missing display tick does.
    """
    canvas = app._canvas
    if canvas is None or canvas.is_closing:
        return False  # tearing down; drop the source rather than run against it
    try:
        app._animate()
    except Exception:
        app._frame_err_log.log()
    return True


def housekeeping(app: OpenFollowApp) -> bool:
    """Slow polled checks on their own 10 Hz timeout.

    Returns True so the timeout re-arms. Kept off the frame clock so web-driven
    update, config hot-reload, restart, and button-detection handling run at
    their own cadence rather than 60 times a second.
    """
    canvas = app._canvas
    if canvas is None or canvas.is_closing:
        return False  # an app ended by a crash restart must not run on in the next one's main loop
    # Guard EACH check independently so one persistently-raising handler can't
    # tear down the GLib source (PyGObject does not reliably keep a source whose
    # callback raised) AND can't starve the checks after it – a broken restart
    # check must not block Pi-network draining / button-detection forever.
    for check in (
        app._check_config_reload,
        app._check_update_request,
        app._check_restart_request,
        app._check_pi_network_worker,
        app._check_diagnostics_export,
        app._check_pushed_settings,
        app._check_button_detection_request,
        app._check_controller_slot_actions,
        app._check_camera_setup_requests,
        app._check_latency_requests,
        app._check_marker_speeds_persist,
        app._publish_control_values,
        app._check_frame_loop_stall,
        app._observe_network_planes,
        app._poll_recording,
    ):
        try:
            check()
        except Exception:
            logger.exception("Housekeeping check %s raised; continuing.", getattr(check, "__name__", check))
    return True


def check_frame_loop_stall(app: OpenFollowApp) -> None:
    """Watch the frame clock from the housekeeping timer and log both edges.

    Polled here because a stalled loop cannot report itself: ``publish_runtime_stats``
    runs inside ``animate`` and freezes with it.

    Reads the *completion* stamp, so a frame that raises or hangs part-way counts
    as a stall - it stops writing markers either way, which is what the outputs
    react to. Edge-triggered: one line per episode, never one per poll.
    """
    last = app._last_frame_completed
    if last is None:
        return  # first frame hasn't landed yet; nothing to compare against
    now = time.perf_counter()
    stalled = (now - last) >= _FRAME_STALL_AFTER_S
    if stalled == app._frame_stalled:
        return
    app._frame_stalled = stalled
    if stalled:
        # The outage began at the last completed frame, not at detection.
        app._frame_stall_since = last
        logger.warning(
            "Frame clock stalled %.1fs ago. Marker positions, input, and detection are frozen; "
            "PSN is publishing trackers as invalid, OTP timestamps have stopped ageing, and "
            "RTTrPM trackables and OSC marker rows are being withheld.",
            now - last,
        )
        return
    logger.info("Frame clock resumed after %.1fs.", now - app._frame_stall_since)


def animate(app: OpenFollowApp) -> None:
    frame_start = time.perf_counter()
    # Integrate against real elapsed time since the previous frame. Clamp the
    # step so a stall (blocked main loop, dropped frames) can't teleport the
    # marker on the catch-up frame. The broadcast velocity gets the unclamped
    # ``elapsed`` instead: it divides a displacement the absolute writers (OSC,
    # mouse, detection pin) already placed in real time, so the clamp would put
    # an inflated rate on the wire.
    last = app._last_animate_time
    elapsed = (frame_start - last) if last is not None else _DEFAULT_FRAME_DT
    dt = min(elapsed, _MAX_FRAME_DT)
    app._last_animate_time = frame_start

    # Before the keyboard poll, so a lock gates this frame's keys.
    apply_surface_lock_request(app)
    if app._input_manager is not None:
        app._input_manager.keyboard_handler.poll_discrete_keys()
        key_presses = app._input_manager.keyboard_handler.consume_key_presses()
    else:
        key_presses = []

    for key in key_presses:
        if is_surface_locked(app):
            break  # the press that locked was the last one acted on
        app._handle_key_press(key)

    # Update / config-reload / restart / button-detection run on the
    # housekeeping timeout (see ``housekeeping``) so they keep their own cadence
    # rather than the frame rate.
    app._check_video_disconnect_banner()
    if app._input_manager is not None:
        app._input_manager.update_paths(dt)
        app._input_manager.update_touch_remote(dt)
        if _exclusive_mode_active(app):
            # The screen has the input, so ``_process_input`` never reaches the update that applies OSC.
            app._input_manager.apply_osc()
    app._process_input(dt)

    svc = app._runtime_services

    svc.update_video()
    svc.apply_detection_pin(dt)
    svc.update_zone_triggers(dt)
    svc.update_marker_visuals(elapsed)

    frame_time = time.perf_counter() - frame_start
    svc._frame_metrics.add_frame(frame_time)
    svc.publish_runtime_stats()

    # Last line: a frame that raised never gets here, so the watchdog and the
    # stats age both see the loop as stopped rather than merely slow.
    app._last_frame_completed = time.perf_counter()


def get_config_mtime(app: OpenFollowApp) -> float:
    try:
        return os.path.getmtime(app._config_path)
    except OSError:
        return 0.0


def check_config_reload(app: OpenFollowApp) -> None:
    now = time.monotonic()
    if now - app._last_config_check < 1.0:
        return
    app._last_config_check = now

    mtime = app._get_config_mtime()
    # Any other mtime is a new write, an older one too: the station's clock can be set back. 0.0 is no file.
    if mtime in (0.0, app._config_mtime):
        return

    try:
        new_config = load_config(app._config_path, strict=True, missing_ok=False)
    except ConfigFileEmptyError:
        # Mtime kept, so the write that follows the truncation is reloaded even within one mtime tick.
        if app._config_blank_warned_mtime != mtime:
            app._config_blank_warned_mtime = mtime
            logger.warning("%s is empty – not reloaded.", app._config_path)
        return
    except Exception as error:
        # Parse error; mtime kept so the next poll retries, warned once per mtime like the empty file.
        if app._config_error_warned_mtime != mtime:
            app._config_error_warned_mtime = mtime
            logger.warning("Config reload error: %s", error)
        return

    try:
        applied = apply_runtime_config_changes(app, new_config)
    except Exception as error:
        # Apply error; don't take the mtime over, so the next poll retries.
        logger.warning("Config apply error: %s", error)
        return

    if not applied:
        # A live-apply section degraded and was reverted. Withhold the mtime
        # advance so the next poll retries it – matching the raise-based
        # sections, which already keep the mtime by propagating.
        logger.warning("Config partially applied; will retry on next poll.")
        return

    app._config_mtime = mtime
    logger.info("Config reloaded.")


def publish_control_values(app: OpenFollowApp) -> None:
    """Hand the catalog sync each controlled marker's speed, speed range and profile; a change goes out at once.

    Polled, so every writer (keys, bumpers, OSC, API, a config reload) is covered without a hook of its own.
    """
    sync = app._marker_catalog_sync
    if sync is not None:
        sync.set_control_values(control_values(app))


def check_marker_speeds_persist(app: OpenFollowApp) -> None:
    """Flush the runtime-authoritative per-marker move speeds ~2.5s after the
    last R/T / gamepad-bumper edit, coalescing a tap-streak into one write.

    Only ``marker_move_speeds`` is written, onto the file as it is on disk
    (``save_config_fields``). Its strict load matters here: this flush fires with
    no operator intent, so a malformed ``config.toml`` must be retried, never
    healed to its ``.bak`` snapshot or to defaults. The mtime is deliberately
    left alone: the benign reload that follows is a no-op for speeds (they're
    not reloaded) and correctly picks up whatever else the disk holds.
    """
    if not app._marker_speeds_dirty:
        return
    if time.monotonic() - app._marker_speeds_dirty_since < _SPEED_PERSIST_SETTLE_S:
        return

    try:
        save_config_fields(app._config, app._config_path, ["marker_move_speeds"])
    except HeldForRestartError:
        logger.info("Per-marker move speeds not saved: OpenFollow is restarting after a restore.")
        return
    except Exception:
        logger.exception("Failed to persist per-marker move speeds.")
        # Back off to the settle cadence so a persistent failure (e.g. a full
        # disk, or a transiently-malformed file) doesn't retry + log on every
        # housekeeping tick. Stays dirty, so it still retries after the window.
        app._marker_speeds_dirty_since = time.monotonic()
        return
    app._marker_speeds_dirty = False
