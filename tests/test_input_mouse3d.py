# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Tests for the 3D Mouse (6DOF) input handler and its InputManager wiring.

The device is mocked at the boundary – a fake reader returning scripted state
snapshots – so the suite never imports real ``pyspacemouse`` or touches HID.
"""

from __future__ import annotations

import itertools
import logging
import math
import sys
import threading
import time
import types
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

import openfollow.input.input_manager as input_manager_module
import openfollow.input.mouse3d as mouse3d_module
from openfollow.configuration import MOUSE3D_AXES, AppConfig, MarkerConfig, Mouse3DConfig
from openfollow.input.controller_slots import SlotEntry
from openfollow.input.gamepad import GamepadUpdate
from openfollow.input.input_manager import InputManager
from openfollow.input.mouse3d import (
    Mouse3DDeviceInfo,
    Mouse3DHandler,
    Mouse3DManager,
    Mouse3DUpdate,
    _PySpaceMouseBackend,
    check_mouse3d_dependencies,
)
from openfollow.operator_messages import OperatorMessageStore
from openfollow.psn.marker import Marker

pytestmark = pytest.mark.unit

# Captured before the autouse stub below replaces the module attribute, so the
# tests that exercise the real lookup can still reach it.
_REAL_DEVICE_PROFILES = mouse3d_module._device_profiles

# The two built-in profiles the enumeration fixtures use, standing in for the
# backend's profile table.
_STUB_PROFILES = {(0x256F, 0xC635): None, (0x046D, 0xC626): None}


@pytest.fixture(autouse=True)
def _stub_backend_profiles(monkeypatch):  # noqa: ANN001, ANN201
    """Resolve profile lookups against a stub table, never the installed package.

    The lookup is cached, so it is cleared either side of every test: a table
    stubbed by one test must not answer another's.
    """
    _REAL_DEVICE_PROFILES.cache_clear()
    monkeypatch.setattr(mouse3d_module, "_device_profiles", lambda: _STUB_PROFILES)
    yield
    _REAL_DEVICE_PROFILES.cache_clear()


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #


_REPORT_STAMPS = itertools.count(1)


def _state(*, x=0.0, y=0.0, z=0.0, roll=0.0, pitch=0.0, yaw=0.0, buttons=(), t=None):  # noqa: ANN001, ANN201
    """A pyspacemouse state as one report leaves it: stamped ``t`` (fresh unless given)."""
    stamp = next(_REPORT_STAMPS) * 0.008 if t is None else t
    return SimpleNamespace(x=x, y=y, z=z, roll=roll, pitch=pitch, yaw=yaw, buttons=list(buttons), t=stamp)


def _never_reported():  # noqa: ANN202
    """The state pyspacemouse returns before the puck's first report."""
    return _state(t=-1.0)


class FakeDevice:
    """pyspacemouse 2.x read contract: every read returns the current state.

    Each scripted state is one report; once they are spent every read is silent
    and returns the last state again, its stamp unchanged.
    """

    def __init__(self, states: list[object] | None = None) -> None:
        self._states = list(states or [])
        self._current: object = _never_reported()
        self.closed = False

    def read(self) -> object:
        if self._states:
            self._current = self._states.pop(0)
        return self._current

    def close(self) -> None:
        self.closed = True


def _cfg(**overrides) -> Mouse3DConfig:  # noqa: ANN003
    """Mouse3DConfig with neutral shaping (linear curve, sens 1.0, deadzone 0)
    so handler-logic tests isolate the behaviour they set from the tuned
    product defaults. Axis targets keep their defaults unless overridden."""
    params: dict[str, object] = {"enabled": True, "curve": "linear"}
    for axis in MOUSE3D_AXES:
        params[f"sens_{axis}"] = 1.0
        params[f"deadzone_{axis}"] = 0.0
    params.update(overrides)
    return Mouse3DConfig(**params)  # type: ignore[arg-type]


def _handler(cfg: Mouse3DConfig | None = None, *, snapshot=None) -> Mouse3DHandler:  # noqa: ANN001
    """Handler with no thread; optionally seed the consumer snapshot directly."""
    h = Mouse3DHandler(cfg if cfg is not None else _cfg(), device_factory=lambda: None)
    if snapshot is not None:
        h._snapshot = snapshot
    return h


# --------------------------------------------------------------------------- #
# Axis -> velocity mapping
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "axis_kwargs,expected",
    [
        ({"x": 1.0}, (1.0, 0.0, 0.0)),  # pan_x -> x
        ({"y": 1.0}, (0.0, 1.0, 0.0)),  # pan_y -> y
        ({"z": 1.0}, (0.0, 0.0, 1.0)),  # lift -> z
    ],
)
def test_default_axis_targets_drive_xyz(axis_kwargs, expected) -> None:  # noqa: ANN001
    h = _handler(snapshot=_state(**axis_kwargs))
    assert h.update(0.016).velocity == pytest.approx(expected)


def test_pitch_and_roll_default_to_none() -> None:
    # pitch/roll default to "none" -> no velocity contribution.
    h = _handler(snapshot=_state(pitch=1.0, roll=1.0))
    assert h.update(0.016).velocity == pytest.approx((0.0, 0.0, 0.0))


def test_yaw_defaults_to_speed() -> None:
    # yaw maps to "speed" by default: no velocity, but it ramps move-speed.
    h = _handler(snapshot=_state(yaw=1.0))
    out = h.update(1.0)
    assert out.velocity == pytest.approx((0.0, 0.0, 0.0))
    assert out.speed_steps != 0


def test_invert_flips_axis_sign() -> None:
    h = _handler(_cfg(invert_pan_x=True), snapshot=_state(x=1.0))
    assert h.update(0.016).velocity[0] == pytest.approx(-1.0)


def test_sensitivity_scales_velocity() -> None:
    h = _handler(_cfg(sens_pan_x=2.5), snapshot=_state(x=1.0))
    assert h.update(0.016).velocity[0] == pytest.approx(2.5)


def test_remapped_axis_target() -> None:
    # pan_x re-pointed at z instead of x.
    h = _handler(_cfg(map_pan_x="z"), snapshot=_state(x=1.0))
    assert h.update(0.016).velocity == pytest.approx((0.0, 0.0, 1.0))


def test_two_axes_summing_into_same_target() -> None:
    h = _handler(_cfg(map_pan_x="x", map_pan_y="x"), snapshot=_state(x=1.0, y=1.0))
    assert h.update(0.016).velocity[0] == pytest.approx(2.0)


# --------------------------------------------------------------------------- #
# Deadzone + curve shaping
# --------------------------------------------------------------------------- #


def test_deadzone_suppresses_small_deflection() -> None:
    h = _handler(_cfg(deadzone_pan_x=0.2), snapshot=_state(x=0.1))
    assert h.update(0.016).velocity[0] == 0.0


def test_deadzone_rescales_above_threshold() -> None:
    # At deadzone 0.5, an input of 0.75 maps to (0.75-0.5)/(1-0.5) = 0.5 (linear).
    h = _handler(_cfg(deadzone_pan_x=0.5), snapshot=_state(x=0.75))
    assert h.update(0.016).velocity[0] == pytest.approx(0.5)


def test_deadzone_is_per_axis() -> None:
    # A big deadzone on pan_x suppresses x; pan_y (its own deadzone) still moves.
    h = _handler(_cfg(deadzone_pan_x=0.9, deadzone_pan_y=0.0), snapshot=_state(x=0.5, y=0.5))
    vx, vy, _ = h.update(0.016).velocity
    assert vx == 0.0
    assert vy == pytest.approx(0.5)


@pytest.mark.parametrize("curve", ["linear", "square", "log"])
@pytest.mark.parametrize(
    "mapping,axes",
    [
        ({}, ("x", "y")),
        ({"map_pan_x": "none", "map_pan_y": "none", "map_roll": "x", "map_pitch": "y"}, ("roll", "pitch")),
    ],
)
def test_diagonal_moves_the_marker_where_the_puck_is_pushed(curve: str, mapping: dict, axes: tuple) -> None:
    angle = math.radians(20)
    state = _state(**{axes[0]: 0.8 * math.cos(angle), axes[1]: 0.8 * math.sin(angle)})
    h = _handler(_cfg(curve=curve, deadzone_pan_x=0.05, deadzone_pan_y=0.05, **mapping), snapshot=state)
    vx, vy, _ = h.update(0.016).velocity
    assert math.degrees(math.atan2(vy, vx)) == pytest.approx(20)


def test_sensitivity_still_scales_each_axis_of_a_diagonal() -> None:
    h = _handler(_cfg(sens_pan_x=2.0), snapshot=_state(x=0.3, y=0.3))
    vx, vy, _ = h.update(0.016).velocity
    assert vx == pytest.approx(2 * vy)


def test_axes_that_do_not_steer_together_are_shaped_alone() -> None:
    h = _handler(_cfg(curve="square", map_pan_y="z"), snapshot=_state(x=0.5, y=0.5))
    assert h.update(0.016).velocity == pytest.approx((0.25, 0.0, 0.25))


def test_square_curve_shapes_magnitude() -> None:
    # square, no deadzone: 0.5 -> 0.25.
    h = _handler(_cfg(curve="square"), snapshot=_state(x=0.5))
    assert h.update(0.016).velocity[0] == pytest.approx(0.25)


def test_log_curve_shapes_magnitude() -> None:
    # log, no deadzone: two thirds of the travel give a tenth of the speed.
    h = _handler(_cfg(curve="log"), snapshot=_state(x=2 / 3))
    assert h.update(0.016).velocity[0] == pytest.approx(99 / 999)


def test_full_deadzone_is_inert() -> None:
    # deadzone 1.0 must not divide by zero, even at full deflection.
    h = _handler(_cfg(deadzone_pan_x=1.0), snapshot=_state(x=1.0))
    assert h.update(0.016).velocity[0] == 0.0


# --------------------------------------------------------------------------- #
# speed-mapped axis
# --------------------------------------------------------------------------- #


def test_speed_axis_accumulates_into_steps() -> None:
    # pitch mapped to speed, full deflection. Rate is 6 steps/s; one big frame
    # (dt=1s) yields 6 steps; velocity stays zero (speed isn't movement).
    h = _handler(_cfg(map_pitch="speed"), snapshot=_state(pitch=1.0))
    out = h.update(1.0)
    assert out.velocity == pytest.approx((0.0, 0.0, 0.0))
    assert out.speed_steps == 6


def test_speed_axis_negative_direction() -> None:
    h = _handler(_cfg(map_pitch="speed"), snapshot=_state(pitch=-1.0))
    assert h.update(1.0).speed_steps == -6


def test_speed_axis_resets_accumulator_when_centered() -> None:
    # Below the axis deadzone -> shaped 0 -> no steps, accumulator cleared.
    h = _handler(_cfg(map_pitch="speed", deadzone_pitch=0.2), snapshot=_state(pitch=0.1))
    assert h.update(1.0).speed_steps == 0


def test_fader_axis_accumulates_into_signal() -> None:
    # A "fader"-mapped axis produces a unit fader_signal, no velocity.
    h = _handler(_cfg(map_pitch="fader"), snapshot=_state(pitch=1.0))
    out = h.update(0.016)
    assert out.velocity == pytest.approx((0.0, 0.0, 0.0))
    assert out.fader_signal == pytest.approx(1.0)
    assert out.speed_steps == 0


# --------------------------------------------------------------------------- #
# Buttons + edge detection
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "cfg_kwargs,index,attr",
    [
        ({"btn_reset": 0}, 0, "reset"),
        ({"btn_next_marker": 1}, 1, "next_marker"),
        ({"btn_prev_marker": 2}, 2, "prev_marker"),
        ({"btn_toggle_help": 3}, 3, "toggle_help"),
        ({"btn_toggle_zones": 4}, 4, "toggle_zones"),
        ({"btn_pathfinder": 2}, 2, "pathfinder"),
        ({"btn_toggle_paths": 3}, 3, "toggle_paths"),
    ],
)
def test_button_edge_fires_bound_action(cfg_kwargs, index, attr) -> None:  # noqa: ANN001
    buttons = [0] * 6
    buttons[index] = 1
    h = _handler(Mouse3DConfig(**cfg_kwargs), snapshot=_state(buttons=buttons))
    assert getattr(h.update(0.016), attr) is True


def test_button_bound_to_two_actions_fires_only_the_upper_one() -> None:
    # Every action tests its own field, so one press used to fire both.
    h = _handler(Mouse3DConfig(btn_reset=0, btn_next_marker=0), snapshot=_state(buttons=[1, 0]))
    result = h.update(0.016)
    assert result.reset is True
    assert result.next_marker is False


def test_speed_buttons_step_up_and_down() -> None:
    h = _handler(Mouse3DConfig(btn_next_marker=-1, btn_prev_marker=-1, btn_speed_up=0, btn_speed_down=1))
    h._snapshot = _state(buttons=[1, 0])
    assert h.update(0.016).speed_steps == 1
    # Re-press the down button (release up first so it doesn't re-fire).
    h._snapshot = _state(buttons=[0, 1])
    assert h.update(0.016).speed_steps == -1


def test_held_button_does_not_refire_until_released() -> None:
    h = _handler(Mouse3DConfig(btn_reset=0))
    h._snapshot = _state(buttons=[1])
    assert h.update(0.016).reset is True  # rising edge
    assert h.update(0.016).reset is False  # still held -> no edge
    h._snapshot = _state(buttons=[0])
    h.update(0.016)
    h._snapshot = _state(buttons=[1])
    assert h.update(0.016).reset is True  # re-pressed -> edge again


def test_button_tap_between_frames_still_fires() -> None:
    # The worker samples far faster than the frame rate; a press+release that
    # lands entirely between two frames must still fire (the worker latches the
    # rising edge) instead of being lost to level detection.
    h = _handler(_cfg(btn_next_marker=0))

    class _TapThenStop:
        def __init__(self, stop: object) -> None:
            self._stop = stop
            self.n = 0

        def read(self) -> object:
            self.n += 1
            if self.n == 1:
                self.last = _state(buttons=[1])  # press
            elif self.n == 2:
                self.last = _state(buttons=[0])  # release – still before any frame samples
            else:
                self._stop.set()
            return self.last

        def close(self) -> None:
            pass

    h._pump(_TapThenStop(h._stop), h._stop)
    # The snapshot now reads released, but the tap was latched during the burst.
    assert h.update(0.016).next_marker is True
    # Draining is one-shot: a later frame with no new press doesn't re-fire.
    assert h.update(0.016).next_marker is False


def test_unbound_button_index_never_fires() -> None:
    # An explicitly unbound (-1) action never fires, whatever is pressed.
    h = _handler(_cfg(btn_toggle_zones=-1), snapshot=_state(buttons=[1, 1, 1, 1]))
    assert h.update(0.016).toggle_zones is False


def test_no_snapshot_yields_empty_update() -> None:
    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: None)
    assert h.update(0.016) == Mouse3DUpdate()


# --------------------------------------------------------------------------- #
# Config reload + status
# --------------------------------------------------------------------------- #


def test_reload_config_swaps_mapping() -> None:
    h = _handler(Mouse3DConfig(map_pan_x="x"), snapshot=_state(x=1.0))
    assert h.update(0.016).velocity == pytest.approx((1.0, 0.0, 0.0))
    h.reload_config(Mouse3DConfig(map_pan_x="y"))
    assert h.update(0.016).velocity == pytest.approx((0.0, 1.0, 0.0))


def test_latest_button_returns_pressed_index() -> None:
    h = _handler(snapshot=_state(buttons=[0, 0, 1]))
    assert h.latest_button() == 2


def test_latest_button_none_without_press() -> None:
    h = _handler(snapshot=_state(buttons=[0, 0, 0]))
    assert h.latest_button() is None
    assert _handler().latest_button() is None  # no snapshot


def test_detect_pressed_button_one_shot_when_not_running() -> None:
    # Feature disabled / thread not started -> one-shot device open finds a press
    # so buttons can be bound while configuring.
    dev = FakeDevice([_state(buttons=[0, 1])])
    h = Mouse3DHandler(Mouse3DConfig(enabled=False), device_factory=lambda: dev)
    assert h._thread is None
    assert h.detect_pressed_button(timeout=0.5) == 1
    assert dev.closed is True  # one-shot probe opens then closes


def test_detect_pressed_button_times_out_to_none() -> None:
    dev = FakeDevice([_state(buttons=[0, 0])])  # one report with no press, then silence
    h = Mouse3DHandler(Mouse3DConfig(enabled=False), device_factory=lambda: dev)
    assert h.detect_pressed_button(timeout=0.05) is None


def test_detect_pressed_button_uses_snapshot_when_running() -> None:
    dev = FakeDevice([_state(buttons=[1, 0])])
    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: dev)
    h.start()
    try:
        assert _wait_until(lambda: h._snapshot is not None)
        assert h.detect_pressed_button(timeout=1.0) == 0
    finally:
        h.stop()


# --------------------------------------------------------------------------- #
# Worker thread (fake device)
# --------------------------------------------------------------------------- #


def _wait_until(predicate, timeout=2.0) -> bool:  # noqa: ANN001
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def test_worker_publishes_snapshot_from_device() -> None:
    dev = FakeDevice([_state(x=0.5, buttons=[1, 0])])
    # neutral shaping (linear, deadzone 0) so the published 0.5 reads back as 0.5.
    h = Mouse3DHandler(_cfg(), device_factory=lambda: dev)
    h.start()
    try:
        assert _wait_until(lambda: h.connected and h._snapshot is not None)
        assert h.available is True
        assert h.latest_button() == 0
        # The published snapshot maps through update().
        assert _wait_until(lambda: h.update(0.016).velocity[0] == pytest.approx(0.5))
    finally:
        h.stop()
    # stop() is non-blocking (no join), so the worker closes the device
    # asynchronously as it exits.
    assert _wait_until(lambda: dev.closed)


def test_worker_marks_disconnected_when_no_device() -> None:
    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: None)
    h.start()
    try:
        # Factory provided -> deps considered available; but no device opens.
        assert _wait_until(lambda: h.available and not h.connected)
    finally:
        h.stop()


def test_start_idempotent_while_running() -> None:
    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: FakeDevice())
    h.start()
    try:
        first = h._thread
        h.start()  # thread already alive -> no-op
        assert h._thread is first
    finally:
        h.stop()


def test_start_is_noop_when_disabled() -> None:
    # Default-disabled config: the device is only read while in use.
    h = Mouse3DHandler(Mouse3DConfig(enabled=False), device_factory=lambda: FakeDevice())
    h.start()
    try:
        assert h._thread is None
    finally:
        h.stop()


def test_start_is_noop_without_pyspacemouse(monkeypatch) -> None:
    # Enabled but pyspacemouse missing -> no thread (deterministic regardless of
    # whether the package happens to be installed in the test env).
    import openfollow.input.mouse3d as m3d_mod

    monkeypatch.setattr(m3d_mod, "check_mouse3d_dependencies", lambda: ["pyspacemouse"])
    h = Mouse3DHandler(Mouse3DConfig(enabled=True))
    h.start()
    try:
        assert h._thread is None
        assert h.available is False
    finally:
        h.stop()


def test_run_marks_unavailable_when_import_fails(monkeypatch) -> None:
    h = Mouse3DHandler(Mouse3DConfig(enabled=True))

    def _boom():
        raise ImportError("No module named 'pyspacemouse'")

    monkeypatch.setattr(h, "_resolve_factory", _boom)
    h._run(h._stop)  # synchronous; returns immediately on the import failure
    assert h.available is False
    assert h._import_error is not None


def test_stop_clears_snapshot() -> None:
    # A stale deflection must not survive a stop()->start() (disable/enable),
    # otherwise re-enabling re-applies the last reading before a fresh one.
    h = _handler(snapshot=_state(x=0.8))
    assert h._snapshot is not None
    h.stop()
    assert h._snapshot is None


class _SpyThread:
    """Stand-in thread that records whether ``join`` was called."""

    def __init__(self) -> None:
        self.joined = False

    def is_alive(self) -> bool:
        return True

    def join(self, timeout: float | None = None) -> None:
        self.joined = True


def test_stop_is_nonblocking_by_default() -> None:
    # A live disable runs on the GTK main loop; stop() must not join the worker
    # (a blocked HID read would otherwise stall the HUD up to the join timeout).
    h = _handler()
    spy = _SpyThread()
    h._thread = spy  # type: ignore[assignment]
    h.stop()
    assert spy.joined is False
    assert h._thread is None
    assert h._stop.is_set()


def test_stop_wait_joins_for_shutdown() -> None:
    # App shutdown passes wait=True so the device is released before teardown.
    h = _handler()
    spy = _SpyThread()
    h._thread = spy  # type: ignore[assignment]
    h.stop(wait=True)
    assert spy.joined is True
    assert h._thread is None


def test_pump_does_not_publish_after_stop_requested() -> None:
    # If a stop arrives mid-read, the stopping worker must not write the reading
    # back (which would undo a non-blocking stop()'s snapshot-clear).
    h = _handler()

    class _StopDuringRead:
        def read(self):  # noqa: ANN202
            h._stop.set()  # stop requested during this read
            return _state(x=0.9)

        def close(self) -> None:
            pass

    assert h._pump(_StopDuringRead(), h._stop) is True  # it did read
    assert h._snapshot is None  # but did not publish the post-stop reading


def test_reconnect_does_not_replay_stale_deflection() -> None:
    # Device delivers one deflection then drops; on reconnect the worker reports
    # connected but, until a fresh HID report arrives, must serve NO stale input.
    class _OneReadThenDrop:
        def __init__(self) -> None:
            self.n = 0
            self.closed = False

        def read(self) -> object:
            self.n += 1
            if self.n == 1:
                return _state(x=0.8)
            raise OSError("unplugged")

        def close(self) -> None:
            self.closed = True

    class _Idle:
        """Connected but silent – a real puck only reports while deflected."""

        def __init__(self) -> None:
            self.closed = False

        def read(self) -> object:
            return _never_reported()

        def close(self) -> None:
            self.closed = True

    seq: list[object] = [_OneReadThenDrop(), _Idle()]
    h = Mouse3DHandler(_cfg(), device_factory=lambda: seq.pop(0) if seq else _Idle())
    h.start()
    try:
        # Both devices opened: the flaky one dropped, the idle one reconnected.
        assert _wait_until(lambda: h.connected and not seq)
        # The idle device never publishes, so the stale 0.8 must not return.
        assert _wait_until(lambda: h._snapshot is None)
        assert h.update(0.016).velocity == (0.0, 0.0, 0.0)
    finally:
        h.stop()


def test_pump_reports_no_read_on_immediate_failure() -> None:
    # An open that errors on the first read returns read_any=False so the caller
    # backs off instead of tight-looping open->read-fail->reopen.
    class _Dead:
        def read(self) -> object:
            raise OSError("nope")

        def close(self) -> None:
            pass

    h = _handler()
    assert h._pump(_Dead(), h._stop) is False


def test_pump_reports_read_after_delivering_state() -> None:
    # A connection that delivers at least one reading returns read_any=True so
    # the caller resets the backoff for a prompt reconnect.
    h = _handler()

    class _OneThenStop:
        def __init__(self, stop: object) -> None:
            self._stop = stop
            self.n = 0

        def read(self) -> object:
            self.n += 1
            if self.n == 1:
                self.last = _state(x=0.3)
            else:
                self._stop.set()  # end the pump loop after the first reading
            return self.last

        def close(self) -> None:
            pass

    assert h._pump(_OneThenStop(h._stop), h._stop) is True


def test_pump_recenters_latched_deflection_when_device_goes_silent(monkeypatch) -> None:  # noqa: ANN001
    # A 3D mouse reports only while deflected; if the return-to-center report is
    # dropped and the device falls silent, the worker must re-zero the latched
    # deflection so the marker can't glide with hands off the puck. Buttons are
    # kept (they're edge-triggered on the consumer side).
    monkeypatch.setattr(mouse3d_module, "_RECENTER_AFTER_IDLE_S", mouse3d_module._IDLE_POLL_S)
    h = _handler()

    class _DeflectThenSilent:
        def __init__(self, stop: object) -> None:
            self._stop = stop
            self.n = 0

        def read(self) -> object:
            self.n += 1
            if self.n == 1:
                self.last = _state(x=0.9, buttons=[1])  # full +X deflection, button held
            if self.n >= 4:
                self._stop.set()  # end the loop after a few silent reads
            return self.last  # silent: same state, no return-to-center report arrived

        def close(self) -> None:
            pass

    h._pump(_DeflectThenSilent(h._stop), h._stop)
    assert h._snapshot is not None
    assert h._snapshot.is_centered()  # latched deflection re-zeroed
    assert h._snapshot.buttons == (1,)  # button state preserved


class _Script:
    """Reads a scripted sequence (a state is a report, ``None`` a silent read), then stops."""

    def __init__(self, stop: threading.Event, script: list[object | None]) -> None:
        self._stop = stop
        self._script = list(script)
        self._current: object = _never_reported()

    def read(self) -> object:
        if not self._script:
            self._stop.set()
        else:
            step = self._script.pop(0)
            if step is not None:
                self._current = step
        return self._current

    def close(self) -> None:
        pass


def test_a_held_deflection_that_keeps_reporting_is_never_re_zeroed(monkeypatch) -> None:  # noqa: ANN001
    # Held off-centre, a puck reports about every 8 ms even when the values do not change.
    # Two silent polls re-zero; the one silent read that ends the script does not.
    monkeypatch.setattr(mouse3d_module, "_RECENTER_AFTER_IDLE_S", 2 * mouse3d_module._IDLE_POLL_S)
    h = _handler()
    h._pump(_Script(h._stop, [_state(x=0.9) for _ in range(8)]), h._stop)
    assert h._snapshot is not None
    assert h._snapshot.x == 0.9


def test_a_report_after_a_recenter_is_published_again(monkeypatch) -> None:  # noqa: ANN001
    # Two silent polls re-zero; the one silent read that ends the script does not.
    monkeypatch.setattr(mouse3d_module, "_RECENTER_AFTER_IDLE_S", 2 * mouse3d_module._IDLE_POLL_S)
    h = _handler()
    h._pump(_Script(h._stop, [_state(x=0.9), None, None, None, _state(x=0.4)]), h._stop)
    assert h._snapshot is not None
    assert h._snapshot.x == 0.4


def test_a_button_report_after_a_recenter_keeps_the_axes_at_rest(monkeypatch) -> None:  # noqa: ANN001
    # The backend still holds the dropped deflection; a button report restamps it.
    monkeypatch.setattr(mouse3d_module, "_RECENTER_AFTER_IDLE_S", 2 * mouse3d_module._IDLE_POLL_S)
    h = _handler()
    h._pump(_Script(h._stop, [_state(x=0.9, yaw=0.3), None, None, None, _state(x=0.9, yaw=0.3, buttons=[1])]), h._stop)
    assert h._snapshot == mouse3d_module._Snapshot(buttons=(1,))


def test_an_axis_that_moves_after_a_recenter_is_published_again(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(mouse3d_module, "_RECENTER_AFTER_IDLE_S", 2 * mouse3d_module._IDLE_POLL_S)
    h = _handler()
    script = [_state(x=0.9, yaw=0.3), None, None, None, _state(x=0.85, yaw=0.3), _state(x=0.9, yaw=0.3)]
    h._pump(_Script(h._stop, script), h._stop)
    assert h._snapshot == mouse3d_module._Snapshot(x=0.9)  # yaw has not reported since


def test_a_second_recenter_keeps_the_axes_the_first_one_zeroed(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(mouse3d_module, "_RECENTER_AFTER_IDLE_S", 2 * mouse3d_module._IDLE_POLL_S)
    h = _handler()
    silence = [None, None, None]
    # A translation report moves x while yaw stays stale; then x's own return-to-center is lost too.
    script = [_state(x=0.9, yaw=0.3), *silence, _state(x=0.4, yaw=0.3), *silence, _state(x=0.4, yaw=0.3, buttons=[1])]
    h._pump(_Script(h._stop, script), h._stop)
    assert h._snapshot == mouse3d_module._Snapshot(buttons=(1,))


def test_a_puck_that_never_reported_publishes_nothing() -> None:
    h = _handler()
    assert h._pump(_Script(h._stop, [None, None, None]), h._stop) is True
    assert h._snapshot is None


def test_concurrent_detect_is_serialized() -> None:
    # While one detect holds the lock, a second concurrent detect no-ops instead
    # of opening the singleton HID device a second time.
    h = Mouse3DHandler(
        Mouse3DConfig(enabled=False),
        device_factory=lambda: FakeDevice([_state(buttons=[1])]),
    )
    h._detect_lock.acquire()  # simulate a detect already in progress
    try:
        assert h.detect_pressed_button(timeout=0.05) is None
    finally:
        h._detect_lock.release()


def test_each_worker_gets_a_fresh_stop_event() -> None:
    # stop() sets the current worker's event; a later start() creates a new one,
    # leaving the old set so a straggler worker can't resume on a shared event.
    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: FakeDevice())
    h.start()
    first_stop = h._stop
    h.stop()
    assert first_stop.is_set()
    h.start()
    try:
        assert h._stop is not first_stop
        assert first_stop.is_set()
        assert not h._stop.is_set()
    finally:
        h.stop()


# --------------------------------------------------------------------------- #
# InputManager wiring
# --------------------------------------------------------------------------- #


class _FakeKeyboardHandler:
    def __init__(self, app, *, event_bus=None) -> None:  # noqa: ANN001
        self.app = app

    @property
    def keys(self) -> set[str]:
        return set()

    def update(self, _dt: float):  # noqa: ANN201
        return None

    def is_connected(self) -> bool:
        return True


class _FakeGamepadHandler:
    def __init__(self, app, *, event_bus=None, virtual_faders=None, marker_resolver=None) -> None:  # noqa: ANN001
        self.app = app
        # No gamepads by default, so a connected 3D mouse is the *sole* controller
        # (single-controller mode -> follows the selected marker). Tests that want
        # a gamepad alongside set ``joysticks`` after construction.
        self.joysticks: dict = {}
        self.next_update = GamepadUpdate()

    def update(self, _dt: float) -> GamepadUpdate:
        return self.next_update

    def resync_edges(self) -> None:
        pass

    def get_controller_info(self) -> list[dict]:
        return [
            {"controller_index": idx, "name": "Pad", "connected": True, "effective_speed": 0.0, "backend": "joystick"}
            for idx in sorted(self.joysticks)
        ]

    def device_identities(self) -> dict[int, tuple[str | None, str, tuple[str, ...]]]:
        return dict.fromkeys(self.joysticks, (None, "Pad", ()))

    def last_input(self) -> dict[int, float]:
        return {}

    def identify(self, _instance_id: int) -> bool:
        return True

    def stop(self) -> None:
        pass


class _FakeMouse3DManager:
    """Manager-boundary mock: N connected pucks, each returning a scripted update.

    ``connected`` toggles device presence (``False`` -> no live pucks). By default
    one puck is present; ``devices`` may be replaced to model several. ``update``
    fans the scripted ``next_update`` across every connected puck, mirroring the
    real per-device dict.
    """

    def __init__(self, config, *, backend=None) -> None:  # noqa: ANN001
        self.config = config
        self.next_update = Mouse3DUpdate()
        self.update_calls = 0
        self.started = False
        self.stopped = False
        self.reloaded_with = None
        self.connected = True  # at least one puck present
        self.devices = [Mouse3DDeviceInfo(path="/dev/hidraw0", product_name="SpaceNavigator")]

    def start(self) -> None:
        self.started = True

    def stop(self, *, wait: bool = False) -> None:
        self.stopped = True

    def reload_config(self, config) -> None:  # noqa: ANN001
        self.reloaded_with = config

    def connected_ids(self) -> list[int]:
        return list(range(len(self.devices))) if self.connected else []

    def led_ids(self) -> set[int]:
        return set(self.connected_ids())

    def connected_devices(self) -> dict[int, Mouse3DDeviceInfo]:
        return dict(enumerate(self.devices)) if self.connected else {}

    def initial_scan_settled(self) -> bool:
        return True

    def last_input(self) -> dict[int, float]:
        return {}

    def identify(self, _instance_id: int) -> bool:
        return True

    def detect_pressed_button(self, timeout: float = 2.0) -> int | None:
        return None

    def update(self, _dt: float) -> dict[int, Mouse3DUpdate]:
        self.update_calls += 1
        return dict.fromkeys(self.connected_ids(), self.next_update)


class _DummyServer:
    def __init__(self) -> None:
        self.markers: dict[int, Marker] = {}

    def add_marker(self, marker_id: int) -> Marker:
        marker = Marker(marker_id, f"Marker {marker_id}")
        self.markers[marker_id] = marker
        return marker

    def get_marker(self, marker_id: int) -> Marker | None:
        return self.markers.get(marker_id)


class _DummyApp:
    def __init__(self) -> None:
        self._config = AppConfig()
        self._config.osc.enabled = False
        self._config.marker = MarkerConfig(move_speed=2.0, default_pos_x=5.0, default_pos_y=6.0, default_pos_z=7.0)
        self._controlled_ids = [10, 11]
        self._selected_id = 10
        self._server = _DummyServer()
        self._server.add_marker(10).set_pos(0.0, 0.0, 0.0)
        self._server.add_marker(11).set_pos(0.0, 0.0, 0.0)
        self._assist_manual: dict[int, Marker] = {}
        self.move_speed_calls: list[tuple[int, int | None]] = []
        self._runtime_services = SimpleNamespace(
            _virtual_faders=None,
            _operator_message_store=OperatorMessageStore(),
        )

    def _get_default_marker_position(self) -> tuple[float, float, float]:
        cfg = self._config.marker
        return (cfg.default_pos_x, cfg.default_pos_y, cfg.default_pos_z)

    def get_marker_move_speed(self, marker_id: int | None) -> float:
        return self._config.marker.move_speed

    def adjust_move_speed(self, direction: int, marker_id: int | None = None) -> None:
        self.move_speed_calls.append((direction, marker_id))


@pytest.fixture
def wired(monkeypatch):  # noqa: ANN001, ANN201
    monkeypatch.setattr(input_manager_module, "KeyboardHandler", _FakeKeyboardHandler)
    monkeypatch.setattr(input_manager_module, "GamepadHandler", _FakeGamepadHandler)
    monkeypatch.setattr(input_manager_module, "Mouse3DManager", _FakeMouse3DManager)
    app = _DummyApp()
    manager = InputManager(app)
    return manager, app


def test_inputmanager_starts_mouse3d(wired) -> None:  # noqa: ANN001
    manager, _ = wired
    assert manager.mouse3d_manager.started is True


def test_disabled_mouse3d_does_not_move_or_consume(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = False
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(1.0, 0.0, 0.0))
    manager.update(1.0)
    assert manager.mouse3d_manager.update_calls == 0
    assert app._server.get_marker(10).pos == pytest.approx((0.0, 0.0, 0.0))


def test_enabled_mouse3d_moves_selected_marker_scaled_by_speed(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(1.0, 0.0, 0.0))
    manager.update(1.0)  # dt=1, move_speed=2.0 -> +2.0 in x on the selected marker
    assert app._server.get_marker(10).pos == pytest.approx((2.0, 0.0, 0.0))
    assert app._server.get_marker(11).pos == pytest.approx((0.0, 0.0, 0.0))


@pytest.mark.parametrize(
    ("velocity", "expected"),
    [
        ((10.0, 0.0, 0.0), (3.0, 0.0, 0.0)),
        ((3.0, 4.0, 0.0), (1.8, 2.4, 0.0)),
        ((1.0, 0.0, -10.0), (2.0, 0.0, -3.0)),
    ],
)
def test_no_sensitivity_takes_a_marker_past_max_speed(wired, velocity, expected) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    app._config.marker.max_speed = 3.0
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=velocity)
    manager.update(1.0)
    assert app._server.get_marker(10).pos == pytest.approx(expected)


@pytest.mark.parametrize(
    ("push", "expected"),
    [(1.0, 2.0), (0.0, -2.0), (0.05, -1.9)],  # a puck off centre is no push
)
def test_a_3d_mouse_push_goes_before_the_keyboard(wired, monkeypatch, push, expected) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    monkeypatch.setattr(manager.keyboard_handler, "update", lambda _dt: (-2.0, 0.0, 0.0))
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(push, 0.0, 0.0))
    manager.update(1.0)
    assert app._server.get_marker(10).pos == pytest.approx((expected, 0.0, 0.0))
    # Let go, and the key moves it from the next frame on.
    manager.mouse3d_manager.next_update = Mouse3DUpdate()
    manager.update(1.0)
    assert app._server.get_marker(10).pos == pytest.approx((expected - 2.0, 0.0, 0.0))


def test_mouse3d_leaves_a_marker_the_touch_remote_holds(wired) -> None:  # noqa: ANN001
    from openfollow.input.touch_remote import TouchRemote

    manager, app = wired
    app._config.mouse3d.enabled = True
    app._touch_remote = TouchRemote()
    app._touch_remote.hold(app._touch_remote.open(), 10)
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(1.0, 0.0, 0.0), reset=True)
    manager.update(1.0)
    assert app._server.get_marker(10).pos == pytest.approx((0.0, 0.0, 0.0))


def test_mouse3d_speed_steps_still_reach_a_marker_the_touch_remote_holds(wired) -> None:  # noqa: ANN001
    from openfollow.input.touch_remote import TouchRemote

    manager, app = wired
    app._config.mouse3d.enabled = True
    app._touch_remote = TouchRemote()
    app._touch_remote.hold(app._touch_remote.open(), 10)
    manager.mouse3d_manager.next_update = Mouse3DUpdate(speed_steps=1)
    manager.update(0.02)
    assert app.move_speed_calls == [(1, 10)]


def test_enabled_mouse3d_reset_and_speed(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.mouse3d_manager.next_update = Mouse3DUpdate(reset=True, speed_steps=2)
    manager.update(0.016)
    assert app._server.get_marker(10).pos == pytest.approx((5.0, 6.0, 7.0))  # default pos
    assert app.move_speed_calls == [(1, 10), (1, 10)]


def test_mouse3d_buttons_fold_into_gamepad_result(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.mouse3d_manager.next_update = Mouse3DUpdate(next_marker=True, toggle_zones=True, toggle_help=True)
    result = manager.update(0.016)
    assert result.next_marker_pressed is True
    assert result.toggle_zones_pressed is True
    assert result.toggle_help_pressed is True


def test_get_controller_info_defaults_missing_gamepad_fields(wired) -> None:  # noqa: ANN001
    # ``slots`` and the gamepad info list are separate snapshots; a pad added to
    # ``joysticks`` between them appears in ``slots`` with no matching info dict.
    # The fallback must still carry every field the stats consumer reads
    # unconditionally, or the 4Hz stats tick KeyErrors.
    manager, _ = wired
    manager.gamepad_handler.joysticks = {0: object()}  # pad present in slots
    manager.update(0.016)
    manager.gamepad_handler.get_controller_info = lambda: []  # ...but info missing
    info = manager.get_controller_info()
    assert len(info) == 1
    item = info[0]
    assert item["name"] == "Pad"
    assert item["connected"] is True
    assert item["effective_speed"] == 0.0
    assert item["backend"] == ""
    # Consumable exactly as publish_runtime_stats does it (must not raise).
    float(item["effective_speed"])
    str(item["backend"])


def test_restart_mouse3d_enabled_reloads_and_starts(wired) -> None:  # noqa: ANN001
    manager, _ = wired
    new_cfg = Mouse3DConfig(enabled=True, sens_pan_x=3.0)
    manager.restart_mouse3d(new_cfg)
    assert manager.mouse3d_manager.reloaded_with is new_cfg
    assert manager.mouse3d_manager.started is True


def test_restart_mouse3d_disabled_stops(wired) -> None:  # noqa: ANN001
    manager, _ = wired
    manager.restart_mouse3d(Mouse3DConfig(enabled=False))
    assert manager.mouse3d_manager.stopped is True


# --------------------------------------------------------------------------- #
# Unified controller-id space (3D mouse counts like a gamepad)
# --------------------------------------------------------------------------- #


def test_mouse_and_gamepad_unified_ordering(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.gamepad_handler.joysticks = {0: object()}  # one gamepad beside the mouse
    manager.update(0.016)
    # Neither has a port key, so today's order holds: mice first.
    assert manager.controller_marker_id(0) == app._controlled_ids[0]  # mouse -> 10
    assert manager.controller_marker_id(1) == app._controlled_ids[1]  # gamepad -> 11
    info = manager.get_controller_info()
    assert info[0]["name"] == "SpaceNavigator"
    assert info[0]["kind"] == "mouse3d"
    assert info[0]["controller_index"] == 0
    assert info[0]["marker_id"] == app._controlled_ids[0]
    assert info[1]["controller_index"] == 1
    assert info[1]["marker_id"] == app._controlled_ids[1]


def test_mouse_routes_to_its_slot_not_selected_in_multi_mode(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    app._selected_id = 11  # selection differs from the mouse's slot 0 (marker 10)
    manager.gamepad_handler.joysticks = {0: object()}  # 2 controllers -> slot mode
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(1.0, 0.0, 0.0))
    manager.update(1.0)
    assert app._server.get_marker(10).pos == pytest.approx((2.0, 0.0, 0.0))  # mouse's slot 0
    assert app._server.get_marker(11).pos == pytest.approx((0.0, 0.0, 0.0))  # selected, untouched


def test_mouse3d_fader_signal_drives_marker_fader(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True  # sole controller -> selected marker (10)
    app._config.controller.marker_fader_max_speed_s = 2.0
    calls: list[tuple[int, float]] = []
    # The manager captures the fader bus once at construction (shared with the
    # gamepad handler); inject the spy on that reference.
    manager._virtual_faders = SimpleNamespace(
        set_marker_fader_from_velocity_delta=lambda mid, delta: calls.append((mid, delta)),
    )
    manager.mouse3d_manager.next_update = Mouse3DUpdate(fader_signal=1.0)
    manager.update(1.0)  # delta = signal(1.0) * dt(1.0) / max_speed_s(2.0) = 0.5
    assert calls == [(10, pytest.approx(0.5))]


def test_mouse3d_fader_no_op_without_bus(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    app._runtime_services._virtual_faders = None  # no fader bus wired
    manager.mouse3d_manager.next_update = Mouse3DUpdate(fader_signal=1.0)
    manager.update(1.0)  # no crash, nothing to drive


def test_mouse_cycling_suppressed_with_second_controller(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.gamepad_handler.joysticks = {0: object()}  # 2 controllers
    manager.mouse3d_manager.next_update = Mouse3DUpdate(next_marker=True, toggle_help=True)
    result = manager.update(0.016)
    assert result.next_marker_pressed is False  # cycling is a single-controller affordance
    assert result.toggle_help_pressed is True  # global toggles still fold


def test_disconnected_mouse_is_not_a_controller(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.mouse3d_manager.connected = False  # enabled but no device
    manager.gamepad_handler.joysticks = {0: object()}
    manager.update(0.016)
    # Only the gamepad counts -> it takes unified index 0 (c1).
    info = manager.get_controller_info()
    assert [c["name"] for c in info] == ["Pad"]
    assert manager.controller_marker_id(0) == app._controlled_ids[0]


def test_controller_marker_id_none_index(wired) -> None:  # noqa: ANN001
    manager, _ = wired
    assert manager._controller_marker_id(None) is None


def test_gamepad_unified_idx_absent_returns_none(wired) -> None:  # noqa: ANN001
    manager, _ = wired
    # No gamepad with pygame index 9 -> _gamepad_unified_idx returns None.
    assert manager._gamepad_marker_id(9) is None


def test_mouse3d_skips_when_marker_unregistered(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True  # sole controller -> follows selected
    app._selected_id = 999  # not registered in the server
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(1.0, 0.0, 0.0))
    manager.update(1.0)  # _get_marker(999) is None -> early return, no crash
    assert app._server.get_marker(10).pos == pytest.approx((0.0, 0.0, 0.0))


def test_mouse3d_prev_and_zones_fold_when_sole_controller(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True  # sole controller (no gamepad)
    manager.mouse3d_manager.next_update = Mouse3DUpdate(prev_marker=True, toggle_zones=True)
    result = manager.update(0.016)
    assert result.prev_marker_pressed is True
    assert result.toggle_zones_pressed is True


def test_mouse3d_no_movement_when_disconnected(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.mouse3d_manager.connected = False  # not a live controller
    manager.gamepad_handler.joysticks = {0: object()}
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(1.0, 0.0, 0.0))
    manager.update(1.0)  # _mouse3d_unified_idx is None -> no movement
    assert app._server.get_marker(10).pos == pytest.approx((0.0, 0.0, 0.0))


def test_marker_cycle_active_and_unified_idx_use_live_snapshot(wired) -> None:  # noqa: ANN001
    # The shared predicate + unified-index helpers default to a fresh
    # controller snapshot when called without one (the OSC seam / status paths).
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.mouse3d_manager.connected = True
    # Lone 3D mouse: one unified controller -> cycling active, mouse is slot 0.
    manager.gamepad_handler.joysticks = {}
    manager.update(0.016)
    assert manager.marker_cycle_active() is True
    assert manager._mouse3d_unified_idx(0) == 0
    # Add a gamepad: two controllers -> cycling suppressed, gamepad is slot 1.
    manager.gamepad_handler.joysticks = {0: object()}
    manager.update(0.016)
    assert manager.marker_cycle_active() is False
    assert manager._gamepad_unified_idx(0) == 1


# --------------------------------------------------------------------------- #
# Handler internals (dependency probe, axis coercion, device helpers, worker)
# --------------------------------------------------------------------------- #


def test_check_mouse3d_dependencies_present(monkeypatch) -> None:  # noqa: ANN001
    # Deterministic regardless of whether pyspacemouse is installed in the env.
    import openfollow.input.mouse3d as m3d_mod

    monkeypatch.setattr(m3d_mod.importlib.util, "find_spec", lambda _name: object())
    assert check_mouse3d_dependencies() == []


def test_check_mouse3d_dependencies_missing(monkeypatch) -> None:  # noqa: ANN001
    import openfollow.input.mouse3d as m3d_mod

    monkeypatch.setattr(m3d_mod.importlib.util, "find_spec", lambda _name: None)
    assert check_mouse3d_dependencies() == ["pyspacemouse"]


@pytest.mark.parametrize(
    "raw,expected",
    [
        (0.5, 0.5),
        (2.0, 1.0),
        (-2.0, -1.0),
        ("abc", 0.0),
        (float("inf"), 0.0),
        (float("nan"), 0.0),
        (None, 0.0),
        (10**400, 0.0),  # float() of a huge int raises OverflowError -> fallback
    ],
)
def test_finite_axis(raw, expected) -> None:  # noqa: ANN001
    from openfollow.input.mouse3d import _finite_axis

    assert _finite_axis(raw) == expected


def test_open_device_oserror_returns_none() -> None:
    def _boom():  # noqa: ANN202
        raise OSError("permission denied")

    assert _handler()._open_device(_boom) is None


def test_open_device_falsey_returns_none() -> None:
    assert _handler()._open_device(lambda: None) is None
    assert _handler()._open_device(lambda: False) is None


def test_open_device_returns_device() -> None:
    dev = object()
    assert _handler()._open_device(lambda: dev) is dev


def test_resolve_factory_returns_injected() -> None:
    def _factory():  # noqa: ANN202
        return None

    h = Mouse3DHandler(Mouse3DConfig(), device_factory=_factory)
    assert h._resolve_factory() is _factory


def test_resolve_factory_imports_pyspacemouse(monkeypatch) -> None:  # noqa: ANN001
    import sys
    import types

    fake = types.ModuleType("pyspacemouse")
    fake.open = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyspacemouse", fake)
    h = Mouse3DHandler(Mouse3DConfig())  # no injected factory -> lazy import
    assert h._resolve_factory() is fake.open


def test_safe_close_no_close_attr() -> None:
    from openfollow.input.mouse3d import _safe_close

    _safe_close(object())  # no close attr -> no-op


def test_safe_close_swallows_error() -> None:
    from openfollow.input.mouse3d import _safe_close

    class _Dev:
        def close(self) -> None:
            raise RuntimeError("close blew up")

    _safe_close(_Dev())  # best-effort; swallowed


def test_pump_publishes_snapshot_then_exits() -> None:
    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: None)

    class _Dev:
        def __init__(self) -> None:
            self.n = 0

        def read(self):  # noqa: ANN202
            self.n += 1
            if self.n == 1:
                self.last = _state(x=0.5, buttons=[1])
            else:
                h._stop.set()  # end the loop on the idle pass
            return self.last

    assert h._pump(_Dev(), h._stop) is True  # synchronous; delivered a reading
    assert h._snapshot is not None
    assert h._snapshot.x == 0.5


def test_pump_returns_on_read_oserror() -> None:
    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: None)

    class _Dev:
        def read(self):  # noqa: ANN202
            raise OSError("unplugged")

    assert h._pump(_Dev(), h._stop) is False  # returns without raising, no read
    assert h._snapshot is None


class _LibraryError(Exception):
    """A failure the HID library raises that is not an ``OSError``."""


def test_pump_returns_on_a_read_error_that_is_not_an_oserror() -> None:
    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: None)

    class _Dev:
        def read(self):  # noqa: ANN202
            raise _LibraryError("Failed to read from HID device: -1")

    assert h._pump(_Dev(), h._stop) is False  # returns instead of raising
    assert h._snapshot is None


def test_unplug_that_raises_a_non_oserror_still_reconnects() -> None:
    # The read thread must survive any read failure and pick the puck up again
    # when it comes back.
    class _OneReadThenUnplug:
        def __init__(self) -> None:
            self.n = 0

        def read(self) -> object:
            self.n += 1
            if self.n == 1:
                return _state(x=0.5)
            raise _LibraryError("Failed to read from HID device: -1")

        def close(self) -> None:
            pass

    class _Replugged:
        def read(self) -> object:
            return _state(x=0.25)

        def close(self) -> None:
            pass

    seq: list[object] = [_OneReadThenUnplug(), _Replugged()]
    h = Mouse3DHandler(_cfg(), device_factory=lambda: seq.pop(0) if seq else None)
    h.start()
    try:
        assert _wait_until(lambda: not seq and h._snapshot is not None and h._snapshot.x == 0.25)
        assert h._thread is not None and h._thread.is_alive()
        assert h.connected
    finally:
        h.stop()


def test_pump_exits_immediately_when_already_stopped() -> None:
    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: None)
    h._stop.set()  # already stopping -> the while condition is False on entry

    class _Dev:
        def read(self):  # noqa: ANN202
            raise AssertionError("read must not be called when already stopped")

    assert h._pump(_Dev(), h._stop) is False  # returns without reading
    assert h._snapshot is None


def test_run_reconnects_when_device_absent(monkeypatch) -> None:  # noqa: ANN001
    # Run the worker loop synchronously: open returns no device, so it backs off
    # and retries; stop after the second attempt exercises the reconnect branch.
    import openfollow.input.mouse3d as m3d_mod

    monkeypatch.setattr(m3d_mod, "_RECONNECT_MIN_S", 0.001)
    h = Mouse3DHandler(Mouse3DConfig(enabled=True))
    calls: list[int] = []

    def _factory():  # noqa: ANN202
        calls.append(1)
        if len(calls) >= 2:
            h._stop.set()  # end the loop after the 2nd open attempt
        return None  # no device present

    h._device_factory = _factory
    h._run(h._stop)
    assert len(calls) >= 2
    assert h.connected is False
    assert h.available is True


def test_run_opens_pumps_and_closes(monkeypatch) -> None:  # noqa: ANN001
    import openfollow.input.mouse3d as m3d_mod

    monkeypatch.setattr(m3d_mod, "_RECONNECT_MIN_S", 0.001)
    h = Mouse3DHandler(Mouse3DConfig(enabled=True))
    closed: list[int] = []

    class _Dev:
        def __init__(self) -> None:
            self.n = 0

        def read(self):  # noqa: ANN202
            self.n += 1
            if self.n == 1:
                self.last = _state(x=0.5)
            else:
                h._stop.set()  # end the pump (and the run loop) on the idle pass
            return self.last

        def close(self) -> None:
            closed.append(1)

    h._device_factory = lambda: _Dev()
    h._run(h._stop)
    assert closed == [1]  # the finally block closed the device
    assert h.available is True
    # The connection ended, so the published reading is dropped – a reconnect
    # must not replay the last deflection.
    assert h._snapshot is None


def test_run_backs_off_when_open_succeeds_but_read_fails(monkeypatch) -> None:  # noqa: ANN001
    # An open that succeeds but whose read fails immediately must back off like a
    # failed open (read_any=False), not tight-loop open->read-fail->reopen.
    import openfollow.input.mouse3d as m3d_mod

    monkeypatch.setattr(m3d_mod, "_RECONNECT_MIN_S", 0.001)
    h = Mouse3DHandler(Mouse3DConfig(enabled=True))
    opens: list[int] = []

    class _DeadDev:
        def read(self):  # noqa: ANN202
            raise OSError("read fails immediately")

        def close(self) -> None:
            pass

    def _factory():  # noqa: ANN202
        opens.append(1)
        if len(opens) >= 2:
            h._stop.set()  # end the loop after the 2nd open attempt
        return _DeadDev()

    h._device_factory = _factory
    h._run(h._stop)
    assert len(opens) >= 2  # it retried (backed off) rather than giving up
    assert h.connected is False


def test_detect_snapshot_poll_times_out() -> None:
    dev = FakeDevice([_state(buttons=[0, 0])])  # connects, but no press
    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: dev)
    h.start()
    try:
        assert _wait_until(lambda: h._snapshot is not None)
        assert h.detect_pressed_button(timeout=0.05) is None
    finally:
        h.stop()


def test_detect_device_none_returns_none() -> None:
    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: None)
    assert h.detect_pressed_button(timeout=0.05) is None


def test_detect_read_oserror_returns_none() -> None:
    class _Dev:
        def read(self):  # noqa: ANN202
            raise OSError("unplugged mid-detect")

        def close(self) -> None:
            pass

    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: _Dev())
    assert h.detect_pressed_button(timeout=0.5) is None


def test_detect_read_error_that_is_not_an_oserror_returns_none() -> None:
    class _Dev:
        def read(self):  # noqa: ANN202
            raise _LibraryError("Failed to read from HID device: -1")

        def close(self) -> None:
            pass

    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=lambda: _Dev())
    assert h.detect_pressed_button(timeout=0.5) is None


def test_detect_resolve_raises_returns_none(monkeypatch) -> None:  # noqa: ANN001
    h = Mouse3DHandler(Mouse3DConfig(enabled=True))

    def _boom():  # noqa: ANN202
        raise ImportError("no hidapi")

    monkeypatch.setattr(h, "_resolve_factory", _boom)
    assert h.detect_pressed_button(timeout=0.05) is None


# --------------------------------------------------------------------------- #
# Mouse3DManager: multiple pucks enumerated + read like gamepads
# --------------------------------------------------------------------------- #


class _FakeBackend:
    """Backend stub: ``enumerate`` returns a live (mutable) info list; ``open``
    resolves a per-path device factory and records the opened paths."""

    def __init__(self, infos, openers) -> None:  # noqa: ANN001
        self._infos = infos  # list[Mouse3DDeviceInfo]; tests mutate for hotplug
        self._openers = openers  # dict[path -> callable() -> device]
        self.opened: list[str] = []

    def enumerate(self):  # noqa: ANN201
        return list(self._infos)

    def open(self, path: str):  # noqa: ANN201
        self.opened.append(path)
        opener = self._openers.get(path)
        if opener is None:
            raise RuntimeError("no such device")
        return opener()


def _fast_manager(monkeypatch):  # noqa: ANN001, ANN201
    """Shrink the enumerate/reconnect cadences so manager tests settle quickly."""
    import openfollow.input.mouse3d as m3d_mod

    monkeypatch.setattr(m3d_mod, "_ENUMERATE_INTERVAL_S", 0.005)
    monkeypatch.setattr(m3d_mod, "_RECONNECT_MIN_S", 0.001)


def test_manager_enumerates_and_reads_two_pucks(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    infos = [
        Mouse3DDeviceInfo(path="/dev/hidraw2", product_name="SpaceNavigator"),
        Mouse3DDeviceInfo(path="/dev/hidraw3", product_name="SpaceExplorer"),
    ]
    backend = _FakeBackend(
        infos,
        {
            "/dev/hidraw2": lambda: FakeDevice([_state(x=1.0)]),  # persists x -> pan_x
            "/dev/hidraw3": lambda: FakeDevice([_state(y=1.0)]),  # persists y -> pan_y
        },
    )
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    mgr.start()
    try:
        assert _wait_until(lambda: mgr.connected_ids() == [0, 1])
        assert [d.product_name for d in mgr.connected_devices().values()] == ["SpaceNavigator", "SpaceExplorer"]
        # Wait until both handlers have published their first snapshot.
        assert _wait_until(lambda: all(u.velocity != (0.0, 0.0, 0.0) for u in mgr.update(1.0).values()))
        updates = mgr.update(1.0)
        assert set(updates) == {0, 1}
        assert updates[0].velocity[0] == pytest.approx(1.0)  # hidraw2 -> x axis
        assert updates[1].velocity[1] == pytest.approx(1.0)  # hidraw3 -> y axis
    finally:
        mgr.stop(wait=True)


def test_manager_dedups_by_path(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    # hidapi reports the same puck once per HID collection: three entries, one path.
    infos = [Mouse3DDeviceInfo(path="/dev/hidraw2", product_name="SpaceNavigator")] * 3
    backend = _FakeBackend(infos, {"/dev/hidraw2": lambda: FakeDevice([_state(x=0.5)])})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    mgr.start()
    try:
        assert _wait_until(lambda: mgr.connected_ids() == [0])  # collapsed to one puck
        assert backend.opened.count("/dev/hidraw2") == 1  # opened exactly once
    finally:
        mgr.stop(wait=True)


def test_manager_hotplug_add_then_remove(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    info2 = Mouse3DDeviceInfo(path="/dev/hidraw2", product_name="SpaceNavigator")
    info3 = Mouse3DDeviceInfo(path="/dev/hidraw3", product_name="SpaceExplorer")
    backend = _FakeBackend(
        [info2],
        {
            "/dev/hidraw2": lambda: FakeDevice([_state(x=0.5)]),
            "/dev/hidraw3": lambda: FakeDevice([_state(y=0.5)]),
        },
    )
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    mgr.start()
    try:
        assert _wait_until(lambda: mgr.connected_ids() == [0])
        backend._infos.append(info3)  # plug a second puck
        assert _wait_until(lambda: mgr.connected_ids() == [0, 1])
        backend._infos[:] = [info3]  # unplug the first
        assert _wait_until(lambda: [d.path for d in mgr.connected_devices().values()] == ["/dev/hidraw3"])
        # The puck that stayed keeps its id; nothing slides into the gap.
        assert mgr.connected_ids() == [1]
    finally:
        mgr.stop(wait=True)


def test_manager_open_runtimeerror_does_not_kill_reconnect(monkeypatch) -> None:  # noqa: ANN001
    # pyspacemouse 2.x raises RuntimeError when a device isn't ready; the handler
    # must treat it as retryable (not crash the reconnect loop).
    _fast_manager(monkeypatch)
    opens = {"n": 0}

    def _opener():  # noqa: ANN202
        opens["n"] += 1
        if opens["n"] < 3:
            raise RuntimeError("No connected or supported devices found.")
        return FakeDevice([_state(x=0.5)])

    backend = _FakeBackend([Mouse3DDeviceInfo(path="/dev/hidraw2")], {"/dev/hidraw2": _opener})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    mgr.start()
    try:
        assert _wait_until(lambda: mgr.connected_ids() == [0], timeout=3.0)
        assert opens["n"] >= 3  # retried past the RuntimeErrors
    finally:
        mgr.stop(wait=True)


def test_manager_disabled_does_not_start(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    backend = _FakeBackend([Mouse3DDeviceInfo(path="/dev/hidraw2")], {"/dev/hidraw2": lambda: FakeDevice()})
    mgr = Mouse3DManager(_cfg(enabled=False), backend=backend)
    mgr.start()  # no-op while disabled
    try:
        assert mgr.connected_ids() == []
        assert mgr.update(1.0) == {}
        assert backend.opened == []
    finally:
        mgr.stop(wait=True)


def test_reconcile_skips_start_when_stop_in_flight() -> None:
    # stop() sets _stop before taking the lock; a reconcile racing behind it must
    # not register or start handlers, or their workers would be orphaned (stop
    # already snapshotted the handler set and would never reap them).
    info = Mouse3DDeviceInfo(path="/dev/hidraw2", product_name="SpaceNavigator")
    backend = _FakeBackend([info], {"/dev/hidraw2": lambda: FakeDevice([_state(x=0.5)])})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    stop = threading.Event()
    stop.set()  # this generation's stop() is in flight
    mgr._reconcile(backend, [info], stop)
    assert mgr._handlers == {}  # nothing registered, so nothing to orphan


def test_two_pucks_route_to_fixed_slots(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.mouse3d_manager.devices = [
        Mouse3DDeviceInfo(path="/dev/hidraw2", product_name="SpaceNavigator"),
        Mouse3DDeviceInfo(path="/dev/hidraw3", product_name="SpaceExplorer"),
    ]
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(1.0, 0.0, 0.0))
    manager.update(1.0)
    # 2 pucks -> unified slots [mouse0, mouse1] -> controlled_ids[0]/[1] both move +2.
    assert app._server.get_marker(10).pos == pytest.approx((2.0, 0.0, 0.0))
    assert app._server.get_marker(11).pos == pytest.approx((2.0, 0.0, 0.0))


def test_a_failing_puck_leaves_the_other_pucks_moving(wired, caplog) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.mouse3d_manager.devices = [
        Mouse3DDeviceInfo(path="/dev/hidraw2", product_name="SpaceNavigator"),
        Mouse3DDeviceInfo(path="/dev/hidraw3", product_name="SpaceExplorer"),
    ]
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(1.0, 0.0, 0.0))
    orient = manager.control_frame.orient

    def first_puck_fails(key, vx, vy, pos):  # noqa: ANN001, ANN202
        if key[:2] == ("mouse3d", 0):
            raise RuntimeError("puck 0 boom")
        return orient(key, vx, vy, pos)

    manager.control_frame.orient = first_puck_fails
    with caplog.at_level("ERROR", logger="openfollow.input.input_manager"):
        for _ in range(3):
            manager.update(1.0)
    # The first puck's marker stays put; the second keeps moving every frame.
    assert app._server.get_marker(10).pos == pytest.approx((0.0, 0.0, 0.0))
    assert app._server.get_marker(11).pos == pytest.approx((6.0, 0.0, 0.0))
    # Repeating every frame, it is logged once, throttled.
    assert [r.getMessage() for r in caplog.records].count("3D Mouse update failed this tick.") == 1


def test_a_failing_puck_manager_still_leaves_the_frame_running(wired, caplog) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True

    def boom(_dt: float) -> dict:
        raise RuntimeError("manager boom")

    manager.mouse3d_manager.update = boom
    # The keyboard runs after the 3D Mouse in the frame.
    manager.keyboard_handler.update = lambda _dt: (1.0, 0.0, 0.0)
    with caplog.at_level("ERROR", logger="openfollow.input.input_manager"):
        for _ in range(3):
            manager.update(1.0)
    assert app._server.get_marker(10).pos == pytest.approx((3.0, 0.0, 0.0))
    assert [r.getMessage() for r in caplog.records].count("3D Mouse update failed this tick.") == 1


def test_two_pucks_controller_info_surfaces_each_device(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.mouse3d_manager.devices = [
        Mouse3DDeviceInfo(path="/dev/hidraw2", product_name="SpaceNavigator", serial="SN1"),
        Mouse3DDeviceInfo(path="/dev/hidraw3", product_name="SpaceExplorer", serial="SN2"),
    ]
    manager.update(0.016)
    info = manager.get_controller_info()
    assert [c["name"] for c in info] == ["SpaceNavigator", "SpaceExplorer"]
    assert [c["controller_index"] for c in info] == [0, 1]
    assert [c["marker_id"] for c in info] == [10, 11]
    assert [c["product_name"] for c in info] == ["SpaceNavigator", "SpaceExplorer"]
    assert [c["serial"] for c in info] == ["SN1", "SN2"]


def test_two_pucks_suppress_cycling(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    manager.mouse3d_manager.devices = [
        Mouse3DDeviceInfo(path="/dev/hidraw2"),
        Mouse3DDeviceInfo(path="/dev/hidraw3"),
    ]
    manager.mouse3d_manager.next_update = Mouse3DUpdate(next_marker=True, toggle_help=True)
    result = manager.update(0.016)
    assert result.next_marker_pressed is False  # 2 controllers -> cycling suppressed
    assert result.toggle_help_pressed is True  # global toggles still fold


def test_two_pucks_plus_gamepad_unified_order(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    app._controlled_ids = [10, 11, 12]
    app._server.add_marker(12).set_pos(0.0, 0.0, 0.0)
    manager.mouse3d_manager.devices = [
        Mouse3DDeviceInfo(path="/dev/hidraw2"),
        Mouse3DDeviceInfo(path="/dev/hidraw3"),
    ]
    manager.gamepad_handler.joysticks = {0: object()}
    manager.update(0.016)
    # No port keys, so today's order: mouse0=c1->10, mouse1=c2->11, gamepad0=c3->12.
    assert manager.controller_marker_id(0) == 10
    assert manager.controller_marker_id(1) == 11
    assert manager.controller_marker_id(2) == 12
    assert [c["backend"] for c in manager.get_controller_info()] == ["mouse3d", "mouse3d", "joystick"]


# --------------------------------------------------------------------------- #
# Mouse3DManager synchronous coverage (status / detect / reconcile / supervise
# / backend). The threaded start()-driven tests above exercise behaviour but
# coverage.py can't record lines run in background threads, so these drive the
# same methods synchronously.
# --------------------------------------------------------------------------- #


def _connected_handler(*, buttons=(), path="/dev/hidraw2") -> Mouse3DHandler:  # noqa: ANN001
    """A handler seeded as connected with a scripted snapshot (no worker thread)."""
    h = _handler(snapshot=_state(buttons=list(buttons)))
    h._connected = True
    return h


def _seed_manager(mgr: Mouse3DManager, handlers_by_path: dict) -> None:  # noqa: ANN001
    """Populate a manager's device list + handlers without running the supervisor."""
    mgr._infos = [Mouse3DDeviceInfo(path=p) for p in sorted(handlers_by_path)]
    mgr._handlers = dict(handlers_by_path)


def test_manager_status_accessors_report_connected_puck() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    _seed_manager(mgr, {"/dev/hidraw2": _connected_handler(path="/dev/hidraw2")})
    assert mgr.available is True
    assert mgr.connected is True
    assert mgr.connected_ids() == [0]
    assert [d.path for d in mgr.connected_devices().values()] == ["/dev/hidraw2"]


def test_manager_status_accessors_when_handler_not_open() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    _seed_manager(mgr, {"/dev/hidraw2": _handler()})  # handler present but not connected
    assert mgr.connected is False
    assert mgr.connected_ids() == []
    assert mgr.connected_devices() == {}


def test_manager_latest_button_scans_pucks_in_order() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    _seed_manager(
        mgr,
        {
            "/dev/hidraw2": _connected_handler(buttons=[0, 0], path="/dev/hidraw2"),
            "/dev/hidraw3": _connected_handler(buttons=[0, 1], path="/dev/hidraw3"),
        },
    )
    assert mgr.latest_button() == 1  # first press found scanning sorted-path order

    quiet = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    _seed_manager(quiet, {"/dev/hidraw2": _connected_handler(buttons=[0, 0])})
    assert quiet.latest_button() is None


def test_manager_detect_polls_connected_handler_snapshot() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    _seed_manager(mgr, {"/dev/hidraw2": _connected_handler(buttons=[0, 0, 1])})
    assert mgr.detect_pressed_button(timeout=0.5) == 2


def test_manager_detect_snapshot_times_out_to_none() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    _seed_manager(mgr, {"/dev/hidraw2": _connected_handler(buttons=[0, 0])})
    assert mgr.detect_pressed_button(timeout=0.02) is None


def test_manager_detect_returns_none_when_already_detecting() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    mgr._detect_lock.acquire()
    try:
        assert mgr.detect_pressed_button(timeout=0.5) is None  # lock held -> bail
    finally:
        mgr._detect_lock.release()


def test_manager_detect_polls_devices_when_no_open_handler() -> None:
    info = Mouse3DDeviceInfo(path="/dev/hidraw2")
    backend = _FakeBackend([info], {"/dev/hidraw2": lambda: FakeDevice([_state(buttons=[0, 1])])})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)  # no handlers seeded
    assert mgr.detect_pressed_button(timeout=0.5) == 1


def test_manager_detect_devices_reads_until_a_press() -> None:
    info = Mouse3DDeviceInfo(path="/dev/hidraw2")
    dev = FakeDevice([_state(buttons=[0, 0]), _state(buttons=[1])])  # no-press then press
    backend = _FakeBackend([info], {"/dev/hidraw2": lambda: dev})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    assert mgr.detect_pressed_button(timeout=0.5) == 0


def test_manager_detect_devices_none_when_open_fails() -> None:
    def _denied():  # noqa: ANN202
        raise OSError("permission denied")

    backend = _FakeBackend([Mouse3DDeviceInfo(path="/dev/hidraw2")], {"/dev/hidraw2": _denied})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    assert mgr.detect_pressed_button(timeout=0.05) is None


def test_manager_detect_devices_none_when_enumerate_raises() -> None:
    class _BadBackend:
        def enumerate(self):  # noqa: ANN202
            raise RuntimeError("boom")

        def open(self, path):  # noqa: ANN001, ANN202
            raise AssertionError("unreached")

    mgr = Mouse3DManager(_cfg(enabled=True), backend=_BadBackend())
    assert mgr.detect_pressed_button(timeout=0.05) is None


def test_reconcile_adds_then_removes_handlers_sync() -> None:
    info2 = Mouse3DDeviceInfo(path="/dev/hidraw2")
    info3 = Mouse3DDeviceInfo(path="/dev/hidraw3")
    backend = _FakeBackend(
        [],
        {
            "/dev/hidraw2": lambda: FakeDevice([_state(x=0.5)]),
            "/dev/hidraw3": lambda: FakeDevice([_state(y=0.5)]),
        },
    )
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    try:
        mgr._reconcile(backend, [info2, info3], threading.Event())
        assert sorted(mgr._handlers) == ["/dev/hidraw2", "/dev/hidraw3"]
        mgr._reconcile(backend, [info2], threading.Event())  # hidraw3 departs -> popped + stopped
        assert list(mgr._handlers) == ["/dev/hidraw2"]
    finally:
        mgr.stop(wait=True)


def test_supervise_reconciles_each_scan_until_stopped(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    info = Mouse3DDeviceInfo(path="/dev/hidraw2")
    stop = threading.Event()
    calls = {"n": 0}

    class _TwoScanBackend:
        def enumerate(self):  # noqa: ANN202
            calls["n"] += 1
            if calls["n"] == 2:
                stop.set()  # the second scan ends the loop and is not applied
            return [info]

        def open(self, path):  # noqa: ANN001, ANN202
            return FakeDevice([_state(x=0.5)])

    mgr = Mouse3DManager(_cfg(enabled=True), backend=_TwoScanBackend())
    try:
        mgr._supervise(stop)  # synchronous: scan + reconcile, scan, then break
        assert calls["n"] == 2
        assert "/dev/hidraw2" in mgr._handlers
    finally:
        mgr.stop(wait=True)


def test_resolve_backend_uses_injected_or_defaults_to_pyspacemouse() -> None:
    backend = _FakeBackend([], {})
    assert Mouse3DManager(_cfg(enabled=True), backend=backend)._resolve_backend() is backend
    assert isinstance(Mouse3DManager(_cfg(enabled=True))._resolve_backend(), _PySpaceMouseBackend)


def _fake_hid_device(vid, pid, path, name="Nav", serial="S", usage=(0x01, 0x08)):  # noqa: ANN001, ANN202
    """One ``hid.enumerate()`` entry: a top-level collection, declaring a Multi-axis Controller by default."""
    return {
        "vendor_id": vid,
        "product_id": pid,
        "path": path,
        "product_string": name,
        "serial_number": serial,
        "usage_page": usage[0],
        "usage": usage[1],
    }


def _install_fake_hid(monkeypatch, devices=None, *, fail=None):  # noqa: ANN001, ANN202
    """The binding pyspacemouse opens with, listing ``devices`` afresh on every call, or raising ``fail``."""

    def _enumerate():  # noqa: ANN202
        if fail is not None:
            raise fail
        return list(devices or [])

    fake = types.ModuleType("pyspacemouse._hid")
    fake.get_hid = lambda: SimpleNamespace(enumerate=_enumerate)
    monkeypatch.setitem(sys.modules, "pyspacemouse._hid", fake)


def test_pyspacemouse_backend_enumerate_filters_dedups_and_sorts(monkeypatch) -> None:  # noqa: ANN001
    _install_fake_hid(
        monkeypatch,
        [
            _fake_hid_device(0x256F, 0xC635, b"/dev/hidraw3", name="Explorer"),
            _fake_hid_device(0x256F, 0xC635, b"/dev/hidraw3"),  # dup path -> collapsed
            _fake_hid_device(0x046D, 0xC626, b"/dev/hidraw2", name="Nav"),  # legacy supported
            _fake_hid_device(0x1234, 0x0001, b"/dev/hidraw9"),  # unsupported vendor -> dropped
            _fake_hid_device(0x256F, 0xC635, None),  # no path -> skipped
        ],
    )
    infos = _PySpaceMouseBackend().enumerate()
    assert [i.path for i in infos] == ["/dev/hidraw2", "/dev/hidraw3"]  # sorted + deduped + filtered
    assert infos[0].product_name == "Nav"


def test_pyspacemouse_backend_enumerate_raises_when_the_binding_is_missing(monkeypatch) -> None:  # noqa: ANN001
    # "Cannot look" must never read as "nothing plugged in".
    monkeypatch.setitem(sys.modules, "pyspacemouse._hid", None)  # `from ... import` -> ImportError
    with pytest.raises(ImportError):
        _PySpaceMouseBackend().enumerate()


@pytest.mark.parametrize(
    "exc",
    [
        OSError("hid_enumerate failed"),
        # What pyspacemouse raises when another package's ``hid`` module shadows hidapi's.
        ImportError("The `hid` module at /x/hid.py is not from cython-hidapi."),
    ],
)
def test_pyspacemouse_backend_enumerate_raises_when_listing_fails(monkeypatch, exc) -> None:  # noqa: ANN001
    _install_fake_hid(monkeypatch, fail=exc)
    with pytest.raises(type(exc)):
        _PySpaceMouseBackend().enumerate()


def test_pyspacemouse_still_exposes_the_binding_getter_enumeration_imports() -> None:
    # Private upstream: a rename would leave every station unable to look for a puck.
    pytest.importorskip("pyspacemouse")
    from pyspacemouse._hid import get_hid

    assert callable(get_hid)


@pytest.mark.parametrize(
    "path",
    [b"/dev/hidraw2", b"DevSrvsID:4295012345"],
    ids=["linux-hidraw", "macos-service-id"],
)
def test_a_puck_is_opened_at_the_path_hidapi_listed(monkeypatch, path) -> None:  # noqa: ANN001
    opened = []
    monkeypatch.setitem(sys.modules, "pyspacemouse", _fake_pyspacemouse({}, opened))
    backend = _enumerate_with(monkeypatch, [_fake_hid_device(0x046D, 0xC626, path)])
    (info,) = backend.enumerate()
    assert backend.open(info.path) == f"DEVICE {path.decode()}"
    assert opened == [(path.decode(), {})]


def test_pyspacemouse_backend_open_delegates_to_open_by_path(monkeypatch) -> None:  # noqa: ANN001
    opened = {}

    def _open_by_path(path):  # noqa: ANN001, ANN202
        opened["path"] = path
        print("noisy success line")  # backend must swallow this on stdout
        return "DEVICE"

    fake_ps = types.ModuleType("pyspacemouse")
    fake_ps.open_by_path = _open_by_path
    monkeypatch.setitem(sys.modules, "pyspacemouse", fake_ps)
    backend = _enumerate_with(monkeypatch, [_fake_hid_device(0x046D, 0xC626, "/dev/hidraw2")])
    assert backend.open("/dev/hidraw2") == "DEVICE"
    assert opened["path"] == "/dev/hidraw2"


def test_mouse3d_unified_idx_returns_none_when_slot_absent(wired) -> None:  # noqa: ANN001
    manager, _app = wired
    # A local index with no matching mouse3d slot resolves to None (no marker).
    pad_slot = SlotEntry(kind="gamepad", key=None, name="Pad", state="connected", local_id=0)
    assert manager._mouse3d_unified_idx(0, (pad_slot,)) is None


def test_mouse3d_update_noops_when_slot_resolves_no_marker(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    app._controlled_ids = []  # the puck's slot resolves to no marker
    app._selected_id = None
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(1.0, 0.0, 0.0), reset=True)
    manager.update(1.0)  # _apply_mouse3d bails at the marker_id-None guard, no crash
    assert app._server.get_marker(10).pos == pytest.approx((0.0, 0.0, 0.0))


def test_manager_start_is_noop_when_supervisor_already_alive() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))

    class _Alive:
        def is_alive(self) -> bool:
            return True

    sentinel = _Alive()
    mgr._thread = sentinel  # type: ignore[assignment]
    mgr.start()  # idempotent: an already-running supervisor is left untouched
    assert mgr._thread is sentinel


def test_manager_start_marks_unavailable_when_deps_missing(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(mouse3d_module, "check_mouse3d_dependencies", lambda: ["pyspacemouse"])
    mgr = Mouse3DManager(_cfg(enabled=True))  # no injected backend -> real-deps path
    mgr.start()
    assert mgr.available is False  # deps missing -> flagged, no supervisor spawned
    assert mgr._thread is None


def test_manager_reload_config_swaps_into_live_handlers() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    handler = _connected_handler()
    _seed_manager(mgr, {"/dev/hidraw2": handler})
    new_cfg = _cfg(enabled=True, sens_pan_x=3.0)
    mgr.reload_config(new_cfg)
    assert mgr._cfg is new_cfg
    assert handler._cfg is new_cfg  # propagated to each live handler


def test_supervise_exits_immediately_when_already_stopped() -> None:
    stop = threading.Event()
    stop.set()
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    mgr._supervise(stop)  # while-condition false at entry -> no enumerate, no handlers
    assert mgr._handlers == {}


def test_supervise_survives_enumerate_error() -> None:
    stop = threading.Event()

    class _RaiseBackend:
        def enumerate(self):  # noqa: ANN202
            stop.set()  # break after this iteration
            raise RuntimeError("boom")

        def open(self, path):  # noqa: ANN001, ANN202
            raise AssertionError("unreached")

    mgr = Mouse3DManager(_cfg(enabled=True), backend=_RaiseBackend())
    mgr._supervise(stop)  # except -> infos=[]; reconcile([]) adds nothing
    assert mgr._handlers == {}


def test_manager_detect_devices_skips_falsy_open() -> None:
    backend = _FakeBackend([Mouse3DDeviceInfo(path="/dev/hidraw2")], {"/dev/hidraw2": lambda: None})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    assert mgr.detect_pressed_button(timeout=0.05) is None  # falsy device skipped -> no devices


def test_manager_detect_devices_survive_read_oserror_then_time_out() -> None:
    class _RaisingDevice:
        def read(self):  # noqa: ANN202
            raise OSError("disconnected")

        def close(self) -> None:
            pass

    backend = _FakeBackend([Mouse3DDeviceInfo(path="/dev/hidraw2")], {"/dev/hidraw2": lambda: _RaisingDevice()})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    assert mgr.detect_pressed_button(timeout=0.03) is None  # read OSError swallowed, then timeout


def test_manager_detect_devices_survive_a_read_error_that_is_not_an_oserror() -> None:
    class _UnpluggedDevice:
        def read(self):  # noqa: ANN202
            raise _LibraryError("Failed to read from HID device: -1")

        def close(self) -> None:
            pass

    backend = _FakeBackend([Mouse3DDeviceInfo(path="/dev/hidraw2")], {"/dev/hidraw2": lambda: _UnpluggedDevice()})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    assert mgr.detect_pressed_button(timeout=0.03) is None


def test_manager_detect_skips_a_puck_whose_open_fails_with_a_non_oserror() -> None:
    def _gone():  # noqa: ANN202
        raise _LibraryError("Failed to open device")

    backend = _FakeBackend(
        [Mouse3DDeviceInfo(path="/dev/hidraw2"), Mouse3DDeviceInfo(path="/dev/hidraw3")],
        {"/dev/hidraw2": _gone, "/dev/hidraw3": lambda: FakeDevice([_state(buttons=[0, 1])])},
    )
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    assert mgr.detect_pressed_button(timeout=0.5) == 1


def test_manager_detect_devices_time_out_when_no_press() -> None:
    # ``read`` keeps returning a no-press state until the deadline.
    backend = _FakeBackend(
        [Mouse3DDeviceInfo(path="/dev/hidraw2")],
        {"/dev/hidraw2": lambda: _AlwaysReads(_state(buttons=[0, 0]))},
    )
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    assert mgr.detect_pressed_button(timeout=0.03) is None


class _AlwaysReads:
    """Device whose ``read`` always returns the same scripted state."""

    def __init__(self, state: object) -> None:
        self._state = state

    def read(self) -> object:
        return self._state

    def close(self) -> None:
        pass


def test_manager_detect_devices_treat_a_puck_that_never_reported_as_unpressed() -> None:
    backend = _FakeBackend([Mouse3DDeviceInfo(path="/dev/hidraw2")], {"/dev/hidraw2": lambda: FakeDevice([])})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    assert mgr.detect_pressed_button(timeout=0.03) is None


def test_control_frame_turns_mouse3d_xy_not_z(wired) -> None:  # noqa: ANN001
    """The 3D mouse feeds relative velocity like the stick, so the control
    frame turns it too. Z is height and stays as-is."""
    manager, app = wired
    app._config.mouse3d.enabled = True
    app._config.marker.control_frame = "heading"
    app._config.marker.control_heading = 180.0
    app._config.marker.max_speed = 10.0
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(1.0, 2.0, 3.0))
    manager.update(1.0)  # dt=1, move_speed=2.0
    assert app._server.get_marker(10).pos == pytest.approx((-2.0, -4.0, 6.0))


def test_control_frame_leaves_mouse3d_reset_absolute(wired) -> None:  # noqa: ANN001
    """Reset is an absolute write to the default position, not a delta."""
    manager, app = wired
    app._config.mouse3d.enabled = True
    app._config.marker.control_frame = "heading"
    app._config.marker.control_heading = 180.0
    manager.mouse3d_manager.next_update = Mouse3DUpdate(reset=True)
    manager.update(0.016)
    assert app._server.get_marker(10).pos == pytest.approx((5.0, 6.0, 7.0))


# --------------------------------------------------------------------------- #
# Device profiles: what the backend can drive, built in or carried locally
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _FakeSpec:
    """Stands in for ``pyspacemouse.DeviceInfo``, a frozen dataclass."""

    name: str
    vendor_id: int
    product_id: int
    mappings: str = ""


def _fake_spec(vid, pid, name="Spec"):  # noqa: ANN001, ANN202
    return _FakeSpec(name=name, vendor_id=vid, product_id=pid, mappings=f"{name} axes")


# The built-in siblings of the locally profiled models, as pyspacemouse 2.1.0 names them.
_SIBLING_SPECS = {
    "SpaceNavigator": _fake_spec(0x046D, 0xC626, "SpaceNavigator"),
    "SpaceMouseWireless": _fake_spec(0x256F, 0xC62E, "SpaceMouseWireless"),
    "SpaceMouseProWireless": _fake_spec(0x256F, 0xC632, "SpaceMouseProWireless"),
    "SpaceMouseCompact": _fake_spec(0x256F, 0xC635, "SpaceMouseCompact"),
}


def _fake_pyspacemouse(specs, opened=None):  # noqa: ANN001, ANN202
    """A ``pyspacemouse`` holding ``specs``; ``open_by_path`` records each call's keyword arguments."""
    fake = types.ModuleType("pyspacemouse")
    fake.get_device_specs = lambda: specs

    def _open_by_path(path, **kwargs):  # noqa: ANN001, ANN003, ANN202
        if opened is not None:
            opened.append((path, kwargs))
        return f"DEVICE {path}"

    fake.open_by_path = _open_by_path
    return fake


def _use_real_profiles(monkeypatch, specs, opened=None):  # noqa: ANN001, ANN202
    """Resolve profiles through the real lookup against a fake installed table."""
    monkeypatch.setitem(sys.modules, "pyspacemouse", _fake_pyspacemouse(specs, opened))
    monkeypatch.setattr(mouse3d_module, "_device_profiles", _REAL_DEVICE_PROFILES)


def test_device_profiles_reads_the_built_in_table(monkeypatch) -> None:  # noqa: ANN001
    specs = {"Nav": _fake_spec(0x046D, 0xC626), "Explorer": _fake_spec(0x046D, 0xC627)}
    monkeypatch.setitem(sys.modules, "pyspacemouse", _fake_pyspacemouse(specs))
    # Only the SpaceNavigator's sibling is installed, so only its local model joins.
    profiles = _REAL_DEVICE_PROFILES()
    assert set(profiles) == {(0x046D, 0xC626), (0x046D, 0xC627), (0x046D, 0xC628)}
    assert profiles[(0x046D, 0xC626)] is None
    assert profiles[(0x046D, 0xC627)] is None


def test_device_profiles_none_when_package_missing(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setitem(sys.modules, "pyspacemouse", None)  # `from ... import` -> ImportError
    assert _REAL_DEVICE_PROFILES() is None


def test_device_profiles_none_when_table_unreadable(monkeypatch) -> None:  # noqa: ANN001
    fake = types.ModuleType("pyspacemouse")
    fake.get_device_specs = lambda: (_ for _ in ()).throw(RuntimeError("bad toml"))
    monkeypatch.setitem(sys.modules, "pyspacemouse", fake)
    assert _REAL_DEVICE_PROFILES() is None


def test_device_profiles_is_cached(monkeypatch) -> None:  # noqa: ANN001
    calls = []
    fake = types.ModuleType("pyspacemouse")

    def _specs():  # noqa: ANN202
        calls.append(1)
        return {"Nav": _fake_spec(0x046D, 0xC626)}

    fake.get_device_specs = _specs
    monkeypatch.setitem(sys.modules, "pyspacemouse", fake)
    assert _REAL_DEVICE_PROFILES() == _REAL_DEVICE_PROFILES()
    assert len(calls) == 1


@pytest.mark.parametrize(
    "vid,pid,name,sibling",
    [
        (0x046D, 0xC628, "SpaceNavigatorForNotebooks", "SpaceNavigator"),
        (0x256F, 0xC62F, "SpaceMouseWirelessReceiver", "SpaceMouseWireless"),
        (0x256F, 0xC631, "SpaceMouseProWirelessCabled", "SpaceMouseProWireless"),
        (0x256F, 0xC636, "SpaceMouseModule", "SpaceMouseCompact"),
    ],
)
def test_a_locally_profiled_model_opens_with_its_siblings_profile(monkeypatch, vid, pid, name, sibling) -> None:  # noqa: ANN001
    opened: list = []
    _use_real_profiles(monkeypatch, dict(_SIBLING_SPECS), opened)
    backend = _enumerate_with(monkeypatch, [_fake_hid_device(vid, pid, "/dev/hidraw4", name="Puck")])
    (info,) = backend.enumerate()
    assert info.profiled is True
    assert backend.open("/dev/hidraw4") == "DEVICE /dev/hidraw4"
    # The sibling's axes and buttons, under the model's own IDs and name.
    spec = _FakeSpec(name=name, vendor_id=vid, product_id=pid, mappings=f"{sibling} axes")
    assert opened == [("/dev/hidraw4", {"device_spec": spec})]


def test_a_built_in_model_opens_without_a_device_spec(monkeypatch) -> None:  # noqa: ANN001
    opened: list = []
    _use_real_profiles(monkeypatch, dict(_SIBLING_SPECS), opened)
    backend = _enumerate_with(
        monkeypatch,
        [
            _fake_hid_device(0x046D, 0xC626, "/dev/hidraw2"),
            _fake_hid_device(0x046D, 0xC628, "/dev/hidraw3"),
        ],
    )
    assert [i.profiled for i in backend.enumerate()] == [True, True]
    backend.open("/dev/hidraw2")
    assert opened == [("/dev/hidraw2", {})]


def test_a_built_in_profile_wins_over_a_local_one(monkeypatch) -> None:  # noqa: ANN001
    # Once pyspacemouse profiles a model itself, its own profile is the one used.
    opened: list = []
    specs = {**_SIBLING_SPECS, "SpaceMouseWirelessReceiver": _fake_spec(0x256F, 0xC62F, "SpaceMouseWirelessReceiver")}
    _use_real_profiles(monkeypatch, specs, opened)
    backend = _enumerate_with(monkeypatch, [_fake_hid_device(0x256F, 0xC62F, "/dev/hidraw4")])
    (info,) = backend.enumerate()
    assert info.profiled is True
    backend.open("/dev/hidraw4")
    assert opened == [("/dev/hidraw4", {})]


def test_open_reads_the_spec_from_the_device_at_the_node_now(monkeypatch) -> None:  # noqa: ANN001
    # A hidraw node handed to another model between two passes opens as that model.
    opened: list = []
    _use_real_profiles(monkeypatch, dict(_SIBLING_SPECS), opened)
    devices = [_fake_hid_device(0x256F, 0xC636, "/dev/hidraw4", name="Module")]
    backend = _enumerate_with(monkeypatch, devices)
    backend.enumerate()
    devices[:] = [
        _fake_hid_device(0x256F, 0xC636, "/dev/hidraw3", name="Module"),
        _fake_hid_device(0x256F, 0xC635, "/dev/hidraw4", name="Compact"),
    ]
    backend.open("/dev/hidraw4")
    devices[:] = []
    backend.open("/dev/hidraw4")
    assert opened == [("/dev/hidraw4", {}), ("/dev/hidraw4", {})]


def test_a_locally_profiled_node_reporting_no_usage_is_kept_and_opened(monkeypatch) -> None:  # noqa: ANN001
    opened: list = []
    _use_real_profiles(monkeypatch, dict(_SIBLING_SPECS), opened)
    backend = _enumerate_with(monkeypatch, [_fake_hid_device(0x256F, 0xC636, b"/dev/hidraw4", usage=(0, 0))])
    assert [(i.path, i.profiled) for i in backend.enumerate()] == [("/dev/hidraw4", True)]
    backend.open("/dev/hidraw4")
    ((path, kwargs),) = opened
    assert (path, kwargs["device_spec"].product_id) == ("/dev/hidraw4", 0xC636)


@dataclass(frozen=True)
class _NamelessSpec:
    """A built-in spec with no ``name`` field, so a local copy cannot be made of it."""

    vendor_id: int
    product_id: int


def test_a_spec_that_cannot_be_copied_leaves_only_its_local_model_unprofiled(monkeypatch) -> None:  # noqa: ANN001
    _use_real_profiles(monkeypatch, {"SpaceMouseCompact": _NamelessSpec(0x256F, 0xC635)})
    backend = _enumerate_with(
        monkeypatch,
        [
            _fake_hid_device(0x256F, 0xC635, "/dev/hidraw3", name="Compact"),
            _fake_hid_device(0x256F, 0xC636, "/dev/hidraw4", name="Module"),
        ],
    )
    assert [(i.path, i.profiled) for i in backend.enumerate()] == [("/dev/hidraw3", True), ("/dev/hidraw4", False)]


def test_a_local_model_without_its_sibling_has_no_profile(monkeypatch) -> None:  # noqa: ANN001
    specs = {k: v for k, v in _SIBLING_SPECS.items() if k != "SpaceMouseCompact"}
    _use_real_profiles(monkeypatch, specs)
    backend = _enumerate_with(monkeypatch, [_fake_hid_device(0x256F, 0xC636, "/dev/hidraw4", name="Module")])
    assert [(i.path, i.profiled) for i in backend.enumerate()] == [("/dev/hidraw4", False)]


# --------------------------------------------------------------------------- #
# A puck is what declares itself one: Multi-axis Controller under a 3Dconnexion ID
# --------------------------------------------------------------------------- #


def _enumerate_with(monkeypatch, devices):  # noqa: ANN001, ANN202
    _install_fake_hid(monkeypatch, devices)
    return _PySpaceMouseBackend()


_VENDOR_DEFINED = (0xFF00, 0x01)


@pytest.mark.parametrize(
    "usage,puck",
    [
        ((0x01, 0x08), True),
        ((0x01, 0x02), False),
        ((0x01, 0x06), False),
        ((0x01, 0x05), False),
        ((0x02, 0x08), False),
        (_VENDOR_DEFINED, False),
    ],
    ids=["multi-axis", "mouse", "keyboard", "game-pad", "multi-axis-on-another-page", "vendor-defined-only"],
)
def test_a_3dconnexion_node_is_a_puck_only_by_its_declared_usage(monkeypatch, usage, puck) -> None:  # noqa: ANN001
    backend = _enumerate_with(monkeypatch, [_fake_hid_device(0x256F, 0xC635, "/dev/hidraw4", usage=usage)])
    assert [i.path for i in backend.enumerate()] == (["/dev/hidraw4"] if puck else [])


@pytest.mark.parametrize(
    "vid,pid,puck",
    [
        (0x256F, 0xC635, True),
        (0x256F, 0xC650, True),
        (0x046D, 0xC626, True),
        (0x046D, 0xC600, True),
        (0x046D, 0xC6FF, True),
        (0x1234, 0xC626, False),
        (0x046D, 0xC5FF, False),
        (0x046D, 0xC700, False),
    ],
    ids=[
        "3dconnexion",
        "3dconnexion-unlisted-pid",
        "logitech-era",
        "logitech-range-low-end",
        "logitech-range-high-end",
        "another-vendor",
        "logitech-below-the-range",
        "logitech-above-the-range",
    ],
)
def test_a_declared_puck_counts_only_under_a_3dconnexion_id(monkeypatch, vid, pid, puck) -> None:  # noqa: ANN001
    backend = _enumerate_with(monkeypatch, [_fake_hid_device(vid, pid, "/dev/hidraw4")])
    assert [i.path for i in backend.enumerate()] == (["/dev/hidraw4"] if puck else [])


def test_any_entry_of_a_node_can_declare_the_puck(monkeypatch) -> None:  # noqa: ANN001
    # hidapi lists one entry per top-level collection; a puck's vendor-defined
    # collections can come first at the same node.
    backend = _enumerate_with(
        monkeypatch,
        [
            _fake_hid_device(0x046D, 0xC626, "/dev/hidraw2", name="Vendor", usage=_VENDOR_DEFINED),
            _fake_hid_device(0x046D, 0xC626, "/dev/hidraw2", name="Vendor", usage=(0xFF00, 0x3A)),
            _fake_hid_device(0x046D, 0xC626, "/dev/hidraw2", name="SpaceNavigator"),
        ],
    )
    assert [(i.path, i.product_name) for i in backend.enumerate()] == [("/dev/hidraw2", "SpaceNavigator")]


def test_the_universal_receivers_mouse_node_is_skipped_and_its_puck_kept(monkeypatch) -> None:  # noqa: ANN001
    backend = _enumerate_with(
        monkeypatch,
        [
            _fake_hid_device(0x256F, 0xC652, "/dev/hidraw5", name="Receiver", usage=(0x01, 0x02)),
            _fake_hid_device(0x256F, 0xC652, "/dev/hidraw6", name="Receiver", usage=_VENDOR_DEFINED),
            _fake_hid_device(0x256F, 0xC652, "/dev/hidraw6", name="Receiver"),
        ],
    )
    assert [i.path for i in backend.enumerate()] == ["/dev/hidraw6"]


@pytest.mark.parametrize(
    "vid,pid,puck",
    [
        (0x256F, 0xC635, True),
        (0x046D, 0xC626, True),
        (0x256F, 0xC650, False),
        (0x256F, 0x0001, False),
    ],
    ids=["profiled", "profiled-logitech-era", "unprofiled-3dconnexion", "unprofiled-3dconnexion-low-pid"],
)
def test_a_node_reporting_no_usage_is_a_puck_only_with_a_profile(monkeypatch, vid, pid, puck) -> None:  # noqa: ANN001
    # Older hidapi builds report usage 0/0 for every collection.
    entries = [
        _fake_hid_device(vid, pid, "/dev/hidraw4", usage=(0, 0)),
        _fake_hid_device(vid, pid, "/dev/hidraw4", usage=(0, 0)),
    ]
    backend = _enumerate_with(monkeypatch, entries)
    assert [(i.path, i.profiled) for i in backend.enumerate()] == ([("/dev/hidraw4", True)] if puck else [])


def test_a_node_with_any_declared_usage_never_falls_back_to_its_profile(monkeypatch) -> None:  # noqa: ANN001
    # A profiled ID whose node declares only a mouse is a mouse, even beside an unreported collection.
    entries = [
        _fake_hid_device(0x256F, 0xC635, "/dev/hidraw4", usage=(0, 0)),
        _fake_hid_device(0x256F, 0xC635, "/dev/hidraw4", usage=(0x01, 0x02)),
    ]
    assert _enumerate_with(monkeypatch, entries).enumerate() == []


def test_a_missing_profile_table_admits_only_declared_pucks(monkeypatch) -> None:  # noqa: ANN001
    # No table is no reason to claim every 3Dconnexion device: a CadMouse and an
    # unreported node stay out, a declared puck is kept and tried.
    monkeypatch.setattr(mouse3d_module, "_device_profiles", lambda: None)
    opened: list = []
    monkeypatch.setitem(sys.modules, "pyspacemouse", _fake_pyspacemouse({}, opened))
    backend = _enumerate_with(
        monkeypatch,
        [
            _fake_hid_device(0x256F, 0xC650, "/dev/hidraw3", name="CadMouse", usage=(0x01, 0x02)),
            _fake_hid_device(0x256F, 0xC635, "/dev/hidraw4", name="Unreported", usage=(0, 0)),
            _fake_hid_device(0x256F, 0xC62F, "/dev/hidraw5", name="Receiver"),
        ],
    )
    assert [(i.path, i.profiled) for i in backend.enumerate()] == [("/dev/hidraw5", True)]
    backend.open("/dev/hidraw5")
    assert opened == [("/dev/hidraw5", {})]


# --------------------------------------------------------------------------- #
# Skipping an undrivable puck says so
# --------------------------------------------------------------------------- #


def test_enumerate_names_an_unprofiled_puck_once(monkeypatch, caplog) -> None:  # noqa: ANN001
    backend = _enumerate_with(monkeypatch, [_fake_hid_device(0x046D, 0xC603, "/dev/hidraw4", name="Plus XT")])
    with caplog.at_level(logging.WARNING, logger="openfollow.input.mouse3d"):
        first = backend.enumerate()
        second = backend.enumerate()  # a second pass must not repeat the log line
    # Reported, flagged, never dropped: the status names it.
    assert [(i.path, i.product_name, i.profiled) for i in first] == [("/dev/hidraw4", "Plus XT", False)]
    assert second == first
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "046d:c603" in warnings[0].getMessage()
    assert "Plus XT" in warnings[0].getMessage()


@pytest.mark.parametrize(
    "dev",
    [
        _fake_hid_device(0x1234, 0x0001, "/dev/hidraw9", name="Keyboard", usage=(0x01, 0x06)),
        _fake_hid_device(0x256F, 0xC650, "/dev/hidraw9", name="CadMouse", usage=(0x01, 0x02)),
        _fake_hid_device(0x256F, 0xC650, "/dev/hidraw9", name="Unreported", usage=(0, 0)),
    ],
    ids=["another-vendor", "3dconnexion-mouse", "3dconnexion-unreported-usage"],
)
def test_enumerate_stays_quiet_about_devices_that_are_not_pucks(monkeypatch, caplog, dev) -> None:  # noqa: ANN001
    # Every HID device on the host comes past this filter; only a puck that
    # cannot be driven is worth a line.
    backend = _enumerate_with(monkeypatch, [dev])
    with caplog.at_level(logging.WARNING, logger="openfollow.input.mouse3d"):
        assert backend.enumerate() == []
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


def test_an_unprofiled_puck_is_reported_by_the_manager_and_never_opened(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    opened: list = []
    monkeypatch.setitem(sys.modules, "pyspacemouse", _fake_pyspacemouse({}, opened))
    backend = _enumerate_with(monkeypatch, [_fake_hid_device(0x046D, 0xC603, "/dev/hidraw4", name="Plus XT")])
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    mgr.start()
    try:
        assert _wait_until(lambda: _states(mgr) == {"/dev/hidraw4": ("no_profile", "")})
        assert opened == []
    finally:
        mgr.stop(wait=True)


# --------------------------------------------------------------------------- #
# A refused open must not take the read thread with it
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("exc", [ValueError("no profile"), TypeError("bad arg"), Exception("boom")])
def test_open_device_survives_an_unexpected_refusal(exc, caplog) -> None:  # noqa: ANN001
    def _boom():  # noqa: ANN202
        raise exc

    with caplog.at_level(logging.WARNING, logger="openfollow.input.mouse3d"):
        assert _handler()._open_device(_boom) is None
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_repeated_refusal_is_warned_once_then_kept_at_debug(caplog) -> None:  # noqa: ANN001
    # The reconnect loop reopens every backoff, so a refusal that can never
    # succeed must not put a warning in the journal every few seconds.
    def _boom():  # noqa: ANN202
        raise ValueError("not a supported SpaceMouse")

    h = _handler()
    with caplog.at_level(logging.DEBUG, logger="openfollow.input.mouse3d"):
        for _ in range(5):
            assert h._open_device(_boom) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    debugs = [r for r in caplog.records if r.levelno == logging.DEBUG and "open raised" in r.getMessage()]
    assert len(warnings) == 1
    assert len(debugs) == 4


def test_a_working_open_rearms_the_refusal_warning(caplog) -> None:  # noqa: ANN001
    # A device that opens and later breaks is a new fault, not the old one.
    def _boom():  # noqa: ANN202
        raise ValueError("gone")

    h = _handler()
    with caplog.at_level(logging.WARNING, logger="openfollow.input.mouse3d"):
        h._open_device(_boom)
        h._open_device(lambda: object())  # a real device clears the latch
        h._open_device(_boom)
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


def test_worker_survives_an_unexpected_open_refusal() -> None:
    # The backend refuses a device it holds no profile for with ValueError. That
    # is not a reason to stop reading the device for the rest of the session.
    calls = []

    def _refuse():  # noqa: ANN202
        calls.append(1)
        raise ValueError("not a supported SpaceMouse")

    h = Mouse3DHandler(Mouse3DConfig(enabled=True), device_factory=_refuse)
    h.start()
    deadline = time.monotonic() + 2.0
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        assert calls, "worker never attempted an open"
        assert h._thread is not None and h._thread.is_alive()
        assert h.connected is False
    finally:
        h.stop(wait=True)


# --------------------------------------------------------------------------- #
# Stable ids, where each puck is plugged in, first-scan settling, Identify
# --------------------------------------------------------------------------- #


class _Clock:
    def __init__(self) -> None:
        self.now = 10.0

    def __call__(self) -> float:
        return self.now


class _LedDevice(FakeDevice):
    """A puck whose profile names an LED; records every LED write."""

    def __init__(self, states: list[object] | None = None, *, led: bool = True) -> None:
        super().__init__(states)
        self.info = SimpleNamespace(led_id=(4, 1) if led else None)
        self.leds: list[bool] = []

    def set_led(self, state: bool) -> None:
        self.leds.append(state)


def test_enumerate_records_the_ids_and_socket_of_each_puck(monkeypatch) -> None:  # noqa: ANN001
    _install_fake_hid(monkeypatch, [_fake_hid_device(0x256F, 0xC635, b"/dev/hidraw2", name="Nav")])
    monkeypatch.setattr(mouse3d_module, "resolve_key", lambda path: {"/dev/hidraw2": "usb:h:1"}.get(path))
    (info,) = _PySpaceMouseBackend().enumerate()
    assert (info.vendor_id, info.product_id, info.port_key) == (0x256F, 0xC635, "usb:h:1")


def test_a_manager_that_never_started_has_nothing_to_wait_for() -> None:
    assert Mouse3DManager(_cfg(enabled=False), backend=_FakeBackend([], {})).initial_scan_settled() is True


def test_the_first_scan_settles_once_every_puck_has_tried_to_open(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    release = threading.Event()

    def _slow_open():  # noqa: ANN202
        release.wait(2.0)
        return FakeDevice()

    backend = _FakeBackend([Mouse3DDeviceInfo(path="/dev/hidraw2")], {"/dev/hidraw2": _slow_open})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    mgr.start()
    try:
        assert _wait_until(lambda: backend.opened == ["/dev/hidraw2"])
        assert mgr.initial_scan_settled() is False
        release.set()
        assert _wait_until(mgr.initial_scan_settled)
    finally:
        release.set()
        mgr.stop(wait=True)
    assert mgr.initial_scan_settled() is True


def test_a_first_scan_that_finds_no_puck_settles(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    mgr.start()
    try:
        assert _wait_until(mgr.initial_scan_settled)
    finally:
        mgr.stop(wait=True)


class _ScriptedBackend:
    """Backend whose Nth ``enumerate`` waits on its gate, then returns its list."""

    def __init__(self, script, openers) -> None:  # noqa: ANN001
        self._script = script  # list[(gate Event | None, list[Mouse3DDeviceInfo])]
        self._openers = openers
        self._calls = 0
        self._lock = threading.Lock()
        self.entered = [threading.Event() for _ in script]

    def enumerate(self):  # noqa: ANN201
        with self._lock:
            call = min(self._calls, len(self._script) - 1)
            self._calls += 1
        gate, infos = self._script[call]
        self.entered[call].set()
        if gate is not None:
            gate.wait(2.0)
        return list(infos)

    def open(self, path: str):  # noqa: ANN201
        return self._openers[path]()


_PUCK_A = Mouse3DDeviceInfo(path="/dev/hidraw2")
_PUCK_B = Mouse3DDeviceInfo(path="/dev/hidraw3")
_OPENERS = {"/dev/hidraw2": lambda: FakeDevice(), "/dev/hidraw3": lambda: FakeDevice()}


def _restart_while_scanning(mgr: Mouse3DManager, backend: _ScriptedBackend) -> threading.Thread:
    """Stop and start the manager while its supervisor is inside ``enumerate``."""
    mgr.start()
    assert backend.entered[0].wait(2.0)
    old = mgr._thread
    assert old is not None
    mgr.stop()
    mgr.start()
    return old


def test_a_scan_from_before_a_restart_does_not_drop_a_puck_found_after_it() -> None:
    stale_gate = threading.Event()
    backend = _ScriptedBackend([(stale_gate, [_PUCK_A]), (None, [_PUCK_A, _PUCK_B])], _OPENERS)
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    try:
        old = _restart_while_scanning(mgr, backend)
        assert _wait_until(lambda: "/dev/hidraw3" in mgr._handlers)
        puck_b = mgr._handlers["/dev/hidraw3"]
        stale_gate.set()
        old.join(2.0)
        assert mgr._handlers.get("/dev/hidraw3") is puck_b
        assert [info.path for info in mgr._infos] == ["/dev/hidraw2", "/dev/hidraw3"]
    finally:
        stale_gate.set()
        mgr.stop(wait=True)


def test_a_scan_from_before_a_restart_does_not_settle_the_new_first_scan() -> None:
    stale_gate, fresh_gate = threading.Event(), threading.Event()
    backend = _ScriptedBackend([(stale_gate, [_PUCK_A]), (fresh_gate, [_PUCK_A, _PUCK_B])], _OPENERS)
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    try:
        old = _restart_while_scanning(mgr, backend)
        assert backend.entered[1].wait(2.0)
        stale_gate.set()
        old.join(2.0)
        assert mgr._handlers == {}
        assert mgr.initial_scan_settled() is False
        fresh_gate.set()
        assert _wait_until(mgr.initial_scan_settled)
        assert sorted(mgr._handlers) == ["/dev/hidraw2", "/dev/hidraw3"]
    finally:
        stale_gate.set()
        fresh_gate.set()
        mgr.stop(wait=True)


def test_a_missing_backend_still_counts_as_a_first_attempt() -> None:
    handler = Mouse3DHandler(_cfg(), device_factory=None)
    handler._resolve_factory = lambda: (_ for _ in ()).throw(ImportError("no pyspacemouse"))  # type: ignore[method-assign]
    handler._run(threading.Event())
    assert handler.first_attempt_done is True


def test_a_puck_records_when_it_was_last_used() -> None:
    clock = _Clock()
    handler = Mouse3DHandler(_cfg(), device_factory=lambda: None, clock=clock)
    handler._snapshot = _state()
    handler.update(0.016)
    assert handler.last_input_at is None
    handler._snapshot = _state(x=0.5)
    handler.update(0.016)
    assert handler.last_input_at == 10.0
    clock.now = 11.0
    handler._snapshot = _state(buttons=[0, 1])
    handler.update(0.016)
    assert handler.last_input_at == 11.0


def test_the_manager_reports_last_use_by_instance_id() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    used = _connected_handler(path="/dev/hidraw2")
    used.instance_id = 4
    used._last_input_at = 3.0
    idle = _connected_handler(path="/dev/hidraw3")
    idle.instance_id = 5
    _seed_manager(mgr, {"/dev/hidraw2": used, "/dev/hidraw3": idle})
    assert mgr.last_input() == {4: 3.0}


def test_the_manager_names_the_open_pucks_identify_can_blink() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    lit = _connected_handler(path="/dev/hidraw2")
    lit.instance_id, lit._has_led = 4, True
    dark = _connected_handler(path="/dev/hidraw3")
    dark.instance_id, dark._has_led = 5, False
    gone = _connected_handler(path="/dev/hidraw4")
    gone.instance_id, gone._has_led, gone._connected = 6, True, False
    _seed_manager(mgr, {"/dev/hidraw2": lit, "/dev/hidraw3": dark, "/dev/hidraw4": gone})
    assert mgr.led_ids() == {4}


@pytest.mark.parametrize(
    ("connected", "has_led", "accepted"), [(True, True, True), (True, False, False), (False, True, False)]
)
def test_identify_needs_an_open_puck_with_an_led(connected: bool, has_led: bool, accepted: bool) -> None:
    handler = _handler()
    handler._connected = connected
    handler._has_led = has_led
    assert handler.request_identify() is accepted


def test_identify_blinks_on_schedule_and_ends_lit() -> None:
    """The LED is lit while the puck is in use, so the blink starts dark and ends lit."""
    clock = _Clock()
    handler = Mouse3DHandler(_cfg(), device_factory=lambda: None, clock=clock)
    handler._connected = handler._has_led = True
    device = _LedDevice()
    assert handler.request_identify()
    handler._drive_identify(device)
    assert device.leds == [False]
    clock.now += 0.24
    handler._drive_identify(device)
    assert device.leds == [False]
    clock.now += 0.01
    handler._drive_identify(device)
    assert device.leds == [False, True]
    clock.now += 5.0
    handler._drive_identify(device)
    assert device.leds == [False, True, False, True, False, True]


def test_a_failed_led_write_abandons_the_blink() -> None:
    handler = _handler()
    handler._connected = handler._has_led = True

    class _Broken(_LedDevice):
        def set_led(self, state: bool) -> None:
            super().set_led(state)
            raise OSError("write failed")

    device = _Broken()
    handler.request_identify()
    handler._drive_identify(device)
    handler._drive_identify(device)
    assert device.leds == [False]
    assert handler._blink_due == []


def test_identify_runs_on_the_read_thread(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    device = _LedDevice()
    backend = _FakeBackend([Mouse3DDeviceInfo(path="/dev/hidraw2")], {"/dev/hidraw2": lambda: device})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    mgr.start()
    try:
        assert _wait_until(lambda: mgr.connected_ids() == [0])
        assert mgr.identify(0) is True
        blink = list(mouse3d_module._IDENTIFY_BLINKS)
        assert _wait_until(lambda: device.leds == [True, *blink], timeout=3.0)
        assert mgr.identify(99) is False
    finally:
        mgr.stop(wait=True)


def test_a_puck_without_led_support_is_not_blinked(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    device = _LedDevice(led=False)
    backend = _FakeBackend([Mouse3DDeviceInfo(path="/dev/hidraw2")], {"/dev/hidraw2": lambda: device})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    mgr.start()
    try:
        assert _wait_until(lambda: mgr.connected_ids() == [0])
        assert mgr.identify(0) is False
    finally:
        mgr.stop(wait=True)
    assert device.leds == []


# --------------------------------------------------------------------------- #
# The puck's light says OpenFollow can use it
# --------------------------------------------------------------------------- #


def _run_handler(monkeypatch, factory) -> Mouse3DHandler:  # noqa: ANN001
    monkeypatch.setattr(mouse3d_module, "_RECONNECT_MIN_S", 0.001)
    handler = Mouse3DHandler(_cfg(enabled=True), device_factory=factory)
    handler.start()
    return handler


def test_the_light_is_on_while_the_puck_is_open_and_off_when_openfollow_lets_go(monkeypatch) -> None:  # noqa: ANN001
    device = _LedDevice()
    handler = _run_handler(monkeypatch, lambda: device)
    assert _wait_until(lambda: handler.connected)
    assert device.leds == [True]
    handler.stop(wait=True)
    assert device.leds == [True, False]


def test_a_puck_that_vanished_is_not_written_to(monkeypatch) -> None:  # noqa: ANN001
    class _Unplugged(_LedDevice):
        def read(self) -> object | None:
            raise OSError("device gone")

    device = _Unplugged()
    opens = iter([device])
    handler = _run_handler(monkeypatch, lambda: next(opens, None))
    try:
        assert _wait_until(lambda: device.closed)
        assert device.leds == [True]
    finally:
        handler.stop(wait=True)
    assert device.leds == [True]


def test_a_puck_without_an_led_is_never_written_to(monkeypatch) -> None:  # noqa: ANN001
    device = _LedDevice(led=False)
    handler = _run_handler(monkeypatch, lambda: device)
    assert _wait_until(lambda: handler.connected)
    handler.stop(wait=True)
    assert device.leds == []


def test_a_light_that_fails_does_not_stop_the_puck(monkeypatch) -> None:  # noqa: ANN001
    class _NoLight(_LedDevice):
        def set_led(self, state: bool) -> None:
            super().set_led(state)
            raise OSError("write failed")

    device = _NoLight([_state(x=0.5)])
    handler = _run_handler(monkeypatch, lambda: device)
    try:
        assert _wait_until(lambda: handler.connected)
        assert _wait_until(lambda: handler.update(0.016).velocity[0] != 0.0)
    finally:
        handler.stop(wait=True)


def test_a_reconnected_puck_starts_unused(monkeypatch) -> None:  # noqa: ANN001
    class _Pullable(_LedDevice):
        gone = False

        def read(self) -> object | None:
            if self.gone:
                raise OSError("device gone")
            return super().read()

    device = _Pullable([_state(x=0.5)])
    opens = iter([device])
    handler = _run_handler(monkeypatch, lambda: next(opens, None))
    try:
        assert _wait_until(lambda: handler.connected and handler._snapshot is not None)
        handler.update(0.016)
        assert handler.last_input_at is not None
        device.gone = True
        assert _wait_until(lambda: not handler.connected)
        assert handler.last_input_at is None
    finally:
        handler.stop(wait=True)


# --------------------------------------------------------------------------- #
# Status: what the supervisor observed, for the web section and the bundle
# --------------------------------------------------------------------------- #


def _states(mgr: Mouse3DManager) -> dict[str, tuple[str, str]]:
    return {d.path: (d.state.value, d.error) for d in mgr.status().devices}


def test_status_reports_every_attached_puck_and_why_it_is_not_in_use(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)

    def _refused():  # noqa: ANN202
        raise PermissionError("/dev/hidraw3 is not readable and writable by this process")

    def _failed():  # noqa: ANN202
        raise RuntimeError("Failed to open device")

    infos = [
        Mouse3DDeviceInfo(path="/dev/hidraw2", product_name="SpaceNavigator", vendor_id=0x046D, product_id=0xC626),
        Mouse3DDeviceInfo(path="/dev/hidraw3", product_name="Compact"),
        Mouse3DDeviceInfo(path="/dev/hidraw4", product_name="Pro"),
        Mouse3DDeviceInfo(path="/dev/hidraw5", product_name="Receiver", profiled=False),
    ]
    backend = _FakeBackend(
        infos,
        {"/dev/hidraw2": lambda: FakeDevice(), "/dev/hidraw3": _refused, "/dev/hidraw4": _failed},
    )
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    mgr.start()
    try:
        expected = {
            "/dev/hidraw2": ("open", ""),
            "/dev/hidraw3": ("not_permitted", "/dev/hidraw3 is not readable and writable by this process"),
            "/dev/hidraw4": ("open_failed", "Failed to open device"),
            "/dev/hidraw5": ("no_profile", ""),
        }
        assert _wait_until(lambda: _states(mgr) == expected)
        status = mgr.status()
        assert (status.enabled, status.supported, status.scanned) == (True, True, True)
        assert status.backend.value == "ok"
        assert status.devices[0].product_name == "SpaceNavigator"
        assert (status.devices[0].vendor_id, status.devices[0].product_id) == (0x046D, 0xC626)
        # An unprofiled puck is reported, never opened, and holds no slot.
        assert "/dev/hidraw5" not in backend.opened
        assert [d.path for d in mgr.connected_devices().values()] == ["/dev/hidraw2"]
    finally:
        mgr.stop(wait=True)


@pytest.mark.parametrize(
    ("opener_result", "state"),
    [
        (PermissionError("denied"), "not_permitted"),
        (RuntimeError("Failed to open device"), "open_failed"),
        (FileNotFoundError("gone"), "open_failed"),
        (ValueError("not a supported SpaceMouse"), "open_failed"),
        (None, "open_failed"),
    ],
    ids=["permission", "hidapi-refusal", "other-oserror", "unexpected", "no-device"],
)
def test_an_open_failure_is_classified(monkeypatch, opener_result, state) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)

    def _open():  # noqa: ANN202
        if isinstance(opener_result, BaseException):
            raise opener_result
        return opener_result

    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([_PUCK_A], {"/dev/hidraw2": _open}))
    mgr.start()
    try:
        assert _wait_until(lambda: _states(mgr).get("/dev/hidraw2", ("",))[0] == state)
        assert _states(mgr)["/dev/hidraw2"][1]  # the raw wording travels with it
    finally:
        mgr.stop(wait=True)


def test_an_open_error_clears_once_the_puck_opens(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    refuse = threading.Event()
    refuse.set()

    def _open():  # noqa: ANN202
        if refuse.is_set():
            raise PermissionError("denied")
        return FakeDevice()

    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([_PUCK_A], {"/dev/hidraw2": _open}))
    mgr.start()
    try:
        assert _wait_until(lambda: _states(mgr).get("/dev/hidraw2") == ("not_permitted", "denied"))
        refuse.clear()
        assert _wait_until(lambda: _states(mgr).get("/dev/hidraw2") == ("open", ""), timeout=5.0)
    finally:
        mgr.stop(wait=True)


def test_a_dropped_puck_does_not_revive_an_old_open_error(monkeypatch) -> None:  # noqa: ANN001
    """A puck that opened after a refusal and then dropped is reconnecting, not refused."""
    _fast_manager(monkeypatch)

    class _Dropping(FakeDevice):
        gone = False

        def read(self) -> object | None:
            if self.gone:
                raise OSError("device gone")
            return super().read()

    device = _Dropping()
    attempts: list[int] = []
    reopen = threading.Event()

    def _open():  # noqa: ANN202
        attempts.append(1)
        if len(attempts) == 1:
            raise PermissionError("denied")
        if len(attempts) == 2:
            return device
        reopen.wait(2.0)
        return None

    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([_PUCK_A], {"/dev/hidraw2": _open}))
    mgr.start()
    try:
        assert _wait_until(lambda: _states(mgr).get("/dev/hidraw2") == ("open", ""))
        device.gone = True
        assert _wait_until(lambda: len(attempts) >= 3)
        assert _states(mgr)["/dev/hidraw2"] == ("opening", "")
    finally:
        reopen.set()
        mgr.stop(wait=True)


def test_a_puck_being_opened_reports_no_fault() -> None:
    gate = threading.Event()

    def _open():  # noqa: ANN202
        gate.wait(2.0)
        return FakeDevice()

    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([_PUCK_A], {"/dev/hidraw2": _open}))
    mgr.start()
    try:
        assert _wait_until(lambda: "/dev/hidraw2" in _states(mgr))
        assert _states(mgr)["/dev/hidraw2"] == ("opening", "")
        assert mgr.status().scanned is False  # its first attempt is still running
    finally:
        gate.set()
        mgr.stop(wait=True)


class _FailingBackend(_FakeBackend):
    """Enumeration raises while ``fail`` is set, as a HID binding that won't load does."""

    def __init__(self, infos, openers) -> None:  # noqa: ANN001
        super().__init__(infos, openers)
        self.fail = threading.Event()
        self.fail.set()

    def enumerate(self):  # noqa: ANN201
        if self.fail.is_set():
            raise ImportError("pyspacemouse requires the `hidapi` package")
        return super().enumerate()


def test_a_backend_that_cannot_enumerate_is_reported_then_recovers(monkeypatch, caplog) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    backend = _FailingBackend([_PUCK_A], {"/dev/hidraw2": lambda: FakeDevice()})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    with caplog.at_level(logging.INFO, logger="openfollow.input.mouse3d"):
        mgr.start()
        try:
            assert _wait_until(lambda: mgr.status().backend.value == "could_not_start")
            status = mgr.status()
            assert "hidapi" in status.backend_error
            assert status.devices == ()
            time.sleep(0.05)  # several more failing passes
            backend.fail.clear()
            assert _wait_until(lambda: _states(mgr).get("/dev/hidraw2") == ("open", ""))
            assert mgr.status().backend.value == "ok"
            assert mgr.status().backend_error == ""
        finally:
            mgr.stop(wait=True)
    records = [r for r in caplog.records if r.name == "openfollow.input.mouse3d"]
    warnings = [r for r in records if r.levelno == logging.WARNING and "could not start" in r.getMessage()]
    assert len(warnings) == 1  # one line per episode, not one per pass
    assert any(r.levelno == logging.INFO and "started after an earlier failure" in r.getMessage() for r in records)


def test_a_restart_forgets_the_last_backend_error(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    backend = _FailingBackend([], {})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    mgr.start()
    try:
        assert _wait_until(lambda: mgr.status().backend.value == "could_not_start")
    finally:
        mgr.stop(wait=True)
    backend.fail.clear()
    gate = threading.Event()
    backend.enumerate = lambda: (gate.wait(2.0), [])[1]  # type: ignore[method-assign]
    mgr.start()
    try:
        # Before the new supervisor's first pass has finished.
        assert mgr.status().backend.value == "ok"
    finally:
        gate.set()
        mgr.stop(wait=True)


def test_missing_pyspacemouse_is_reported_as_not_installed(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(mouse3d_module, "check_mouse3d_dependencies", lambda: ["pyspacemouse"])
    monkeypatch.setattr(mouse3d_module, "_platform_supported", lambda: True)
    mgr = Mouse3DManager(_cfg(enabled=True))
    mgr.start()
    status = mgr.status()
    assert status.backend.value == "not_installed"
    assert status.backend_error == "pyspacemouse is not installed"
    assert mgr._thread is None


def test_status_neither_enumerates_nor_probes_the_installation(monkeypatch) -> None:  # noqa: ANN001
    """It runs on the 4 Hz stats tick, so it may only read what the supervisor holds."""
    _fast_manager(monkeypatch)
    backend = _FakeBackend([_PUCK_A], {"/dev/hidraw2": lambda: FakeDevice()})
    mgr = Mouse3DManager(_cfg(enabled=True), backend=backend)
    mgr.start()
    try:
        assert _wait_until(lambda: _states(mgr).get("/dev/hidraw2") == ("open", ""))
    finally:
        mgr.stop(wait=True)
    enumerated = []
    backend.enumerate = lambda: enumerated.append(1) or []  # type: ignore[method-assign]

    def _forbidden(*_a):  # noqa: ANN002, ANN202
        raise AssertionError("status must not probe")

    monkeypatch.setattr(mouse3d_module, "check_mouse3d_dependencies", _forbidden)
    monkeypatch.setattr(mouse3d_module, "_device_profiles", _forbidden)
    # A cold cache, so a version lookup on this path would reach the package metadata.
    mouse3d_module._backend_version.cache_clear()
    monkeypatch.setattr(mouse3d_module.metadata, "version", _forbidden)
    try:
        for _ in range(5):
            mgr.status()
        # The stats path's fallback before any input manager exists probes nothing either.
        assert mouse3d_module.idle_mouse3d_status(True).backend_version == ""
    finally:
        mouse3d_module._backend_version.cache_clear()
    assert enumerated == []


def test_the_backend_version_is_read_once(monkeypatch) -> None:  # noqa: ANN001
    mouse3d_module._backend_version.cache_clear()
    reads = []

    def _version(name):  # noqa: ANN001, ANN202
        reads.append(name)
        return "2.1.0"

    monkeypatch.setattr(mouse3d_module.metadata, "version", _version)
    try:
        mgr = Mouse3DManager(_cfg(enabled=False), backend=_FakeBackend([], {}))
        again = Mouse3DManager(_cfg(enabled=False), backend=_FakeBackend([], {}))
        assert mgr.status().backend_version == "2.1.0"
        assert again.status().backend_version == "2.1.0"
        assert reads == ["pyspacemouse"]
    finally:
        mouse3d_module._backend_version.cache_clear()


def test_the_backend_version_is_blank_when_the_package_is_absent(monkeypatch) -> None:  # noqa: ANN001
    mouse3d_module._backend_version.cache_clear()

    def _missing(name):  # noqa: ANN001, ANN202
        raise mouse3d_module.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(mouse3d_module.metadata, "version", _missing)
    try:
        assert mouse3d_module._backend_version() == ""
    finally:
        mouse3d_module._backend_version.cache_clear()


def test_idle_status_says_nothing_was_scanned(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(mouse3d_module, "_platform_supported", lambda: False)
    status = mouse3d_module.idle_mouse3d_status(True)
    assert (status.enabled, status.supported, status.scanned, status.devices) == (True, False, False, ())


def test_detect_never_opens_an_unprofiled_puck() -> None:
    backend = _FakeBackend(
        [Mouse3DDeviceInfo(path="/dev/hidraw5", profiled=False)],
        {"/dev/hidraw5": lambda: FakeDevice([_state(buttons=[1])])},
    )
    mgr = Mouse3DManager(_cfg(enabled=False), backend=backend)
    assert mgr.detect_pressed_button(timeout=0.01) is None
    assert backend.opened == []


# --------------------------------------------------------------------------- #
# macOS: the real backend cannot read a puck, so it is never started
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("platform_name", "supported"), [("darwin", False), ("linux", True), ("win32", True)])
def test_only_macos_is_unsupported(monkeypatch, platform_name, supported) -> None:  # noqa: ANN001
    monkeypatch.setattr(mouse3d_module, "sys", SimpleNamespace(platform=platform_name))
    assert mouse3d_module._platform_supported() is supported


def test_on_macos_the_real_backend_never_scans(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(mouse3d_module, "_platform_supported", lambda: False)
    monkeypatch.setattr(mouse3d_module, "check_mouse3d_dependencies", lambda: [])
    resolved = []
    monkeypatch.setattr(Mouse3DManager, "_resolve_backend", lambda self: resolved.append(1) or _FakeBackend([], {}))
    mgr = Mouse3DManager(_cfg(enabled=True))
    mgr.start()
    assert mgr._thread is None
    # The web Detect flow while disabled does not look either.
    assert mgr.detect_pressed_button(timeout=0.01) is None
    assert resolved == []
    status = mgr.status()
    assert (status.enabled, status.supported) == (True, False)


def test_an_injected_backend_is_not_the_one_the_platform_gate_is_about(monkeypatch) -> None:  # noqa: ANN001
    _fast_manager(monkeypatch)
    monkeypatch.setattr(mouse3d_module, "_platform_supported", lambda: False)
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([_PUCK_A], {"/dev/hidraw2": lambda: FakeDevice()}))
    mgr.start()
    try:
        assert _wait_until(lambda: mgr.connected_ids() == [0])
        assert mgr.status().supported is True
    finally:
        mgr.stop(wait=True)


# --------------------------------------------------------------------------- #
# The real backend tells a permission problem from any other refused open
# --------------------------------------------------------------------------- #


def _install_open_by_path(monkeypatch, open_by_path):  # noqa: ANN001, ANN202
    fake = types.ModuleType("pyspacemouse")
    fake.open_by_path = open_by_path
    monkeypatch.setitem(sys.modules, "pyspacemouse", fake)
    _install_fake_hid(monkeypatch, [])


def test_open_names_a_node_this_process_may_not_use(monkeypatch, tmp_path) -> None:  # noqa: ANN001
    node = tmp_path / "hidraw3"
    node.write_bytes(b"")
    refusal = RuntimeError("Failed to open device")

    def _open_by_path(path):  # noqa: ANN001, ANN202
        raise refusal

    _install_open_by_path(monkeypatch, _open_by_path)
    monkeypatch.setattr(mouse3d_module.os, "access", lambda path, mode: False)
    with pytest.raises(PermissionError) as info:
        _PySpaceMouseBackend().open(str(node))
    assert str(node) in str(info.value)
    assert info.value.__cause__ is refusal


@pytest.mark.parametrize("exists", [True, False], ids=["accessible-node", "vanished-node"])
def test_open_keeps_any_other_refusal_as_it_was(monkeypatch, tmp_path, exists) -> None:  # noqa: ANN001
    node = tmp_path / "hidraw3"
    if exists:
        node.write_bytes(b"")
    refusal = RuntimeError("Failed to open device")

    def _open_by_path(path):  # noqa: ANN001, ANN202
        raise refusal

    _install_open_by_path(monkeypatch, _open_by_path)
    monkeypatch.setattr(mouse3d_module.os, "access", lambda path, mode: exists)
    with pytest.raises(RuntimeError) as info:
        _PySpaceMouseBackend().open(str(node))
    assert info.value is refusal


def _cross_engine():  # noqa: ANN202
    from openfollow.configuration import PathConfig, PathPointConfig, PathsConfig
    from openfollow.paths.engine import PathEngine

    engine = PathEngine()
    cross = PathConfig(name="cross", active=True, points=[PathPointConfig(-5, 0, 0, 0), PathPointConfig(5, 0, 0, 0)])
    engine.reload(PathsConfig(slide_time=0.0, paths=[cross]), enabled=True)
    return engine


def test_mouse3d_pathfinder_locks_and_its_moves_follow_the_path(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    app._paths = _cross_engine()
    app._server.get_marker(10).set_pos(1.0, 2.0, 0.0)
    manager.mouse3d_manager.next_update = Mouse3DUpdate(pathfinder=True)
    manager.update(0.02)
    assert app._paths.locked_path(10) == "cross"
    manager.mouse3d_manager.next_update = Mouse3DUpdate(velocity=(1.0, 1.0, 1.0))
    manager.update(0.5)  # lands at (1, 0, 0), then 2.0 m/s * 0.5 s along x
    assert app._server.get_marker(10).pos == pytest.approx((2.0, 0.0, 0.0))


def test_mouse3d_reset_releases_and_toggle_paths_folds_into_the_result(wired) -> None:  # noqa: ANN001
    manager, app = wired
    app._config.mouse3d.enabled = True
    app._paths = _cross_engine()
    app._paths.press(10, (0.0, 1.0, 0.0))
    manager.mouse3d_manager.next_update = Mouse3DUpdate(reset=True, toggle_paths=True)
    result = manager.update(0.02)
    assert not app._paths.is_locked(10)
    assert result.toggle_paths_pressed is True
    assert app._server.get_marker(10).pos == pytest.approx((5.0, 6.0, 7.0))


def test_taken_presses_include_a_tap_between_frames_and_a_fresh_press() -> None:
    h = _handler(_cfg(btn_reset=1), snapshot=_state(buttons=[0, 1]))
    h._pending_edges = {3}
    assert h.take_presses() == {1, 3}
    # Taken here, the press does not fire its action on the next frame.
    assert h.update(0.016).reset is False
    assert h.take_presses() == set()


def test_a_button_pressed_under_a_menu_does_nothing_once_it_closes(wired) -> None:  # noqa: ANN001
    """The menus never read the puck, so its press waited for the first frame back on the marker."""
    from openfollow.runtime import app_modes

    manager, app = wired
    app._config.mouse3d.enabled = True
    puck = _handler(_cfg(btn_reset=1), snapshot=_state(buttons=[0, 0]))
    manager.mouse3d_manager.update = lambda dt: {0: puck.update(dt)}
    manager.mouse3d_manager.take_presses = lambda: {0: puck.take_presses()}
    manager.keyboard_handler.clear = lambda: None
    manager.gamepad_handler.read_settings_toggle = lambda: False
    app._input_manager = manager
    app._button_detection = app._video_receiver = None
    app._source_type_selection_active = app._field_choice_active = False
    app._url_editor_active = app._browser_active = False
    app._process_settings_menu_input = lambda: None
    marker = app._server.get_marker(10)
    marker.set_pos(1.0, 2.0, 3.0)

    app._settings_menu_active = True
    app_modes.process_input(app, 0.016)
    puck._pending_edges = {1}
    app._settings_menu_active = False
    app_modes.process_input(app, 0.016)
    assert marker.pos == pytest.approx((1.0, 2.0, 3.0))

    puck._pending_edges = {1}
    app_modes.process_input(app, 0.016)
    assert marker.pos == pytest.approx((5.0, 6.0, 7.0))


def test_a_puck_with_no_reading_has_no_presses_and_holds_nothing() -> None:
    h = _handler()
    assert h.take_presses() == set()
    assert h.held_buttons() == frozenset()


def test_held_buttons_follow_the_latest_reading() -> None:
    h = _handler(snapshot=_state(buttons=[1, 0, 1]))
    assert h.held_buttons() == frozenset({0, 2})


def test_the_manager_reports_presses_and_held_buttons_by_instance_id() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True), backend=_FakeBackend([], {}))
    pressed = _connected_handler(buttons=(0, 1), path="/dev/hidraw2")
    pressed.instance_id = 4
    idle = _connected_handler(path="/dev/hidraw3")
    idle.instance_id = 5
    _seed_manager(mgr, {"/dev/hidraw2": pressed, "/dev/hidraw3": idle})
    assert mgr.held_buttons() == {4: frozenset({1}), 5: frozenset()}
    assert mgr.take_presses() == {4: {1}, 5: set()}
    assert mgr.take_presses() == {4: set(), 5: set()}


@pytest.mark.parametrize(
    ("target", "signal"),
    [("x", "velocity"), ("speed", "speed_steps"), ("fader", "fader_signal")],
)
def test_a_deflection_held_through_an_unlock_does_nothing_until_the_puck_was_at_rest(target: str, signal: str) -> None:
    h = _handler(_cfg(map_pan_x=target), snapshot=_state(x=1.0))
    h.resume_after_lock()
    idle = getattr(Mouse3DUpdate(), signal)

    assert getattr(h.update(1.0), signal) == idle
    h._snapshot = _state(x=1.0, y=0.5)  # another axis joining in is no rest
    assert h.update(1.0).velocity == (0.0, 0.0, 0.0)
    h._snapshot = _state()
    h.update(1.0)
    h._snapshot = _state(x=1.0)
    assert getattr(h.update(1.0), signal) != idle


def test_an_axis_mapped_to_nothing_does_not_hold_the_puck_back() -> None:
    h = _handler(_cfg(map_yaw="none"), snapshot=_state(yaw=0.4))
    h.resume_after_lock()
    h.update(0.016)
    h._snapshot = _state(x=1.0, yaw=0.4)
    assert h.update(0.016).velocity == (1.0, 0.0, 0.0)


def test_the_manager_resumes_every_puck_and_spends_its_presses() -> None:
    mgr = Mouse3DManager(_cfg(enabled=True, btn_reset=1), backend=_FakeBackend([], {}))
    puck = _connected_handler(buttons=(0, 1), path="/dev/hidraw2")
    _seed_manager(mgr, {"/dev/hidraw2": puck})
    puck._snapshot = _state(x=1.0, buttons=[0, 1])

    mgr.resume_after_lock()

    result = puck.update(0.016)
    assert result.reset is False
    assert result.velocity == (0.0, 0.0, 0.0)


def test_a_puck_not_touched_since_it_was_opened_moves_on_its_first_push() -> None:
    h = _handler()  # no report yet
    h.resume_after_lock()
    h.update(0.016)
    h._snapshot = _state(x=1.0)
    assert h.update(0.016).velocity == (1.0, 0.0, 0.0)
