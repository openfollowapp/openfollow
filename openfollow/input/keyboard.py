# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Keyboard input handling with direct hardware polling.

This module provides reliable keyboard state by querying the OS directly,
avoiding GTK's event queue which can drop events under heavy load (e.g.,
when GStreamer video pipelines are running).

Platform support:
- macOS: Uses Quartz CGEventSourceKeyState
- Linux: Reads each keyboard's held-key bitmap through evdev (``EVIOCGKEY``)
- Elsewhere, or when neither is usable: Falls back to event-based tracking
"""

from __future__ import annotations

import contextlib
import ctypes
import glob
import logging
import math
import os
import platform
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from openfollow import keyboard_layout
from openfollow.configuration import KEYBOARD_ACTION_FORM_LABELS
from openfollow.surface_lock import is_surface_locked

if TYPE_CHECKING:
    from openfollow.app import OpenFollowApp
    from openfollow.configuration import ControllerConfig
    from openfollow.input.events import InputEventBus

logger = logging.getLogger(__name__)

# XY movement key layouts.  The active layout is selected by
# ControllerConfig.key_move_layout.
MOVEMENT_LAYOUTS: dict[str, dict[str, str]] = {
    "wasd": {"forward": "w", "back": "s", "left": "a", "right": "d"},
    "ijkl": {"forward": "i", "back": "k", "left": "j", "right": "l"},
    "numpad": {
        "forward": "Numpad8",
        "back": "Numpad2",
        "left": "Numpad4",
        "right": "Numpad6",
    },
}


# Keys polled directly; consumers narrow to mapped subset per config.
POLLED_KEYS: list[str] = [
    "a",
    "b",
    "c",
    "d",
    "e",
    "f",
    "g",
    "h",
    "i",
    "j",
    "k",
    "l",
    "m",
    "n",
    "o",
    "p",
    "q",
    "r",
    "s",
    "t",
    "u",
    "v",
    "w",
    "x",
    "y",
    "z",
    "Tab",
    "Enter",
    "Escape",
    "Shift",
    "Control",
    "Alt",
    "Meta",
    "Space",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "Numpad0",
    "Numpad1",
    "Numpad2",
    "Numpad3",
    "Numpad4",
    "Numpad5",
    "Numpad6",
    "Numpad7",
    "Numpad8",
    "Numpad9",
]
_POLLED_KEY_SET = frozenset(POLLED_KEYS)

# Command, Control and Option: macOS reads a key pressed with one of them held
# as a shortcut, never as input for the window under it. One the operator binds
# to an action is that action's key instead; Command cannot be bound.
_SHORTCUT_MODIFIERS: tuple[str, ...] = ("Meta", "Control", "Alt")

# How long after the poll sees a key released its GTK key-down may still arrive:
# a swap that blocks the main loop can hold the event past a short tap.
_GTK_COPY_GRACE_S = 0.5

# Virtual key codes for macOS (Carbon/HIToolbox KeyCodes)
_MAC_KEY_CODES: dict[str, int] = {
    "a": 0x00,
    "b": 0x0B,
    "c": 0x08,
    "d": 0x02,
    "e": 0x0E,
    "f": 0x03,
    "g": 0x05,
    "h": 0x04,
    "i": 0x22,
    "j": 0x26,
    "k": 0x28,
    "l": 0x25,
    "m": 0x2E,
    "n": 0x2D,
    "o": 0x1F,
    "p": 0x23,
    "q": 0x0C,
    "r": 0x0F,
    "s": 0x01,
    "t": 0x11,
    "u": 0x20,
    "v": 0x09,
    "w": 0x0D,
    "x": 0x07,
    "y": 0x10,
    "z": 0x06,
    "Space": 0x31,
    "Tab": 0x30,
    "Enter": 0x24,
    "Escape": 0x35,
    "Shift": 0x38,
    "RightShift": 0x3C,
    "Control": 0x3B,
    "RightControl": 0x3E,
    "Alt": 0x3A,
    "RightAlt": 0x3D,
    # macOS Command key (Carbon ``kVK_Command`` / ``kVK_RightCommand``).
    # Without these, the ``Meta`` branch of
    # :data:`KeyboardHandler._MODIFIER_KEY_TO_NAME` never reports as
    # held on macOS, and Cmd-modified hotkeys silently fail. Both sides of the keyboard
    # are mapped so the right-variant fallback in
    # :meth:`MacOSKeyboardPoller.is_key_pressed` can pick up either.
    "Meta": 0x37,
    "RightMeta": 0x36,
    "ArrowUp": 0x7E,
    "ArrowDown": 0x7D,
    "ArrowLeft": 0x7B,
    "ArrowRight": 0x7C,
    # Numeric keypad (Carbon/HIToolbox kVK_ANSI_Keypad* codes).
    "Numpad0": 0x52,
    "Numpad1": 0x53,
    "Numpad2": 0x54,
    "Numpad3": 0x55,
    "Numpad4": 0x56,
    "Numpad5": 0x57,
    "Numpad6": 0x58,
    "Numpad7": 0x59,
    "Numpad8": 0x5B,
    "Numpad9": 0x5C,
}

# ``evdev.ecodes`` names per polled key (US positions); a modifier lists both
# sides, and Enter its keypad twin, as GTK reports both as one key.
_EVDEV_KEY_NAMES: dict[str, tuple[str, ...]] = {
    **{letter: (f"KEY_{letter.upper()}",) for letter in "abcdefghijklmnopqrstuvwxyz"},
    "Tab": ("KEY_TAB",),
    "Enter": ("KEY_ENTER", "KEY_KPENTER"),
    "Escape": ("KEY_ESC",),
    "Shift": ("KEY_LEFTSHIFT", "KEY_RIGHTSHIFT"),
    "Control": ("KEY_LEFTCTRL", "KEY_RIGHTCTRL"),
    "Alt": ("KEY_LEFTALT", "KEY_RIGHTALT"),
    "Meta": ("KEY_LEFTMETA", "KEY_RIGHTMETA"),
    "Space": ("KEY_SPACE",),
    "ArrowUp": ("KEY_UP",),
    "ArrowDown": ("KEY_DOWN",),
    "ArrowLeft": ("KEY_LEFT",),
    "ArrowRight": ("KEY_RIGHT",),
    **{f"Numpad{n}": (f"KEY_KP{n}",) for n in range(10)},
}

_POLLED_LETTERS = frozenset(key for key in POLLED_KEYS if len(key) == 1)
_INPUT_DIR = "/dev/input"
_SYSFS_INPUT_DIR = "/sys/class/input"
# An xkb keycode is the evdev code plus 8.
_XKB_EVDEV_OFFSET = 8
_XKB_SESSION_ENV = (
    ("layout", "XKB_DEFAULT_LAYOUT"),
    ("variant", "XKB_DEFAULT_VARIANT"),
    ("model", "XKB_DEFAULT_MODEL"),
    ("options", "XKB_DEFAULT_OPTIONS"),
)
_XKB_SYSTEM_KEYS = (
    ("layout", "XKBLAYOUT"),
    ("variant", "XKBVARIANT"),
    ("model", "XKBMODEL"),
    ("options", "XKBOPTIONS"),
)


# ---------------------------------------------------------------------------
# Keyboard Pollers (Platform Abstraction)
# ---------------------------------------------------------------------------


class KeyboardPoller(ABC):
    """Abstract base class for keyboard state polling."""

    # Wire value published in ``/api/stats`` (``keyboard.poller``).
    kind: ClassVar[str]

    @abstractmethod
    def is_key_pressed(self, key: str) -> bool:
        """Check if a specific key is currently pressed."""

    def get_pressed_keys(self, keys: list[str]) -> set[str]:
        """Get set of currently pressed keys from a list of keys to check."""
        return {k for k in keys if self.is_key_pressed(k)}

    @abstractmethod
    def is_available(self) -> bool:
        """Check if this poller is functional on the current system."""


def _build_layout_keycode_map() -> dict[str, int] | None:
    """Return a ``{char: keycode}`` map for the active macOS keyboard layout.

    ``CGEventSourceKeyState`` polls **hardware keycodes**, which are fixed
    positions on the physical keyboard and do not follow the user's
    selected layout.  On QWERTZ (German) for example, the key labelled
    ``Z`` sits at keycode ``0x10`` – the same position US QWERTY uses for
    ``Y``.  Without this map, polling for ``"z"`` would read the wrong
    physical key.

    Uses Carbon's ``TISCopyCurrentKeyboardLayoutInputSource`` +
    ``UCKeyTranslate`` to translate each virtual keycode back to the
    character it produces on the current layout, and builds an inverse
    lookup for letters.  Returns ``None`` if the Carbon/CoreFoundation
    APIs cannot be loaded (in which case callers should fall back to the
    hard-coded US mapping).
    """
    try:
        carbon = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Carbon.framework/Carbon")
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    except OSError:
        return None

    try:
        key_layout_data_prop = ctypes.c_void_p.in_dll(carbon, "kTISPropertyUnicodeKeyLayoutData")
    except ValueError:
        return None

    carbon.TISCopyCurrentKeyboardLayoutInputSource.restype = ctypes.c_void_p
    carbon.TISCopyCurrentKeyboardLayoutInputSource.argtypes = []
    carbon.TISGetInputSourceProperty.restype = ctypes.c_void_p
    carbon.TISGetInputSourceProperty.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    carbon.LMGetKbdType.restype = ctypes.c_uint8
    carbon.LMGetKbdType.argtypes = []
    carbon.UCKeyTranslate.restype = ctypes.c_int32
    carbon.UCKeyTranslate.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint16,
        ctypes.c_uint16,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_uint16),
    ]
    cf.CFDataGetBytePtr.restype = ctypes.c_void_p
    cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None

    source = carbon.TISCopyCurrentKeyboardLayoutInputSource()
    if not source:
        return None
    try:
        layout_data = carbon.TISGetInputSourceProperty(source, key_layout_data_prop.value)
        if not layout_data:
            return None
        layout_ptr = cf.CFDataGetBytePtr(layout_data)
        if not layout_ptr:
            return None
        kbd_type = carbon.LMGetKbdType()
        k_ucKeyActionDisplay = 3
        k_ucKeyTranslateNoDeadKeysMask = 1
        mapping: dict[str, int] = {}
        for keycode in range(128):
            dead_key_state = ctypes.c_uint32(0)
            chars = (ctypes.c_uint16 * 4)()
            actual = ctypes.c_ulong(0)
            status = carbon.UCKeyTranslate(
                layout_ptr,
                keycode,
                k_ucKeyActionDisplay,
                0,
                kbd_type,
                k_ucKeyTranslateNoDeadKeysMask,
                ctypes.byref(dead_key_state),
                4,
                ctypes.byref(actual),
                chars,
            )
            if status != 0 or actual.value == 0:
                continue
            ch = chr(chars[0]).lower()
            # Map letters AND digits/symbols – a bindable field (movement, Z,
            # a discrete action) can use any of them, and on AZERTY/QWERTZ the
            # digit/symbol positions differ from US. Ascending ``keycode``
            # iteration + first-wins keeps the lowest/primary keycode when a
            # char is reachable from several physical keys.
            if len(ch) == 1 and ch.isprintable() and not ch.isspace() and ch not in mapping:
                mapping[ch] = keycode
        return mapping or None
    finally:
        cf.CFRelease(source)


class MacOSKeyboardPoller(KeyboardPoller):
    """macOS keyboard poller using Quartz CGEventSourceKeyState."""

    kind = "quartz"
    _STATE_ID = 1  # kCGEventSourceStateHIDSystemState

    def __init__(self) -> None:
        self._quartz = None
        self._cg_event_source_key_state = None
        self._available = False
        self._key_codes: dict[str, int] = dict(_MAC_KEY_CODES)
        # The layout->keycode map is resolved once below, but the operator can
        # switch input source (QWERTZ<->US) at runtime. Re-resolve on a cadence
        # so polling doesn't keep reading the old physical key. Injectable clock
        # for tests.
        self._layout_clock = time.monotonic
        self._layout_check_interval = 1.0
        # Seed to "now" so the first is_key_pressed() doesn't immediately
        # re-resolve the map we just built below; refreshes start one interval
        # later.
        self._last_layout_check = self._layout_clock()

        try:
            self._quartz = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Quartz.framework/Quartz")
            func = self._quartz.CGEventSourceKeyState
            func.argtypes = [ctypes.c_int32, ctypes.c_uint16]
            func.restype = ctypes.c_bool
            self._cg_event_source_key_state = func
            self._available = True
            logger.info("macOS keyboard poller initialized successfully")
        except OSError as e:
            logger.warning("Failed to load Quartz framework: %s", e)
            return

        layout_map = _build_layout_keycode_map()
        if layout_map:
            self._key_codes.update(layout_map)
            z_code = layout_map.get("z")
            if z_code is not None and z_code != _MAC_KEY_CODES.get("z"):
                logger.info(
                    "Non-US keyboard layout detected (z=0x%02X); using layout-aware keycodes for letter polling.",
                    z_code,
                )
        else:
            logger.warning(
                "Could not resolve active keyboard layout; falling back to "
                "US QWERTY keycodes (Z/Y may not match a QWERTZ layout)."
            )

    def is_available(self) -> bool:
        return self._available

    def _maybe_refresh_layout(self) -> None:
        """Re-resolve the layout->keycode map if the input source may have
        changed since the last check (throttled). A runtime QWERTZ<->US switch
        otherwise leaves ``_key_codes`` frozen at construction, so polling
        ``"z"`` reads the keycode for the old layout's physical position."""
        now = self._layout_clock()
        if now - self._last_layout_check < self._layout_check_interval:
            return
        self._last_layout_check = now
        new_map = _build_layout_keycode_map()
        if not new_map:
            return
        rebuilt = dict(_MAC_KEY_CODES)
        rebuilt.update(new_map)
        if rebuilt != self._key_codes:
            self._key_codes = rebuilt
            logger.info("Keyboard layout change detected; refreshed layout-aware keycodes.")

    def is_key_pressed(self, key: str) -> bool:
        if not self._available or self._cg_event_source_key_state is None:
            return False
        self._maybe_refresh_layout()

        keycode = self._key_codes.get(key)
        if keycode is None:
            return False

        result = self._cg_event_source_key_state(self._STATE_ID, keycode)

        # Modifiers exist on both sides of the keyboard – fall back to the
        # right-hand variant when the left isn't pressed. ``Meta`` covers
        # the macOS Command key; both Carbon keycodes are populated by
        # ``_MAC_KEY_CODES`` so ``cmd``-modified hotkeys are reachable
        # regardless of which physical Cmd the operator presses.
        if not result:
            right_variant = {
                "Shift": "RightShift",
                "Control": "RightControl",
                "Alt": "RightAlt",
                "Meta": "RightMeta",
            }.get(key)
            if right_variant is not None:
                rcode = self._key_codes.get(right_variant)
                if rcode is not None:
                    result = self._cg_event_source_key_state(self._STATE_ID, rcode)

        return bool(result)


def _linux_layout_names(environ: Mapping[str, str]) -> tuple[dict[str, str], str]:
    """The RMLVO names the compositor compiled, and where they came from.

    The kiosk session exports ``XKB_DEFAULT_*`` to Cage and the app alike, so
    they come first; ``/etc/default/keyboard`` only stands in when the session
    exported none, then ``us``. Never the station's ``keyboard_layout`` field:
    a saved layout applies at the next restart, so it can differ from the one
    GTK and the compositor are typing in.
    """
    session = {name: environ.get(var, "") for name, var in _XKB_SESSION_ENV}
    if any(session.values()):
        return session, "session"
    system = keyboard_layout.read_system_keyboard()
    names = {name: system.get(key, "") for name, key in _XKB_SYSTEM_KEYS}
    if names["layout"]:
        return names, "system"
    return {**names, "layout": keyboard_layout.DEFAULT_LAYOUT, "variant": ""}, "default"


def _build_linux_layout_keycode_map(names: Mapping[str, str]) -> dict[str, int] | None:
    """``{polled letter: evdev code}`` for the keymap ``names`` compile to; ``None`` on any failure.

    evdev reports physical positions: on QWERTZ the key printed ``Z`` is
    ``KEY_Y``. Each key's level-0 keysym in the first layout names the letter
    it types; the lowest keycode wins a letter reachable from several keys.
    """
    try:
        from xkbcommon import xkb

        context = xkb.Context(no_environment_names=True)
        keymap = context.keymap_new_from_names(**{name: value or None for name, value in names.items()})
        mapping: dict[str, int] = {}
        for keycode in keymap:
            syms = keymap.key_get_syms_by_level(keycode, 0, 0)
            if len(syms) != 1:
                continue
            char = xkb.keysym_to_string(syms[0])
            if char in _POLLED_LETTERS and char not in mapping:
                mapping[char] = keycode - _XKB_EVDEV_OFFSET
        return mapping or None
    except Exception:
        return None


def _layout_label(names: Mapping[str, str]) -> str:
    layout = names["layout"] or "(xkb default)"
    return f"{layout} ({names['variant']})" if names["variant"] else layout


def _sysfs_has_key(sysfs_dir: str, node: str, code: int) -> bool | None:
    """Whether the kernel lists key ``code`` (< 32) for evdev ``node``; ``None`` when sysfs cannot tell.

    The world-readable bitmap is hex words, most significant first, so the
    lowest codes sit in the last word.
    """
    try:
        with open(os.path.join(sysfs_dir, node, "device", "capabilities", "key"), encoding="ascii") as handle:
            words = handle.read().split()
        return bool(words) and bool(int(words[-1], 16) >> code & 1)
    except (OSError, ValueError):
        return None


def _keyboards_accessible(input_dir: str, sysfs_dir: str, key_a: int) -> bool:
    """Whether this user may open every node that is, or may be, a keyboard (the service user is in ``input``).

    Read and write, as ``evdev.list_devices`` lists only nodes it may open both ways.
    """
    try:
        names = os.listdir(input_dir)
    except OSError:
        return False
    return all(
        os.access(os.path.join(input_dir, name), os.R_OK | os.W_OK)
        for name in names
        if name.startswith("event") and _sysfs_has_key(sysfs_dir, name, key_a) is not False
    )


class LinuxEvdevKeyboardPoller(KeyboardPoller):
    """Linux poller reading the kernel's held-key bitmap (``EVIOCGKEY``) of every keyboard.

    Available means evdev is usable, not that a keyboard is attached: the
    poller is chosen once, so a unit booted headless picks a keyboard up
    through the rescan.
    """

    kind = "evdev"
    # One frame's many ``is_key_pressed`` calls share one read of the devices.
    _SNAPSHOT_TTL_S = 0.004
    _RESCAN_INTERVAL_S = 1.0

    def __init__(
        self,
        input_dir: str = _INPUT_DIR,
        clock: Callable[[], float] = time.monotonic,
        sysfs_dir: str | None = None,
    ) -> None:
        # Read when built, not when defined, so the default can be redirected.
        sysfs_dir = _SYSFS_INPUT_DIR if sysfs_dir is None else sysfs_dir
        self._input_dir = input_dir
        self._sysfs_dir = sysfs_dir
        self._clock = clock
        self._available = False
        self._evdev: Any = None
        self._key_codes: dict[str, tuple[int, ...]] = {}
        self._devices: dict[str, Any] = {}
        self._inodes: dict[str, int] = {}
        # Inodes whose read failed since the last rescan, and the reopened paths not yet read cleanly since.
        self._lost: dict[str, int] = {}
        self._suspect: set[str] = set()
        # By inode: nodes sysfs could not classify that are not keyboards, nodes python-evdev cannot read,
        # and keyboards whose read failed again after a reopen.
        self._rejected: dict[str, int] = {}
        self._held: frozenset[int] = frozenset()
        self._held_at = -math.inf
        self._next_scan_at = -math.inf

        try:
            import evdev
        except ImportError as exc:
            logger.warning("evdev keyboard poller unavailable: %s", exc)
            return
        ecodes = evdev.ecodes
        self._key_a: int = ecodes.KEY_A
        self._ev_key: int = ecodes.EV_KEY
        if not _keyboards_accessible(input_dir, sysfs_dir, self._key_a):
            logger.warning("evdev keyboard poller unavailable: cannot open the keyboards in %s", input_dir)
            return
        self._evdev = evdev
        self._key_codes = {key: tuple(getattr(ecodes, n) for n in names) for key, names in _EVDEV_KEY_NAMES.items()}
        self._available = True
        self._apply_layout()
        self._maybe_rescan(self._clock())
        logger.info("evdev keyboard poller initialized (%d keyboard(s))", len(self._devices))

    def _apply_layout(self) -> None:
        """Move the letters to the keys the session's layout prints them on."""
        names, source = _linux_layout_names(os.environ)
        layout_map = _build_linux_layout_keycode_map(names)
        if not layout_map:
            logger.warning(
                "Could not resolve keyboard layout %s (from %s); falling back to "
                "US QWERTY keycodes (Z/Y may not match a QWERTZ layout).",
                _layout_label(names),
                source,
            )
            return
        self._key_codes.update({char: (code,) for char, code in layout_map.items()})
        logger.info(
            "Keyboard layout %s (from %s); using layout-aware keycodes for letter polling.",
            _layout_label(names),
            source,
        )

    def is_available(self) -> bool:
        return self._available

    def device_count(self) -> int:
        """Number of keyboards open right now."""
        if self._available:
            self._maybe_rescan(self._clock())
        return len(self._devices)

    def is_key_pressed(self, key: str) -> bool:
        codes = self._key_codes.get(key)
        if codes is None:
            return False
        held = self._snapshot()
        return any(code in held for code in codes)

    def _snapshot(self) -> frozenset[int]:
        now = self._clock()
        self._maybe_rescan(now)
        if now - self._held_at < self._SNAPSHOT_TTL_S:
            return self._held
        held: set[int] = set()
        for path, device in list(self._devices.items()):
            try:
                held.update(device.active_keys())
            # python-evdev's C extension can raise SystemError, not OSError, for a device the kernel lost.
            except Exception as exc:
                inode = self._inodes[path]
                again = path in self._suspect
                self._drop(path)
                if again:
                    self._reject_broken(path, inode, exc)
                else:
                    logger.info("evdev keyboard poller drops %s: %r", path, exc)
                    self._lost[path] = inode
            else:
                self._suspect.discard(path)
        self._held = frozenset(held)
        self._held_at = now
        return self._held

    def _maybe_rescan(self, now: float) -> None:
        if now < self._next_scan_at:
            return
        self._next_scan_at = now + self._RESCAN_INTERVAL_S
        try:
            paths = list(self._evdev.list_devices(self._input_dir))
        except OSError:
            return
        lost, self._lost = self._lost, {}
        for path in [path for path in self._devices if path not in paths]:
            self._drop(path)
        self._rejected = {path: inode for path, inode in self._rejected.items() if path in paths}
        for path in paths:
            if path in self._devices or _sysfs_has_key(self._sysfs_dir, os.path.basename(path), self._key_a) is False:
                continue
            try:
                inode = os.stat(path).st_ino
            except OSError:
                continue
            if self._rejected.get(path) == inode:
                continue
            try:
                device = self._evdev.InputDevice(path)
            except OSError:
                continue
            except Exception as exc:
                self._reject_broken(path, inode, exc)
                continue
            try:
                is_keyboard = self._key_a in device.capabilities().get(self._ev_key, ())
            except OSError:
                _close_quietly(device)
                continue
            except Exception as exc:
                _close_quietly(device)
                self._reject_broken(path, inode, exc)
                continue
            if is_keyboard:
                self._devices[path] = device
                self._inodes[path] = inode
                # Still there after a failed read: one more failure before a clean read skips it.
                if lost.get(path) == inode:
                    self._suspect.add(path)
            else:
                self._rejected[path] = inode
                _close_quietly(device)

    def _reject_broken(self, path: str, inode: int, exc: Exception) -> None:
        """Skip a node python-evdev cannot read (e.g. a name that is not UTF-8) until it is replaced."""
        self._rejected[path] = inode
        logger.warning("evdev keyboard poller skips %s: %r", path, exc)

    def _drop(self, path: str) -> None:
        self._inodes.pop(path, None)
        self._suspect.discard(path)
        _close_quietly(self._devices.pop(path))


def _close_quietly(device: Any) -> None:
    with contextlib.suppress(Exception):
        device.close()


class FallbackKeyboardPoller(KeyboardPoller):
    """Fallback poller that tracks key state via events."""

    kind = "fallback"

    def __init__(self) -> None:
        self._pressed: set[str] = set()
        logger.info("Using fallback event-based keyboard tracking")

    def is_available(self) -> bool:
        return True

    def is_key_pressed(self, key: str) -> bool:
        return key in self._pressed

    def on_key_down(self, key: str) -> None:
        """Track key press (called by event handler)."""
        self._pressed.add(key)

    def on_key_up(self, key: str) -> None:
        """Track key release (called by event handler)."""
        self._pressed.discard(key)

    def clear(self) -> None:
        """Clear all pressed keys."""
        self._pressed.clear()


def text_entry_owns_input(app: Any) -> bool:
    """True while a screen the operator types into owns the keyboard.

    The URL editor, the Pi-network field editor and the browser overlay take
    their keys from GTK events. ``on_key_down`` / ``on_key_up`` check this
    first and stop forwarding keys to the poller, and a hardware poller is
    gated by the same test.
    """
    return bool(
        getattr(app, "_url_editor_active", False)
        or getattr(app, "_pi_network_field_edit_active", False)
        or getattr(app, "_browser_active", False)
    )


def create_keyboard_poller() -> KeyboardPoller:
    """Create the appropriate keyboard poller for the current platform."""
    system = platform.system()

    if system == "Darwin":
        poller = MacOSKeyboardPoller()
        if poller.is_available():
            return poller
        logger.warning("macOS native poller unavailable, using fallback")
    elif system == "Linux":
        try:
            evdev_poller = LinuxEvdevKeyboardPoller()
        except Exception:
            logger.exception("evdev keyboard poller failed to start, using fallback")
        else:
            if evdev_poller.is_available():
                return evdev_poller
            logger.warning("evdev keyboard poller unavailable, using fallback")

    return FallbackKeyboardPoller()


# ---------------------------------------------------------------------------
# Keyboard Handler (Application-Level)
# ---------------------------------------------------------------------------


class KeyboardHandler:
    """Handles keyboard input for marker and camera control.

    Uses direct hardware polling (macOS Quartz, Linux evdev) or event-based
    tracking (fallback) to get reliable keyboard state, bypassing GTK's event
    system which can drop events under heavy GStreamer video load.
    """

    # Modal/navigation keys polled regardless of user mapping (used by
    # calibration mode, source selection, button-detection wizard).
    _MODAL_DISCRETE_KEYS: frozenset[str] = frozenset(
        {
            "Tab",
            "Enter",
            "Escape",
            "ArrowUp",
            "ArrowDown",
            "ArrowLeft",
            "ArrowRight",
            "b",
        }
    )

    # Normal-mode discrete actions read from controller config.
    _DISCRETE_ACTION_FIELDS: tuple[str, ...] = (
        "key_reset",
        "key_toggle_help",
        "key_toggle_zones",
        "key_speed_down",
        "key_speed_up",
        "key_next_marker",
        "key_prev_marker",
        "key_clear_messages",
        "key_pathfinder",
        "key_toggle_paths",
    )

    # Map physical modifier keys to the canonical names used by
    # ``HotkeyTrigger.modifiers`` and ``KeyEvent.modifiers``. Source of
    # truth for both sides is ``VALID_TRIGGER_MODIFIERS`` in
    # ``openfollow.configuration``; this map is the keyboard-poller
    # bridge from physical key names to that canonical set.
    _MODIFIER_KEY_TO_NAME: dict[str, str] = {
        "Shift": "shift",
        "Control": "ctrl",
        "Alt": "alt",
        "Meta": "cmd",
    }

    def __init__(
        self,
        app: OpenFollowApp,
        *,
        event_bus: InputEventBus | None = None,
    ) -> None:
        self.app: OpenFollowApp = app
        self._poller: KeyboardPoller = create_keyboard_poller()
        self._prev_key_state: dict[str, bool] = {}
        self._pending_presses: list[str] = []
        self._is_fallback: bool = isinstance(self._poller, FallbackKeyboardPoller)
        self._keyboard_connected_cache: bool = self._poller.is_available()
        self._next_keyboard_probe_t: float = 0.0
        # Hardware-emission sequence guard: the input
        # event bus that ``poll_discrete_keys`` publishes to. ``None``
        # disables emission (e.g. test harnesses without an
        # InputManager). The bus is owned by InputManager – this
        # handler doesn't manage its lifetime.
        self._event_bus = event_bus
        # Memoise the discrete-key set (rebuilt every frame but only changes
        # when controller config is rebound). Hot-reload reassigns
        # ``app._config.controller`` to a new object
        # only when it actually changes (``apply_runtime_config_changes``), so
        # an identity check is a correct, allocation-free invalidation signal.
        self._discrete_keys_cc: ControllerConfig | None = None
        self._discrete_keys_cache: frozenset[str] = frozenset()
        # A hardware poller sees keys typed into a text-entry screen. Keys held
        # while one owns input, or as it closes, stay invisible until released.
        self._swallowed: set[str] = set()
        self._gated_last_poll = False
        # Keys held at the last poll before a text screen opened: the press that
        # opened it, whose GTK key_down can still arrive after it is open.
        self._echoes: set[str] = set()
        # Quartz reads every window's keys, so on macOS each press keeps the
        # owner it started under (see ``poll_discrete_keys``) until released.
        # evdev serves the kiosk's one window and the fallback GTK's own events.
        self._tracks_owner = getattr(self._poller, "kind", None) not in ("evdev", "fallback")
        self._owned = True
        self._shortcut_held = False
        self._elsewhere: set[str] = set()  # pressed for another window or a text field
        self._shortcuts: set[str] = set()  # pressed with a shortcut modifier held
        # Presses the Operator Screen took: None while held, then when the
        # poll saw the release, kept for ``_GTK_COPY_GRACE_S`` unless their
        # GTK key-down has already come (``_copied``).
        self._claimed: dict[str, float | None] = {}
        self._copied: set[str] = set()
        self._gtk_ahead: set[str] = set()  # GTK key-downs the poll has not seen yet
        self._clock = time.monotonic
        self._shortcut_cc: ControllerConfig | None = None
        self._shortcut_cache: tuple[str, ...] = _SHORTCUT_MODIFIERS
        if self._is_fallback:
            logger.warning("Using fallback keyboard tracking – key events may be lost")

    def _shortcut_modifiers(self) -> tuple[str, ...]:
        """The shortcut modifiers no keyboard action is bound to, cached like the discrete set."""
        cc = self.app._config.controller
        if cc is not self._shortcut_cc:
            bound = {getattr(cc, name, "") for name, _label in KEYBOARD_ACTION_FORM_LABELS}
            self._shortcut_cache = tuple(m for m in _SHORTCUT_MODIFIERS if m not in bound)
            self._shortcut_cc = cc
        return self._shortcut_cache

    def _discrete_polled_keys(self) -> frozenset[str]:
        cc = self.app._config.controller
        if cc is self._discrete_keys_cc:
            return self._discrete_keys_cache
        keys = set(self._MODAL_DISCRETE_KEYS)
        for fname in self._DISCRETE_ACTION_FIELDS:
            val = getattr(cc, fname, "")
            if val:
                keys.add(val)
        self._discrete_keys_cc = cc
        self._discrete_keys_cache = frozenset(keys)
        return self._discrete_keys_cache

    @property
    def keys(self) -> set[str]:
        """Held polled keys; on macOS only those that drive the Operator Screen."""
        if self._gated():
            return set()
        held = {key for key in POLLED_KEYS if self._held(key)}
        if not self._tracks_owner:
            return held
        return {key for key in held if self._drives_screen(key)}

    def _drives_screen(self, key: str) -> bool:
        """Whether a key the poll reads as held is the Operator Screen's (macOS)."""
        if not self._owned or key in self._elsewhere or key in self._shortcuts:
            return False
        return key in self._MODIFIER_KEY_TO_NAME or not self._shortcut_held

    def _gated(self) -> bool:
        return is_surface_locked(self.app) or (not self._is_fallback and text_entry_owns_input(self.app))

    def unlock_keys_held(self) -> int:
        """How many of A and B are held, read past the gate: the Surface Lock's keyboard unlock."""
        if isinstance(self._poller, MacOSKeyboardPoller):
            # Quartz reads every app's keys: "ab" typed into a browser must not unlock.
            canvas = getattr(self.app, "_canvas", None)
            if canvas is not None and not canvas.is_active():
                return 0
        return sum(self._poller.is_key_pressed(key) for key in ("a", "b"))

    def _held(self, key: str) -> bool:
        """Whether ``key`` is held and not swallowed; callers check the gate first."""
        return key not in self._swallowed and self._poller.is_key_pressed(key)

    @staticmethod
    def _event_key(event: dict[str, Any]) -> str:
        """The polled name of a GTK key event (GTK delivers the space bar as ``" "``)."""
        key = str(event.get("key", ""))
        if key == " ":
            return "Space"
        return key.lower() if len(key) == 1 else key

    def is_late_echo(self, event: dict[str, Any]) -> bool:
        """Whether a GTK key_down repeats a press the hardware poller acted on before a text screen opened."""
        return self._event_key(event) in self._echoes

    def end_echo(self, event: dict[str, Any]) -> None:
        """A GTK key_up ends that key's echo."""
        self._echoes.discard(self._event_key(event))

    def is_connected(self) -> bool:
        """Return whether a keyboard appears to be connected and usable."""
        now = time.monotonic()
        if now < self._next_keyboard_probe_t:
            return self._keyboard_connected_cache

        self._next_keyboard_probe_t = now + 1.0
        self._keyboard_connected_cache = self._probe_keyboard_connected()
        return self._keyboard_connected_cache

    def status(self) -> dict[str, Any]:
        """The poller in use and, for evdev, how many keyboards it reads (``/api/stats`` ``keyboard``)."""
        devices = self._poller.device_count() if isinstance(self._poller, LinuxEvdevKeyboardPoller) else None
        return {"poller": self._poller.kind, "devices": devices}

    def _probe_keyboard_connected(self) -> bool:
        if isinstance(self._poller, LinuxEvdevKeyboardPoller):
            return self._poller.device_count() > 0
        system = platform.system()
        if system == "Darwin":
            # On macOS, Quartz polling only works when a keyboard input source exists.
            return self._poller.is_available()
        if system == "Linux":
            return self._probe_linux_keyboard_connected()
        return self._poller.is_available()

    @staticmethod
    def _probe_linux_keyboard_connected() -> bool:
        """Best-effort Linux keyboard detection using procfs and input symlinks."""
        # Parse kernel input devices first (works even without /dev/input/by-id).
        try:
            with open("/proc/bus/input/devices", encoding="utf-8") as f:
                blocks = f.read().split("\n\n")
            for block in blocks:
                lines = [line.strip() for line in block.splitlines() if line.strip()]
                if not lines:
                    continue  # pragma: no cover - peephole-elided continue (see docs/COVERAGE.md)
                name = ""
                handlers = ""
                for line in lines:
                    if line.startswith("N: Name="):
                        name = line.split("=", 1)[1].strip().strip('"').lower()
                    elif line.startswith("H: Handlers="):
                        handlers = line.split("=", 1)[1].strip().lower()
                if "kbd" not in handlers:
                    continue
                # Ignore pseudo keyboard handlers that are typically just power buttons.
                if "gpio" in name or "power button" in name or "sleep button" in name:
                    continue
                return True
            # If procfs is present and no keyboard-like device matched, treat as disconnected.
            return False
        except OSError:
            pass

        # Fallback: standard Linux input naming convention.
        return bool(glob.glob("/dev/input/by-id/*-kbd"))

    def _current_modifiers(self) -> frozenset[str]:
        """Snapshot the held-modifier set at the moment of polling.

        Used to stamp every emitted ``KeyEvent`` with the modifier
        state matching ``HotkeyTrigger.modifiers`` (canonical
        lower-case names from
        :data:`openfollow.configuration.VALID_TRIGGER_MODIFIERS`).
        Polled once per frame at the top of ``poll_discrete_keys``;
        all per-key edge events emitted from that frame share the
        same snapshot, which is the right model for the polled-state
        contract – modifier flicker faster than 60 Hz isn't
        observable through this interface anyway.
        """
        return frozenset(
            canonical for key, canonical in self._MODIFIER_KEY_TO_NAME.items() if self._poller.is_key_pressed(key)
        )

    def poll_discrete_keys(self, *, owned: bool = True) -> None:
        """Poll keyboard state and detect press / release edges.

        ``owned`` says whether the Operator Screen owns the keyboard right now:
        its window is the key window and no on-screen text field reads GTK key
        events. Quartz reports keys typed into another window (Spotlight) and
        into those text fields as well, so on macOS a press that starts while
        the screen does not own the keyboard, or with Command / Control /
        Option held, drives nothing here until it is released; a shortcut
        press still reaches the bus with its modifiers. The evdev and fallback
        pollers ignore ``owned``.

        Two paths share the same poll loop:

        - **Discrete-action queue** (legacy): keys in
          :meth:`_discrete_polled_keys` populate ``_pending_presses``
          on the press edge so the app-orchestration loop's
          ``consume_key_presses`` can drive controller-config actions.
        - **Event bus**: if a bus is attached, every key in :data:`POLLED_KEYS` emits a
          :class:`KeyEvent` on each press / release transition.
          ``OscTransmitterManager`` subscribes to enqueue plans for
          matching ``HotkeyTrigger`` rows.

        Modifier state is snapshotted once at the top of the call,
        so every event emitted from this frame carries the same
        modifier set – see :meth:`_current_modifiers`.

        When no bus is attached (headless / test harnesses), the
        bus-only ``POLLED_KEYS`` walk would burn ``is_key_pressed``
        syscalls for keys nothing consumes – narrow the loop to just
        the discrete-action set in that case. The bus binding is
        fixed at construction (no runtime setter), but the discrete set
        itself can shrink on a config rebind (e.g. ``key_next_marker``
        ``n`` -> ``m``), which would otherwise leave the dropped key's
        ``_prev_key_state`` entry stranded at ``True``. The prune below
        drops edge state for any key no longer in ``keys_to_poll`` so a
        later re-add re-sees the press edge instead of a phantom held state.
        """
        gated = self._gated()
        held = self._poller.get_pressed_keys(POLLED_KEYS)
        self._swallowed &= held
        if gated or self._gated_last_poll:
            # A screen closed by a GTK key event, or an unlock, leaves keys held: no press edge for them.
            self._swallowed |= held
        if not self._is_fallback:
            self._echoes = self._echoes & held if gated else held
        self._gated_last_poll = gated
        discrete = self._discrete_polled_keys()
        regained = self._read_owner(owned)
        if self._event_bus is not None:
            # Physically held modifiers, swallowed or gated or not.
            modifiers = self._current_modifiers()
            keys_to_poll: list[str] | frozenset[str] = POLLED_KEYS
        else:
            # No bus → no emission, no need to query modifier state.
            modifiers = frozenset()
            keys_to_poll = discrete
        for key in keys_to_poll:
            is_pressed = not gated and self._held(key)
            was_pressed = self._prev_key_state.get(key, False)
            if is_pressed and not was_pressed:
                if self._claim_press(key, regained):
                    if key in discrete and key not in self._shortcuts:
                        self._pending_presses.append(key)
                    if self._event_bus is not None:
                        self._emit_key_event(key, modifiers, "press")
            elif not is_pressed and self._release_reaches_bus(key, was_pressed):
                self._emit_key_event(key, modifiers, "release")
            self._prev_key_state[key] = is_pressed
        # Drop edge state for keys no longer polled (discrete-set shrink on a
        # rebind, or the bus-less narrowing) so a key that leaves the polled
        # set can't strand a True ``was_pressed`` and swallow its next edge.
        stale = [k for k in self._prev_key_state if k not in keys_to_poll]
        for k in stale:
            del self._prev_key_state[k]
        if self._tracks_owner:
            self._forget_released({k for k, down in self._prev_key_state.items() if down})

    def _read_owner(self, owned: bool) -> bool:
        """Record this frame's owner; True when the screen just got the keyboard back."""
        if not self._tracks_owner:
            return False
        regained = owned and not self._owned
        self._owned = owned
        self._shortcut_held = owned and any(self._poller.is_key_pressed(m) for m in self._shortcut_modifiers())
        return regained

    def _claim_press(self, key: str, regained: bool) -> bool:
        """Whether a new press is the Operator Screen's, recording whose it is.

        On the frame the keyboard comes back, a new press may be the one that
        handed it back (the Escape that closed Spotlight), so it is not ours.
        Seen while the screen does not own the keyboard, a claim still held is
        the same press again after ``clear()`` and stays claimed.
        """
        if not self._tracks_owner:
            return True
        gtk_ahead = key in self._gtk_ahead
        self._gtk_ahead.discard(key)
        if not self._owned or regained or key in self._elsewhere:
            if self._claimed.get(key) is not None:
                del self._claimed[key]
                self._copied.discard(key)
            self._elsewhere.add(key)
            return False
        self._claimed[key] = None
        if gtk_ahead:
            self._copied.add(key)
        else:
            self._copied.discard(key)
        if self._shortcut_held and key not in self._MODIFIER_KEY_TO_NAME:
            self._shortcuts.add(key)
        return True

    def _release_reaches_bus(self, key: str, was_pressed: bool) -> bool:
        """The bus gets a release exactly when it got that press (macOS: a held claim)."""
        if self._event_bus is None:
            return False
        if not self._tracks_owner:
            return was_pressed
        return key in self._claimed and self._claimed[key] is None

    def _forget_released(self, held: set[str]) -> None:
        self._elsewhere &= held
        self._shortcuts &= held
        self._gtk_ahead &= held
        now = self._clock()
        for key, released_at in list(self._claimed.items()):
            if key in held:
                continue
            if key in self._copied or (released_at is not None and now - released_at > _GTK_COPY_GRACE_S):
                del self._claimed[key]
                self._copied.discard(key)
            elif released_at is None:
                self._claimed[key] = now

    def _note_gtk_key_down(self, key: str) -> None:
        """A GTK key-down reached a screen that reads the poll: mark its press copied."""
        if key in self._claimed:
            self._copied.add(key)
        else:
            self._gtk_ahead.add(key)

    def take_text_key(self, key: str) -> bool:
        """Hand a GTK key-down to an on-screen text field.

        False when the poll already acted on this press, such as the Enter that
        opened the field, or on one of its auto-repeats, including a copy GTK
        delivers shortly after the key is up again. Otherwise the poll leaves
        the press alone, even if the field closes before it sees it.
        """
        if not self._tracks_owner:
            return True
        if key in self._claimed:
            self._copied.add(key)
            return False
        if key in _POLLED_KEY_SET:
            self._elsewhere.add(key)
        return True

    def _emit_key_event(
        self,
        key: str,
        modifiers: frozenset[str],
        edge: Literal["press", "release"],
    ) -> None:
        """Emit one :class:`KeyEvent` to the bus. Lazy-imported to keep
        the keyboard module load-free of the OSC trigger model when
        no bus is attached (e.g. headless test harnesses)."""
        # pragma: no cover – guarded by the call-site check; mypy
        # narrows ``self._event_bus`` only inside the ``if`` body
        # there, so the explicit guard here is belt-and-braces.
        if self._event_bus is None:  # pragma: no cover
            return
        from openfollow.input.events import KeyEvent

        self._event_bus.emit_key(
            KeyEvent(
                key=key,
                modifiers=modifiers,
                edge=edge,
            )
        )

    def consume_key_presses(self) -> list[str]:
        """Return and clear pending key presses. Call after poll_discrete_keys."""
        presses = self._pending_presses[:]
        self._pending_presses.clear()
        return presses

    def on_key_down(self, event: dict[str, Any]) -> None:
        """Handle key press events from GTK: they feed the fallback poller, and
        on macOS only mark which polled presses GTK has delivered."""
        key = event.get("key", "")
        if len(key) == 1:
            key = key.lower()

        if not self._is_fallback:
            if self._tracks_owner:
                self._note_gtk_key_down(key)
            return

        if key in POLLED_KEYS:
            self._poller.on_key_down(key)  # type: ignore[attr-defined]

    def on_key_up(self, event: dict[str, Any]) -> None:
        """Handle key release events from GTK (fallback mode only)."""
        if not self._is_fallback:
            return

        key = event.get("key", "")
        if len(key) == 1:
            key = key.lower()

        if key in POLLED_KEYS:
            self._poller.on_key_up(key)  # type: ignore[attr-defined]

    def clear(self) -> None:
        """Drop all tracked key state.

        Wired to context switches – return from a modal/overlay to direct
        marker control, and window focus-out – so a key held across the switch
        (or one whose key-up GTK dropped under load) can't keep driving the
        marker once control comes back. Resets
        the fallback poller's pressed set and the handler's edge state together
        so the next poll sees no stale ``was_pressed`` (no spurious release
        edge). The hardware pollers (macOS, evdev) read the keyboard directly
        and have no ``clear``; only their edge state is reset. On macOS a press
        that started for another owner stays ignored until it is released.

        On the fallback this recovers on a context switch, not mid-gameplay: a
        dropped key-up during continuous control still needs the operator to
        tap the key.
        """
        clear_fn = getattr(self._poller, "clear", None)
        if callable(clear_fn):
            clear_fn()
        self._prev_key_state.clear()

    def update(self, dt: float) -> tuple[float, float, float] | None:
        """Process keyboard input and return marker movement velocity.

        Args:
            dt: Delta time (unused - kept for API consistency)

        Returns:
            (vx, vy, vz) velocity in m/s if marker should move, None otherwise
        """
        cc = self.app._config.controller
        # Keyboard movement scales by the selected marker's
        # per-marker speed (falls back to ``MarkerConfig.move_speed``).
        # The caller in ``InputManager.update`` skips movement application
        # when ``_selected_id`` is None, so the fallback only fires for
        # tests that don't go through that gate.
        move_speed = self.app.get_marker_move_speed(self.app._selected_id)

        gated = self._gated()

        def pressed(key: str) -> bool:
            if not key or gated or (self._tracks_owner and not self._drives_screen(key)):
                return False
            return self._held(key)

        layout = MOVEMENT_LAYOUTS.get(cc.key_move_layout, MOVEMENT_LAYOUTS["wasd"])
        vx = vy = vz = 0.0

        if pressed(layout["forward"]):
            vy += move_speed
        if pressed(layout["back"]):
            vy -= move_speed
        if pressed(layout["left"]):
            vx -= move_speed
        if pressed(layout["right"]):
            vx += move_speed

        if vx != 0.0 and vy != 0.0:
            mag = math.sqrt(vx * vx + vy * vy)
            vx = vx / mag * move_speed
            vy = vy / mag * move_speed

        if pressed(cc.key_move_z_up):
            vz += move_speed
        if pressed(cc.key_move_z_down):
            vz -= move_speed

        if vx != 0.0 or vy != 0.0 or vz != 0.0:
            return (vx, vy, vz)

        return None
