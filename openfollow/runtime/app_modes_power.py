# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
"""The Settings menu's Restart / Shut Down screen: each action starts when chosen, Cancel goes back."""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

from openfollow.runtime.station_power import FAILED, RESTART, SHUTDOWN, UPDATE_RUNNING, Refusal

if TYPE_CHECKING:
    from openfollow.app import OpenFollowApp

logger = logging.getLogger(__name__)

# Restarting OpenFollow alone; the station actions are station_power's.
APP = "app"

# The screen's action rows, in order; a station action is listed only where this station can take it.
ACTIONS = (("Restart OpenFollow", APP), ("Restart Station", RESTART), ("Shut Down Station", SHUTDOWN))
CANCEL = "Cancel"
MESSAGE = "An action starts as soon as it is chosen. Video, tracking and every output stop."
SHUTDOWN_NOTE = "After Shut Down Station, the station stays off until power is restored."


def offered(app: OpenFollowApp) -> frozenset[str]:
    """The station actions to list, as the startup probe found them; never probes."""
    power = getattr(getattr(app, "_runtime_services", None), "station_power", None)
    return power.offered if power is not None else frozenset()


def rows(app: OpenFollowApp) -> tuple[tuple[str, str | None], ...]:
    """``(label, action)`` per row, Cancel last with no action; fixed while the Settings menu is open."""
    listed: frozenset[str] = getattr(app, "_settings_power_offered", frozenset())
    return (*((label, action) for label, action in ACTIONS if action == APP or action in listed), (CANCEL, None))


def notice(app: OpenFollowApp) -> tuple[str, str]:
    """The caution above the rows: what every action stops, and what a shutdown leaves behind."""
    return MESSAGE, SHUTDOWN_NOTE if SHUTDOWN in getattr(app, "_settings_power_offered", frozenset()) else ""


def open_menu(app: OpenFollowApp) -> None:
    """Cancel highlighted, so the press that opened the screen cannot act."""
    app._power_menu = True
    app._power_menu_index = len(rows(app)) - 1


def close_menu(app: OpenFollowApp) -> None:
    app._power_menu = False


def is_open(app: OpenFollowApp) -> bool:
    return bool(getattr(app, "_power_menu", False))


def move(app: OpenFollowApp, step: int) -> None:
    app._power_menu_index = (app._power_menu_index + step) % len(rows(app))


def choose(app: OpenFollowApp) -> None:
    """Confirm on the highlighted row: Cancel goes back to the Settings menu, an action starts."""
    from openfollow.runtime.app_modes import exit_settings_menu

    _label, target = rows(app)[app._power_menu_index]
    close_menu(app)
    if target is None:
        return
    exit_settings_menu(app)
    if target == APP:
        if app._web_commands.is_update_busy():
            _report(app, UPDATE_RUNNING)
            return
        app._restart_app()
        return
    # It ends a recording through the main loop and waits on sudo: never on the frame clock.
    threading.Thread(target=_power_station, args=(app, target), daemon=True, name="StationPower").start()


def _power_station(app: OpenFollowApp, target: str) -> None:
    services = app._runtime_services
    try:
        refusal = services.power_station(target)
    except Exception:
        logger.exception("Station %s failed", target)
        refusal = Refusal(FAILED[target], "Details in Logs.")
    if refusal is not None:
        services._on_main_thread(lambda: _report(app, refusal))


def _report(app: OpenFollowApp, refusal: Refusal) -> None:
    """On the main loop: why nothing happened, in the Settings menu, unless the operator moved on."""
    from openfollow.runtime.app_modes import enter_settings_menu, other_screen_open
    from openfollow.surface_lock import is_surface_locked

    if is_surface_locked(app) or other_screen_open(app):
        logger.warning("Not shown on the Operator Screen: %s %s", refusal.error, refusal.action)
    elif app._settings_menu_active:
        app._settings_menu_banner = refusal.error
        app._settings_menu_banner_action = refusal.action
    else:
        enter_settings_menu(app, banner=refusal.error, action=refusal.action)
