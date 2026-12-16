# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Unit-level coverage for the :class:`InputManager` branches the
integration suite in :mod:`tests.test_input_manager` doesn't reach.

The integration suite covers the single-gamepad vs multi-gamepad
routing matrix and the gamepad button signal forwarding. This file
fills in:

* OSC enabled path: ``__init__`` spins up an ``OscInputHandler``;
  ``update`` applies flushed positions *only* to marker ids present in
  ``_controlled_ids`` (positions for non-controlled ids must not leak
  through); ``restart_osc`` tears down and rebuilds it.
* Out-of-range controller index: ``_gamepad_marker_id`` returns
  ``None`` → the matching move / reset must no-op instead of indexing
  past the end of ``_controlled_ids``.
* ``stop`` teardown: calls ``gamepad.stop`` always; calls ``osc.stop``
  only when an OSC handler was created (so stop is safe when OSC is
  disabled).
* ``OscInputHandler`` construction source-of-truth: the port +
  allowlist passed into the constructor come straight from
  ``AppConfig.osc`` rather than being hard-coded.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import pytest

import openfollow.input.input_manager as input_manager_module
from openfollow.configuration import AppConfig, load_config, save_config
from openfollow.input.gamepad import GamepadUpdate
from openfollow.input.input_manager import InputManager
from openfollow.operator_messages import OperatorMessageStore
from openfollow.psn.marker import Marker

pytestmark = pytest.mark.unit

# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #


class _DummyServer:
    def __init__(self) -> None:
        self.markers: dict[int, Marker] = {}

    def add_marker(self, marker_id: int) -> Marker:
        marker = Marker(marker_id, f"Marker {marker_id}")
        self.markers[marker_id] = marker
        return marker

    def get_marker(self, marker_id: int) -> Marker | None:
        return self.markers.get(marker_id)


class _FakeKeyboardHandler:
    next_velocity: tuple[float, float, float] | None = None

    def __init__(self, app, *, event_bus=None) -> None:  # noqa: ANN001
        # Mirror the real KeyboardHandler.__init__ signature including event_bus.
        # Event bus emission is tested separately against the real handler.
        self.app = app
        self.event_bus = event_bus

    def update(self, _dt: float) -> tuple[float, float, float] | None:
        return _FakeKeyboardHandler.next_velocity

    def is_connected(self) -> bool:
        return True


class _FakeGamepadHandler:
    next_update: GamepadUpdate = GamepadUpdate()
    joystick_indices: tuple[int, ...] = (0, 1, 2)
    effective_speeds: dict[int, float] = {}

    def __init__(  # noqa: ANN001
        self,
        app,
        *,
        event_bus=None,
        virtual_faders=None,
        marker_resolver=None,
    ) -> None:
        # Mirror the real GamepadHandler signature with virtual_faders and marker_resolver.
        # These are captured but unused in the test fake.
        self.app = app
        self.event_bus = event_bus
        self.virtual_faders = virtual_faders
        self.marker_resolver = marker_resolver
        self.joysticks = {idx: object() for idx in self.joystick_indices}
        self.stop_called = False

    def update(self, _dt: float) -> GamepadUpdate:
        return _FakeGamepadHandler.next_update

    def get_controller_info(self) -> list[dict]:
        return []

    def get_controller_effective_speeds(self) -> dict[int, float]:
        return dict(_FakeGamepadHandler.effective_speeds)

    def device_identities(self) -> dict[int, tuple[str | None, str, tuple[str, ...]]]:
        return {idx: (None, f"Pad {idx}", ()) for idx in self.joysticks}

    def last_input(self) -> dict[int, float]:
        return {}

    def identify(self, _instance_id: int) -> bool:
        return True

    def stop(self) -> None:
        self.stop_called = True


class _FakeMouseHandler:
    def __init__(self, app) -> None:  # noqa: ANN001
        self.app = app


class _FakeOscHandler:
    """Recording stand-in for ``OscInputHandler``.

    Captures construction kwargs + start/stop calls so tests can assert
    that the manager wires config → handler correctly, and that
    ``restart_osc`` swaps cleanly.
    """

    instances: list[_FakeOscHandler] = []
    next_updates: dict[int, tuple[float, float, float]] = {}
    next_parks: dict[int, bool] = {}
    next_predictions: dict[int, float] = {}
    next_prediction_return: float | None = None
    next_output_smoothing: float | None = None
    next_output_prediction: float | None = None

    def __init__(
        self,
        service: Any,
        *,
        port: int,
        allowed_sender_ips: list[str] | None = None,
        multicast_group: str = "",
        multicast_iface: str | None = "",
        multicast_iface_name: str = "",
    ) -> None:
        self.service = service
        self.port = port
        self.allowed_sender_ips = list(allowed_sender_ips or [])
        self.multicast_group = multicast_group
        self.multicast_iface = multicast_iface
        self.multicast_iface_name = multicast_iface_name
        self.started = False
        self.stopped = False
        _FakeOscHandler.instances.append(self)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def flush_updates(self) -> dict[int, dict[str, float]]:
        # Deep copy + clear mirrors the real adapter's queue semantics:
        # each flush drains the pending state. Without the clear, a
        # second ``InputManager.update()`` in the same test would
        # silently re-apply the same OSC packet.
        snapshot = {marker_id: dict(axes) for marker_id, axes in _FakeOscHandler.next_updates.items()}
        _FakeOscHandler.next_updates = {}
        return snapshot

    def flush_parks(self) -> dict[int, bool]:
        parks, _FakeOscHandler.next_parks = _FakeOscHandler.next_parks, {}
        return parks

    def flush_predictions(self) -> dict[int, float]:
        predictions, _FakeOscHandler.next_predictions = _FakeOscHandler.next_predictions, {}
        return predictions

    def flush_prediction_return(self) -> float | None:
        return_ms, _FakeOscHandler.next_prediction_return = _FakeOscHandler.next_prediction_return, None
        return return_ms

    def flush_output_smoothing(self) -> float | None:
        smoothing_ms, _FakeOscHandler.next_output_smoothing = _FakeOscHandler.next_output_smoothing, None
        return smoothing_ms

    def flush_output_prediction(self) -> float | None:
        prediction_ms, _FakeOscHandler.next_output_prediction = _FakeOscHandler.next_output_prediction, None
        return prediction_ms


class _FakePathOscAdapter:
    """Stand-in for ``PathOscAdapter``: the fake service here cannot subscribe."""

    instances: list[_FakePathOscAdapter] = []

    def __init__(self, service: Any) -> None:
        self.service = service
        self.started = False
        self.stopped = False
        _FakePathOscAdapter.instances.append(self)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def take(self) -> list[Any]:
        return []


class _FakeOperatorMessageAdapter:
    """Recording stand-in for ``OperatorMessageOscAdapter``.

    Captures the store, controlled-ids callback, and start/stop calls.
    """

    instances: list[_FakeOperatorMessageAdapter] = []

    def __init__(
        self,
        service: Any,
        store: Any,
        *,
        get_controlled_marker_ids: Any,
        route_by_marker: bool = True,
    ) -> None:
        self.service = service
        self.store = store
        self.get_controlled_marker_ids = get_controlled_marker_ids
        self.route_by_marker = route_by_marker
        self.started = False
        self.stopped = False
        _FakeOperatorMessageAdapter.instances.append(self)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


class _DummyRuntimeServices:
    """Minimal stand-in for ``AppRuntimeServices`` providing the fields
    ``InputManager`` reads – the shared ``OscService`` and the operator-
    message store. Tests monkeypatch the adapter constructors, so these
    sentinels never reach network code."""

    def __init__(self) -> None:
        self._osc_service = object()  # opaque sentinel
        # Real store: _rebuild_operator_message_handler calls clear_all() on it.
        self._operator_message_store = OperatorMessageStore()
        # Disable the virtual faders integrator for focused input-pipeline tests.
        self._virtual_faders = None


class _DummyApp:
    def __init__(self, *, osc_enabled: bool = False) -> None:
        self._config = AppConfig()
        self._config.osc.enabled = osc_enabled
        self._config.osc.port = 9001
        self._config.osc.allowed_sender_ips = ("10.0.0.1",)
        self._config.marker.default_pos_x = 5.0
        self._config.marker.default_pos_y = 6.0
        self._config.marker.default_pos_z = 7.0

        self._controlled_ids = [10, 11]
        self._selected_id = 10
        self._config_path = "config.toml"

        self._server = _DummyServer()
        self._server.add_marker(10).set_pos(0.0, 0.0, 0.0)
        self._server.add_marker(11).set_pos(0.0, 0.0, 0.0)
        self._runtime_services = _DummyRuntimeServices()

    def _get_default_marker_position(self) -> tuple[float, float, float]:
        cfg = self._config.marker
        return (cfg.default_pos_x, cfg.default_pos_y, cfg.default_pos_z)


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _patch_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(input_manager_module, "KeyboardHandler", _FakeKeyboardHandler)
    monkeypatch.setattr(input_manager_module, "GamepadHandler", _FakeGamepadHandler)
    monkeypatch.setattr(input_manager_module, "MouseHandler", _FakeMouseHandler)
    monkeypatch.setattr(input_manager_module, "OscMarkerAdapter", _FakeOscHandler)
    monkeypatch.setattr(
        input_manager_module,
        "OperatorMessageOscAdapter",
        _FakeOperatorMessageAdapter,
    )
    monkeypatch.setattr(input_manager_module, "PathOscAdapter", _FakePathOscAdapter)
    _FakePathOscAdapter.instances = []
    _FakeOscHandler.instances = []
    _FakeOscHandler.next_updates = {}
    _FakeOscHandler.next_parks = {}
    _FakeOscHandler.next_predictions = {}
    _FakeOscHandler.next_prediction_return = None
    _FakeOscHandler.next_output_smoothing = None
    _FakeOscHandler.next_output_prediction = None
    _FakeOperatorMessageAdapter.instances = []
    _FakeKeyboardHandler.next_velocity = None
    _FakeGamepadHandler.next_update = GamepadUpdate()
    _FakeGamepadHandler.joystick_indices = (0, 1, 2)
    _FakeGamepadHandler.effective_speeds = {}


# --------------------------------------------------------------------------- #
# OSC construction + update path
# --------------------------------------------------------------------------- #


class TestOscInit:
    def test_disabled_osc_leaves_handler_none(self) -> None:
        app = _DummyApp(osc_enabled=False)
        manager = InputManager(app)
        assert manager.osc_handler is None
        assert _FakeOscHandler.instances == []

    def test_enabled_osc_starts_handler_with_config_values(self) -> None:
        app = _DummyApp(osc_enabled=True)
        manager = InputManager(app)
        assert manager.osc_handler is not None
        assert len(_FakeOscHandler.instances) == 1
        handler = _FakeOscHandler.instances[0]
        assert handler.port == 9001
        assert handler.allowed_sender_ips == ["10.0.0.1"]
        assert handler.started is True

    def test_bind_failure_logs_and_disables_osc_without_crashing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:

        class _FailingOscHandler(_FakeOscHandler):
            def start(self) -> None:
                raise OSError("port 9001 already in use")

        monkeypatch.setattr(
            input_manager_module,
            "OscMarkerAdapter",
            _FailingOscHandler,
        )
        app = _DummyApp(osc_enabled=True)
        with caplog.at_level("ERROR"):
            manager = InputManager(app)
        assert manager.osc_handler is None
        assert any("OSC input bind failed" in rec.message for rec in caplog.records)


class TestOscUpdateApplication:
    def test_flushed_positions_apply_to_controlled_markers(self) -> None:
        _FakeOscHandler.next_updates = {10: {"x": 1.5, "y": 2.5, "z": 3.5}}
        app = _DummyApp(osc_enabled=True)
        app._server.get_marker(10).set_pos(99.0, 99.0, 99.0)
        manager = InputManager(app)
        manager.update(0.016)
        assert app._server.get_marker(10).pos == pytest.approx((1.5, 2.5, 3.5))

    def test_per_axis_update_merges_with_current_position(self) -> None:
        """Per-axis OSC writes (``/marker/<id>/x`` etc.) only set the
        axes they carry; un-set axes keep whatever the marker's
        current position is."""
        _FakeOscHandler.next_updates = {10: {"y": 42.0}}
        app = _DummyApp(osc_enabled=True)
        app._server.get_marker(10).set_pos(1.0, 2.0, 3.0)
        manager = InputManager(app)
        manager.update(0.016)
        # Y was overwritten; X and Z came from the marker's prior pos.
        assert app._server.get_marker(10).pos == pytest.approx((1.0, 42.0, 3.0))

    def test_per_axis_update_with_all_three_axes_overwrites_everything(self) -> None:
        """Sparse dict carrying every axis is equivalent to a triple –
        no merge with the current pos is needed for the unset case
        because nothing is unset."""
        _FakeOscHandler.next_updates = {
            10: {"x": 7.0, "y": 8.0, "z": 9.0},
        }
        app = _DummyApp(osc_enabled=True)
        app._server.get_marker(10).set_pos(1.0, 2.0, 3.0)
        manager = InputManager(app)
        manager.update(0.016)
        assert app._server.get_marker(10).pos == pytest.approx((7.0, 8.0, 9.0))

    def test_positions_for_non_controlled_ids_are_dropped(self) -> None:
        """Without this gate, a message for marker 99 would create or
        overwrite it via ``get_marker`` – tests for a marker that
        isn't locally controlled but happens to exist in the server.
        """
        _FakeOscHandler.next_updates = {99: {"x": 1.0, "y": 2.0, "z": 3.0}}
        app = _DummyApp(osc_enabled=True)
        # Plant a marker 99 the app isn't controlling – OSC must not
        # reach it because 99 isn't in ``_controlled_ids``.
        app._server.add_marker(99).set_pos(50.0, 50.0, 50.0)
        manager = InputManager(app)
        manager.update(0.016)
        assert app._server.get_marker(99).pos == pytest.approx((50.0, 50.0, 50.0))

    def test_missing_marker_on_server_is_silently_skipped(self) -> None:
        _FakeOscHandler.next_updates = {10: {"x": 1.0, "y": 2.0, "z": 3.0}}
        app = _DummyApp(osc_enabled=True)
        app._server.markers.pop(10)  # pretend it was never added
        manager = InputManager(app)
        manager.update(0.016)  # must not raise


class TestOscPark:
    @pytest.fixture
    def app(self, tmp_path) -> _DummyApp:  # noqa: ANN001
        """The station's config file holds the same selection as the running config."""
        app = _DummyApp(osc_enabled=True)
        app._config.controlled_marker_ids = [10, 11]
        app._config_path = str(tmp_path / "config.toml")
        save_config(app._config, app._config_path)
        return app

    @staticmethod
    def _file(app: _DummyApp) -> list[int]:
        return load_config(app._config_path).parked_marker_ids

    def test_park_parks_live_and_in_the_file(self, app: _DummyApp) -> None:
        manager = InputManager(app)
        _FakeOscHandler.next_parks = {10: True}
        manager.update(0.016)
        assert app._parked_ids == {10}
        assert app._config.parked_marker_ids == [10]
        assert self._file(app) == [10]
        # The selection moves on to the next unparked marker.
        assert app._selected_id == 11

    def test_unpark_gives_the_marker_back(self, app: _DummyApp) -> None:
        manager = InputManager(app)
        _FakeOscHandler.next_parks = {11: True}
        manager.update(0.016)
        _FakeOscHandler.next_parks = {11: False}
        manager.update(0.016)
        assert app._parked_ids == frozenset()
        assert app._config.parked_marker_ids == []
        assert self._file(app) == []

    def test_a_park_saved_by_the_web_ui_the_running_config_has_not_seen_survives(self, app: _DummyApp) -> None:
        """A P click lands in the file; the hot reload brings it here up to a poll later."""
        on_disk = load_config(app._config_path)
        on_disk.parked_marker_ids = [10]
        save_config(on_disk, app._config_path)
        manager = InputManager(app)
        _FakeOscHandler.next_parks = {11: True}
        manager.update(0.016)
        assert app._config.parked_marker_ids == [11]
        assert self._file(app) == [10, 11]

    def test_a_park_for_a_marker_this_station_does_not_control_is_ignored(self, app: _DummyApp) -> None:
        before = Path(app._config_path).read_bytes()
        manager = InputManager(app)
        _FakeOscHandler.next_parks = {99: True}
        manager.update(0.016)
        assert app._config.parked_marker_ids == []
        assert Path(app._config_path).read_bytes() == before

    def test_a_park_for_a_marker_only_the_file_controls_yet_is_ignored(self, app: _DummyApp) -> None:
        """The web UI just took marker 12 into control; until the reload brings it here, OSC cannot park it."""
        on_disk = load_config(app._config_path)
        on_disk.controlled_marker_ids = [10, 11, 12]
        save_config(on_disk, app._config_path)
        manager = InputManager(app)
        _FakeOscHandler.next_parks = {12: True}
        manager.update(0.016)
        assert self._file(app) == []

    def test_a_frame_without_a_park_command_saves_nothing(self, app: _DummyApp) -> None:
        manager = InputManager(app)
        _FakeOscHandler.next_parks = {10: True}
        manager.update(0.016)
        Path(app._config_path).unlink()
        manager.update(0.016)
        assert not Path(app._config_path).exists()
        assert app._parked_ids == {10}

    def test_a_repeated_park_writes_nothing_more(self, app: _DummyApp) -> None:
        manager = InputManager(app)
        _FakeOscHandler.next_parks = {10: True}
        manager.update(0.016)
        before = Path(app._config_path).read_bytes()
        os.utime(app._config_path, (1.0, 1.0))
        _FakeOscHandler.next_parks = {10: True}
        manager.update(0.016)
        assert os.stat(app._config_path).st_mtime == 1.0
        assert Path(app._config_path).read_bytes() == before

    def test_osc_positions_still_move_a_parked_marker(self, app: _DummyApp) -> None:
        manager = InputManager(app)
        _FakeOscHandler.next_parks = {10: True}
        _FakeOscHandler.next_updates = {10: {"x": 1.0, "y": 2.0, "z": 3.0}}
        manager.update(0.016)
        assert app._server.get_marker(10).pos == pytest.approx((1.0, 2.0, 3.0))

    def test_an_unreadable_file_keeps_the_park_live_and_is_left_alone(self, app: _DummyApp, caplog) -> None:  # noqa: ANN001
        Path(app._config_path).write_text("not [[ toml", encoding="utf-8")
        manager = InputManager(app)
        _FakeOscHandler.next_parks = {10: True}
        with caplog.at_level("ERROR"):
            manager.update(0.016)
        assert app._parked_ids == {10}
        assert Path(app._config_path).read_text(encoding="utf-8") == "not [[ toml"
        assert "Failed to save the parked markers." in caplog.text


def _clocked(manager: InputManager) -> InputManager:
    """``manager`` on a clock that only moves when a test moves it, in ``manager.now``."""
    manager.now = 0.0  # type: ignore[attr-defined]
    manager._clock = lambda: manager.now  # type: ignore[attr-defined]
    return manager


def _settle(manager: InputManager) -> None:
    """One frame, then a housekeeping pass once an OSC setting it applied has held long enough to be saved."""
    manager.update(0.016)
    manager.settle_osc_settings()
    manager.now += 1.0  # type: ignore[attr-defined]
    manager.settle_osc_settings()


class TestOscPredictionReturn:
    @pytest.fixture
    def app(self, tmp_path) -> _DummyApp:  # noqa: ANN001
        app = _DummyApp(osc_enabled=True)
        app._config_path = str(tmp_path / "config.toml")
        save_config(app._config, app._config_path)
        return app

    @pytest.mark.parametrize(("sent", "want"), [(900.0, 900), (0.0, 0), (250.7, 250), (-40.0, 0), (5000.0, 2000)])
    def test_a_return_time_applies_live_and_in_the_file(self, app: _DummyApp, sent: float, want: int) -> None:
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_prediction_return = sent
        _settle(manager)
        assert app._config.marker.prediction_return_ms == want
        assert load_config(app._config_path).marker.prediction_return_ms == want

    def test_no_message_leaves_the_return_time_alone(self, app: _DummyApp) -> None:
        app._config.marker.prediction_return_ms = 700
        manager = _clocked(InputManager(app))
        manager.update(0.016)
        assert app._config.marker.prediction_return_ms == 700
        assert load_config(app._config_path).marker.prediction_return_ms == 400

    def test_a_resent_return_time_leaves_the_file_alone(self, app: _DummyApp) -> None:
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_prediction_return = 650.0
        _settle(manager)
        os.utime(app._config_path, ns=(1_000_000_000, 1_000_000_000))
        for _ in range(3):
            _FakeOscHandler.next_prediction_return = 650.0
            _settle(manager)
        assert Path(app._config_path).stat().st_mtime_ns == 1_000_000_000
        assert load_config(app._config_path).marker.prediction_return_ms == 650

    def test_a_setting_saved_by_the_web_ui_the_running_config_has_not_seen_survives(self, app: _DummyApp) -> None:
        on_disk = load_config(app._config_path)
        on_disk.marker.ball_size = 0.4
        save_config(on_disk, app._config_path)
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_prediction_return = 800.0
        _settle(manager)
        saved = load_config(app._config_path)
        assert (saved.marker.prediction_return_ms, saved.marker.ball_size) == (800, 0.4)

    def test_an_unreadable_file_keeps_the_return_time_live_and_is_left_alone(self, app: _DummyApp, caplog) -> None:  # noqa: ANN001
        Path(app._config_path).write_text("not [[ toml", encoding="utf-8")
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_prediction_return = 900.0
        with caplog.at_level("ERROR"):
            _settle(manager)
        assert app._config.marker.prediction_return_ms == 900
        assert Path(app._config_path).read_text(encoding="utf-8") == "not [[ toml"
        assert "Failed to save the prediction return time." in caplog.text


class TestOscOutputPrediction:
    @pytest.fixture
    def app(self, tmp_path) -> _DummyApp:  # noqa: ANN001
        app = _DummyApp(osc_enabled=True)
        app._config_path = str(tmp_path / "config.toml")
        save_config(app._config, app._config_path)
        return app

    @pytest.mark.parametrize(("sent", "want"), [(150.0, 150), (0.0, 0), (99.9, 99), (-40.0, 0), (5000.0, 1000)])
    def test_a_station_prediction_applies_live_and_in_the_file(self, app: _DummyApp, sent: float, want: int) -> None:
        app._config.marker.prediction_ms = 333
        save_config(app._config, app._config_path)
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_prediction = sent
        _settle(manager)
        assert app._config.marker.prediction_ms == want
        assert load_config(app._config_path).marker.prediction_ms == want

    def test_no_message_leaves_the_station_prediction_alone(self, app: _DummyApp) -> None:
        app._config.marker.prediction_ms = 200
        manager = _clocked(InputManager(app))
        manager.update(0.016)
        assert app._config.marker.prediction_ms == 200
        assert load_config(app._config_path).marker.prediction_ms == 0

    def test_an_unreadable_file_keeps_the_station_prediction_live(self, app: _DummyApp, caplog) -> None:  # noqa: ANN001
        Path(app._config_path).write_text("not [[ toml", encoding="utf-8")
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_prediction = 120.0
        with caplog.at_level("ERROR"):
            _settle(manager)
        assert app._config.marker.prediction_ms == 120
        assert "Failed to save the output prediction." in caplog.text


class TestOscOutputSmoothing:
    @pytest.fixture
    def app(self, tmp_path) -> _DummyApp:  # noqa: ANN001
        app = _DummyApp(osc_enabled=True)
        app._config_path = str(tmp_path / "config.toml")
        save_config(app._config, app._config_path)
        return app

    @pytest.mark.parametrize(("sent", "want"), [(300.0, 300), (0.0, 0), (250.7, 250), (-40.0, 0), (5000.0, 1000)])
    def test_a_smoothing_applies_live_and_in_the_file(self, app: _DummyApp, sent: float, want: int) -> None:
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_smoothing = sent
        _settle(manager)
        assert app._config.marker.output_smoothing_ms == want
        assert load_config(app._config_path).marker.output_smoothing_ms == want

    def test_no_message_leaves_the_smoothing_alone(self, app: _DummyApp) -> None:
        app._config.marker.output_smoothing_ms = 700
        manager = _clocked(InputManager(app))
        manager.update(0.016)
        assert app._config.marker.output_smoothing_ms == 700
        assert load_config(app._config_path).marker.output_smoothing_ms == 0

    def test_a_resent_smoothing_leaves_the_file_alone(self, app: _DummyApp) -> None:
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_smoothing = 650.0
        _settle(manager)
        os.utime(app._config_path, ns=(1_000_000_000, 1_000_000_000))
        for _ in range(3):
            _FakeOscHandler.next_output_smoothing = 650.0
            _settle(manager)
        assert Path(app._config_path).stat().st_mtime_ns == 1_000_000_000
        assert load_config(app._config_path).marker.output_smoothing_ms == 650

    def test_a_setting_saved_by_the_web_ui_the_running_config_has_not_seen_survives(self, app: _DummyApp) -> None:
        on_disk = load_config(app._config_path)
        on_disk.marker.ball_size = 0.4
        save_config(on_disk, app._config_path)
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_smoothing = 800.0
        _settle(manager)
        saved = load_config(app._config_path)
        assert (saved.marker.output_smoothing_ms, saved.marker.ball_size) == (800, 0.4)

    def test_an_unreadable_file_keeps_the_smoothing_live_and_is_left_alone(self, app: _DummyApp, caplog) -> None:  # noqa: ANN001
        Path(app._config_path).write_text("not [[ toml", encoding="utf-8")
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_smoothing = 900.0
        with caplog.at_level("ERROR"):
            _settle(manager)
        assert app._config.marker.output_smoothing_ms == 900
        assert Path(app._config_path).read_text(encoding="utf-8") == "not [[ toml"
        assert "Failed to save the output smoothing." in caplog.text

    def test_a_sweep_is_one_write_once_it_holds(self, app: _DummyApp, monkeypatch: pytest.MonkeyPatch) -> None:
        manager = _clocked(InputManager(app))
        writes: list[int] = []
        original = input_manager_module.save_marker_setting
        monkeypatch.setattr(
            input_manager_module, "save_marker_setting", lambda *a, **kw: writes.append(a[3]) or original(*a, **kw)
        )
        for value in range(100, 1000, 100):
            _FakeOscHandler.next_output_smoothing = float(value)
            manager.update(0.016)
            manager.settle_osc_settings()
            manager.now += 0.5  # type: ignore[attr-defined]
            assert app._config.marker.output_smoothing_ms == value
        assert writes == []
        assert load_config(app._config_path).marker.output_smoothing_ms == 0
        manager.now += 0.5  # type: ignore[attr-defined]
        manager.settle_osc_settings()
        manager.settle_osc_settings()
        assert writes == [900]
        assert load_config(app._config_path).marker.output_smoothing_ms == 900

    def test_stopping_writes_a_setting_still_settling(self, app: _DummyApp) -> None:
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_smoothing = 400.0
        _FakeOscHandler.next_prediction_return = 600.0
        manager.update(0.016)
        assert load_config(app._config_path).marker.output_smoothing_ms == 0
        manager.stop()
        saved = load_config(app._config_path).marker
        assert (saved.output_smoothing_ms, saved.prediction_return_ms) == (400, 600)

    def test_a_reload_of_another_write_does_not_take_a_setting_back(self, app: _DummyApp) -> None:
        """A park saved while the smoothing settles: the reload reads the smoothing the file still holds."""
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_smoothing = 400.0
        manager.update(0.016)
        on_disk = load_config(app._config_path)
        on_disk.marker.ball_size = 0.4
        save_config(on_disk, app._config_path)
        app._config.marker = load_config(app._config_path).marker
        manager.settle_osc_settings()
        assert app._config.marker.output_smoothing_ms == 400
        manager.now += 1.0  # type: ignore[attr-defined]
        manager.settle_osc_settings()
        saved = load_config(app._config_path).marker
        assert (saved.output_smoothing_ms, saved.ball_size) == (400, 0.4)

    @pytest.mark.parametrize(
        ("message", "field"),
        [
            ("next_output_smoothing", "output_smoothing_ms"),
            ("next_prediction_return", "prediction_return_ms"),
            ("next_output_prediction", "prediction_ms"),
        ],
    )
    @pytest.mark.parametrize("reloaded", [True, False])
    def test_a_setting_set_elsewhere_while_it_settles_is_theirs(
        self, app: _DummyApp, message: str, field: str, reloaded: bool
    ) -> None:
        """Saved through the web UI meanwhile: theirs live once reloaded, and on disk either way."""
        manager = _clocked(InputManager(app))
        setattr(_FakeOscHandler, message, 400.0)
        manager.update(0.016)
        on_disk = load_config(app._config_path)
        setattr(on_disk.marker, field, 250)
        save_config(on_disk, app._config_path)
        if reloaded:
            app._config.marker = load_config(app._config_path).marker
        _settle(manager)
        manager.stop()
        assert getattr(load_config(app._config_path).marker, field) == 250
        assert getattr(app._config.marker, field) == (250 if reloaded else 400)

    def test_a_setting_held_while_no_input_frame_runs_is_kept_and_saved(self, app: _DummyApp) -> None:
        """A menu stops the input frame; the housekeeping pass after the reload holds and saves the setting."""
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_smoothing = 400.0
        manager.update(0.016)
        app._config.marker = load_config(app._config_path).marker
        manager.settle_osc_settings()
        assert app._config.marker.output_smoothing_ms == 400
        manager.now += 1.0  # type: ignore[attr-defined]
        manager.settle_osc_settings()
        assert load_config(app._config_path).marker.output_smoothing_ms == 400

    @pytest.mark.parametrize("stopped", [True, False])
    def test_settings_replaced_by_restore_defaults_drop_what_is_held(self, app: _DummyApp, stopped: bool) -> None:
        """Restore defaults wrote the very value it replaced: the station restarts with what they wrote."""
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_smoothing = 300.0
        manager.update(0.016)
        save_config(AppConfig(), app._config_path)
        manager.settings_replaced = lambda: True
        app._config.marker = load_config(app._config_path).marker
        if stopped:
            manager.stop()
        else:
            manager.now += 1.0  # type: ignore[attr-defined]
            manager.settle_osc_settings()
        assert app._config.marker.output_smoothing_ms == 0
        assert load_config(app._config_path).marker.output_smoothing_ms == 0

    def test_settings_replaced_while_a_save_waits_for_the_lock_are_left_alone(
        self, app: _DummyApp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Restore defaults writes between the check and the save: the save, asked again under the lock, holds off."""
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_smoothing = 300.0
        manager.update(0.016)
        checks = iter([False])
        manager.settings_replaced = lambda: next(checks, True)
        manager.now += 1.0  # type: ignore[attr-defined]
        manager.settle_osc_settings()
        assert load_config(app._config_path).marker.output_smoothing_ms == 0

    def test_a_value_resent_unchanged_still_settles(self, app: _DummyApp) -> None:
        """A controller echoing its fader position every frame does not keep the save waiting."""
        manager = _clocked(InputManager(app))
        for _ in range(12):
            _FakeOscHandler.next_output_smoothing = 300.0
            manager.update(0.016)
            manager.settle_osc_settings()
            manager.now += 0.1  # type: ignore[attr-defined]
        assert load_config(app._config_path).marker.output_smoothing_ms == 300

    def test_a_failed_save_is_tried_again(self, app: _DummyApp) -> None:
        original = Path(app._config_path).read_text(encoding="utf-8")
        Path(app._config_path).write_text("not [[ toml", encoding="utf-8")
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_smoothing = 300.0
        _settle(manager)
        Path(app._config_path).write_text(original, encoding="utf-8")
        manager.settle_osc_settings()
        assert load_config(app._config_path).marker.output_smoothing_ms == 0
        manager.now += 1.0  # type: ignore[attr-defined]
        manager.settle_osc_settings()
        assert load_config(app._config_path).marker.output_smoothing_ms == 300

    def test_a_setting_is_saved_after_the_osc_listener_is_gone(self, app: _DummyApp) -> None:
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_prediction_return = 600.0
        manager.update(0.016)
        manager.osc_handler = None
        manager.update(0.016)
        manager.now += 1.0  # type: ignore[attr-defined]
        manager.settle_osc_settings()
        assert load_config(app._config_path).marker.prediction_return_ms == 600

    def test_stopping_leaves_a_file_rewritten_meanwhile_alone(self, app: _DummyApp) -> None:
        """Restore defaults writes the file and restarts before the reload: the settling value is not put back."""
        app._config.marker.output_smoothing_ms = 200
        save_config(app._config, app._config_path)
        manager = _clocked(InputManager(app))
        _FakeOscHandler.next_output_smoothing = 400.0
        manager.update(0.016)
        save_config(AppConfig(), app._config_path)
        manager.stop()
        assert load_config(app._config_path).marker.output_smoothing_ms == 0


class TestOscPrediction:
    @pytest.fixture
    def app(self, tmp_path) -> _DummyApp:  # noqa: ANN001
        app = _DummyApp(osc_enabled=True)
        app._config.controlled_marker_ids = [10, 11]
        app._config_path = str(tmp_path / "config.toml")
        save_config(app._config, app._config_path)
        return app

    def test_a_prediction_applies_live_and_in_the_file_and_a_negative_follows_the_station(self, app: _DummyApp) -> None:
        manager = InputManager(app)
        _FakeOscHandler.next_predictions = {10: 400.0, 11: 1500.0, 99: 300.0}
        manager.update(0.016)
        assert app._config.marker_prediction_ms == {10: 400, 11: 1000}
        assert load_config(app._config_path).marker_prediction_ms == {10: 400, 11: 1000}
        _FakeOscHandler.next_predictions = {10: 0.0}
        manager.update(0.016)
        assert load_config(app._config_path).marker_prediction_ms == {10: 0, 11: 1000}
        _FakeOscHandler.next_predictions = {10: -1.0}
        manager.update(0.016)
        assert app._config.marker_prediction_ms == {11: 1000}
        assert load_config(app._config_path).marker_prediction_ms == {11: 1000}

    def test_a_resent_prediction_leaves_the_file_alone(self, app: _DummyApp) -> None:
        """A controller resending its prediction every frame must not rewrite the file every frame."""
        manager = InputManager(app)
        _FakeOscHandler.next_predictions = {10: 150.0}
        manager.update(0.016)
        os.utime(app._config_path, ns=(1_000_000_000, 1_000_000_000))
        for _ in range(3):
            _FakeOscHandler.next_predictions = {10: 150.0}
            manager.update(0.016)
        assert Path(app._config_path).stat().st_mtime_ns == 1_000_000_000
        assert load_config(app._config_path).marker_prediction_ms == {10: 150}

    def test_a_prediction_saved_by_the_web_ui_the_running_config_has_not_seen_survives(self, app: _DummyApp) -> None:
        on_disk = load_config(app._config_path)
        on_disk.marker_prediction_ms = {11: 250}
        save_config(on_disk, app._config_path)
        manager = InputManager(app)
        _FakeOscHandler.next_predictions = {10: 400.0}
        manager.update(0.016)
        assert load_config(app._config_path).marker_prediction_ms == {10: 400, 11: 250}

    def test_a_prediction_for_a_marker_this_station_does_not_control_writes_nothing(self, app: _DummyApp) -> None:
        before = Path(app._config_path).read_bytes()
        manager = InputManager(app)
        _FakeOscHandler.next_predictions = {99: 300.0}
        manager.update(0.016)
        assert app._config.marker_prediction_ms == {}
        assert Path(app._config_path).read_bytes() == before

    def test_an_unreadable_file_keeps_the_prediction_live_and_is_left_alone(self, app: _DummyApp, caplog) -> None:  # noqa: ANN001
        Path(app._config_path).write_text("not [[ toml", encoding="utf-8")
        manager = InputManager(app)
        _FakeOscHandler.next_predictions = {10: 400.0}
        with caplog.at_level("ERROR"):
            manager.update(0.016)
        assert app._config.marker_prediction_ms == {10: 400}
        assert Path(app._config_path).read_text(encoding="utf-8") == "not [[ toml"
        assert "Failed to save the marker predictions." in caplog.text


class TestParkedKeyboard:
    def test_the_keyboard_never_moves_a_parked_marker(self) -> None:
        _FakeKeyboardHandler.next_velocity = (1.0, 0.0, 0.0)
        app = _DummyApp(osc_enabled=False)
        app._parked_ids = frozenset({10})
        manager = InputManager(app)
        manager.update(1.0)
        assert app._server.get_marker(10).pos == pytest.approx((0.0, 0.0, 0.0))

    def test_pathfinder_skips_a_parked_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[int] = []
        monkeypatch.setattr(input_manager_module.paths_runtime, "pathfinder", lambda _app, mid, _m: calls.append(mid))
        app = _DummyApp(osc_enabled=False)
        app._paths = object()
        app._parked_ids = frozenset({10})
        manager = InputManager(app)
        manager.pathfinder(10)
        manager.pathfinder(11)
        assert calls == [11]


# --------------------------------------------------------------------------- #
# Out-of-range controller index → None marker_id → skip
# --------------------------------------------------------------------------- #


class TestOutOfRangeControllerIndex:
    def test_move_from_orphan_controller_index_is_skipped(self) -> None:
        _FakeGamepadHandler.joystick_indices = (0, 1, 5)
        _FakeGamepadHandler.next_update = GamepadUpdate(
            movements={5: (1.0, 0.0, 0.0)},
        )
        app = _DummyApp(osc_enabled=False)
        manager = InputManager(app)
        manager.update(1.0)
        # No marker moved – both remain at their initial (0, 0, 0).
        assert app._server.get_marker(10).pos == pytest.approx((0.0, 0.0, 0.0))
        assert app._server.get_marker(11).pos == pytest.approx((0.0, 0.0, 0.0))

    def test_reset_from_orphan_controller_index_is_skipped(self) -> None:
        _FakeGamepadHandler.joystick_indices = (0, 1, 5)
        _FakeGamepadHandler.next_update = GamepadUpdate(resets={5})
        app = _DummyApp(osc_enabled=False)
        app._server.get_marker(10).set_pos(1.0, 1.0, 1.0)
        app._server.get_marker(11).set_pos(2.0, 2.0, 2.0)
        manager = InputManager(app)
        manager.update(0.016)
        # Nothing got reset to the default pos.
        assert app._server.get_marker(10).pos == pytest.approx((1.0, 1.0, 1.0))
        assert app._server.get_marker(11).pos == pytest.approx((2.0, 2.0, 2.0))

    def test_move_for_missing_marker_is_skipped(self) -> None:
        _FakeGamepadHandler.joystick_indices = (0, 1)
        _FakeGamepadHandler.next_update = GamepadUpdate(
            movements={0: (1.0, 0.0, 0.0)},
        )
        app = _DummyApp(osc_enabled=False)
        app._server.markers.pop(10)
        manager = InputManager(app)
        manager.update(1.0)  # must not raise

    def test_keyboard_velocity_on_missing_selected_marker_is_skipped(self) -> None:
        """Keyboard movement path ``if marker:`` False side – the
        selected_id is set and keyboard_enabled, but the server doesn't
        hold a marker for that id (happens briefly during a config
        reload that renames the controlled ids).
        """
        _FakeKeyboardHandler.next_velocity = (1.0, 0.0, 0.0)
        app = _DummyApp(osc_enabled=False)
        app._server.markers.pop(10)  # selected marker missing
        manager = InputManager(app)
        manager.update(1.0)  # must not raise

    def test_reset_for_missing_marker_is_skipped(self) -> None:
        """Reset-path ``if marker:`` False side: the gamepad slot maps
        to a valid id but the server has no such marker registered.
        """
        _FakeGamepadHandler.joystick_indices = (0, 1)
        _FakeGamepadHandler.next_update = GamepadUpdate(resets={0})
        app = _DummyApp(osc_enabled=False)
        app._server.markers.pop(10)
        manager = InputManager(app)
        manager.update(0.016)  # must not raise


# --------------------------------------------------------------------------- #
# restart_osc
# --------------------------------------------------------------------------- #


class TestRestartOsc:
    def test_enabled_to_disabled_stops_and_clears(self) -> None:
        app = _DummyApp(osc_enabled=True)
        manager = InputManager(app)
        original = manager.osc_handler
        assert original is not None

        manager.restart_osc(enabled=False, port=9001)

        assert original.stopped is True
        assert manager.osc_handler is None

    def test_disabled_to_enabled_starts_fresh_handler(self) -> None:
        app = _DummyApp(osc_enabled=False)
        manager = InputManager(app)
        assert manager.osc_handler is None
        assert _FakeOscHandler.instances == []

        manager.restart_osc(enabled=True, port=9010, allowed_sender_ips=["172.16.0.1"])

        assert manager.osc_handler is not None
        assert len(_FakeOscHandler.instances) == 1
        assert _FakeOscHandler.instances[0].port == 9010
        assert _FakeOscHandler.instances[0].allowed_sender_ips == ["172.16.0.1"]
        assert _FakeOscHandler.instances[0].started is True

    def test_enabled_to_enabled_rebuilds_handler(self) -> None:
        app = _DummyApp(osc_enabled=True)
        manager = InputManager(app)
        first = manager.osc_handler
        assert first is not None

        manager.restart_osc(enabled=True, port=9999, allowed_sender_ips=["10.0.0.9"])

        assert first.stopped is True
        assert manager.osc_handler is not first
        assert len(_FakeOscHandler.instances) == 2
        assert _FakeOscHandler.instances[1].port == 9999
        assert _FakeOscHandler.instances[1].started is True

    def test_none_allowlist_collapses_to_empty_list(self) -> None:
        app = _DummyApp(osc_enabled=False)
        manager = InputManager(app)
        manager.restart_osc(enabled=True, port=9001)
        assert _FakeOscHandler.instances[0].allowed_sender_ips == []

    def test_bind_failure_logs_and_leaves_handler_none(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Same hot-reload-safe behaviour as ``__init__`` – a port-busy
        bind on the new handler logs an error and clears
        ``osc_handler`` instead of crashing the dispatcher."""
        # Successful first start in __init__, then make subsequent
        # ``start()`` calls (the restart path) raise.
        app = _DummyApp(osc_enabled=False)
        manager = InputManager(app)

        class _FailingOscHandler(_FakeOscHandler):
            def start(self) -> None:
                raise OSError("port 9999 already in use")

        monkeypatch.setattr(
            input_manager_module,
            "OscMarkerAdapter",
            _FailingOscHandler,
        )
        with caplog.at_level("ERROR"):
            manager.restart_osc(enabled=True, port=9999)
        assert manager.osc_handler is None
        assert any("OSC input restart failed" in rec.message for rec in caplog.records)


class TestResumeOsc:
    """The network observer's retry of OSC input that is not running."""

    def test_rebuilds_from_the_live_config(self) -> None:
        app = _DummyApp(osc_enabled=True)
        manager = InputManager(app)
        first = manager.osc_handler
        app._config.osc.port = 9010
        app._config.osc.multicast_group = "239.1.2.3"

        manager.resume_osc()

        assert first is not None and first.stopped is True
        handler = _FakeOscHandler.instances[-1]
        assert manager.osc_handler is handler
        assert (handler.port, handler.allowed_sender_ips, handler.multicast_group) == (
            9010,
            ["10.0.0.1"],
            "239.1.2.3",
        )
        assert handler.started is True
        assert manager.path_osc_handler is not None

    def test_raises_while_the_listener_cannot_bind(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The observer reads a return as recovery, so a bind failure must reach it."""
        app = _DummyApp(osc_enabled=True)
        app._config.operator_messages.enabled = True
        manager = InputManager(app)

        class _FailingOscHandler(_FakeOscHandler):
            def start(self) -> None:
                raise OSError("port 9001 already in use")

        monkeypatch.setattr(input_manager_module, "OscMarkerAdapter", _FailingOscHandler)
        store = app._runtime_services._operator_message_store
        store.add("Standby")
        with pytest.raises(OSError, match="already in use"):
            manager.resume_osc()
        assert manager.osc_handler is None
        assert manager.path_osc_handler is None
        assert manager.operator_message_handler is None
        # No listener, so no card it brought in stays on screen.
        assert store.snapshot() == []


# --------------------------------------------------------------------------- #
# stop
# --------------------------------------------------------------------------- #


class TestStop:
    def test_stops_gamepad_and_osc_when_enabled(self) -> None:
        app = _DummyApp(osc_enabled=True)
        manager = InputManager(app)
        osc = manager.osc_handler
        manager.stop()
        assert manager.gamepad_handler.stop_called is True
        assert osc is not None and osc.stopped is True

    def test_stops_gamepad_only_when_osc_disabled(self) -> None:
        """Previously this path was uncovered – without the ``if osc is
        not None`` guard, stop() would AttributeError when OSC was
        disabled (which is the default for developers running the app
        without configuring the OSC input).
        """
        app = _DummyApp(osc_enabled=False)
        manager = InputManager(app)
        manager.stop()
        assert manager.gamepad_handler.stop_called is True


# --------------------------------------------------------------------------- #
# Multicast group threading
# --------------------------------------------------------------------------- #


class TestMulticastGroup:
    def test_init_threads_multicast_group_to_adapter(self) -> None:
        app = _DummyApp(osc_enabled=True)
        app._config.osc.multicast_group = "239.10.10.10"
        InputManager(app)
        assert _FakeOscHandler.instances[0].multicast_group == "239.10.10.10"

    def test_restart_osc_threads_multicast_group(self) -> None:
        app = _DummyApp(osc_enabled=False)
        manager = InputManager(app)
        manager.restart_osc(enabled=True, port=9001, multicast_group="239.1.2.3")
        assert _FakeOscHandler.instances[0].multicast_group == "239.1.2.3"

    def test_default_multicast_group(self) -> None:
        app = _DummyApp(osc_enabled=True)
        InputManager(app)
        assert _FakeOscHandler.instances[0].multicast_group == "239.20.20.20"


class TestListenIface:
    """``osc.listen_iface`` resolves to the interface the multicast membership
    is taken on. It never touches the socket bind - binding the listener to one
    address would stop it receiving multicast and broadcast entirely."""

    @staticmethod
    def _ifaces(monkeypatch, spec: dict[str, str]) -> None:
        import openfollow.net_utils as net_utils_module

        monkeypatch.setattr(net_utils_module, "get_iface_ipv4", lambda name: spec.get(name, ""))

    def test_unpinned_leaves_the_interface_to_the_routing_table(self) -> None:
        app = _DummyApp(osc_enabled=True)
        InputManager(app)
        assert _FakeOscHandler.instances[0].multicast_iface == ""
        assert _FakeOscHandler.instances[0].multicast_iface_name == ""

    def test_pin_resolves_to_its_address(self, monkeypatch) -> None:
        self._ifaces(monkeypatch, {"eth1": "10.0.0.9"})
        app = _DummyApp(osc_enabled=True)
        app._config.osc.listen_iface = "eth1"
        InputManager(app)
        assert _FakeOscHandler.instances[0].multicast_iface == "10.0.0.9"
        assert _FakeOscHandler.instances[0].multicast_iface_name == "eth1"

    def test_blank_pin_follows_the_station_interface(self, monkeypatch) -> None:
        self._ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _DummyApp(osc_enabled=True)
        app._config.psn_source_iface = "eth0"
        InputManager(app)
        assert _FakeOscHandler.instances[0].multicast_iface == "192.168.1.5"
        assert _FakeOscHandler.instances[0].multicast_iface_name == "eth0"

    def test_a_down_pin_holds_no_membership_but_keeps_listening(self, monkeypatch) -> None:
        """Fails closed on the group only. ``None`` is "take no membership";
        the listener still runs, so unicast and broadcast OSC keep arriving
        while the pinned interface is away."""
        self._ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        app = _DummyApp(osc_enabled=True)
        app._config.osc.listen_iface = "eth9"
        manager = InputManager(app)
        assert manager.osc_handler is not None
        assert _FakeOscHandler.instances[0].multicast_iface is None

    def test_restart_osc_threads_the_pin(self, monkeypatch) -> None:
        self._ifaces(monkeypatch, {"eth1": "10.0.0.9"})
        app = _DummyApp(osc_enabled=False)
        manager = InputManager(app)
        manager.restart_osc(enabled=True, port=9001, listen_iface="eth1")
        assert _FakeOscHandler.instances[0].multicast_iface == "10.0.0.9"
        assert _FakeOscHandler.instances[0].multicast_iface_name == "eth1"

    def test_disabling_osc_does_not_resolve_the_pin(self, monkeypatch, caplog) -> None:
        """A stale pin on a switched-off receiver must not log a fault. The
        observer's suspend path calls this too, so a noisy resolve here would
        put an error in the journal once per poll for a feature nobody enabled.
        """
        self._ifaces(monkeypatch, {})
        app = _DummyApp(osc_enabled=True)
        manager = InputManager(app)
        with caplog.at_level(logging.ERROR):
            manager.restart_osc(enabled=False, port=9001, listen_iface="eth9")
        assert manager.osc_handler is None
        assert caplog.records == []


# --------------------------------------------------------------------------- #
# Operator-message adapter wiring
# --------------------------------------------------------------------------- #


class TestPathCommandWiring:
    """Path commands are heard exactly while the OSC listener is up."""

    def test_subscribed_with_the_listener(self) -> None:
        manager = InputManager(_DummyApp(osc_enabled=True))
        [adapter] = _FakePathOscAdapter.instances
        assert manager.path_osc_handler is adapter
        assert adapter.started is True
        assert adapter.service is manager.app._runtime_services._osc_service

    def test_not_subscribed_without_a_listener(self) -> None:
        manager = InputManager(_DummyApp(osc_enabled=False))
        assert manager.path_osc_handler is None
        assert _FakePathOscAdapter.instances == []

    def test_restarting_osc_replaces_the_subscription(self) -> None:
        app = _DummyApp(osc_enabled=True)
        manager = InputManager(app)
        first = manager.path_osc_handler
        manager.restart_osc(enabled=True, port=9010)
        assert first is not None and first.stopped is True
        assert manager.path_osc_handler is not first
        manager.restart_osc(enabled=False, port=9010)
        assert manager.path_osc_handler is None

    def test_stop_unsubscribes(self) -> None:
        manager = InputManager(_DummyApp(osc_enabled=True))
        adapter = manager.path_osc_handler
        manager.stop()
        assert adapter is not None and adapter.stopped is True
        assert manager.path_osc_handler is None


class TestOperatorMessageWiring:
    def test_created_when_osc_and_operator_messages_enabled(self) -> None:
        app = _DummyApp(osc_enabled=True)
        app._config.operator_messages.enabled = True  # default is off
        manager = InputManager(app)
        assert manager.operator_message_handler is not None
        assert len(_FakeOperatorMessageAdapter.instances) == 1
        adapter = _FakeOperatorMessageAdapter.instances[0]
        assert adapter.started is True
        # Store comes from runtime services; routing callback reads live ids.
        assert adapter.store is app._runtime_services._operator_message_store
        assert adapter.get_controlled_marker_ids() == set(app._controlled_ids)
        # Default config routes by marker.
        assert adapter.route_by_marker is True

    def test_route_by_marker_config_threaded_into_adapter(self) -> None:
        # The manager passes the section's route_by_marker through to the adapter.
        app = _DummyApp(osc_enabled=True)
        app._config.operator_messages.enabled = True
        app._config.operator_messages.route_by_marker = False
        InputManager(app)
        assert _FakeOperatorMessageAdapter.instances[0].route_by_marker is False

    def test_not_created_when_operator_messages_disabled(self) -> None:
        app = _DummyApp(osc_enabled=True)
        app._config.operator_messages.enabled = False
        manager = InputManager(app)
        assert manager.operator_message_handler is None
        assert _FakeOperatorMessageAdapter.instances == []

    def test_not_created_when_osc_disabled(self) -> None:
        # No listener → no adapter, even with the section enabled.
        app = _DummyApp(osc_enabled=False)
        app._config.operator_messages.enabled = True
        manager = InputManager(app)
        assert manager.operator_message_handler is None
        assert _FakeOperatorMessageAdapter.instances == []

    def test_restart_osc_rebuilds_operator_message_handler(self) -> None:
        app = _DummyApp(osc_enabled=True)
        app._config.operator_messages.enabled = True
        manager = InputManager(app)
        first = manager.operator_message_handler
        assert first is not None
        manager.restart_osc(enabled=True, port=9999)
        assert first.stopped is True
        assert manager.operator_message_handler is not None
        assert manager.operator_message_handler is not first

    def test_restart_osc_disable_drops_operator_message_handler(self) -> None:
        app = _DummyApp(osc_enabled=True)
        app._config.operator_messages.enabled = True
        manager = InputManager(app)
        first = manager.operator_message_handler
        assert first is not None
        manager.restart_osc(enabled=False, port=9001)
        assert first.stopped is True
        assert manager.operator_message_handler is None

    def test_restart_operator_messages_toggles_handler(self) -> None:
        app = _DummyApp(osc_enabled=True)
        app._config.operator_messages.enabled = True
        manager = InputManager(app)
        assert manager.operator_message_handler is not None
        # Disable → handler torn down.
        app._config.operator_messages.enabled = False
        manager.restart_operator_messages()
        assert manager.operator_message_handler is None
        # Re-enable → fresh handler started.
        app._config.operator_messages.enabled = True
        manager.restart_operator_messages()
        assert manager.operator_message_handler is not None
        assert manager.operator_message_handler.started is True

    def test_stop_stops_operator_message_handler(self) -> None:
        app = _DummyApp(osc_enabled=True)
        app._config.operator_messages.enabled = True
        manager = InputManager(app)
        adapter = manager.operator_message_handler
        manager.stop()
        assert adapter is not None and adapter.stopped is True

    def test_disable_clears_retained_messages(self) -> None:
        # Disabling the section clears the store.
        app = _DummyApp(osc_enabled=True)
        app._config.operator_messages.enabled = True
        manager = InputManager(app)
        store = app._runtime_services._operator_message_store
        store.add("lingering", marker_id=0, duration_s=0.0)  # forever card
        assert store.snapshot()  # present while enabled
        app._config.operator_messages.enabled = False
        manager.restart_operator_messages()
        assert manager.operator_message_handler is None
        assert store.snapshot() == []  # cleared on disable


# --------------------------------------------------------------------------- #
# get_controller_info – integration-only path that also exercises the
# orphan-controller ``None`` fill-in branch
# --------------------------------------------------------------------------- #


class TestControllerInfo:
    def test_orphan_controller_gets_marker_id_none(self) -> None:

        class _GamepadWithOrphan(_FakeGamepadHandler):
            pass

        _GamepadWithOrphan.joystick_indices = (0, 1, 5)
        info_data: list[dict] = [
            {"controller_index": 0, "name": "P1", "connected": True},
            {"controller_index": 1, "name": "P2", "connected": True},
            {"controller_index": 5, "name": "Orphan", "connected": True},
        ]

        def _get_info(self: Any) -> list[dict]:
            return [dict(item) for item in info_data]

        _GamepadWithOrphan.get_controller_info = _get_info  # type: ignore[method-assign]

        app = _DummyApp(osc_enabled=False)
        app._selected_id = None  # force slot-based routing for every controller
        # Use the orphan-capable gamepad class just for this test.
        from openfollow.input import input_manager as m

        original = m.GamepadHandler
        m.GamepadHandler = _GamepadWithOrphan  # type: ignore[assignment]
        try:
            manager = InputManager(app)
            info = manager.get_controller_info()
        finally:
            m.GamepadHandler = original  # type: ignore[assignment]

        marker_ids = [item["marker_id"] for item in info]
        assert marker_ids == [10, 11, None]
