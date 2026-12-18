# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
"""The Settings menu's restart and shutdown rows, and the confirmation each asks first."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from openfollow.runtime.station_power import FAILED, RESTART, SHUTDOWN, UPDATE_RUNNING, Refusal

if TYPE_CHECKING:
    from openfollow.app import OpenFollowApp

logger = logging.getLogger(__name__)

# Restarting OpenFollow alone; the station actions are station_power's.
APP = "app"

# Settings menu action -> what its confirmation does.
MENU_ACTIONS = {"restart": APP, "restart_station": RESTART, "shutdown_station": SHUTDOWN}


@dataclass(frozen=True)
class Confirm:
    title: str
    message: str
    action: str
    label: str


CONFIRMS = {
    APP: Confirm(
        "RESTART OPENFOLLOW?",
        "Video, tracking and every output stop until OpenFollow is back.",
        "",
        "Restart OpenFollow",
    ),
    RESTART: Confirm(
        "RESTART STATION?",
        "Video, tracking and every output stop until the station is back.",
        "This usually takes about a minute.",
        "Restart Station",
    ),
    SHUTDOWN: Confirm(
        "SHUT DOWN STATION?",
        "Video, tracking and every output stop. The station stays off.",
        "Restore power to start it again.",
        "Shut Down Station",
    ),
}
# The rows under the question; Cancel first, so the press that opened it cannot act.
CANCEL = 0
GO = 1


def offered(app: OpenFollowApp) -> frozenset[str]:
    """The station actions to list, as the startup probe found them; never probes."""
    power = getattr(getattr(app, "_runtime_services", None), "station_power", None)
    return power.offered if power is not None else frozenset()


def is_listed(app: OpenFollowApp, menu_action: str) -> bool:
    """False for a station action this station cannot take: the menu leaves it out."""
    target = MENU_ACTIONS.get(menu_action)
    return target in (None, APP) or target in getattr(app, "_settings_power_offered", frozenset())


def open_confirm(app: OpenFollowApp, menu_action: str) -> None:
    app._power_confirm = MENU_ACTIONS[menu_action]
    app._power_confirm_index = CANCEL


def close_confirm(app: OpenFollowApp) -> None:
    app._power_confirm = None


def confirming(app: OpenFollowApp) -> Confirm | None:
    target = getattr(app, "_power_confirm", None)
    return CONFIRMS[target] if target is not None else None


def move(app: OpenFollowApp) -> None:
    """Up or down: two rows, so either way flips the highlight."""
    app._power_confirm_index = GO if app._power_confirm_index == CANCEL else CANCEL


def choose(app: OpenFollowApp) -> None:
    """Confirm on the highlighted row: Cancel goes back to the menu, the other row acts."""
    from openfollow.runtime.app_modes import exit_settings_menu

    target = app._power_confirm
    if target is None:
        return
    close_confirm(app)
    if app._power_confirm_index == CANCEL:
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
