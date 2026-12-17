# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""GTK 3 window abstraction for GStreamer native-sink mode.

``GtkNativeSinkWindow`` wraps a GTK overlay hosting the gtksink video
widget plus a pass-through HUD DrawingArea, exposing a
RenderCanvas-compatible event API and a display-tick animation loop.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from openfollow.logging_setup import ThrottledExceptionLogger
from openfollow.runtime.overlay_layout import PictureGeometry, VideoRect, video_rect
from openfollow.video import gl_display

if TYPE_CHECKING:
    from openfollow.app import OpenFollowApp

logger = logging.getLogger(__name__)


def operator_screen_size(app: OpenFollowApp) -> tuple[int, int]:
    """The Operator Screen's size in pixels, the space pointer events and the picture share.

    The window's allocation where there is one, else the requested window size;
    ``(0, 0)`` when GTK cannot read it, so a caller skips the picture rather than
    stopping the frame loop.
    """
    canvas = app._canvas
    if canvas is None:
        return app._config.window_width, app._config.window_height
    try:
        return canvas.get_canvas_size()
    except Exception:
        logger.debug("Operator Screen size unavailable", exc_info=True)
        return 0, 0


def operator_scene_view(app: OpenFollowApp) -> VideoRect:
    """Where the scene sits on the Operator Screen: the box the active display letterboxes the picture into.

    The last source picture (``picture_geometry``) on the canvas of
    ``operator_screen_size``; the whole canvas before any picture. The GL
    display rounds its box to whole pixels, gtksink truncates. Main thread: the
    frame loop hands it to the renderer, and the mouse and the control frame
    read the screen through the same box.
    """
    width, height = operator_screen_size(app)
    receiver = app._video_receiver
    picture = PictureGeometry() if receiver is None else receiver.picture_geometry
    if getattr(app._canvas, "gl_display_attached", False):
        return gl_display.scene_view(picture.width, picture.height, width, height)
    return video_rect(width, height, picture.width, picture.height)


# GDK key name → rendercanvas-style key name
_GDK_KEY_MAP: dict[str, str] = {
    "Return": "Enter",
    "KP_Enter": "Enter",
    "Escape": "Escape",
    "Tab": "Tab",
    "Shift_L": "Shift",
    "Shift_R": "Shift",
    "Control_L": "Control",
    "Control_R": "Control",
    "Super_L": "Meta",
    "Super_R": "Meta",
    "Meta_L": "Meta",
    "Meta_R": "Meta",
    "Alt_L": "Alt",
    "Alt_R": "Alt",
    "Up": "ArrowUp",
    "Down": "ArrowDown",
    "Left": "ArrowLeft",
    "Right": "ArrowRight",
    "space": " ",
    "BackSpace": "Backspace",
    "Delete": "Delete",
    # Numeric keypad (digit keys only; operators not mapped).
    "KP_0": "Numpad0",
    "KP_1": "Numpad1",
    "KP_2": "Numpad2",
    "KP_3": "Numpad3",
    "KP_4": "Numpad4",
    "KP_5": "Numpad5",
    "KP_6": "Numpad6",
    "KP_7": "Numpad7",
    "KP_8": "Numpad8",
    "KP_9": "Numpad9",
    # URL-relevant punctuation (1-char keys for URL editor).
    "slash": "/",
    "backslash": "\\",
    "colon": ":",
    "semicolon": ";",
    "period": ".",
    "comma": ",",
    "minus": "-",
    "underscore": "_",
    "at": "@",
    "question": "?",
    "equal": "=",
    "plus": "+",
    "exclam": "!",
    "asciitilde": "~",
    "asciicircum": "^",
    "ampersand": "&",
    "asterisk": "*",
    "percent": "%",
    "dollar": "$",
    "numbersign": "#",
    "bar": "|",
    "parenleft": "(",
    "parenright": ")",
    "bracketleft": "[",
    "bracketright": "]",
    "braceleft": "{",
    "braceright": "}",
    "less": "<",
    "greater": ">",
    "apostrophe": "'",
    "quotedbl": '"',
    "grave": "`",
}


# What one wheel click reports on quartz once scroll acceleration has peaked
# (measured ~103). Used only to count the clicks a fast flick batches into one
# event; the size of a single event says how fast the wheel turned, not how far.
_SCROLL_UNIT_QUARTZ = 100.0

_LIBOBJC = "/usr/lib/libobjc.A.dylib"
_APPKIT = "/System/Library/Frameworks/AppKit.framework/AppKit"


class _NSPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _AppKit:
    """libobjc with AppKit loaded, sending typed messages."""

    def __init__(self) -> None:
        objc = ctypes.cdll.LoadLibrary(_LIBOBJC)
        ctypes.cdll.LoadLibrary(_APPKIT)
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        self._objc = objc

    def _message(self, selector: bytes, restype: Any, *argtypes: Any) -> Callable[..., Any]:
        # Indexing returns a new function object, so each message keeps its own C signature.
        send = self._objc["objc_msgSend"]
        send.restype = restype
        send.argtypes = [ctypes.c_void_p, ctypes.c_void_p, *argtypes]
        sel = self._objc.sel_registerName(selector)
        return lambda receiver, *args: send(receiver, sel, *args)


class _AppKitPointerProbe(_AppKit):
    """macOS: whether a mouse-down at the pointer would land on the key window.

    Asked only while the Operator Screen is key, so that is its own window.
    AppKit's hit-test sees every app's windows; GDK's sees only this app's.
    """

    def __init__(self) -> None:
        super().__init__()
        objc = self._objc
        self._event = objc.objc_getClass(b"NSEvent")
        self._ns_window = objc.objc_getClass(b"NSWindow")
        application = objc.objc_getClass(b"NSApplication")
        if not (self._event and self._ns_window and application):
            raise OSError("AppKit classes unavailable")
        self._app = self._message(b"sharedApplication", ctypes.c_void_p)(application)
        self._mouse_location = self._message(b"mouseLocation", _NSPoint)
        self._number_at = self._message(
            b"windowNumberAtPoint:belowWindowWithWindowNumber:", ctypes.c_long, _NSPoint, ctypes.c_long
        )
        self._key_window = self._message(b"keyWindow", ctypes.c_void_p)
        self._window_number = self._message(b"windowNumber", ctypes.c_long)

    def __call__(self) -> bool:
        number = self._number_at(self._ns_window, self._mouse_location(self._event), 0)
        # With no key window the message goes to nil and answers 0, no window's number.
        return bool(number > 0 and number == self._window_number(self._key_window(self._app)))


_NS_EVENT_TYPE_SCROLL_WHEEL = 22
_NS_EVENT_PHASE_BEGAN = 1
_NS_EVENT_PHASE_ENDS = 8 | 16  # Ended, Cancelled
_MS_WRAP = 0xFFFFFFFF
# How long after the last momentum seen a running momentum still sends scrolls.
_MOMENTUM_LAG_MS = 250


class _AppKitScrollMomentum(_AppKit):
    """macOS: whether a GDK scroll event is trackpad momentum, sent after the fingers lift.

    GDK keeps no scroll phase, but it translates one NSEvent per main-loop
    pass, so the application's current event is mostly the scroll's own; the
    GDK event's time (the NSEvent timestamp in ms) tells. While GDK's queue
    lags, the current event is a later scroll or another event (a main-loop
    wake-up), so each call also records the span of momentum it has seen, and
    a scroll it cannot match is momentum when its time lies in that span.
    """

    def __init__(self) -> None:
        super().__init__()
        application = self._objc.objc_getClass(b"NSApplication")
        if not application:
            raise OSError("AppKit classes unavailable")
        self._app = self._message(b"sharedApplication", ctypes.c_void_p)(application)
        self._current_event = self._message(b"currentEvent", ctypes.c_void_p)
        self._type = self._message(b"type", ctypes.c_ulong)
        self._timestamp = self._message(b"timestamp", ctypes.c_double)
        self._momentum_phase = self._message(b"momentumPhase", ctypes.c_ulong)
        # First and last momentum time seen, and whether that momentum has not ended yet.
        self._span: tuple[int, int, bool] | None = None

    def __call__(self, event_time: int) -> bool:
        event = self._current_event(self._app)
        if event and self._type(event) == _NS_EVENT_TYPE_SCROLL_WHEEL:
            stamp = int(self._timestamp(event) * 1000.0) & _MS_WRAP
            phase = self._momentum_phase(event)
            self._record(stamp, phase)
            if stamp == event_time:
                return bool(phase)
        if self._span is None:
            return False
        first, last, running = self._span
        if not _not_before(event_time, first):
            return False
        if running:
            return _not_before(last + _MOMENTUM_LAG_MS, event_time)
        return _not_before(last, event_time)

    def _record(self, stamp: int, phase: int) -> None:
        if not phase:
            self._span = None  # fingers on the trackpad, or a wheel: no momentum runs
            return
        running = not phase & _NS_EVENT_PHASE_ENDS
        if phase & _NS_EVENT_PHASE_BEGAN or self._span is None or not self._span[2]:
            self._span = (stamp, stamp, running)
        else:
            self._span = (self._span[0], stamp, running)


def _not_before(time_ms: int, other_ms: int) -> bool:
    """Whether 32-bit wrapping ``time_ms`` is at or after ``other_ms``."""
    return (time_ms - other_ms) & _MS_WRAP < 1 << 31


def _pointer_probe() -> Callable[[], bool]:
    try:
        return _AppKitPointerProbe()
    except (OSError, AttributeError):
        logger.warning(
            "Window under the pointer unknown: clicks in a window over the Operator Screen reach it", exc_info=True
        )
        return lambda: True


def _scroll_momentum() -> Callable[[int], bool]:
    try:
        return _AppKitScrollMomentum()
    except (OSError, AttributeError):
        logger.warning("Scroll phase unknown: trackpad momentum keeps changing marker height", exc_info=True)
        return lambda _time: False


class GtkNativeSinkWindow:
    """GTK 3 window for GStreamer native sink mode.

    Provides a RenderCanvas-compatible event API so existing event-handler
    wiring in the app works unchanged.  The ``gtksink`` video widget is
    embedded via ``embed_widget()``.
    """

    def __init__(self, width: int, height: int, title: str = "OpenFollow") -> None:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk, Gtk

        Gtk.init(None)

        self._Gtk = Gtk
        self._Gdk = Gdk

        self._window = Gtk.Window(title=title)
        self._window.set_default_size(width, height)

        self._box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._window.add(self._box)

        # Video in main slot; HUD overlay drawn above (decoupled from video).
        self._overlay = Gtk.Overlay()
        self._box.pack_start(self._overlay, True, True, 0)

        self._hud_drawing_area = Gtk.DrawingArea()
        self._hud_drawing_area.set_can_focus(False)
        self._hud_drawing_area.set_focus_on_click(False)
        self._hud_drawing_area.connect("draw", self._on_hud_draw)
        self._overlay.add_overlay(self._hud_drawing_area)
        self._overlay.set_overlay_pass_through(self._hud_drawing_area, True)
        self._hud_draw_fn: Callable[[Any, int, int], None] | None = None
        self._hud_tick: Callable[[], bool] | None = None
        # A GL display renders video and HUD together, once per refresh.
        self._gl_display: Any = None

        self._handlers: dict[str, list[Callable[[dict[str, Any]], None]]] = {}
        self._tick_callback_id: int | None = None
        self._closing = False
        self._overlay_widget: Any = None  # Currently-mounted overlay widget
        self._base_pointer_visible: bool | None = None  # Pointer visibility when no overlay
        # Tracked (widget, handler_id) for the realize→grab_focus handlers so a
        # re-embed / re-mount disconnects the prior one instead of stacking.
        self._embed_realize: tuple[Any, int] | None = None
        self._overlay_realize: tuple[Any, int] | None = None
        # macOS doesn't reliably deliver GTK pointer events to the gtksink-hosted
        # window under the GStreamer pipeline (the same reason the keyboard polls
        # Quartz instead of reading GTK key events). Poll the pointer position +
        # button state once per frame there and synthesise the same pointer
        # events; a no-op elsewhere, where the GTK signal handlers work.
        self._pointer_poll = sys.platform == "darwin"
        # Quartz batches the clicks of a fast flick into one event; libinput
        # sends one event per click instead.
        self._scroll_is_batched = sys.platform == "darwin"
        self._pointer_device: Any = None  # lazily acquired on the first poll
        self._pointer_probe: Callable[[], bool] | None = None  # built on first use
        self._scroll_momentum: Callable[[int], bool] | None = None  # built on first use
        self._poll_last_pos: tuple[int, int] | None = None
        # Held buttons, each with whether its press was the Operator Screen's.
        self._poll_held: dict[int, bool] = {}
        self._poll_was_key = True
        self._poll_ctrl_click = False
        # The pointer poll runs every frame; throttle its failure log so a
        # persistent error can't flood the journal at the display tick rate.
        self._poll_err_log = ThrottledExceptionLogger(logger, "Pointer poll failed")
        self._hud_tick_err_log = ThrottledExceptionLogger(logger, "HUD tick failed")
        # A resize asked for while the window is fullscreen waits here.
        self._pending_size: tuple[int, int] | None = None
        self._setup_events()
        self._window.show_all()

    # -- RenderCanvas-compatible API ------------------------------------------

    def add_event_handler(
        self,
        handler: Callable[[dict[str, Any]], None],
        event_type: str,
    ) -> None:
        self._handlers.setdefault(event_type, []).append(handler)

    def close(self) -> None:
        self._closing = True
        self.stop_hud_tick()
        self._Gtk.main_quit()

    def request_quit(self) -> None:
        """Quit as the close button and Cmd+Q do, unless the window is already closing."""
        if not self._closing:
            self._on_delete(None, None)

    @property
    def is_closing(self) -> bool:
        """True once the window is tearing down, before ``Gtk.main()`` returns.

        The frame-clock timeout is a GLib source that can still dispatch in that
        window; it reads this to drop itself rather than run against a
        half-torn-down app.
        """
        return self._closing

    @property
    def has_keyboard_focus(self) -> bool:
        """True while this is the key window, the one the keyboard types into."""
        return bool(self._window.has_toplevel_focus())

    # -- Extended API ---------------------------------------------------------

    def embed_widget(self, widget: Any) -> None:
        """Add, replace, or clear the video widget as the overlay's main child."""
        if widget is None:
            # Explicit clear: drop the stale widget so the canvas blanks rather
            # than keeping the last frame of a torn-down pipeline mounted.
            existing = self._overlay.get_child()
            if existing is not None:
                self._overlay.remove(existing)
                self._overlay.queue_draw()
            self._clear_realize("_embed_realize")
            return

        # Same widget re-submitted on a pipeline rebuild (NULL→PLAYING reuses
        # the shared sink). The HUD redraw path is decoupled from the video, so
        # nothing else invalidates the sink region – repaint it here. Keep the
        # fast path (no remove/add) to avoid the macOS reparent flash.
        if widget.get_parent() is self._overlay:
            widget.queue_draw()
            self._overlay.queue_draw()
            return

        # Remove existing main child (HUD area lives in add_overlay() slot).
        existing = self._overlay.get_child()
        if existing is not None:
            self._overlay.remove(existing)

        # Detach from any prior parent before re-parenting.
        current_parent = widget.get_parent()
        if current_parent is not None:
            current_parent.remove(widget)

        # Prevent video widget from stealing focus; re-grab after realized.
        widget.set_can_focus(False)
        widget.set_focus_on_click(False)
        self._overlay.add(widget)
        widget.show()
        self._track_realize("_embed_realize", widget, lambda w: self._window.grab_focus())
        self._window.grab_focus()

    def add_overlay_widget(self, widget: Any) -> None:
        """Attach widget as fullscreen overlay above HUD layer."""
        if widget is None:
            return
        current_parent = widget.get_parent()
        if current_parent is not None:
            current_parent.remove(widget)
        # Required for GTK to route keystrokes into the widget.
        widget.set_can_focus(True)
        widget.set_focus_on_click(True)
        self._track_realize("_overlay_realize", widget, lambda w: w.grab_focus())
        self._overlay.add_overlay(widget)
        widget.show()
        widget.grab_focus()
        # Mark as overlay-owned so key dispatcher lets GTK handle keystrokes.
        self._overlay_widget = widget
        # Show cursor for interactive overlay (Wayland/Cage requirement).
        self._set_pointer_visible(True)

    def remove_overlay_widget(self, widget: Any) -> None:
        """Detach widget and re-grab focus onto toplevel window."""
        if widget is None:
            return
        if widget.get_parent() is self._overlay:
            self._overlay.remove(widget)
            # Only drop the tracked realize handler when it belongs to the
            # widget being removed – removing a stale/older overlay must not
            # disconnect the currently-active overlay's focus handler.
            if self._overlay_realize is not None and self._overlay_realize[0] is widget:
                self._clear_realize("_overlay_realize")
            self._window.grab_focus()
        if self._overlay_widget is widget:
            self._overlay_widget = None
            # Restore pointer state (hidden for disabled mouse, arrow when enabled).
            self._set_pointer_visible(bool(self._base_pointer_visible))

    def _track_realize(self, slot: str, widget: Any, callback: Callable[[Any], None]) -> None:
        """Connect a ``realize`` handler, disconnecting any previously tracked
        one in ``slot`` first so repeated embeds/mounts don't stack handlers."""
        self._clear_realize(slot)
        handler_id = widget.connect("realize", callback)
        setattr(self, slot, (widget, handler_id))

    def _clear_realize(self, slot: str) -> None:
        """Disconnect and forget the realize handler tracked in ``slot``."""
        tracked = getattr(self, slot)
        if tracked is not None:
            widget, handler_id = tracked
            # GTK can already have auto-disconnected the handler during widget
            # teardown; mirror the defensive disconnect used elsewhere so a
            # clear on a tearing-down widget can't crash embed/overlay paths.
            try:
                widget.disconnect(handler_id)
            except Exception:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).exception("Failed to disconnect realize handler")
            setattr(self, slot, None)

    def set_pointer_base_visible(self, visible: bool) -> None:
        """Set pointer visibility when no overlay mounted (driven by mouse_enabled)."""
        if visible == self._base_pointer_visible:
            return
        self._base_pointer_visible = visible
        # Overlay forces pointer visible while mounted; only apply when no overlay.
        if self._overlay_widget is None:
            self._set_pointer_visible(visible)

    def _set_pointer_visible(self, visible: bool) -> None:
        """Show or hide the mouse pointer."""
        gdk_window = self._window.get_window()
        if gdk_window is None:
            return
        display = self._window.get_display()
        if not visible:
            # Use explicit blank cursor, not None (which inherits parent on X11/Wayland).
            blank: Any = self._Gdk.Cursor.new_from_name(display, "none")
            if blank is None:
                try:
                    blank = self._Gdk.Cursor.new_for_display(display, self._Gdk.CursorType.BLANK_CURSOR)
                except Exception:  # noqa: BLE001
                    blank = None
            gdk_window.set_cursor(blank)
            return
        cursor: Any = None
        # Try common cursor names, fall back to legacy enum.
        for cursor_name in ("default", "left_ptr", "arrow"):
            cursor = self._Gdk.Cursor.new_from_name(display, cursor_name)
            if cursor is not None:
                break
        if cursor is None:
            # Legacy enum (works without theme directory).
            try:
                cursor = self._Gdk.Cursor.new_for_display(
                    display,
                    self._Gdk.CursorType.LEFT_PTR,
                )
            except Exception:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).warning(
                    "No cursor theme available; pointer will stay invisible. Install adwaita-icon-theme on this host.",
                )
                return
        gdk_window.set_cursor(cursor)

    def attach_hud(self, draw_fn: Callable[[Any, int, int], None], tick: Callable[[], bool] | None = None) -> None:
        """Register the HUD draw callback; ``tick`` paces the HUD by the display and says when to redraw."""
        self._hud_draw_fn = draw_fn
        self._hud_tick = tick
        self._hud_drawing_area.queue_draw()

    def attach_gl_display(self, display: Any, tick: Callable[[], bool]) -> None:
        """Render ``display`` every display refresh in place of the Cairo HUD; ``tick`` still paces the HUD."""
        self._gl_display = display
        self._hud_tick = tick
        self._hud_drawing_area.hide()
        self._hud_drawing_area.set_no_show_all(True)

    def detach_gl_display(self) -> None:
        """Stop rendering the GL display and bring the Cairo HUD layer back; ``attach_hud`` gives it pictures."""
        self._gl_display = None
        self._hud_drawing_area.set_no_show_all(False)
        self._hud_drawing_area.show()

    @property
    def gl_display_attached(self) -> bool:
        """Whether the GL display shows the video and the HUD, in place of gtksink and the Cairo HUD."""
        return self._gl_display is not None

    def gdk_window(self) -> Any:
        """The realized toplevel's GDK window, for probing a GL context before the GL display is chosen."""
        self._window.realize()
        return self._window.get_window()

    def _on_hud_draw(self, widget: Any, cr: Any) -> bool:
        if self._hud_draw_fn is None:
            return False
        alloc = widget.get_allocation()
        try:
            self._hud_draw_fn(cr, alloc.width, alloc.height)
        except Exception:
            import logging

            logging.getLogger(__name__).exception("Unhandled exception in HUD draw")
        return False

    def set_title(self, title: str) -> None:
        self._window.set_title(title)

    def fullscreen(self) -> None:
        self._window.fullscreen()

    def apply_window_size(self, width: int, height: int) -> None:
        """Resize the live window to (width, height) pixels.

        Deferred while the window is fullscreen: Quartz refuses a resize there
        and sends no configure event back, and GTK then freezes the frame clock
        waiting for one, which stops the HUD redraw and the pointer poll. The
        size lands when the window leaves fullscreen.
        """
        self._window.set_default_size(width, height)
        if self._is_fullscreen():
            self._pending_size = (width, height)
            return
        self._pending_size = None
        self._window.resize(width, height)

    def _is_fullscreen(self) -> bool:
        """Read from GDK, which records the OS's fullscreen (the green button) as well as ``fullscreen()``."""
        gdk_window = self._window.get_window()
        return gdk_window is not None and bool(gdk_window.get_state() & self._Gdk.WindowState.FULLSCREEN)

    def get_canvas_size(self) -> tuple[int, int]:
        """Return current window client-area size in pixels."""
        w = self._box.get_allocated_width()
        h = self._box.get_allocated_height()
        if w > 1 and h > 1:
            return w, h
        size = self._window.get_size()
        return int(size[0]), int(size[1])

    # -- HUD redraw tick ------------------------------------------------------

    def start_hud_tick(self) -> None:
        """Start the display-synced HUD redraw + pointer poll.

        This is the display's frame clock, so it stops whenever the compositor
        has no output to drive. Nothing that has to keep running without a
        screen belongs on it - marker state, input, and every output run off
        the frame-clock timeout in ``runtime.app_orchestration`` instead.
        """
        if self._tick_callback_id is not None:
            return  # already running
        self._tick_callback_id = self._window.add_tick_callback(self._on_tick, None)

    def stop_hud_tick(self) -> None:
        """Stop the HUD redraw tick."""
        if self._tick_callback_id is not None:
            self._window.remove_tick_callback(self._tick_callback_id)
            self._tick_callback_id = None

    def is_active(self) -> bool:
        """Whether this window is the one receiving keystrokes."""
        return bool(self._window.is_active())

    def owns_presses(self) -> bool:
        """Whether a press over the window was meant for it: the macOS poll also sees clicks into other apps."""
        return not self._pointer_poll or self.is_active()

    def _acquire_pointer_device(self) -> Any:
        try:
            seat = self._Gdk.Display.get_default().get_default_seat()
        except Exception:
            return None
        return seat.get_pointer() if seat is not None else None

    def poll_pointer(self) -> None:
        """macOS: synthesise the GTK pointer events from a per-frame poll; a no-op on Linux/Pi.

        Only presses this window takes act: one that starts on the canvas where a
        mouse-down lands on this window, while it is key and not on the frame it
        became key. Each keeps its owner until released, and moves follow that
        owner (see the input guide).
        """
        if not self._pointer_poll:
            return
        if self._pointer_device is None:
            self._pointer_device = self._acquire_pointer_device()
            if self._pointer_device is None:
                self._pointer_poll = False  # unavailable – stop polling
                return
        gwin = self._window.get_window()
        if gwin is None:
            return
        _w, x, y, mask = gwin.get_device_position(self._pointer_device)
        m = self._Gdk.ModifierType
        bits = (m.BUTTON1_MASK, m.BUTTON2_MASK, m.BUTTON3_MASK, m.BUTTON4_MASK, m.BUTTON5_MASK)
        down = [button for button, bit in enumerate(bits, 1) if mask & bit]
        # Control at the press makes it the macOS right-click, latched until the button is let go.
        was_b1 = 1 in self._poll_held or self._poll_ctrl_click
        self._poll_ctrl_click = 1 in down and (self._poll_ctrl_click if was_b1 else bool(mask & m.CONTROL_MASK))
        if self._poll_ctrl_click:
            down = sorted({3 if button == 1 else button for button in down})
        cw, ch = self.get_canvas_size()
        within = 0 <= x < cw and 0 <= y < ch
        key = bool(self._window.has_toplevel_focus())
        regained = key and not self._poll_was_key
        self._poll_was_key = key
        held = {button: ours for button, ours in self._poll_held.items() if button in down}
        released = [button for button, ours in self._poll_held.items() if ours and button not in held]
        pressed = [button for button in down if button not in held]
        moved = within and (x, y) != self._poll_last_pos
        self._poll_last_pos = (x, y)
        # AppKit's hit-test is a WindowServer round trip: asked only when its answer decides an event.
        over = key and within and bool(pressed or (moved and not held)) and self._pointer_over_window()
        for button in pressed:
            held[button] = over and not regained
        self._poll_held = held
        # Reported anywhere, so a button the Surface Lock counts as held is never left held.
        for button in released:
            self._emit("pointer_up", x=x, y=y, button=button)
        for button in pressed:
            if held[button]:
                self._emit("pointer_down", x=x, y=y, button=button)
        # A grab seeds its baseline from the press, so its own frame moves nothing.
        grabbed = held.get(1, False) and 1 in pressed
        steers = all(held.values()) if held else over
        if moved and key and steers and not grabbed:
            self._emit("pointer_move", x=x, y=y)

    def _pointer_over_window(self) -> bool:
        if self._pointer_probe is None:
            self._pointer_probe = _pointer_probe()
        return self._pointer_probe()

    def _on_tick(self, widget: Any, frame_clock: Any, user_data: Any) -> bool:
        """GTK tick callback – runs once per display frame."""
        if self._closing:
            return False
        try:
            self.poll_pointer()
        except Exception:
            self._poll_err_log.log()
        # Redraw HUD independent of video buffer flow.
        if self._gl_display is not None:
            try:
                self._hud_tick()  # type: ignore[misc]
            except Exception:
                self._hud_tick_err_log.log()
            self._gl_display.queue_render(frame_clock)
        elif self._hud_draw_fn is not None:
            # A raise escaping this callback would make GTK drop the tick for good.
            try:
                redraw = self._hud_tick is None or self._hud_tick()
            except Exception:
                self._hud_tick_err_log.log()
                redraw = False
            if redraw:
                self._hud_drawing_area.queue_draw()
        # Keep window focus.
        if not self._window.has_toplevel_focus():
            self._window.grab_focus()
        return True

    # -- Internal event wiring ------------------------------------------------

    def _emit(self, event_type: str, **kwargs: Any) -> dict[str, Any]:
        for h in self._handlers.get(event_type, []):
            h(kwargs)
        return kwargs

    def _setup_events(self) -> None:
        Gdk = self._Gdk
        self._window.add_events(
            Gdk.EventMask.KEY_PRESS_MASK
            | Gdk.EventMask.KEY_RELEASE_MASK
            | Gdk.EventMask.SCROLL_MASK
            | Gdk.EventMask.SMOOTH_SCROLL_MASK
            | Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
        )
        self._window.connect("key-press-event", self._on_key_press)
        self._window.connect("key-release-event", self._on_key_release)
        self._window.connect("scroll-event", self._on_scroll)
        self._window.connect("button-press-event", self._on_button_press)
        self._window.connect("button-release-event", self._on_button_release)
        self._window.connect("motion-notify-event", self._on_motion)
        self._window.connect("configure-event", self._on_configure)
        self._window.connect("window-state-event", self._on_window_state)
        self._window.connect("delete-event", self._on_delete)
        self._window.connect("focus-out-event", self._on_focus_out)

    @staticmethod
    def _translate_key(event: Any) -> str:
        from gi.repository import Gdk

        name = Gdk.keyval_name(event.keyval)
        if name is None:
            return ""
        mapped = _GDK_KEY_MAP.get(name)
        if mapped:
            return mapped
        if len(name) == 1:
            return str(name).lower()
        return str(name)

    @staticmethod
    def _is_macos_quit(event: Any) -> bool:
        """True for the macOS Quit shortcut (Cmd+Q).

        The Quartz GTK bundle has no application menu, so AppKit never binds
        Cmd+Q; the keystroke arrives here as a plain ``q`` carrying the Command
        modifier (Quartz maps Command to MOD2; some builds surface META). Catch
        it so the app exits gracefully instead of falling through to the ``q``
        action binding. Gated to macOS so a Linux NumLock+q (MOD2 there) can't
        quit.
        """
        if sys.platform != "darwin":
            return False
        from gi.repository import Gdk

        if Gdk.keyval_name(event.keyval) not in ("q", "Q"):
            return False
        command = Gdk.ModifierType.MOD2_MASK | Gdk.ModifierType.META_MASK
        return bool(getattr(event, "state", 0) & command)

    def _on_key_press(self, widget: Any, event: Any) -> bool:
        if self._is_macos_quit(event):
            # Route Cmd+Q through the same graceful close path as the window's
            # close button (emit "close" → shutdown, then main_quit).
            return self._on_delete(widget, event)
        name = self._translate_key(event)
        if name and self._emit("key_down", key=name).get("late_echo"):
            # The press a hardware poller already acted on: keep it from the overlay too.
            return True
        # Return False when overlay mounted to dispatch keys to it.
        return self._overlay_widget is None

    def _on_key_release(self, widget: Any, event: Any) -> bool:
        name = self._translate_key(event)
        if name:
            self._emit("key_up", key=name)
        return self._overlay_widget is None

    @staticmethod
    def _scroll_is_emulated(event: Any) -> bool:
        """True if a discrete scroll event is a smooth-scroll duplicate.

        GDK marks the legacy UP/DOWN event it synthesises alongside each smooth
        notch as pointer-emulated. Dropping those (regardless of arrival order)
        is what stops a notch from moving Z twice on a smooth-capable device,
        while leaving a genuine discrete-only device (not emulated) working.
        Defaults to ``True`` (treat as a duplicate) when the GDK accessor is
        unavailable, preserving the smooth-authoritative behaviour.
        """
        getter = getattr(event, "get_pointer_emulated", None)
        if getter is None:
            return True
        try:
            return bool(getter())
        except Exception:  # pragma: no cover - defensive: GDK accessor failure
            return True

    def _on_scroll(self, widget: Any, event: Any) -> bool:
        if self._pointer_poll and not self._window.has_toplevel_focus():
            # macOS scrolls the window under the pointer even while another one is key.
            return True
        if self._pointer_poll and self._is_scroll_momentum(event):
            return True
        Gdk = self._Gdk
        ok, _dx, dy = event.get_scroll_deltas()
        if ok:
            # Smooth event – authoritative. GTK dy > 0 is scroll *down* → emit a
            # negative tick (lower); dy < 0 is up → positive (raise). dy == 0 is
            # horizontal → no tick.
            if dy:
                if self._scroll_is_batched:
                    # Scroll acceleration sizes one click anywhere from ~13
                    # (slow) to ~103 (fast), so every event is at least one
                    # click; only a flick's batched event, a multiple of the
                    # peak, counts as several. The mouse handler rate-limits a
                    # free-spinning wheel.
                    ticks = max(1.0, float(int(abs(dy) / _SCROLL_UNIT_QUARTZ + 0.5)))
                    self._emit("wheel", dy=-ticks if dy > 0 else ticks)
                else:
                    # One event is one detent and the magnitude is an arbitrary
                    # per-device scale (some report 1.5/notch), so it is the
                    # event that counts, not how large it says it is.
                    self._emit("wheel", dy=-1.0 if dy > 0 else 1.0)
            return True
        # Legacy discrete event. On a smooth-capable device GDK emits one of
        # these per notch *in addition* to the smooth event, flagged as
        # pointer-emulated; that duplicate is dropped so the notch isn't counted
        # twice. A genuine discrete-only device (no smooth events) is not
        # emulated, so it drives wheel-Z here.
        if self._scroll_is_emulated(event):
            return True
        if event.direction == Gdk.ScrollDirection.UP:
            self._emit("wheel", dy=1.0)
        elif event.direction == Gdk.ScrollDirection.DOWN:
            self._emit("wheel", dy=-1.0)
        return True

    def _is_scroll_momentum(self, event: Any) -> bool:
        event_time = getattr(event, "time", None)
        if not isinstance(event_time, int):
            return False
        if self._scroll_momentum is None:
            self._scroll_momentum = _scroll_momentum()
        return self._scroll_momentum(event_time)

    def _on_button_press(self, widget: Any, event: Any) -> bool:
        if self._pointer_poll:
            return True  # macOS: poll is authoritative – see _on_motion
        self._emit("pointer_down", x=event.x, y=event.y, button=int(event.button))
        return True

    def _on_button_release(self, widget: Any, event: Any) -> bool:
        if self._pointer_poll:
            return True  # macOS: poll is authoritative – see _on_motion
        self._emit("pointer_up", x=event.x, y=event.y, button=int(event.button))
        return True

    def _on_motion(self, widget: Any, event: Any) -> bool:
        if self._pointer_poll:
            # macOS: the per-frame poll is the authoritative pointer source. GTK also
            # delivers these intermittently here, and a duplicated right-click reads as a
            # double-click (reset). Defer so one physical click is one event.
            return True
        self._emit("pointer_move", x=event.x, y=event.y)
        return True

    def _on_configure(self, widget: Any, event: Any) -> bool:
        self._emit("resize", width=event.width, height=event.height)
        return False

    def _on_window_state(self, widget: Any, event: Any) -> bool:
        fullscreen = self._Gdk.WindowState.FULLSCREEN
        left_fullscreen = bool(event.changed_mask & fullscreen) and not (event.new_window_state & fullscreen)
        if left_fullscreen and self._pending_size is not None:
            width, height = self._pending_size
            self._pending_size = None
            self._window.resize(width, height)
        # GTK's own handler records the state too; stopping emission would desync it.
        return False

    def _on_delete(self, widget: Any, event: Any) -> bool:
        self._closing = True
        self.stop_hud_tick()
        self._emit("close")
        self._Gtk.main_quit()
        return True

    def _on_focus_out(self, widget: Any, event: Any) -> bool:
        # Toplevel lost keyboard focus – emit a blur so input handlers can drop
        # any held key (it can't be released into a window that no longer has
        # focus). On a single-window kiosk this rarely fires; the in-app modal
        # transitions are the primary held-key recovery.
        self._emit("blur")
        return False
