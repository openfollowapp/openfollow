# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""3D Mouse (3Dconnexion 6DOF) input handler.

A background daemon thread polls the device over HID and publishes the latest
six-axis deflection plus button state under a lock; the per-frame ``update``
runs on the GTK tick, consuming the latest snapshot so a blocking HID read
never lands on the vsync callback. ``pyspacemouse`` is imported lazily inside
the thread; when it can't load, the handler stays inert and the rest of the
input subsystem is unaffected.

Axis shaping (deadzone + response curve) mirrors the gamepad handler. Each of
the six source axes resolves to a marker target (``none``/``x``/``y``/``z``/
``speed``) with its own sensitivity and invert; ``speed``-mapped axes ramp the
move-speed while held. The returned velocity is a unit rate – the caller scales
it by the marker's move-speed – so the handler stays free of app state.
"""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import io
import itertools
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from importlib import metadata
from typing import TYPE_CHECKING, Any, Protocol

import psutil

from openfollow.configuration import MOUSE3D_AXES, _coerce_float
from openfollow.input.controller_identity import resolve_key
from openfollow.input.mouse3d_status import BackendState, DeviceState, Mouse3DDeviceStatus, Mouse3DStatus
from openfollow.input.shaping import shape_axis

if TYPE_CHECKING:
    from openfollow.configuration import Mouse3DConfig

logger = logging.getLogger(__name__)

# User-facing controller name (HUD / web status) for a 3D Mouse "controller".
MOUSE3D_NAME = "3D Mouse"

# Reconnect backoff bounds (seconds) and poll cadence. The poll is interruptible
# via the stop Event so shutdown is prompt.
_RECONNECT_MIN_S = 0.5
_RECONNECT_MAX_S = 5.0
_IDLE_POLL_S = 0.005
_POLL_S = 0.004
# A 3D mouse reports only while deflected (about every 8 ms, even held still).
# This long a run of silent (no-report) reads means it's centered, so a latched
# non-zero reading is a dropped return-to-center report; re-zero it before the
# marker glides untouched.
_RECENTER_AFTER_IDLE_S = 0.2
# pyspacemouse's state stamp before the first report.
_NO_REPORT_STAMP = -1.0
# Identify: LED states played this far apart. The LED is lit while the puck is
# in use, so the blink starts dark and ends lit again.
_IDENTIFY_BLINKS = (False, True, False, True, False, True)
_IDENTIFY_BLINK_S = 0.25
# Move-speed steps per second at full deflection for a ``speed``-mapped axis.
_SPEED_AXIS_RATE = 6.0
# Web "Detect" flow: how long to watch for a button press after the click, and
# the poll cadence within that window.
_DETECT_TIMEOUT_S = 2.0
_DETECT_POLL_S = 0.01

# Config source-axis name -> device State attribute.
_AXIS_SOURCE = {
    "pan_x": "x",
    "pan_y": "y",
    "lift": "z",
    "pitch": "pitch",
    "yaw": "yaw",
    "roll": "roll",
}

# 3Dconnexion USB vendor/product range (kept in step with the udev rule in
# packaging/udev/99-openfollow-3dmouse.rules).
_VID_3DCONNEXION = 0x256F
_VID_LOGITECH_LEGACY = 0x046D
_SPACEMOUSE_PID_LO = 0xC600
_SPACEMOUSE_PID_HI = 0xC6FF
# The HID usage a 6DOF puck declares: Generic Desktop / Multi-axis Controller.
_PUCK_USAGE = (0x01, 0x08)

# Models pyspacemouse has no profile for, read with a sibling's profile under
# their own IDs and name: (vid, pid) -> (name, sibling (vid, pid)).
_LOCAL_PROFILES: dict[tuple[int, int], tuple[str, tuple[int, int]]] = {
    (0x046D, 0xC628): ("SpaceNavigatorForNotebooks", (0x046D, 0xC626)),
    (0x256F, 0xC62F): ("SpaceMouseWirelessReceiver", (0x256F, 0xC62E)),
    (0x256F, 0xC631): ("SpaceMouseProWirelessCabled", (0x256F, 0xC632)),
    (0x256F, 0xC636): ("SpaceMouseModule", (0x256F, 0xC635)),
}

# 3Dconnexion's macOS driver holds every puck while this process of it runs.
_3DCONNEXION_HELPER = "3DconnexionHelper"

# How often the manager re-enumerates connected pucks (hotplug), seconds.
_ENUMERATE_INTERVAL_S = 1.5


def _driver_holds_pucks() -> bool:
    """True while 3Dconnexion's own driver holds the pucks, so no other process can open one."""
    if sys.platform != "darwin":
        return False
    try:
        return any(p.info["name"] == _3DCONNEXION_HELPER for p in psutil.process_iter(["name"]))
    except psutil.Error:
        return False


def quit_driver_helper() -> bool:
    """Ask this user's ``3DconnexionHelper`` to quit; False when one refused.

    It starts again at the next login. Elsewhere there is none to quit.
    """
    if sys.platform != "darwin":
        return True
    refused = False
    try:
        helpers = [
            proc
            for proc in psutil.process_iter(["name", "uids"])
            if proc.info.get("name") == _3DCONNEXION_HELPER
            and proc.info.get("uids") is not None
            and proc.info["uids"].real == os.getuid()
        ]
    except psutil.Error:
        helpers, refused = [], True
    for proc in helpers:
        try:
            proc.terminate()
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            refused = True
    if refused:
        logger.warning("3DconnexionHelper refused to quit")
    else:
        logger.info("Asked 3DconnexionHelper to quit")
    return not refused


@functools.cache
def _backend_version() -> str:
    """The installed pyspacemouse version, reported in the status."""
    try:
        return metadata.version("pyspacemouse")
    except metadata.PackageNotFoundError:
        return ""


def _in_3dconnexion_range(vendor_id: int, product_id: int) -> bool:
    """True for a USB VID/PID 3Dconnexion ships its devices under, pucks or not."""
    if vendor_id == _VID_3DCONNEXION:
        return True
    return vendor_id == _VID_LOGITECH_LEGACY and _SPACEMOUSE_PID_LO <= product_id <= _SPACEMOUSE_PID_HI


@functools.cache
def _device_profiles() -> dict[tuple[int, int], Any] | None:
    """``(vid, pid)`` -> how to open that model: ``None`` for a built-in profile, else the local spec.

    ``None`` overall when the backend's table can't be read. Cached because a
    *failed* import is not cached by Python the way a successful one is, so an
    uncachable answer would otherwise be re-attempted on every enumeration pass.
    """
    try:
        from pyspacemouse import get_device_specs  # lazy
    except ImportError as exc:
        logger.debug("3D Mouse device profiles unavailable: %s", exc)
        return None
    try:
        builtin = {(int(spec.vendor_id), int(spec.product_id)): spec for spec in get_device_specs().values()}
    except Exception as exc:  # noqa: BLE001 - an unreadable table must not stop enumeration
        logger.debug("3D Mouse device profiles unreadable: %s", exc)
        return None
    profiles: dict[tuple[int, int], Any] = dict.fromkeys(builtin)
    for ids, (name, sibling) in _LOCAL_PROFILES.items():
        # A built-in profile wins. Built-in specs are in the LEGACY axis
        # convention the built-in open applies, so a copy reads like its sibling.
        if ids in profiles or sibling not in builtin:
            continue
        try:
            profiles[ids] = replace(builtin[sibling], name=name, vendor_id=ids[0], product_id=ids[1])
        except Exception as exc:  # noqa: BLE001 - a spec this code can't copy leaves that model unprofiled
            logger.debug("3D Mouse local profile %s not built: %s", name, exc)
    return profiles


@dataclass(frozen=True)
class Mouse3DDeviceInfo:
    """Identity of one connected 3D Mouse, keyed by its HID path."""

    path: str
    product_name: str = ""
    serial: str = ""
    vendor_id: int = 0
    product_id: int = 0
    # The socket the puck is plugged into (see controller_identity), or None.
    port_key: str | None = None
    # False for a puck with no device profile; never opened.
    profiled: bool = True


class Mouse3DBackend(Protocol):
    """Enumerates and opens 3D mice. Injected as a fake in tests."""

    def enumerate(self) -> list[Mouse3DDeviceInfo]: ...  # pragma: no cover - Protocol method body, never executed

    def open(self, path: str) -> Any: ...  # pragma: no cover - Protocol method body, never executed


class _PySpaceMouseBackend:
    """Real backend over ``pyspacemouse`` and its ``hidapi`` binding.

    hidapi reports one entry per HID top-level collection, so a single puck
    appears several times at the same path; each path is classified across all
    its entries and opened once with ``open_by_path``. The path is opaque: a
    ``/dev/hidraw*`` node on Linux, ``DevSrvsID:<id>`` on macOS.
    """

    def __init__(self) -> None:
        # Devices already reported as undrivable, so a puck with no profile is
        # named once rather than on every enumeration pass.
        self._unprofiled_warned: set[tuple[int, int]] = set()

    def enumerate(self) -> list[Mouse3DDeviceInfo]:
        """Every attached puck, profiled or not, one per HID path.

        A node is a puck when one of its entries declares the Multi-axis
        Controller usage under a 3Dconnexion VID/PID. Without a readable profile
        table every such puck counts as profiled, so a broken table surfaces as
        an open error rather than a silently missing puck.

        Raises when the HID library won't load or can't list devices, so that
        is never mistaken for nothing being plugged in.
        """
        nodes: dict[str, list[dict[str, Any]]] = {}
        for entry in _hid_entries():
            path = _hid_path(entry)
            if path:
                nodes.setdefault(path, []).append(entry)
        profiles = _device_profiles()
        infos: list[Mouse3DDeviceInfo] = []
        for path in sorted(nodes):
            dev = _puck_entry(nodes[path], profiles)
            if dev is None:
                continue
            vid, pid = _hid_ids(dev)
            profiled = profiles is None or (vid, pid) in profiles
            if not profiled:
                self._note_unprofiled(vid, pid, dev)
            infos.append(
                Mouse3DDeviceInfo(
                    path=path,
                    product_name=str(dev.get("product_string") or ""),
                    serial=str(dev.get("serial_number") or ""),
                    vendor_id=vid,
                    product_id=pid,
                    port_key=resolve_key(path),
                    profiled=profiled,
                )
            )
        return infos

    def _note_unprofiled(self, vendor_id: int, product_id: int, dev: dict[str, Any]) -> None:
        """Name a puck with no device profile, once."""
        key = (vendor_id, product_id)
        if key in self._unprofiled_warned:
            return
        self._unprofiled_warned.add(key)
        logger.warning(
            "3D Mouse %04x:%04x (%s) has no device profile, so it is skipped.",
            vendor_id,
            product_id,
            str(dev.get("product_string") or "unnamed"),
        )

    def open(self, path: str) -> Any:
        """Open one puck; a node this process may not read raises ``PermissionError``.

        hidapi reports a refused open without its errno, so the node's own
        access is what tells a permission problem from any other failure.
        """
        import pyspacemouse  # lazy

        local_spec = _local_spec_at(path)
        try:
            # ``open_by_path`` prints to stdout on success; keep the log clean.
            with contextlib.redirect_stdout(io.StringIO()):
                if local_spec is None:
                    return pyspacemouse.open_by_path(path)
                return pyspacemouse.open_by_path(path, device_spec=local_spec)
        except Exception as exc:
            if os.path.exists(path) and not os.access(path, os.R_OK | os.W_OK):
                raise PermissionError(f"{path} is not readable and writable by this process") from exc
            raise


def _local_spec_at(path: str) -> Any | None:
    """The local spec for the device at ``path`` now, ``None`` for any other.

    Read from the node's current IDs, never remembered from an enumeration:
    a custom spec skips pyspacemouse's own ID check, and a hidraw node can be
    handed to another device between two passes.
    """
    profiles = _device_profiles()
    if profiles is None:
        return None
    for dev in _hid_entries():
        if _hid_path(dev) == path:
            return profiles.get(_hid_ids(dev))
    return None


def _load_hid_binding() -> None:
    """Load hidapi on the calling thread, never a worker.

    On macOS hidapi schedules its device manager on the run loop of the thread
    that loads it, and its exit handler closes the manager there: a worker's
    run loop is gone by then, and the process crashes as it exits.
    """
    try:
        from pyspacemouse._hid import get_hid  # lazy: imports the hidapi binding

        get_hid()
    except Exception:  # noqa: BLE001 - the supervisor's enumeration reports why
        return


def _hid_entries() -> list[dict[str, Any]]:
    """hidapi's device list, through the binding pyspacemouse opens with, so the paths match."""
    from pyspacemouse._hid import get_hid  # lazy: imports the hidapi binding

    return list(get_hid().enumerate())


def _hid_path(dev: dict[str, Any]) -> str | None:
    # Decoded as open_by_path decodes it, so the path it is handed matches exactly.
    path = dev.get("path")
    return os.fsdecode(path) if path else None


def _hid_ids(dev: dict[str, Any]) -> tuple[int, int]:
    return int(dev.get("vendor_id") or 0), int(dev.get("product_id") or 0)


def _hid_usage(dev: dict[str, Any]) -> tuple[int, int]:
    return int(dev.get("usage_page") or 0), int(dev.get("usage") or 0)


def _puck_entry(entries: list[dict[str, Any]], profiles: dict[tuple[int, int], Any] | None) -> dict[str, Any] | None:
    """The entry that makes one HID path a puck, or ``None`` when it is not one."""
    for dev in entries:
        if _hid_usage(dev) == _PUCK_USAGE and _in_3dconnexion_range(*_hid_ids(dev)):
            return dev
    if any(_hid_usage(dev) != (0, 0) for dev in entries):
        return None
    # An older hidapi reports no usage for any collection: only a profile vouches for the node.
    dev = entries[0]
    return dev if profiles is not None and _hid_ids(dev) in profiles else None


def check_mouse3d_dependencies() -> list[str]:
    """Return pip-install names of missing 3D Mouse deps (``[]`` when present).

    Probes via :func:`importlib.util.find_spec` so the check never loads the
    HID binding.
    """
    if importlib.util.find_spec("pyspacemouse") is None:
        return ["pyspacemouse"]
    return []


@dataclass(frozen=True)
class _Snapshot:
    """Latest raw device reading, published by the worker for ``update``."""

    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    roll: float = 0.0
    pitch: float = 0.0
    yaw: float = 0.0
    buttons: tuple[int, ...] = ()

    def is_centered(self) -> bool:
        """True when every axis is at rest (buttons ignored)."""
        return self.x == self.y == self.z == self.roll == self.pitch == self.yaw == 0.0


@dataclass
class Mouse3DUpdate:
    """Per-frame result the InputManager applies.

    ``velocity`` is a unit rate (the caller multiplies by the marker's
    move-speed). ``speed_steps`` is the signed number of discrete move-speed
    adjustments to apply this frame (button edges + ``speed``-axis ramp).
    ``fader_signal`` is a unit rate for ``fader``-mapped axes (the caller scales
    it by ``dt / marker_fader_max_speed_s`` and integrates into the marker's
    fader). The booleans fold into the shared action flags so the app's existing
    dispatch handles them.
    """

    velocity: tuple[float, float, float] = (0.0, 0.0, 0.0)
    speed_steps: int = 0
    fader_signal: float = 0.0
    reset: bool = False
    next_marker: bool = False
    prev_marker: bool = False
    toggle_help: bool = False
    toggle_zones: bool = False
    pathfinder: bool = False
    toggle_paths: bool = False


def _finite_axis(value: Any) -> float:
    """Coerce a device axis to a finite float clamped to [-1, 1]."""
    return _coerce_float(value, 0.0, lo=-1.0, hi=1.0)


class Mouse3DHandler:
    """Reads a 3D Mouse on a background thread; maps deflection to marker input.

    The read thread runs only while the feature is enabled: the InputManager
    starts it on enable and stops it on disable to match ``Mouse3DConfig.enabled``,
    which gates both the device read and movement application. The web Detect
    flow still works while disabled – ``detect_pressed_button`` opens the device
    for a one-shot poll when the thread isn't running.
    """

    def __init__(
        self,
        config: Mouse3DConfig,
        *,
        device_factory: Callable[[], Any] | None = None,
        instance_id: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = config
        # Session-unique id the manager hands out; stays while the path does.
        self.instance_id = instance_id
        self._clock = clock
        # ``None`` -> lazy ``pyspacemouse.open`` resolved on the worker thread.
        self._device_factory = device_factory
        self._lock = threading.Lock()
        # Serialises the web Detect flow so two concurrent requests can't both
        # open the singleton HID device.
        self._detect_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._snapshot: _Snapshot | None = None
        self._available = device_factory is not None  # real availability set by worker
        self._connected = False
        self._import_error: str | None = None
        # GTK-side edge-detection + speed-ramp accumulator (consumer state).
        self._prev_buttons: dict[int, bool] = {}
        self._speed_accum = 0.0
        # Worker-side press latch: the read thread samples far faster than the
        # frame rate, so a press+release landing entirely between two frames
        # would be lost by level detection alone. The worker records rising edges
        # here (its own prev-state map) and ``update`` drains them each frame.
        self._worker_prev_buttons: dict[int, bool] = {}
        self._pending_edges: set[int] = set()  # guarded by ``_lock``
        # One warning per run of unexpected open refusals; see ``_open_device``.
        self._open_refusal_logged = False
        # Why the latest open failed, cleared by a successful one. Guarded by ``_lock``.
        self._open_error: tuple[DeviceState, str] | None = None
        # Set once the worker's first open attempt has finished, either way.
        self._first_attempt = threading.Event()
        self._last_input_at: float | None = None
        # Identify: requested by the web (guarded by ``_lock``), then played by
        # the worker, which owns the device, as a schedule of LED states.
        self._has_led = False
        self._identify_requested = False
        self._blink_due: list[tuple[float, bool]] = []

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Start the read thread (idempotent).

        No-op unless the feature is enabled – the device is only read while in
        use. Also a no-op when ``pyspacemouse`` isn't installed (no point
        spawning a reconnect loop that can never open a device). An injected
        ``device_factory`` (tests) bypasses the dependency check.
        """
        if self._thread is not None and self._thread.is_alive():
            return
        if not self._cfg.enabled:
            return
        if self._device_factory is None and check_mouse3d_dependencies():
            with self._lock:
                self._available = False
            return
        # A fresh stop Event per worker: a prior worker whose join timed out keeps
        # watching its own (still-set) event, so it can't resurrect by reading a
        # shared event the new worker cleared.
        stop = threading.Event()
        self._stop = stop
        self._thread = threading.Thread(target=self._run, args=(stop,), daemon=True, name="Mouse3D")
        self._thread.start()

    def stop(self, *, wait: bool = False) -> None:
        """Signal the read thread to stop and release the device.

        Non-blocking by default: a live *disable* runs on the GTK main loop, so
        joining a worker parked in a blocking HID read would stall the HUD. We
        only set the (per-worker) stop Event and return; the daemon worker exits
        on its next stop check and closes the device in its ``finally``, and the
        pre-publish guard in ``_pump`` keeps a stopping worker from writing a
        reading after the stop (so the snapshot-clear below holds). App shutdown
        passes ``wait=True`` to join so the device is released before teardown.
        """
        self._stop.set()
        thread = self._thread
        self._thread = None
        if wait and thread is not None:
            thread.join(timeout=2.0)
        # Drop the last reading so re-enabling never re-applies a stale deflection.
        with self._lock:
            self._snapshot = None

    def reload_config(self, config: Mouse3DConfig) -> None:
        """Swap the mapping config (mapping is read on the GTK side)."""
        with self._lock:
            self._cfg = config

    # -- status (web/UI) ---------------------------------------------------

    @property
    def available(self) -> bool:
        """False once ``pyspacemouse`` failed to import; the HID binding is judged by enumeration."""
        with self._lock:
            return self._available

    @property
    def connected(self) -> bool:
        """True when a device is currently open."""
        with self._lock:
            return self._connected

    @property
    def has_led(self) -> bool:
        """Whether the puck has an LED Identify can blink; set each time it opens."""
        with self._lock:
            return self._has_led

    def latest_button(self) -> int | None:
        """Return a currently-pressed button index from the latest snapshot."""
        with self._lock:
            snap = self._snapshot
        if snap is None:
            return None
        for idx, pressed in enumerate(snap.buttons):
            if pressed:
                return idx
        return None

    def detect_pressed_button(self, timeout: float = _DETECT_TIMEOUT_S) -> int | None:
        """Watch briefly for a button press, for the web Detect bind flow.

        The operator clicks Detect, then presses the button to bind. When the
        read thread is running (feature enabled) this watches the published
        snapshot; otherwise it opens the device for a one-shot poll so buttons
        can be bound while the feature is still disabled. Returns the first
        pressed index seen within ``timeout`` seconds, or ``None``.
        """
        # Serialise so two concurrent web requests can't both open the singleton
        # HID device; a second concurrent detect no-ops rather than racing
        # open/read/close on the same node.
        if not self._detect_lock.acquire(blocking=False):
            return None
        try:
            with self._lock:
                running = self._thread is not None and self._thread.is_alive()
            if running:
                return self._poll_snapshot_button(timeout)
            return self._poll_device_button(timeout)
        finally:
            self._detect_lock.release()

    def _poll_snapshot_button(self, timeout: float) -> int | None:
        deadline = time.monotonic() + timeout
        while True:
            idx = self.latest_button()
            if idx is not None:
                return idx
            if time.monotonic() >= deadline:
                return None
            time.sleep(_DETECT_POLL_S)

    def _poll_device_button(self, timeout: float) -> int | None:
        try:
            factory = self._resolve_factory()
        except (ImportError, OSError) as exc:
            logger.debug("3D Mouse detect unavailable: %s", exc)
            return None
        device = self._open_device(factory)
        if device is None:
            return None
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    state = device.read()
                except Exception:  # noqa: BLE001 - a failed read must not raise out of the wait
                    return None
                buttons = tuple(int(bool(b)) for b in (getattr(state, "buttons", None) or ()))
                for idx, pressed in enumerate(buttons):
                    if pressed:
                        return idx
                time.sleep(_DETECT_POLL_S)
            return None
        finally:
            _safe_close(device)

    # -- per-frame consume (GTK thread) ------------------------------------

    @property
    def first_attempt_done(self) -> bool:
        """Whether the first try to open the device has finished."""
        return self._first_attempt.is_set()

    @property
    def open_error(self) -> tuple[DeviceState, str] | None:
        """Why the latest open failed and its own wording, or None after a good open."""
        with self._lock:
            return self._open_error

    @property
    def last_input_at(self) -> float | None:
        """Clock time of this puck's latest deflection or held button."""
        return self._last_input_at

    def take_presses(self) -> set[int]:
        """Buttons pressed since the last frame, consumed here so ``update`` does not see them again."""
        with self._lock:
            snap = self._snapshot
            pending = self._pending_edges
            self._pending_edges = set()
        return pending | (self._button_edges(snap.buttons) if snap is not None else set())

    def held_buttons(self) -> frozenset[int]:
        """Buttons held in the latest reading."""
        with self._lock:
            snap = self._snapshot
        if snap is None:
            return frozenset()
        return frozenset(idx for idx, pressed in enumerate(snap.buttons) if pressed)

    def request_identify(self) -> bool:
        """Blink the puck's LED so it can be picked out; False if it has none."""
        with self._lock:
            if not (self._connected and self._has_led):
                return False
            self._identify_requested = True
            return True

    def update(self, dt: float) -> Mouse3DUpdate:
        """Map the latest snapshot to a marker-input result for this frame."""
        with self._lock:
            snap = self._snapshot
            cfg = self._cfg
            pending_edges = self._pending_edges
            self._pending_edges = set()
        if snap is None:
            return Mouse3DUpdate()

        vx = vy = vz = 0.0
        speed_signal = 0.0
        fader_signal = 0.0
        for axis in MOUSE3D_AXES:
            raw = getattr(snap, _AXIS_SOURCE[axis])
            if getattr(cfg, f"invert_{axis}"):
                raw = -raw
            deadzone = float(getattr(cfg, f"deadzone_{axis}"))
            shaped = self._shape(raw, deadzone, cfg.curve) * float(getattr(cfg, f"sens_{axis}"))
            target = getattr(cfg, f"map_{axis}")
            if target == "x":
                vx += shaped
            elif target == "y":
                vy += shaped
            elif target == "z":
                vz += shaped
            elif target == "speed":
                speed_signal += shaped
            elif target == "fader":
                fader_signal += shaped
            # "none" -> ignore

        speed_steps = self._accumulate_speed(speed_signal, dt)
        # Worker-latched presses (may include a tap already released by now) plus
        # the current-frame level edge for a button still held at sample time.
        edges = self._button_edges(snap.buttons) | pending_edges
        if vx or vy or vz or speed_signal or fader_signal or edges or any(snap.buttons):
            self._last_input_at = self._clock()
        return Mouse3DUpdate(
            velocity=(vx, vy, vz),
            fader_signal=fader_signal,
            speed_steps=speed_steps
            + (1 if self._fired(cfg.btn_speed_up, edges) else 0)
            - (1 if self._fired(cfg.btn_speed_down, edges) else 0),
            reset=self._fired(cfg.btn_reset, edges),
            next_marker=self._fired(cfg.btn_next_marker, edges),
            prev_marker=self._fired(cfg.btn_prev_marker, edges),
            toggle_help=self._fired(cfg.btn_toggle_help, edges),
            toggle_zones=self._fired(cfg.btn_toggle_zones, edges),
            pathfinder=self._fired(cfg.btn_pathfinder, edges),
            toggle_paths=self._fired(cfg.btn_toggle_paths, edges),
        )

    def _shape(self, value: float, deadzone: float, curve: str) -> float:
        """Per-axis deadzone + response curve (shared with the gamepad)."""
        return shape_axis(value, deadzone, curve)

    def _accumulate_speed(self, signal: float, dt: float) -> int:
        """Integrate a ``speed``-axis signal into discrete steps (held ramps)."""
        if signal == 0.0:
            self._speed_accum = 0.0
            return 0
        self._speed_accum += signal * _SPEED_AXIS_RATE * dt
        steps = 0
        while self._speed_accum >= 1.0:
            steps += 1
            self._speed_accum -= 1.0
        while self._speed_accum <= -1.0:
            steps -= 1
            self._speed_accum += 1.0
        return steps

    def _button_edges(self, buttons: tuple[int, ...]) -> set[int]:
        """Rising edges since the last frame; updates the prev-state map."""
        edges: set[int] = set()
        new_prev: dict[int, bool] = {}
        for idx, value in enumerate(buttons):
            cur = bool(value)
            new_prev[idx] = cur
            if cur and not self._prev_buttons.get(idx, False):
                edges.add(idx)
        self._prev_buttons = new_prev
        return edges

    def _observe_button_edges(self, buttons: tuple[int, ...]) -> set[int]:
        """Rising edges seen on the worker thread; updates its prev-state map.

        Runs at the device read rate so a between-frame tap isn't missed. The
        prev-state map is worker-thread-only; the returned edges are latched
        into ``_pending_edges`` under the lock by the caller.
        """
        edges: set[int] = set()
        new_prev: dict[int, bool] = {}
        for idx, value in enumerate(buttons):
            cur = bool(value)
            new_prev[idx] = cur
            if cur and not self._worker_prev_buttons.get(idx, False):
                edges.add(idx)
        self._worker_prev_buttons = new_prev
        return edges

    @staticmethod
    def _fired(button_index: int, edges: set[int]) -> bool:
        """True when a bound (``>= 0``) button index rose this frame."""
        return button_index >= 0 and button_index in edges

    # -- worker thread -----------------------------------------------------

    def _run(self, stop: threading.Event) -> None:
        try:
            factory = self._resolve_factory()
        except (ImportError, OSError) as exc:
            logger.warning("3D Mouse support unavailable (pyspacemouse): %s", exc)
            with self._lock:
                self._available = False
                self._import_error = str(exc)
            self._first_attempt.set()
            return
        with self._lock:
            self._available = True
        backoff = _RECONNECT_MIN_S
        while not stop.is_set():
            device = self._open_device(factory)
            self._first_attempt.set()
            if device is None:
                with self._lock:
                    self._connected = False
                if stop.wait(backoff):
                    break
                backoff = min(backoff * 2.0, _RECONNECT_MAX_S)
                continue
            with self._lock:
                self._connected = True
                self._has_led = _has_led(device)
            # Lit while OpenFollow has the puck open and can use it.
            if self._has_led:
                _set_led_quietly(device, True)
            try:
                read_any = self._pump(device, stop)
            finally:
                with self._lock:
                    self._connected = False
                    # Don't serve the last deflection or a stale press on the
                    # next connect.
                    self._snapshot = None
                    self._pending_edges = set()
                    self._identify_requested = False
                    # A new connection has not been used yet.
                    self._last_input_at = None
                self._worker_prev_buttons = {}
                self._blink_due = []
                # A stop lets go of a puck that is still there; a failed read
                # means it is gone, with nothing left to switch off.
                if stop.is_set() and self._has_led:
                    _set_led_quietly(device, False)
                _safe_close(device)
            # Reset the backoff only once a read succeeded; an open whose first
            # read fails backs off like a failed open, so a flaky device can't
            # drive a tight reopen loop.
            if read_any:
                backoff = _RECONNECT_MIN_S
            elif stop.wait(backoff):
                break
            else:
                backoff = min(backoff * 2.0, _RECONNECT_MAX_S)

    def _resolve_factory(self) -> Callable[[], Any]:
        if self._device_factory is not None:
            return self._device_factory
        import pyspacemouse  # lazy

        open_fn: Callable[[], Any] = pyspacemouse.open
        return open_fn

    def _drive_identify(self, device: Any) -> None:
        """Advance a requested blink by clock, between reads, so reading never stops."""
        with self._lock:
            requested = self._identify_requested
            self._identify_requested = False
        now = self._clock()
        if requested:
            self._blink_due = [(now + i * _IDENTIFY_BLINK_S, on) for i, on in enumerate(_IDENTIFY_BLINKS)]
        while self._blink_due and now >= self._blink_due[0][0]:
            _due, on = self._blink_due.pop(0)
            try:
                device.set_led(on)
            except Exception:  # noqa: BLE001 - a failed LED write must never kill the read thread
                logger.debug("3D Mouse LED write failed", exc_info=True)
                self._blink_due = []

    def _open_device(self, factory: Callable[[], Any]) -> Any | None:
        try:
            device = factory()
        except (OSError, RuntimeError) as exc:
            # A refused open (pyspacemouse raises RuntimeError), a node this
            # process may not use or a device that went away (OSError) – all
            # retryable, so the reconnect loop keeps polling instead of dying.
            logger.debug("3D Mouse open failed: %s", exc)
            self._note_open_error(exc)
            return None
        except Exception as exc:  # noqa: BLE001 - a refused open must never kill the read thread
            # The loop reopens every backoff, so a refusal that will never
            # succeed is said once and kept at debug after that.
            logger.log(
                logging.DEBUG if self._open_refusal_logged else logging.WARNING,
                "3D Mouse open raised: %r",
                exc,
            )
            self._open_refusal_logged = True
            self._note_open_error(exc)
            return None
        # An opener returns a falsy value when no device is present.
        if not device:
            self._note_open_error(None)
            return None
        self._open_refusal_logged = False
        with self._lock:
            self._open_error = None
        return device

    def _note_open_error(self, exc: BaseException | None) -> None:
        if isinstance(exc, PermissionError):
            state = DeviceState.NOT_PERMITTED
        elif exc is not None and _driver_holds_pucks():
            state = DeviceState.HELD_BY_DRIVER
        else:
            state = DeviceState.OPEN_FAILED
        with self._lock:
            self._open_error = (state, "no device" if exc is None else str(exc) or type(exc).__name__)

    def _pump(self, device: Any, stop: threading.Event) -> bool:
        """Pump device readings into ``_snapshot`` until stop or disconnect.

        Returns whether a read succeeded, so the caller can tell a healthy
        connection (reset backoff) from an open that immediately failed to read
        (back off instead of tight-looping).
        """
        read_any = False
        idle_s = 0.0
        # pyspacemouse returns the same state on every read and stamps ``t`` only
        # when a report arrives, so an unchanged stamp is a silent read.
        last_stamp: object = _NO_REPORT_STAMP
        # Axes a recenter zeroed, by the value the backend still holds: it keeps
        # an axis until a report of that axis's own channel, so a button report
        # must not bring the dropped deflection back.
        zeroed: dict[str, float] = {}
        while not stop.is_set():
            self._drive_identify(device)
            try:
                state = device.read()
            except Exception as exc:  # noqa: BLE001 - a failed read must never kill the read thread
                logger.info("3D Mouse read failed (disconnect?): %r", exc)
                return read_any
            read_any = True
            stamp = getattr(state, "t", None)
            if stamp == last_stamp:
                # Sustained silence means the puck is centered. Re-zero a latched
                # non-zero reading (a dropped return-to-center report) so the
                # marker can't glide with hands off the device; buttons are kept
                # (they're edge-triggered on the consumer side).
                idle_s += _IDLE_POLL_S
                if idle_s >= _RECENTER_AFTER_IDLE_S:
                    with self._lock:
                        latched = self._snapshot
                        if latched is not None and not latched.is_centered():
                            zeroed.update((axis, v) for axis in _AXIS_SOURCE.values() if (v := getattr(latched, axis)))
                            self._snapshot = _Snapshot(buttons=latched.buttons)
                if stop.wait(_IDLE_POLL_S):
                    return read_any
                continue
            last_stamp = stamp
            idle_s = 0.0
            axes = {axis: _finite_axis(getattr(state, axis, 0.0)) for axis in _AXIS_SOURCE.values()}
            for axis, held in list(zeroed.items()):
                if axes[axis] == held:
                    axes[axis] = 0.0
                else:
                    del zeroed[axis]
            snapshot = _Snapshot(
                x=axes["x"],
                y=axes["y"],
                z=axes["z"],
                roll=axes["roll"],
                pitch=axes["pitch"],
                yaw=axes["yaw"],
                buttons=tuple(int(bool(b)) for b in (getattr(state, "buttons", None) or ())),
            )
            # Detect button presses at read rate so a tap between two frames is
            # latched rather than lost (prev-state map is worker-thread-only).
            edges = self._observe_button_edges(snapshot.buttons)
            # A stop may have arrived during the read. Don't publish a now-stale
            # reading: a non-blocking ``stop()`` clears the snapshot and relies on
            # the stopping worker not writing one back before it exits.
            if stop.is_set():
                return read_any
            with self._lock:
                self._snapshot = snapshot
                self._pending_edges.update(edges)
            if stop.wait(_POLL_S):
                return read_any
        return read_any


class Mouse3DManager:
    """Owns one :class:`Mouse3DHandler` per connected 3D Mouse.

    A background supervisor thread re-enumerates connected pucks (hotplug) and
    keys a handler per HID path. Devices are ordered by sorted path –
    the plug-order analog – so each connected puck's position is its local index;
    the InputManager turns that into a unified controller slot, mirroring
    gamepads. The axis/button mapping is shared across every puck (one
    ``Mouse3DConfig``); each puck drives the marker at its slot.
    """

    def __init__(self, config: Mouse3DConfig, *, backend: Mouse3DBackend | None = None) -> None:
        self._cfg = config
        self._backend = backend
        self._lock = threading.Lock()
        self._detect_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Every attached puck by sorted path; only profiled ones get a handler.
        self._infos: list[Mouse3DDeviceInfo] = []
        self._handlers: dict[str, Mouse3DHandler] = {}
        self._available = backend is not None or not check_mouse3d_dependencies()
        # The latest enumeration failure's wording, cleared by the next good pass.
        self._backend_error: str | None = None
        # Read here, at startup: ``status()`` runs on the stats path and must not probe.
        self._backend_version = _backend_version()
        self._next_id = itertools.count()
        # Handlers the supervisor's first pass started; None until that pass ran.
        self._first_scan: list[Mouse3DHandler] | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Start the enumeration supervisor (idempotent, no-op when disabled)."""
        if self._thread is not None and self._thread.is_alive():
            return
        if not self._cfg.enabled:
            return
        if self._backend is None and check_mouse3d_dependencies():
            with self._lock:
                self._available = False
            return
        if self._backend is None:
            _load_hid_binding()
        stop = threading.Event()
        self._stop = stop
        with self._lock:
            self._first_scan = None
            self._backend_error = None
        self._thread = threading.Thread(target=self._supervise, args=(stop,), daemon=True, name="Mouse3DMgr")
        self._thread.start()

    def stop(self, *, wait: bool = False) -> None:
        """Stop the supervisor and every per-device handler."""
        self._stop.set()
        thread = self._thread
        self._thread = None
        with self._lock:
            handlers = list(self._handlers.values())
            self._handlers = {}
            self._infos = []
        for handler in handlers:
            handler.stop(wait=wait)
        if wait and thread is not None:
            thread.join(timeout=2.0)

    def reload_config(self, config: Mouse3DConfig) -> None:
        """Swap the shared mapping into the manager and every live handler."""
        with self._lock:
            self._cfg = config
            handlers = list(self._handlers.values())
        for handler in handlers:
            handler.reload_config(config)

    # -- supervisor thread -------------------------------------------------

    def _resolve_backend(self) -> Mouse3DBackend:
        if self._backend is not None:
            return self._backend
        return _PySpaceMouseBackend()

    def _supervise(self, stop: threading.Event) -> None:
        backend = self._resolve_backend()
        with self._lock:
            self._backend = backend
            self._available = True
        while not stop.is_set():
            try:
                infos = backend.enumerate()
            except Exception as exc:  # noqa: BLE001 - a bad enumeration must not kill the loop
                self._note_backend_error(exc)
                infos = []
            else:
                self._note_backend_error(None)
            self._reconcile(backend, infos, stop)
            if stop.wait(_ENUMERATE_INTERVAL_S):
                break

    def _note_backend_error(self, exc: BaseException | None) -> None:
        """Keep the enumeration failure for the status; log each episode once."""
        error = None if exc is None else str(exc) or type(exc).__name__
        with self._lock:
            previous = self._backend_error
            self._backend_error = error
        if error is not None and previous is None:
            logger.warning("3D Mouse support could not start (HID library): %s", error)
        elif error is None and previous is not None:
            logger.info("3D Mouse support started after an earlier failure")

    def _reconcile(self, backend: Mouse3DBackend, infos: list[Mouse3DDeviceInfo], stop: threading.Event) -> None:
        """Start handlers for new paths, stop handlers for departed ones.

        Dedups by HID path (hidapi reports one entry per HID collection, so a
        single puck shows up several times at the same path) and orders by
        path so each connected puck's position is its stable local index.
        """
        deduped: dict[str, Mouse3DDeviceInfo] = {}
        for info in infos:
            if info.path and info.path not in deduped:
                deduped[info.path] = info
        infos = [deduped[path] for path in sorted(deduped)]
        wanted = {info.path for info in infos if info.profiled}
        with self._lock:
            if stop.is_set():
                # This supervisor's generation is over: a ``stop()`` in flight (it
                # sets the event before taking this lock) would not reap handlers
                # added now, and after a restart this scan is stale. The event is
                # the supervisor's own, never ``self._stop``, which a restart replaces.
                return
            to_add = [info for info in infos if info.path in wanted and info.path not in self._handlers]
            started: list[Mouse3DHandler] = []
            for info in to_add:
                handler = Mouse3DHandler(
                    self._cfg,
                    device_factory=self._opener_for(backend, info.path),
                    instance_id=next(self._next_id),
                )
                self._handlers[info.path] = handler
                started.append(handler)
            if self._first_scan is None:
                self._first_scan = list(started)
            removed = [self._handlers.pop(path) for path in list(self._handlers) if path not in wanted]
            self._infos = infos
            # Start under the lock so a concurrent ``stop()`` can't interleave
            # between register and start: it blocks on this lock, then its
            # snapshot includes and reaps these handlers. ``start()`` only spawns
            # a daemon thread (device_factory is set, so no dependency probe) and
            # takes the handler's own lock, not this one – no deadlock.
            for handler in started:
                handler.start()
        for handler in removed:
            handler.stop()

    @staticmethod
    def _opener_for(backend: Mouse3DBackend, path: str) -> Callable[[], Any]:
        def _open() -> Any:
            return backend.open(path)

        return _open

    def _connected_ordered(self) -> list[tuple[Mouse3DDeviceInfo, Mouse3DHandler]]:
        """Connected (info, handler) pairs in sorted-path order; position = index."""
        with self._lock:
            pairs = [(info, self._handlers.get(info.path)) for info in self._infos]
        return [(info, handler) for info, handler in pairs if handler is not None and handler.connected]

    # -- status (web/UI) ---------------------------------------------------

    @property
    def available(self) -> bool:
        """False when ``pyspacemouse`` is not installed; the HID binding is judged by enumeration."""
        with self._lock:
            return self._available

    @property
    def connected(self) -> bool:
        """True when at least one puck is currently open."""
        with self._lock:
            handlers = list(self._handlers.values())
        return any(handler.connected for handler in handlers)

    def initial_scan_settled(self) -> bool:
        """Whether the pucks present at start have all had their first open attempt."""
        if self._thread is None:
            return True
        with self._lock:
            first = self._first_scan
        return first is not None and all(handler.first_attempt_done for handler in first)

    def status(self) -> Mouse3DStatus:
        """What the subsystem observed, for the web section, ``/api/stats`` and the bundle.

        Reads what the supervisor already holds: it never enumerates or imports.
        """
        with self._lock:
            enabled = bool(self._cfg.enabled)
            available = self._available
            backend_error = self._backend_error
            pairs = [(info, self._handlers.get(info.path)) for info in self._infos]
        if not available:
            backend, error = BackendState.NOT_INSTALLED, "pyspacemouse is not installed"
        elif backend_error is not None:
            backend, error = BackendState.COULD_NOT_START, backend_error
        else:
            backend, error = BackendState.OK, ""
        devices = []
        for info, handler in pairs:
            state, detail = _device_state(handler)
            devices.append(
                Mouse3DDeviceStatus(
                    path=info.path,
                    product_name=info.product_name,
                    vendor_id=info.vendor_id,
                    product_id=info.product_id,
                    port_key=info.port_key,
                    state=state,
                    error=detail,
                )
            )
        return Mouse3DStatus(
            enabled=enabled,
            scanned=self.initial_scan_settled(),
            backend=backend,
            backend_error=error,
            backend_version=self._backend_version,
            devices=tuple(devices),
        )

    def connected_ids(self) -> list[int]:
        """Instance ids of open pucks, in sorted-path order."""
        return [handler.instance_id for _info, handler in self._connected_ordered()]

    def connected_devices(self) -> dict[int, Mouse3DDeviceInfo]:
        """Identity of each open puck, by instance id."""
        return {handler.instance_id: info for info, handler in self._connected_ordered()}

    def led_ids(self) -> set[int]:
        """Instance ids of open pucks with an LED Identify can blink."""
        return {handler.instance_id for _info, handler in self._connected_ordered() if handler.has_led}

    def last_input(self) -> dict[int, float]:
        """Instance id -> clock time of that puck's latest deflection or held button."""
        return {
            handler.instance_id: handler.last_input_at
            for _info, handler in self._connected_ordered()
            if handler.last_input_at is not None
        }

    def take_presses(self) -> dict[int, set[int]]:
        """Instance id -> buttons each open puck had pressed since the last frame; consumes them."""
        return {handler.instance_id: handler.take_presses() for _info, handler in self._connected_ordered()}

    def held_buttons(self) -> dict[int, frozenset[int]]:
        """Instance id -> buttons each open puck holds now."""
        return {handler.instance_id: handler.held_buttons() for _info, handler in self._connected_ordered()}

    def identify(self, instance_id: int) -> bool:
        """Blink one puck's LED; False if it is not open or has no LED."""
        for _info, handler in self._connected_ordered():
            if handler.instance_id == instance_id:
                return handler.request_identify()
        return False

    def latest_button(self) -> int | None:
        """First currently-pressed button across all open pucks (bindings shared)."""
        for _info, handler in self._connected_ordered():
            idx = handler.latest_button()
            if idx is not None:
                return idx
        return None

    def detect_pressed_button(self, timeout: float = _DETECT_TIMEOUT_S) -> int | None:
        """Watch every connected puck for a button press (web Detect bind flow)."""
        if not self._detect_lock.acquire(blocking=False):
            return None
        try:
            handlers = [handler for _info, handler in self._connected_ordered()]
            if handlers:
                return self._poll_snapshot_button(handlers, timeout)
            return self._poll_devices_button(timeout)
        finally:
            self._detect_lock.release()

    def _poll_snapshot_button(self, handlers: list[Mouse3DHandler], timeout: float) -> int | None:
        deadline = time.monotonic() + timeout
        while True:
            for handler in handlers:
                idx = handler.latest_button()
                if idx is not None:
                    return idx
            if time.monotonic() >= deadline:
                return None
            time.sleep(_DETECT_POLL_S)

    def _poll_devices_button(self, timeout: float) -> int | None:
        """One-shot open+poll of every enumerated puck (feature disabled path)."""
        try:
            backend = self._resolve_backend()
            infos = backend.enumerate()
        except Exception:  # noqa: BLE001 - detect is best-effort
            return None
        devices: list[Any] = []
        try:
            for info in infos:
                if not info.profiled:
                    continue
                try:
                    device = backend.open(info.path)
                except Exception as exc:  # noqa: BLE001 - detect is best-effort, one puck must not stop it
                    logger.debug("3D Mouse detect open failed: %r", exc)
                    continue
                if device:
                    devices.append(device)
            if not devices:
                return None
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                for device in devices:
                    try:
                        state = device.read()
                    except Exception:  # noqa: BLE001 - one puck failing a read must not end the wait
                        continue
                    buttons = tuple(int(bool(b)) for b in (getattr(state, "buttons", None) or ()))
                    for idx, pressed in enumerate(buttons):
                        if pressed:
                            return idx
                time.sleep(_DETECT_POLL_S)
            return None
        finally:
            for device in devices:
                _safe_close(device)

    # -- per-frame consume (GTK thread) ------------------------------------

    def update(self, dt: float) -> dict[int, Mouse3DUpdate]:
        """Per-device results keyed by instance id (only connected pucks)."""
        return {handler.instance_id: handler.update(dt) for _info, handler in self._connected_ordered()}


def idle_mouse3d_status(enabled: bool) -> Mouse3DStatus:
    """The status before any manager has reported: nothing scanned yet."""
    return Mouse3DStatus(enabled=enabled, scanned=False)


def _device_state(handler: Mouse3DHandler | None) -> tuple[DeviceState, str]:
    """One puck's state and the wording of its latest open failure."""
    if handler is None:
        # Only an unprofiled puck: the manager lists every other one with its handler.
        return DeviceState.NO_PROFILE, ""
    if handler.connected:
        return DeviceState.OPEN, ""
    error = handler.open_error
    if error is None:
        return DeviceState.OPENING, ""
    return error


def _has_led(device: Any) -> bool:
    """Whether pyspacemouse knows how to drive this puck's LED."""
    return getattr(getattr(device, "info", None), "led_id", None) is not None


def _set_led_quietly(device: Any, on: bool) -> None:
    try:
        device.set_led(on)
    except Exception:  # noqa: BLE001 - the light is a courtesy; reading must go on
        logger.debug("3D Mouse LED write failed", exc_info=True)


def _safe_close(device: Any) -> None:
    close = getattr(device, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:  # noqa: BLE001 - close is best-effort on teardown
        logger.debug("3D Mouse close raised", exc_info=True)
