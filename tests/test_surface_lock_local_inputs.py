# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The keyboard and the 2D mouse while the surface is locked."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import openfollow.input.keyboard as keyboard_module
from openfollow.input.keyboard import FallbackKeyboardPoller, MacOSKeyboardPoller
from openfollow.input.mouse import MouseHandler
from openfollow.runtime import app_modes
from openfollow.surface_lock import SurfaceLock
from tests.test_input_keyboard_text_entry_gate import _app, _handler, _HardwarePoller, _recording_bus

pytestmark = pytest.mark.unit


@pytest.fixture
def poller(monkeypatch: pytest.MonkeyPatch) -> _HardwarePoller:
    hardware = _HardwarePoller()
    monkeypatch.setattr(keyboard_module, "create_keyboard_poller", lambda: hardware)
    return hardware


def _locked_app(**state: object) -> SimpleNamespace:
    return _app(_surface_lock=SurfaceLock(True), **state)


# -- Keyboard ------------------------------------------------------------------


def test_a_locked_keyboard_holds_no_key_and_presses_nothing(poller: _HardwarePoller) -> None:
    app = _locked_app(_selected_id=1)
    app.get_marker_move_speed = lambda _marker_id: 1.0
    bus, events = _recording_bus()
    handler = _handler(app, bus)
    poller.held = {"m", "w", "Enter"}
    handler.poll_discrete_keys()
    assert handler.keys == set()
    assert handler.consume_key_presses() == []
    assert handler.update(0.016) is None
    assert events == []


def test_keys_held_through_an_unlock_press_nothing(poller: _HardwarePoller) -> None:
    app = _locked_app()
    bus, events = _recording_bus()
    handler = _handler(app, bus)
    poller.held = {"a", "b", "Enter"}
    handler.poll_discrete_keys()
    app._surface_lock.apply(False)
    handler.poll_discrete_keys()
    assert handler.consume_key_presses() == []
    assert events == []
    # Pressed again after letting go, the key is the operator's.
    poller.held = set()
    handler.poll_discrete_keys()
    poller.held = {"Enter"}
    handler.poll_discrete_keys()
    assert handler.consume_key_presses() == ["Enter"]


@pytest.mark.parametrize(("held", "count"), [(set(), 0), ({"a"}, 1), ({"b", "w"}, 1), ({"a", "b"}, 2)])
def test_the_unlock_keys_are_read_past_the_lock(poller: _HardwarePoller, held: set[str], count: int) -> None:
    handler = _handler(_locked_app())
    poller.held = held
    assert handler.unlock_keys_held() == count


class _QuartzPoller(MacOSKeyboardPoller):
    """Quartz as the station sees it: every app's keys."""

    def __init__(self) -> None:
        self.held: set[str] = set()

    def is_available(self) -> bool:
        return True

    def is_key_pressed(self, key: str) -> bool:
        return key in self.held


@pytest.mark.parametrize(("active", "count"), [(True, 2), (False, 0)])
def test_on_macos_only_keys_typed_into_openfollow_unlock(
    monkeypatch: pytest.MonkeyPatch, active: bool, count: int
) -> None:
    quartz = _QuartzPoller()
    monkeypatch.setattr(keyboard_module, "create_keyboard_poller", lambda: quartz)
    handler = _handler(_locked_app(_canvas=SimpleNamespace(is_active=lambda: active)))
    quartz.held = {"a", "b"}  # "ab" typed into a browser on the same Mac
    assert handler.unlock_keys_held() == count


def test_the_gtk_keyboard_is_locked_too(monkeypatch: pytest.MonkeyPatch) -> None:
    fallback = FallbackKeyboardPoller()
    monkeypatch.setattr(keyboard_module, "create_keyboard_poller", lambda: fallback)
    app = _locked_app()
    handler = _handler(app)
    fallback.on_key_down("w")
    handler.poll_discrete_keys()
    assert handler.keys == set()
    assert handler.consume_key_presses() == []
    assert handler.unlock_keys_held() == 0
    fallback.on_key_down("a")
    fallback.on_key_down("b")
    assert handler.unlock_keys_held() == 2
    app._surface_lock.apply(False)
    handler.poll_discrete_keys()
    assert handler.consume_key_presses() == []


def test_a_digit_selects_no_marker_while_locked(poller: _HardwarePoller) -> None:
    app = _locked_app(_controlled_ids=[10, 11], _selected_id=10, _config_parked=())
    app._normalize_key = app_modes.normalize_key
    _handler(app)
    app_modes.on_key_down(app, {"key": "2"})
    assert app._selected_id == 10


# -- 2D mouse ------------------------------------------------------------------


class _Mouse:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.handler = MouseHandler.__new__(MouseHandler)
        self.handler._locked_buttons = set()

    def on_pointer_down(self, *_a: object, **_kw: object) -> None:
        self.calls.append("down")

    def on_pointer_up(self, *_a: object, **_kw: object) -> None:
        self.calls.append("up")

    def on_pointer_move(self, *_a: object, **_kw: object) -> None:
        self.calls.append("move")

    def on_wheel(self, *_a: object, **_kw: object) -> None:
        self.calls.append("wheel")

    def note_locked_button(self, button: int, down: bool) -> None:
        self.handler.note_locked_button(button, down)

    @property
    def unlock_buttons_held(self) -> int:
        return self.handler.unlock_buttons_held


def _mouse_app(locked: bool) -> tuple[SimpleNamespace, _Mouse]:
    mouse = _Mouse()
    app = _app(_surface_lock=SurfaceLock(locked))
    app._config.controller.mouse_enabled = True
    app._input_manager = SimpleNamespace(mouse_handler=mouse)
    app._about_active = False
    return app, mouse


def _pointer(button: int) -> dict[str, object]:
    return {"x": 100.0, "y": 100.0, "button": button, "w": 1920, "h": 1080}


def test_the_mouse_reaches_no_marker_while_locked() -> None:
    app, mouse = _mouse_app(True)
    app_modes.on_pointer_down(app, _pointer(1))
    app_modes.on_pointer_move(app, _pointer(1))
    app_modes.on_pointer_up(app, _pointer(1))
    app_modes.on_wheel(app, {"dy": 1.0})
    assert mouse.calls == []


def test_the_mouse_buttons_are_counted_for_the_unlock_while_locked() -> None:
    app, mouse = _mouse_app(True)
    app_modes.on_pointer_down(app, _pointer(1))
    assert mouse.unlock_buttons_held == 1
    app_modes.on_pointer_down(app, _pointer(3))
    assert mouse.unlock_buttons_held == 2
    app_modes.on_pointer_down(app, _pointer(2))
    assert mouse.unlock_buttons_held == 2
    app_modes.on_pointer_up(app, _pointer(1))
    assert mouse.unlock_buttons_held == 1


def test_the_mouse_buttons_are_counted_while_a_screen_is_open() -> None:
    app, mouse = _mouse_app(True)
    app._settings_menu_active = True
    app_modes.on_pointer_down(app, _pointer(1))
    app_modes.on_pointer_down(app, _pointer(3))
    assert mouse.unlock_buttons_held == 2
    app_modes.on_pointer_up(app, _pointer(3))
    assert mouse.unlock_buttons_held == 1
    assert mouse.calls == []


@pytest.mark.parametrize(("owned", "held"), [(True, 1), (False, 0)])
def test_a_click_into_another_app_is_not_counted(owned: bool, held: int) -> None:
    app, mouse = _mouse_app(True)
    app._canvas = SimpleNamespace(owns_presses=lambda: owned)
    app_modes.on_pointer_down(app, _pointer(1))
    assert mouse.unlock_buttons_held == held


def test_the_mouse_works_once_unlocked() -> None:
    app, mouse = _mouse_app(False)
    app_modes.on_pointer_down(app, _pointer(1))
    app_modes.on_wheel(app, {"dy": 1.0})
    assert mouse.calls == ["down", "wheel"]
