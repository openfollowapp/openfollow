# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The Surface Lock on the frame loop: applying a change, and input while locked."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from openfollow.runtime.app_modes import (
    _exclusive_mode_active,
    _persist_config,
    close_all_screens,
    exit_slot_pin_capture,
)

if TYPE_CHECKING:
    from openfollow.app import OpenFollowApp

logger = logging.getLogger(__name__)


def apply_surface_lock_request(app: OpenFollowApp) -> None:
    """Apply the latest lock or unlock asked for since the last frame. Main loop only."""
    lock = getattr(app, "_surface_lock", None)
    if lock is None:
        return
    if app._input_manager is not None:
        app._input_manager.forward_osc_surface()
    request = lock.take_request()
    if request is not None:
        set_surface_lock(app, *request)


def set_surface_lock(app: OpenFollowApp, locked: bool, source: str) -> None:
    """Lock or unlock now, and keep it in config.toml. Main loop only."""
    if not app._surface_lock.apply(locked):
        return
    logger.info("Surface %s (%s).", "locked" if locked else "unlocked", source)
    if locked:
        _on_lock(app)
    else:
        _on_unlock(app)
    app._config.surface_locked = locked
    _persist_config(app, "surface_locked")


def _on_lock(app: OpenFollowApp) -> None:
    close_all_screens(app)
    app._marker_control_suspended = True
    manager = app._input_manager
    if manager is not None:
        exit_slot_pin_capture(app)
        manager.suspend_for_lock()


def _on_unlock(app: OpenFollowApp) -> None:
    # The keyboard swallows what is held through the gate; ``process_input`` clears the rest on its next frame.
    manager = app._input_manager
    if manager is not None:
        manager.resume_after_lock()


def process_locked_input(app: OpenFollowApp, dt: float) -> None:
    """One frame of input while locked: the network applies, local devices only unlock."""
    manager = app._input_manager
    if manager is None:
        return
    app._marker_control_suspended = True
    if manager.pin_capture_active:
        exit_slot_pin_capture(app)
    # A screen something else opened (a fallback picker, a failed swap) would hide the cover.
    if _exclusive_mode_active(app):
        close_all_screens(app)
    source = manager.update_locked(dt)
    if source is not None:
        set_surface_lock(app, False, source)
