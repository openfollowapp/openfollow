# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""On-device mode/overlay state machine: input routing, Settings menu, source
selection, interface picker, source-type switcher, URL editor, field-choice
picker, embedded browser, button-detection wizard, and startup video banner.

Each mode exposes enter/exit/process/handle functions keyed off ``OpenFollowApp``
flags; ``process_input`` gates direct marker control behind the active modal."""

from __future__ import annotations

import logging
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from openfollow.configuration import config_file_problem, config_problem_words, is_simple_mode, save_config_fields
from openfollow.input.keyboard import text_entry_owns_input
from openfollow.input.parking import is_parked, select
from openfollow.input.slot_pin_capture import CAPTURE_TIMEOUT_S, PINNED
from openfollow.input.touch_remote import holds
from openfollow.restore_hold import is_held
from openfollow.runtime import paths_runtime
from openfollow.runtime.services_detection_pin import steered_marker
from openfollow.runtime.still_image import showing_last_frame
from openfollow.surface_lock import is_surface_locked
from openfollow.video.failure import SourceKind, VideoFailure, failure_action, failure_sentence

if TYPE_CHECKING:
    from openfollow.app import OpenFollowApp
    from openfollow.input.input_manager import InputManager

logger = logging.getLogger(__name__)


def on_screen_mode_active(app: OpenFollowApp) -> bool:
    """True while any on-screen mode is up, i.e. the operator is not on the HUD.

    One list, read both by the marker-control suspend below and by the Settings
    button's close. Keep it in step with the early-return guards in
    :func:`process_input` - a mode missing here keeps steering the marker
    underneath itself, and cannot be closed by the button that opened it.
    """
    return bool(
        getattr(app, "_button_detection", None) is not None
        or getattr(app, "_settings_menu_active", False)
        or getattr(app, "_about_active", False)
        or getattr(app, "_media_picker_active", False)
        or getattr(app, "_media_export_active", False)
        or getattr(app, "_pi_network_field_edit_active", False)
        or getattr(app, "_pi_network_active", False)
        or getattr(getattr(app, "_video_receiver", None), "source_selection_active", False)
        or getattr(app, "_source_type_selection_active", False)
        or getattr(app, "_field_choice_active", False)
        or getattr(app, "_url_editor_active", False)
        or getattr(app, "_browser_active", False)
    )


def close_all_screens(app: OpenFollowApp) -> None:
    """Close every on-screen mode and return to the HUD.

    What the Settings button means once something is open: cancel steps back
    one level, this leaves outright. Three levels down with something happening
    on stage, stepping out one screen at a time is not a way out.

    Innermost first, and the settings menu last: a handler that backs out to
    Settings on close (the browser does) would otherwise leave it on screen.
    Each mode is closed through its own exit function rather than by clearing
    the flag - ``exit_pi_network`` bumps the worker generation to orphan an
    in-flight apply, and dropping that would let a late result write to a
    screen the operator has left.
    """
    from openfollow.runtime.app_modes_media import exit_export_screen, exit_media_picker
    from openfollow.runtime.app_modes_network import exit_pi_network, exit_pi_network_field_edit

    if getattr(app, "_pi_network_field_edit_active", False):
        exit_pi_network_field_edit(app)
    if getattr(app, "_pi_network_active", False):
        exit_pi_network(app)
    if getattr(app, "_url_editor_active", False):
        exit_url_editor(app)
    if getattr(app, "_field_choice_active", False):
        exit_field_choice_picker(app)
    if getattr(app, "_source_type_selection_active", False):
        exit_source_type_selection(app)
    receiver = getattr(app, "_video_receiver", None)
    if receiver is not None and getattr(receiver, "source_selection_active", False):
        receiver._state.deactivate_source_selection()
    if getattr(app, "_browser_active", False):
        exit_browser(app)
    if getattr(app, "_about_active", False):
        exit_about(app)
    if getattr(app, "_media_picker_active", False):
        exit_media_picker(app)
    if getattr(app, "_media_export_active", False):
        exit_export_screen(app)
    exit_button_detection(app)
    if getattr(app, "_settings_menu_active", False):
        exit_settings_menu(app)


def _settings_button_closes(app: OpenFollowApp, keys: set[str]) -> bool:
    """Did the operator press the Settings button while a screen was open?

    Reading the gamepad edge here is also what stops the press re-opening what
    it just closed: the edge is consumed on this frame, so ``update()`` does
    not see a stale "was released" on the first frame back on the HUD. The
    keyboard flag is the one ``process_input`` already keeps, for the same
    reason.
    """
    # Defensive reads, like the suspend check above: this now runs before every
    # early return, so a partial test app reaches it where it never used to.
    controller = getattr(getattr(app, "_config", None), "controller", None)
    key_settings = getattr(controller, "key_settings", "") or ""
    if key_settings and key_settings in keys:
        if getattr(app, "_settings_key_pressed", False):
            return False
        app._settings_key_pressed = True
        return True
    # A release inside a screen, where the normal-mode reset never runs.
    app._settings_key_pressed = False
    manager = app._input_manager
    handler = getattr(manager, "gamepad_handler", None) if manager is not None else None
    return bool(handler is not None and handler.read_settings_toggle())


def _open_settings(app: OpenFollowApp) -> None:
    """The Settings key: the Settings menu, or its Video Source screen over a lost source's last picture."""
    if showing_last_frame(app):
        app._enter_source_type_selection()
    else:
        app._enter_settings_menu()


def process_input(app: OpenFollowApp, dt: float) -> None:
    """Process input through the InputManager."""
    if app._input_manager is None:
        return

    if is_surface_locked(app):
        from openfollow.runtime.app_surface_lock import process_locked_input

        process_locked_input(app, dt)
        return

    # A modal/overlay state suspends direct marker control. Track that edge so
    # that when control RETURNS to the marker, any key still tracked as held
    # (e.g. held across the menu, or whose key-up GTK dropped) is dropped
    # instead of drifting the marker. Reads are defensive so partial test apps
    # don't trip; the clear runs only on the modal->marker-control transition,
    # where ``_input_manager`` is guaranteed present. Mirrors the early-return
    # guards below – keep in sync when adding a modal. (On the GTK fallback a
    # key-up dropped during continuous control is not recovered here; the
    # hardware pollers read held keys directly.)
    modal_active = on_screen_mode_active(app)
    if modal_active:
        app._marker_control_suspended = True
    elif getattr(app, "_marker_control_suspended", False):
        app._input_manager.keyboard_handler.clear()
        # A direction held from before the modal must not outlive a frame or calibration saved during it.
        app._input_manager.control_frame.release_all()
        # A gamepad or 3D Mouse button pressed under the screen is spent there.
        app._input_manager.gamepad_handler.resync_edges()
        app._input_manager.mouse3d_manager.take_presses()
        app._marker_control_suspended = False

    # The button that opens the menus also closes them, from any depth. Before
    # the dispatch below, because each of those returns early and would
    # otherwise swallow the press.
    if modal_active and _settings_button_closes(app, app._input_manager.keyboard_handler.keys):
        close_all_screens(app)
        return

    # Pin here takes every controller for up to its timeout; nothing moves a marker meanwhile.
    if getattr(app._input_manager, "pin_capture_active", False):
        app._marker_control_suspended = True
        process_slot_pin_capture(app, app._input_manager)
        return

    # Button detection wizard takes exclusive control of input.
    if app._button_detection is not None:
        app._process_button_detection()
        return

    keys = app._input_manager.keyboard_handler.keys

    if app._settings_menu_active:
        app._process_settings_menu_input()
        return

    # About screen: read-only, consumes input exclusively so confirm/cancel
    # backs out instead of leaking to marker movement beneath it.
    if getattr(app, "_about_active", False):
        process_about_input(app)
        return

    # Drive picker + diagnostics export screen, opened from the Settings menu.
    from openfollow.runtime.app_modes_media import process_media_input

    if process_media_input(app):
        return

    # Network submenu + Pi network sub-screens. Order matters – deeper
    # sub-states (field edit, method picker, iface picker) take priority over
    # the parent screen.
    if getattr(app, "_pi_network_field_edit_active", False):
        # Field editor: only the gamepad Cancel button has meaning; typing
        # remains keyboard-only. Without this poll a gamepad-only operator
        # would be stranded inside the editor with no way out.
        from openfollow.runtime.app_modes_network import process_pi_network_field_edit_input

        process_pi_network_field_edit_input(app)
        return
    if getattr(app, "_pi_network_active", False):
        from openfollow.runtime.app_modes_network import process_pi_network_input

        process_pi_network_input(app)
        return

    if app._video_receiver is not None and app._video_receiver.source_selection_active:
        app._process_source_selection_input()
        return

    if app._source_type_selection_active:
        app._process_source_type_selection_input()
        return

    if app._field_choice_active:
        app._process_field_choice_picker_input()
        return

    # URL editor consumes input exclusively. Typing characters has no
    # gamepad equivalent, but a gamepad-only operator still needs the
    # Cancel button to back out – without this poll they'd be stranded
    # inside the dialog with no way to dismiss it.
    if app._url_editor_active:
        process_url_editor_input(app)
        return

    # Browser overlay: the WebView's own GTK key handler intercepts Esc, but
    # gamepad-only operators have no key path out. Route the gamepad poll into
    # ``process_browser_input`` so cancel (B) dismisses the overlay; everything
    # else (marker movement, settings-menu-toggle) stays gated by the early
    # return.
    if app._browser_active:
        app._process_browser_input()
        return

    key_settings = app._config.controller.key_settings
    if key_settings and key_settings in keys and not app._settings_key_pressed:
        app._settings_key_pressed = True
        _open_settings(app)
        return
    elif not key_settings or key_settings not in keys:
        app._settings_key_pressed = False

    result = app._input_manager.update(dt)
    if result.settings_open_pressed:
        _open_settings(app)
        return
    if result.toggle_help_pressed:
        app._show_hud_help = not app._show_hud_help
    if result.toggle_zones_pressed:
        _toggle_zone_overlay(app)
    if result.next_marker_pressed:
        cycle_marker(app, +1)
    if result.prev_marker_pressed:
        cycle_marker(app, -1)
    if result.clear_messages_pressed:
        app._clear_operator_messages()
    if result.toggle_paths_pressed:
        paths_runtime.toggle_paths(app)


def _toggle_zone_overlay(app: OpenFollowApp) -> None:
    """Flip trigger_zones.show_overlay and persist the change."""
    cfg = app._config.trigger_zones
    cfg.show_overlay = not cfg.show_overlay
    app._config_writer.put_fields(app, "trigger_zones.show_overlay")


def _persist_config(app: OpenFollowApp, *names: str, replace_unreadable: bool = False) -> bool:
    """Write the named fields into config.toml as it is on disk; log and return False on failure (no raise).

    Waits for the card, so every marker does: only for a step that depends on the save. Anything else is
    handed to ``app._config_writer``.

    The mtime is left alone: the reload that follows finds these fields unchanged
    and applies whatever else the file holds.
    """
    try:
        save_config_fields(app._config, app._config_path, names, replace_unreadable=replace_unreadable)
    except Exception:
        logger.exception("Failed to persist %s.", ", ".join(names))
        return False
    return True


def process_source_selection_input(app: OpenFollowApp) -> None:
    """Read gamepad input and apply to source selection."""
    # Source-selection mode is only entered when both an InputManager
    # and a video receiver have been wired up by ``run()``; the early
    # return mirrors ``process_input``'s top-of-function pattern and
    # documents the runtime invariant that mypy's strict narrowing
    # can't otherwise see.
    input_manager = app._input_manager
    video_receiver = app._video_receiver
    if input_manager is None or video_receiver is None:
        return
    try:
        src_input = input_manager.gamepad_handler.read_source_selection_input()

        if src_input.up_pressed:
            video_receiver.select_source_up()
        if src_input.down_pressed:
            video_receiver.select_source_down()
        if src_input.confirm_pressed:
            video_receiver.confirm_source_selection()
        if src_input.cancel_pressed:
            # Deactivate the picker before opening Settings – without
            # ``exit_source_selection`` the receiver keeps
            # ``source_selection_active=True`` and would silently
            # drop the operator back into the hidden picker the
            # moment they close Settings.
            video_receiver.exit_source_selection()
            _back_to_settings(app)
    except Exception as error:
        logger.warning("Source selection input error: %s", error)


def _back_to_settings(app: OpenFollowApp) -> None:
    """Re-open the Settings menu after a sub-screen Esc / cancel.

    Every sub-screen (iface / source-type / URL editor / source picker /
    browser / button detection) is reachable via the Settings menu, so
    cancelling them lands the operator back where they started – not on the
    bare video surface. ``Esc`` only closes the Settings menu itself when
    invoked from the main list.
    """
    app._enter_settings_menu()


# ``opens`` marks an entry that takes the operator to another screen rather
# than doing something where they stand.
_SETTINGS_MENU_ITEMS: tuple[tuple[str, str, bool], ...] = (
    ("Lock Surface", "lock_surface", False),
    ("Network Interfaces", "network", True),
    # Single guided entry point for everything video: the operator picks a
    # type and is automatically routed to the right next step (URL editor for
    # RTSP/SRT/RTP/NDI, source picker for discovery-capable plugins like NDI).
    ("Change Video Source", "change_video_source", True),
    ("Button Detection", "button_detection", True),
    ("Open Web UI", "web_ui", True),
    ("Export Diagnostics File for Support", "export_diagnostics", True),
    ("Restart / Shut Down", "power", True),
    # Read-only license/version screen. Reachable without the embedded WebKit
    # browser so the AGPLv3 notice is always available on the device.
    ("About", "about", True),
)


def _first_video_text_field(video_source_type: str) -> tuple[str, str] | None:
    """Return ``(field_name, label)`` for the active plugin's first
    string ``ConfigField`` *without* enum choices, or ``None``.

    Used by the on-device URL editor to pick which field to open. Numeric
    fields and string fields that declare ``choices`` (enum-style) fall
    through – choices are handled by :func:`_first_video_choice_field` which
    routes to the picker.
    """
    from openfollow.video.inputs import get_input_class

    cls = get_input_class(video_source_type)
    if cls is None:
        return None
    for f in cls.config_fields():
        if f.type is str and not f.choices and f.device_editable:
            return f.name, f.label
    return None


def _first_video_choice_field(
    video_source_type: str,
) -> tuple[str, str, tuple[tuple[str, str], ...]] | None:
    """Return ``(field_name, label, choices)`` for the active plugin's
    first string ``ConfigField`` that declares enum-style ``choices``,
    or ``None``.

    Used by the on-device flow to open a list picker instead of the
    free-text URL editor for fields whose valid values are a small,
    fixed set (e.g. testpattern's ``grey`` / ``stage``).
    """
    from openfollow.video.inputs import get_input_class

    cls = get_input_class(video_source_type)
    if cls is None:
        return None
    for f in cls.config_fields():
        if f.type is str and f.choices and f.device_editable:
            return f.name, f.label, tuple(f.choices)
    return None


def _web_ui_disabled_reason() -> str:
    """Explain why the embedded "Open Web UI" overlay is disabled – operators
    see this in place of the generic "(unavailable)" suffix.

    Only reached on Linux: macOS has no usable embedded WebKitGTK (the Homebrew
    port renders through X11/Wayland, incompatible with the native Quartz GTK
    window), so its row opens the system default browser instead and is always
    enabled (see :func:`build_settings_menu_items`). On Linux without the
    typelib installed, name BOTH apt package candidates: ``gir1.2-webkit2-4.1``
    is current on Debian Bookworm / Raspberry Pi OS, ``gir1.2-webkit2-4.0`` is
    the older name still shipped on Bullseye and some derivatives. The runtime
    import tries 4.1 first and falls back to 4.0, so either package name
    unblocks the menu item.
    """
    return "install gir1.2-webkit2-4.1 (or -4.0 on Bullseye)"


# Leads the menu while a pushed-settings warning was pending when it opened.
_REMOVE_PUSHED_WARNING: tuple[str, str, bool] = ("Remove Pushed Settings Warning", "remove_pushed_warning", False)
_NOT_HIGHLIGHTED_FIRST = frozenset({"remove_pushed_warning", "lock_surface"})


def _settings_menu_entries(app: OpenFollowApp) -> tuple[tuple[str, str, bool], ...]:
    """The menu's rows, fixed while it is open so a push cannot shift the highlight."""
    if getattr(app, "_settings_pushed_upto", None) is not None:
        return (_REMOVE_PUSHED_WARNING, *_SETTINGS_MENU_ITEMS)
    return _SETTINGS_MENU_ITEMS


def build_settings_menu_items(
    app: OpenFollowApp,
) -> tuple[list[str], list[bool], list[str], list[bool]]:
    """Return (labels, enabled_flags, disabled_reasons, opens_submenu) for the Settings menu.

    Items whose prerequisites aren't met render as disabled so the menu
    shape stays stable regardless of runtime state. ``disabled_reasons``
    is a parallel list; each non-empty entry overrides the generic
    "(unavailable)" suffix the draw layer otherwise appends – used to
    tell operators *why* a row is greyed (e.g. "Linux only" for the
    embedded browser on macOS).
    """
    labels: list[str] = []
    enabled: list[bool] = []
    reasons: list[str] = []
    submenu: list[bool] = []
    has_controller = app._input_manager is not None and bool(app._input_manager.gamepad_handler.joysticks)
    has_video = app._video_receiver is not None
    from openfollow.runtime import webkit_browser

    has_browser = webkit_browser.AVAILABLE
    for label, action, opens in _settings_menu_entries(app):
        labels.append(label)
        submenu.append(opens)
        reason = ""
        if action == "button_detection":
            is_enabled = has_controller
        elif action == "change_video_source":
            # Enabled whenever a video receiver is wired – the picker
            # itself filters available plugins via
            # ``get_available_registry``, so we don't need to gate on
            # specific capabilities here.
            is_enabled = has_video
        elif action == "web_ui":
            # macOS has no usable embedded WebKitGTK overlay, so the row opens
            # the system default browser instead – always available there. On
            # Linux the embedded overlay needs the WebKit2 typelib.
            if sys.platform == "darwin":
                is_enabled = True
            else:
                is_enabled = has_browser
                if not is_enabled:
                    reason = _web_ui_disabled_reason()
        elif action == "export_diagnostics":
            from openfollow.runtime.app_modes_media import diagnostics_export

            is_enabled = diagnostics_export(app) is not None
        else:
            is_enabled = True
        enabled.append(is_enabled)
        reasons.append(reason)
    return labels, enabled, reasons, submenu


def _settings_menu_action(app: OpenFollowApp, index: int) -> str | None:
    entries = _settings_menu_entries(app)
    if not 0 <= index < len(entries):
        return None
    _, action, _opens = entries[index]
    return action


def enter_settings_menu(app: OpenFollowApp, *, banner: str = "", action: str = "") -> None:
    """Open the Settings menu overlay.

    ``banner`` is stored on the app and rendered inside the menu's
    red-bordered error box (word-wrapped, bold body) – used by the
    startup auto-open and the runtime ``check_video_disconnect_banner``
    so the operator sees *why* the menu auto-opened. ``action`` is the
    banner's one next step, drawn under it (lighter); a banner never
    carries the step in its own sentence. The subtitle row keeps its
    static "Open a sub-screen." text regardless.
    """
    if app._settings_menu_active:
        return
    from openfollow.runtime.app_modes_power import offered
    from openfollow.runtime.pushed_settings_hud import newest_pending

    app._settings_power_offered = offered(app)
    app._settings_menu_active = True
    app._settings_menu_banner = banner
    app._settings_menu_banner_action = action
    app._settings_pushed_upto = newest_pending(app)
    # Below the rows that act at once (the push removal, Lock Surface): a reflexive
    # press (the menu also opens itself on a video failure) must not act on them.
    app._settings_menu_index = next(
        i
        for i, (_label, action, _opens) in enumerate(_settings_menu_entries(app))
        if action not in _NOT_HIGHLIGHTED_FIRST
    )


def exit_settings_menu(app: OpenFollowApp) -> None:
    from openfollow.runtime.app_modes_power import close_menu

    close_menu(app)
    app._settings_menu_active = False
    app._settings_menu_banner = ""
    app._settings_menu_banner_action = ""
    app._video_disconnect_menu_open = False


def enter_about(app: OpenFollowApp) -> None:
    """Open the read-only About screen.

    A Cairo-drawn modal showing program name, version, copyright, the
    AGPLv3-or-later notice + no-warranty line, and source/license links.
    Deliberately self-contained (no WebKit dependency) so the legal notice
    is reachable on the device even when the embedded browser isn't
    available. There's nothing to edit, so the only action is to back out.
    """
    app._about_active = True


def exit_about(app: OpenFollowApp) -> None:
    """Close the About screen and return to the Settings menu."""
    app._about_active = False
    _back_to_settings(app)


def process_about_input(app: OpenFollowApp) -> None:
    """Read gamepad input for the About screen – confirm or cancel backs out."""
    input_manager = app._input_manager
    if input_manager is None:
        return
    try:
        inp = input_manager.gamepad_handler.read_settings_menu_input()
    except Exception as error:  # pragma: no cover - defensive, mirrors siblings
        logger.warning("About screen input error: %s", error)
        return
    if inp.confirm_pressed or inp.cancel_pressed:
        exit_about(app)


def _settings_menu_move(app: OpenFollowApp, step: int) -> None:
    from openfollow.runtime import app_modes_power

    if app_modes_power.is_open(app):
        app_modes_power.move(app, step)
        return
    _, enabled, _reasons, _opens = build_settings_menu_items(app)
    if not enabled:
        return
    idx = app._settings_menu_index
    total = len(enabled)
    # pragma: no branch – the loop-completes-without-finding-enabled
    # arm fires only when every menu entry is False, which the
    # default settings menu (Network / Restart / Shut Down are always enabled)
    # cannot produce.
    for _ in range(total):  # pragma: no branch
        idx = (idx + step) % total
        if enabled[idx]:
            app._settings_menu_index = idx
            return


def open_web_ui_external(app: OpenFollowApp) -> None:
    """Open the local web UI in the system default browser (macOS).

    macOS has no usable embedded WebKitGTK overlay, so the "Open Web UI" action
    hands the loopback URL to the default browser via ``open``. The web server
    is already listening; this only launches a viewer. Best-effort: a failure is
    logged, never raised, so a missing browser can't crash the input loop.
    """
    from openfollow.runtime import webkit_browser

    url = webkit_browser.build_url(app._config, web_server=getattr(app, "_web_server", None))
    try:
        subprocess.run(["open", url], check=True)
    except (OSError, subprocess.SubprocessError):
        logger.exception("Failed to open the web UI in the default browser: %s", url)


def _settings_menu_confirm(app: OpenFollowApp) -> None:
    from openfollow.runtime import app_modes_power

    if app_modes_power.is_open(app):
        app_modes_power.choose(app)
        return
    _, enabled, _reasons, _opens = build_settings_menu_items(app)
    idx = app._settings_menu_index
    if not 0 <= idx < len(enabled) or not enabled[idx]:
        return
    action = _settings_menu_action(app, idx)
    if action == "power":
        app_modes_power.open_menu(app)
        return
    upto = getattr(app, "_settings_pushed_upto", None)
    exit_settings_menu(app)
    if action == "remove_pushed_warning":
        from openfollow.runtime.pushed_settings_hud import remove_pushed_warning

        remove_pushed_warning(app, upto)
    elif action == "lock_surface":
        from openfollow.runtime.app_surface_lock import set_surface_lock
        from openfollow.surface_lock import SOURCE_MENU

        set_surface_lock(app, True, SOURCE_MENU)
    elif action == "network":
        from openfollow.runtime.app_modes_network import enter_pi_network

        enter_pi_network(app)
    elif action == "change_video_source":
        app._enter_source_type_selection()
    elif action == "button_detection":
        app._enter_button_detection()
    elif action == "web_ui":
        # macOS opens the system default browser; Linux mounts the embedded
        # WebKitGTK overlay.
        if sys.platform == "darwin":
            open_web_ui_external(app)
        else:
            app._enter_browser()
    elif action == "export_diagnostics":
        from openfollow.runtime.app_modes_media import enter_diagnostics_export

        enter_diagnostics_export(app)
    # pragma: no branch – exhaustive elif chain over the action set
    # (remove_pushed_warning / lock_surface / network / change_video_source /
    # button_detection / web_ui / export_diagnostics / about; Restart / Shut Down
    # opens over the menu, above); the final arm always matches.
    elif action == "about":  # pragma: no branch
        enter_about(app)


def process_settings_menu_input(app: OpenFollowApp) -> None:
    """Read gamepad input for the Settings menu."""
    input_manager = app._input_manager
    if input_manager is None:
        return
    try:
        inp = input_manager.gamepad_handler.read_settings_menu_input()
    except Exception as error:
        logger.warning("Settings menu input error: %s", error)
        return
    if inp.up_pressed:
        _settings_menu_move(app, -1)
    if inp.down_pressed:
        _settings_menu_move(app, +1)
    if inp.confirm_pressed:
        _settings_menu_confirm(app)
    elif inp.cancel_pressed:
        _settings_menu_cancel(app)


def _settings_menu_cancel(app: OpenFollowApp) -> None:
    """Back out one step: from Restart / Shut Down to the menu, from the menu to the HUD."""
    from openfollow.runtime import app_modes_power

    if app_modes_power.is_open(app):
        app_modes_power.close_menu(app)
    else:
        exit_settings_menu(app)


def normalize_key(key: str) -> str:
    """Normalize single-char keys to lowercase for consistent lookup."""
    if len(key) == 1:
        return key.lower()
    return key


def cycle_marker(app: OpenFollowApp, direction: int) -> None:
    """Cycle controlled marker selection by *direction* (+1 next, -1 prev), stepping over parked markers."""
    ids = app._controlled_ids
    if not ids:
        return
    selected = app._selected_id
    if selected is None:
        # No current selection → wrap so direction +1 lands on idx 0
        # (first) and direction -1 lands on the last entry. Same
        # outcome the prior ``list.index(None)`` produced via the
        # ValueError branch – ``list.index`` doesn't accept ``None``
        # under strict typing, so we narrow first.
        idx = -1 if direction > 0 else 0
    else:
        try:
            idx = ids.index(selected)
        except ValueError:
            idx = -1 if direction > 0 else 0
    step = 1 if direction > 0 else -1
    for k in range(1, len(ids) + 1):
        candidate = ids[(idx + step * k) % len(ids)]
        if not is_parked(app, candidate):
            select(app, candidate)
            return


def adjust_move_speed(
    app: OpenFollowApp,
    direction: int,
    marker_id: int | None = None,
) -> None:
    """Increase (+1) or decrease (-1) the per-marker move_speed with streak acceleration.

    ``marker_id`` resolves to ``app._selected_id`` when omitted (keyboard R/T
    path); the gamepad bumper path passes the controller-routed marker id
    explicitly via the resolver. When neither resolves to a marker, the call
    is a no-op – there is no global speed to adjust.

    Streak state is keyed by the target ``marker_id``. Each controller
    slot-maps to a distinct marker, so the tap-streak – and the resulting
    1x/3x/8x multiplier – stays independent per controller: one operator
    ramping a pad to the 8x tier no longer leaks that multiplier to another
    pad's next press, and one operator's streak isn't reset by another nudging
    a different marker. Reversing ``direction`` clears that marker's streak so
    backing off by one tic after a fast ramp doesn't overshoot at the ramp's
    multiplier.
    """
    if marker_id is None:
        marker_id = app._selected_id
    if marker_id is None:
        return

    now = time.monotonic()
    if direction != app._speed_key_last_dir.get(marker_id, 0):
        # Reversing direction starts a fresh tap-streak so the first press after
        # a reversal nudges by a single tic instead of inheriting the previous
        # direction's accelerated multiplier.
        streak = 0
    elif now - app._speed_key_last_t.get(marker_id, 0.0) < 0.75:
        streak = app._speed_key_streak.get(marker_id, 0) + 1
    else:
        streak = 0
    app._speed_key_streak[marker_id] = streak
    app._speed_key_last_t[marker_id] = now
    app._speed_key_last_dir[marker_id] = direction

    current = app.get_marker_move_speed(marker_id)
    base_step = 0.1
    if streak < 5:
        multiplier = 1
    elif streak < 10:
        multiplier = 3
    else:
        multiplier = 8
    step = base_step * multiplier
    if direction < 0:
        new_speed = max(app._config.marker.min_speed, round(current - step, 1))
    else:
        new_speed = min(app._config.marker.max_speed, round(current + step, 1))
    app._config.marker_move_speeds[marker_id] = new_speed
    # Mark dirty; the housekeeping loop flushes to disk after a quiet window so a
    # tap-streak / held bumper coalesces into one write (see check_marker_speeds_persist).
    app._marker_speeds_dirty = True
    app._marker_speeds_dirty_since = now


def handle_key_press(app: OpenFollowApp, key: str) -> None:
    """Handle a discrete key press (from polling edge detection)."""
    # Button detection wizard consumes all input (Escape handled in process_button_detection).
    if app._button_detection is not None:
        return

    if app._settings_menu_active:
        if key == "ArrowUp":
            _settings_menu_move(app, -1)
        elif key == "ArrowDown":
            _settings_menu_move(app, +1)
        elif key == "Enter":
            _settings_menu_confirm(app)
        elif key == "Escape":
            _settings_menu_cancel(app)
        return

    # About screen: read-only, so Enter or Escape returns to Settings.
    if getattr(app, "_about_active", False):
        if key in ("Enter", "Escape"):
            exit_about(app)
        return

    from openfollow.runtime.app_modes_media import handle_media_key

    if handle_media_key(app, key):
        return

    # Field editor text comes in via ``on_key_down`` (like the URL editor):
    # it needs the top-row digits, '.' and Backspace, none of which are in
    # ``POLLED_KEYS`` (which polls a-z, the modifiers, Space, the arrows,
    # Tab/Enter/Escape and the numpad). Early-return here so the polled keys
    # that ARE in that set don't double-insert or fire app shortcuts beneath
    # the editor.
    if getattr(app, "_pi_network_field_edit_active", False):
        return
    if getattr(app, "_pi_network_active", False):
        from openfollow.runtime.app_modes_network import handle_pi_network_key

        handle_pi_network_key(app, key)
        return

    if app._video_receiver is not None and app._video_receiver.source_selection_active:
        if key == "ArrowUp":
            app._video_receiver.select_source_up()
        elif key == "ArrowDown":
            app._video_receiver.select_source_down()
        elif key == "Enter":
            # pragma: no branch – the Enter→confirm fallback only trips when
            # confirm returns False AND a stale source name remains, a state
            # the source-selection handler clears before exposing Enter.
            if not app._video_receiver.confirm_source_selection():  # pragma: no branch
                source_label = app._video_receiver.source_name
                if source_label:  # pragma: no branch
                    app._video_receiver.set_source(source_label)
        # pragma: no branch – source-selection Escape arm completes the elif chain.
        elif key == "Escape":  # pragma: no branch
            app._video_receiver.exit_source_selection()
            _back_to_settings(app)
        return

    # URL editor input flows exclusively through ``on_key_down`` so it
    # can capture digits / punctuation / Backspace that aren't in
    # ``POLLED_KEYS``. Early-return here so the polled-key path
    # (``a``-``z``, Enter, Escape, …) doesn't double-insert characters
    # already written into the buffer by the GTK event handler.
    if app._url_editor_active:
        return

    # Browser overlay shadows main-mode input. The WebView's own
    # ``key-press-event`` handler intercepts Esc and dismisses the
    # overlay; everything else flows into the page. Polled letter
    # keys must not fire app-level shortcuts while the operator is
    # interacting with the web UI.
    if app._browser_active:
        return

    if app._source_type_selection_active:
        # Esc must always remain a way out, even when the registry
        # returned no plugins – otherwise an empty
        # ``_available_source_types`` (e.g. on a host without any
        # available video plugin) would trap the operator in the
        # modal. Matches the gamepad path's cancel-on-empty behaviour
        # in ``process_source_type_selection_input``.
        if key == "Escape":
            app._exit_source_type_selection()
            _back_to_settings(app)
            return
        if not app._available_source_types:
            return
        if key == "ArrowUp":
            app._selected_source_type_index = max(
                0,
                app._selected_source_type_index - 1,
            )
        elif key == "ArrowDown":
            app._selected_source_type_index = min(
                len(app._available_source_types) - 1,
                app._selected_source_type_index + 1,
            )
        elif key == "Enter":
            app._confirm_source_type_selection()
        return

    if app._field_choice_active:
        # Esc cancels with the same revert-on-auto-chain semantics as
        # the URL editor.
        if key == "Escape":
            app._cancel_field_choice_picker()
            return
        if not app._field_choice_items:
            return
        if key == "ArrowUp":
            app._field_choice_selected_index = max(
                0,
                app._field_choice_selected_index - 1,
            )
        elif key == "ArrowDown":
            app._field_choice_selected_index = min(
                len(app._field_choice_items) - 1,
                app._field_choice_selected_index + 1,
            )
        elif key == "Enter":
            app._confirm_field_choice_picker()
        return

    cc = app._config.controller
    if cc.key_next_marker and key == cc.key_next_marker:
        cycle_marker(app, +1)
    elif cc.key_prev_marker and key == cc.key_prev_marker:
        cycle_marker(app, -1)
    elif cc.key_reset and key == cc.key_reset and app._selected_id is not None and app._server is not None:
        if holds(app, app._selected_id) or is_parked(app, app._selected_id):
            return
        marker = steered_marker(app, app._selected_id)
        # pragma: no branch – _selected_id is set only when its marker
        # is registered with the server, so there is always one to steer.
        if marker is not None:  # pragma: no branch
            paths_runtime.release(app, app._selected_id)
            marker.set_pos(*app._get_default_marker_position())
            manager = getattr(app, "_input_manager", None)
            if manager is not None:
                manager.mouse_handler.yield_marker(app._selected_id)
    elif cc.key_toggle_help and key == cc.key_toggle_help:
        app._show_hud_help = not app._show_hud_help
    elif cc.key_toggle_zones and key == cc.key_toggle_zones:
        _toggle_zone_overlay(app)
    elif cc.key_speed_down and key == cc.key_speed_down:
        app.adjust_move_speed(-1)
    elif cc.key_speed_up and key == cc.key_speed_up:
        app.adjust_move_speed(+1)
    elif cc.key_clear_messages and key == cc.key_clear_messages:
        app._clear_operator_messages()
    elif cc.key_pathfinder and key == cc.key_pathfinder and app._input_manager is not None:
        app._input_manager.pathfinder(app._selected_id)
    elif cc.key_toggle_paths and key == cc.key_toggle_paths:
        paths_runtime.toggle_paths(app)
    elif key and key in (cc.key_prediction_up, cc.key_prediction_down) and app._input_manager is not None:
        # With only one of the two bound, it cycles through every profile.
        cycle = not (cc.key_prediction_up and cc.key_prediction_down)
        app._input_manager.step_prediction_profile(app._selected_id, 1 if key == cc.key_prediction_up else -1, cycle)


def on_key_down(app: OpenFollowApp, event: dict[str, Any]) -> None:
    """Handle GTK key down events (fallback mode only for polled keys).

    Also handles an edge-triggered shortcut that doesn't belong in the polled
    movement loop: digit keys pick a marker directly.
    """
    key = app._normalize_key(event.get("key", ""))

    # A text screen owns input: never forward to the poller, which would latch keys its key_up can't clear.
    if text_entry_owns_input(app):
        manager = app._input_manager
        if manager is not None and manager.keyboard_handler.is_late_echo(event):
            # A hardware poller already acted on this press, which opened the
            # screen; its GTK event arrived late. The window keeps it from the WebView.
            event["late_echo"] = True
            return
        # The editors take digits, punctuation and Backspace (not in ``POLLED_KEYS``)
        # from GTK, and the digit-as-marker shortcut below never fires under them.
        if app._url_editor_active:
            handle_url_editor_key(app, key)
        elif getattr(app, "_pi_network_field_edit_active", False):
            from openfollow.runtime.app_modes_network import handle_pi_network_field_edit_key

            handle_pi_network_field_edit_key(app, key)
        # The browser overlay's WebView interprets its keys itself (and intercepts Esc).
        return

    # Field-choice picker also owns input exclusively. ArrowUp/Down/
    # Enter/Escape are handled on the polled path; the early-return
    # here keeps the digit-marker shortcut from firing while the
    # operator is choosing a value.
    if app._field_choice_active:
        return

    if app._input_manager is not None:
        app._input_manager.keyboard_handler.on_key_down(event)

    # A modal / picker owns the screen (settings menu, about, iface /
    # source-type / Pi-network pickers, source selection). The forward above
    # keeps in-modal navigation working, but the digit-marker reselect below
    # must not fire underneath it – mirror the gate the polled
    # handle_key_press path already applies.
    if _exclusive_mode_active(app) or is_surface_locked(app):
        return

    if len(key) == 1 and key.isdigit() and key != "0":
        idx = int(key) - 1
        if idx < len(app._controlled_ids) and not is_parked(app, app._controlled_ids[idx]):
            select(app, app._controlled_ids[idx])


def on_key_up(app: OpenFollowApp, event: dict[str, Any]) -> None:
    if app._input_manager is not None:
        # A released key is no longer the echo of a press a hardware poller acted on.
        app._input_manager.keyboard_handler.end_echo(event)
    # Symmetric with ``on_key_down``: while an exclusive overlay owns
    # input, the polled-key tracker stays frozen so a release that
    # arrives after the overlay closes can't clear a key it never saw
    # pressed (which would otherwise underflow ``keys`` or strand a
    # different key as latched-pressed).
    if text_entry_owns_input(app) or app._field_choice_active:
        return
    if app._input_manager is not None:
        app._input_manager.keyboard_handler.on_key_up(event)


def on_wheel(app: OpenFollowApp, event: dict[str, Any]) -> None:
    """Mouse wheel – adjusts Z height when mouse input is active."""
    # A modal / overlay owns the screen (settings menu, about, pickers, source
    # selection, URL editor, browser) – suspend mouse-driven marker control so
    # a wheel underneath it can't shift the selected marker's Z height.
    if _exclusive_mode_active(app) or is_surface_locked(app):
        return
    if app._input_manager is not None and app._config.controller.mouse_enabled:
        app._input_manager.mouse_handler.on_wheel(event.get("dy", 0))


def on_pointer_down(app: OpenFollowApp, event: dict[str, Any]) -> None:
    # Suspend marker control while any modal owns the screen (not just the
    # browser): a click would otherwise activate MouseHandler and reposition the
    # selected marker underneath a visible modal.
    if app._input_manager is not None and app._config.controller.mouse_enabled and is_surface_locked(app):
        canvas = getattr(app, "_canvas", None)
        if canvas is None or canvas.owns_presses():
            app._input_manager.mouse_handler.note_locked_button(event.get("button", 0), True)
        return
    if _exclusive_mode_active(app):
        return
    if app._input_manager is not None and app._config.controller.mouse_enabled:
        app._input_manager.mouse_handler.on_pointer_down(
            event.get("x", 0),
            event.get("y", 0),
            event.get("button", 0),
        )


def on_pointer_move(app: OpenFollowApp, event: dict[str, Any]) -> None:
    # Suspend marker control while any modal owns the screen.
    if _exclusive_mode_active(app) or is_surface_locked(app):
        return
    if app._input_manager is not None and app._config.controller.mouse_enabled:
        app._input_manager.mouse_handler.on_pointer_move(
            event.get("x", 0),
            event.get("y", 0),
        )


def on_pointer_up(app: OpenFollowApp, event: dict[str, Any]) -> None:
    if app._input_manager is not None and app._config.controller.mouse_enabled and is_surface_locked(app):
        app._input_manager.mouse_handler.note_locked_button(event.get("button", 0), False)
        return
    # Suspend marker control while any modal owns the screen.
    if _exclusive_mode_active(app):
        return
    if app._input_manager is not None and app._config.controller.mouse_enabled:
        app._input_manager.mouse_handler.on_pointer_up(
            event.get("x", 0),
            event.get("y", 0),
            event.get("button", 0),
        )


def on_resize(app: OpenFollowApp, event: dict[str, Any]) -> None:
    # No-op on the runtime path. Kept as the documented hook so the
    # canvas-resize callback in ``runtime/app_orchestration.py`` has
    # a stable target – future on-device modes plug in here.
    return


def enter_source_selection(app: OpenFollowApp) -> None:
    """Enter source selection mode (only for inputs with discovery)."""
    if app._video_receiver is not None and app._video_receiver.has_source_selection:
        app._video_receiver.enter_source_selection()


# ---------------------------------------------------------------------------
# Video Source Type switcher
# ---------------------------------------------------------------------------


def enter_source_type_selection(app: OpenFollowApp) -> None:
    """Open the on-device Video Source Type picker.

    Lists every plugin in the registry whose ``is_available()`` returns
    True on the running platform – operators see the same set of
    options the web UI's source-type dropdown surfaces. Selection seeds
    to the currently-active type so the picker doesn't visually reset
    on every reopen.
    """
    from openfollow.video.inputs import get_available_registry

    registry = get_available_registry()
    types = sorted(
        ((iid, cls.display_name) for iid, cls in registry.items()),
        key=lambda pair: pair[1].lower(),
    )
    app._available_source_types = types
    current = app._config.video_source_type
    app._selected_source_type_index = 0
    for i, (iid, _) in enumerate(types):
        if iid == current:
            app._selected_source_type_index = i
            break
    app._source_type_selection_active = True


def exit_source_type_selection(app: OpenFollowApp) -> None:
    app._source_type_selection_active = False


def process_source_type_selection_input(app: OpenFollowApp) -> None:
    """Read gamepad input for the Video Source Type picker."""
    input_manager = app._input_manager
    if input_manager is None:
        return
    try:
        inp = input_manager.gamepad_handler.read_source_selection_input()
    except Exception as error:
        logger.warning("Source-type selection input error: %s", error)
        return
    if not app._available_source_types:
        if inp.cancel_pressed:
            exit_source_type_selection(app)
            _back_to_settings(app)
        return
    if inp.up_pressed:
        app._selected_source_type_index = max(
            0,
            app._selected_source_type_index - 1,
        )
    if inp.down_pressed:
        app._selected_source_type_index = min(
            len(app._available_source_types) - 1,
            app._selected_source_type_index + 1,
        )
    if inp.confirm_pressed:
        app._confirm_source_type_selection()
    elif inp.cancel_pressed:
        exit_source_type_selection(app)
        _back_to_settings(app)


def _route_after_video_source_change(
    app: OpenFollowApp,
    source_type: str,
) -> None:
    """After a source-type pick (or same-type confirm), route to the
    natural next step for that plugin: discovery-based source picker
    for NDI, URL editor for RTSP / SRT / RTP / NDI URL entry, no-op
    for types whose defaults work out-of-box.

    The operator's mental model is "Change Video Source", and the next step
    is whatever surface they'd realistically reach for after picking a type.
    Splitting those into separate menu items created three rows that all read
    as "video" and confused operators.
    """
    from openfollow.video.inputs import get_input_class

    cls = get_input_class(source_type)
    has_picker = bool(cls and cls.capabilities().has_source_selection)
    if has_picker:
        app._enter_source_selection()
        return
    choice_field = _first_video_choice_field(source_type)
    if choice_field is not None:
        app._enter_field_choice_picker()
        return
    text_field = _first_video_text_field(source_type)
    if text_field is not None:
        app._enter_url_editor()


def confirm_source_type_selection(app: OpenFollowApp) -> None:
    """Apply the selected source type live via ``swap_video`` and
    continue to the per-type next step.

    Transactional: on a successful swap, persist + route to next step
    (URL editor or source picker per the plugin's capabilities); on failure
    with an empty URL field, auto-chain into the URL editor for the picked
    type; otherwise keep the running type and bounce into the Settings menu
    with a banner. The picked type reaches ``app._config`` only once it runs,
    so a hot reload in between finds nothing to undo.

    When the operator picks the SAME type already running, skip the
    swap but still route to the next step – that path is the way to
    "edit my RTSP URL" or "pick a different NDI source" without a
    redundant pipeline cycle.
    """
    if not app._available_source_types:
        exit_source_type_selection(app)
        return
    new_type, display = app._available_source_types[app._selected_source_type_index]
    old_type = app._config.video_source_type

    if new_type != old_type:
        try:
            app._runtime_services.swap_video(replace(app._config, video_source_type=new_type))
        except Exception as error:  # noqa: BLE001
            # Auto-chain into the URL editor when the plugin we picked
            # has a string field whose current value is empty – almost
            # always the failure cause for RTSP / SRT / NDI / RTP.
            #
            # Choice-bearing fields (testpattern) take a parallel
            # auto-chain into the on-device list picker so the
            # operator never gets stuck typing an enum value.
            choice_field = _first_video_choice_field(new_type)
            if choice_field is not None:
                exit_source_type_selection(app)
                app._enter_field_choice_picker(source_type=new_type)
                return
            text_field = _first_video_text_field(new_type)
            if text_field is not None and not str(getattr(app._config, text_field[0], "")).strip():
                exit_source_type_selection(app)
                app._enter_url_editor(
                    banner=(f"{display} needs a {text_field[1]}. Type it below and press Enter."),
                    source_type=new_type,
                )
                return
            logger.warning(
                "Failed to live-apply video source type %r: %s – keeping %r.",
                new_type,
                error,
                old_type,
            )
            exit_source_type_selection(app)
            app._enter_settings_menu(
                banner=f"Couldn't switch to {display}: {error}.",
                action="Configure it in the web UI, then try again.",
            )
            return
        app._config.video_source_type = new_type
        logger.info("Video source type set to: %s (live)", new_type)

    exit_source_type_selection(app)
    _route_after_video_source_change(app, new_type)
    if new_type != old_type:
        _save_picked(app, "video_source_type", unsaved=lambda: _report_unsaved(app, display, "switch again"))


def _unsaved_reason(app: OpenFollowApp, again: str) -> tuple[str, str]:
    """What is wrong with the settings file (``""`` if it reads), and the step before the operator tries *again*."""
    if is_held(app._config_path):
        return "OpenFollow is restarting after a restore.", f"Once it is back, {again}."
    problem = config_file_problem(app._config_path)
    if problem is None:
        return "", f"Check the station's storage, then {again}."
    said, step = config_problem_words(problem)
    return f"The settings file {said}.", f"{step}, then {again}."


def _why_unsaved(app: OpenFollowApp, again: str) -> str:
    """Why a save did not reach the settings file, and the one step before the operator tries *again*."""
    return " ".join(part for part in _unsaved_reason(app, again) if part)


def _enter_unsaved_menu(app: OpenFollowApp, lead: str, again: str) -> None:
    """Open Settings on a save that did not reach the settings file, *lead* naming what."""
    seen, step = _unsaved_reason(app, again)
    app._enter_settings_menu(banner=f"{lead} {seen}".rstrip(), action=step)


def _report_unsaved(app: OpenFollowApp, what: str, again: str) -> None:
    # A repaired file is reloaded at once and brings its own value back.
    _enter_unsaved_menu(app, f"{what} is live but could not be saved.", again)


def _save_picked(app: OpenFollowApp, *names: str, unsaved: Callable[[], None]) -> None:
    """Save what was picked on screen; *unsaved* opens Settings on a failure, from whichever screen is open then."""

    def _failed() -> None:
        # A locked surface takes no menu; the log has the failure.
        if is_surface_locked(app):
            return
        close_all_screens(app)
        unsaved()

    app._config_writer.put_fields(app, *names, on_failure=_failed)


def save_source_pick(app: OpenFollowApp, field: str, value: str) -> None:
    """Save a source picked on screen; its input is connecting to it already, so the reload swaps nothing."""
    setattr(app._config, field, value)
    source_type = app._config.video_source_type

    def _unsaved() -> None:
        _report_unsaved(app, f"The {_input_display_name(source_type)} source", "pick it again")

    _save_picked(app, field, unsaved=_unsaved)


def _input_display_name(source_type: str) -> str:
    from openfollow.video.inputs import get_input_class

    cls = get_input_class(source_type)
    return cls.display_name if cls else source_type


def _input_declares(source_type: str, field: str) -> bool:
    from openfollow.video.inputs import get_input_class

    cls = get_input_class(source_type)
    return cls is not None and any(f.name == field for f in cls.config_fields())


def _save_for_input_not_running(app: OpenFollowApp, field: str, value: str, label: str, again: str) -> None:
    """Save a plain edit whose input a reload replaced while the editor was open; nothing is swapped."""
    setattr(app._config, field, value)
    logger.info("Set %s to %r; its input is not running.", field, value)
    _save_picked(app, field, unsaved=lambda: _enter_unsaved_menu(app, f"{label} could not be saved.", again))


# ---------------------------------------------------------------------------
# On-device URL editor
# ---------------------------------------------------------------------------


def enter_url_editor(
    app: OpenFollowApp,
    *,
    banner: str = "",
    source_type: str = "",
) -> None:
    """Open the on-device text editor for a video input's URL field.

    ``source_type`` names the input when it is not the one running: the
    auto-chain from a source switch that needs a URL first. It stays out of
    ``app._config`` until a confirm brings it up. A plain edit holds none, so
    its confirm never brings back an input a reload replaced meanwhile.
    """
    field = _first_video_text_field(source_type or app._config.video_source_type)
    if field is None:
        return
    name, label = field
    app._url_editor_active = True
    app._url_editor_field_name = name
    app._url_editor_field_label = label
    app._url_editor_value = str(getattr(app._config, name, ""))
    app._url_editor_banner = banner
    app._url_editor_source_type = source_type


def exit_url_editor(app: OpenFollowApp) -> None:
    app._url_editor_active = False
    app._url_editor_field_name = ""
    app._url_editor_field_label = ""
    app._url_editor_value = ""
    app._url_editor_banner = ""
    app._url_editor_source_type = ""


def cancel_url_editor(app: OpenFollowApp) -> None:
    """Close the editor and discard any in-progress edits."""
    exit_url_editor(app)
    _back_to_settings(app)


def confirm_url_editor(app: OpenFollowApp) -> None:
    """Live-apply the typed value, persist it once it runs, and close the editor.

    On the auto-chain path (the editor's input is not the running one) a
    successful swap completes the operator's "switch to RTSP with this URL" in
    one step. A failed swap leaves the running input and its config as they
    were and lands in the Settings menu with a banner; the typed value is still
    kept for the input that could not start, where it drives nothing. A plain
    edit whose input a reload replaced while it was open is saved for that
    input, without a swap.
    """
    if not app._url_editor_field_name:
        exit_url_editor(app)
        return
    field = app._url_editor_field_name
    label = app._url_editor_field_label
    new_value = app._url_editor_value
    if not app._url_editor_source_type and not _input_declares(app._config.video_source_type, field):
        exit_url_editor(app)
        _save_for_input_not_running(app, field, new_value, label, "enter it again")
        return
    source_type = app._url_editor_source_type or app._config.video_source_type
    switching = source_type != app._config.video_source_type

    # Always rebuild the pipeline on confirm. Re-selecting the active
    # source (same type, unchanged URL) is the operator's "reconnect
    # now" gesture: the same-type path skips swap_video in
    # confirm_source_type_selection, so without rebuilding here a dead
    # RTSP/SRT pipeline stayed stuck until the operator bounced through
    # another source type.
    candidate = replace(app._config, video_source_type=source_type)
    setattr(candidate, field, new_value)
    try:
        app._runtime_services.swap_video(candidate)
    except Exception as error:  # noqa: BLE001
        if switching:
            setattr(app._config, field, new_value)
            app._config_writer.put_fields(app, field)
        logger.warning(
            "URL editor: swap to %r with %s=%r failed: %s – keeping %r.",
            source_type,
            field,
            new_value,
            error,
            app._config.video_source_type,
        )
        target = _input_display_name(source_type)
        exit_url_editor(app)
        app._enter_settings_menu(
            banner=f"Couldn't switch to {target}: {error}.",
            action=f"Configure {label} in the web UI, then try again.",
        )
        return
    setattr(app._config, field, new_value)
    app._config.video_source_type = source_type
    logger.info("Set %s to %r", field, new_value)
    exit_url_editor(app)
    what, again = (_input_display_name(source_type), "switch again") if switching else (label, "enter it again")
    names = (field, "video_source_type") if switching else (field,)
    _save_picked(app, *names, unsaved=lambda: _report_unsaved(app, what, again))


def process_url_editor_input(app: OpenFollowApp) -> None:
    """Gamepad poll for the URL editor – Cancel backs out so a
    gamepad-only operator isn't stranded inside the dialog."""
    input_manager = app._input_manager
    if input_manager is None:
        return
    try:
        inp = input_manager.gamepad_handler.read_settings_menu_input()
    except Exception as exc:  # noqa: BLE001
        logger.warning("URL editor gamepad input error: %s", exc)
        return
    if inp.cancel_pressed:
        cancel_url_editor(app)


def handle_url_editor_key(app: OpenFollowApp, key: str) -> None:
    """Process a single key press inside the URL editor.

    Single-char keys append to the buffer; ``Backspace`` deletes the
    last char; ``Enter`` confirms; ``Escape`` cancels. Modifier keys
    (Shift, Control, Meta, Alt) and unknown multi-char names like
    ``ArrowUp`` are silently dropped – they have no editor semantics
    and would otherwise insert noise into the URL.
    """
    if key == "Escape":
        cancel_url_editor(app)
    elif key == "Enter":
        app._confirm_url_editor()
    elif key == "Backspace":
        app._url_editor_value = app._url_editor_value[:-1]
    elif len(key) == 1 and key.isprintable():
        app._url_editor_value += key


# ---------------------------------------------------------------------------
# On-device field-choice picker (enum-style replacement for URL editor)
# ---------------------------------------------------------------------------


def enter_field_choice_picker(
    app: OpenFollowApp,
    *,
    source_type: str = "",
) -> None:
    """Open the on-device list picker for a video input's first
    choices-bearing string field.

    ``source_type`` mirrors :func:`enter_url_editor`: the input when it is not
    the one running, kept out of ``app._config`` until a confirm brings it up,
    and none for a plain edit.
    """
    field = _first_video_choice_field(source_type or app._config.video_source_type)
    if field is None:
        return
    name, label, choices = field
    current = str(getattr(app._config, name, ""))
    items = [display for _value, display in choices]
    selected_idx = 0
    for i, (value, _display) in enumerate(choices):
        if value == current:
            selected_idx = i
            break
    app._field_choice_active = True
    app._field_choice_field_name = name
    app._field_choice_field_label = label
    app._field_choice_options = list(choices)
    app._field_choice_items = items
    app._field_choice_selected_index = selected_idx
    app._field_choice_source_type = source_type


def exit_field_choice_picker(app: OpenFollowApp) -> None:
    app._field_choice_active = False
    app._field_choice_field_name = ""
    app._field_choice_field_label = ""
    app._field_choice_options = []
    app._field_choice_items = []
    app._field_choice_selected_index = 0
    app._field_choice_source_type = ""


def cancel_field_choice_picker(app: OpenFollowApp) -> None:
    """Close the picker and discard the selection."""
    exit_field_choice_picker(app)
    _back_to_settings(app)


def confirm_field_choice_picker(app: OpenFollowApp) -> None:
    """Live-apply the selected value, persist it once it runs, and close the picker.

    ``swap_video`` runs on every confirm, not just the auto-chain path – the
    operator's intent is "show me this value NOW", whether they reached the
    picker by changing source type or by editing the value on the running
    input. A failed swap leaves the running input and its config as they were
    and lands in the Settings menu with a banner; on the auto-chain path the
    chosen value is still kept for the input that could not start. A plain pick
    for an input a reload replaced is saved without a swap, as in
    :func:`confirm_url_editor`.
    """
    if not app._field_choice_field_name or not app._field_choice_options:
        exit_field_choice_picker(app)
        return
    idx = max(0, min(app._field_choice_selected_index, len(app._field_choice_options) - 1))
    value, _display = app._field_choice_options[idx]
    field_name = app._field_choice_field_name
    label = app._field_choice_field_label
    if not app._field_choice_source_type and not _input_declares(app._config.video_source_type, field_name):
        exit_field_choice_picker(app)
        _save_for_input_not_running(app, field_name, value, label, "pick it again")
        return
    source_type = app._field_choice_source_type or app._config.video_source_type
    switching = source_type != app._config.video_source_type

    candidate = replace(app._config, video_source_type=source_type)
    setattr(candidate, field_name, value)
    try:
        app._runtime_services.swap_video(candidate)
    except Exception as error:  # noqa: BLE001
        if switching:
            setattr(app._config, field_name, value)
            app._config_writer.put_fields(app, field_name)
            logger.warning(
                "Field-choice picker: swap to %r still failed: %s – keeping %r.",
                source_type,
                error,
                app._config.video_source_type,
            )
            target = _input_display_name(source_type)
            exit_field_choice_picker(app)
            app._enter_settings_menu(
                banner=f"Couldn't switch to {target}: {error}.",
                action=f"Configure {label} in the web UI, then try again.",
            )
            return
        logger.warning(
            "Field-choice picker: swap with %s=%r failed: %s – keeping %r.",
            field_name,
            value,
            error,
            getattr(app._config, field_name, None),
        )
        exit_field_choice_picker(app)
        app._enter_settings_menu(
            banner=f"Couldn't apply {label} = {value!r}: {error}.",
            action="Try a different value, or edit in the web UI.",
        )
        return
    setattr(app._config, field_name, value)
    app._config.video_source_type = source_type
    logger.info("Set %s to %r", field_name, value)
    exit_field_choice_picker(app)
    what, again = (_input_display_name(source_type), "switch again") if switching else (label, "pick it again")
    names = (field_name, "video_source_type") if switching else (field_name,)
    _save_picked(app, *names, unsaved=lambda: _report_unsaved(app, what, again))


def process_field_choice_picker_input(app: OpenFollowApp) -> None:
    """Read gamepad input for the field-choice picker."""
    input_manager = app._input_manager
    if input_manager is None:
        return
    try:
        inp = input_manager.gamepad_handler.read_source_selection_input()
    except Exception as error:
        logger.warning("Field-choice picker input error: %s", error)
        return
    if not app._field_choice_items:
        if inp.cancel_pressed:
            cancel_field_choice_picker(app)
        return
    if inp.up_pressed:
        app._field_choice_selected_index = max(
            0,
            app._field_choice_selected_index - 1,
        )
    if inp.down_pressed:
        app._field_choice_selected_index = min(
            len(app._field_choice_items) - 1,
            app._field_choice_selected_index + 1,
        )
    if inp.confirm_pressed:
        confirm_field_choice_picker(app)
    elif inp.cancel_pressed:
        cancel_field_choice_picker(app)


# ---------------------------------------------------------------------------
# Startup video-connect banner
# ---------------------------------------------------------------------------


def _video_disconnect_banner_text(app: OpenFollowApp) -> str:
    """Compose the Settings-menu banner that replaces the old "No
    Signal" overlay.

    The Settings menu's red-bordered error box renders this with bold
    body text and greedy word-wrap (no ellipsis truncation), so a long
    message stays readable.

    The reconnect count is deliberately absent, as it is in the web
    boxes: it changes on every attempt, and a figure that moves on a
    projected screen draws the eye without telling an operator
    anything they can act on.
    """
    source_type = app._config.video_source_type
    receiver = app._video_receiver
    status = getattr(receiver, "status_marker", None) if receiver else None
    source_label = (getattr(status, "source_name", "") if status else "") or ""
    error = (getattr(status, "error_message", "") if status else "") or ""
    failure = getattr(status, "failure", VideoFailure.NONE) if status else VideoFailure.NONE

    kind = getattr(receiver, "source_kind", SourceKind.REMOTE)
    # The sentence already names the source, so a "Video source (rtsp) is not
    # available - <url>" headline above it only repeated the address. With no
    # classification the pipeline's own wording is all there is, and it stands
    # in for the sentence rather than sitting beside it.
    if failure not in (VideoFailure.NONE, VideoFailure.UNKNOWN):
        return failure_sentence(failure, where=source_label, kind=kind, simple=is_simple_mode(app._config))
    if error:
        return error
    label = f" – {source_label}" if source_label else ""
    return f"Video source ({source_type}) is not available{label}."


def _video_disconnect_action(app: OpenFollowApp) -> str:
    """The video failure's one next step, drawn under its banner."""
    receiver = app._video_receiver
    failure = getattr(getattr(receiver, "status_marker", None), "failure", VideoFailure.NONE)
    kind = getattr(receiver, "source_kind", SourceKind.REMOTE)
    return failure_action(failure, kind=kind, simple=is_simple_mode(app._config))


def other_screen_open(app: OpenFollowApp) -> bool:
    """A screen other than the Settings menu is open, which a menu opened by itself would cover."""
    receiver = getattr(app, "_video_receiver", None)
    return bool(
        getattr(app, "_about_active", False)
        or getattr(receiver, "source_selection_active", False)
        or app._source_type_selection_active
        or app._url_editor_active
        or app._field_choice_active
        or app._browser_active
        or app._button_detection is not None
        or getattr(app, "_pi_network_active", False)
        or getattr(app, "_media_picker_active", False)
        or getattr(app, "_media_export_active", False)
    )


def check_video_disconnect_banner(app: OpenFollowApp) -> None:
    """Startup-only Settings-menu auto-open for a video source that
    never comes up. Replaces the standalone "No Signal" overlay;
    mid-stream auto-open is intentionally not surfaced.

    Behaviour:

    * The network start arms ``_video_disconnect_deadline``. If the
      receiver is still disconnected when the deadline passes – i.e.
      the source never produced a frame, usually a misconfiguration
      the pipeline's self-healing cannot fix – the Settings menu opens.
      The banner string is passed via ``_enter_settings_menu(banner=...)``
      and rendered inside the menu's red-bordered error box
      (word-wrapped, bold body), NOT as the modal subtitle.
    * Mid-stream disconnects are intentionally NOT surfaced. Once a
      feed has connected, the video pipeline self-heals transient
      drops; auto-opening the menu on every drop left it stuck open
      after the feed recovered. ``_video_was_connected`` latches True
      on the first connect and is never cleared, permanently disabling
      the auto-open for the rest of the session. The operator can
      always open Settings manually for recovery.
    * Once the banner fires, ``_video_disconnect_banner_shown`` latches,
      preventing per-frame menu re-opens after the operator dismisses
      it.
    * Defers to any modal already open.
    """
    receiver = app._video_receiver
    if receiver is None:
        return

    if receiver.connected:
        # First successful connect permanently disables the startup
        # prompt – from here video recovery is the pipeline's job
        # (self-healing), not an auto-opened menu.
        app._video_was_connected = True
        app._video_disconnect_deadline = float("inf")
        # Close the menu we auto-opened for the dead source, now video is back.
        if app._video_disconnect_menu_open and app._settings_menu_active:
            app._exit_settings_menu()
        return

    # Our auto-opened menu is up but the source is still down: refresh its
    # banner from current state so a stale source name can't linger.
    if app._video_disconnect_menu_open and app._settings_menu_active:
        app._settings_menu_banner = _video_disconnect_banner_text(app)
        app._settings_menu_banner_action = _video_disconnect_action(app)
        return

    # Disconnected. Only the startup case (never connected) auto-opens;
    # a drop after a successful connect is left to self-healing.
    if app._video_was_connected:
        return
    if app._video_disconnect_banner_shown or is_surface_locked(app):
        return
    if time.monotonic() < app._video_disconnect_deadline:
        return
    if app._settings_menu_active or other_screen_open(app):
        return

    app._video_disconnect_banner_shown = True
    app._video_disconnect_menu_open = True
    logger.warning(
        "Video source %r never connected after startup – opening Settings.",
        app._config.video_source_type,
    )
    app._enter_settings_menu(banner=_video_disconnect_banner_text(app), action=_video_disconnect_action(app))


# Grace period between startup and the Settings-menu auto-open when
# the video source never connects. Armed once by the network start; only
# the startup case fires (mid-stream disconnects are left to the
# pipeline's self-healing).
VIDEO_DISCONNECT_BANNER_DELAY: float = 5.0


# ---------------------------------------------------------------------------
# Embedded browser overlay
# ---------------------------------------------------------------------------


def enter_browser(app: OpenFollowApp) -> None:
    """Mount the embedded WebKit browser as a fullscreen overlay.

    Loads ``http://127.0.0.1:<web_port>/`` so the operator can reach
    the running web UI from the device itself when no other host on
    the LAN can – the canonical recovery path for kiosk / isolated-Pi
    installs.

    Hides the ``gtksink`` widget for the duration of the overlay. On
    Linux ``gtksink`` paints into a native X11/Wayland subsurface that
    GTK's overlay compositor doesn't occlude, so an unhidden video
    layer keeps blitting frames over the WebView's region and produces
    striped / flickering corruption on first paint. The pipeline state
    is left untouched (decoder keeps running into a hidden widget);
    ``exit_browser`` restores visibility without a resume cycle.
    """
    from openfollow.runtime import webkit_browser

    if app._browser_active:
        return
    if not webkit_browser.AVAILABLE:
        logger.warning(
            "Cannot open embedded browser – WebKit2 not available: %s",
            webkit_browser.IMPORT_ERROR or "module not installed",
        )
        return
    if app._canvas is None:
        # The browser mounts onto the GTK canvas; without it there's
        # no surface to attach to. ``run()`` always wires the canvas
        # before any input dispatches, so this is a defensive guard
        # rather than a path the operator can hit normally.
        return
    url = webkit_browser.build_url(
        app._config,
        web_server=getattr(app, "_web_server", None),
    )
    overlay = webkit_browser.WebKitBrowserOverlay(
        url,
        on_close=app._exit_browser,
    )
    app._browser_overlay = overlay
    app._canvas.add_overlay_widget(overlay.widget)
    # Mark active once mounted so exit/cancel can always dismiss the overlay;
    # roll back if a later step raises.
    app._browser_active = True
    try:
        # Stash the sink widget so exit re-shows the same instance even if the
        # receiver later swaps sinks. ``None`` is the no-receiver startup path.
        receiver = getattr(app, "_video_receiver", None)
        sink_widget = receiver.get_sink_widget() if receiver is not None else None
        app._browser_hidden_sink = sink_widget
        if sink_widget is not None:
            sink_widget.hide()
    except Exception:
        logger.exception("Browser entry failed after mount – rolling back.")
        exit_browser(app)


def exit_browser(app: OpenFollowApp) -> None:
    """Tear down the embedded browser overlay if active.

    Re-opens the Settings menu so Esc inside the WebView lands the
    operator back on the recovery hub, matching the "Esc = back"
    behaviour of the other sub-screens. Re-shows the
    ``gtksink`` widget hidden by ``enter_browser`` so video returns.
    """
    if not app._browser_active:
        return
    overlay = app._browser_overlay
    if overlay is not None:
        if app._canvas is not None:
            app._canvas.remove_overlay_widget(overlay.widget)
        # Tear down the WebView's web process now, not at GC.
        overlay.close()
    sink_widget = app._browser_hidden_sink
    if sink_widget is not None:
        sink_widget.show()
    app._browser_hidden_sink = None
    app._browser_overlay = None
    app._browser_active = False
    _back_to_settings(app)


def process_browser_input(app: OpenFollowApp) -> None:
    """Poll the gamepad for a cancel press to dismiss the browser overlay.

    Gamepad-only operators have no Esc key path; the WebView's own
    ``key-press-event`` handler swallows Esc on hosts that have a
    keyboard but doesn't see any gamepad activity. Cancel-only:
    ``cancel_pressed`` from ``read_source_selection_input`` is the
    operator's mapped ``btn_menu_cancel`` (default ``B``).
    """
    input_manager = app._input_manager
    if input_manager is None:
        return
    try:
        inp = input_manager.gamepad_handler.read_source_selection_input()
        if inp.cancel_pressed:
            app._exit_browser()
    except Exception as error:  # noqa: BLE001
        logger.warning("Browser input error: %s", error)


def get_default_marker_position(app: OpenFollowApp) -> tuple[float, float, float]:
    cfg = app._config.marker
    return (cfg.default_pos_x, cfg.default_pos_y, cfg.default_pos_z)


# ---------------------------------------------------------------------------
# Button Detection Wizard
# ---------------------------------------------------------------------------


def _exclusive_mode_active(app: OpenFollowApp) -> bool:
    """True when a local modal / wizard owns the screen and input.

    Mirrors the full set ``process_input`` suspends marker control for –
    including the button-detection wizard, which consumes all input – so the
    GTK key/pointer handlers gate the same states as the polled path.
    """
    receiver = getattr(app, "_video_receiver", None)
    if receiver is not None and receiver.source_selection_active:
        return True
    return bool(
        getattr(getattr(app, "_input_manager", None), "pin_capture_active", False)
        or getattr(app, "_button_detection", None) is not None
        or getattr(app, "_settings_menu_active", False)
        or getattr(app, "_about_active", False)
        or getattr(app, "_media_picker_active", False)
        or getattr(app, "_media_export_active", False)
        or getattr(app, "_pi_network_field_edit_active", False)
        or getattr(app, "_pi_network_active", False)
        or getattr(app, "_source_type_selection_active", False)
        or getattr(app, "_field_choice_active", False)
        or getattr(app, "_url_editor_active", False)
        or getattr(app, "_browser_active", False)
    )


def enter_button_detection(app: OpenFollowApp) -> None:
    """Start the interactive button detection wizard."""
    from openfollow.input.button_detection import ButtonDetectionWizard

    if app._button_detection is not None:
        return
    # The web request is queued blindly; refuse when a local modal owns input.
    if _exclusive_mode_active(app) or is_surface_locked(app):
        logger.warning("Button detection request ignored – another mode is active.")
        return
    if app._input_manager is None or not app._input_manager.gamepad_handler.joysticks:
        logger.warning("No controller connected – cannot start button detection.")
        return
    app._button_detection = ButtonDetectionWizard(app=app)
    if app._web_server is not None:
        app._web_server.set_button_detection_active(True)


def _report_detection_ended(app: OpenFollowApp) -> None:
    """Let the web page show the mapping again: it reads the file, so not before the detected one is saved."""
    if app._web_server is not None:
        # A detection started since the save keeps the page waiting.
        app._web_server.set_button_detection_active(app._button_detection is not None)


def process_button_detection(app: OpenFollowApp) -> None:
    """Poll the wizard each frame; apply results when done."""
    wizard = app._button_detection
    if wizard is None:
        return
    # Wizard is only constructable via ``enter_button_detection``,
    # which itself early-returns when ``_input_manager`` is None or
    # has no joysticks (lines above). So a non-None wizard implies a
    # non-None input_manager – but mypy can't see that cross-function
    # invariant; narrow with a local for the strict gate.
    input_manager = app._input_manager
    if input_manager is None:
        return

    # Keyboard Escape cancels. ``KeyboardHandler.POLLED_KEYS`` stores
    # the named key as ``"Escape"`` (capitalised); the lowercase form
    # never appears, so the check must use the capitalised spelling
    # to match every other modal Escape handler in this module.
    keys = input_manager.keyboard_handler.keys
    if "Escape" in keys:
        wizard.cancel()
        app._button_detection = None
        if app._web_server is not None:
            app._web_server.set_button_detection_active(False)
        _back_to_settings(app)
        return

    wizard.poll()

    if wizard.is_done and wizard.results:
        detect_map = wizard.build_detection_map()
        for field_name, value in detect_map.items():
            setattr(app._config.controller, field_name, value)
        app._config.controller.button_raw_indices = wizard.build_raw_index_map()
        app._config.controller.swap_triggers = wizard.should_swap_triggers()
        app._config.controller.mapped_controller_name = wizard.controller_name
        app._config.controller.mapped_controller_guid = wizard.controller_guid
        app._config.controller.__post_init__()
        app._button_detection = None
        app._config_writer.put_fields(
            app,
            *(f"controller.{name}" for name in detect_map),
            "controller.button_raw_indices",
            "controller.swap_triggers",
            "controller.mapped_controller_name",
            "controller.mapped_controller_guid",
            what="the detected buttons",
            on_end=lambda: _report_detection_ended(app),
        )
        input_manager.gamepad_handler.apply_config()
        logger.info("Button detection map applied: %s", detect_map)
    # pragma: no branch – wizard is_done is the exhaustive elif over
    # the wizard-completion state; the False arm only fires while the
    # wizard is mid-poll, which is guarded by the early-return above.
    elif wizard.is_done:  # pragma: no branch
        # Cancelled with no results
        app._button_detection = None
        if app._web_server is not None:  # pragma: no branch
            app._web_server.set_button_detection_active(False)


def exit_button_detection(app: OpenFollowApp) -> None:
    """Cancel and close the button detection wizard."""
    if app._button_detection is not None:
        app._button_detection.cancel()
        app._button_detection = None
        if app._web_server is not None:
            app._web_server.set_button_detection_active(False)


# ---------------------------------------------------------------------------
# Pin here (Controller Slots)
# ---------------------------------------------------------------------------


def enter_slot_pin_capture(app: OpenFollowApp, index: int) -> bool:
    """Arm Pin here for slot ``index`` and prompt for the press on the Operator Screen."""
    manager = app._input_manager
    # The web request is queued blindly; a screen that owns input keeps it.
    if manager is None or _exclusive_mode_active(app) or is_surface_locked(app):
        logger.warning("Pin here for C%d ignored – another mode is active.", index + 1)
        return False
    if not manager.start_pin_capture(index):
        return False
    app._slot_pin_prompt = app._runtime_services._operator_message_store.add(
        f"Press a button on the controller for C{index + 1}",
        duration_s=CAPTURE_TIMEOUT_S,
        from_app=True,
    )
    return True


def process_slot_pin_capture(app: OpenFollowApp, manager: InputManager) -> None:
    """Advance an armed Pin here; Escape cancels. Saves the pins once one is made."""
    if "Escape" in manager.keyboard_handler.keys:
        result = manager.cancel_pin_capture()
    else:
        result = manager.poll_pin_capture()
    if result is not None:
        _end_slot_pin_capture(app, result.outcome == PINNED)


def exit_slot_pin_capture(app: OpenFollowApp) -> None:
    """Cancel an armed Pin here, from the web's Cancel."""
    manager = app._input_manager
    if manager is not None and manager.cancel_pin_capture() is not None:
        _end_slot_pin_capture(app, False)


def save_slot_pins(app: OpenFollowApp) -> None:
    """Write the slot table's pins to config.toml, and to the running config so the reload sees no change."""
    manager = app._input_manager
    if manager is None:
        return
    app._config.controller.slot_pins = manager.slot_pins()
    app._config_writer.put_fields(app, "controller.slot_pins")


def save_slot_markers(app: OpenFollowApp) -> None:
    """Write the running config's marker picks to config.toml."""
    app._config_writer.put_fields(app, "controller.slot_markers")


def _end_slot_pin_capture(app: OpenFollowApp, pinned: bool) -> None:
    if app._slot_pin_prompt is not None:
        app._runtime_services._operator_message_store.remove(app._slot_pin_prompt)
        app._slot_pin_prompt = None
    if pinned:
        save_slot_pins(app)
