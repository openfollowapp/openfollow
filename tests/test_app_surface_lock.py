# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The Surface Lock on the frame loop: applying a change, the Settings row, input while locked."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openfollow.configuration import AppConfig, load_config, save_config
from openfollow.runtime import app_modes
from openfollow.runtime.app_surface_lock import apply_surface_lock_request, process_locked_input, set_surface_lock
from openfollow.runtime.config_writer import ConfigWriter
from openfollow.surface_lock import SOURCE_GAMEPAD, SOURCE_MENU, SOURCE_WEB, SurfaceLock

pytestmark = pytest.mark.unit


class _Manager:
    def __init__(self) -> None:
        self.released = 0
        self.resumed = 0
        self.locked_frames = 0
        self.updates = 0
        self.unlock_with: str | None = None
        self.capturing = False
        self.cancelled = 0
        self.keyboard_handler = SimpleNamespace(keys=set(), clear=lambda: None)
        self.control_frame = SimpleNamespace(release_all=lambda: None)

    def suspend_for_lock(self) -> None:
        self.released += 1

    def forward_osc_surface(self) -> None:
        pass

    @property
    def pin_capture_active(self) -> bool:
        return self.capturing

    def cancel_pin_capture(self) -> Any:
        if not self.capturing:
            return None
        self.capturing = False
        self.cancelled += 1
        return SimpleNamespace(outcome="cancelled")

    def resume_after_lock(self) -> None:
        self.resumed += 1

    def update_locked(self, _dt: float) -> str | None:
        self.locked_frames += 1
        return self.unlock_with

    def update(self, _dt: float) -> Any:
        self.updates += 1
        raise AssertionError("no local input while locked")


def _app(tmp_path: Path, *, locked: bool = False) -> SimpleNamespace:
    path = tmp_path / "config.toml"
    config = AppConfig()
    config.surface_locked = locked
    save_config(config, str(path))
    return SimpleNamespace(
        _config=config,
        _config_path=str(path),
        _config_writer=ConfigWriter(),
        _surface_lock=SurfaceLock(locked),
        _input_manager=_Manager(),
        _settings_menu_active=False,
        _settings_menu_banner="",
        _settings_menu_banner_action="",
        _video_disconnect_menu_open=False,
        _button_detection=None,
        _marker_control_suspended=False,
    )


def _on_disk(app: SimpleNamespace) -> bool:
    return load_config(app._config_path).surface_locked


def test_a_lock_request_applies_on_the_next_frame(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    app = _app(tmp_path)
    app._settings_menu_active = True
    app._surface_lock.request(True, SOURCE_WEB)
    with caplog.at_level(logging.INFO):
        apply_surface_lock_request(app)
    assert app._surface_lock.locked is True
    assert app._settings_menu_active is False
    assert app._input_manager.released == 1
    assert app._marker_control_suspended is True
    assert app._config.surface_locked is True
    assert _on_disk(app) is True
    assert "Surface locked (web UI)." in caplog.messages


def test_a_lock_cancels_an_armed_pin_capture(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app._input_manager.capturing = True
    app._slot_pin_prompt = None
    set_surface_lock(app, True, SOURCE_WEB)
    assert app._input_manager.cancelled == 1


def test_an_unlock_spends_what_is_held_and_is_saved(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    app = _app(tmp_path, locked=True)
    with caplog.at_level(logging.INFO):
        set_surface_lock(app, False, SOURCE_GAMEPAD)
    assert app._surface_lock.locked is False
    assert app._input_manager.resumed == 1
    assert _on_disk(app) is False
    assert "Surface unlocked (gamepad A + B)." in caplog.messages


def test_a_request_for_the_state_already_held_changes_nothing(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    app = _app(tmp_path, locked=True)
    app._config.surface_locked = False  # would be written if the request were applied
    app._surface_lock.request(True, SOURCE_WEB)
    with caplog.at_level(logging.INFO):
        apply_surface_lock_request(app)
    assert _on_disk(app) is True
    assert app._config.surface_locked is False
    assert not [m for m in caplog.messages if m.startswith("Surface")]


def test_an_osc_lock_applies_on_the_frame_it_is_read(tmp_path: Path) -> None:
    """Read every frame, so a menu that keeps the rest of input from running does not hold it back."""
    app = _app(tmp_path)
    app._video_receiver = None
    app._settings_menu_active = True
    app._input_manager.forward_osc_surface = lambda: app._surface_lock.request(True, SOURCE_WEB)
    apply_surface_lock_request(app)
    assert app._surface_lock.locked is True


def test_no_request_does_nothing(tmp_path: Path) -> None:
    app = _app(tmp_path)
    apply_surface_lock_request(app)
    assert app._surface_lock.locked is False
    apply_surface_lock_request(SimpleNamespace())  # an app without a lock


def test_a_failed_save_still_locks(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    app = _app(tmp_path)
    app._config_path = str(tmp_path / "missing" / "config.toml")
    with caplog.at_level(logging.ERROR):
        set_surface_lock(app, True, SOURCE_WEB)
    assert app._surface_lock.locked is True
    assert any("surface_locked" in m for m in caplog.messages)


def test_locked_input_reads_only_the_unlock(tmp_path: Path) -> None:
    app = _app(tmp_path, locked=True)
    app_modes.process_input(app, 0.016)
    assert app._input_manager.locked_frames == 1
    assert app._input_manager.updates == 0
    assert app._marker_control_suspended is True


def test_an_unlock_gesture_unlocks(tmp_path: Path) -> None:
    app = _app(tmp_path, locked=True)
    app._input_manager.unlock_with = SOURCE_GAMEPAD
    process_locked_input(app, 0.016)
    assert app._surface_lock.locked is False
    assert _on_disk(app) is False


def test_a_pin_capture_started_while_locked_is_cancelled(tmp_path: Path) -> None:
    app = _app(tmp_path, locked=True)
    app._input_manager.capturing = True
    app._slot_pin_prompt = None
    process_locked_input(app, 0.016)
    assert app._input_manager.cancelled == 1


def test_a_screen_opened_while_locked_is_closed(tmp_path: Path) -> None:
    """A screen something else opened would hide the cover and take the mouse unlock."""
    app = _app(tmp_path, locked=True)
    app._video_receiver = None
    app._settings_menu_active = True
    process_locked_input(app, 0.016)
    assert app._settings_menu_active is False


def test_a_station_without_input_devices_locks_and_unlocks(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app._input_manager = None
    app._video_receiver = None
    set_surface_lock(app, True, SOURCE_WEB)
    assert app._surface_lock.locked is True
    set_surface_lock(app, False, SOURCE_WEB)
    assert app._surface_lock.locked is False
    assert _on_disk(app) is False


def test_a_station_without_input_devices_applies_a_web_lock(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app._input_manager = None
    app._video_receiver = None
    app._surface_lock.request(True, SOURCE_WEB)
    apply_surface_lock_request(app)
    assert app._surface_lock.locked is True
    assert _on_disk(app) is True


def test_locked_input_without_a_manager_does_nothing(tmp_path: Path) -> None:
    app = _app(tmp_path, locked=True)
    app._input_manager = None
    process_locked_input(app, 0.016)
    assert app._surface_lock.locked is True


def test_the_settings_row_locks_at_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    app = _app(tmp_path)
    app._video_receiver = None
    app._input_manager.gamepad_handler = SimpleNamespace(joysticks={})
    app_modes.enter_settings_menu(app)
    app._settings_menu_index = 0
    with caplog.at_level(logging.INFO):
        app_modes._settings_menu_confirm(app)
    assert app._surface_lock.locked is True
    assert app._settings_menu_active is False
    assert "Surface locked (Settings menu)." in caplog.messages
    assert SOURCE_MENU == "Settings menu"
