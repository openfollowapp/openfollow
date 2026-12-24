# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""InputManager while the surface is locked: OSC applies, local devices only unlock."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import openfollow.input.input_manager as input_manager_module
from openfollow.input.gamepad import GamepadUpdate
from openfollow.input.input_manager import InputManager
from openfollow.surface_lock import (
    SOURCE_GAMEPAD,
    SOURCE_KEYBOARD,
    SOURCE_MOUSE,
    SOURCE_MOUSE3D,
    SOURCE_OSC,
    UNLOCK_HOLD_S,
    SurfaceLock,
)
from tests.test_input_manager import _DummyApp, _FakeGamepadHandler, _FakeKeyboardHandler, _reset_fake_handlers

pytestmark = pytest.mark.integration

__all__ = ["_reset_fake_handlers"]


class _Clock:
    def __init__(self) -> None:
        self.now = 50.0

    def __call__(self) -> float:
        return self.now


class _LockPad(_FakeGamepadHandler):
    combo: dict[int, int] = {}

    def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        super().__init__(*args, **kwargs)
        self.updates = 0
        self.resumed = 0

    def update(self, dt: float) -> GamepadUpdate:
        self.updates += 1
        return super().update(dt)

    def unlock_combo(self) -> dict[int, int]:
        return dict(self.combo)

    def resume_after_lock(self) -> None:
        self.resumed += 1


class _LockKeyboard(_FakeKeyboardHandler):
    held = 0

    def unlock_keys_held(self) -> int:
        return self.held


class _Osc:
    def __init__(self) -> None:
        self.surface: bool | None = None
        self.updates: dict[int, dict[str, float]] = {}
        self.parks: list[tuple[int | None, bool]] = []

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def flush_parks(self) -> list[tuple[int | None, bool]]:
        parks, self.parks = self.parks, []
        return parks

    def flush_profiles(self) -> list[tuple[int | None, str]]:
        return []

    def flush_surface(self) -> bool | None:
        surface, self.surface = self.surface, None
        return surface

    def flush_updates(self) -> dict[int, dict[str, float]]:
        updates, self.updates = self.updates, {}
        return updates


@pytest.fixture
def station(monkeypatch: pytest.MonkeyPatch) -> tuple[_DummyApp, InputManager, _Osc, _Clock]:
    monkeypatch.setattr(input_manager_module, "KeyboardHandler", _LockKeyboard)
    monkeypatch.setattr(input_manager_module, "GamepadHandler", _LockPad)
    _LockPad.combo = {}
    _LockKeyboard.held = 0
    app = _DummyApp()
    clock = _Clock()
    app._surface_lock = SurfaceLock(True, clock=clock)
    manager = InputManager(app)
    osc = _Osc()
    manager.osc_handler = osc
    return app, manager, osc, clock


def test_osc_positions_still_apply_while_locked(station) -> None:  # noqa: ANN001
    app, manager, osc, _clock = station
    osc.updates = {10: {"x": 1.0, "y": 2.0, "z": 3.0}}
    manager.update_locked(0.016)
    assert app._server.get_marker(10).pos == pytest.approx((1.0, 2.0, 3.0))


def test_osc_drives_a_marker_under_an_open_menu_and_a_pad_does_not(station) -> None:  # noqa: ANN001
    app, manager, osc, _clock = station
    osc.parks = [(10, True)]
    osc.updates = {10: {"x": 1.0, "y": 2.0, "z": 3.0}}
    manager.apply_osc()
    assert app._server.get_marker(10).pos == pytest.approx((1.0, 2.0, 3.0))
    assert app._parked_ids == {10}
    assert manager.gamepad_handler.updates == 0


@pytest.mark.parametrize("surface", [True, False])
def test_an_osc_lock_or_unlock_is_handed_to_the_surface_lock(station, surface: bool) -> None:  # noqa: ANN001
    app, manager, osc, _clock = station
    osc.surface = surface
    manager.forward_osc_surface()
    assert app._surface_lock.take_request() == (surface, SOURCE_OSC)
    manager.forward_osc_surface()
    assert app._surface_lock.take_request() is None


def test_a_failed_osc_surface_read_is_logged_and_asks_nothing(station) -> None:  # noqa: ANN001
    app, manager, osc, _clock = station

    def _boom() -> bool | None:
        raise RuntimeError("adapter gone")

    osc.flush_surface = _boom
    manager.forward_osc_surface()
    assert app._surface_lock.take_request() is None


def test_no_osc_listener_asks_nothing(station) -> None:  # noqa: ANN001
    app, manager, _osc, _clock = station
    manager.osc_handler = None
    manager.forward_osc_surface()
    assert app._surface_lock.take_request() is None


def test_no_gamepad_action_runs_while_locked(station) -> None:  # noqa: ANN001
    app, manager, _osc, _clock = station
    _FakeGamepadHandler.next_update = GamepadUpdate(movements={0: (1.0, 0.0, 0.0)}, resets={0})
    manager.update_locked(1.0)
    assert manager.gamepad_handler.updates == 0
    assert app._server.get_marker(10).pos == pytest.approx((0.0, 0.0, 0.0))


def test_a_pad_unlocks_with_both_buttons_after_letting_go(station) -> None:  # noqa: ANN001
    _app, manager, _osc, _clock = station
    _LockPad.combo = {0: 0}
    assert manager.update_locked(0.016) is None
    _LockPad.combo = {0: 2}
    assert manager.update_locked(0.016) == SOURCE_GAMEPAD


def test_switched_off_gamepads_cannot_unlock(station) -> None:  # noqa: ANN001
    app, manager, _osc, _clock = station
    app._config.controller.enabled = False
    _LockPad.combo = {0: 0}
    manager.update_locked(0.016)
    _LockPad.combo = {0: 2}
    assert manager.update_locked(0.016) is None


def test_the_keyboard_unlocks_and_a_switched_off_one_does_not(station) -> None:  # noqa: ANN001
    app, manager, _osc, _clock = station
    app._config.controller.keyboard_enabled = False
    manager.update_locked(0.016)
    _LockKeyboard.held = 2
    assert manager.update_locked(0.016) is None
    app._config.controller.keyboard_enabled = True
    _LockKeyboard.held = 0
    manager.update_locked(0.016)
    _LockKeyboard.held = 2
    assert manager.update_locked(0.016) == SOURCE_KEYBOARD


def test_the_mouse_unlocks_after_holding_both_buttons(station) -> None:  # noqa: ANN001
    app, manager, _osc, clock = station
    app._config.controller.mouse_enabled = True
    manager.update_locked(0.016)
    manager.mouse_handler.note_locked_button(1, True)
    manager.mouse_handler.note_locked_button(3, True)
    assert manager.update_locked(0.016) is None
    clock.now += UNLOCK_HOLD_S
    assert manager.update_locked(0.016) == SOURCE_MOUSE


def test_a_switched_off_mouse_cannot_unlock(station) -> None:  # noqa: ANN001
    app, manager, _osc, clock = station
    app._config.controller.mouse_enabled = False
    manager.update_locked(0.016)
    manager.mouse_handler.note_locked_button(1, True)
    manager.mouse_handler.note_locked_button(3, True)
    manager.update_locked(0.016)
    clock.now += UNLOCK_HOLD_S
    assert manager.update_locked(0.016) is None


def test_a_puck_unlocks_after_holding_both_buttons_and_its_presses_are_spent(station) -> None:  # noqa: ANN001
    app, manager, _osc, clock = station
    app._config.mouse3d.enabled = True
    taken: list[int] = []
    held = {5: frozenset()}
    manager.mouse3d_manager = SimpleNamespace(
        take_presses=lambda: taken.append(1) or {},
        held_buttons=lambda: dict(held),
        initial_scan_settled=lambda: True,
        connected_devices=dict,
        led_ids=frozenset,
    )
    manager.update_locked(0.016)
    held[5] = frozenset({0, 1, 4})
    manager.update_locked(0.016)
    clock.now += UNLOCK_HOLD_S
    assert manager.update_locked(0.016) == SOURCE_MOUSE3D
    assert len(taken) == 3


def test_a_switched_off_3d_mouse_cannot_unlock(station) -> None:  # noqa: ANN001
    _app, manager, _osc, clock = station
    held = {5: frozenset()}
    manager.mouse3d_manager = SimpleNamespace(
        take_presses=dict,
        held_buttons=lambda: dict(held),
        initial_scan_settled=lambda: True,
        connected_devices=dict,
        led_ids=frozenset,
    )
    manager.update_locked(0.016)
    held[5] = frozenset({0, 1})
    manager.update_locked(0.016)
    clock.now += UNLOCK_HOLD_S
    assert manager.update_locked(0.016) is None


def test_midi_hotplug_keeps_running_while_locked(station) -> None:  # noqa: ANN001
    app, manager, _osc, _clock = station
    polls: list[int] = []
    app._runtime_services._midi = SimpleNamespace(poll_hotplug=lambda: polls.append(1))
    manager.update_locked(0.016)
    assert polls == [1]


def test_resume_after_lock_spends_every_held_input(station) -> None:  # noqa: ANN001
    _app, manager, _osc, _clock = station
    taken: list[int] = []
    manager.mouse3d_manager = SimpleNamespace(take_presses=lambda: taken.append(1) or {})
    manager.mouse_handler.note_locked_button(1, True)
    manager.resume_after_lock()
    assert manager.gamepad_handler.resumed == 1
    assert taken == [1]
    assert manager.mouse_handler.unlock_buttons_held == 0


def test_a_pad_that_fails_to_read_does_not_stop_the_other_devices(station) -> None:  # noqa: ANN001
    _app, manager, _osc, _clock = station

    def _boom() -> dict[int, int]:
        raise RuntimeError("pad gone")

    manager.gamepad_handler.unlock_combo = _boom
    manager.update_locked(0.016)
    _LockKeyboard.held = 2
    assert manager.update_locked(0.016) == SOURCE_KEYBOARD


def test_a_failed_midi_hotplug_poll_is_logged_and_the_frame_goes_on(
    station,  # noqa: ANN001
    caplog: pytest.LogCaptureFixture,
) -> None:
    app, manager, osc, _clock = station

    def _boom() -> None:
        raise RuntimeError("midi gone")

    app._runtime_services = SimpleNamespace(_midi=SimpleNamespace(poll_hotplug=_boom))
    osc.updates = {10: {"x": 1.0, "y": 2.0, "z": 3.0}}
    with caplog.at_level("ERROR"):
        manager.update_locked(0.016)
    assert "MIDI hotplug poll failed this tick." in caplog.messages
    assert app._server.get_marker(10).pos == pytest.approx((1.0, 2.0, 3.0))


def test_osc_positions_wait_while_no_marker_is_controlled(station) -> None:  # noqa: ANN001
    app, manager, osc, _clock = station
    app._controlled_ids = []
    osc.updates = {10: {"x": 1.0, "y": 2.0, "z": 3.0}}
    manager.update_locked(0.016)
    assert osc.updates == {10: {"x": 1.0, "y": 2.0, "z": 3.0}}


def test_locking_lets_go_of_the_mouse_and_ends_what_the_trigger_bus_saw(station) -> None:  # noqa: ANN001
    _app, manager, _osc, _clock = station
    released: list[bool] = []
    manager.gamepad_handler.release_bus_presses = lambda: released.append(True)
    manager.mouse_handler.note_locked_button(1, True)
    manager.suspend_for_lock()
    assert released == [True]
    assert manager.mouse_handler.unlock_buttons_held == 0


def test_osc_recording_commands_are_handed_over_while_locked(station) -> None:  # noqa: ANN001
    _app, manager, osc, _clock = station
    osc.flush_recording = lambda: [True, False]
    assert manager.take_osc_recording() == [True, False]
    manager.osc_handler = None
    assert manager.take_osc_recording() == []


def test_a_failed_osc_recording_read_asks_nothing(station) -> None:  # noqa: ANN001
    _app, manager, osc, _clock = station

    def _boom() -> list[bool]:
        raise RuntimeError("adapter gone")

    osc.flush_recording = _boom
    assert manager.take_osc_recording() == []
