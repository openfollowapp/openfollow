# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for :class:`GtkNativeSinkWindow` in ``openfollow.window``.

``GtkNativeSinkWindow`` wraps GTK 3 widgets behind a RenderCanvas-
compatible event API.  The constructor does ``Gtk.init(None)`` and
builds several real GTK widgets, so we inject fake ``gi`` and
``gi.repository`` modules into ``sys.modules`` before each test so:

 - ``import gi`` returns our stub
 - ``gi.require_version`` is a no-op
 - ``from gi.repository import Gdk, Gtk`` resolves to our fakes

The fakes are recording objects (properties, signal connections, event
masks) so tests can assert on event-handler wiring and still drive the
recorded callbacks directly for signal-dispatch tests.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from tests._fake_gtk import FakeGdkWindowState

pytestmark = pytest.mark.unit

# --------------------------------------------------------------------------- #
# Fake GTK / GDK widgets
# --------------------------------------------------------------------------- #


class FakeGdkEventMask:
    KEY_PRESS_MASK = 1
    KEY_RELEASE_MASK = 2
    SCROLL_MASK = 4
    SMOOTH_SCROLL_MASK = 8
    BUTTON_PRESS_MASK = 16
    BUTTON_RELEASE_MASK = 32
    POINTER_MOTION_MASK = 64


class FakeGdkScrollDirection:
    UP = "up"
    DOWN = "down"
    LEFT = "left"
    RIGHT = "right"
    SMOOTH = "smooth"


class FakeGdkModifierType:
    """Stand-in for ``Gdk.ModifierType`` bit-flags used in the Cmd+Q check.

    The window treats these as plain int flags (``mask_a | mask_b``,
    ``state & mask``), so int class attributes mirror real GDK semantics.
    Quartz maps Command to MOD2; some builds surface META instead.
    """

    SHIFT_MASK = 1 << 0
    CONTROL_MASK = 1 << 2
    MOD1_MASK = 1 << 3  # Option / Alt
    MOD2_MASK = 1 << 4  # Command on Quartz (NumLock on X11)
    META_MASK = 1 << 28
    BUTTON1_MASK = 256  # GDK_BUTTON1_MASK
    BUTTON2_MASK = 512
    BUTTON3_MASK = 1024
    BUTTON4_MASK = 2048
    BUTTON5_MASK = 4096


# Lookup table consulted by the fake ``Gdk.keyval_name``. Tests can
# prime this by calling ``set_keyval_mapping``.
_KEYVAL_TABLE: dict[int, str | None] = {}


def set_keyval_mapping(table: dict[int, str | None]) -> None:
    _KEYVAL_TABLE.clear()
    _KEYVAL_TABLE.update(table)


def fake_keyval_name(val: int) -> str | None:
    return _KEYVAL_TABLE.get(val)


class FakeGdkCursorType:
    """Stand-in for ``Gdk.CursorType`` enum members used as the legacy
    fallback when no named cursor is resolvable."""

    LEFT_PTR = "LEFT_PTR"
    BLANK_CURSOR = "BLANK_CURSOR"


class FakeGdkCursor:
    """Recorder for ``Gdk.Cursor.new_from_name`` so tests can assert
    which named cursor the window asks for when mounting an overlay.

    ``unavailable_names`` lets a test simulate a Pi without the
    adwaita-icon-theme installed: any name in that set returns None
    from ``new_from_name``, exercising the fallback chain.
    """

    name_calls: list[str] = []
    unavailable_names: set[str] = set()
    type_calls: list[Any] = []
    type_unavailable: bool = False

    def __init__(self, name: str) -> None:
        self.name = name

    @classmethod
    def new_from_name(cls, _display: Any, name: str) -> FakeGdkCursor | None:
        cls.name_calls.append(name)
        if name in cls.unavailable_names:
            return None
        return cls(name)

    @classmethod
    def new_for_display(cls, _display: Any, cursor_type: Any) -> FakeGdkCursor:
        cls.type_calls.append(cursor_type)
        if cls.type_unavailable:
            # Real GTK raises on a bogus enum value; simulate the same
            # so the helper exercises its final-warning branch.
            raise RuntimeError("no enum-based cursor available")
        return cls(str(cursor_type))


class FakeGdkSurface:
    """Stand-in for the realised ``Gdk.Window`` returned by
    ``Gtk.Window.get_window`` – exposes ``set_cursor`` so tests can
    inspect the pointer visibility transitions."""

    def __init__(self) -> None:
        self.cursor_calls: list[Any] = []
        self.state = 0

    def set_cursor(self, cursor: Any) -> None:
        self.cursor_calls.append(cursor)

    def get_state(self) -> int:
        return self.state


class FakeGdk:
    EventMask = FakeGdkEventMask
    ScrollDirection = FakeGdkScrollDirection
    ModifierType = FakeGdkModifierType
    WindowState = FakeGdkWindowState
    Cursor = FakeGdkCursor
    CursorType = FakeGdkCursorType
    ModifierType = FakeGdkModifierType

    @staticmethod
    def keyval_name(val: int) -> str | None:
        return fake_keyval_name(val)


class FakeAllocation:
    def __init__(self, width: int = 1920, height: int = 1080) -> None:
        self.width = width
        self.height = height


class FakeBox:
    def __init__(self, orientation: str = "vertical") -> None:
        self.orientation = orientation
        self.children: list[tuple[Any, bool, bool, int]] = []
        self._alloc_w = 0
        self._alloc_h = 0

    def pack_start(self, widget: Any, expand: bool, fill: bool, padding: int) -> None:
        self.children.append((widget, expand, fill, padding))

    def get_allocated_width(self) -> int:
        return self._alloc_w

    def get_allocated_height(self) -> int:
        return self._alloc_h


class FakeOverlay:
    def __init__(self) -> None:
        self._main_child: Any = None
        self._overlays: list[Any] = []
        self._pass_through: dict[int, bool] = {}
        self.queue_draw_calls = 0

    def queue_draw(self) -> None:
        self.queue_draw_calls += 1

    def add_overlay(self, widget: Any) -> None:
        self._overlays.append(widget)

    def set_overlay_pass_through(self, widget: Any, value: bool) -> None:
        self._pass_through[id(widget)] = value

    def add(self, widget: Any) -> None:
        self._main_child = widget
        if hasattr(widget, "_parent"):
            widget._parent = self

    def remove(self, widget: Any) -> None:
        if self._main_child is widget:
            self._main_child = None
        elif widget in self._overlays:
            self._overlays.remove(widget)
        if hasattr(widget, "_parent") and widget._parent is self:
            widget._parent = None

    def get_child(self) -> Any:
        return self._main_child


class FakeDrawingArea:
    def __init__(self) -> None:
        self._can_focus = True
        self._focus_on_click = True
        self.signals: list[tuple[str, Callable]] = []
        self.queue_draw_calls = 0
        self.allocation = FakeAllocation()

    def set_can_focus(self, value: bool) -> None:
        self._can_focus = value

    def set_focus_on_click(self, value: bool) -> None:
        self._focus_on_click = value

    def connect(self, signal: str, callback: Callable) -> None:
        self.signals.append((signal, callback))

    def queue_draw(self) -> None:
        self.queue_draw_calls += 1

    def get_allocation(self) -> FakeAllocation:
        return self.allocation

    def show(self) -> None:  # for widgets reparented into FakeOverlay
        self.hidden = False

    def hide(self) -> None:
        self.hidden = True

    def set_no_show_all(self, value: bool) -> None:
        self.no_show_all = value


class FakeWindow:
    def __init__(self, title: str = "") -> None:
        self.title = title
        self.default_size: tuple[int, int] = (0, 0)
        self.children: list[Any] = []
        self.signals: list[tuple[str, Callable]] = []
        self.event_mask = 0
        self.shown = False
        self.fullscreen_calls = 0
        self.grab_focus_calls = 0
        self.set_title_calls: list[str] = []
        self.set_geometry_hints_calls: list[tuple[Any, Any, Any]] = []
        self.resize_calls: list[tuple[int, int]] = []
        self._tick_id = 0
        self._tick_cb: tuple[Callable, Any] | None = None
        self.remove_tick_calls: list[int] = []
        self.toplevel_focus = True
        # ``get_window`` returns the realised ``Gdk.Window`` (or None
        # before map). Tests can set ``_gdk_window`` to None to exercise
        # the pre-realize branch.
        self._gdk_window: Any = FakeGdkSurface()
        self._display: Any = object()

    def set_default_size(self, w: int, h: int) -> None:
        self.default_size = (w, h)

    def resize(self, w: int, h: int) -> None:
        self.resize_calls.append((w, h))

    def add(self, widget: Any) -> None:
        self.children.append(widget)

    def add_events(self, mask: int) -> None:
        self.event_mask |= mask

    def connect(self, signal: str, callback: Callable) -> None:
        self.signals.append((signal, callback))

    def show_all(self) -> None:
        self.shown = True

    def set_title(self, title: str) -> None:
        self.set_title_calls.append(title)
        self.title = title

    def get_size(self) -> tuple[int, int]:
        return self.default_size

    def has_toplevel_focus(self) -> bool:
        return self.toplevel_focus

    def get_window(self) -> Any:
        return self._gdk_window

    def realize(self) -> None:
        self.realized = True

    def get_display(self) -> Any:
        return self._display

    def grab_focus(self) -> None:
        self.grab_focus_calls += 1

    def fullscreen(self) -> None:
        self.fullscreen_calls += 1

    def set_geometry_hints(self, widget: Any, geometry: Any, mask: Any) -> None:
        self.set_geometry_hints_calls.append((widget, geometry, mask))

    def add_tick_callback(self, cb: Callable, user_data: Any) -> int:
        self._tick_id += 1
        self._tick_cb = (cb, user_data)
        return self._tick_id

    def remove_tick_callback(self, tick_id: int) -> None:
        self.remove_tick_calls.append(tick_id)
        self._tick_cb = None

    # -- Test helpers ----------------------------------------------------
    def fire(self, signal: str, *args: Any) -> Any:
        """Invoke the registered handler for *signal* with *args*."""
        for name, cb in self.signals:
            if name == signal:
                return cb(self, *args)
        raise AssertionError(f"no handler for {signal!r}")

    def tick(self, frame_clock: Any = None, user_data: Any = None) -> bool:
        assert self._tick_cb is not None, "no tick callback registered"
        cb, data = self._tick_cb
        return cb(self, frame_clock, data if user_data is None else user_data)


class FakeOrientation:
    VERTICAL = "vertical"
    HORIZONTAL = "horizontal"


class FakeGtk:
    main_quit_calls = 0
    init_calls = 0

    Window = FakeWindow
    Box = FakeBox
    Overlay = FakeOverlay
    DrawingArea = FakeDrawingArea
    Orientation = FakeOrientation

    @classmethod
    def init(cls, _argv: Any) -> None:
        cls.init_calls += 1

    @classmethod
    def main_quit(cls) -> None:
        cls.main_quit_calls += 1


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def _install_fake_gi(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace ``gi`` and ``gi.repository`` in ``sys.modules`` with fakes.

    Any import of ``gi`` or ``from gi.repository import Gtk, Gdk`` after
    this call lands on the fakes.  Restore is handled automatically by
    monkeypatch at test teardown.
    """
    fake_gi = types.ModuleType("gi")
    fake_gi.require_version = lambda *_args, **_kw: None  # type: ignore[attr-defined]

    fake_repo = types.ModuleType("gi.repository")
    fake_repo.Gtk = FakeGtk  # type: ignore[attr-defined]
    fake_repo.Gdk = FakeGdk  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "gi", fake_gi)
    monkeypatch.setitem(sys.modules, "gi.repository", fake_repo)


@pytest.fixture
def fake_gi(monkeypatch):
    _install_fake_gi(monkeypatch)
    # Reset class-level counters on our fakes so tests that assert on
    # them start from a clean baseline.
    FakeGtk.main_quit_calls = 0
    FakeGtk.init_calls = 0
    FakeGdkCursor.name_calls = []
    FakeGdkCursor.unavailable_names = set()
    FakeGdkCursor.type_calls = []
    FakeGdkCursor.type_unavailable = False
    set_keyval_mapping({})


@pytest.fixture
def window(fake_gi):
    """Return a freshly-constructed ``GtkNativeSinkWindow``."""
    from openfollow.window import GtkNativeSinkWindow

    return GtkNativeSinkWindow(width=1280, height=720, title="Test")


# --------------------------------------------------------------------------- #
# Module-level
# --------------------------------------------------------------------------- #


class TestModuleLevel:
    def test_gdk_key_map_covers_arrow_keys(self) -> None:
        """The module-level ``_GDK_KEY_MAP`` is a lookup table consumed
        by ``_translate_key``.  Asserting on a few well-known entries
        guards against accidental deletions during refactors."""
        from openfollow.window import _GDK_KEY_MAP

        assert _GDK_KEY_MAP["Up"] == "ArrowUp"
        assert _GDK_KEY_MAP["Down"] == "ArrowDown"
        assert _GDK_KEY_MAP["Left"] == "ArrowLeft"
        assert _GDK_KEY_MAP["Right"] == "ArrowRight"

    def test_gdk_key_map_covers_modifier_aliases(self) -> None:
        from openfollow.window import _GDK_KEY_MAP

        # Left/right variants of modifiers collapse onto a single
        # RenderCanvas-style key name.
        for left, right in [
            ("Shift_L", "Shift_R"),
            ("Control_L", "Control_R"),
            ("Alt_L", "Alt_R"),
            ("Meta_L", "Meta_R"),
            ("Super_L", "Super_R"),
        ]:
            assert _GDK_KEY_MAP[left] == _GDK_KEY_MAP[right]

    def test_gdk_key_map_maps_numpad_digits(self) -> None:
        from openfollow.window import _GDK_KEY_MAP

        for i in range(10):
            assert _GDK_KEY_MAP[f"KP_{i}"] == f"Numpad{i}"

    def test_gdk_key_map_maps_enter_and_escape(self) -> None:
        from openfollow.window import _GDK_KEY_MAP

        assert _GDK_KEY_MAP["Return"] == "Enter"
        assert _GDK_KEY_MAP["KP_Enter"] == "Enter"
        assert _GDK_KEY_MAP["Escape"] == "Escape"
        assert _GDK_KEY_MAP["space"] == " "


# --------------------------------------------------------------------------- #
# Construction
# --------------------------------------------------------------------------- #


class TestConstructor:
    def test_constructor_initialises_gtk_and_wires_widgets(self, fake_gi) -> None:
        from openfollow.window import GtkNativeSinkWindow

        w = GtkNativeSinkWindow(width=800, height=600, title="My App")

        # Gtk.init was called.
        assert FakeGtk.init_calls == 1
        # Window got the declared default size.
        assert w._window.default_size == (800, 600)
        # Window is shown (show_all).
        assert w._window.shown is True
        # Overlay contains the HUD drawing area.
        assert w._hud_drawing_area in w._overlay._overlays
        # HUD drawing area is pass-through (doesn't steal input).
        assert w._overlay._pass_through[id(w._hud_drawing_area)] is True

    def test_constructor_subscribes_all_expected_signals(self, fake_gi) -> None:
        from openfollow.window import GtkNativeSinkWindow

        w = GtkNativeSinkWindow(width=100, height=100, title="t")
        signal_names = {name for name, _cb in w._window.signals}
        expected = {
            "key-press-event",
            "key-release-event",
            "scroll-event",
            "button-press-event",
            "button-release-event",
            "motion-notify-event",
            "configure-event",
            "window-state-event",
            "delete-event",
        }
        assert expected.issubset(signal_names)

    def test_constructor_adds_expected_event_mask_bits(self, fake_gi) -> None:
        from openfollow.window import GtkNativeSinkWindow

        w = GtkNativeSinkWindow(width=100, height=100, title="t")
        mask = w._window.event_mask
        for bit in (
            FakeGdkEventMask.KEY_PRESS_MASK,
            FakeGdkEventMask.KEY_RELEASE_MASK,
            FakeGdkEventMask.SCROLL_MASK,
            FakeGdkEventMask.SMOOTH_SCROLL_MASK,
            FakeGdkEventMask.BUTTON_PRESS_MASK,
            FakeGdkEventMask.BUTTON_RELEASE_MASK,
            FakeGdkEventMask.POINTER_MOTION_MASK,
        ):
            assert mask & bit


# --------------------------------------------------------------------------- #
# RenderCanvas-compatible API
# --------------------------------------------------------------------------- #


class TestPublicApi:
    def test_add_event_handler_is_invoked_on_emit(self, window) -> None:
        collected: list[dict[str, Any]] = []
        window.add_event_handler(collected.append, "key_down")
        window._emit("key_down", key="a")
        assert collected == [{"key": "a"}]

    def test_add_event_handler_multiple_callbacks_fan_out(self, window) -> None:
        seen1, seen2 = [], []
        window.add_event_handler(seen1.append, "pointer_down")
        window.add_event_handler(seen2.append, "pointer_down")
        window._emit("pointer_down", x=1, y=2, button=1)
        assert seen1 == seen2 == [{"x": 1, "y": 2, "button": 1}]

    def test_emit_unknown_event_is_silent(self, window) -> None:
        # No subscribers → must not raise.
        window._emit("nonexistent_event", foo=1)

    def test_close_stops_tick_and_quits_gtk(self, window) -> None:
        window.start_hud_tick()
        assert window._tick_callback_id is not None

        window.close()

        assert window._closing is True
        assert window._tick_callback_id is None
        assert FakeGtk.main_quit_calls == 1

    def test_request_quit_closes_as_the_close_button_does(self, window) -> None:
        closes: list[dict[str, Any]] = []
        window.add_event_handler(closes.append, "close")
        window.start_hud_tick()

        window.request_quit()

        assert closes == [{}]
        assert window.is_closing is True
        assert window._tick_callback_id is None
        assert FakeGtk.main_quit_calls == 1

    def test_request_quit_twice_shuts_down_once(self, window) -> None:
        closes: list[dict[str, Any]] = []
        window.add_event_handler(closes.append, "close")

        window.request_quit()
        window.request_quit()

        assert closes == [{}]
        assert FakeGtk.main_quit_calls == 1

    def test_request_quit_after_close_does_nothing(self, window) -> None:
        """A restart closes the window after its own shutdown; a quit then has nothing left to do."""
        closes: list[dict[str, Any]] = []
        window.add_event_handler(closes.append, "close")
        window.close()

        window.request_quit()

        assert closes == []
        assert FakeGtk.main_quit_calls == 1

    def test_set_title_propagates_to_window(self, window) -> None:
        window.set_title("New Title")
        assert window._window.set_title_calls == ["New Title"]

    def test_fullscreen_calls_window_fullscreen(self, window) -> None:
        window.fullscreen()
        assert window._window.fullscreen_calls == 1

    def test_apply_window_size_updates_default_and_resizes(self, window) -> None:
        """Live-resize updates default size and realised window geometry."""
        window.apply_window_size(1920, 1080)
        assert window._window.default_size == (1920, 1080)
        assert window._window.resize_calls == [(1920, 1080)]


def _set_window_state(window: Any, new_state: int) -> Any:
    """Move GDK's window state to ``new_state`` and deliver its event, as GDK does."""
    surface = window._window._gdk_window
    event = SimpleNamespace(new_window_state=new_state, changed_mask=surface.state ^ new_state)
    surface.state = new_state
    return window._window.fire("window-state-event", event)


class TestFullscreenResize:
    """The window never asks for a size while it is fullscreen.

    On Quartz a resize is refused while the window is fullscreen and no
    configure event comes back; GTK then freezes the frame clock waiting for
    one, which stops the HUD redraw and the pointer poll.
    """

    def test_window_state_handler_returns_false(self, window) -> None:
        # GTK's own handler records the state; stopping emission would desync it.
        assert _set_window_state(window, FakeGdkWindowState.FULLSCREEN) is False

    def test_apply_window_size_while_fullscreen_defers_the_resize(self, window) -> None:
        _set_window_state(window, FakeGdkWindowState.FULLSCREEN)
        window.apply_window_size(1920, 1080)
        assert window._window.resize_calls == []
        assert window._window.default_size == (1920, 1080)

    def test_deferred_size_is_applied_once_when_fullscreen_ends(self, window) -> None:
        _set_window_state(window, FakeGdkWindowState.FULLSCREEN)
        window.apply_window_size(1920, 1080)
        _set_window_state(window, 0)
        assert window._window.resize_calls == [(1920, 1080)]
        _set_window_state(window, FakeGdkWindowState.MAXIMIZED)
        assert window._window.resize_calls == [(1920, 1080)]

    def test_latest_pending_size_wins(self, window) -> None:
        _set_window_state(window, FakeGdkWindowState.FULLSCREEN)
        window.apply_window_size(1920, 1080)
        window.apply_window_size(1280, 720)
        _set_window_state(window, 0)
        assert window._window.resize_calls == [(1280, 720)]

    def test_leaving_fullscreen_with_nothing_pending_does_not_resize(self, window) -> None:
        _set_window_state(window, FakeGdkWindowState.FULLSCREEN)
        _set_window_state(window, 0)
        assert window._window.resize_calls == []

    def test_os_driven_fullscreen_is_read_without_a_fullscreen_call(self, window) -> None:
        # The green button never goes through fullscreen(); GDK's state alone counts.
        assert window._window.fullscreen_calls == 0
        window._window._gdk_window.state = FakeGdkWindowState.FULLSCREEN
        window.apply_window_size(1920, 1080)
        assert window._window.resize_calls == []

    def test_a_resize_after_fullscreen_ended_is_immediate_again(self, window) -> None:
        _set_window_state(window, FakeGdkWindowState.FULLSCREEN)
        _set_window_state(window, 0)
        window.apply_window_size(1920, 1080)
        assert window._window.resize_calls == [(1920, 1080)]

    def test_a_missed_leave_event_never_holds_a_later_resize(self, window) -> None:
        _set_window_state(window, FakeGdkWindowState.FULLSCREEN)
        window.apply_window_size(1280, 720)
        window._window._gdk_window.state = 0  # left fullscreen, its event never seen
        window.apply_window_size(1920, 1080)
        assert window._window.resize_calls == [(1920, 1080)]

    def test_an_unrealised_window_resizes_at_once(self, window) -> None:
        window._window._gdk_window = None
        window.apply_window_size(1920, 1080)
        assert window._window.resize_calls == [(1920, 1080)]

    def test_other_state_bits_do_not_defer(self, window) -> None:
        _set_window_state(window, FakeGdkWindowState.MAXIMIZED)
        window.apply_window_size(1920, 1080)
        assert window._window.resize_calls == [(1920, 1080)]

    def test_a_fullscreen_window_is_never_hinted_or_resized(self, window) -> None:
        """Regression for the macOS fullscreen freeze.

        Fullscreen on the built-in display hands the window the screen's
        shape; a geometry hint or a resize in answer to it is what Quartz
        refuses and GTK then waits on forever. Neither may happen, and the
        display tick must keep running.
        """
        window.attach_hud(lambda cr, w, h: None)
        window.start_hud_tick()
        assert window._window.tick() is True
        _set_window_state(window, FakeGdkWindowState.FULLSCREEN)
        window._window.fire("configure-event", SimpleNamespace(width=1512, height=982))
        window.apply_window_size(1920, 1080)
        window._window.fire("configure-event", SimpleNamespace(width=1512, height=982))
        assert window._window.tick() is True
        assert window._window.set_geometry_hints_calls == []
        assert window._window.resize_calls == []


# --------------------------------------------------------------------------- #
# Canvas size
# --------------------------------------------------------------------------- #


class TestCanvasSize:
    def test_returns_box_allocation_when_laid_out(self, window) -> None:
        window._box._alloc_w = 1600
        window._box._alloc_h = 900
        assert window.get_canvas_size() == (1600, 900)

    def test_falls_back_to_toplevel_size_before_layout(self, window) -> None:
        window._box._alloc_w = 0
        window._box._alloc_h = 0
        window._window.default_size = (1280, 720)
        assert window.get_canvas_size() == (1280, 720)

    def test_falls_back_when_box_alloc_is_1x1(self, window) -> None:
        """GTK briefly allocates widgets at 1x1 before real layout;
        the helper treats this as "not yet laid out"."""
        window._box._alloc_w = 1
        window._box._alloc_h = 1
        window._window.default_size = (800, 450)
        assert window.get_canvas_size() == (800, 450)


# --------------------------------------------------------------------------- #
# embed_widget
# --------------------------------------------------------------------------- #


class _FakeVideoWidget:
    def __init__(self) -> None:
        self._parent: Any = None
        self._can_focus = True
        self._focus_on_click = True
        self.shown = False
        self.realize_cbs: list[Callable] = []
        self.grab_focus_calls = 0
        self.queue_draw_calls = 0
        self._next_handler_id = 0
        self.connected: dict[int, tuple[str, Callable]] = {}
        self.disconnected_ids: list[int] = []

    def get_parent(self) -> Any:
        return self._parent

    def set_can_focus(self, v: bool) -> None:
        self._can_focus = v

    def set_focus_on_click(self, v: bool) -> None:
        self._focus_on_click = v

    def show(self) -> None:
        self.shown = True

    def queue_draw(self) -> None:
        self.queue_draw_calls += 1

    def connect(self, signal: str, callback: Callable) -> int:
        self._next_handler_id += 1
        hid = self._next_handler_id
        self.connected[hid] = (signal, callback)
        if signal == "realize":
            self.realize_cbs.append(callback)
        return hid

    def disconnect(self, handler_id: int) -> None:
        self.disconnected_ids.append(handler_id)
        self.connected.pop(handler_id, None)

    def grab_focus(self) -> None:
        self.grab_focus_calls += 1


class TestEmbedWidget:
    def test_none_widget_is_silently_ignored(self, window) -> None:
        window.embed_widget(None)
        assert window._overlay.get_child() is None

    def test_widget_already_embedded_is_noop(self, window) -> None:
        widget = _FakeVideoWidget()
        # Prime the overlay so the widget is genuinely already embedded:
        # FakeOverlay.add sets widget._parent = overlay, matching the
        # condition the real code uses to detect re-embed.
        window.embed_widget(widget)
        assert window._overlay.get_child() is widget
        grab_calls_before = window._window.grab_focus_calls

        window.embed_widget(widget)

        # Overlay still holds the same widget – no remove/add churn.
        assert window._overlay.get_child() is widget
        # And no redundant focus re-grab either (the no-op path returns
        # before touching focus).
        assert window._window.grab_focus_calls == grab_calls_before

    def test_embed_widget_reparents_and_grabs_focus(self, window) -> None:
        widget = _FakeVideoWidget()
        window.embed_widget(widget)
        assert window._overlay.get_child() is widget
        assert widget.shown is True
        # Focus is immediately grabbed on the toplevel window.
        assert window._window.grab_focus_calls >= 1
        assert widget._can_focus is False
        assert widget._focus_on_click is False

    def test_embed_widget_removes_existing_child_first(self, window) -> None:
        first = _FakeVideoWidget()
        window.embed_widget(first)
        assert window._overlay.get_child() is first

        second = _FakeVideoWidget()
        window.embed_widget(second)
        assert window._overlay.get_child() is second

    def test_embed_widget_detaches_from_previous_parent(self, window) -> None:

        class PrevParent:
            def __init__(self) -> None:
                self.removed: list[Any] = []

            def remove(self, child: Any) -> None:
                self.removed.append(child)

        prev = PrevParent()
        widget = _FakeVideoWidget()
        widget._parent = prev

        window.embed_widget(widget)
        assert prev.removed == [widget]

    def test_embed_widget_realize_callback_regrabs_focus(self, window) -> None:
        """The GTK ``realize`` signal fires asynchronously once the
        widget is added to the widget tree – the handler regrabs the
        toplevel's focus so keystrokes keep flowing to the window."""
        widget = _FakeVideoWidget()
        window.embed_widget(widget)
        assert widget.realize_cbs
        before = window._window.grab_focus_calls
        widget.realize_cbs[0](widget)
        assert window._window.grab_focus_calls == before + 1

    def test_reembed_same_widget_repaints_sink(self, window) -> None:
        """Re-submitting the already-parented shared sink (pipeline rebuild)
        must invalidate the sink + overlay so the freshly-rebuilt frames
        repaint – the HUD redraw path doesn't touch the video region."""
        widget = _FakeVideoWidget()
        window.embed_widget(widget)
        draws_before = widget.queue_draw_calls
        overlay_draws_before = window._overlay.queue_draw_calls
        realize_before = len(widget.realize_cbs)

        window.embed_widget(widget)

        # Sink region invalidated...
        assert widget.queue_draw_calls == draws_before + 1
        assert window._overlay.queue_draw_calls == overlay_draws_before + 1
        # ...via the no-remove/add fast path (no macOS reparent flash) and
        # without stacking another realize handler.
        assert window._overlay.get_child() is widget
        assert len(widget.realize_cbs) == realize_before

    def test_embed_none_clears_mounted_widget(self, window) -> None:
        """``embed_widget(None)`` is an explicit clear: the stale video widget
        is unmounted (not left showing its last frame) and the canvas repainted."""
        widget = _FakeVideoWidget()
        window.embed_widget(widget)
        assert window._overlay.get_child() is widget
        overlay_draws_before = window._overlay.queue_draw_calls

        window.embed_widget(None)

        assert window._overlay.get_child() is None
        assert window._overlay.queue_draw_calls == overlay_draws_before + 1
        # The cleared widget's realize handler is disconnected, not orphaned.
        assert widget.disconnected_ids

    def test_embed_none_on_empty_overlay_is_noop(self, window) -> None:
        # Nothing mounted: clearing must not blow up or spuriously repaint.
        draws_before = window._overlay.queue_draw_calls
        window.embed_widget(None)
        assert window._overlay.get_child() is None
        assert window._overlay.queue_draw_calls == draws_before

    def test_embed_swap_disconnects_prior_realize_handler(self, window) -> None:
        """A genuine widget swap disconnects the previous widget's realize
        handler instead of leaking the connection."""
        first = _FakeVideoWidget()
        window.embed_widget(first)
        first_handler_id = next(iter(first.connected))

        second = _FakeVideoWidget()
        window.embed_widget(second)

        assert first_handler_id in first.disconnected_ids
        assert second.realize_cbs  # new handler wired on the replacement


class TestOverlayWidget:
    """add_overlay_widget mounts overlay above HUD for WebKit browser."""

    def test_add_none_widget_is_silently_ignored(self, window) -> None:
        # Defensive guard – runtime callers gate on ``WEBKIT_AVAILABLE``
        # but the API still has to tolerate the falsy case.
        window.add_overlay_widget(None)

    def test_remove_none_widget_is_silently_ignored(self, window) -> None:
        window.remove_overlay_widget(None)

    def test_add_overlay_widget_mounts_and_shows(self, window) -> None:
        widget = _FakeVideoWidget()
        window.add_overlay_widget(widget)
        assert widget in window._overlay._overlays
        assert widget.shown is True

    def test_add_overlay_widget_detaches_from_prior_parent(self, window) -> None:
        class _PrevParent:
            def __init__(self) -> None:
                self.removed: list = []

            def remove(self, child) -> None:  # noqa: ANN001
                self.removed.append(child)

        prev = _PrevParent()
        widget = _FakeVideoWidget()
        widget._parent = prev
        window.add_overlay_widget(widget)
        assert prev.removed == [widget]

    def test_remove_overlay_widget_detaches(self, window) -> None:
        widget = _FakeVideoWidget()
        # Mount via the public API so the FakeOverlay tracks parentage.
        window.add_overlay_widget(widget)
        # FakeOverlay's ``add_overlay`` doesn't set ``_parent`` (only
        # ``add`` does), so wire it manually to match the precondition
        # ``remove_overlay_widget`` checks for.
        widget._parent = window._overlay
        window.remove_overlay_widget(widget)
        assert widget not in window._overlay._overlays

    def test_remove_overlay_widget_no_op_when_not_attached(self, window) -> None:
        widget = _FakeVideoWidget()
        widget._parent = object()  # belongs to something else
        # Pre-condition: nothing in the overlay.
        assert widget not in window._overlay._overlays
        # Call must not raise.
        window.remove_overlay_widget(widget)

    def test_add_overlay_widget_grabs_focus(self, window) -> None:
        widget = _FakeVideoWidget()
        window.add_overlay_widget(widget)
        assert widget._can_focus is True
        assert widget._focus_on_click is True
        assert widget.grab_focus_calls >= 1
        # And a realize callback was wired so focus also gets a second
        # try once GTK finishes realising the widget (async).
        assert widget.realize_cbs

    def test_add_overlay_widget_realize_callback_grabs_focus(self, window) -> None:
        """The realize-time focus grab covers the case where the
        widget hasn't realised yet when ``grab_focus`` ran the first
        time – without it, the focus call would silently no-op."""
        widget = _FakeVideoWidget()
        window.add_overlay_widget(widget)
        before = widget.grab_focus_calls
        widget.realize_cbs[0](widget)
        assert widget.grab_focus_calls == before + 1

    def test_add_overlay_swap_disconnects_prior_realize_handler(self, window) -> None:
        """Mounting a second overlay disconnects the first's realize handler
        rather than stacking handler connections."""
        first = _FakeVideoWidget()
        window.add_overlay_widget(first)
        first_handler_id = next(iter(first.connected))

        second = _FakeVideoWidget()
        window.add_overlay_widget(second)

        assert first_handler_id in first.disconnected_ids

    def test_remove_overlay_widget_disconnects_realize_handler(self, window) -> None:
        """Removing the overlay disconnects the realize→grab_focus handler so
        re-adding the same widget later doesn't stack a second one."""
        widget = _FakeVideoWidget()
        window.add_overlay_widget(widget)
        handler_id = next(iter(widget.connected))
        widget._parent = window._overlay  # FakeOverlay.add_overlay doesn't set _parent

        window.remove_overlay_widget(widget)

        assert handler_id in widget.disconnected_ids

    def test_remove_older_overlay_keeps_active_overlay_handler(self, window) -> None:
        """Removing an older overlay widget must NOT disconnect the currently
        tracked (active) overlay's realize handler."""
        first = _FakeVideoWidget()
        second = _FakeVideoWidget()
        window.add_overlay_widget(first)
        window.add_overlay_widget(second)  # second becomes the tracked overlay
        second_handler_id = next(iter(second.connected))
        first._parent = window._overlay  # precondition for remove

        window.remove_overlay_widget(first)

        # The active overlay (second) keeps its handler and stays tracked.
        assert second_handler_id not in second.disconnected_ids
        assert window._overlay_realize is not None
        assert window._overlay_realize[0] is second

    def test_clear_realize_swallows_disconnect_failure(self, window) -> None:
        """A widget mid-teardown can raise on disconnect; _clear_realize must
        swallow it (mirrors the defensive disconnect used elsewhere) and still
        forget the slot."""

        class _RaisingWidget(_FakeVideoWidget):
            def disconnect(self, handler_id: int) -> None:
                raise RuntimeError("handler already auto-disconnected")

        window._embed_realize = (_RaisingWidget(), 1)
        window._clear_realize("_embed_realize")  # must not raise
        assert window._embed_realize is None

    # -- Overlay-active state + pointer visibility -----------------------

    def test_add_overlay_widget_marks_overlay_active_and_shows_cursor(
        self,
        window,
    ) -> None:
        """Mounting an overlay flips the window into "overlay-owned"
        mode so the key handlers stop swallowing keys, and asks Cage
        (the Wayland kiosk on the Pi) to render a default cursor –
        without this the operator has no way to see where they're
        pointing inside the embedded browser."""
        widget = _FakeVideoWidget()
        window.add_overlay_widget(widget)

        assert window._overlay_widget is widget
        # ``new_from_name(display, "default")`` is the first try in
        # the cursor-name fallback chain; the fake records every
        # request so we can assert the order is "default" first.
        assert FakeGdkCursor.name_calls[0] == "default"
        # And the cursor landed on the Gdk.Window via set_cursor.
        cursor_calls = window._window._gdk_window.cursor_calls
        assert len(cursor_calls) == 1
        assert isinstance(cursor_calls[0], FakeGdkCursor)

    def test_set_pointer_visible_walks_name_fallback_chain(self, window) -> None:
        FakeGdkCursor.unavailable_names = {"default"}
        window._set_pointer_visible(True)
        # Tried "default" first, fell through to "left_ptr".
        assert FakeGdkCursor.name_calls[:2] == ["default", "left_ptr"]
        # And ended up setting the resolved cursor (the second try).
        assert window._window._gdk_window.cursor_calls[-1].name == "left_ptr"

    def test_set_pointer_visible_falls_back_to_cursor_type_enum(
        self,
        window,
    ) -> None:
        """When every named cursor is missing, the helper drops to the
        legacy ``Gdk.Cursor.new_for_display(display, CursorType.LEFT_PTR)``
        API which uses GTK-internal fallbacks not requiring a theme
        directory on disk."""
        FakeGdkCursor.unavailable_names = {"default", "left_ptr", "arrow"}
        window._set_pointer_visible(True)
        # Every named lookup ran (3) and returned None; the helper
        # then asked the enum API for LEFT_PTR.
        assert FakeGdkCursor.name_calls == ["default", "left_ptr", "arrow"]
        assert FakeGdkCursor.type_calls == [FakeGdkCursorType.LEFT_PTR]
        # And the enum cursor landed on the Gdk.Window.
        cursor_calls = window._window._gdk_window.cursor_calls
        assert isinstance(cursor_calls[-1], FakeGdkCursor)

    def test_set_pointer_visible_logs_and_returns_when_no_cursor_available(
        self,
        window,
        caplog,
    ) -> None:
        FakeGdkCursor.unavailable_names = {"default", "left_ptr", "arrow"}
        FakeGdkCursor.type_unavailable = True
        # No cursor set during this call – measure the pre-state.
        gdk_window = window._window._gdk_window
        calls_before = list(gdk_window.cursor_calls)

        import logging

        with caplog.at_level(logging.WARNING):
            window._set_pointer_visible(True)

        assert gdk_window.cursor_calls == calls_before
        assert any("cursor theme" in rec.message.lower() for rec in caplog.records)

    def test_remove_overlay_widget_clears_state_and_hides_cursor(
        self,
        window,
    ) -> None:
        """Tearing the overlay down restores the no-cursor default the
        rest of the app expects (the cursor would otherwise sit on
        top of the tracker overlay) and unblocks the key-swallowing
        behaviour for app shortcuts again."""
        widget = _FakeVideoWidget()
        window.add_overlay_widget(widget)
        # Real GTK Overlay.remove flips _parent off; the FakeOverlay
        # already does this on remove(), but the public API path goes
        # through ``remove_overlay_widget`` which checks
        # ``get_parent() is self._overlay`` first.
        widget._parent = window._overlay

        window.remove_overlay_widget(widget)

        assert window._overlay_widget is None
        # Second cursor call: an explicit blank ("none") cursor – the base
        # state defaults to hidden when the app never set one. ``None`` is
        # not enough on X11/macOS, where it inherits the default arrow.
        cursor_calls = window._window._gdk_window.cursor_calls
        assert cursor_calls[-1].name == "none"

    def test_remove_overlay_widget_only_clears_on_match(self, window) -> None:
        active = _FakeVideoWidget()
        window.add_overlay_widget(active)
        unrelated = _FakeVideoWidget()
        # The unrelated widget never went through add_overlay_widget,
        # so the window still tracks ``active``. Removing the
        # unrelated one must not flip ``_overlay_widget`` to None.
        window.remove_overlay_widget(unrelated)
        assert window._overlay_widget is active

    def test_set_pointer_visible_noop_before_realize(self, window) -> None:
        window._window._gdk_window = None
        # Direct call – bypasses the add_overlay_widget plumbing that
        # would have already been exercised by other tests.
        window._set_pointer_visible(True)
        window._set_pointer_visible(False)
        # No exception, no recorded calls (the gdk_window we cleared
        # is the only sink the helper writes to).

    def test_hide_uses_blank_named_cursor(self, window) -> None:
        """Hiding the pointer must set an explicit invisible cursor, not
        ``set_cursor(None)`` – the latter inherits the parent's default
        arrow on X11/macOS, which is exactly the stray-pointer bug. The
        ``"none"`` named cursor is invisible on every backend."""
        window._set_pointer_visible(False)
        assert FakeGdkCursor.name_calls == ["none"]
        cursor_calls = window._window._gdk_window.cursor_calls
        assert cursor_calls[-1].name == "none"

    def test_hide_falls_back_to_blank_cursor_enum(self, window) -> None:
        """A theme-less host has no ``"none"`` named cursor; the helper
        then drops to the legacy ``CursorType.BLANK_CURSOR`` enum, which
        needs no theme directory on disk."""
        FakeGdkCursor.unavailable_names = {"none"}
        window._set_pointer_visible(False)
        assert FakeGdkCursor.name_calls == ["none"]
        assert FakeGdkCursor.type_calls == [FakeGdkCursorType.BLANK_CURSOR]
        cursor_calls = window._window._gdk_window.cursor_calls
        assert cursor_calls[-1].name == "BLANK_CURSOR"

    def test_hide_sets_none_when_no_blank_cursor_available(
        self,
        window,
    ) -> None:
        """If neither the named nor the enum blank cursor resolves, the
        helper falls all the way back to ``set_cursor(None)`` – the
        best it can do on a fully theme-less host, and harmless on Cage
        where ``None`` already means no pointer."""
        FakeGdkCursor.unavailable_names = {"none"}
        FakeGdkCursor.type_unavailable = True
        window._set_pointer_visible(False)
        cursor_calls = window._window._gdk_window.cursor_calls
        assert cursor_calls[-1] is None

    def test_set_pointer_base_visible_hides_when_mouse_disabled(
        self,
        window,
    ) -> None:
        """The startup path calls this with ``mouse_enabled``; when False
        the pointer is hidden so a desktop compositor doesn't park a
        default cursor over the video with no mouse attached."""
        window.set_pointer_base_visible(False)
        assert window._base_pointer_visible is False
        cursor_calls = window._window._gdk_window.cursor_calls
        assert cursor_calls[-1].name == "none"

    def test_set_pointer_base_visible_shows_when_mouse_enabled(
        self,
        window,
    ) -> None:
        """With mouse input on, the operator needs to see where they're
        pointing, so the base state shows the default arrow."""
        window.set_pointer_base_visible(True)
        assert window._base_pointer_visible is True
        assert FakeGdkCursor.name_calls[0] == "default"

    def test_set_pointer_base_visible_is_idempotent(self, window) -> None:
        window.set_pointer_base_visible(False)
        calls_after_first = len(window._window._gdk_window.cursor_calls)
        window.set_pointer_base_visible(False)
        assert len(window._window._gdk_window.cursor_calls) == calls_after_first

    def test_set_pointer_base_visible_defers_while_overlay_mounted(
        self,
        window,
    ) -> None:
        widget = _FakeVideoWidget()
        window.add_overlay_widget(widget)
        widget._parent = window._overlay
        calls_after_mount = len(window._window._gdk_window.cursor_calls)

        # Operator disables mouse while the browser is open.
        window.set_pointer_base_visible(False)
        # Intent stored, but no cursor change while the overlay owns it.
        assert window._base_pointer_visible is False
        assert len(window._window._gdk_window.cursor_calls) == calls_after_mount

        # Closing the overlay restores the stored (hidden) base state.
        window.remove_overlay_widget(widget)
        assert window._window._gdk_window.cursor_calls[-1].name == "none"

    def test_remove_overlay_widget_returns_focus_to_window(
        self,
        window,
    ) -> None:
        """After detaching the overlay, the toplevel window re-grabs
        focus so app shortcuts (settings key, marker cycling, …) work
        again immediately – without the regrab, GTK retains the
        just-removed widget as the focus owner and keystrokes fall
        through to nowhere."""
        widget = _FakeVideoWidget()
        window.add_overlay_widget(widget)
        widget._parent = window._overlay  # FakeOverlay quirk
        before = window._window.grab_focus_calls
        window.remove_overlay_widget(widget)
        assert window._window.grab_focus_calls == before + 1


# --------------------------------------------------------------------------- #
# HUD draw wiring
# --------------------------------------------------------------------------- #


class TestHudDraw:
    def test_attach_hud_queues_redraw(self, window) -> None:
        before = window._hud_drawing_area.queue_draw_calls
        window.attach_hud(lambda cr, w, h: None)
        assert window._hud_drawing_area.queue_draw_calls == before + 1

    def test_hud_draw_signal_routes_to_registered_fn(self, window) -> None:
        calls: list[tuple[Any, int, int]] = []

        def draw_fn(cr: Any, w: int, h: int) -> None:
            calls.append((cr, w, h))

        window.attach_hud(draw_fn)
        # Fire the draw signal via the recording drawing area.
        alloc = window._hud_drawing_area.get_allocation()
        sentinel_cr = object()
        # Look up the registered "draw" handler and call it directly.
        for sig, cb in window._hud_drawing_area.signals:
            if sig == "draw":
                cb(window._hud_drawing_area, sentinel_cr)
        assert calls == [(sentinel_cr, alloc.width, alloc.height)]

    def test_hud_draw_without_registration_is_harmless(self, window) -> None:
        for sig, cb in window._hud_drawing_area.signals:
            if sig == "draw":
                result = cb(window._hud_drawing_area, object())
                assert result is False

    def test_hud_draw_exception_is_swallowed(self, window, caplog) -> None:
        def boom(cr: Any, w: int, h: int) -> None:
            raise RuntimeError("draw blew up")

        window.attach_hud(boom)
        import logging

        with caplog.at_level(logging.ERROR):
            for sig, cb in window._hud_drawing_area.signals:
                if sig == "draw":
                    result = cb(window._hud_drawing_area, object())
                    # Must not re-raise – GTK would repeatedly reinvoke us.
                    assert result is False
        assert any("HUD draw" in rec.message for rec in caplog.records)


# --------------------------------------------------------------------------- #
# HUD redraw tick
# --------------------------------------------------------------------------- #


class TestHudTick:
    """The display tick is the HUD's clock and nothing else's.

    It stops whenever the compositor has no output to drive, so it must not be
    able to carry app state: that is what froze marker positions on a unit with
    no display attached.
    """

    def test_start_registers_tick_callback_on_window(self, window) -> None:
        window.start_hud_tick()
        assert window._tick_callback_id is not None

    def test_start_is_idempotent(self, window) -> None:
        window.start_hud_tick()
        first = window._tick_callback_id
        window.start_hud_tick()
        assert window._tick_callback_id == first

    def test_stop_is_idempotent(self, window) -> None:
        window.stop_hud_tick()  # no raise when not running
        window.start_hud_tick()
        window.stop_hud_tick()
        assert window._tick_callback_id is None
        window.stop_hud_tick()  # second call noop
        assert window._tick_callback_id is None

    def test_tick_takes_no_app_callback(self, window) -> None:
        import inspect

        # The frame loop must be unreachable from here – a callback parameter is
        # all it takes to put marker state back on the display's frame clock.
        assert not [
            name
            for name, param in inspect.signature(window.start_hud_tick).parameters.items()
            if param.kind is not param.VAR_KEYWORD
        ]

    def test_tick_returns_false_during_shutdown(self, window) -> None:
        """Once ``close()`` has flipped ``_closing``, the tick callback
        returns False so GTK drops it – otherwise a late tick could run
        after we've already torn down the HUD."""
        window.start_hud_tick()
        window._closing = True
        assert window._window.tick() is False

    def test_tick_redraws_hud_when_attached(self, window) -> None:
        window.attach_hud(lambda *_a: None)
        before = window._hud_drawing_area.queue_draw_calls
        window.start_hud_tick()
        window._window.tick()
        # attach_hud queued one draw, the tick queued another.
        assert window._hud_drawing_area.queue_draw_calls >= before + 1

    @pytest.mark.parametrize(("redraw", "draws"), [(True, 1), (False, 0)])
    def test_tick_redraws_hud_only_when_it_has_something_new(self, window, redraw: bool, draws: int) -> None:
        window.attach_hud(lambda *_a: None, tick=lambda: redraw)
        before = window._hud_drawing_area.queue_draw_calls
        window.start_hud_tick()
        window._window.tick()
        assert window._hud_drawing_area.queue_draw_calls == before + draws

    def test_a_raising_hud_tick_keeps_the_display_tick_alive(self, window, caplog) -> None:
        import logging

        outcomes = iter([RuntimeError("tick boom"), RuntimeError("tick boom"), True])

        def hud_tick() -> bool:
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        window.attach_hud(lambda *_a: None, tick=hud_tick)
        before = window._hud_drawing_area.queue_draw_calls
        window.start_hud_tick()
        with caplog.at_level(logging.ERROR, logger="openfollow.window"):
            assert window._window.tick() is True
            assert window._window.tick() is True
        assert [r.getMessage() for r in caplog.records if "HUD tick" in r.getMessage()] == ["HUD tick failed"]
        assert window._hud_drawing_area.queue_draw_calls == before
        assert window._window.tick() is True
        assert window._hud_drawing_area.queue_draw_calls == before + 1

    def test_a_gl_display_renders_every_refresh_and_hides_the_cairo_hud(self, window) -> None:
        renders: list[Any] = []
        ticks: list[int] = []
        display = SimpleNamespace(queue_render=renders.append)
        assert window.gl_display_attached is False
        window.attach_gl_display(display, tick=lambda: ticks.append(1) or False)
        assert window.gl_display_attached is True
        window.start_hud_tick()
        clocks = [object() for _ in range(3)]
        for clock in clocks:
            window._window.tick(clock)
        assert renders == clocks and len(ticks) == 3
        assert window._hud_drawing_area.hidden is True
        assert window._hud_drawing_area.no_show_all is True

    def test_a_detached_gl_display_stops_rendering_and_the_cairo_hud_comes_back(self, window) -> None:
        renders: list[Any] = []
        window.attach_gl_display(SimpleNamespace(queue_render=renders.append), tick=lambda: True)
        window.start_hud_tick()
        window.detach_gl_display()
        window.attach_hud(lambda cr, w, h: None, tick=lambda: True)
        before = window._hud_drawing_area.queue_draw_calls
        window._window.tick(object())

        assert window.gl_display_attached is False
        assert renders == []
        assert window._hud_drawing_area.hidden is False and window._hud_drawing_area.no_show_all is False
        assert window._hud_drawing_area.queue_draw_calls == before + 1

    def test_the_gdk_window_for_a_gl_probe_is_the_realized_toplevel_s(self, window) -> None:
        gdk = window.gdk_window()

        assert window._window.realized is True
        assert gdk is window._window.get_window()

    def test_a_raising_hud_tick_still_renders_the_gl_display(self, window) -> None:
        renders: list[int] = []

        def hud_tick() -> bool:
            raise RuntimeError("tick boom")

        window.attach_gl_display(SimpleNamespace(queue_render=lambda clock: renders.append(1)), tick=hud_tick)
        window.start_hud_tick()
        assert window._window.tick() is True
        assert renders == [1]

    def test_tick_regrabs_focus_when_lost(self, window) -> None:
        """If the toplevel lost focus (e.g. user clicked another app),
        the tick callback defensively regrabs it so keyboard events
        keep being delivered here once it refocuses."""
        window._window.toplevel_focus = False
        window.start_hud_tick()
        before = window._window.grab_focus_calls
        window._window.tick()
        assert window._window.grab_focus_calls == before + 1

    def test_is_closing_tracks_teardown(self, window) -> None:
        # The frame-clock timeout reads this to drop itself in the window
        # between main_quit() and Gtk.main() returning.
        assert window.is_closing is False
        window.close()
        assert window.is_closing is True

    def test_has_keyboard_focus_follows_the_key_window(self, window) -> None:
        assert window.has_keyboard_focus is True
        window._window.toplevel_focus = False
        assert window.has_keyboard_focus is False


# --------------------------------------------------------------------------- #
# Key translation
# --------------------------------------------------------------------------- #


class TestTranslateKey:
    def test_returns_empty_string_when_keyval_name_is_none(self, fake_gi) -> None:
        from openfollow.window import GtkNativeSinkWindow

        set_keyval_mapping({99: None})
        event = SimpleNamespace(keyval=99)
        assert GtkNativeSinkWindow._translate_key(event) == ""

    def test_maps_arrow_via_gdk_key_map(self, fake_gi) -> None:
        from openfollow.window import GtkNativeSinkWindow

        set_keyval_mapping({123: "Up"})
        event = SimpleNamespace(keyval=123)
        assert GtkNativeSinkWindow._translate_key(event) == "ArrowUp"

    def test_lowercases_single_character_names(self, fake_gi) -> None:
        """An unmapped single-char name (letters produced directly by
        Gdk) lower-cases so 'A' and 'a' both surface as 'a' – matching
        the RenderCanvas convention."""
        from openfollow.window import GtkNativeSinkWindow

        set_keyval_mapping({65: "A"})
        event = SimpleNamespace(keyval=65)
        assert GtkNativeSinkWindow._translate_key(event) == "a"

    def test_preserves_multichar_unmapped_names(self, fake_gi) -> None:
        """Unmapped names longer than one character are passed through
        unchanged (e.g. `F1`, `PageUp`)."""
        from openfollow.window import GtkNativeSinkWindow

        set_keyval_mapping({200: "F1"})
        event = SimpleNamespace(keyval=200)
        assert GtkNativeSinkWindow._translate_key(event) == "F1"


# --------------------------------------------------------------------------- #
# Keyboard / pointer / scroll event dispatch
# --------------------------------------------------------------------------- #


class TestEventDispatch:
    def _register_key_table(self) -> None:
        set_keyval_mapping({1: "Up", 2: "Down", 3: "A"})

    def _handler_list(self, window, event: str) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        window.add_event_handler(collected.append, event)
        return collected

    def test_key_press_emits_translated_key_down(self, window) -> None:
        self._register_key_table()
        received = self._handler_list(window, "key_down")

        event = SimpleNamespace(keyval=1)
        result = window._window.fire("key-press-event", event)
        assert result is True  # absorbs the signal
        assert received == [{"key": "ArrowUp"}]

    def test_key_release_emits_translated_key_up(self, window) -> None:
        self._register_key_table()
        received = self._handler_list(window, "key_up")

        event = SimpleNamespace(keyval=2)
        result = window._window.fire("key-release-event", event)
        assert result is True
        assert received == [{"key": "ArrowDown"}]

    def test_key_press_with_unknown_name_suppresses_event(self, window) -> None:
        """When ``Gdk.keyval_name`` returns None, ``_translate_key``
        returns "" – the window silently drops the event rather than
        emitting an empty-string key to subscribers."""
        set_keyval_mapping({9999: None})
        received = self._handler_list(window, "key_down")

        window._window.fire("key-press-event", SimpleNamespace(keyval=9999))
        assert received == []

    def test_key_release_with_unknown_name_suppresses_event(self, window) -> None:
        set_keyval_mapping({8888: None})
        received = self._handler_list(window, "key_up")

        window._window.fire("key-release-event", SimpleNamespace(keyval=8888))
        assert received == []

    def test_a_late_echo_is_kept_from_the_overlay(self, window) -> None:
        """A key_down a handler marks as the late echo of a polled press never reaches the WebView."""
        self._register_key_table()
        window.add_event_handler(lambda event: event.update(late_echo=True), "key_down")
        window.add_overlay_widget(_FakeVideoWidget())
        assert window._window.fire("key-press-event", SimpleNamespace(keyval=3)) is True

    def test_key_press_returns_false_when_overlay_active(self, window) -> None:
        self._register_key_table()
        received = self._handler_list(window, "key_down")
        widget = _FakeVideoWidget()
        window.add_overlay_widget(widget)

        result = window._window.fire("key-press-event", SimpleNamespace(keyval=3))

        assert result is False
        # The emit still runs – downstream handlers (e.g. on_key_down
        # in app_modes) own the ``_browser_active`` gating.
        assert received == [{"key": "a"}]

    def test_key_release_returns_false_when_overlay_active(self, window) -> None:
        self._register_key_table()
        received = self._handler_list(window, "key_up")
        widget = _FakeVideoWidget()
        window.add_overlay_widget(widget)

        result = window._window.fire("key-release-event", SimpleNamespace(keyval=3))

        assert result is False
        assert received == [{"key": "a"}]

    @pytest.mark.parametrize(
        "platform,batched",
        [("darwin", True), ("linux", False), ("win32", False)],
    )
    def test_platform_decides_whether_scroll_is_batched(self, fake_gi, monkeypatch, platform, batched) -> None:
        # The behaviour tests pin the flag so both branches run on every host,
        # which leaves the detection itself uncovered. This is the test that
        # fails if the platform check is inverted or dropped.
        monkeypatch.setattr(sys, "platform", platform)
        from openfollow.window import GtkNativeSinkWindow

        win = GtkNativeSinkWindow(width=1280, height=720, title="Test")
        assert win._scroll_is_batched is batched

    def test_scroll_event_normalises_smooth_delta_to_unit_tick(self, window) -> None:
        # Where one event is one detent, the magnitude is an arbitrary per-device
        # scale, so one notch is exactly one ``mouse_wheel_z_step`` whatever the
        # device reports. GTK dy > 0 is scroll *down* (emit -1); dy < 0 is up
        # (+1). The magnitudes here (1.5, -2.0, 2.5) must NOT scale the tick.
        # Pinned rather than inherited from the host: neither CI nor the Pi gate
        # runs on the batched platform, so an unpinned flag tests whichever
        # branch the developer happens to be on.
        window._scroll_is_batched = False
        received = self._handler_list(window, "wheel")

        for delta in (1.5, 2.5):  # scroll down at different per-notch magnitudes
            window._window.fire(
                "scroll-event",
                SimpleNamespace(
                    get_scroll_deltas=lambda d=delta: (True, 0.0, d),
                    direction=FakeGdkScrollDirection.SMOOTH,
                ),
            )
        window._window.fire(
            "scroll-event",
            SimpleNamespace(
                get_scroll_deltas=lambda: (True, 0.0, -2.0),
                direction=FakeGdkScrollDirection.SMOOTH,
            ),
        )
        assert received == [{"dy": -1.0}, {"dy": -1.0}, {"dy": 1.0}]

    def test_scroll_event_horizontal_smooth_delta_emits_nothing(self, window) -> None:
        # A horizontal-only smooth event (dy == 0) must not emit a vertical tick.
        received = self._handler_list(window, "wheel")
        window._window.fire(
            "scroll-event",
            SimpleNamespace(
                get_scroll_deltas=lambda: (True, 1.5, 0.0),
                direction=FakeGdkScrollDirection.SMOOTH,
            ),
        )
        assert received == []

    def test_scroll_event_counts_batched_clicks(self, window) -> None:
        # Scroll acceleration sizes one click by how fast the wheel turned (~13
        # slow, ~103 fast), so every event is at least one click; only a fast
        # flick's batched event, a multiple of ~103, counts as several.
        window._scroll_is_batched = True
        received = self._handler_list(window, "wheel")
        for delta in (-13.0, -103.0, 50.0, -309.0, -822.0):
            window._window.fire(
                "scroll-event",
                SimpleNamespace(
                    get_scroll_deltas=lambda d=delta: (True, 0.0, d),
                    direction=FakeGdkScrollDirection.SMOOTH,
                ),
            )
        assert [r["dy"] for r in received] == [1.0, 1.0, -1.0, 3.0, 8.0]

    @pytest.mark.parametrize(
        ("polled", "key", "ticks"),
        [
            (True, True, [-1.0]),
            (True, False, []),  # macOS: scrolled while another window is key
            (False, True, [-1.0]),
            (False, False, [-1.0]),  # Linux/Pi: GTK scrolls only this window, as before
        ],
    )
    def test_scroll_needs_the_key_window_only_on_macos(self, window, polled: bool, key: bool, ticks) -> None:
        window._pointer_poll = polled
        window._scroll_is_batched = False
        window._window.toplevel_focus = key
        received = self._handler_list(window, "wheel")
        handled = window._window.fire(
            "scroll-event",
            SimpleNamespace(get_scroll_deltas=lambda: (True, 0.0, 1.0), direction=FakeGdkScrollDirection.SMOOTH),
        )
        assert [r["dy"] for r in received] == ticks
        assert handled is True

    def test_scroll_one_notch_pair_emits_single_tick(self, window) -> None:
        # Real devices emit a legacy discrete UP/DOWN event AND a smooth event
        # per wheel notch. Only the smooth one is processed; handling both would
        # double-count and move Z two steps per notch. One notch up = discrete
        # UP (ok=False) followed by smooth (ok=True, dy=-1.5) -> a single +1.
        window._scroll_is_batched = False
        received = self._handler_list(window, "wheel")
        window._window.fire(
            "scroll-event",
            SimpleNamespace(
                get_scroll_deltas=lambda: (False, 0.0, 0.0),
                direction=FakeGdkScrollDirection.UP,
            ),
        )
        window._window.fire(
            "scroll-event",
            SimpleNamespace(
                get_scroll_deltas=lambda: (True, 0.0, -1.5),
                direction=FakeGdkScrollDirection.SMOOTH,
            ),
        )
        assert received == [{"dy": 1.0}]

    def test_scroll_emulated_discrete_is_ignored(self, window) -> None:
        """A pointer-emulated discrete event (the duplicate GDK synthesises for
        each smooth notch) emits nothing, so a notch isn't counted twice."""
        received = self._handler_list(window, "wheel")
        for direction in (FakeGdkScrollDirection.UP, FakeGdkScrollDirection.DOWN):
            window._window.fire(
                "scroll-event",
                SimpleNamespace(
                    get_scroll_deltas=lambda: (False, 0.0, 0.0),
                    direction=direction,
                    get_pointer_emulated=lambda: True,
                ),
            )
        assert received == []

    def test_scroll_discrete_only_device_drives_wheel(self, window) -> None:
        """A genuine discrete-only device (not pointer-emulated, never emits a
        smooth event) still drives wheel-Z: UP -> +1, DOWN -> -1."""
        received = self._handler_list(window, "wheel")
        for direction in (FakeGdkScrollDirection.UP, FakeGdkScrollDirection.DOWN):
            window._window.fire(
                "scroll-event",
                SimpleNamespace(
                    get_scroll_deltas=lambda: (False, 0.0, 0.0),
                    direction=direction,
                    get_pointer_emulated=lambda: False,
                ),
            )
        assert received == [{"dy": 1.0}, {"dy": -1.0}]

    def test_scroll_discrete_only_horizontal_emits_nothing(self, window) -> None:
        """A non-emulated discrete LEFT/RIGHT event has no vertical semantics, so
        it falls through the discrete fallback without emitting."""
        received = self._handler_list(window, "wheel")
        for direction in (FakeGdkScrollDirection.LEFT, FakeGdkScrollDirection.RIGHT):
            window._window.fire(
                "scroll-event",
                SimpleNamespace(
                    get_scroll_deltas=lambda: (False, 0.0, 0.0),
                    direction=direction,
                    get_pointer_emulated=lambda: False,
                ),
            )
        assert received == []

    def test_scroll_discrete_without_emulated_accessor_is_dropped(self, window) -> None:
        """When GDK's pointer-emulated accessor is unavailable the discrete event
        is treated as a duplicate (dropped), preserving smooth-authoritative
        behaviour rather than risking a double count."""
        received = self._handler_list(window, "wheel")
        window._window.fire(
            "scroll-event",
            SimpleNamespace(
                get_scroll_deltas=lambda: (False, 0.0, 0.0),
                direction=FakeGdkScrollDirection.UP,
            ),
        )
        assert received == []

    def test_scroll_event_other_direction_emits_nothing(self, window) -> None:
        """LEFT/RIGHT scroll is a no-op: the app has no horizontal
        scroll semantics, and we'd rather drop the event than emit a
        confusing ``dy=0`` signal."""
        received = self._handler_list(window, "wheel")

        event = SimpleNamespace(
            get_scroll_deltas=lambda: (False, 0.0, 0.0),
            direction=FakeGdkScrollDirection.LEFT,
        )
        window._window.fire("scroll-event", event)
        assert received == []

    def test_button_press_and_release_payloads(self, window) -> None:
        window._pointer_poll = False  # GTK path (Linux/Pi): handlers emit directly
        downs = self._handler_list(window, "pointer_down")
        ups = self._handler_list(window, "pointer_up")

        press = SimpleNamespace(x=12.0, y=34.0, button=1)
        release = SimpleNamespace(x=56.0, y=78.0, button=3)
        window._window.fire("button-press-event", press)
        window._window.fire("button-release-event", release)

        assert downs == [{"x": 12.0, "y": 34.0, "button": 1}]
        assert ups == [{"x": 56.0, "y": 78.0, "button": 3}]

    def test_motion_event_payload(self, window) -> None:
        window._pointer_poll = False  # GTK path (Linux/Pi): handler emits directly
        moves = self._handler_list(window, "pointer_move")
        window._window.fire("motion-notify-event", SimpleNamespace(x=100.0, y=200.0))
        assert moves == [{"x": 100.0, "y": 200.0}]

    def test_gtk_pointer_handlers_defer_to_poll_on_macos(self, window) -> None:
        # macOS: the per-frame poll is the authoritative pointer source. GTK also
        # delivers these intermittently, and a duplicated right-click would read as
        # a double-click (reset). While polling is active the GTK button/motion
        # handlers must emit nothing so one physical click is exactly one event.
        window._pointer_poll = True
        downs = self._handler_list(window, "pointer_down")
        ups = self._handler_list(window, "pointer_up")
        moves = self._handler_list(window, "pointer_move")

        window._window.fire("button-press-event", SimpleNamespace(x=12.0, y=34.0, button=3))
        window._window.fire("button-release-event", SimpleNamespace(x=12.0, y=34.0, button=3))
        window._window.fire("motion-notify-event", SimpleNamespace(x=100.0, y=200.0))

        assert downs == []
        assert ups == []
        assert moves == []

    def test_configure_event_emits_resize(self, window) -> None:
        resizes = self._handler_list(window, "resize")
        window._window.fire("configure-event", SimpleNamespace(width=1366, height=768))
        assert resizes == [{"width": 1366, "height": 768}]

    def test_configure_event_handler_returns_false(self, window) -> None:
        """The configure handler returns False so GTK continues its
        default re-layout; returning True would freeze the window."""
        self._handler_list(window, "resize")
        result = window._window.fire("configure-event", SimpleNamespace(width=1, height=1))
        assert result is False

    def test_delete_event_closes_and_quits(self, window) -> None:
        closes = self._handler_list(window, "close")
        window._window.fire("delete-event", SimpleNamespace())
        assert closes == [{}]
        assert window._closing is True
        assert FakeGtk.main_quit_calls == 1

    def test_focus_out_event_emits_blur(self, window) -> None:
        blurs = self._handler_list(window, "blur")
        result = window._window.fire("focus-out-event", SimpleNamespace())
        assert blurs == [{}]
        # Returns False so GTK keeps its default focus handling.
        assert result is False


# --------------------------------------------------------------------------- #
# macOS Cmd+Q quit handling
# --------------------------------------------------------------------------- #


class TestMacOsQuit:
    """The Quartz bundle has no app menu, so Cmd+Q is otherwise unbound and
    falls through to the ``q`` action binding. The window intercepts it and
    routes to the graceful close path – but only on macOS, and only when the
    Command modifier is actually present, so the normal ``q`` action still
    works."""

    def _q_event(self, *, state: int) -> SimpleNamespace:
        set_keyval_mapping({17: "q"})
        return SimpleNamespace(keyval=17, state=state)

    def test_cmd_q_on_macos_quits_gracefully(self, window, monkeypatch) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        closes: list[dict[str, Any]] = []
        key_downs: list[dict[str, Any]] = []
        window.add_event_handler(closes.append, "close")
        window.add_event_handler(key_downs.append, "key_down")

        result = window._window.fire(
            "key-press-event",
            self._q_event(state=FakeGdkModifierType.MOD2_MASK),
        )

        # Routed to the graceful close path – not emitted as a 'q' nudge.
        assert result is True
        assert closes == [{}]
        assert key_downs == []
        assert window._closing is True
        assert FakeGtk.main_quit_calls == 1

    def test_cmd_q_via_meta_mask_also_quits(self, window, monkeypatch) -> None:
        """Some GTK-Quartz builds surface Command as META rather than MOD2."""
        monkeypatch.setattr(sys, "platform", "darwin")
        closes: list[dict[str, Any]] = []
        window.add_event_handler(closes.append, "close")

        window._window.fire(
            "key-press-event",
            self._q_event(state=FakeGdkModifierType.META_MASK),
        )

        assert closes == [{}]
        assert FakeGtk.main_quit_calls == 1

    def test_plain_q_on_macos_is_normal_key_down(self, window, monkeypatch) -> None:
        """Without the Command modifier, 'q' must keep driving its action
        binding (raise marker Z) rather than quitting the app."""
        monkeypatch.setattr(sys, "platform", "darwin")
        key_downs: list[dict[str, Any]] = []
        window.add_event_handler(key_downs.append, "key_down")

        result = window._window.fire("key-press-event", self._q_event(state=0))

        assert key_downs == [{"key": "q"}]
        assert FakeGtk.main_quit_calls == 0
        assert window._closing is False
        # No overlay mounted → absorbs the event.
        assert result is True

    def test_cmd_q_on_linux_is_normal_key_down(self, window, monkeypatch) -> None:
        """On Linux MOD2 is NumLock, not Command – NumLock+q must not quit."""
        monkeypatch.setattr(sys, "platform", "linux")
        key_downs: list[dict[str, Any]] = []
        window.add_event_handler(key_downs.append, "key_down")

        window._window.fire(
            "key-press-event",
            self._q_event(state=FakeGdkModifierType.MOD2_MASK),
        )

        assert key_downs == [{"key": "q"}]
        assert FakeGtk.main_quit_calls == 0
        assert window._closing is False

    def test_cmd_plus_other_key_on_macos_does_not_quit(self, window, monkeypatch) -> None:
        """Only Cmd+Q is intercepted – Cmd+<other> falls through normally."""
        monkeypatch.setattr(sys, "platform", "darwin")
        set_keyval_mapping({3: "A"})
        key_downs: list[dict[str, Any]] = []
        window.add_event_handler(key_downs.append, "key_down")

        window._window.fire(
            "key-press-event",
            SimpleNamespace(keyval=3, state=FakeGdkModifierType.MOD2_MASK),
        )

        assert key_downs == [{"key": "a"}]
        assert FakeGtk.main_quit_calls == 0

    def test_key_event_without_state_attr_does_not_crash(self, window, monkeypatch) -> None:
        """Defensive: a key event lacking ``.state`` (some synthetic events)
        must fall through to normal handling, not raise."""
        monkeypatch.setattr(sys, "platform", "darwin")
        set_keyval_mapping({17: "q"})
        key_downs: list[dict[str, Any]] = []
        window.add_event_handler(key_downs.append, "key_down")

        window._window.fire("key-press-event", SimpleNamespace(keyval=17))

        assert key_downs == [{"key": "q"}]
        assert FakeGtk.main_quit_calls == 0


# --------------------------------------------------------------------------- #
# macOS pointer polling
# --------------------------------------------------------------------------- #


class _PollSurface:
    """Fake realised Gdk.Window returning scripted device positions."""

    def __init__(self, samples: list[tuple[int, int, int]]) -> None:
        self._samples = samples
        self._i = 0

    def get_device_position(self, _device: Any) -> tuple[Any, int, int, int]:
        x, y, mask = self._samples[min(self._i, len(self._samples) - 1)]
        self._i += 1
        return (None, x, y, mask)


_B1 = FakeGdkModifierType.BUTTON1_MASK
_B2 = FakeGdkModifierType.BUTTON2_MASK
_B3 = FakeGdkModifierType.BUTTON3_MASK
_B4 = FakeGdkModifierType.BUTTON4_MASK
_B5 = FakeGdkModifierType.BUTTON5_MASK
_CTRL = FakeGdkModifierType.CONTROL_MASK


class _PointerFrames:
    """Drives ``poll_pointer`` one frame at a time on a 1280x720 canvas.

    Each frame sets the pointer, the buttons, whether the Operator Screen is the
    key window, and whether a mouse-down at the pointer would land on it.
    """

    def __init__(self, window: Any) -> None:
        self._window = window
        self._sample = (0, 0, 0)
        self._over = True
        self.probes = 0
        self.events: list[tuple[str, dict[str, Any]]] = []
        window._pointer_poll = True
        window._pointer_device = object()
        window._pointer_probe = self._probe
        window._box._alloc_w = 1280
        window._box._alloc_h = 720
        window._window._gdk_window = SimpleNamespace(get_device_position=lambda _device: (None, *self._sample))
        for kind in ("pointer_down", "pointer_move", "pointer_up"):
            window.add_event_handler(lambda payload, kind=kind: self.events.append((kind, payload)), kind)

    def _probe(self) -> bool:
        self.probes += 1
        return self._over

    def poll(self, x: int, y: int, mask: int = 0, *, key: bool = True, over: bool = True) -> None:
        self._sample = (x, y, mask)
        self._over = over
        self._window._window.toplevel_focus = key
        self._window.poll_pointer()


class TestPointerPoll:
    """On macOS the window polls the pointer each frame and synthesises the
    same pointer events the GTK signal handlers would."""

    def _handler_list(self, window, event: str) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        window.add_event_handler(collected.append, event)
        return collected

    # --- edge detection -------------------------------------------------

    def test_left_press_over_canvas_grabs(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1)
        assert frames.events == [("pointer_down", {"x": 100, "y": 200, "button": 1})]

    @pytest.mark.parametrize(("x", "y"), [(-5, 200), (1280, 200), (100, -1), (100, 720)])
    def test_press_outside_canvas_does_not_grab(self, window, x: int, y: int) -> None:
        frames = _PointerFrames(window)
        frames.poll(x, y, _B1)
        assert frames.events == []

    def test_right_press_over_canvas_emits_button3(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(10, 10)
        frames.poll(10, 10, _B3)
        assert frames.events == [
            ("pointer_move", {"x": 10, "y": 10}),
            ("pointer_down", {"x": 10, "y": 10, "button": 3}),
        ]

    def test_position_change_emits_move(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(10, 10)
        frames.poll(30, 40)
        assert frames.events == [
            ("pointer_move", {"x": 10, "y": 10}),
            ("pointer_move", {"x": 30, "y": 40}),
        ]

    def test_unchanged_position_emits_nothing(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(30, 40)
        frames.events.clear()
        frames.poll(30, 40)
        assert frames.events == []

    def test_no_move_on_grab_frame(self, window) -> None:
        # Cursor moved AND left-pressed in one frame: only the grab is emitted
        # so it seeds its baseline without yanking the marker.
        frames = _PointerFrames(window)
        frames.poll(10, 10)
        frames.events.clear()
        frames.poll(50, 60, _B1)
        assert frames.events == [("pointer_down", {"x": 50, "y": 60, "button": 1})]

    def test_no_move_when_outside_canvas(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(10, 10)
        frames.events.clear()
        frames.poll(1300, 99)
        assert frames.events == []

    def test_held_button_is_not_a_new_press(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(10, 10, _B1)
        frames.events.clear()
        frames.poll(10, 10, _B1)
        assert frames.events == []

    def test_both_buttons_pressed_together_both_count(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(10, 10, _B1 | _B3)
        assert frames.events == [
            ("pointer_down", {"x": 10, "y": 10, "button": 1}),
            ("pointer_down", {"x": 10, "y": 10, "button": 3}),
        ]

    def test_press_whose_handler_raised_is_not_emitted_again(self, window) -> None:
        frames = _PointerFrames(window)

        def _boom(_payload: dict[str, Any]) -> None:
            raise RuntimeError("handler boom")

        window.add_event_handler(_boom, "pointer_down")
        with pytest.raises(RuntimeError):
            frames.poll(100, 200, _B1)
        frames.poll(100, 200, _B1)
        assert frames.events == [("pointer_down", {"x": 100, "y": 200, "button": 1})]

    # --- ownership: only the Operator Screen's own presses act -----------

    def test_click_in_a_window_over_the_screen_grabs_nothing(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1, over=False)
        frames.poll(100, 200, over=False)
        assert frames.events == []

    def test_double_right_click_in_a_window_over_the_screen_does_nothing(self, window) -> None:
        frames = _PointerFrames(window)
        for mask in (_B3, 0, _B3, 0):
            frames.poll(100, 200, mask, over=False)
        assert frames.events == []

    def test_moves_in_a_window_over_the_screen_do_not_steer(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1)
        frames.events.clear()
        frames.poll(100, 200)  # released: the grab stays, the marker follows moves
        frames.events.clear()
        frames.poll(140, 260, over=False)
        frames.poll(180, 300, over=False)
        assert frames.events == []
        frames.poll(200, 320)
        assert frames.events == [("pointer_move", {"x": 200, "y": 320})]

    def test_nothing_acts_while_another_window_is_key(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(10, 10)
        frames.events.clear()
        frames.poll(100, 200, _B1, key=False)
        frames.poll(100, 200, key=False)
        frames.poll(140, 260, key=False)
        frames.poll(140, 260, _B3, key=False)
        assert frames.events == []

    def test_press_that_started_while_another_window_was_key_stays_ignored(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1, key=False)
        frames.poll(100, 200, _B1)
        frames.poll(140, 260, _B1)
        assert frames.events == []
        frames.poll(140, 260)
        frames.poll(140, 260, _B1)
        assert frames.events == [("pointer_down", {"x": 140, "y": 260, "button": 1})]

    def test_press_on_the_frame_the_screen_becomes_key_is_ignored(self, window) -> None:
        # The click that brings the Operator Screen to the front only activates it.
        frames = _PointerFrames(window)
        frames.poll(100, 200, key=False)
        frames.poll(100, 200, _B1)
        frames.poll(100, 200)
        assert frames.events == []
        frames.poll(100, 200, _B1)
        assert frames.events == [("pointer_down", {"x": 100, "y": 200, "button": 1})]

    def test_drag_started_on_the_screen_keeps_steering_over_a_window_above_it(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1)
        frames.poll(140, 260, _B1, over=False)
        assert frames.events == [
            ("pointer_down", {"x": 100, "y": 200, "button": 1}),
            ("pointer_move", {"x": 140, "y": 260}),
        ]

    def test_drag_started_in_a_window_above_the_screen_steers_nothing(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1)
        frames.poll(100, 200)
        frames.events.clear()
        frames.poll(120, 220, _B1, over=False)
        frames.poll(140, 260, _B1)
        frames.poll(180, 300, _B1)
        assert frames.events == []
        frames.poll(180, 300)
        frames.poll(200, 320)
        assert frames.events == [("pointer_move", {"x": 200, "y": 320})]

    def test_press_outside_the_canvas_dragged_onto_it_steers_nothing(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1)
        frames.poll(100, 200)
        frames.events.clear()
        frames.poll(100, -10, _B1)  # the title bar
        frames.poll(140, 260, _B1)
        assert frames.events == []

    def test_drag_stops_steering_once_another_window_is_key(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1)
        frames.events.clear()
        frames.poll(140, 260, _B1, key=False)
        assert frames.events == []

    def test_press_the_window_did_not_take_stops_a_drag_it_took(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1)
        frames.events.clear()
        frames.poll(140, 260, _B1 | _B3, over=False)
        frames.poll(160, 280, _B1 | _B3)
        assert frames.events == []
        frames.poll(180, 300, _B1)
        assert frames.events == [("pointer_move", {"x": 180, "y": 300})]

    @pytest.mark.parametrize(("mask", "button"), [(_B2, 2), (_B4, 4), (_B5, 5)])
    def test_every_button_keeps_its_owner(self, window, mask: int, button: int) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1)
        frames.poll(100, 200)
        frames.events.clear()
        frames.poll(120, 220, mask, over=False)
        frames.poll(140, 260, mask)
        assert frames.events == []
        frames.poll(140, 260)
        frames.poll(140, 260, mask)
        assert frames.events == [("pointer_down", {"x": 140, "y": 260, "button": button})]

    def test_control_click_is_a_right_click_latched_until_release(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200)
        frames.events.clear()
        frames.poll(100, 200, _B1 | _CTRL)
        frames.poll(120, 220, _B1)  # Control let go first: still the same right press
        frames.poll(120, 220)
        frames.poll(130, 230, _B1)  # a plain click afterwards grabs
        assert frames.events == [
            ("pointer_down", {"x": 100, "y": 200, "button": 3}),
            ("pointer_move", {"x": 120, "y": 220}),
            ("pointer_up", {"x": 120, "y": 220, "button": 3}),
            ("pointer_down", {"x": 130, "y": 230, "button": 1}),
        ]

    def test_control_during_a_drag_keeps_the_grab(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1)
        frames.poll(120, 220, _B1 | _CTRL)
        frames.poll(140, 240, _B1)
        assert frames.events == [
            ("pointer_down", {"x": 100, "y": 200, "button": 1}),
            ("pointer_move", {"x": 120, "y": 220}),
            ("pointer_move", {"x": 140, "y": 240}),
        ]

    @pytest.mark.parametrize(
        ("key", "over"), [(False, True), (True, False)], ids=["another-window-key", "window-above"]
    )
    def test_control_click_the_screen_did_not_take_does_nothing(self, window, key: bool, over: bool) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, key=key, over=over)
        frames.events.clear()
        frames.poll(100, 200, _B1 | _CTRL, key=key, over=over)
        frames.poll(100, 200, _B1, key=key, over=over)
        assert frames.events == []

    def test_control_click_that_activates_the_screen_releases_nothing(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, key=False)
        frames.poll(100, 200, _B1 | _CTRL)  # the frame the Operator Screen becomes key
        frames.poll(100, 200, _B1)  # Control let go: still not a grab
        frames.poll(100, 200)
        frames.poll(100, 200, _B1 | _CTRL)
        assert frames.events == [("pointer_down", {"x": 100, "y": 200, "button": 3})]

    def test_drag_the_window_took_is_not_hit_tested(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1)
        asked = frames.probes
        frames.poll(140, 260, _B1)
        frames.poll(180, 300, _B1)
        assert frames.probes == asked
        assert frames.events == [
            ("pointer_down", {"x": 100, "y": 200, "button": 1}),
            ("pointer_move", {"x": 140, "y": 260}),
            ("pointer_move", {"x": 180, "y": 300}),
        ]

    def test_still_pointer_is_not_hit_tested(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200)
        asked = frames.probes
        frames.poll(100, 200)
        frames.poll(1300, 200)
        frames.poll(1300, 200, _B1)
        frames.poll(100, 200, key=False)
        assert frames.probes == asked

    # --- the hit-test behind it -------------------------------------------

    def test_hit_test_is_built_on_first_use(self, window, monkeypatch) -> None:
        import openfollow.window as window_module

        built: list[bool] = []

        class _Probe:
            def __init__(self) -> None:
                built.append(True)

            def __call__(self) -> bool:
                return False

        monkeypatch.setattr(window_module, "_AppKitPointerProbe", _Probe)
        frames = _PointerFrames(window)
        window._pointer_probe = None
        frames.poll(100, 200)
        frames.poll(100, 200, _B1)
        assert built == [True]
        assert frames.events == []

    def test_without_a_hit_test_the_canvas_counts_as_the_screen(self, window, monkeypatch, caplog) -> None:
        import logging

        import openfollow.window as window_module

        def _unavailable() -> Any:
            raise OSError("no AppKit")

        monkeypatch.setattr(window_module, "_AppKitPointerProbe", _unavailable)
        frames = _PointerFrames(window)
        window._pointer_probe = None
        with caplog.at_level(logging.WARNING, logger="openfollow.window"):
            frames.poll(100, 200, _B1)
            frames.poll(140, 260, _B1)
        assert frames.events == [
            ("pointer_down", {"x": 100, "y": 200, "button": 1}),
            ("pointer_move", {"x": 140, "y": 260}),
        ]
        assert [r.levelname for r in caplog.records] == ["WARNING"]

    def test_a_release_is_reported_even_outside_the_canvas(self, window) -> None:
        # The Surface Lock counts held buttons: a release it never hears would keep one held for good.
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1 | _B3)
        frames.events.clear()
        frames.poll(1300, -10, key=False, over=False)
        assert frames.events == [
            ("pointer_up", {"x": 1300, "y": -10, "button": 1}),
            ("pointer_up", {"x": 1300, "y": -10, "button": 3}),
        ]

    def test_a_press_the_window_did_not_take_reports_no_release(self, window) -> None:
        frames = _PointerFrames(window)
        frames.poll(100, 200, _B1, over=False)
        frames.poll(100, 200)
        assert frames.events == []

    # --- poll_pointer integration (GDK read -> emit) --------------------

    def test_poll_pointer_is_noop_when_disabled(self, window) -> None:
        window._pointer_poll = False
        downs = self._handler_list(window, "pointer_down")
        window.poll_pointer()
        assert downs == []

    def test_poll_pointer_emits_grab_then_move(self, window) -> None:
        window._pointer_poll = True
        window._pointer_device = object()  # skip the lazy Gdk.Display acquire
        window._pointer_probe = lambda: True
        window._box._alloc_w = 1280
        window._box._alloc_h = 720
        window._window._gdk_window = _PollSurface(
            [
                (100, 200, _B1),  # left button down over canvas -> grab
                (140, 260, _B1),  # held + moved -> move
                (140, 260, 0),  # released
            ]
        )
        downs = self._handler_list(window, "pointer_down")
        moves = self._handler_list(window, "pointer_move")
        for _ in range(3):
            window.poll_pointer()
        assert downs == [{"x": 100, "y": 200, "button": 1}]
        assert moves == [{"x": 140, "y": 260}]

    def test_poll_pointer_disables_when_device_unavailable(self, window) -> None:
        # Lazy acquisition fails (FakeGdk has no Display) -> polling disables
        # itself rather than retrying every frame.
        window._pointer_poll = True
        window._pointer_device = None
        downs = self._handler_list(window, "pointer_down")
        window.poll_pointer()
        assert window._pointer_poll is False
        assert downs == []

    def test_poll_pointer_noop_when_window_not_realized(self, window) -> None:
        window._pointer_poll = True
        window._pointer_device = object()
        window._window._gdk_window = None  # pre-realize
        downs = self._handler_list(window, "pointer_down")
        window.poll_pointer()
        assert downs == []

    def test_poll_pointer_acquires_device_lazily(self, window, monkeypatch) -> None:
        class _Seat:
            def get_pointer(self) -> Any:
                return object()

        class _Display:
            @staticmethod
            def get_default() -> Any:
                return SimpleNamespace(get_default_seat=lambda: _Seat())

        monkeypatch.setattr(window._Gdk, "Display", _Display, raising=False)
        window._pointer_poll = True
        window._pointer_device = None
        window._pointer_probe = lambda: True
        window._box._alloc_w = 1280
        window._box._alloc_h = 720
        window._window._gdk_window = _PollSurface([(100, 200, _B1)])
        downs = self._handler_list(window, "pointer_down")
        window.poll_pointer()
        assert window._pointer_device is not None  # acquired on first poll
        assert downs == [{"x": 100, "y": 200, "button": 1}]

    def test_pointer_poll_error_in_tick_is_isolated(self, window, caplog) -> None:
        class _Raising:
            def get_device_position(self, _device: Any) -> Any:
                raise RuntimeError("poll boom")

        window._pointer_poll = True
        window._pointer_device = object()
        window._window._gdk_window = _Raising()
        window.start_hud_tick()
        import logging

        with caplog.at_level(logging.ERROR):
            assert window._window.tick() is True
        assert any("Pointer poll failed" in rec.message for rec in caplog.records)


# --------------------------------------------------------------------------- #
# macOS: which window a mouse-down at the pointer lands on
# --------------------------------------------------------------------------- #


class _FakeCFunction:
    """A ctypes function stand-in: settable ``restype`` / ``argtypes``, scripted reply."""

    def __init__(self, reply: Callable[..., Any]) -> None:
        self.restype: Any = None
        self.argtypes: Any = None
        self.selectors: list[bytes] = []
        self._reply = reply

    def __call__(self, *args: Any) -> Any:
        return self._reply(self, *args)


class _FakeObjc:
    """libobjc stand-in: classes and selectors are their names, messages answer from ``replies``."""

    def __init__(self, replies: dict[bytes, Callable[..., Any]], missing: frozenset[bytes]) -> None:
        self.objc_getClass = _FakeCFunction(lambda _fn, name: None if name in missing else name)
        self.sel_registerName = _FakeCFunction(lambda _fn, name: name)
        self.sends: list[_FakeCFunction] = []
        self.messages: list[tuple[Any, bytes, tuple[Any, ...]]] = []
        self._replies = replies

    def __getitem__(self, name: str) -> _FakeCFunction:
        assert name == "objc_msgSend"
        fn = _FakeCFunction(self._send)
        self.sends.append(fn)
        return fn

    def _send(self, fn: _FakeCFunction, receiver: Any, selector: bytes, *args: Any) -> Any:
        fn.selectors.append(selector)
        self.messages.append((receiver, selector, args))
        if receiver is None:
            return 0  # a message to nil answers 0
        return self._replies[selector](*args)


_POINT = object()


def _appkit(
    hit: int = 42, key_window: Any = "screen", key_number: int = 42, missing: frozenset[bytes] = frozenset()
) -> _FakeObjc:
    return _FakeObjc(
        {
            b"sharedApplication": lambda: "app",
            b"mouseLocation": lambda: _POINT,
            b"windowNumberAtPoint:belowWindowWithWindowNumber:": lambda _point, _below: hit,
            b"keyWindow": lambda: key_window,
            b"windowNumber": lambda: key_number,
        },
        missing,
    )


class TestAppKitPointerProbe:
    """AppKit's hit-test sees every app's windows, GDK's only this one's."""

    @pytest.fixture
    def load(self, monkeypatch) -> Callable[[_FakeObjc], list[str]]:
        import ctypes

        import openfollow.window as window_module

        loaded: list[str] = []

        def install(objc: _FakeObjc) -> list[str]:
            def load_library(path: str) -> Any:
                loaded.append(path)
                return objc if path == window_module._LIBOBJC else object()

            monkeypatch.setattr(ctypes.cdll, "LoadLibrary", load_library)
            return loaded

        return install

    def test_true_when_the_window_at_the_pointer_is_the_key_window(self, load) -> None:
        from openfollow.window import _AppKitPointerProbe

        objc = _appkit()
        load(objc)
        assert _AppKitPointerProbe()() is True
        assert (b"NSWindow", b"windowNumberAtPoint:belowWindowWithWindowNumber:", (_POINT, 0)) in objc.messages
        assert ("app", b"keyWindow", ()) in objc.messages
        assert ("screen", b"windowNumber", ()) in objc.messages

    @pytest.mark.parametrize(
        ("hit", "key_window", "key_number"),
        [
            (42, "screen", 7),  # another window is under the pointer
            (42, None, 0),  # no key window
            (0, None, 0),  # no window under the pointer, no key window
        ],
    )
    def test_false_when_it_is_another_window(self, load, hit: int, key_window: Any, key_number: int) -> None:
        from openfollow.window import _AppKitPointerProbe

        load(_appkit(hit, key_window, key_number))
        assert _AppKitPointerProbe()() is False

    def test_each_message_has_its_own_signature(self, load) -> None:
        import ctypes

        from openfollow.window import _AppKitPointerProbe, _NSPoint

        objc = _appkit()
        load(objc)
        _AppKitPointerProbe()()
        receiver = [ctypes.c_void_p, ctypes.c_void_p]
        signatures = {fn.selectors[0]: (fn.restype, fn.argtypes) for fn in objc.sends}
        assert signatures == {
            b"sharedApplication": (ctypes.c_void_p, receiver),
            b"mouseLocation": (_NSPoint, receiver),
            b"windowNumberAtPoint:belowWindowWithWindowNumber:": (ctypes.c_long, [*receiver, _NSPoint, ctypes.c_long]),
            b"keyWindow": (ctypes.c_void_p, receiver),
            b"windowNumber": (ctypes.c_long, receiver),
        }

    def test_loads_appkit_with_the_runtime(self, load) -> None:
        import openfollow.window as window_module

        loaded = load(_appkit())
        window_module._AppKitPointerProbe()
        assert loaded == [window_module._LIBOBJC, window_module._APPKIT]

    @pytest.mark.parametrize("missing", [b"NSEvent", b"NSWindow", b"NSApplication"])
    def test_refuses_without_appkit(self, load, missing: bytes) -> None:
        from openfollow.window import _AppKitPointerProbe

        load(_appkit(missing=frozenset({missing})))
        with pytest.raises(OSError, match="AppKit"):
            _AppKitPointerProbe()


class _CurrentEvent:
    """AppKit's current event, changed between calls the way the main loop dequeues."""

    def __init__(self, *, event: Any = "scroll", kind: int = 22, timestamp: float = 12.345, phase: int = 4) -> None:
        self.set(event=event, kind=kind, timestamp=timestamp, phase=phase)

    def set(self, *, event: Any = "scroll", kind: int = 22, timestamp: float = 12.345, phase: int = 4) -> None:
        self.event, self.kind, self.timestamp, self.phase = event, kind, timestamp, phase


def _momentum_appkit(current: _CurrentEvent | None = None, missing=frozenset()) -> _FakeObjc:
    current = current or _CurrentEvent()
    return _FakeObjc(
        {
            b"sharedApplication": lambda: "app",
            b"currentEvent": lambda: current.event,
            b"type": lambda: current.kind,
            b"timestamp": lambda: current.timestamp,
            b"momentumPhase": lambda: current.phase,
        },
        missing,
    )


class TestAppKitScrollMomentum:
    """GDK keeps no scroll phase, so AppKit's current event says whether a scroll is momentum."""

    @pytest.fixture
    def load(self, monkeypatch) -> Callable[[_FakeObjc], None]:
        import ctypes

        import openfollow.window as window_module

        def install(objc: _FakeObjc) -> None:
            monkeypatch.setattr(
                ctypes.cdll, "LoadLibrary", lambda path: objc if path == window_module._LIBOBJC else object()
            )

        return install

    @pytest.fixture
    def reader(self, load) -> tuple[Any, _CurrentEvent]:
        from openfollow.window import _AppKitScrollMomentum

        current = _CurrentEvent()
        load(_momentum_appkit(current))
        return _AppKitScrollMomentum(), current

    @pytest.mark.parametrize("phase", [1, 4, 8])
    def test_the_scrolls_own_event_is_momentum_in_any_phase(self, reader, phase: int) -> None:
        read, current = reader
        current.set(timestamp=12.345, phase=phase)
        assert read(12345) is True

    def test_the_scrolls_own_event_with_the_fingers_down_is_not(self, reader) -> None:
        read, current = reader
        current.set(timestamp=12.345, phase=0)
        assert read(12345) is False

    @pytest.mark.parametrize("current_event", [{"event": None}, {"kind": 1}])
    def test_with_no_momentum_seen_an_unmatched_scroll_counts(self, reader, current_event: dict[str, Any]) -> None:
        read, current = reader
        current.set(**current_event)
        assert read(12345) is False

    def test_a_scroll_queued_behind_momentum_it_belongs_to_is_momentum(self, reader) -> None:
        read, current = reader
        current.set(timestamp=1.000, phase=1)
        assert read(1000) is True
        current.set(timestamp=1.032, phase=4)
        assert read(1016) is True

    def test_a_finger_scroll_queued_before_the_momentum_seen_counts(self, reader) -> None:
        read, current = reader
        current.set(timestamp=1.032, phase=4)  # momentum first seen here, the swipe's own scrolls still queued
        assert read(1016) is False

    def test_a_wake_up_as_current_event_is_judged_by_the_momentum_seen(self, reader) -> None:
        read, current = reader
        current.set(timestamp=1.000, phase=1)
        read(1000)
        current.set(timestamp=1.032, phase=4)
        read(1032)
        current.set(kind=15)  # an application-defined main-loop wake-up
        assert read(1040) is True
        assert read(1032 + 250) is True
        assert read(1032 + 251) is False
        assert read(990) is False

    def test_ended_momentum_covers_only_its_own_span(self, reader) -> None:
        read, current = reader
        current.set(timestamp=1.000, phase=1)
        read(1000)
        current.set(timestamp=1.100, phase=8)
        assert read(1100) is True
        current.set(kind=15)
        assert read(1090) is True
        assert read(1110) is False

    def test_a_finger_scroll_ends_the_momentum_seen(self, reader) -> None:
        read, current = reader
        current.set(timestamp=1.000, phase=1)
        read(1000)
        current.set(timestamp=2.000, phase=0)
        assert read(2000) is False
        current.set(kind=15)
        assert read(1050) is False

    def test_new_momentum_starts_a_new_span(self, reader) -> None:
        read, current = reader
        current.set(timestamp=1.000, phase=1)
        read(1000)
        current.set(timestamp=1.100, phase=8)
        read(1100)
        current.set(timestamp=3.000, phase=4)  # a later swipe's momentum, its Began not seen
        read(3000)
        current.set(kind=15)
        assert read(1050) is False
        assert read(3010) is True

    def test_the_timestamp_wraps_like_gdks_32_bit_time(self, reader) -> None:
        read, current = reader
        current.set(timestamp=(2**32 + 7) / 1000.0, phase=4)
        assert read(7) is True
        current.set(kind=15)
        assert read(2**32 - 5) is False  # just before the wrap, so before the momentum seen
        assert read(20) is True

    def test_each_message_has_its_own_signature(self, load) -> None:
        import ctypes

        from openfollow.window import _AppKitScrollMomentum

        objc = _momentum_appkit()
        load(objc)
        _AppKitScrollMomentum()(12345)
        receiver = [ctypes.c_void_p, ctypes.c_void_p]
        signatures = {fn.selectors[0]: (fn.restype, fn.argtypes) for fn in objc.sends}
        assert signatures == {
            b"sharedApplication": (ctypes.c_void_p, receiver),
            b"currentEvent": (ctypes.c_void_p, receiver),
            b"type": (ctypes.c_ulong, receiver),
            b"timestamp": (ctypes.c_double, receiver),
            b"momentumPhase": (ctypes.c_ulong, receiver),
        }

    def test_refuses_without_appkit(self, load) -> None:
        from openfollow.window import _AppKitScrollMomentum

        load(_momentum_appkit(missing=frozenset({b"NSApplication"})))
        with pytest.raises(OSError, match="AppKit"):
            _AppKitScrollMomentum()


class TestScrollMomentum:
    """Trackpad momentum after the fingers lift never changes marker height."""

    @staticmethod
    def _scroll(window, dy: float = -13.0, time: Any = 500) -> bool:
        event = SimpleNamespace(get_scroll_deltas=lambda: (True, 0.0, dy), direction=FakeGdkScrollDirection.SMOOTH)
        if time is not None:
            event.time = time
        return window._window.fire("scroll-event", event)

    @staticmethod
    def _wheel(window) -> list[dict[str, Any]]:
        received: list[dict[str, Any]] = []
        window.add_event_handler(received.append, "wheel")
        return received

    @pytest.fixture
    def mac(self, window):
        window._pointer_poll = True
        window._scroll_is_batched = True
        window._window.toplevel_focus = True
        return window

    def test_momentum_is_dropped_on_macos(self, mac) -> None:
        mac._scroll_momentum = lambda time: time == 501
        received = self._wheel(mac)
        assert self._scroll(mac, time=500) is True
        assert self._scroll(mac, time=501) is True
        assert self._scroll(mac, time=502) is True
        assert [r["dy"] for r in received] == [1.0, 1.0]

    def test_linux_never_asks(self, window) -> None:
        window._pointer_poll = False
        window._scroll_is_batched = False
        asked: list[int] = []
        window._scroll_momentum = lambda time: asked.append(time) or True
        received = self._wheel(window)
        self._scroll(window)
        assert asked == []
        assert [r["dy"] for r in received] == [1.0]

    @pytest.mark.parametrize("time", [None, "abc"])
    def test_an_event_without_a_time_counts(self, mac, time: Any) -> None:
        mac._scroll_momentum = lambda _time: True
        received = self._wheel(mac)
        self._scroll(mac, time=time)
        assert [r["dy"] for r in received] == [1.0]

    def test_the_phase_reader_is_built_on_first_use(self, mac, monkeypatch) -> None:
        import openfollow.window as window_module

        built: list[bool] = []

        class _Reader:
            def __init__(self) -> None:
                built.append(True)

            def __call__(self, _time: int) -> bool:
                return False

        monkeypatch.setattr(window_module, "_AppKitScrollMomentum", _Reader)
        received = self._wheel(mac)
        self._scroll(mac)
        self._scroll(mac)
        assert built == [True]
        assert len(received) == 2

    def test_without_appkit_every_scroll_counts(self, mac, monkeypatch, caplog) -> None:
        import logging

        import openfollow.window as window_module

        def _unavailable() -> Any:
            raise OSError("no AppKit")

        monkeypatch.setattr(window_module, "_AppKitScrollMomentum", _unavailable)
        received = self._wheel(mac)
        with caplog.at_level(logging.WARNING, logger="openfollow.window"):
            self._scroll(mac)
            self._scroll(mac)
        assert len(received) == 2
        assert [r.levelname for r in caplog.records] == ["WARNING"]


@pytest.mark.parametrize("active", [True, False])
def test_the_window_says_whether_it_receives_keystrokes(window, active: bool) -> None:
    window._window.is_active = lambda: active
    assert window.is_active() is active


@pytest.mark.parametrize(
    ("polled", "active", "owned"),
    [(False, False, True), (True, True, True), (True, False, False)],
)
def test_a_press_is_the_window_s_unless_the_poll_saw_it_while_another_app_was_active(
    window,  # noqa: ANN001
    polled: bool,
    active: bool,
    owned: bool,
) -> None:
    window._pointer_poll = polled
    window._window.is_active = lambda: active
    assert window.owns_presses() is owned
