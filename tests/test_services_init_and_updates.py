# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for ``AppRuntimeServices`` init/update/shutdown seams.

This covers the thin delegators and constructor-wiring methods that sit
between ``OpenFollowApp.run()`` and the per-subsystem classes:

* ``init_camera`` / ``init_markers`` / ``init_psn`` / ``init_psn_receiver``
* ``init_otp`` / ``init_rttrpm`` – enabled + disabled paths, source-IP warning
* ``init_web_server`` / ``init_input_manager``
* ``update_video`` / ``apply_detection_pin`` / ``update_marker_visuals`` /
  ``update_controller_status`` – delegators to the ``runtime/`` helpers
* ``_init_overlay_state`` / ``_build_controller_status_text``
* ``shutdown`` – idempotent, per-subsystem start/stop coverage
* ``_setup_gc_tuning`` – GC threshold bump
"""

from __future__ import annotations

import json
import logging
import socket
import threading
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import openfollow
import openfollow.services as services_module
from openfollow.configuration import (
    AppConfig,
    DetectionConfig,
    MarkerConfig,
    OtpOutputConfig,
    RttrpmOutputConfig,
    apply_runtime_config_changes,
)
from openfollow.input.touch_remote import TouchRemote
from openfollow.marker_catalog.sync import ControlValues
from openfollow.net_egress import Egress
from openfollow.net_utils import resolve_plane_source_ip as _REAL_RESOLVE_PLANE_SOURCE_IP
from openfollow.psn.server import _UNCHANGED as _UNCHANGED_SENTINEL
from openfollow.recording.service import RecordingRefused
from openfollow.runtime.config_writer import ConfigWriter
from openfollow.runtime.services_marker_visuals import _resolve_marker_color
from openfollow.services import AppRuntimeServices
from openfollow.surface_lock import SurfaceLock

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("every_feature_on")]

# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #


class _FakeMarker:
    def __init__(self, marker_id: int = 1) -> None:
        self.marker_id = marker_id
        self.pos_calls: list[tuple[float, float, float]] = []

    def set_pos(self, x: float, y: float, z: float) -> None:
        self.pos_calls.append((x, y, z))


class _FakePsnServer:
    def __init__(self, source_ip: str = "") -> None:
        self._markers: dict[int, _FakeMarker] = {}
        self.start_called = False
        self.stop_called = False
        # ``rebind_calls`` records every ``rebind`` invocation. Single calls
        # land as a bare string for backward compat; combined calls land as a
        # ``(source_ip, mcast_ip_str)`` tuple.
        self.rebind_calls: list = []
        self.rebind_mcast_ip_calls: list[str | None] = []
        self.system_name_updates: list[str] = []
        # Mirror ``PsnServer._source_ip`` so the orchestrator's
        # transactional-rebind capture has something to read.
        self._source_ip = source_ip
        self._source_iface = ""
        self.rebind_ifaces: list[str] = []
        # Mirror ``PsnServer._mcast_ip`` for the ``psn_mcast_ip``
        # transactional-rollback capture.
        self._mcast_ip: str | None = None
        self.running = True
        self.set_mcast_ip_calls: list[str] = []
        self.viewer: Any = None

    def bound_source_ip(self) -> str | None:
        return self._source_ip if self.running else None

    def set_mcast_ip(self, mcast_ip: str) -> None:
        self.set_mcast_ip_calls.append(mcast_ip)

    def add_marker(self, marker_id: int, name: str) -> _FakeMarker:  # noqa: ARG002
        t = _FakeMarker(marker_id)
        self._markers[marker_id] = t
        return t

    def get_marker(self, marker_id: int) -> _FakeMarker | None:
        return self._markers.get(marker_id)

    def start(self) -> None:
        self.start_called = True

    def stop(self) -> None:
        self.stop_called = True

    def rebind(
        self,
        source_ip: str,
        *,
        source_iface: str = "",
        mcast_ip: object = _UNCHANGED_SENTINEL,
    ) -> None:
        if mcast_ip is _UNCHANGED_SENTINEL:
            self.rebind_calls.append(source_ip)
        else:
            self.rebind_calls.append((source_ip, str(mcast_ip)))
            self._mcast_ip = mcast_ip  # type: ignore[assignment]
        self._source_ip = source_ip
        self._source_iface = source_iface
        self.rebind_ifaces.append(source_iface)

    def rebind_mcast_ip(self, mcast_ip: str | None) -> None:
        self.rebind_mcast_ip_calls.append(mcast_ip)
        self._mcast_ip = mcast_ip

    def update_system_name(self, name: str) -> None:
        self.system_name_updates.append(name)


class _FakePsnServerFactory:
    """Captures constructor kwargs so we can assert on the wiring."""

    def __init__(self) -> None:
        self.instances: list[_FakePsnServer] = []
        self.last_kwargs: dict[str, Any] = {}

    def __call__(self, **kwargs: Any) -> _FakePsnServer:
        self.last_kwargs = kwargs
        inst = _FakePsnServer()
        self.instances.append(inst)
        return inst


class _FakeOtpServer:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.registered: list[_FakeMarker] = []
        self.started = False
        self.stopped = False
        self.restart_calls: list[dict[str, Any]] = []
        self.system_name_updates: list[str] = []
        # Mirror the full kwargs set the transactional rollback captures
        # before retrying with the prior cfg. Defaults are populated from
        # kwargs so the prior cfg the orchestrator captures matches the
        # cfg the test constructed with.
        self._source_ip = kwargs.get("source_ip", "")
        self._source_iface = kwargs.get("source_iface", "")
        self._system_name = kwargs.get("system_name", "OpenFollow")
        self._system_number = kwargs.get("system_number", 1)
        self._port = kwargs.get("port", 5568)
        self._priority = kwargs.get("priority", 100)

    def register_marker(self, marker: _FakeMarker) -> None:
        self.registered.append(marker)

    def start(self, *, retry_open: bool = True) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def restart(self, **kwargs: Any) -> None:
        self.restart_calls.append(kwargs)
        # Mirror the real ``OtpServer.restart`` field-update so a
        # subsequent rollback that calls ``restart`` again gets the
        # right "prior" snapshot.
        for name in (
            "system_name",
            "system_number",
            "port",
            "source_ip",
            "source_iface",
            "priority",
        ):
            if name in kwargs:
                setattr(self, f"_{name}", kwargs[name])

    def update_system_name(self, name: str) -> None:
        self.system_name_updates.append(name)
        self._system_name = name


class _RefusingOtpServer(_FakeOtpServer):
    """Mirrors ``OtpServer.start`` for a multicast socket that never opens."""

    def start(self, *, retry_open: bool = True) -> None:
        if not retry_open:
            raise OSError("OTP failed to open multicast socket")
        super().start()


class _FakeRttrpmServer:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.registered: list[_FakeMarker] = []
        self.started = False
        self.stopped = False
        self.restart_calls: list[dict[str, Any]] = []
        # Mirror ``RttrpmServer`` fields the orchestrator captures for
        # transactional rollback.
        self._host = kwargs.get("host", "127.0.0.1")
        self._port = kwargs.get("port", 24601)
        self._fps = float(kwargs.get("fps", 30))
        self._context = kwargs.get("context", 0)
        self._egress = kwargs.get("egress")
        # Tests set this to model a pin the interface refuses.
        self.pin_refused = False

    def register_marker(self, marker: _FakeMarker) -> None:
        self.registered.append(marker)

    def start(self, *, retry_open: bool = True) -> None:
        # Mirrors ``RttrpmServer.start``: a refused pin is retried, or raised when told not to retry.
        if self._egress is not None and self.pin_refused and not retry_open:
            raise OSError(f"RTTrPM could not open a socket pinned to {self._egress.iface}")
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def restart(self, **kwargs: Any) -> None:
        self.restart_calls.append(kwargs)
        for name in ("host", "port", "fps", "context", "egress"):
            if name in kwargs:
                setattr(self, f"_{name}", kwargs[name])


class _RefusingRttrpmServer(_FakeRttrpmServer):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.pin_refused = True


class _FakePsnReceiver:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.rebind_calls: list[str] = []
        # Mirror the real ``PsnReceiver._source_ip`` so the
        # transactional-rebind orchestrator can read the prior IP for
        # rollback on partial failure.
        self._source_ip: str = kwargs.get("source_ip", "")
        self._source_iface: str = kwargs.get("source_iface", "")
        self.rebind_ifaces: list[str | None] = []
        self.group: str = kwargs.get("group", "236.10.10.10")
        self.running = True
        # Every group taken, and whether the socket was rebuilt for it.
        self.groups: list[tuple[str, bool]] = []

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def bound_source_ip(self) -> str | None:
        return self._source_ip if self.running else None

    def set_group(self, group: str) -> None:
        self.groups.append((group, False))
        self.group = group

    def rebind(self, source_ip: str, *, source_iface: str | None = None, group: str | None = None) -> None:
        self.rebind_calls.append(source_ip)
        self.rebind_ifaces.append(source_iface)
        self._source_ip = source_ip
        if group is not None:
            self.groups.append((group, True))
            self.group = group
        if source_iface is not None:
            self._source_iface = source_iface


class _DeadPsnReceiver(_FakePsnReceiver):
    """A receiver whose port another program holds: it takes the address and never listens."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.running = False

    def rebind(self, source_ip: str, **kwargs: Any) -> None:
        super().rebind(source_ip, **kwargs)
        raise OSError("port taken")


class _FakeInputManager:
    def __init__(self, app: Any) -> None:
        from openfollow.input.events import InputEventBus

        self.app = app
        self.stopped = False
        # Mirror the real InputManager shape: event_bus is read by init_input_manager.
        self.event_bus = InputEventBus()

    def stop(self) -> None:
        self.stopped = True


class _FakeWebServer:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


class _FakeVideoReceiver:
    def __init__(self) -> None:
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


class _FakeDetector:
    def __init__(self, *, available: bool = True) -> None:
        self.stopped = False
        self.reload_calls: list[Any] = []
        # ``swap_detector`` reads ``.available`` on the prior
        # detector to decide whether the existing pipeline has a
        # detection branch to drop on a rebuild.
        self.available = available

    def stop(self, *, wait: bool = True) -> None:
        self.stopped = True
        self.waited = wait

    def reload_config(self, new_cfg: Any) -> None:
        self.reload_calls.append(new_cfg)


class _FakePool:
    def __init__(self) -> None:
        pass


class _FakeOverlayRenderer:
    def __init__(self) -> None:
        self.state = None


# --------------------------------------------------------------------------- #
# Construction helper
# --------------------------------------------------------------------------- #


def _dummy_app(cfg: AppConfig | None = None) -> SimpleNamespace:
    """Build a minimal app namespace for services tests."""
    cfg = cfg or AppConfig(psn_system_name="X")
    return SimpleNamespace(
        _config=cfg,
        _config_path="/tmp/openfollow-test.toml",
        _config_writer=ConfigWriter(),
        _canvas=None,
        _camera=None,
        _server=None,
        _otp_server=None,
        _rttrpm_server=None,
        _psn_receiver=None,
        _web_server=None,
        _video_receiver=None,
        _input_manager=None,
        _controlled_ids=[],
        _viewer_ids=[],
        _selected_id=None,
        _web_commands=SimpleNamespace(),
        _log_ring=None,
        _diagnostics_archive=None,
        _touch_remote=TouchRemote(),
        _surface_lock=SurfaceLock(),
    )


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> AppRuntimeServices:
    monkeypatch.setattr(services_module, "gst_runtime_available", lambda: True)
    monkeypatch.setattr(
        services_module.AppRuntimeServices,
        "_setup_gc_tuning",
        staticmethod(lambda: None),
    )
    monkeypatch.setattr(
        services_module.AppRuntimeServices,
        "_is_raspberry_pi",
        staticmethod(lambda: False),
    )
    return AppRuntimeServices(_dummy_app())


def test_controlled_markers_provider_returns_copy(services: AppRuntimeServices) -> None:
    """The OSC ``markers`` provider (drives the ``all`` token + controlled
    filter) returns the live controlled-id list as a fresh copy, so a
    concurrent reload swapping the list can't tear a mid-tick read."""
    services._app._controlled_ids = [3, 7]
    snapshot = services._controlled_markers_provider()
    assert snapshot == [3, 7]
    assert snapshot is not services._app._controlled_ids


# --------------------------------------------------------------------------- #
# _init_overlay_state
# --------------------------------------------------------------------------- #


class TestInitOverlayState:
    def test_populates_overlay_renderer_state(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sentinel = object()
        monkeypatch.setattr(services_module, "build_initial_overlay_state", lambda cfg: sentinel)
        renderer = _FakeOverlayRenderer()
        services._init_overlay_state(renderer)
        assert renderer.state is sentinel


class TestSeedBundledDetectionModels:
    def test_seeds_models_into_resolved_storage(
        self, services: AppRuntimeServices, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # noqa: ANN001
        # When models are bundled, they are copied into ``<storage>/models``.
        source = tmp_path / "bundled"
        source.mkdir()
        (source / "yolo26n.onnx").write_bytes(b"nano")
        monkeypatch.setattr("openfollow.model_seed.bundled_models_dir", lambda: source)
        cfg = AppConfig()
        cfg.detection.storage_path = str(tmp_path / "store")

        services._seed_bundled_detection_models(cfg)

        assert (tmp_path / "store" / "models" / "yolo26n.onnx").read_bytes() == b"nano"

    def test_no_op_when_nothing_is_bundled(
        self, services: AppRuntimeServices, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # noqa: ANN001
        # Pinned explicitly: on a host with the .deb installed there is always
        # something bundled, so this branch is otherwise never taken there.
        monkeypatch.setattr("openfollow.model_seed.bundled_models_dir", lambda: None)
        cfg = AppConfig()
        cfg.detection.storage_path = str(tmp_path / "store")

        services._seed_bundled_detection_models(cfg)

        assert not (tmp_path / "store").exists()


# --------------------------------------------------------------------------- #
# init_camera
# --------------------------------------------------------------------------- #


class TestInitCamera:
    def test_builds_camera_from_config(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> None:
        sentinel = object()
        monkeypatch.setattr(
            services_module.Camera,
            "from_config",
            classmethod(lambda cls, cfg: sentinel),
        )
        services.init_camera()
        assert services._app._camera is sentinel


# --------------------------------------------------------------------------- #
# init_markers
# --------------------------------------------------------------------------- #


class TestInitMarkers:
    def test_registers_controlled_markers_at_default_pos(self, services: AppRuntimeServices) -> None:
        cfg = AppConfig(psn_system_name="X")
        cfg = replace(
            cfg,
            controlled_marker_ids=[1, 2],
            viewer_marker_ids=[1, 2, 3],
            marker=MarkerConfig(
                default_pos_x=1.5,
                default_pos_y=2.5,
                default_pos_z=0.75,
            ),
        )
        services._app._config = cfg
        services._app._server = _FakePsnServer()

        services.init_markers()

        assert services._app._controlled_ids == [1, 2]
        assert services._app._viewer_ids == [1, 2, 3]
        assert services._app._selected_id == 1
        for marker_id in (1, 2):
            t = services._app._server.get_marker(marker_id)
            assert t is not None
            assert t.pos_calls == [(1.5, 2.5, 0.75)]

    def test_a_restart_keeps_the_parked_markers_and_selects_the_first_unparked(
        self, services: AppRuntimeServices
    ) -> None:
        services._app._config = replace(
            services._app._config, controlled_marker_ids=[1, 2, 3], parked_marker_ids=[1, 3]
        )
        services._app._config.parked_marker_ids = [1, 3, 7]  # as a programmatic edit could leave it
        services._app._server = _FakePsnServer()
        services.init_markers()
        assert services._app._parked_ids == {1, 3}
        # The running config and the live set agree.
        assert services._app._config.parked_marker_ids == [1, 3]
        assert services._app._selected_id == 2
        # A start chooses; it moves nothing off a parked marker, so a following pin is not held back.
        assert getattr(services._app, "_pin_waits_for_selection", False) is False

    def test_a_rename_saved_during_startup_reaches_its_output(self, services: AppRuntimeServices) -> None:
        """The web server is up before the markers: a rename saved mid-startup is not lost."""
        from openfollow.configuration import marker_name_for_runtime
        from openfollow.marker_catalog import MarkerCatalog
        from openfollow.psn.server import PsnServer

        services._app._config = replace(services._app._config, controlled_marker_ids=[1, 2])
        services._app._marker_catalog = catalog = MarkerCatalog()
        catalog.upsert(1, "Lead", "#ff0000")
        server = PsnServer(mcast_ip=None, name_of=lambda i: marker_name_for_runtime(services._app, i))
        real_add = server.add_marker

        def _rename_then_add(marker_id, name):  # noqa: ANN001
            # The route's rename lands after init_markers read "Lead" but before the add:
            # it finds no marker, so the add must not take the stale name it was handed.
            if marker_id == 1:
                catalog.upsert(1, "Spot", "#ff0000")
                server.rename_markers([1])
            return real_add(marker_id, name)

        server.add_marker = _rename_then_add  # type: ignore[method-assign]
        services._app._server = server
        services.init_markers()
        assert [server.get_marker(i).name for i in (1, 2)] == ["Spot", "Marker 2"]

    def test_empty_controlled_list_leaves_selected_id_none(self, services: AppRuntimeServices) -> None:
        cfg = replace(services._app._config, controlled_marker_ids=[])
        services._app._config = cfg
        services._app._server = _FakePsnServer()
        services.init_markers()
        assert services._app._selected_id is None

    def test_filters_non_int_and_bool_marker_ids(self, services: AppRuntimeServices) -> None:
        """Two trap classes the ``init_markers`` defence guards:

        - ``bool`` is an ``int`` subclass so ``True >= 1`` passes a
          bare numeric guard, then crashes ``Marker.__init__``.
        - A non-int (string / float) raises ``TypeError`` on the
          ``>=`` comparison, crashing startup before any marker
          registers.

        Filter combines ``isinstance(marker_id, int)`` AND
        ``not isinstance(marker_id, bool)`` AND ``marker_id >= 1`` so a
        programmatically-constructed AppConfig (test fixture,
        in-place mutation that bypassed ``load_config``) can't smuggle
        either through to ``add_marker``."""
        cfg = replace(
            services._app._config,
            controlled_marker_ids=[True, "spot", 1.5, 1],  # type: ignore[list-item]
            viewer_marker_ids=[False, True, None, 2],  # type: ignore[list-item]
        )
        services._app._config = cfg
        services._app._server = _FakePsnServer()

        services.init_markers()

        # Bools / strings / floats / None all dropped; real ints kept, and the
        # controlled 1 is viewed too.
        assert services._app._controlled_ids == [1]
        assert services._app._viewer_ids == [2, 1]

    def test_dedupes_marker_ids(self, services: AppRuntimeServices) -> None:
        cfg = replace(
            services._app._config,
            controlled_marker_ids=[1, 2, 1, 3, 2],
            viewer_marker_ids=[2, 2, 4, 2],
        )
        services._app._config = cfg
        services._app._server = _FakePsnServer()

        services.init_markers()

        assert services._app._controlled_ids == [1, 2, 3]
        assert services._app._viewer_ids == [2, 4, 1, 3]


# --------------------------------------------------------------------------- #
# init_psn
# --------------------------------------------------------------------------- #


class TestInitPsn:
    def test_binds_to_resolved_iface_ip(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> None:
        """``init_psn`` binds to the IP held by the pinned ``psn_source_iface``,
        resolved through :func:`net_utils.resolve_source_ip`."""
        cfg = replace(
            services._app._config,
            psn_source_iface="eth0",
            psn_mcast_ip="236.10.10.10",
        )
        services._app._config = cfg

        import socket as _socket
        from types import SimpleNamespace

        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils.psutil,
            "net_if_addrs",
            lambda: {
                "eth0": [SimpleNamespace(family=_socket.AF_INET, address="10.0.0.1")],
            },
        )

        factory = _FakePsnServerFactory()
        monkeypatch.setattr(services_module, "PsnServer", factory)

        services.init_psn()
        assert factory.instances[0].start_called is True
        assert factory.last_kwargs["source_ip"] == "10.0.0.1"
        assert factory.last_kwargs["source_iface"] == "eth0"
        # The viewer stream rides on the PSN output, on its interface.
        assert factory.last_kwargs["viewer_stream"] is True

    def test_names_markers_from_the_catalog(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without the lookup every add keeps its given name and every rename is dropped."""
        from openfollow.marker_catalog import MarkerCatalog

        services._app._config = replace(services._app._config, psn_source_iface="")
        services._app._marker_catalog = catalog = MarkerCatalog()
        catalog.upsert(1, "Lead", "#ff0000")
        factory = _FakePsnServerFactory()
        monkeypatch.setattr(services_module, "PsnServer", factory)
        monkeypatch.setattr(services, "station_source_ip_or_none", lambda: "192.0.2.10")

        services.init_psn()
        name_of = factory.last_kwargs["name_of"]
        assert (name_of(1), name_of(9)) == ("Lead", "Marker 9")
        catalog.upsert(1, "Spot", "#ff0000")
        assert name_of(1) == "Spot"

    def test_stale_iface_stops_psn_rather_than_moving_it(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A configured station interface that is down must not put PSN on
        whatever else is up. Passing "" would do exactly that, because every
        downstream socket reads an empty source as auto-detect."""
        cfg = replace(services._app._config, psn_source_iface="ghost0")
        services._app._config = cfg

        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils.psutil,
            "net_if_addrs",
            lambda: {},
        )
        monkeypatch.setattr(
            net_utils,
            "get_primary_local_ipv4",
            lambda default="": "10.0.0.1",
        )

        factory = _FakePsnServerFactory()
        monkeypatch.setattr(services_module, "PsnServer", factory)

        services.init_psn()
        # Built, so the observer has something to rebind when the interface
        # returns, but never started and never handed another interface's
        # address - the two things that would put PSN on the wire.
        assert factory.instances[0].start_called is False, "PSN started on a down interface"
        assert factory.last_kwargs["source_ip"] == "", "PSN was handed a borrowed address"
        assert services._app._server is not None, (
            "a server that is absent cannot be repointed, so PSN never returns without a restart"
        )

    def _stub_primary_ip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import socket as _socket

        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils.psutil,
            "net_if_addrs",
            lambda: {"eth0": [SimpleNamespace(family=_socket.AF_INET, address="10.0.0.1")]},
        )

    def test_start_failure_leaves_server_none_and_stops(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_primary_ip(monkeypatch)
        stopped: list[bool] = []

        class _BadServer:
            def __init__(self, **kwargs: Any) -> None: ...

            def start(self) -> None:
                raise RuntimeError("bind failed")

            def stop(self) -> None:
                stopped.append(True)

        monkeypatch.setattr(services_module, "PsnServer", _BadServer)
        with pytest.raises(RuntimeError, match="bind failed"):
            services.init_psn()
        assert services._app._server is None
        assert stopped == [True]

    def test_start_failure_logs_when_stop_also_raises(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._stub_primary_ip(monkeypatch)

        class _BadServer:
            def __init__(self, **kwargs: Any) -> None: ...

            def start(self) -> None:
                raise RuntimeError("bind failed")

            def stop(self) -> None:
                raise RuntimeError("stop failed")

        monkeypatch.setattr(services_module, "PsnServer", _BadServer)
        with caplog.at_level("ERROR"), pytest.raises(RuntimeError, match="bind failed"):
            services.init_psn()
        assert services._app._server is None
        assert any("stop after failed start" in r.message for r in caplog.records)


# --------------------------------------------------------------------------- #
# init_otp
# --------------------------------------------------------------------------- #


class TestInitOtp:
    @pytest.fixture(autouse=True)
    def _stub_resolve_source_ip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Keep the OTP iface→IP resolution hermetic (no psutil / host IP).

        Default: empty pin → OS default. Tests that pin an interface override
        this with the status they need.
        """
        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils,
            "resolve_plane_source_ip",
            lambda pin, station="": ("", "none"),
        )

    def test_blank_source_iface_follows_station_interface(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        """A blank ``otp_output.source_iface`` means "follow the station
        interface", so a station pinned to eth0 sends OTP out eth0 instead of
        whatever the OS routing table picks. Exercises the real resolver
        against faked interfaces rather than a stubbed seam, because the
        pin → station → auto chain is the behaviour under test."""
        import openfollow.net_utils as net_utils_module

        # Undo the class-level stub: this test is about the real
        # pin → station → auto chain, driven by faked interfaces.
        monkeypatch.setattr(
            net_utils_module,
            "resolve_plane_source_ip",
            _REAL_RESOLVE_PLANE_SOURCE_IP,
        )
        monkeypatch.setattr(
            net_utils_module.psutil,
            "net_if_addrs",
            lambda: {
                "eth0": [SimpleNamespace(family=socket.AF_INET, address="192.168.1.5")],
                "eth1": [SimpleNamespace(family=socket.AF_INET, address="10.0.0.9")],
            },
        )
        cfg = replace(
            services._app._config,
            psn_source_iface="eth0",
            otp_output=OtpOutputConfig(enabled=True, source_iface=""),
        )
        services._app._config = cfg
        services._app._server = _FakePsnServer()
        services._app._controlled_ids = []
        monkeypatch.setattr(services_module, "OtpServer", _FakeOtpServer)

        with caplog.at_level("WARNING"):
            services.init_otp()

        assert services._app._otp_server._source_ip == "192.168.1.5"
        assert services._app._otp_server._source_iface == "eth0"
        # Following the station is the documented default, not a degraded
        # state – it must not warn.
        assert not [r for r in caplog.records if "source_iface" in r.message]

    def test_disabled_is_no_op(self, services: AppRuntimeServices) -> None:
        # Default config has otp_output.enabled=False.
        services.init_otp()
        assert services._app._otp_server is None

    def test_enabled_constructs_server_and_registers_markers(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = replace(
            services._app._config,
            otp_output=OtpOutputConfig(
                enabled=True,
                system_number=1,
                port=5568,
                source_iface="",
                priority=100,
            ),
        )
        services._app._config = cfg
        server = _FakePsnServer()
        server.add_marker(5, "T5")
        services._app._server = server
        services._app._controlled_ids = [5]

        monkeypatch.setattr(services_module, "OtpServer", _FakeOtpServer)

        services.init_otp()
        otp = services._app._otp_server
        assert otp.started is True
        assert otp.registered == [server.get_marker(5)]

    def test_enabled_source_iface_available_binds_resolved_ip_no_warning(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        cfg = replace(
            services._app._config,
            otp_output=OtpOutputConfig(
                enabled=True,
                system_number=1,
                port=5568,
                source_iface="eth0",
                priority=100,
            ),
        )
        services._app._config = cfg
        services._app._server = _FakePsnServer()
        services._app._controlled_ids = []

        from openfollow import net_utils

        # Pinned iface is live → resolves to its own IP, status "iface".
        monkeypatch.setattr(
            net_utils,
            "resolve_plane_source_ip",
            lambda pin, station="": ("192.168.1.5", "iface"),
        )
        monkeypatch.setattr(services_module, "OtpServer", _FakeOtpServer)

        with caplog.at_level("WARNING"):
            services.init_otp()
        # The resolved IP reaches the server, and a live pin warns about nothing.
        assert services._app._otp_server._source_ip == "192.168.1.5"
        assert not any("source_iface" in r.message for r in caplog.records)

    def test_enabled_with_unregistered_controlled_marker_skips(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The per-marker_id lookup falls through when a controlled marker isn't
        registered on the PSN server yet (defensive path)."""
        cfg = replace(
            services._app._config,
            otp_output=OtpOutputConfig(
                enabled=True,
                system_number=1,
                port=5568,
                source_iface="",
                priority=100,
            ),
        )
        services._app._config = cfg
        services._app._server = _FakePsnServer()
        # id=99 is not registered on the server → register_marker not called.
        services._app._controlled_ids = [99]

        monkeypatch.setattr(services_module, "OtpServer", _FakeOtpServer)
        services.init_otp()
        assert services._app._otp_server.registered == []

    def test_enabled_source_iface_unavailable_stays_down_and_errors(
        self,
        services: AppRuntimeServices,
        monkeypatch,
        caplog,
    ) -> None:
        """A pinned interface that is gone must not put OTP on another network.

        The operator chose that interface; sending stage data out of whatever
        NIC happens to be up instead is worse than sending nothing, because a
        stopped output is visible and a misrouted one is not.
        """
        services._app._config.network_mode = "advanced"
        from dataclasses import replace

        cfg = replace(
            services._app._config,
            otp_output=OtpOutputConfig(
                enabled=True,
                system_number=1,
                port=5568,
                source_iface="eth9_gone",
                priority=100,
            ),
        )
        services._app._config = cfg
        services._app._server = _FakePsnServer()
        services._app._controlled_ids = []

        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils,
            "resolve_plane_source_ip",
            lambda pin, station="": ("", "down"),
        )
        monkeypatch.setattr(services_module, "OtpServer", _FakeOtpServer)

        with caplog.at_level("ERROR"):
            services.init_otp()
        # Not started at all. Constructing it with "" would bind via the OS
        # routing table, which is the leak the pin exists to prevent.
        assert services._app._otp_server is None
        record = next(r for r in caplog.records if "otp_output.source_iface" in r.message)
        assert record.levelname == "ERROR"
        # Names the interface the operator configured, not the one it fell to.
        assert "eth9_gone" in record.message


# --------------------------------------------------------------------------- #
# init_rttrpm
# --------------------------------------------------------------------------- #


class TestInitRttrpm:
    def test_disabled_is_no_op(self, services: AppRuntimeServices) -> None:
        services.init_rttrpm()
        assert services._app._rttrpm_server is None

    def test_enabled_constructs_server_and_registers_markers(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = replace(
            services._app._config,
            rttrpm_output=RttrpmOutputConfig(
                enabled=True,
                host="127.0.0.1",
                port=24601,
                fps=30,
                context=42,
            ),
        )
        services._app._config = cfg
        server = _FakePsnServer()
        server.add_marker(3, "T3")
        services._app._server = server
        services._app._controlled_ids = [3]

        monkeypatch.setattr(services_module, "RttrpmServer", _FakeRttrpmServer)
        services.init_rttrpm()
        rt = services._app._rttrpm_server
        assert rt.started is True
        assert rt.registered == [server.get_marker(3)]

    def test_enabled_unregistered_controlled_marker_skips(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = replace(
            services._app._config,
            rttrpm_output=RttrpmOutputConfig(
                enabled=True,
                host="127.0.0.1",
                port=24601,
                fps=30,
                context=42,
            ),
        )
        services._app._config = cfg
        services._app._server = _FakePsnServer()
        services._app._controlled_ids = [77]  # not registered

        monkeypatch.setattr(services_module, "RttrpmServer", _FakeRttrpmServer)
        services.init_rttrpm()
        assert services._app._rttrpm_server.registered == []


# --------------------------------------------------------------------------- #
# init_psn_receiver
# --------------------------------------------------------------------------- #


class TestInitPsnReceiver:
    def test_wires_ignore_ids_from_controlled(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The receiver binds to the same resolved IP the server uses, via
        ``_resolved_source_ip``. Mock psutil for a stable IPv4 address."""
        import socket as _socket
        from types import SimpleNamespace

        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils.psutil,
            "net_if_addrs",
            lambda: {
                "eth0": [SimpleNamespace(family=_socket.AF_INET, address="10.0.0.1")],
            },
        )
        services._app._controlled_ids = [1, 2, 7]
        services._app._config = replace(
            services._app._config,
            psn_source_iface="eth0",
        )
        monkeypatch.setattr(services_module, "PsnReceiver", _FakePsnReceiver)
        services.init_psn_receiver()
        recv = services._app._psn_receiver
        assert recv.started is True
        assert recv.kwargs["ignore_ids"] == [1, 2, 7]
        assert recv.kwargs["source_ip"] == "10.0.0.1"
        assert recv.kwargs["source_iface"] == "eth0"

    def test_it_joins_the_group_the_station_sends_to(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Input and output built from one config meet on its group."""
        import openfollow.psn.receiver as receiver_module

        joined: list[tuple[str, str]] = []

        def _refuse(ip_addr: str, _port: int, _iface: str, group: str) -> Any:
            joined.append((ip_addr, group))
            raise OSError("no network in tests")

        monkeypatch.setattr(receiver_module, "_pinned_socket", _refuse)
        monkeypatch.setattr(services, "station_source_ip_or_none", lambda: "192.0.2.5")
        services._app._config = replace(services._app._config, psn_mcast_ip="236.10.10.20")
        services.init_psn_receiver()
        assert joined == [("192.0.2.5", "236.10.10.20")]
        assert services._app._psn_receiver.group == "236.10.10.20"

    def test_the_receiver_knows_where_this_station_s_output_comes_from(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(services_module, "PsnReceiver", _FakePsnReceiver)
        monkeypatch.setattr(services, "station_source_ip_or_none", lambda: "10.0.0.1")
        current: dict[str, tuple[str, int] | None] = {"address": ("192.0.2.10", 50000)}
        viewer = SimpleNamespace(source_address=lambda: ("192.0.2.10", 50001))
        services._app._server = SimpleNamespace(source_address=lambda: current["address"], viewer=viewer)
        services.init_psn_receiver()
        kwargs = services._app._psn_receiver.kwargs
        own_source = kwargs["own_source"]
        assert own_source() == ("192.0.2.10", 50000)
        # The server's socket is rebuilt on recovery and rebind; the receiver follows it.
        current["address"] = ("192.0.2.10", 50002)
        assert own_source() == ("192.0.2.10", 50002)
        assert (kwargs["viewer_stream"], kwargs["viewer_own_source"]()) == (True, ("192.0.2.10", 50001))

    def test_without_psn_output_the_receiver_drops_nothing(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(services_module, "PsnReceiver", _FakePsnReceiver)
        monkeypatch.setattr(services, "station_source_ip_or_none", lambda: "10.0.0.1")
        services._app._server = None
        services.init_psn_receiver()
        assert services._app._psn_receiver.kwargs["own_source"]() is None
        assert services._app._psn_receiver.kwargs["viewer_own_source"]() is None


class _GateReceiver:
    """A receiver that records the PSN input gate the way ``PsnReceiver`` applies it."""

    def __init__(self, *, bound: str | None) -> None:
        self.enabled_calls: list[bool] = []
        self.rebinds: list[tuple[str, str | None]] = []
        self._bound = bound

    def set_enabled(self, enabled: bool) -> None:
        self.enabled_calls.append(enabled)
        if not enabled:
            self._bound = None

    def bound_source_ip(self) -> str | None:
        return self._bound

    def rebind(self, source_ip: str, *, source_iface: str | None = None) -> None:
        self.rebinds.append((source_ip, source_iface))
        self._bound = source_ip


def _with_features(services: AppRuntimeServices, *keys: str) -> None:
    from openfollow.configuration import UiConfig

    services._app._config = replace(services._app._config, ui=UiConfig(shown_features=list(keys)))


class TestFeatureGates:
    """Each gated subsystem reads its config through the Features list; the config itself is never written."""

    def test_the_receiver_is_built_disabled_while_psn_input_is_off(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _with_features(services)
        monkeypatch.setattr(services_module, "PsnReceiver", _FakePsnReceiver)
        services.init_psn_receiver()
        assert services._app._psn_receiver.kwargs["enabled"] is False

    def test_psn_input_off_disables_the_receiver(self, services: AppRuntimeServices) -> None:
        receiver = _GateReceiver(bound="192.0.2.1")
        services._app._psn_receiver = receiver
        _with_features(services)
        services.apply_psn_input_change()
        assert receiver.enabled_calls == [False]
        assert receiver.rebinds == []

    def test_psn_input_on_binds_on_the_station_interface(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _fake_ifaces(monkeypatch, {"eth0": "192.0.2.1"})
        receiver = _GateReceiver(bound=None)
        services._app._psn_receiver = receiver
        _with_features(services, "psn_input")
        services._app._config = replace(services._app._config, psn_source_iface="eth0")
        services.apply_psn_input_change()
        assert receiver.enabled_calls == [True]
        assert receiver.rebinds == [("192.0.2.1", "eth0")]

    def test_psn_input_on_with_no_station_address_stays_unbound(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _fake_ifaces(monkeypatch, {})
        receiver = _GateReceiver(bound=None)
        services._app._psn_receiver = receiver
        _with_features(services, "psn_input")
        services._app._config = replace(services._app._config, psn_source_iface="eth0")
        services.apply_psn_input_change()
        assert receiver.enabled_calls == [True]
        assert receiver.rebinds == []

    def test_psn_input_on_leaves_a_bound_receiver_alone(self, services: AppRuntimeServices) -> None:
        receiver = _GateReceiver(bound="192.0.2.1")
        services._app._psn_receiver = receiver
        _with_features(services, "psn_input")
        services.apply_psn_input_change()
        assert receiver.rebinds == []

    def test_psn_input_without_a_receiver_does_nothing(self, services: AppRuntimeServices) -> None:
        services._app._psn_receiver = None
        services.apply_psn_input_change()

    @pytest.mark.parametrize("on", [True, False])
    def test_midi_patches_follow_the_midi_feature(self, services: AppRuntimeServices, on: bool) -> None:
        from openfollow.configuration import MidiConfig, MidiPatch

        patch = MidiPatch(id=1, alias="Faders")
        services._app._config = replace(services._app._config, midi=MidiConfig(patches=[patch]))
        _with_features(services, *(["midi"] if on else []))
        assert services.midi_patches() == ([patch] if on else [])
        assert services._app._config.midi.patches == [patch]

    @pytest.mark.parametrize(
        ("section", "key", "getter"),
        [
            ("otp_output", "otp", "otp_config"),
            ("rttrpm_output", "rttrpm", "rttrpm_config"),
            ("trigger_zones", "zones", "zones_config"),
            ("detection", "detection", "detection_config"),
        ],
    )
    @pytest.mark.parametrize("on", [True, False])
    def test_a_section_runs_only_with_its_feature(
        self, services: AppRuntimeServices, section: str, key: str, getter: str, on: bool
    ) -> None:
        cfg = services._app._config
        services._app._config = replace(cfg, **{section: replace(getattr(cfg, section), enabled=True)})
        _with_features(services, *([key] if on else []))
        assert getattr(services, getter)().enabled is on
        assert getattr(services._app._config, section).enabled is True

    @pytest.mark.parametrize("on", [True, False])
    def test_otp_sends_only_with_its_feature(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, on: bool
    ) -> None:
        from openfollow import net_utils

        monkeypatch.setattr(net_utils, "resolve_plane_source_ip", lambda pin, station="": ("", "none"))
        monkeypatch.setattr(services_module, "OtpServer", _FakeOtpServer)
        services._app._config = replace(services._app._config, otp_output=OtpOutputConfig(enabled=True))
        _with_features(services, *(["otp"] if on else []))
        services.init_otp()
        assert (services._app._otp_server is not None) is on
        planes = {plane.label: plane for plane in services._build_network_planes()}
        assert planes["OTP output"].enabled() is on

    def test_zones_are_not_evaluated_while_their_feature_is_off(self, services: AppRuntimeServices) -> None:
        from openfollow.configuration import TriggerZonesConfig

        class _Engine:
            updates = 0

            def update(self, *_args: object) -> None:
                _Engine.updates += 1

        services._zone_engine = _Engine()
        services._app._config = replace(services._app._config, trigger_zones=TriggerZonesConfig(enabled=True))
        _with_features(services)
        services.update_zone_triggers(1 / 60)
        assert _Engine.updates == 0


def _fake_ifaces(monkeypatch, ifaces: dict[str, str]) -> None:
    """Replace the host's interface table with ``{name: ipv4}``."""
    from openfollow import net_utils

    monkeypatch.setattr(
        net_utils.psutil,
        "net_if_addrs",
        lambda: {name: [SimpleNamespace(family=socket.AF_INET, address=addr)] for name, addr in ifaces.items()},
    )


class TestResolveWebBind:
    def test_explicit_web_bind_wins(self, services: AppRuntimeServices) -> None:
        services._app._config = replace(services._app._config, web_bind="192.168.5.5", psn_source_iface="eth0")
        assert services._resolve_web_bind() == "192.168.5.5"

    @pytest.mark.parametrize("psn_source_iface", ["eth0", ""])
    def test_default_binds_all_interfaces_independent_of_psn_iface(
        self, services: AppRuntimeServices, psn_source_iface: str
    ) -> None:
        """Empty web_bind -> 0.0.0.0 regardless of psn_source_iface, so the
        listen socket survives an interface IP change instead of being pinned
        to a concrete address that goes dead when the IP moves."""
        services._app._config = replace(services._app._config, web_bind="", psn_source_iface=psn_source_iface)
        assert services._resolve_web_bind() == "0.0.0.0"

    def test_explicit_web_bind_all_interfaces_passthrough(self, services: AppRuntimeServices) -> None:
        services._app._config = replace(services._app._config, web_bind="0.0.0.0", psn_source_iface="eth0")
        assert services._resolve_web_bind() == "0.0.0.0"

    def test_a_live_pin_binds_that_interface(self, services: AppRuntimeServices, monkeypatch) -> None:
        _fake_ifaces(monkeypatch, {"eth1": "172.16.4.20"})
        services._app._config = replace(
            services._app._config, network_mode="advanced", web_bind="", web_bind_iface="eth1"
        )
        assert services._resolve_web_bind() == "172.16.4.20"
        advisory = services._web_bind_advisory()
        assert advisory["status"] == "iface"
        assert advisory["banner"] == ""
        assert advisory["resolved_ip"] == "172.16.4.20"
        # The pin in force at bind time; the panel compares the saved config
        # against this to tell whether a restart is still owed.
        assert advisory["iface_at_start"] == "eth1"

    def test_an_unresolvable_pin_serves_everywhere_and_says_so(self, services: AppRuntimeServices, monkeypatch) -> None:
        """The web UI is the one plane that fails open: a pin that misses must
        not take the config UI down, because nobody could then correct it."""
        _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        services._app._config = replace(
            services._app._config, network_mode="advanced", web_bind="", web_bind_iface="eth1"
        )
        assert services._resolve_web_bind() == "0.0.0.0"
        advisory = services._web_bind_advisory()
        assert advisory["status"] == "down"
        assert "eth1" in advisory["banner"]
        assert advisory["resolved_ip"] == ""

    def test_a_missed_pin_is_named_by_its_label(self, services: AppRuntimeServices, monkeypatch) -> None:
        services._app._config.network_mode = "advanced"
        _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        services._app._config = replace(
            services._app._config, web_bind="", web_bind_iface="eth1", interface_labels={"eth1": "Office"}
        )
        services._resolve_web_bind()
        assert services._web_bind_advisory()["banner"].startswith("Web UI is pinned to Office (eth1), which has")

    def test_an_unpinned_bind_reports_no_advisory(self, services: AppRuntimeServices) -> None:
        """Blank is the default, not a degraded state - surfacing a banner for
        it would cry wolf on every stock station."""
        services._app._config = replace(services._app._config, web_bind="", web_bind_iface="")
        services._resolve_web_bind()
        advisory = services._web_bind_advisory()
        assert (advisory["status"], advisory["banner"], advisory["resolved_ip"]) == ("", "", "")
        assert (advisory["bind_at_start"], advisory["iface_at_start"]) == ("", "")

    def test_a_recovered_pin_clears_the_earlier_advisory(self, services: AppRuntimeServices, monkeypatch) -> None:
        """Each resolve re-states the whole advisory, so a stale "down" banner
        cannot outlive the restart that fixed it."""
        _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5"})
        services._app._config = replace(
            services._app._config, network_mode="advanced", web_bind="", web_bind_iface="eth1"
        )
        services._resolve_web_bind()
        assert services._web_bind_advisory()["status"] == "down"
        _fake_ifaces(monkeypatch, {"eth0": "192.168.1.5", "eth1": "172.16.4.20"})
        assert services._resolve_web_bind() == "172.16.4.20"
        assert services._web_bind_advisory()["banner"] == ""


# --------------------------------------------------------------------------- #
# init_input_manager
# --------------------------------------------------------------------------- #


class TestInitInputManager:
    def test_instantiates_input_manager(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(services_module, "InputManager", _FakeInputManager)
        services.init_input_manager()
        assert isinstance(services._app._input_manager, _FakeInputManager)

    def test_attaches_event_bus_when_transmitter_manager_exists(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``init_input_manager`` wires the transmitter manager's Hotkey /
        ControllerButton dispatch to the InputManager's event bus."""
        monkeypatch.setattr(services_module, "InputManager", _FakeInputManager)
        attached: list[object] = []

        class _StubTransmitterManager:
            def attach_event_bus(self, bus: object) -> None:
                attached.append(bus)

        stub = _StubTransmitterManager()
        services._osc_transmitter_manager = stub  # type: ignore[assignment]
        services.init_input_manager()
        assert len(attached) == 1
        assert attached[0] is services._app._input_manager.event_bus

    def test_skips_attach_when_transmitter_manager_is_none(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If ``init_osc_transmitters`` was skipped or failed, the
        bus simply isn't wired – the rest of the input system still
        works. No exception."""
        monkeypatch.setattr(services_module, "InputManager", _FakeInputManager)
        services._osc_transmitter_manager = None
        services.init_input_manager()  # must not raise
        assert services._app._input_manager is not None


# --------------------------------------------------------------------------- #
# init_web_server
# --------------------------------------------------------------------------- #


class TestInitWebServer:
    def test_constructs_and_starts_web_server(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow import web

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)

        services.init_web_server()
        srv = services._app._web_server
        assert srv.started is True
        assert srv.kwargs["port"] == services._app._config.web_port
        # Snapshot provider hooks wired through.  Bound-method identity
        # isn't stable across attribute lookups, so compare by __func__.
        assert srv.kwargs["runtime_stats_provider"].__func__ is AppRuntimeServices.get_runtime_stats_snapshot
        # The touch remote's routes reach the app's one registry.
        assert srv.kwargs["touch_remote"] is services._app._touch_remote
        assert srv.kwargs["surface_lock"] is services._app._surface_lock
        # The beacons select the station interface by name.
        services._app._config = replace(services._app._config, psn_source_iface="eth3")
        assert srv.kwargs["station_iface_provider"]() == "eth3"

    def test_the_archive_reaches_the_web_server_and_the_automatic_bundles(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow import web
        from openfollow.runtime import auto_diagnostics
        from openfollow.web import routes

        started: dict[str, Any] = {}

        class _Auto:
            def __init__(self, archive: Any, build: Any, stats: Any, planes: Any, collecting: Any) -> None:
                started.update(archive=archive, build=build, stats=stats, planes=planes, collecting=collecting)

            def start(self, *, crash_restarts: int) -> None:
                started["crash_restarts"] = crash_restarts

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        monkeypatch.setattr(auto_diagnostics, "AutoDiagnostics", _Auto)
        monkeypatch.setattr(routes, "build_diagnostics_text", lambda server, **kw: (server, kw))
        archive = services._app._diagnostics_archive = SimpleNamespace()
        services._app._crash_restarts = 2
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)

        services.init_web_server()
        server = services._app._web_server
        assert server.kwargs["diagnostics_archive"] is started["archive"] is archive
        assert started["crash_restarts"] == 2
        # One collection at a time, a manual export included.
        assert services.diagnostics_export is not None
        assert started["collecting"] is services.diagnostics_export.collecting
        assert started["build"]("why", None) == (server, {"reason": "why", "on_live_read": None})

    def test_wires_catalog_renames_to_the_running_outputs(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow import web

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)
        renamed: list[list[int]] = []
        services._app._apply_catalog_names = renamed.append

        services.init_web_server()
        services._app._web_server.kwargs["marker_rename_handler"]([3])
        assert renamed == [[3]]

    def test_wires_marker_move_speeds_provider_returning_a_copy(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The section-save path reads the live per-marker speeds through this
        provider. It must return the current live values as a fresh copy so the
        web thread can never mutate the app's live dict."""
        from openfollow import web

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._app._config.marker_move_speeds = {5: 2.7}

        services.init_web_server()
        provider = services._app._web_server.kwargs["marker_move_speeds_provider"]

        snapshot = provider()
        assert snapshot == {5: 2.7}
        # Mutation isolation: the returned dict is a copy, not the live one.
        snapshot[9] = 4.0
        assert services._app._config.marker_move_speeds == {5: 2.7}

    def test_wires_the_update_source_the_station_runs_with(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow import web

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._app._config = replace(
            services._app._config, update_github_repo="stage-crew/openfollow", update_include_prereleases=True
        )

        services.init_web_server()

        assert services._app._web_server.kwargs["update_source_provider"]() == ("stage-crew/openfollow", True)

    def test_wires_the_snapshot_with_the_orientation_it_was_taken_in(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow import web

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)
        services.init_web_server()
        services._snapshot_provider = SimpleNamespace(get_oriented_snapshot=lambda: (b"jpeg", "mirror_vertical"))
        provider = services._app._web_server.kwargs["oriented_snapshot_provider"]
        assert provider() == (b"jpeg", "mirror_vertical")

    def test_wires_the_network_bind_map_provider(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without it the bundle's Runtime block reads "not wired" on every station."""
        from openfollow import web

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)

        services.init_web_server()
        provider = services._app._web_server.kwargs["network_planes_provider"]
        assert provider.__func__ is AppRuntimeServices.network_plane_status

    def test_wires_scan_to_a_fresh_network_reading(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow import web
        from openfollow.network.adapter import NetworkReading

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        monkeypatch.setattr(services_module, "_NETWORK_READING_MAX_AGE_S", float("inf"))
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)
        reads: list[int] = []
        services._network_adapter = SimpleNamespace(
            read_network=lambda: reads.append(1) or NetworkReading(), is_writable=lambda: False, backend_name="fake"
        )

        services.init_web_server()
        services._network_config_provider()
        services._network_config_provider()
        assert reads == [1]
        services._app._web_server.kwargs["network_rescan_handler"]()
        services._network_config_provider()
        assert reads == [1, 1]

    def test_wires_osc_binding_diagnostics_providers(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow import web

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)

        services.init_web_server()
        kwargs = services._app._web_server.kwargs
        for name in (
            "osc_binding_status_provider",
            "osc_binding_preview_provider",
            "osc_binding_test_send",
            "osc_binding_conflicts_provider",
        ):
            assert name in kwargs, f"missing provider kwarg: {name}"

        # Round-trip the four hooks against a None manager to confirm
        # they degrade gracefully – the provider closures dereference
        # ``self._osc_transmitter_manager`` lazily, so a call before
        # ``init_osc_transmitters`` runs must return the
        # "manager-not-attached" sentinel rather than raise.
        services._osc_transmitter_manager = None
        assert kwargs["osc_binding_status_provider"]("any-id") is None
        assert kwargs["osc_binding_preview_provider"]("any-id") is None
        assert kwargs["osc_binding_test_send"]("any-id") == {}
        # Conflict probe stays functional even with no manager – it
        # reads the registry directly. The default registry has
        # ``system:movement`` claims for the reserved keys.
        from openfollow.configuration import RESERVED_MOVEMENT_KEYS

        any_movement_key = next(iter(RESERVED_MOVEMENT_KEYS))
        owners = kwargs["osc_binding_conflicts_provider"](
            "key",
            any_movement_key,
            "osc:hotkey",
        )
        assert "system:movement" in owners
        # Same probe under the same owner returns no conflict.
        assert (
            kwargs["osc_binding_conflicts_provider"](
                "key",
                any_movement_key,
                "system:movement",
            )
            == []
        )

    def test_wires_diagnostics_io_providers(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow import web

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)

        services.init_web_server()
        kwargs = services._app._web_server.kwargs
        for name in (
            "recent_osc_sends_provider",
            "recent_midi_events_provider",
            "midi_port_names_provider",
            "camera_names_provider",
        ):
            assert name in kwargs, f"missing provider kwarg: {name}"

        services._osc_transmitter_manager = None
        assert kwargs["recent_osc_sends_provider"]() == []
        assert kwargs["recent_midi_events_provider"]() == []
        assert kwargs["midi_port_names_provider"]() == []
        assert isinstance(kwargs["camera_names_provider"](), list)

    def test_the_picker_lists_quietly_and_diagnostics_hears_a_failed_listing(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        from openfollow import web
        from openfollow.runtime import removable_media
        from openfollow.runtime.removable_media import MediaError

        def listing_fails(_run: object, argv: list[str]) -> str:
            raise subprocess.CalledProcessError(1, argv)

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        # lsblk on Linux, diskutil on macOS: whichever this host runs fails.
        monkeypatch.setattr(removable_media, "_output", listing_fails)
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)
        services.init_web_server()
        kwargs = services._app._web_server.kwargs
        assert kwargs["media_list_provider"]() == []
        with pytest.raises(MediaError):
            kwargs["media_scan_provider"]()

    def test_status_provider_delegates_to_attached_manager(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """When a manager is attached, the provider returns whatever
        ``manager.status_for`` does. Use a stand-in manager so the
        test doesn't depend on the live scheduler."""
        captured: list[str] = []

        class _StubManager:
            def status_for(self, row_id: str) -> dict:
                captured.append(row_id)
                return {"pps": 1.0}

            def preview_for(self, row_id: str) -> dict:
                return {"address": f"/r/{row_id}"}

            def test_send(self, row_id: str) -> dict:
                return {"sent": True, "address": f"/r/{row_id}"}

        services._osc_transmitter_manager = _StubManager()  # type: ignore[assignment]
        assert services._osc_binding_status_provider("row-x") == {"pps": 1.0}
        assert captured == ["row-x"]
        assert services._osc_binding_preview_provider("row-x") == {
            "address": "/r/row-x",
        }
        assert services._osc_binding_test_send("row-x") == {
            "sent": True,
            "address": "/r/row-x",
        }

    def test_test_send_collapses_none_to_empty_dict(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """``test_send`` returns ``None`` when the manager doesn't know
        the row. The provider collapses that to ``{}`` so the route
        layer's ``if not result`` ``available=False`` path fires."""

        class _StubManager:
            def test_send(self, row_id: str) -> None:
                return None

        services._osc_transmitter_manager = _StubManager()  # type: ignore[assignment]
        assert services._osc_binding_test_send("row-x") == {}


# --------------------------------------------------------------------------- #
# Update delegators
# --------------------------------------------------------------------------- #


class TestUpdateDelegators:
    def test_update_video_forwards_to_helper(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple] = []
        monkeypatch.setattr(
            services_module,
            "update_video_helper",
            lambda app, logger: calls.append((app, logger)),
        )
        services.update_video()
        assert len(calls) == 1
        assert calls[0][0] is services._app

    def test_apply_detection_pin_forwards_to_helper(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple] = []
        monkeypatch.setattr(
            services_module,
            "apply_detection_pin_helper",
            lambda app, **kw: calls.append((app, kw)),
        )
        services.apply_detection_pin(dt=0.5)
        assert calls[0][0] is services._app
        kwargs = calls[0][1]
        # Per-marker state lives on the app now – the wrapper must NOT pass a
        # ``pin_state`` (the kwarg was removed when state moved to
        # ``app._detection_pin_states``).
        assert "pin_state" not in kwargs
        assert kwargs["person_detector"] is services._person_detector
        assert kwargs["unproject_cam_buffer"] is services._unproject_cam_buffer
        assert kwargs["screen_point_buffer"] is services._screen_point_buffer
        assert kwargs["dt"] == 0.5
        # One cache for the life of the services, so a frame between detector steps unprojects nothing.
        services.apply_detection_pin(dt=0.5)
        assert kwargs["unproject_cache"] is not None
        assert calls[1][1]["unproject_cache"] is kwargs["unproject_cache"]

    # Note: ``update_controller_status`` and ``services_controller_status``
    # were removed when the binding moved to the marker cards.

    def test_update_marker_visuals_hands_the_renderer_each_new_state(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first, second = object(), object()
        built = [first, second]
        monkeypatch.setattr(services_module, "build_marker_visual_state", lambda app, **kw: built.pop(0))
        renderer = _FakeOverlayRenderer()
        services._overlay_renderer = renderer

        services.update_marker_visuals(0.25)
        assert renderer.state is first
        services.update_marker_visuals(0.25)
        assert renderer.state is second

    def test_update_marker_visuals_passes_dt_to_builder(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The frame step reaches the builder, which feeds it to the velocity
        estimate each controlled marker broadcasts."""
        captured: list[dict[str, object]] = []
        built = object()
        monkeypatch.setattr(
            services_module,
            "build_marker_visual_state",
            lambda app, **kw: captured.append(kw) or built,
        )
        services._overlay_renderer = _FakeOverlayRenderer()
        services.update_marker_visuals(dt=0.5)
        assert captured[0]["dt"] == 0.5


# Note: Per-marker controller binding data flows through
# ``InputManager.get_controller_info`` into ``MarkerOverlayData``.

# --------------------------------------------------------------------------- #
# shutdown
# --------------------------------------------------------------------------- #


class _FakeTransmitterManager:
    """Stand-in for ``OscTransmitterManager`` in shutdown tests."""

    def __init__(self, stop_returns: bool = True) -> None:
        self.stopped = False
        self._stop_returns = stop_returns

    def stop(self) -> bool:
        self.stopped = True
        return self._stop_returns


class TestInitMidi:
    def test_calls_apply_config_with_configured_patches(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from openfollow.configuration import MidiConfig, MidiPatch

        services._app._config = replace(
            services._app._config,
            midi=MidiConfig(
                patches=[
                    MidiPatch(id=1, alias="Workspace 1", port_name="MIDI Mix"),
                ]
            ),
        )
        captured: list[list[Any]] = []
        monkeypatch.setattr(
            services._midi,
            "apply_config",
            lambda patches: captured.append(list(patches)),
        )
        services.init_midi()
        assert len(captured) == 1
        assert captured[0][0].id == 1
        assert captured[0][0].alias == "Workspace 1"


class TestInitVirtualFaders:
    def test_calls_apply_config_with_persisted_fader_layout(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from openfollow.configuration import (
            VirtualFaderConfig,
            VirtualFadersConfig,
        )

        new_faders = VirtualFadersConfig(
            faders=[
                VirtualFaderConfig(name="Master", default_value=0.5),
            ]
        )
        services._app._config = replace(
            services._app._config,
            virtual_faders=new_faders,
        )
        captured: list[VirtualFadersConfig] = []
        monkeypatch.setattr(
            services._virtual_faders,
            "apply_config",
            lambda cfg: captured.append(cfg),
        )
        services.init_virtual_faders()
        assert len(captured) == 1
        assert captured[0].faders[0].name == "Master"


class TestInitOnlineSync:
    def test_constructs_and_starts_worker(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> None:
        created: dict[str, Any] = {}

        class _FakeWorker:
            def __init__(self, **kwargs: Any) -> None:
                created.update(kwargs)
                created["started"] = False

            def start(self) -> None:
                created["started"] = True

        import openfollow.runtime.online_sync as online_sync_mod

        monkeypatch.setattr(online_sync_mod, "OnlineSyncWorker", _FakeWorker)
        services.init_online_sync()

        assert created["started"] is True
        assert isinstance(services._online_sync, _FakeWorker)
        # Wiring: the clock, web_commands, version, and a config provider that
        # reads the live config.
        assert created["ntp_answer"] == services.clock_sync.ntp_answer
        assert created["web_commands"] is services._app._web_commands
        assert created["config_provider"]() is services._app._config
        assert created["ip_provider"] == services._resolved_source_ip


class TestClockSync:
    def test_starts_with_its_source_kept_beside_the_config(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        started: list[Path] = []
        monkeypatch.setattr(services.clock_sync, "start", started.append)
        services._app._config_path = str(tmp_path / "config.toml")
        services.init_clock_sync()
        assert started == [tmp_path / "clock-source.json"]

    def test_the_stats_carry_its_status(self, services: AppRuntimeServices) -> None:
        services._app._last_frame_completed = None
        services._app._frame_stalled = False
        assert services.get_runtime_stats_snapshot()["clock"]["source"] is None

    def test_it_hears_the_stations_the_web_server_discovered(self, services: AppRuntimeServices) -> None:
        services._app._web_server = None
        assert (services._discovered_stations(), services._hears_stations()) == ([], False)
        services._app._web_server = SimpleNamespace(
            get_peers=lambda: ["peer"], beacon_receiver=SimpleNamespace(is_alive=True)
        )
        assert services._hears_stations() is True
        assert services._discovered_stations() == ["peer"]


class _FakeRecording:
    def __init__(self, order: list[str] | None = None, *, writing: bool = False, active: bool = True) -> None:
        self.order = order if order is not None else []
        self.writing = writing
        self.active = active
        self.snapshots: list[Any] = []
        self.started: list[tuple[str, dict[str, Any]]] = []
        self.start_error: Exception | None = None

    def start(self, started_at: str, **kwargs: Any) -> str:
        if self.start_error is not None:
            raise self.start_error
        self.started.append((started_at, kwargs))
        self.active = True
        return "Stage-20261217-193005"

    def stop(self, reason: str = "operator", detail: str = "") -> None:
        self.order.append(f"recording:{reason}")
        self.active = False

    def wait_finished(self) -> bool:
        self.order.append("recording:finished")
        return True

    def poll(self) -> None:
        self.order.append("poll")

    def note_markers(self, snapshot: Any) -> None:
        self.snapshots.append(snapshot)


class TestRecordingWiring:
    @pytest.fixture(autouse=True)
    def _recording_switched_on(self, services: AppRuntimeServices) -> None:
        services._app._config.ui.shown_features = ["recording"]

    @pytest.mark.parametrize("writing", [True, False])
    def test_markers_are_noted_each_frame_only_while_a_file_is_written(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, writing: bool
    ) -> None:
        monkeypatch.setattr(services_module, "build_marker_visual_state", lambda app, **kw: object())
        snapshot = object()
        controllers = {4: "192.0.2.20"}
        values = {4: ControlValues(1.0, 0.1, 3.0, "fast")}
        services._remote_controllers = controllers
        services._remote_control_values = values
        monkeypatch.setattr(
            services_module,
            "marker_snapshot",
            lambda app, remote, remote_values: snapshot if remote is controllers and remote_values is values else None,
        )
        recording = _FakeRecording(writing=writing)
        services._recording = recording  # type: ignore[assignment]
        services.update_marker_visuals(1 / 60)
        assert recording.snapshots == ([snapshot] if writing else [])

    @pytest.mark.parametrize(
        ("active", "feature", "order"),
        [
            (True, True, ["poll"]),
            (True, False, ["recording:operator", "poll"]),
            (False, False, ["poll"]),
        ],
    )
    def test_housekeeping_polls_the_recording_and_ends_it_once_the_feature_is_off(
        self, services: AppRuntimeServices, active: bool, feature: bool, order: list[str]
    ) -> None:
        recording = _FakeRecording(active=active)
        services._recording = recording  # type: ignore[assignment]
        services._app._config.ui.shown_features = ["recording"] if feature else []
        services.poll_recording()
        assert recording.order == order

    def test_housekeeping_without_a_recording_does_nothing(self, services: AppRuntimeServices) -> None:
        services._recording = None
        services.poll_recording()

    def _receiver(self) -> SimpleNamespace:
        return SimpleNamespace(source_name="rtsp://198.51.100.7/s", record_tap=lambda: ("pipe", "tee"), recordable=True)

    def test_a_start_from_the_web_runs_on_the_main_loop_with_this_station(self, services: AppRuntimeServices) -> None:
        main_loop: list[Any] = []
        services._on_main_thread = lambda work: (main_loop.append(work), work())  # type: ignore[assignment,func-returns-value]
        recording = _FakeRecording()
        services._recording = recording  # type: ignore[assignment]
        services._app._video_receiver = self._receiver()
        cfg = services._app._config
        cfg.psn_system_name, cfg.video_source_type = "Stage", "rtsp"

        assert services.start_recording("2026-12-17T19:30:05+01:00", by="web UI") == "Stage-20261217-193005"

        assert len(main_loop) == 1
        started_at, kwargs = recording.started[0]
        assert started_at == "2026-12-17T19:30:05+01:00"
        assert kwargs == {
            "station": "Stage",
            "source_type": "rtsp",
            "source": "rtsp://198.51.100.7/s",
            "config": asdict(cfg),
            "tap": ("pipe", "tee"),
            "recordable": True,
            "diagnostics": None,
        }

    def test_a_recording_keeps_the_bundle_the_web_server_builds(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow.web import routes

        built: list[Any] = []
        monkeypatch.setattr(routes, "build_diagnostics_text", lambda server: (built.append(server), "A1. Station\n")[1])
        services._on_main_thread = lambda work: work()  # type: ignore[assignment]
        recording = _FakeRecording()
        services._recording = recording  # type: ignore[assignment]
        services._app._video_receiver = self._receiver()
        server = object()
        services._app._web_server = server  # type: ignore[assignment]
        services.start_recording("2026-12-17T19:30:05+01:00", by="web UI")
        build = recording.started[0][1]["diagnostics"]
        assert build() == "A1. Station\n"
        assert built == [server]

    @pytest.mark.parametrize(
        ("error", "message"),
        [
            (RecordingRefused("A recording is already running."), "already running"),
            (OSError(28, "No space left on device"), "folder could not be written"),
        ],
    )
    def test_a_refused_start_reaches_the_web(
        self, services: AppRuntimeServices, error: Exception, message: str
    ) -> None:
        services._on_main_thread = lambda work: work()  # type: ignore[assignment]
        recording = _FakeRecording()
        recording.start_error = error
        services._recording = recording  # type: ignore[assignment]
        services._app._video_receiver = self._receiver()
        with pytest.raises(RecordingRefused, match=message):
            services.start_recording("2026-12-17T19:30:05+01:00", by="web UI")

    def test_a_folder_that_cannot_be_written_is_logged_with_its_cause_but_not_for_every_repeated_osc_start(
        self, services: AppRuntimeServices, caplog: pytest.LogCaptureFixture
    ) -> None:
        recording = _FakeRecording(active=False)
        services._recording = recording  # type: ignore[assignment]
        services._app._video_receiver = self._receiver()
        for n in range(5):
            # The folder's name is in the error, and changes with the clock.
            recording.start_error = OSError(30, "Read-only file system", f"/rec/Stage-{n}")
            self._osc(services, True)
        assert len(caplog.records) == 1
        assert "Read-only file system" in caplog.text
        caplog.clear()
        services._on_main_thread = lambda work: work()  # type: ignore[assignment]
        with pytest.raises(RecordingRefused):
            services.start_recording(None, by="API")
        assert "Read-only file system" in caplog.text

    def test_a_start_the_running_config_has_not_switched_on_is_refused(self, services: AppRuntimeServices) -> None:
        services._on_main_thread = lambda work: work()  # type: ignore[assignment]
        recording = _FakeRecording()
        services._recording = recording  # type: ignore[assignment]
        services._app._video_receiver = self._receiver()
        services._app._config.ui.shown_features = []
        with pytest.raises(RecordingRefused, match="still being switched on"):
            services.start_recording("2026-12-17T19:30:05+01:00", by="web UI")
        assert recording.started == []

    @pytest.mark.parametrize("missing", ["recording", "receiver"])
    def test_a_start_without_a_pipeline_is_refused(self, services: AppRuntimeServices, missing: str) -> None:
        services._on_main_thread = lambda work: work()  # type: ignore[assignment]
        services._recording = None if missing == "recording" else _FakeRecording()  # type: ignore[assignment]
        services._app._video_receiver = None if missing == "receiver" else self._receiver()
        with pytest.raises(RecordingRefused, match="no video pipeline"):
            services.start_recording("2026-12-17T19:30:05+01:00", by="web UI")

    def test_a_main_loop_that_does_not_answer_refuses_the_start(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(services_module, "_RECORDING_ANSWER_S", 0.01)
        pending: list[Any] = []
        services._on_main_thread = pending.append  # type: ignore[assignment]
        services._recording = _FakeRecording()  # type: ignore[assignment]
        with pytest.raises(RecordingRefused, match="did not answer in time"):
            services.start_recording("2026-12-17T19:30:05+01:00", by="web UI")
        assert len(pending) == 1

    def test_work_the_web_gave_up_on_never_happens(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(services_module, "_RECORDING_ANSWER_S", 0.01)
        pending: list[Any] = []
        services._on_main_thread = pending.append  # type: ignore[assignment]
        recording = _FakeRecording()
        services._recording = recording  # type: ignore[assignment]
        services._app._video_receiver = self._receiver()
        with pytest.raises(RecordingRefused, match="nothing was changed"):
            services.start_recording("2026-12-17T19:30:05+01:00", by="web UI")
        pending[0]()
        assert recording.started == []

    def test_work_already_running_when_the_wait_ends_is_waited_for(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(services_module, "_RECORDING_ANSWER_S", 0.05)
        started = threading.Event()
        release = threading.Event()

        def slow_stop(reason: str = "operator", detail: str = "") -> None:
            started.set()
            release.wait(5)

        recording = _FakeRecording()
        recording.stop = slow_stop  # type: ignore[method-assign]
        services._recording = recording  # type: ignore[assignment]

        def on_main_thread(work: Any) -> None:
            # The main loop has taken the work before the web's wait runs out.
            threading.Thread(target=work).start()
            assert started.wait(5)

        services._on_main_thread = on_main_thread  # type: ignore[assignment]
        threading.Timer(0.2, release.set).start()
        services.stop_recording(by="web UI")
        assert started.is_set() and release.is_set()

    def test_a_stop_from_the_web_runs_on_the_main_loop(self, services: AppRuntimeServices) -> None:
        main_loop: list[Any] = []
        services._on_main_thread = lambda work: (main_loop.append(work), work())  # type: ignore[assignment,func-returns-value]
        recording = _FakeRecording()
        services._recording = recording  # type: ignore[assignment]
        assert services.stop_recording(by="web UI") is True
        assert (len(main_loop), recording.order) == (1, ["recording:operator"])
        assert services.stop_recording(by="web UI") is False
        services._recording = None
        assert services.stop_recording(by="web UI") is False
        assert recording.order == ["recording:operator"]

    def test_a_start_that_names_no_time_takes_the_stations_clock(self, services: AppRuntimeServices) -> None:
        services._on_main_thread = lambda work: work()  # type: ignore[assignment]
        recording = _FakeRecording(active=False)
        services._recording = recording  # type: ignore[assignment]
        services._app._video_receiver = self._receiver()
        before = datetime.now().astimezone()
        services.start_recording(None, by="API")
        named = datetime.fromisoformat(recording.started[0][0])
        assert named.utcoffset() == before.utcoffset()
        assert timedelta(milliseconds=-1) <= named - before < timedelta(seconds=30)

    def _osc(self, services: AppRuntimeServices, *commands: bool) -> None:
        services._app._input_manager = SimpleNamespace(take_osc_recording=lambda: list(commands))
        services.poll_recording()

    def test_osc_starts_and_stops_a_recording_and_the_log_says_so(
        self, services: AppRuntimeServices, caplog: pytest.LogCaptureFixture
    ) -> None:
        recording = _FakeRecording(active=False)
        services._recording = recording  # type: ignore[assignment]
        services._app._video_receiver = self._receiver()
        with caplog.at_level("INFO"):
            self._osc(services, True)
            self._osc(services, False)
        assert (len(recording.started), recording.order) == (1, ["poll", "recording:operator", "poll"])
        assert "was started by: OSC" in caplog.text and "being stopped by: OSC" in caplog.text

    @pytest.mark.parametrize("active", [True, False])
    def test_an_osc_command_for_what_is_already_so_changes_nothing(
        self, services: AppRuntimeServices, caplog: pytest.LogCaptureFixture, active: bool
    ) -> None:
        recording = _FakeRecording(active=active)
        services._recording = recording  # type: ignore[assignment]
        services._app._video_receiver = self._receiver()
        self._osc(services, active)
        assert (recording.started, recording.order, recording.active) == ([], ["poll"], active)
        assert not caplog.records

    def test_osc_starts_nothing_while_the_feature_is_off(
        self, services: AppRuntimeServices, caplog: pytest.LogCaptureFixture
    ) -> None:
        recording = _FakeRecording(active=False)
        services._recording = recording  # type: ignore[assignment]
        services._app._video_receiver = self._receiver()
        services._app._config.ui.shown_features = []
        self._osc(services, True)
        assert recording.started == [] and not caplog.records

    def test_a_repeated_refused_osc_start_is_logged_once_in_a_while(
        self, services: AppRuntimeServices, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [100.0]
        monkeypatch.setattr(services_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
        recording = _FakeRecording(active=False)
        recording.start_error = RecordingRefused("No room.")
        services._recording = recording  # type: ignore[assignment]
        services._app._video_receiver = self._receiver()
        refused = lambda: [r.getMessage() for r in caplog.records if "not started over OSC" in r.message]  # noqa: E731
        self._osc(services, True)
        self._osc(services, True)
        assert refused() == ["Recording not started over OSC: No room."]
        recording.start_error = RecordingRefused("Wrong source.")
        self._osc(services, True)
        assert len(refused()) == 2
        now[0] += 5.0
        self._osc(services, True)
        assert len(refused()) == 3

    def test_shutdown_ends_the_recording_and_lets_its_files_finish_before_the_video_stops(
        self, services: AppRuntimeServices
    ) -> None:
        order: list[str] = []
        services._recording = _FakeRecording(order)  # type: ignore[assignment]
        services._app._video_receiver = SimpleNamespace(stop=lambda: order.append("video"))
        services.shutdown()
        assert order == ["recording:app_stop", "recording:finished", "video"]


class TestShutdown:
    def test_stops_online_sync_worker(self, services: AppRuntimeServices) -> None:
        stopped: list[bool] = []
        services._online_sync = SimpleNamespace(stop=lambda: stopped.append(True))  # type: ignore[assignment]
        services.shutdown()
        assert stopped == [True]

    def test_stops_the_system_stats_collector(self, services: AppRuntimeServices) -> None:
        stopped: list[bool] = []
        services._system_stats = SimpleNamespace(stop=lambda: stopped.append(True))  # type: ignore[assignment]
        services.shutdown()
        assert stopped == [True]

    def test_happy_path_stops_every_subsystem(self, services: AppRuntimeServices) -> None:
        app = services._app
        app._input_manager = _FakeInputManager(app)
        app._web_server = _FakeWebServer()
        app._video_receiver = _FakeVideoReceiver()
        app._otp_server = _FakeOtpServer()
        app._rttrpm_server = _FakeRttrpmServer()
        app._server = _FakePsnServer()
        app._psn_receiver = _FakePsnReceiver()
        services._person_detector = _FakeDetector()
        # Shutdown must stop the transmitter before draining the OSC service.
        transmitter = _FakeTransmitterManager()
        services._osc_transmitter_manager = transmitter  # type: ignore[assignment]
        hud = SimpleNamespace(stopped=False)
        hud.stop = lambda: setattr(hud, "stopped", True)
        services._hud_render = hud  # type: ignore[assignment]

        services.shutdown()

        assert hud.stopped is True
        assert services._person_detector.stopped is True
        assert app._input_manager.stopped is True
        assert app._web_server.stopped is True
        assert app._video_receiver.stopped is True
        assert app._otp_server.stopped is True
        assert app._rttrpm_server.stopped is True
        assert app._server.stop_called is True
        assert app._psn_receiver.stopped is True
        assert transmitter.stopped is True
        assert services._osc_transmitter_manager is None

    @pytest.mark.parametrize(
        ("stop_kind", "updating", "taken"),
        [
            ("stop", False, ("stop", "OpenFollow was stopped")),
            ("restart", False, ("restart", "OpenFollow was restarted")),
            ("stop", True, ("update", "OpenFollow was stopped by an update")),
            ("restart", True, ("update", "OpenFollow was stopped by an update")),
        ],
    )
    def test_the_stop_bundle_reads_the_services_before_they_go_and_ends_after_them(
        self, services: AppRuntimeServices, stop_kind: str, updating: bool, taken: tuple[str, str]
    ) -> None:
        order: list[object] = []
        bundle = SimpleNamespace(
            wait_live_read=lambda: order.append("read"),
            finish=lambda: order.append("saved"),
        )
        services.auto_diagnostics = SimpleNamespace(  # type: ignore[assignment]
            begin_stop=lambda *args: order.append(args) or bundle
        )
        services._app._web_commands = SimpleNamespace(is_update_busy=lambda: updating)
        services._app._server = SimpleNamespace(stop=lambda: order.append("psn stopped"))
        services.stop_kind = stop_kind
        services.shutdown()
        assert order == [taken, "read", "psn stopped", "saved"]

    def test_a_crash_takes_no_bundle_of_its_own_teardown(self, services: AppRuntimeServices) -> None:
        stopped: list[bool] = []
        services.auto_diagnostics = SimpleNamespace(stop=lambda: stopped.append(True))  # type: ignore[assignment]
        services.stop_kind = ""
        services.shutdown()
        assert stopped == [True]

    @pytest.mark.parametrize("begin_stop", [lambda *_a: None, lambda *_a: 1 / 0], ids=["too-recent", "failed"])
    def test_a_stop_without_a_bundle_still_stops_everything(self, services: AppRuntimeServices, begin_stop) -> None:
        services.auto_diagnostics = SimpleNamespace(begin_stop=begin_stop)  # type: ignore[assignment]
        services._app._web_commands = SimpleNamespace(is_update_busy=lambda: False)
        services._app._server = _FakePsnServer()
        services.shutdown()
        assert services._app._server.stop_called is True

    def test_a_change_made_just_before_the_stop_is_saved(self, services: AppRuntimeServices) -> None:
        saved: list[threading.Thread] = []
        writer = services._app._config_writer
        writer.start()
        # OSC still applies until its service is stopped.
        services._osc_service.shutdown = lambda: writer.put(  # type: ignore[method-assign]
            "a", {}, lambda _changes: saved.append(threading.current_thread()), what="a"
        )
        services.shutdown()
        assert len(saved) == 1
        assert saved[0] is not threading.current_thread()

    def test_none_subsystems_are_skipped_cleanly(self, services: AppRuntimeServices) -> None:
        # All subsystems start as None – shutdown must not raise.
        services.shutdown()

    def test_is_idempotent(self, services: AppRuntimeServices) -> None:
        app = services._app
        app._server = _FakePsnServer()
        services.shutdown()
        first_stop = app._server.stop_called
        # Second call must not double-stop (idempotency via the flag).
        app._server.stop_called = False
        services.shutdown()
        assert first_stop is True
        assert app._server.stop_called is False

    def test_closes_midi_subsystem(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Shutdown drains the MIDI subsystem last to ensure all
        subsystems are stopped before returning."""
        closed: list[bool] = []

        def _record_close() -> None:
            closed.append(True)

        services._midi.shutdown = _record_close  # type: ignore[method-assign]
        services.shutdown()
        assert closed == [True]

    def test_stops_marker_catalog_sync_when_present(self, services: AppRuntimeServices) -> None:
        app = services._app

        class _FakeSync:
            def __init__(self) -> None:
                self.stopped = False

            def stop(self) -> None:
                self.stopped = True

        sync = _FakeSync()
        app._marker_catalog_sync = sync  # type: ignore[attr-defined]

        services.shutdown()

        assert sync.stopped is True

    def test_warns_and_keeps_reference_when_transmitter_stop_times_out(
        self,
        services: AppRuntimeServices,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        transmitter = _FakeTransmitterManager(stop_returns=False)
        services._osc_transmitter_manager = transmitter  # type: ignore[assignment]

        with caplog.at_level("WARNING", logger="openfollow.services"):
            services.shutdown()

        assert transmitter.stopped is True
        # Reference preserved – the wedged thread stays observable.
        assert services._osc_transmitter_manager is transmitter
        assert any("did not stop in time" in r.message for r in caplog.records)

    def test_one_failing_stop_does_not_strand_later_teardowns(
        self,
        services: AppRuntimeServices,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A raising ``stop()`` is logged and isolated so the later
        teardowns – the OSC-service drain and MIDI close – still run.
        Without per-subsystem isolation they'd be skipped, leaking
        sockets / multicast groups / rtmidi ports into an ``os.execv``
        re-exec."""
        app = services._app

        class _RaisingReceiver:
            def stop(self) -> None:
                raise RuntimeError("teardown boom")

        app._video_receiver = _RaisingReceiver()  # type: ignore[assignment]
        transmitter = _FakeTransmitterManager()
        services._osc_transmitter_manager = transmitter  # type: ignore[assignment]
        drained: list[str] = []
        services._osc_service.shutdown = lambda: drained.append("osc")  # type: ignore[method-assign]
        services._midi.shutdown = lambda: drained.append("midi")  # type: ignore[method-assign]

        with caplog.at_level("ERROR", logger="openfollow.services"):
            services.shutdown()

        # The OSC service drained and MIDI closed despite the earlier raise,
        # and the transmitter (sequenced after the failing receiver) stopped.
        assert drained == ["osc", "midi"]
        assert transmitter.stopped is True
        assert any("Error stopping video receiver" in r.message for r in caplog.records)


# --------------------------------------------------------------------------- #
# _is_raspberry_pi
# --------------------------------------------------------------------------- #


class TestIsRaspberryPi:
    def test_returns_true_when_device_tree_contains_pi(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pathlib import Path

        def _fake_read_text(
            self: Path,
            encoding: str = "utf-8",
            errors: str = "strict",  # noqa: ARG001
        ) -> str:
            if str(self) == "/proc/device-tree/model":
                return "Raspberry Pi 4 Model B\x00"
            raise OSError("not this path")

        monkeypatch.setattr(Path, "read_text", _fake_read_text)
        assert services_module.AppRuntimeServices._is_raspberry_pi() is True

    def test_returns_false_when_no_probe_path_mentions_pi(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pathlib import Path

        def _fake_read_text(
            self: Path,
            encoding: str = "utf-8",
            errors: str = "strict",  # noqa: ARG001
        ) -> str:
            raise OSError("not here")

        monkeypatch.setattr(Path, "read_text", _fake_read_text)
        assert services_module.AppRuntimeServices._is_raspberry_pi() is False

    def test_continues_when_readable_path_does_not_mention_pi(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Cover branch 228->215: path is readable but not a Raspberry Pi.

        Exercises the False side of ``if "raspberry pi" in text`` so the
        loop continues to the next candidate path instead of returning
        immediately. Ensures non-Pi hardware with a populated
        device-tree model (e.g. BeagleBone) doesn't short-circuit to True.
        """
        from pathlib import Path

        def _fake_read_text(
            self: Path,
            encoding: str = "utf-8",
            errors: str = "strict",  # noqa: ARG001
        ) -> str:
            if str(self) == "/proc/device-tree/model":
                return "BeagleBone Black\x00"
            if str(self) == "/sys/firmware/devicetree/base/model":
                return "BeagleBone Black\x00"
            raise OSError("not this path")

        monkeypatch.setattr(Path, "read_text", _fake_read_text)
        assert services_module.AppRuntimeServices._is_raspberry_pi() is False

    def test_first_path_oserror_second_path_returns_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Cover the mixed path: first probe fails, later probe wins.

        The three probe paths (``/proc/device-tree/model``,
        ``/sys/firmware/devicetree/base/model``, ``/proc/cpuinfo``) are
        tried in order; a later path succeeding after an earlier
        ``OSError`` is the realistic case on older Pi kernels where the
        device-tree node is missing but ``/proc/cpuinfo`` carries the
        model string.
        """
        from pathlib import Path

        def _fake_read_text(
            self: Path,
            encoding: str = "utf-8",
            errors: str = "strict",  # noqa: ARG001
        ) -> str:
            if str(self) == "/proc/device-tree/model":
                raise OSError("device-tree node not present")
            if str(self) == "/sys/firmware/devicetree/base/model":
                return "Raspberry Pi 3 Model B Rev 1.2\x00"
            raise OSError("never reached")

        monkeypatch.setattr(Path, "read_text", _fake_read_text)
        assert services_module.AppRuntimeServices._is_raspberry_pi() is True


# --------------------------------------------------------------------------- #
# _setup_gc_tuning – unpatched to cover the real function
# --------------------------------------------------------------------------- #


class TestSetupGcTuning:
    def test_raises_no_exception_and_sets_threshold(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Record the forwarded args without touching real process-wide GC
        # thresholds – mutating them here would leak across the rest of the
        # test session and make ordering-sensitive flakes show up downstream.
        import gc

        calls: list[tuple] = []
        monkeypatch.setattr(gc, "set_threshold", lambda *args: calls.append(args) or None)

        services_module.AppRuntimeServices._setup_gc_tuning()
        assert calls[0] == (2000, 15, 15)


# --------------------------------------------------------------------------- #
# WebCommandQueue – detached update state
# --------------------------------------------------------------------------- #


class TestDetachedUpdateState:
    """The detached installer publishes progress to a status file that
    ``get_update_status`` surfaces over the frozen in-memory status."""

    def _point_at(self, monkeypatch: pytest.MonkeyPatch, path: Any) -> None:
        monkeypatch.setattr(services_module, "_DETACHED_UPDATE_STATE_FILE", str(path))

    def test_file_status_overrides_in_memory(self, monkeypatch, tmp_path) -> None:
        self._point_at(monkeypatch, tmp_path / "u.json")
        q = services_module.WebCommandQueue()
        q.set_update_status("restarting", message="frozen")
        (tmp_path / "u.json").write_text('{"state":"failed","message":"boom","error":"E: held"}')
        st = q.get_update_status()
        assert st["state"] == "failed"
        assert st["error"] == "E: held"

    def test_falls_back_to_memory_when_no_file(self, monkeypatch, tmp_path) -> None:
        self._point_at(monkeypatch, tmp_path / "missing.json")
        q = services_module.WebCommandQueue()
        q.set_update_status("running", message="installing")
        assert q.get_update_status()["state"] == "running"

    def test_restarting_without_file_uses_memory(self, monkeypatch, tmp_path) -> None:
        # In-memory ``restarting`` but no detached file yet → in-memory wins.
        self._point_at(monkeypatch, tmp_path / "missing.json")
        q = services_module.WebCommandQueue()
        q.set_update_status("restarting", message="installing")
        assert q.get_update_status()["state"] == "restarting"

    def test_stale_file_ignored_when_not_restarting(self, monkeypatch, tmp_path) -> None:
        # A leftover terminal file must not shadow a fresh non-restarting status.
        p = tmp_path / "u.json"
        self._point_at(monkeypatch, p)
        q = services_module.WebCommandQueue()
        p.write_text('{"state":"failed","message":"old","error":"stale"}')
        q.set_update_status("running", message="fresh")
        assert q.get_update_status()["state"] == "running"

    def test_read_ignores_invalid_or_shapeless(self, monkeypatch, tmp_path) -> None:
        p = tmp_path / "u.json"
        self._point_at(monkeypatch, p)
        p.write_text("not json")
        assert services_module._read_detached_update_state() is None
        p.write_text('["a","list"]')
        assert services_module._read_detached_update_state() is None
        p.write_text('{"message":"no state key"}')
        assert services_module._read_detached_update_state() is None

    def test_clear_removes_file_and_tolerates_absence(self, monkeypatch, tmp_path) -> None:
        p = tmp_path / "u.json"
        self._point_at(monkeypatch, p)
        p.write_text('{"state":"failed"}')
        services_module.clear_detached_update_state()
        assert not p.exists()
        services_module.clear_detached_update_state()  # no raise when already gone

    def test_queueing_an_update_clears_stale_file(self, monkeypatch, tmp_path) -> None:
        p = tmp_path / "u.json"
        self._point_at(monkeypatch, p)
        q = services_module.WebCommandQueue()
        p.write_text('{"state":"failed","message":"old"}')
        assert q.request_local_update("openfollow", deb_path="/tmp/openfollow-update-x.deb") is True
        assert not p.exists()

    def test_queued_update_unshadows_restarting_status(self, monkeypatch, tmp_path) -> None:
        # Clearing the stale detached file on queue means a live
        # ``restarting`` status is no longer shadowed by a prior run's
        # terminal result in ``get_update_status``.
        p = tmp_path / "u.json"
        self._point_at(monkeypatch, p)
        q = services_module.WebCommandQueue()
        p.write_text('{"state":"failed","message":"old deb run","error":"boom"}')
        assert q.request_deb_update("openfollow") is True
        assert not p.exists()
        q.set_update_status("restarting", message="deb restart")
        assert q.get_update_status() == {
            "state": "restarting",
            "message": "deb restart",
            "error": "",
        }

    def test_a_failed_install_is_still_reported_after_the_restart(self, monkeypatch, tmp_path) -> None:
        # The installer restarts the station after a failed install; reading
        # ``idle`` there, the updater dialog announced the update as complete.
        p = tmp_path / "u.json"
        self._point_at(monkeypatch, p)
        p.write_text('{"state":"failed","message":"Update failed.","error":"E: dpkg error","ts":1}')
        q = services_module.WebCommandQueue()
        assert q.get_update_status() == {"state": "failed", "message": "Update failed.", "error": "E: dpkg error"}
        assert not p.exists()
        assert q.request_local_update("openfollow", deb_path="/tmp/openfollow-update-x.deb") is True

    @pytest.mark.parametrize("state", ["running", "restarting", "queued", "idle"])
    def test_any_other_state_found_at_startup_reads_idle(self, monkeypatch, tmp_path, state: str) -> None:
        p = tmp_path / "u.json"
        self._point_at(monkeypatch, p)
        p.write_text(json.dumps({"state": state, "message": "m", "error": "e"}))
        assert services_module.WebCommandQueue().get_update_status() == {"state": "idle", "message": "", "error": ""}


class TestWhatsNewPending:
    """The first start after an in-app update opens What's new; no other start does."""

    def _station(self, monkeypatch, tmp_path, *, state: str | None, seen: str | None = None) -> tuple[Any, Any]:
        state_file = tmp_path / "update-state.json"
        seen_file = tmp_path / "whats-new-seen"
        monkeypatch.setattr(services_module, "_DETACHED_UPDATE_STATE_FILE", str(state_file))
        monkeypatch.setattr(services_module, "_WHATS_NEW_SEEN_FILE", str(seen_file))
        monkeypatch.setattr(openfollow, "__version__", "0.4.4")
        if state is not None:
            state_file.write_text(json.dumps({"state": state, "message": "", "error": ""}))
        if seen is not None:
            seen_file.write_text(seen)
        return state_file, seen_file

    @pytest.mark.parametrize("state", ["running", "restarting"])
    def test_a_start_by_the_installer_opens_it(self, monkeypatch, tmp_path, state: str) -> None:
        state_file, _ = self._station(monkeypatch, tmp_path, state=state)
        assert services_module.WebCommandQueue().whats_new_pending()
        assert not state_file.exists()

    @pytest.mark.parametrize("state", [None, "failed", "idle", "queued"])
    def test_any_other_start_does_not(self, monkeypatch, tmp_path, state: str | None) -> None:
        self._station(monkeypatch, tmp_path, state=state)
        assert not services_module.WebCommandQueue().whats_new_pending()

    def test_a_release_already_seen_stays_closed(self, monkeypatch, tmp_path) -> None:
        self._station(monkeypatch, tmp_path, state="restarting", seen="0.4.4")
        assert not services_module.WebCommandQueue().whats_new_pending()

    def test_an_older_release_seen_does_not_close_this_one(self, monkeypatch, tmp_path) -> None:
        self._station(monkeypatch, tmp_path, state="restarting", seen="0.4.3")
        assert services_module.WebCommandQueue().whats_new_pending()

    def test_an_unreadable_seen_record_counts_as_unseen(self, monkeypatch, tmp_path) -> None:
        _, seen_file = self._station(monkeypatch, tmp_path, state="running")
        seen_file.mkdir()
        assert services_module.WebCommandQueue().whats_new_pending()

    def test_dismissing_it_survives_the_installer_rewriting_its_state(self, monkeypatch, tmp_path) -> None:
        # The installer can write ``restarting`` after this version cleared the
        # file, so the next start finds the same install again.
        state_file, seen_file = self._station(monkeypatch, tmp_path, state="running")
        q = services_module.WebCommandQueue()
        q.dismiss_whats_new("0.4.4")
        assert not q.whats_new_pending()
        assert seen_file.read_text() == "0.4.4"
        state_file.write_text(json.dumps({"state": "restarting", "message": "", "error": ""}))
        assert not services_module.WebCommandQueue().whats_new_pending()

    def test_dismissing_when_nothing_is_open_records_nothing(self, monkeypatch, tmp_path) -> None:
        _, seen_file = self._station(monkeypatch, tmp_path, state=None)
        services_module.WebCommandQueue().dismiss_whats_new("0.4.4")
        assert not seen_file.exists()

    def test_an_unwritable_seen_record_still_closes_it(self, monkeypatch, tmp_path, caplog) -> None:
        self._station(monkeypatch, tmp_path, state="running")
        monkeypatch.setattr(services_module, "_WHATS_NEW_SEEN_FILE", str(tmp_path / "absent-dir" / "seen"))
        q = services_module.WebCommandQueue()
        with caplog.at_level("WARNING", logger=services_module.__name__):
            q.dismiss_whats_new("0.4.4")
        assert not q.whats_new_pending()
        assert "What's new was seen" in caplog.text


class TestConsumeUpdateRequestedEmpty:
    def test_flag_set_but_payload_missing_returns_none(self) -> None:
        """Defensive: the event flag being set while ``_update_request`` is
        None means the flag was cleared concurrently.  ``consume_update_requested``
        must not return an empty dict – it must return None so the caller
        treats it as "no pending request".
        """
        q = services_module.WebCommandQueue()
        q._update_requested.set()
        q._update_request = None
        assert q.consume_update_requested() is None


# --------------------------------------------------------------------------- #
# WebCommandQueue – .deb update request
# --------------------------------------------------------------------------- #


class TestRequestDebUpdate:
    """request_deb_update queues a deb-kind update and respects the
    in-progress guard."""

    def test_queues_and_sets_status(self) -> None:
        q = services_module.WebCommandQueue()
        accepted = q.request_deb_update(service_name="openfollow")
        assert accepted is True
        assert q.get_update_status()["state"] == "queued"

    def test_stored_request_has_deb_kind(self) -> None:
        q = services_module.WebCommandQueue()
        q.request_deb_update(service_name="openfollow")
        payload = q.consume_update_requested()
        assert payload is not None
        assert payload["kind"] == "deb"
        assert payload["service_name"] == "openfollow"

    def test_falls_back_to_openfollow_when_service_name_empty(self) -> None:
        q = services_module.WebCommandQueue()
        q.request_deb_update(service_name="")
        payload = q.consume_update_requested()
        assert payload is not None
        assert payload["service_name"] == "openfollow"

    def test_rejected_while_running(self) -> None:
        q = services_module.WebCommandQueue()
        q.set_update_status("running", message="...")
        assert q.request_deb_update(service_name="openfollow") is False

    def test_rejected_while_queued(self) -> None:
        q = services_module.WebCommandQueue()
        q.request_deb_update(service_name="openfollow")
        # Second request must be refused.
        assert q.request_deb_update(service_name="openfollow") is False

    def test_rejected_while_restarting(self) -> None:
        q = services_module.WebCommandQueue()
        q.set_update_status("restarting", message="...")
        assert q.request_deb_update(service_name="openfollow") is False

    def test_accepted_after_idle(self) -> None:
        q = services_module.WebCommandQueue()
        q.set_update_status("idle")
        assert q.request_deb_update(service_name="openfollow") is True


# --------------------------------------------------------------------------- #
# WebCommandQueue – detection install/uninstall job state
# --------------------------------------------------------------------------- #


class TestDetectionInstallStatus:
    """The detection install/uninstall workflow lives on the queue
    so the polling endpoint can read it without coupling the route
    to a route-local lock. These tests pin the contract the routes
    + template depend on."""

    def test_initial_state_is_idle(self) -> None:
        q = services_module.WebCommandQueue()
        snap = q.get_detection_install_status()
        assert snap == {
            "state": "idle",
            "extra": "",
            "action": "",
            "message": "",
            "tail": "",
        }

    def test_try_claim_transitions_to_running(self) -> None:
        q = services_module.WebCommandQueue()
        ok = q.try_claim_detection_install(
            action="install",
            extra="detection",
            message="Installing...",
        )
        assert ok is True
        snap = q.get_detection_install_status()
        assert snap["state"] == "running"
        assert snap["action"] == "install"
        assert snap["extra"] == "detection"
        assert snap["message"] == "Installing..."

    def test_concurrent_claim_returns_false(self) -> None:
        q = services_module.WebCommandQueue()
        assert q.try_claim_detection_install(action="install", extra="detection") is True
        assert q.try_claim_detection_install(action="install", extra="detection") is False

    def test_set_status_preserves_extra_and_action_when_unspecified(self) -> None:
        q = services_module.WebCommandQueue()
        q.try_claim_detection_install(action="install", extra="detection")
        q.set_detection_install_status(
            state="success",
            message="Installed `detection`.",
            tail="ok",
        )
        snap = q.get_detection_install_status()
        assert snap["state"] == "success"
        assert snap["extra"] == "detection"
        assert snap["action"] == "install"
        assert snap["tail"] == "ok"

    def test_set_status_idle_releases_slot(self) -> None:
        q = services_module.WebCommandQueue()
        q.try_claim_detection_install(action="install", extra="detection")
        q.set_detection_install_status(state="idle")
        assert q.try_claim_detection_install(action="uninstall", extra="detection") is True

    def test_set_status_idle_clears_extra_and_action(self) -> None:
        q = services_module.WebCommandQueue()
        q.try_claim_detection_install(action="install", extra="detection")
        q.set_detection_install_status(state="success", message="ok")
        # Sanity: the success snapshot inherits the running job's ids.
        snap = q.get_detection_install_status()
        assert snap["extra"] == "detection"
        assert snap["action"] == "install"

        # Polling-endpoint dismissal: state="idle" with no overrides.
        q.set_detection_install_status(state="idle", message="", tail="")
        snap = q.get_detection_install_status()
        assert snap["state"] == "idle"
        assert snap["extra"] == ""
        assert snap["action"] == ""

    def test_set_status_explicit_extra_action_overrides(self) -> None:
        """Callers that want to override the slot's extra/action
        (e.g. tests setting up a specific scenario) can do so
        explicitly. Without explicit values, the slot's recorded
        ones survive."""
        q = services_module.WebCommandQueue()
        q.try_claim_detection_install(action="install", extra="detection")
        q.set_detection_install_status(
            state="error",
            extra="other",
            action="uninstall",
            message="boom",
        )
        snap = q.get_detection_install_status()
        assert snap["extra"] == "other"
        assert snap["action"] == "uninstall"


# --------------------------------------------------------------------------- #
# Live config-apply orchestrators
# --------------------------------------------------------------------------- #


class TestApplyOtpOutputChange:
    """Four-state matrix: (currently_running × new_enabled)."""

    @pytest.fixture(autouse=True)
    def _stub_resolve_plane_source_ip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Keep the forward-restart iface→IP resolution hermetic.

        Stubs the resolver the OTP path actually calls – stubbing
        ``resolve_source_ip`` instead left these tests resolving a real host
        address and opening a real UDP socket.
        """
        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils,
            "resolve_plane_source_ip",
            lambda pin, station="": ("", "none"),
        )

    def _enabled_cfg(self, **overrides: Any) -> OtpOutputConfig:
        defaults = {
            "enabled": True,
            "system_number": 1,
            "port": 5568,
            "source_iface": "",
            "priority": 100,
        }
        defaults.update(overrides)
        return OtpOutputConfig(**defaults)

    def test_on_to_on_calls_restart_with_new_fields(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        services._app._otp_server = _FakeOtpServer()
        new_cfg = self._enabled_cfg(priority=200, port=5570)

        services.apply_otp_output_change(new_cfg)

        srv = services._app._otp_server
        assert isinstance(srv, _FakeOtpServer)
        assert len(srv.restart_calls) == 1
        kwargs = srv.restart_calls[0]
        assert kwargs["priority"] == 200
        assert kwargs["port"] == 5570
        assert kwargs["system_name"] == services._app._config.psn_system_name
        # Multicast addresses are derived from system_number, not passed explicitly.
        # Restart kwargs must NOT include mcast_ip.
        assert "mcast_ip" not in kwargs

    @pytest.mark.parametrize(("pin", "station", "expected"), [("eth1", "eth0", "eth1"), ("", "eth0", "eth0")])
    def test_restart_names_the_interface_it_selects(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, pin: str, station: str, expected: str
    ) -> None:
        """A blank pin follows the station interface, and the name goes with the address."""
        import openfollow.net_utils as net_utils_module

        monkeypatch.setattr(net_utils_module, "resolve_plane_source_ip", _REAL_RESOLVE_PLANE_SOURCE_IP)
        monkeypatch.setattr(net_utils_module, "get_iface_ipv4", {"eth0": "10.0.0.5", "eth1": "10.0.1.5"}.get)
        services._app._config.psn_source_iface = station
        services._app._otp_server = _FakeOtpServer()

        services.apply_otp_output_change(self._enabled_cfg(source_iface=pin, port=5570))

        srv = services._app._otp_server
        assert isinstance(srv, _FakeOtpServer)
        assert srv.restart_calls[0]["source_iface"] == expected
        assert srv.restart_calls[0]["source_ip"] == {"eth0": "10.0.0.5", "eth1": "10.0.1.5"}[expected]

    def test_on_to_off_stops_and_drops_reference(self, services: AppRuntimeServices) -> None:
        old = _FakeOtpServer()
        services._app._otp_server = old
        new_cfg = self._enabled_cfg(enabled=False)

        services.apply_otp_output_change(new_cfg)

        assert old.stopped is True
        assert services._app._otp_server is None

    def test_off_to_on_runs_full_init_otp(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> None:
        services._app._otp_server = None
        services._app._server = _FakePsnServer()
        services._app._controlled_ids = []
        services._app._config = replace(
            services._app._config,
            otp_output=self._enabled_cfg(),
        )
        monkeypatch.setattr(services_module, "OtpServer", _FakeOtpServer)

        services.apply_otp_output_change(self._enabled_cfg())

        assert services._app._otp_server is not None
        assert services._app._otp_server.started is True

    def test_off_to_on_raises_when_the_socket_will_not_open(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The dispatcher needs the failure to revert on."""
        services._app._otp_server = None
        services._app._server = _FakePsnServer()
        services._app._controlled_ids = []
        services._app._config = replace(
            services._app._config,
            otp_output=self._enabled_cfg(),
        )
        monkeypatch.setattr(services_module, "OtpServer", _RefusingOtpServer)

        with pytest.raises(OSError, match="failed to open multicast socket"):
            services.apply_otp_output_change(self._enabled_cfg())

        # Dropped, so the next reload starts fresh.
        assert services._app._otp_server is None

    def test_boot_keeps_a_server_whose_socket_will_not_open(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """At startup the server retries the open itself; raising would leave OTP off until a restart."""
        services._app._otp_server = None
        services._app._server = _FakePsnServer()
        services._app._controlled_ids = []
        services._app._config = replace(services._app._config, otp_output=self._enabled_cfg())
        monkeypatch.setattr(services_module, "OtpServer", _RefusingOtpServer)

        services.init_otp()

        assert isinstance(services._app._otp_server, _RefusingOtpServer)

    def test_off_to_off_is_noop(self, services: AppRuntimeServices) -> None:
        services._app._otp_server = None
        new_cfg = OtpOutputConfig(enabled=False)

        services.apply_otp_output_change(new_cfg)

        assert services._app._otp_server is None

    def test_on_to_on_failure_rolls_back_to_prior_config(self, services: AppRuntimeServices) -> None:
        prior_kwargs = {
            "system_name": "OldName",
            "system_number": 7,
            "mcast_ip": "239.159.99.99",
            "port": 4000,
            "source_ip": "10.0.0.5",
            "priority": 50,
        }
        server = _FakeOtpServer(**prior_kwargs)

        # Make the first ``restart`` call (with new cfg) raise; let
        # subsequent calls succeed so the rollback can complete.
        first_raised: list[bool] = [False]
        original_restart = server.restart

        def _restart_raising_first(**kwargs: Any) -> None:
            if not first_raised[0]:
                first_raised[0] = True
                raise OSError("simulated bind failure on new cfg")
            original_restart(**kwargs)

        server.restart = _restart_raising_first  # type: ignore[method-assign]

        services._app._otp_server = server
        new_cfg = self._enabled_cfg(system_number=99, port=5999, priority=200)

        with pytest.raises(OSError):
            services.apply_otp_output_change(new_cfg)

        # Forward attempt happened (raised), then a rollback restart
        # with the captured prior kwargs landed and updated the
        # server back to its old otp_output fields.
        assert first_raised[0] is True
        assert server._system_number == 7
        assert server._port == 4000
        assert server._priority == 50
        # Rollback-success keeps the server alive on prior config, so the
        # orchestrator must not null the reference.
        assert services._app._otp_server is server
        # ``system_name`` is owned by ``psn_system_name``, not by ``otp_output``.
        # Rollback must preserve it to avoid undoing unrelated changes.
        assert server._system_name == services._app._config.psn_system_name
        assert server._system_name != "OldName"

    def test_on_to_on_rollback_failure_logs_reraises_and_clears_reference(
        self,
        services: AppRuntimeServices,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """If rollback restart also raises, re-raise the original exception
        and null the reference since the server is dead."""
        server = _FakeOtpServer(system_number=7)

        def _always_raise(**kwargs: Any) -> None:
            raise OSError(f"primary failure with {kwargs.get('system_number')!r}")

        server.restart = _always_raise  # type: ignore[method-assign]

        services._app._otp_server = server
        new_cfg = self._enabled_cfg(system_number=99)

        with caplog.at_level("ERROR", logger="openfollow.services"):
            with pytest.raises(OSError, match="primary failure with 99"):
                services.apply_otp_output_change(new_cfg)

        assert any("OTP server rollback" in r.message for r in caplog.records)
        assert services._app._otp_server is None


class TestApplyRttrpmOutputChange:
    """Four-state matrix mirrors OTP."""

    def _enabled_cfg(self, **overrides: Any) -> RttrpmOutputConfig:
        defaults: dict[str, Any] = {
            "enabled": True,
            "host": "203.0.113.50",
            "port": 24601,
            "fps": 30,
            "context": 0,
        }
        defaults.update(overrides)
        return RttrpmOutputConfig(**defaults)

    def test_on_to_on_calls_restart_with_new_fields(self, services: AppRuntimeServices) -> None:
        services._app._rttrpm_server = _FakeRttrpmServer()
        new_cfg = self._enabled_cfg(host="10.0.0.5", fps=60)

        services.apply_rttrpm_output_change(new_cfg)

        srv = services._app._rttrpm_server
        assert isinstance(srv, _FakeRttrpmServer)
        assert len(srv.restart_calls) == 1
        kwargs = srv.restart_calls[0]
        assert kwargs["host"] == "10.0.0.5"
        assert kwargs["fps"] == 60.0
        assert kwargs["context"] == 0

    def test_on_to_off_stops_and_drops_reference(self, services: AppRuntimeServices) -> None:
        old = _FakeRttrpmServer()
        services._app._rttrpm_server = old
        new_cfg = self._enabled_cfg(enabled=False)

        services.apply_rttrpm_output_change(new_cfg)

        assert old.stopped is True
        assert services._app._rttrpm_server is None

    def test_off_to_on_runs_full_init_rttrpm(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        services._app._rttrpm_server = None
        services._app._server = _FakePsnServer()
        services._app._controlled_ids = []
        services._app._config = replace(
            services._app._config,
            rttrpm_output=self._enabled_cfg(),
        )
        monkeypatch.setattr(services_module, "RttrpmServer", _FakeRttrpmServer)

        services.apply_rttrpm_output_change(self._enabled_cfg())

        assert services._app._rttrpm_server is not None
        assert services._app._rttrpm_server.started is True

    def test_off_to_off_is_noop(self, services: AppRuntimeServices) -> None:
        services._app._rttrpm_server = None
        new_cfg = RttrpmOutputConfig(enabled=False)

        services.apply_rttrpm_output_change(new_cfg)

        assert services._app._rttrpm_server is None

    def test_on_to_on_failure_rolls_back_to_prior_config(self, services: AppRuntimeServices) -> None:
        """Mirror of OTP transactional rollback for RTTrPM."""
        prior_kwargs = {"host": "10.0.0.5", "port": 24601, "fps": 30, "context": 7}
        server = _FakeRttrpmServer(**prior_kwargs)

        first_raised: list[bool] = [False]
        original_restart = server.restart

        def _restart_raising_first(**kwargs: Any) -> None:
            if not first_raised[0]:
                first_raised[0] = True
                raise OSError("simulated failure on new cfg")
            original_restart(**kwargs)

        server.restart = _restart_raising_first  # type: ignore[method-assign]

        services._app._rttrpm_server = server
        new_cfg = self._enabled_cfg(host="192.168.1.5", port=9999, fps=60, context=99)

        with pytest.raises(OSError):
            services.apply_rttrpm_output_change(new_cfg)

        assert first_raised[0] is True
        # Rollback restored prior fields.
        assert server._host == "10.0.0.5"
        assert server._port == 24601
        assert server._fps == 30.0
        assert server._context == 7
        # Rollback-success preserves the running server; orchestrator
        # must not null its reference.
        assert services._app._rttrpm_server is server

    def test_on_to_on_rollback_failure_logs_reraises_and_clears_reference(
        self,
        services: AppRuntimeServices,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """If rollback restart also raises, re-raise the original
        exception and null the reference since the server is dead."""
        server = _FakeRttrpmServer(host="10.0.0.5")

        def _always_raise(**kwargs: Any) -> None:
            raise OSError(f"primary failure with host={kwargs.get('host')!r}")

        server.restart = _always_raise  # type: ignore[method-assign]

        services._app._rttrpm_server = server
        new_cfg = self._enabled_cfg(host="192.168.1.5")

        with caplog.at_level("ERROR", logger="openfollow.services"):
            with pytest.raises(OSError, match="primary failure with host"):
                services.apply_rttrpm_output_change(new_cfg)

        assert any("RTTrPM server rollback" in r.message for r in caplog.records)
        assert services._app._rttrpm_server is None

    @staticmethod
    def _ifaces(monkeypatch: pytest.MonkeyPatch, table: dict[str, str]) -> None:
        import openfollow.net_egress as net_egress_module

        monkeypatch.setattr(net_egress_module, "get_iface_ipv4", lambda iface: table.get(iface, ""))

    def test_on_to_on_restarts_on_the_pinned_interface(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._ifaces(monkeypatch, {"eth1": "198.51.100.10"})
        services._app._rttrpm_server = _FakeRttrpmServer()
        services.apply_rttrpm_output_change(self._enabled_cfg(source_iface="eth1"))
        assert services._app._rttrpm_server.restart_calls[0]["egress"] == Egress("eth1", "198.51.100.10")

    def test_a_blank_pin_follows_the_station_and_an_unset_station_is_left_to_the_os(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._ifaces(monkeypatch, {"eth0": "192.0.2.10"})
        server = _FakeRttrpmServer()
        services._app._rttrpm_server = server
        services._app._config.psn_source_iface = "eth0"
        services.apply_rttrpm_output_change(self._enabled_cfg())
        services._app._config.psn_source_iface = ""
        services.apply_rttrpm_output_change(self._enabled_cfg())
        assert [call["egress"] for call in server.restart_calls] == [Egress("eth0", "192.0.2.10"), None]

    @pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.53", "localhost"])
    def test_a_loopback_target_is_never_pinned(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, host: str
    ) -> None:
        """A socket pinned to a NIC cannot reach this box's loopback, and the
        default target is 127.0.0.1."""
        self._ifaces(monkeypatch, {"eth0": "192.0.2.10", "eth1": "198.51.100.10"})
        services._app._config.psn_source_iface = "eth0"
        server = _FakeRttrpmServer()
        services._app._rttrpm_server = server
        services.apply_rttrpm_output_change(self._enabled_cfg(host=host))
        services.apply_rttrpm_output_change(self._enabled_cfg(host=host, source_iface="eth1"))
        services.apply_rttrpm_output_change(self._enabled_cfg(host=host, source_iface="eth9"))
        assert [call["egress"] for call in server.restart_calls] == [None, None, None]
        assert server.stopped is False

    def test_init_sends_to_a_loopback_target_unpinned(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._ifaces(monkeypatch, {"eth0": "192.0.2.10"})
        services._app._config.psn_source_iface = "eth0"
        services._app._config = replace(services._app._config, rttrpm_output=self._enabled_cfg(host="127.0.0.1"))
        services._app._server = _FakePsnServer()
        monkeypatch.setattr(services_module, "RttrpmServer", _FakeRttrpmServer)
        services.init_rttrpm()
        assert services._app._rttrpm_server.started is True
        assert services._app._rttrpm_server._egress is None

    def test_a_failed_restart_rolls_back_to_the_prior_interface(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._ifaces(monkeypatch, {"eth0": "192.0.2.10", "eth1": "198.51.100.10"})
        prior = Egress("eth0", "192.0.2.10")
        server = _FakeRttrpmServer(egress=prior)
        original_restart = server.restart
        attempts: list[dict[str, Any]] = []

        def _refuse_the_first(**kwargs: Any) -> None:
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise OSError("pin refused")
            original_restart(**kwargs)

        server.restart = _refuse_the_first  # type: ignore[method-assign]
        services._app._rttrpm_server = server
        with pytest.raises(OSError, match="pin refused"):
            services.apply_rttrpm_output_change(self._enabled_cfg(source_iface="eth1"))
        assert attempts[1]["egress"] == prior
        assert server._egress == prior

    def test_a_pin_without_an_address_stops_rather_than_moving(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._ifaces(monkeypatch, {"eth0": "192.0.2.10"})
        server = _FakeRttrpmServer(egress=Egress("eth0", "192.0.2.10"))
        services._app._rttrpm_server = server
        services.apply_rttrpm_output_change(self._enabled_cfg(source_iface="eth9"))
        assert server.stopped is True
        assert server.restart_calls == []
        # Kept, so the observer can restart it when eth9 gets an address.
        assert services._app._rttrpm_server is server

    def test_off_to_on_with_a_refused_pin_raises_and_drops_the_server(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live enable must see a refused pin fail, or the dispatcher never reverts the config."""
        self._ifaces(monkeypatch, {"eth1": "198.51.100.10"})
        monkeypatch.setattr(services_module, "RttrpmServer", _RefusingRttrpmServer)
        services._app._rttrpm_server = None
        services._app._server = _FakePsnServer()
        services._app._controlled_ids = []
        cfg = self._enabled_cfg(source_iface="eth1")
        services._app._config = replace(services._app._config, network_mode="advanced", rttrpm_output=cfg)
        with pytest.raises(OSError, match="pinned to eth1"):
            services.apply_rttrpm_output_change(cfg)
        assert services._app._rttrpm_server is None

    def test_boot_keeps_a_server_whose_pin_is_refused(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """At startup the send loop retries the pin; raising would leave RTTrPM off until a restart."""
        self._ifaces(monkeypatch, {"eth1": "198.51.100.10"})
        monkeypatch.setattr(services_module, "RttrpmServer", _RefusingRttrpmServer)
        services._app._rttrpm_server = None
        services._app._server = _FakePsnServer()
        services._app._controlled_ids = []
        services._app._config = replace(services._app._config, rttrpm_output=self._enabled_cfg(source_iface="eth1"))

        services.init_rttrpm()

        assert isinstance(services._app._rttrpm_server, _RefusingRttrpmServer)

    def test_init_does_not_start_on_a_pinned_interface_without_an_address(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._ifaces(monkeypatch, {})
        monkeypatch.setattr(services_module, "RttrpmServer", _FakeRttrpmServer)
        services._app._rttrpm_server = None
        services._app._config = replace(
            services._app._config, network_mode="advanced", rttrpm_output=self._enabled_cfg(source_iface="eth9")
        )
        services.init_rttrpm()
        assert services._app._rttrpm_server is None


# Eos OSC output (init_eos / apply_eos_output_change) was removed; the unified
# OscService + the configurable transmitter system supersede it. Tests for the
# new OSC service live in test_osc_service.py / test_osc_template.py.

# --------------------------------------------------------------------------- #
# init_osc_transmitters / apply_osc_transmitters_change
# --------------------------------------------------------------------------- #


class TestInitOscTransmitters:
    def test_creates_manager_and_starts_scheduler(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """``init_osc_transmitters`` constructs the manager, hands it
        the runtime config, and starts the scheduler thread. After
        initialisation, the field is non-None and the manager is alive."""
        from openfollow.configuration import (
            OscTransmitterConfig,
            OscTransmittersConfig,
        )

        services._app._config = replace(
            services._app._config,
            osc_transmitters=OscTransmittersConfig(
                transmitters=[
                    OscTransmitterConfig(id="row-a", destination_id="d1"),
                ]
            ),
        )
        services.init_osc_transmitters()
        try:
            manager = services._osc_transmitter_manager
            assert manager is not None
            assert manager.row_ids() == ["row-a"]
            assert manager._thread is not None
            assert manager._thread.is_alive()
        finally:
            if services._osc_transmitter_manager is not None:
                services._osc_transmitter_manager.stop()

    def test_marker_provider_uses_psn_server(
        self,
        services: AppRuntimeServices,
    ) -> None:
        psn = _FakePsnServer()
        psn.add_marker(7, "T7")
        services._app._server = psn
        marker = services._marker_provider(7)
        assert marker is not None
        assert services._marker_provider(99) is None

    def test_psn_source_advisory_reads_app_degraded_state(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """The web provider mirrors the app's degraded-state surface for
        rendering the PSN interface unavailability advisory."""
        services._app._psn_source_status = "primary"
        services._app._psn_source_banner = "iface gone – using 10.0.0.5"
        services._app._psn_source_resolved_ip = "10.0.0.5"
        assert services._psn_source_advisory() == {
            "status": "primary",
            "banner": "iface gone – using 10.0.0.5",
            "resolved_ip": "10.0.0.5",
        }

    def test_psn_source_advisory_empty_when_unset(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Nothing pinned / pin honoured → all-empty advisory (no banner),
        so the normal case renders no notice."""
        assert services._psn_source_advisory() == {
            "status": "",
            "banner": "",
            "resolved_ip": "",
        }

    def test_grid_provider_reads_live_config(
        self,
        services: AppRuntimeServices,
    ) -> None:
        from openfollow.configuration import GridConfig

        services._app._config = replace(
            services._app._config,
            grid=GridConfig(width=12.0, depth=4.0, x_offset=-1.5, y_offset=2.0),
        )
        grid = services._grid_provider()
        assert (grid.width, grid.depth, grid.max_height, grid.z_offset) == (12.0, 4.0, 0.0, 0.0)
        assert (grid.x_offset, grid.y_offset) == (-1.5, 2.0)

    def test_adm_osc_covers_the_default_grid_from_edge_to_edge(self, services: AppRuntimeServices) -> None:
        """The built-in template through the real provider: downstage edge -1, centre 0, upstage edge +1."""
        from openfollow.configuration import GridConfig
        from openfollow.osc.template import RenderContext, builtin_by_id, compile_template, osc_arg_for

        services._app._config = replace(services._app._config, grid=GridConfig())
        grid = services._grid_provider()
        template = builtin_by_id("adm-osc")
        assert template is not None
        sent = []
        for y in (0.0, 1.5, 3.0, 4.5, 6.0):
            rc = RenderContext(
                pos_m=(2.5, y, 0.0),
                grid_w=grid.width,
                grid_d=grid.depth,
                grid_h=grid.max_height,
                z_offset=grid.z_offset,
                grid_x_offset=grid.x_offset,
                grid_y_offset=grid.y_offset,
                marker_id=1,
            )
            sent.append([osc_arg_for(compile_template(arg), rc)[1] for arg in template.args[:2]])
        assert sent == [[0.5, -1.0], [0.5, -0.5], [0.5, 0.0], [0.5, 0.5], [0.5, 1.0]]

    def test_grid_provider_includes_max_height_and_z_offset(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Operator-set ``max_height`` and ``z_offset`` flow into the
        provider tuple for render context."""
        from openfollow.configuration import GridConfig

        services._app._config = replace(
            services._app._config,
            grid=GridConfig(width=10.0, depth=6.0, z_offset=0.5, max_height=4.0),
        )
        grid = services._grid_provider()
        assert (grid.max_height, grid.z_offset) == (4.0, 0.5)

    def test_fader_provider_returns_value_for_valid_index(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Provider closure proxies through to :class:`VirtualFaderBus.value`
        for in-range indices."""
        for idx in range(1, 9):
            assert services._fader_provider(idx) == 0.0

    def test_fader_provider_returns_none_for_out_of_range_index(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Out-of-range indices (operator referenced ``[fader:9]`` on
        the eight-fader bus) return ``None``; the renderer turns that
        into a ring-buffer skip with the actionable message."""
        assert services._fader_provider(0) is None
        assert services._fader_provider(9) is None
        assert services._fader_provider(-1) is None

    def test_marker_fader_provider_proxies_bus(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """The ``[markerfader]`` provider proxies
        :meth:`VirtualFaderBus.marker_fader_value`: an unprovisioned
        marker → ``None``; a provisioned one → its 0..1 value."""
        assert services._marker_fader_provider(1) is None
        services._virtual_faders.provision_marker_faders(
            [1],
            default_value=0.5,
        )
        assert services._marker_fader_provider(1) == 0.5
        assert services._marker_fader_provider(99) is None

    def test_controller_marker_provider_none_when_input_manager_absent(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """The ``:cN`` provider tolerates ``_input_manager is None`` – the
        transmitter manager is built before the input manager, so a render
        before it exists must skip, not crash."""
        services._app._input_manager = None
        assert services._controller_marker_provider(0) is None

    def test_controller_marker_provider_delegates_to_input_manager(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """With an input manager present, the provider delegates to
        :meth:`InputManager.controller_marker_id`."""
        calls: list[int] = []

        def _controller_marker_id(idx: int) -> int | None:
            calls.append(idx)
            return 9 if idx == 0 else None

        services._app._input_manager = SimpleNamespace(
            controller_marker_id=_controller_marker_id,
        )
        assert services._controller_marker_provider(0) == 9
        assert services._controller_marker_provider(1) is None
        assert calls == [0, 1]

    def test_marker_fader_values_provider_snapshot(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Marker Faders snapshot includes one entry per controlled marker with a provisioned fader.
        ``name`` falls back to "" when not in the catalog; ``value`` is the bus's current 0..1 reading."""
        services._app._controlled_ids = [3, 7]
        services._virtual_faders.provision_marker_faders([3, 7])
        services._virtual_faders.set_marker_fader_from_velocity_delta(
            3,
            0.4,
        )
        snapshot = services._marker_fader_values_provider()
        # ``color`` surfaces the marker's catalog colour for the read-only Marker Fader strip tinting.
        app = services._app
        assert snapshot == [
            {"marker_id": 3, "name": "", "value": pytest.approx(0.4), "color": _resolve_marker_color(app, 3)},
            {"marker_id": 7, "name": "", "value": 0.0, "color": _resolve_marker_color(app, 7)},
        ]

    def test_marker_fader_values_provider_skips_unprovisioned(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """A controlled marker without a provisioned fader yet – the
        transient between a ``controlled_marker_ids`` edit and the
        re-provision – is skipped so the viz never shows a phantom row
        with a missing value."""
        services._app._controlled_ids = [3, 8]
        services._virtual_faders.provision_marker_faders([3])  # 8 absent
        snapshot = services._marker_fader_values_provider()
        assert [e["marker_id"] for e in snapshot] == [3]

    def test_midi_discovered_devices_provider_default_empty(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Without a real rtmidi backend, discovery returns an empty list."""
        assert services._midi_discovered_devices_provider() == []

    def test_midi_discovered_devices_provider_returns_dict_shape(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The provider bridges ``MidiSubsystem.discover()``'s typed
        :class:`DiscoveredDevice` shape to plain dicts the route /
        template layer consumes. The dict keys match the template's
        access pattern (``identifier`` / ``port_name`` / ``product``
        / ``serial``)."""
        from openfollow.input.midi import DiscoveredDevice

        monkeypatch.setattr(
            services._midi,
            "discover",
            lambda: [
                DiscoveredDevice(
                    serial=None,
                    port_name="MIDI Mix",
                    product="MIDI Mix",
                ),
                DiscoveredDevice(
                    serial="ABC123",
                    port_name="X-Touch",
                    product="X-Touch Mini",
                ),
                DiscoveredDevice(
                    serial=None,
                    port_name="Pad",
                    product="Pad",
                    usb_socket="usb:platform/x:1.4",
                ),
            ],
        )
        monkeypatch.setattr("openfollow.services.usb_host_paths", lambda: ("platform/a", "platform/x"))
        out = services._midi_discovered_devices_provider()
        assert out == [
            {
                "identifier": "port:MIDI Mix|MIDI Mix",
                "port_name": "MIDI Mix",
                "product": "MIDI Mix",
                "serial": None,
                "usb_socket": "",
                "usb_label": "",
            },
            {
                "identifier": "serial:ABC123|X-Touch",
                "port_name": "X-Touch",
                "product": "X-Touch Mini",
                "serial": "ABC123",
                "usb_socket": "",
                "usb_label": "",
            },
            {
                "identifier": "socket:usb:platform/x:1.4|Pad",
                "port_name": "Pad",
                "product": "Pad",
                "serial": None,
                "usb_socket": "usb:platform/x:1.4",
                "usb_label": "USB 2, port 1.4",
            },
        ]

    def test_midi_fader_values_provider_returns_full_snapshot(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Snapshot of eight MIDI faders with their index, value, and
        pickup state in the live-poll response format."""
        snapshot = services._midi_fader_values_provider()
        assert len(snapshot) == 8
        for idx, entry in enumerate(snapshot, start=1):
            assert entry["index"] == idx
            assert entry["value"] == 0.0
            assert entry["picked_up"] is True
            assert entry["show_on_display"] is False
            # ``name`` falls back to "Fader N" when the operator
            # hasn't set a custom name on a fresh config.
            assert entry["name"] == f"Fader {idx}"

    def test_init_syncs_hotkey_and_button_bindings_into_registry(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Hotkey and ControllerButton triggers claim their keys/buttons
        in the conflict registry for web UI warnings."""
        from openfollow.configuration import (
            ControllerButtonTrigger,
            HotkeyTrigger,
            OscTransmitterConfig,
            OscTransmittersConfig,
        )
        from openfollow.input.conflicts import InputBinding

        services._app._config = replace(
            services._app._config,
            osc_transmitters=OscTransmittersConfig(
                transmitters=[
                    OscTransmitterConfig(id="r1", trigger=HotkeyTrigger(key="r")),
                    OscTransmitterConfig(
                        id="r2",
                        trigger=ControllerButtonTrigger(button="A"),
                    ),
                    # Stream rows don't claim anything.
                    OscTransmitterConfig(id="r3"),
                ]
            ),
        )
        services.init_osc_transmitters()
        try:
            registry = services._conflict_registry
            assert InputBinding(
                kind="key",
                identifier="r",
            ) in registry.bindings_for("osc:hotkey")
            assert InputBinding(
                kind="controller_button",
                identifier="A",
            ) in registry.bindings_for("osc:controller_button")
        finally:
            if services._osc_transmitter_manager is not None:
                services._osc_transmitter_manager.stop()

    def test_init_skips_hotkey_with_empty_key(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """A Hotkey trigger with no key set is a half-configured row –
        don't claim an empty-string identifier (the registry would
        treat it as a real binding and surface bogus conflicts)."""
        from openfollow.configuration import (
            HotkeyTrigger,
            OscTransmitterConfig,
            OscTransmittersConfig,
        )

        services._app._config = replace(
            services._app._config,
            osc_transmitters=OscTransmittersConfig(
                transmitters=[
                    OscTransmitterConfig(id="r1", trigger=HotkeyTrigger(key="")),
                ]
            ),
        )
        services.init_osc_transmitters()
        try:
            assert services._conflict_registry.bindings_for("osc:hotkey") == []
        finally:
            if services._osc_transmitter_manager is not None:
                services._osc_transmitter_manager.stop()

    def test_init_skips_controller_button_with_empty_button(
        self,
        services: AppRuntimeServices,
    ) -> None:
        from openfollow.configuration import (
            ControllerButtonTrigger,
            OscTransmitterConfig,
            OscTransmittersConfig,
        )

        services._app._config = replace(
            services._app._config,
            osc_transmitters=OscTransmittersConfig(
                transmitters=[
                    OscTransmitterConfig(
                        id="r1",
                        trigger=ControllerButtonTrigger(button=""),
                    ),
                ]
            ),
        )
        services.init_osc_transmitters()
        try:
            assert (
                services._conflict_registry.bindings_for(
                    "osc:controller_button",
                )
                == []
            )
        finally:
            if services._osc_transmitter_manager is not None:
                services._osc_transmitter_manager.stop()


class TestApplyOscTransmittersChange:
    def test_uninitialised_manager_runs_init(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Two-state matrix: when the manager hasn't been built yet, the
        apply path delegates to ``init_osc_transmitters``."""
        from openfollow.configuration import OscTransmittersConfig

        assert services._osc_transmitter_manager is None
        new_cfg = OscTransmittersConfig(transmitters=[])
        services.apply_osc_transmitters_change(new_cfg)
        try:
            assert services._osc_transmitter_manager is not None
        finally:
            if services._osc_transmitter_manager is not None:
                services._osc_transmitter_manager.stop()

    def test_explicit_destinations_skip_app_config_fallback(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Passing an explicit destinations set bypasses the
        ``destinations is None`` fallback to the app's current set."""
        from openfollow.configuration import (
            OscDestinationConfig,
            OscDestinationsConfig,
            OscTransmittersConfig,
        )

        dests = OscDestinationsConfig(
            destinations=[OscDestinationConfig(id="d1", name="Console", host="10.0.0.5")],
        )
        services.apply_osc_transmitters_change(
            OscTransmittersConfig(transmitters=[]),
            destinations=dests,
        )
        try:
            assert services._osc_transmitter_manager is not None
        finally:
            if services._osc_transmitter_manager is not None:
                services._osc_transmitter_manager.stop()

    def test_reinit_reattaches_event_bus_when_input_manager_exists(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A hot-reload re-init (manager was None, rebuilt after the
        InputManager already ran) re-attaches the input event bus, so
        Hotkey / ControllerButton OSC rows keep dispatching rather than
        silently dying for the rest of the session."""
        from openfollow.configuration import OscTransmittersConfig
        from openfollow.osc import transmitter as transmitter_module

        monkeypatch.setattr(services_module, "InputManager", _FakeInputManager)
        services.init_input_manager()  # InputManager exists; manager still None
        assert services._osc_transmitter_manager is None

        attached: list[object] = []
        orig = transmitter_module.OscTransmitterManager.attach_event_bus

        def _spy(self: object, bus: object) -> None:
            attached.append(bus)
            orig(self, bus)  # type: ignore[arg-type]

        monkeypatch.setattr(transmitter_module.OscTransmitterManager, "attach_event_bus", _spy)

        services.apply_osc_transmitters_change(OscTransmittersConfig(transmitters=[]))
        try:
            assert attached, "event bus was not re-attached on re-init"
            assert attached[0] is services._app._input_manager.event_bus
        finally:
            if services._osc_transmitter_manager is not None:
                services._osc_transmitter_manager.stop()

    def test_existing_manager_restart_swaps_rows(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """When the manager already exists, the apply path keeps the
        scheduler thread alive and just swaps in the new rows."""
        from openfollow.configuration import (
            OscTransmitterConfig,
            OscTransmittersConfig,
        )

        services.init_osc_transmitters()
        try:
            manager = services._osc_transmitter_manager
            assert manager is not None
            scheduler_thread = manager._thread

            new_cfg = OscTransmittersConfig(
                transmitters=[
                    OscTransmitterConfig(id="r1"),
                    OscTransmitterConfig(id="r2"),
                ]
            )
            services.apply_osc_transmitters_change(new_cfg)
            # Same manager instance, same scheduler thread, new rows.
            assert services._osc_transmitter_manager is manager
            assert manager._thread is scheduler_thread
            assert sorted(manager.row_ids()) == ["r1", "r2"]
        finally:
            if services._osc_transmitter_manager is not None:
                services._osc_transmitter_manager.stop()

    def test_apply_resyncs_conflict_registry(
        self,
        services: AppRuntimeServices,
    ) -> None:
        from openfollow.configuration import (
            HotkeyTrigger,
            OscTransmitterConfig,
            OscTransmittersConfig,
        )
        from openfollow.input.conflicts import InputBinding

        # First config: row claims "r".
        services._app._config = replace(
            services._app._config,
            osc_transmitters=OscTransmittersConfig(
                transmitters=[
                    OscTransmitterConfig(id="r1", trigger=HotkeyTrigger(key="r")),
                ]
            ),
        )
        services.init_osc_transmitters()
        try:
            registry = services._conflict_registry
            assert InputBinding(
                kind="key",
                identifier="r",
            ) in registry.bindings_for("osc:hotkey")

            # Hot-reload: row now claims "t" instead.
            services._app._config = replace(
                services._app._config,
                osc_transmitters=OscTransmittersConfig(
                    transmitters=[
                        OscTransmitterConfig(
                            id="r1",
                            trigger=HotkeyTrigger(key="t"),
                        ),
                    ]
                ),
            )
            services.apply_osc_transmitters_change(
                services._app._config.osc_transmitters,
            )
            bindings = registry.bindings_for("osc:hotkey")
            # Old claim gone, new claim in.
            assert InputBinding(kind="key", identifier="r") not in bindings
            assert InputBinding(kind="key", identifier="t") in bindings
        finally:
            if services._osc_transmitter_manager is not None:
                services._osc_transmitter_manager.stop()


class TestApplyPsnSourceIpChange:
    def test_rebinds_both_psn_input_and_output(self, services: AppRuntimeServices) -> None:
        recv = _FakePsnReceiver()
        server = _FakePsnServer()
        services._app._psn_receiver = recv
        services._app._server = server

        services._app._config.psn_source_iface = "eth1"
        services.apply_psn_source_ip_change("192.168.1.5")

        assert recv.rebind_calls == ["192.168.1.5"]
        assert server.rebind_calls == ["192.168.1.5"]
        # The interface goes with the address, so both select it by index.
        assert recv.rebind_ifaces == ["eth1"]
        assert server.rebind_ifaces == ["eth1"]

    def test_a_failed_change_restores_the_old_interface_with_the_old_address(
        self, services: AppRuntimeServices
    ) -> None:
        class _RaisingServer(_FakePsnServer):
            def rebind(self, source_ip: str, **kwargs: Any) -> None:
                self.rebind_calls.append(source_ip)
                if len(self.rebind_calls) == 1:
                    raise OSError("bind failed")
                super().rebind(source_ip, **kwargs)

        recv = _FakePsnReceiver(source_ip="10.0.0.1", source_iface="eth0")
        server = _RaisingServer(source_ip="10.0.0.1")
        server._source_iface = "eth0"
        services._app._psn_receiver = recv
        services._app._server = server
        services._app._config.psn_source_iface = "eth1"

        with pytest.raises(OSError):
            services.apply_psn_source_ip_change("192.168.1.5")

        assert (recv._source_ip, recv._source_iface) == ("10.0.0.1", "eth0")
        assert (server._source_ip, server._source_iface) == ("10.0.0.1", "eth0")

    def test_no_op_when_neither_receiver_nor_server_present(self, services: AppRuntimeServices) -> None:
        services._app._psn_receiver = None
        services._app._server = None
        services.apply_psn_source_ip_change("192.168.1.5")
        # No error raised.

    def test_receiver_rebind_failure_does_not_touch_server(self, services: AppRuntimeServices) -> None:
        """If the receiver's ``rebind`` raises (bad new source_ip),
        the server is NOT attempted – the working output keeps
        emitting from the prior interface. The receiver itself gets
        a best-effort rollback to its prior IP so downstream
        ``_apply_with_fallback`` sees runtime state consistent with
        the dispatcher's reverted config (input back on old IP,
        output untouched).
        """

        class _RaisingReceiver:
            def __init__(self) -> None:
                self.rebind_calls: list[str] = []
                self._source_ip = "10.0.0.1"
                self._source_iface = ""
                self.group = "236.10.10.10"

            def bound_source_ip(self) -> str:
                return self._source_ip

            def rebind(self, source_ip: str, **_kwargs: Any) -> None:
                self.rebind_calls.append(source_ip)
                raise OSError(f"failed to bind to {source_ip!r}")

        recv = _RaisingReceiver()
        server = _FakePsnServer()
        services._app._psn_receiver = recv
        services._app._server = server

        with pytest.raises(OSError):
            services.apply_psn_source_ip_change("10.99.99.99")

        # Forward attempt + rollback attempt (rollback also raised
        # since the fake always raises – logged but doesn't propagate).
        assert recv.rebind_calls == ["10.99.99.99", "10.0.0.1"]
        # Server NOT touched because receiver raised before we got to it.
        assert server.rebind_calls == []

    @pytest.mark.parametrize("group", [None, "239.0.0.1"])
    def test_an_input_that_was_not_listening_does_not_hold_the_output_back(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, group: str | None
    ) -> None:
        """Saving another interface moves the output and keeps the setting; the
        input takes it too, for the network observer to retry."""
        recv, server = self._station_with_a_dead_input(services, monkeypatch)
        app = services._app
        change = {"psn_source_iface": "eth1"} | ({"psn_mcast_ip": group} if group else {})

        apply_runtime_config_changes(app, replace(app._config, **change))

        assert server.bound_source_ip() == "192.168.1.5"
        assert server._source_iface == recv._source_iface == "eth1"
        assert recv._source_ip == "192.168.1.5"
        assert app._config.psn_source_iface == "eth1"
        if group:
            assert (server._mcast_ip, recv.group, app._config.psn_mcast_ip) == (group,) * 3

    def test_an_interface_the_output_cannot_use_is_refused_beside_a_dead_input(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recv, server = self._station_with_a_dead_input(services, monkeypatch, refused="192.168.1.5")
        app = services._app

        apply_runtime_config_changes(app, replace(app._config, psn_source_iface="eth1", psn_mcast_ip="239.0.0.1"))

        assert (server.bound_source_ip(), server._source_iface) == ("10.0.0.1", "eth0")
        assert (recv._source_ip, recv._source_iface) == ("10.0.0.1", "eth0")
        assert server._mcast_ip == recv.group == "236.10.10.10"
        assert (app._config.psn_source_iface, app._config.psn_mcast_ip) == ("eth0", "236.10.10.10")

    def test_a_dead_input_without_an_output_still_refuses_the_change(self, services: AppRuntimeServices) -> None:
        """Nothing moved, so nothing may read as applied."""
        recv = _DeadPsnReceiver(source_ip="10.0.0.1", source_iface="eth0")
        services._app._psn_receiver = recv
        services._app._server = None
        services._app._config.psn_source_iface = "eth1"

        with pytest.raises(OSError, match="port taken"):
            services.apply_psn_source_ip_change("192.168.1.5")

        assert (recv._source_ip, recv._source_iface) == ("10.0.0.1", "eth0")

    @staticmethod
    def _station_with_a_dead_input(
        services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, *, refused: str = ""
    ) -> tuple[_DeadPsnReceiver, _FakePsnServer]:
        """A station sending PSN on eth0 whose input never got its port; *refused* is an address PSN cannot open on."""
        from openfollow import net_utils

        class _Server(_FakePsnServer):
            def rebind(self, source_ip: str, **kwargs: Any) -> None:
                self.running = False
                super().rebind(source_ip, **kwargs)
                if source_ip == refused:
                    raise OSError("no route")
                self.running = True

        addresses = {"eth0": "10.0.0.1", "eth1": "192.168.1.5"}
        monkeypatch.setattr(
            net_utils.psutil,
            "net_if_addrs",
            lambda: {name: [SimpleNamespace(family=socket.AF_INET, address=ip)] for name, ip in addresses.items()},
        )
        monkeypatch.setattr(services, "apply_station_iface_change", lambda: None)
        app = services._app
        app._runtime_services = services
        app._refresh_psn_source_advisory = lambda: None  # type: ignore[method-assign]
        app._config = replace(app._config, psn_source_iface="eth0", psn_mcast_ip="236.10.10.10")
        recv = _DeadPsnReceiver(source_ip="10.0.0.1", source_iface="eth0")
        server = _Server(source_ip="10.0.0.1")
        server._source_iface, server._mcast_ip = "eth0", "236.10.10.10"
        app._psn_receiver, app._server = recv, server
        return recv, server

    def test_server_rebind_failure_rolls_receiver_back_to_old_source_ip(self, services: AppRuntimeServices) -> None:

        class _RaisingServer(_FakePsnServer):
            def rebind(self, source_ip: str, **_kwargs: Any) -> None:
                self.rebind_calls.append(source_ip)
                raise OSError(f"failed to bind to {source_ip!r}")

        recv = _FakePsnReceiver(source_ip="10.0.0.1")
        server = _RaisingServer()
        services._app._psn_receiver = recv
        services._app._server = server

        with pytest.raises(OSError):
            services.apply_psn_source_ip_change("192.168.1.5")

        # Receiver rebound forward, then back – calls reflect the
        # transaction-style rollback.
        assert recv.rebind_calls == ["192.168.1.5", "10.0.0.1"]
        # Server attempted forward (raised), then attempted rollback
        # (also raises since the fake always does – logged but not
        # propagated). Both attempts visible in calls.
        assert server.rebind_calls == ["192.168.1.5", ""]
        assert recv._source_ip == "10.0.0.1"

    def test_server_rebind_failure_with_no_receiver_still_rolls_server_back(self, services: AppRuntimeServices) -> None:

        class _RaisingServer(_FakePsnServer):
            def rebind(self, source_ip: str, **_kwargs: Any) -> None:
                self.rebind_calls.append(source_ip)
                raise OSError(f"failed to bind to {source_ip!r}")

        server = _RaisingServer(source_ip="10.0.0.1")
        services._app._psn_receiver = None
        services._app._server = server

        with pytest.raises(OSError):
            services.apply_psn_source_ip_change("192.168.1.5")

        # Server attempted forward then rolled back (rollback also
        # raised since the fake always raises – logged + suppressed).
        assert server.rebind_calls == ["192.168.1.5", "10.0.0.1"]

    def test_server_rebind_failure_logs_rollback_failure_and_reraises_original(
        self,
        services: AppRuntimeServices,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Defensive: if the rollback rebind ALSO fails, the receiver
        + server end up both stopped/inconsistent – but the operator
        still sees the original failure (the more informative one) and
        a logged note that rollback failed. Don't let the secondary
        exception eat the primary."""

        rollback_call_count: list[int] = []

        class _RecvFailsOnRollback(_FakePsnReceiver):
            def rebind(self, source_ip: str, **_kwargs: Any) -> None:
                self.rebind_calls.append(source_ip)
                self._source_ip = source_ip
                rollback_call_count.append(len(self.rebind_calls))
                if len(self.rebind_calls) > 1:
                    raise OSError(f"rollback to {source_ip!r} failed too")

        class _RaisingServer(_FakePsnServer):
            def rebind(self, source_ip: str, **_kwargs: Any) -> None:
                self.rebind_calls.append(source_ip)
                raise OSError(f"primary failure on {source_ip!r}")

        recv = _RecvFailsOnRollback(source_ip="10.0.0.1")
        server = _RaisingServer()
        services._app._psn_receiver = recv
        services._app._server = server

        with caplog.at_level("ERROR", logger="openfollow.services"):
            with pytest.raises(OSError, match="primary failure"):
                services.apply_psn_source_ip_change("192.168.1.5")

        # Rollback was attempted (calls = forward + rollback).
        assert recv.rebind_calls == ["192.168.1.5", "10.0.0.1"]
        # Rollback failure was logged but didn't mask the primary raise.
        assert any("PSN receiver rollback" in r.message for r in caplog.records)

    def test_combined_with_mcast_does_one_server_rebind(self, services: AppRuntimeServices) -> None:
        """Passing both ``new_mcast_ip`` and ``new_source_ip`` recycles
        the server socket once with both values applied."""
        recv = _FakePsnReceiver(source_ip="10.0.0.1")
        server = _FakePsnServer(source_ip="10.0.0.1")
        server._mcast_ip = "236.10.10.10"
        services._app._psn_receiver = recv
        services._app._server = server

        services.apply_psn_source_ip_change(
            "192.168.1.5",
            new_mcast_ip="239.0.0.1",
        )

        # Receiver: one rebind too, onto both.
        assert recv.rebind_calls == ["192.168.1.5"]
        assert recv.groups == [("239.0.0.1", True)]
        # Server: ONE rebind call carrying both new values.
        assert server.rebind_calls == [("192.168.1.5", "239.0.0.1")]
        # Final state agrees with what was passed.
        assert server._source_ip == "192.168.1.5"
        assert server._mcast_ip == "239.0.0.1"

    def test_combined_failure_rolls_back_both_fields(self, services: AppRuntimeServices) -> None:
        """When the combined rebind raises, the server rolls back
        BOTH source_ip and mcast_ip to their prior values. Without
        the dual-field rollback, ``app._config`` reverts to old
        source_ip but the server stays bound to the new (broken)
        mcast_ip until the operator re-saves."""

        class _RaisingServer(_FakePsnServer):
            def rebind(
                self,
                source_ip: str,
                *,
                source_iface: str = "",
                mcast_ip: object = _UNCHANGED_SENTINEL,
            ) -> None:
                self.rebind_calls.append((source_ip, str(mcast_ip)))
                if len(self.rebind_calls) == 1:
                    # First call (forward) raises to trigger rollback.
                    raise OSError("bind failed")
                # Second call (rollback) succeeds – restore fields.
                self._source_ip = source_ip
                if mcast_ip is not _UNCHANGED_SENTINEL:
                    self._mcast_ip = mcast_ip  # type: ignore[assignment]

        server = _RaisingServer(source_ip="10.0.0.1")
        server._mcast_ip = "236.10.10.10"
        recv = _FakePsnReceiver(source_ip="10.0.0.1")
        services._app._psn_receiver = recv
        services._app._server = server

        with pytest.raises(OSError):
            services.apply_psn_source_ip_change(
                "192.168.1.5",
                new_mcast_ip="239.0.0.1",
            )

        # Forward + rollback, both carrying both values.
        assert server.rebind_calls == [
            ("192.168.1.5", "239.0.0.1"),
            ("10.0.0.1", "236.10.10.10"),
        ]
        assert server._source_ip == "10.0.0.1"
        assert server._mcast_ip == "236.10.10.10"
        assert (recv._source_ip, recv.group) == ("10.0.0.1", "236.10.10.10")


class TestApplyPsnMcastIpChange:
    """Live-apply for ``psn_mcast_ip`` recycles the PSN input and output
    multicast sockets with transactional rollback on failure."""

    def test_moves_input_and_output_to_the_group(self, services: AppRuntimeServices) -> None:
        server = _FakePsnServer(source_ip="192.0.2.5")
        recv = _FakePsnReceiver(source_ip="192.0.2.5", source_iface="eth0")
        services._app._server = server
        services._app._psn_receiver = recv

        services.apply_psn_mcast_ip_change("239.0.0.1")

        assert server.rebind_mcast_ip_calls == ["239.0.0.1"]
        assert recv.groups == [("239.0.0.1", True)]
        assert (recv._source_ip, recv._source_iface) == ("192.0.2.5", "eth0")

    def test_the_input_moves_without_an_output(self, services: AppRuntimeServices) -> None:
        recv = _FakePsnReceiver(source_ip="192.0.2.5")
        services._app._server = None
        services._app._psn_receiver = recv
        services.apply_psn_mcast_ip_change("239.0.0.1")
        assert recv.groups == [("239.0.0.1", True)]

    def test_an_input_that_is_not_listening_never_blocks_the_output(self, services: AppRuntimeServices) -> None:
        """Switched off, suspended or refused its port: it only takes the group for its next start."""
        server = _FakePsnServer(source_ip="192.0.2.5")
        recv = _FakePsnReceiver(source_ip="192.0.2.5")
        recv.running = False
        services._app._server = server
        services._app._psn_receiver = recv
        services.apply_psn_mcast_ip_change("239.0.0.1")
        assert server.rebind_mcast_ip_calls == ["239.0.0.1"]
        assert recv.groups == [("239.0.0.1", False)]

    def test_an_input_that_cannot_join_goes_back_and_leaves_the_output_alone(
        self, services: AppRuntimeServices, caplog: pytest.LogCaptureFixture
    ) -> None:
        class _Refusing(_FakePsnReceiver):
            def rebind(self, source_ip: str, *, source_iface: str | None = None, group: str | None = None) -> None:
                super().rebind(source_ip, source_iface=source_iface, group=group)
                self.running = False
                if group == "239.0.0.1":
                    raise OSError("join refused")
                self.running = True

        server = _FakePsnServer(source_ip="192.0.2.5")
        recv = _Refusing(source_ip="192.0.2.5")
        services._app._server = server
        services._app._psn_receiver = recv
        with caplog.at_level("ERROR", logger="openfollow.services"), pytest.raises(OSError, match="join refused"):
            services.apply_psn_mcast_ip_change("239.0.0.1")
        assert recv.groups == [("239.0.0.1", True), ("236.10.10.10", True)]
        assert recv.bound_source_ip() == "192.0.2.5"
        assert server.rebind_mcast_ip_calls == []
        assert caplog.records == []

    @pytest.mark.parametrize("listening", [True, False])
    def test_an_output_that_cannot_move_takes_the_input_back_with_it(
        self, services: AppRuntimeServices, listening: bool
    ) -> None:
        class _Refusing(_FakePsnServer):
            def rebind_mcast_ip(self, mcast_ip: str | None) -> None:
                super().rebind_mcast_ip(mcast_ip)
                if mcast_ip == "239.0.0.1":
                    raise OSError("open refused")

        server = _Refusing(source_ip="192.0.2.5")
        server._mcast_ip = "236.10.10.10"
        recv = _FakePsnReceiver(source_ip="192.0.2.5")
        recv.running = listening
        services._app._server = server
        services._app._psn_receiver = recv
        with pytest.raises(OSError, match="open refused"):
            services.apply_psn_mcast_ip_change("239.0.0.1")
        assert recv.groups == [("239.0.0.1", listening), ("236.10.10.10", listening)]
        assert server._mcast_ip == "236.10.10.10"

    def test_an_input_that_cannot_go_back_is_logged(
        self, services: AppRuntimeServices, caplog: pytest.LogCaptureFixture
    ) -> None:
        class _Refusing(_FakePsnReceiver):
            def rebind(self, source_ip: str, **_kwargs: Any) -> None:
                raise OSError("join refused")

        services._app._server = None
        services._app._psn_receiver = _Refusing(source_ip="192.0.2.5")
        with caplog.at_level("ERROR", logger="openfollow.services"), pytest.raises(OSError, match="join refused"):
            services.apply_psn_mcast_ip_change("239.0.0.1")
        assert [r.getMessage() for r in caplog.records] == ["PSN receiver rollback to group='236.10.10.10' failed"]

    def test_rebinds_psn_server_on_new_mcast_ip(self, services: AppRuntimeServices) -> None:
        server = _FakePsnServer()
        server._mcast_ip = "236.10.10.10"
        services._app._server = server

        services.apply_psn_mcast_ip_change("239.0.0.1")

        assert server.rebind_mcast_ip_calls == ["239.0.0.1"]

    def test_no_op_when_server_absent(self, services: AppRuntimeServices) -> None:
        services._app._server = None
        services.apply_psn_mcast_ip_change("239.0.0.1")

    def test_a_stopped_server_takes_the_group_without_starting(self, services: AppRuntimeServices) -> None:
        server = _FakePsnServer(source_ip="192.0.2.5")
        server.running = False
        services._app._server = server

        services.apply_psn_mcast_ip_change("239.0.0.1")

        assert server.set_mcast_ip_calls == ["239.0.0.1"]
        assert server.rebind_mcast_ip_calls == []

    def test_rebind_failure_rolls_server_back_to_old_mcast_ip(self, services: AppRuntimeServices) -> None:

        class _RaisingServer(_FakePsnServer):
            def rebind_mcast_ip(self, mcast_ip: str | None) -> None:
                self.rebind_mcast_ip_calls.append(mcast_ip)
                raise OSError(f"failed to bind to {mcast_ip!r}")

        server = _RaisingServer()
        server._mcast_ip = "236.10.10.10"
        services._app._server = server

        with pytest.raises(OSError):
            services.apply_psn_mcast_ip_change("239.0.0.1")

        # Forward attempt + rollback attempt (rollback also raises since
        # the fake always raises – logged but not propagated).
        assert server.rebind_mcast_ip_calls == ["239.0.0.1", "236.10.10.10"]

    def test_rollback_failure_logs_and_reraises_primary(
        self,
        services: AppRuntimeServices,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """If rollback also fails, the operator still sees the original
        failure (the more informative one) and a logged note that
        rollback failed."""

        class _RaisingServer(_FakePsnServer):
            def rebind_mcast_ip(self, mcast_ip: str | None) -> None:
                self.rebind_mcast_ip_calls.append(mcast_ip)
                raise OSError(f"primary failure on {mcast_ip!r}")

        server = _RaisingServer()
        server._mcast_ip = "236.10.10.10"
        services._app._server = server

        with caplog.at_level("ERROR", logger="openfollow.services"):
            with pytest.raises(OSError, match="primary failure"):
                services.apply_psn_mcast_ip_change("239.0.0.1")

        assert any("PSN server rollback to mcast_ip" in r.message for r in caplog.records)


class TestApplyPsnSystemNameChange:
    """``psn_system_name`` propagates to all running services without
    recycling sockets."""

    @pytest.fixture(autouse=True)
    def hostname_sync_calls(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        """Record + stub the hostname sync so these propagation tests stay
        hermetic (the real one probes ``sudo`` on a Linux host). The list is
        the canonical names passed through to the OS-hostname updater."""
        calls: list[str] = []

        def _fake(broker: object, name: str, fqdn: str = "") -> bool:
            calls.append(name)
            return False

        monkeypatch.setattr(
            "openfollow.privilege.device_repair.sync_station_hostname",
            _fake,
        )
        return calls

    def test_renaming_keeps_the_station_fqdn_in_the_hosts_line(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A rename rewrites /etc/hosts' 127.0.1.1 line, which must keep the FQDN ahead of the new name."""
        forwarded: list[str] = []
        monkeypatch.setattr(
            "openfollow.privilege.device_repair.sync_station_hostname",
            lambda broker, name, fqdn="": forwarded.append(fqdn),
        )
        services._app._canvas = SimpleNamespace(set_title=lambda title: None)
        services._app._server = None
        services._app._otp_server = None
        services._app._web_server = None
        services._app._config.station_fqdn = "of-1.stage.example.com"

        services.apply_psn_system_name_change("My Show").join(timeout=5)

        assert forwarded == ["of-1.stage.example.com"]

    def test_renaming_propagates_to_system_hostname(
        self,
        services: AppRuntimeServices,
        hostname_sync_calls: list[str],
    ) -> None:
        """A web-UI rename must also reach the OS hostname updater with the
        same canonical (stripped) name, so the unit's ``<slug>.local`` mDNS
        name follows the station name."""
        services._app._canvas = SimpleNamespace(set_title=lambda title: None)
        services._app._server = None
        services._app._otp_server = None
        services._app._web_server = None

        services.apply_psn_system_name_change("  My Show  ").join(timeout=5)

        assert hostname_sync_calls == ["My Show"]

    def test_propagates_to_psn_server_otp_server_and_web(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Define recorder lists before lambdas to avoid static analysis warnings.
        title_calls: list[str] = []
        web_calls: list[str] = []
        services._app._canvas = SimpleNamespace(
            set_title=lambda title: title_calls.append(title),
        )
        psn_server = _FakePsnServer()
        otp_server = _FakeOtpServer()
        web_server = SimpleNamespace(
            update_system_name=lambda name: web_calls.append(name),
        )
        services._app._server = psn_server
        services._app._otp_server = otp_server
        services._app._web_server = web_server

        services.apply_psn_system_name_change("New Name").join(timeout=5)

        assert psn_server.system_name_updates == ["New Name"]
        assert otp_server.system_name_updates == ["New Name"]
        assert web_calls == ["New Name"]
        assert title_calls == ["New Name"]

    def test_no_op_when_servers_absent(
        self,
        services: AppRuntimeServices,
    ) -> None:
        services._app._canvas = SimpleNamespace(set_title=lambda title: None)
        services._app._server = None
        services._app._otp_server = None
        services._app._web_server = None

        services.apply_psn_system_name_change("New Name").join(timeout=5)
        # No error raised.

    def test_canonical_name_is_consistent_across_services(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """The orchestrator normalizes the name once and applies the same
        value to all downstream services."""
        title_calls: list[str] = []
        services._app._canvas = SimpleNamespace(
            set_title=lambda title: title_calls.append(title),
        )
        psn_server = _FakePsnServer()
        otp_server = _FakeOtpServer()
        web_calls: list[str] = []
        web_server = SimpleNamespace(
            update_system_name=lambda name: web_calls.append(name),
        )
        services._app._server = psn_server
        services._app._otp_server = otp_server
        services._app._web_server = web_server

        services.apply_psn_system_name_change("  My Show  ").join(timeout=5)

        # Strip applied uniformly across every consumer.
        assert title_calls == ["My Show"]
        assert psn_server.system_name_updates == ["My Show"]
        assert otp_server.system_name_updates == ["My Show"]
        assert web_calls == ["My Show"]

    def test_empty_name_falls_back_to_openfollow_everywhere(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """An empty or whitespace-only name must produce the same
        ``"OpenFollow"`` fallback everywhere – not just on the GTK
        title."""
        title_calls: list[str] = []
        services._app._canvas = SimpleNamespace(
            set_title=lambda title: title_calls.append(title),
        )
        psn_server = _FakePsnServer()
        otp_server = _FakeOtpServer()
        web_calls: list[str] = []
        web_server = SimpleNamespace(
            update_system_name=lambda name: web_calls.append(name),
        )
        services._app._server = psn_server
        services._app._otp_server = otp_server
        services._app._web_server = web_server

        services.apply_psn_system_name_change("   ").join(timeout=5)

        assert title_calls == ["OpenFollow"]
        assert psn_server.system_name_updates == ["OpenFollow"]
        assert otp_server.system_name_updates == ["OpenFollow"]
        assert web_calls == ["OpenFollow"]

    def test_the_hostname_waits_on_no_caller_and_the_latest_name_wins(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Without a DNS server every ``sudo`` can take 20 s; the frame loop must not wait for one."""
        running, release = threading.Event(), threading.Event()
        named: list[str] = []

        def _slow(broker: object, name: str, fqdn: str = "") -> bool:
            named.append(name)
            running.set()
            return release.wait(5)

        monkeypatch.setattr("openfollow.privilege.device_repair.sync_station_hostname", _slow)
        workers = [services.sync_system_hostname("First")]
        assert running.wait(5)
        workers += [services.sync_system_hostname("Second"), services.sync_system_hostname("Third")]
        assert named == ["First"]
        release.set()
        for worker in workers:
            worker.join(timeout=5)
        assert named == ["First", "Third"]


class TestApplyDetectionChange:
    """Three-state matrix for ``apply_detection_change`` (the off→on
    transition is handled by the dispatcher, not the orchestrator –
    see
    ``test_configuration.test_apply_runtime_detection_off_to_on_still_requests_restart``).

    The detector reference lives on ``AppRuntimeServices`` itself
    (set in ``init_video``), NOT on ``OpenFollowApp``. These tests
    therefore set/assert ``services._person_detector`` so the wiring
    matches production rather than passing-by-coincidence on a
    ``SimpleNamespace`` that accepts arbitrary attributes."""

    def test_on_to_on_stages_reload_on_running_detector(self, services: AppRuntimeServices) -> None:
        detector = _FakeDetector()
        services._person_detector = detector
        new_cfg = DetectionConfig(enabled=True, confidence=0.85)

        services.apply_detection_change(new_cfg)

        assert detector.reload_calls == [new_cfg]
        assert services._person_detector is detector

    def test_on_to_off_stops_and_drops_reference(self, services: AppRuntimeServices) -> None:
        detector = _FakeDetector()
        services._person_detector = detector
        new_cfg = DetectionConfig(enabled=False)

        services.apply_detection_change(new_cfg)

        assert detector.stopped is True
        # An inference in flight finishes off the frame loop.
        assert detector.waited is False
        assert services._person_detector is None

    def test_off_to_off_is_noop(self, services: AppRuntimeServices) -> None:
        services._person_detector = None

        services.apply_detection_change(DetectionConfig(enabled=False))

        assert services._person_detector is None

    def test_off_to_on_is_dispatcher_responsibility(self, services: AppRuntimeServices) -> None:
        """The orchestrator is a no-op for ``off→on`` because wiring the
        appsink into a fresh detector requires receiver-side plumbing
        only ``init_video`` does today. The dispatcher catches this case
        and falls back to ``request_restart()`` instead."""
        services._person_detector = None

        services.apply_detection_change(DetectionConfig(enabled=True))

        assert services._person_detector is None


# --------------------------------------------------------------------------- #
# apply_window_size_change
# --------------------------------------------------------------------------- #


class _FakeCanvas:
    """Minimal canvas stand-in that records ``apply_window_size`` calls."""

    def __init__(self) -> None:
        self.size_calls: list[tuple[int, int]] = []

    def apply_window_size(self, width: int, height: int) -> None:
        self.size_calls.append((width, height))


class TestApplyWindowSizeChange:
    def test_forwards_dimensions_to_canvas(self, services: AppRuntimeServices) -> None:
        canvas = _FakeCanvas()
        services._app._canvas = canvas

        services.apply_window_size_change(1920, 1080)

        assert canvas.size_calls == [(1920, 1080)]

    def test_clamps_zero_or_negative_dimensions_to_one(self, services: AppRuntimeServices) -> None:
        """Hand-edited TOML can produce non-positive integers; mirror
        ``init_canvas``'s ``max(1, int(...))`` clamp so a bad value
        doesn't propagate into a Gdk geometry call."""
        canvas = _FakeCanvas()
        services._app._canvas = canvas

        services.apply_window_size_change(0, -100)

        assert canvas.size_calls == [(1, 1)]

    def test_coerces_float_dimensions_to_int(self, services: AppRuntimeServices) -> None:
        """The clamp also runs ``int(...)``; mirror ``init_canvas``'s
        coercion so an unexpected non-int from a custom config
        loader doesn't raise inside the Gdk call site."""
        canvas = _FakeCanvas()
        services._app._canvas = canvas

        services.apply_window_size_change(1920.7, 1080.4)

        assert canvas.size_calls == [(1920, 1080)]


# --------------------------------------------------------------------------- #
# Diagnostics I/O providers
# --------------------------------------------------------------------------- #


class _RingEntry:
    """Minimal stand-in for ``osc.transmitter.RingBufferEntry`` – the
    provider only reads ``ts`` / ``status`` / ``address`` / ``args`` /
    ``error``."""

    def __init__(
        self,
        *,
        ts: float,
        status: str,
        address: str = "",
        args: tuple = (),
        error: str = "",
    ) -> None:
        self.ts = ts
        self.status = status
        self.address = address
        self.args = args
        self.error = error


class _FakeOscManager:
    """Stand-in exposing the two methods ``_recent_osc_sends_provider``
    reaches: ``row_ids()`` and ``ring_buffer_for(row_id)``."""

    def __init__(self, rings: dict[str, list]) -> None:
        self._rings = rings

    def row_ids(self) -> list[str]:
        return list(self._rings)

    def ring_buffer_for(self, row_id: str) -> list | None:
        return self._rings.get(row_id)


class TestDiagnosticsIoProviders:
    # -- recent_osc_sends ---------------------------------------------------

    def test_recent_osc_sends_none_manager(self, services: AppRuntimeServices) -> None:
        services._osc_transmitter_manager = None
        assert services._recent_osc_sends_provider() == []

    def test_recent_osc_sends_flattens_sorted(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import time as _time

        now = _time.monotonic()
        services._osc_transmitter_manager = _FakeOscManager(  # type: ignore[assignment]
            {
                "rowA": [
                    _RingEntry(ts=now - 5.0, status="sent", address="/a", args=(1,)),
                ],
                "rowB": [
                    _RingEntry(ts=now - 1.0, status="sent", address="/b", args=(2,)),
                ],
                "rowEmpty": [],  # quiet row – exercises the skip-empty path
            }
        )
        out = services._recent_osc_sends_provider()
        # Most-recent-first across rows, in the renderer's dict shape.
        assert [e["address"] for e in out] == ["/b", "/a"]
        assert out[0]["args"] == (2,)
        assert all(e["age_s"] >= 0.0 for e in out)
        assert {"age_s", "status", "address", "args"} == set(out[0])

    def test_recent_osc_sends_skip_folds_error_into_address(
        self,
        services: AppRuntimeServices,
    ) -> None:
        import time as _time

        services._osc_transmitter_manager = _FakeOscManager(  # type: ignore[assignment]
            {
                "row": [
                    _RingEntry(
                        ts=_time.monotonic(),
                        status="skipped",
                        address="",
                        error="no default marker configured",
                    ),
                ],
            }
        )
        out = services._recent_osc_sends_provider()
        assert out[0]["status"] == "skipped"
        assert out[0]["address"] == "no default marker configured"

    def test_recent_osc_sends_truncates(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import time as _time

        monkeypatch.setattr(services_module, "_RECENT_OSC_SENDS_LIMIT", 3)
        now = _time.monotonic()
        ring = [_RingEntry(ts=now - i, status="sent", address=f"/{i}") for i in range(10)]
        services._osc_transmitter_manager = _FakeOscManager({"row": ring})  # type: ignore[assignment]
        assert len(services._recent_osc_sends_provider()) == 3

    # -- osc_listener_status ------------------------------------------------

    def test_osc_listener_status_reads_service(self, services: AppRuntimeServices) -> None:
        """Provider passes the live ``OscService`` listener status straight
        through; idle service → the default (stopped) shape."""
        assert services._osc_listener_status_provider() == {
            "port": None,
            "multicast_group": "",
            "multicast_iface": "",
            "multicast_joined": False,
            "multicast_index": 0,
            "allowed_sender_ips": [],
        }

    # -- recent_midi_events -------------------------------------------------

    def test_recent_midi_events_shape(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import time as _time

        from openfollow.input.midi import MidiEvent

        # Pin monotonic so age_s is deterministic (the prior assertion
        # compared age_s to itself – a tautology that could never fail).
        monkeypatch.setattr(_time, "monotonic", lambda: 1000.0)
        ev = MidiEvent(
            type="control_change",
            channel=3,
            number=7,
            value=64,
            patch_id=2,
            timestamp=999.5,
        )
        monkeypatch.setattr(services._midi, "recent_events", lambda: [ev])
        out = services._recent_midi_events_provider()
        assert out == [
            {
                "age_s": pytest.approx(0.5),
                "patch_id": 2,
                "type": "control_change",
                "channel": 3,
                "number": 7,
                "value": 64,
            }
        ]

    def test_recent_midi_events_empty_by_default(
        self,
        services: AppRuntimeServices,
    ) -> None:
        # Real subsystem, no events pumped → empty list (no rtmidi in tests).
        assert services._recent_midi_events_provider() == []

    # -- midi_port_names ----------------------------------------------------

    def test_midi_port_names(self, services: AppRuntimeServices) -> None:
        # Provider reads the hotplug cache (not a live discover): two raw names
        # with volatile ALSA suffixes normalize + dedup to one; "" drops out.
        services._midi._last_input_names = frozenset({"nanoKONTROL2 24:0", "nanoKONTROL2 24:1", ""})
        assert services._midi_port_names_provider() == ["nanoKONTROL2"]

    def test_midi_port_names_default_empty(self, services: AppRuntimeServices) -> None:
        assert services._midi_port_names_provider() == []

    # -- camera_names -------------------------------------------------------

    def test_camera_names_bridges_registry(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import openfollow.video.inputs as inputs_mod

        monkeypatch.setattr(inputs_mod, "usb_camera_names", lambda: ["USB Capture HDMI"])
        assert services._camera_names_provider() == ["USB Capture HDMI"]


# --------------------------------------------------------------------------- #
# swap_video – live video pipeline rebuild
# --------------------------------------------------------------------------- #


class _FakeReceiver:
    """Recording stand-in for ``GstNativeSinkReceiver`` exposing the
    surface ``swap_video`` reaches: ``_source_type``, ``_input_config``,
    and ``swap_input(source_type, input_config)``."""

    def __init__(
        self,
        *,
        source_type: str = "rtsp",
        input_config: dict[str, Any] | None = None,
        swap_raises: list[Exception] | None = None,
    ) -> None:
        self._source_type = source_type
        self._input_config = dict(input_config or {})
        self.swap_calls: list[tuple[str, dict[str, Any]]] = []
        # Pop one exception per ``swap_input`` call. Empty list = no
        # raises. ``[exc1, None]`` = first call raises, second succeeds.
        self._swap_raises = list(swap_raises or [])

    def swap_input(self, source_type: str, input_config: dict[str, Any]) -> None:
        self.swap_calls.append((source_type, dict(input_config)))
        if self._swap_raises:
            exc = self._swap_raises.pop(0)
            if exc is not None:
                raise exc
        # Mirror the real receiver's contract: on success the receiver
        # picks up the new plugin/config.
        self._source_type = source_type
        self._input_config = dict(input_config)


class TestSwapVideo:
    def test_unknown_video_source_type_raises_and_does_not_touch_receiver(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Validation lives at the orchestrator boundary – the
        receiver never sees a bad type. Mirrors the
        ``swap_input``-level guard so the dispatcher can revert
        config without leaving the receiver mid-swap."""
        from openfollow.configuration import AppConfig

        receiver = _FakeReceiver(source_type="rtsp")
        services._app._video_receiver = receiver  # type: ignore[assignment]
        new_cfg = AppConfig(video_source_type="not-a-real-plugin")

        with pytest.raises(ValueError, match="Unknown video input type"):
            services.swap_video(new_cfg)

        assert receiver.swap_calls == []
        assert receiver._source_type == "rtsp"

    def test_forwards_new_plugin_and_config_to_receiver(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Happy path: extract plugin field values from the new
        ``AppConfig`` via ``Plugin.get_config_field_values`` and hand
        them to ``swap_input`` alongside the new source type."""
        from openfollow.configuration import AppConfig

        receiver = _FakeReceiver(
            source_type="rtsp",
            input_config={"rtsp_url": "rtsp://old/x"},
        )
        services._app._video_receiver = receiver  # type: ignore[assignment]
        new_cfg = AppConfig(
            video_source_type="rtsp",
            rtsp_url="rtsp://new/y",
        )

        services.swap_video(new_cfg)

        assert len(receiver.swap_calls) == 1
        called_type, called_config = receiver.swap_calls[0]
        assert called_type == "rtsp"
        assert called_config == {
            "rtsp_url": "rtsp://new/y",
            "rtsp_user": "",
            "rtsp_password": "",
            "video_input_iface": "",
            "rtsp_orientation": "normal",
        }

    def test_a_successful_swap_settles_a_rebuild_a_failed_reload_left_owed(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Fixing on screen a source the reload could not build must not leave the
        next reload to tear the restored feed down and build it again."""
        from openfollow.configuration import AppConfig

        services._app._video_receiver = _FakeReceiver(source_type="rtsp")  # type: ignore[assignment]
        services._app._video_swap_owed = True

        services.swap_video(AppConfig(video_source_type="rtsp", rtsp_url="rtsp://192.0.2.20/stream"))

        assert services._app._video_swap_owed is False

    def test_a_failed_swap_leaves_the_rebuild_owed(
        self,
        services: AppRuntimeServices,
    ) -> None:
        from openfollow.configuration import AppConfig

        services._app._video_receiver = _FakeReceiver(  # type: ignore[assignment]
            source_type="rtsp",
            swap_raises=[RuntimeError("new pipeline failed"), None],
        )
        services._app._video_swap_owed = True

        with pytest.raises(RuntimeError, match="new pipeline failed"):
            services.swap_video(AppConfig(video_source_type="rtsp", rtsp_url="rtsp://192.0.2.20/stream"))

        assert services._app._video_swap_owed is True

    def test_a_blank_video_pin_is_swapped_in_as_the_station_interface(
        self,
        services: AppRuntimeServices,
    ) -> None:
        from openfollow.configuration import AppConfig

        receiver = _FakeReceiver(source_type="srt", input_config={"srt_host": "srt://old:5000"})
        services._app._video_receiver = receiver  # type: ignore[assignment]

        services.swap_video(AppConfig(video_source_type="srt", psn_source_iface="eth0"))

        ((_type, called_config),) = receiver.swap_calls
        assert called_config["video_input_iface"] == "eth0"

    def test_failure_attempts_rollback_to_prior_plugin_and_config(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """On forward swap failure, orchestrator restores the prior
        plugin/config and re-raises to revert app config."""
        from openfollow.configuration import AppConfig

        # Forward swap raises; rollback succeeds.
        receiver = _FakeReceiver(
            source_type="rtsp",
            input_config={"rtsp_url": "rtsp://orig/x"},
            swap_raises=[RuntimeError("new pipeline failed"), None],
        )
        services._app._video_receiver = receiver  # type: ignore[assignment]
        new_cfg = AppConfig(
            video_source_type="srt",
            srt_host="srt://10.0.0.5:5000",
        )

        with pytest.raises(RuntimeError, match="new pipeline failed"):
            services.swap_video(new_cfg)

        # First call: forward swap with new cfg.
        assert receiver.swap_calls[0] == (
            "srt",
            {
                "srt_host": "srt://10.0.0.5:5000",
                "srt_passphrase": "",
                "video_input_iface": "",
                "srt_orientation": "normal",
            },
        )
        # Second call: rollback to prior plugin/config.
        assert receiver.swap_calls[1] == (
            "rtsp",
            {"rtsp_url": "rtsp://orig/x"},
        )
        # Receiver reference preserved on rollback-success – the
        # runtime is alive on the prior cfg.
        assert services._app._video_receiver is receiver

    def test_rollback_failure_keeps_receiver_attached(
        self,
        services: AppRuntimeServices,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from openfollow.configuration import AppConfig

        receiver = _FakeReceiver(
            source_type="rtsp",
            input_config={"rtsp_url": "rtsp://orig/x"},
            swap_raises=[
                RuntimeError("primary failure"),
                RuntimeError("rollback also broke"),
            ],
        )
        services._app._video_receiver = receiver  # type: ignore[assignment]
        new_cfg = AppConfig(
            video_source_type="srt",
            srt_host="srt://10.0.0.5:5000",
        )

        with caplog.at_level("ERROR", logger="openfollow.services"):
            with pytest.raises(RuntimeError, match="primary failure"):
                services.swap_video(new_cfg)

        # Receiver stays attached so runtime code that reads
        # ``app._video_receiver.<x>`` on the next tick doesn't
        # AttributeError. The error is surfaced via the log instead.
        assert services._app._video_receiver is receiver
        assert any("rollback to prior cfg failed" in r.message for r in caplog.records)

    def test_pipeline_stuck_error_skips_rollback_and_keeps_receiver(
        self,
        services: AppRuntimeServices,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """``PipelineStuckError`` skips rollback (unsafe) and keeps the
        receiver reference since ``swap_input`` only updates after success."""
        from openfollow.configuration import AppConfig
        from openfollow.video.receiver import PipelineStuckError

        receiver = _FakeReceiver(
            source_type="rtsp",
            input_config={"rtsp_url": "rtsp://orig/x"},
            swap_raises=[
                PipelineStuckError("prior pipeline stuck"),
                # If the orchestrator wrongly attempted a rollback,
                # the second swap_input call would land here. The
                # test asserts only ONE swap_input was made.
                None,
            ],
        )
        services._app._video_receiver = receiver  # type: ignore[assignment]
        new_cfg = AppConfig(
            video_source_type="srt",
            srt_host="srt://10.0.0.5:5000",
        )

        with caplog.at_level("ERROR", logger="openfollow.services"):
            with pytest.raises(PipelineStuckError, match="prior pipeline stuck"):
                services.swap_video(new_cfg)

        # Forward swap attempted exactly once – no rollback call.
        assert len(receiver.swap_calls) == 1
        # Receiver stays attached so the next tick doesn't crash on
        # a None reference.
        assert services._app._video_receiver is receiver
        assert any("blocked by stuck prior pipeline" in r.message for r in caplog.records)

    def test_raises_when_video_receiver_is_none(
        self,
        services: AppRuntimeServices,
    ) -> None:
        """Raise if ``_video_receiver`` is None to prevent config from
        diverging when no runtime swap occurs."""
        from openfollow.configuration import AppConfig

        services._app._video_receiver = None
        new_cfg = AppConfig(video_source_type="srt")

        with pytest.raises(RuntimeError, match="not initialised"):
            services.swap_video(new_cfg)


# --------------------------------------------------------------------------- #
# swap_detector – (live detection pipeline rebuild)
# --------------------------------------------------------------------------- #


class _RecordingReceiver:
    """Recording stand-in for ``GstNativeSinkReceiver`` exposing the
    surface ``swap_detector`` reaches: ``swap_detection_branch``."""

    def __init__(
        self,
        *,
        swap_raises: list[Any] | None = None,
        initial_detector: Any = None,
    ) -> None:
        # Each entry is either an Exception (raise) or None (succeed).
        self._swap_raises = list(swap_raises or [])
        self.swap_detector_calls: list[Any] = []
        # Mirror _detector for skip-rebuild checks. Assign before calling
        # so failures leave the new reference attached.
        self._detector: Any = initial_detector

    def stop(self) -> None:
        pass

    def swap_detection_branch(self, new_detector: Any) -> None:
        self.swap_detector_calls.append(new_detector)
        self._detector = new_detector
        if self._swap_raises:
            exc = self._swap_raises.pop(0)
            if exc is not None:
                raise exc


class _FakePersonDetector:
    """Recording PersonDetector double – captures the cfg passed to
    its constructor and exposes ``available`` / ``stop`` so tests can
    drive both the available and unavailable sub-branches.

    Patched in via ``monkeypatch.setattr`` on the import line inside
    ``swap_detector`` so the real ``PersonDetector`` constructor (which
    pokes at cv2 / model files) never runs."""

    instances: list[_FakePersonDetector] = []
    available_default: bool = True

    def __init__(self, cfg: Any) -> None:
        self.cfg = cfg
        self.available = type(self).available_default
        self.stop_calls = 0
        self.built_on = threading.current_thread()
        type(self).instances.append(self)

    def stop(self, *, wait: bool = True) -> None:
        self.stop_calls += 1


class TestSwapDetector:
    def _setup(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
        *,
        receiver: _RecordingReceiver | None = None,
        existing_detector: Any = None,
        available: bool = True,
        in_place: bool = True,
    ) -> tuple[_RecordingReceiver, type[_FakePersonDetector]]:
        receiver = receiver or _RecordingReceiver()
        services._app._video_receiver = receiver  # type: ignore[assignment]
        services._person_detector = existing_detector
        from openfollow.video import detection as detection_mod

        _FakePersonDetector.instances = []
        _FakePersonDetector.available_default = available
        monkeypatch.setattr(detection_mod, "PersonDetector", _FakePersonDetector)
        if in_place:
            services._off_main_thread = services._on_main_thread = lambda work: work()
        return receiver, _FakePersonDetector

    def test_the_detector_is_built_off_the_main_thread_and_wired_on_a_busy_main_loop(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gi.repository import GLib

        receiver, detector_cls = self._setup(services, monkeypatch, in_place=False)

        services.swap_detector(DetectionConfig(enabled=True))
        for thread in threading.enumerate():
            if thread.name == "PersonDetector-Build":
                thread.join(2.0)
        # A frame clock that never leaves the main loop idle.
        busy = GLib.timeout_add(0, lambda: True)
        try:
            context = GLib.MainContext.default()
            for _ in range(20):
                context.iteration(False)
        finally:
            GLib.source_remove(busy)

        (detector,) = detector_cls.instances
        assert detector.built_on is not threading.main_thread()
        assert receiver.swap_detector_calls == [detector]

    def test_off_to_on_constructs_and_swaps(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Off→on case: no prior detector. Construct a fresh
        ``PersonDetector`` from the new cfg, hand it to the receiver
        for a pipeline rebuild, and update ``_person_detector``."""
        receiver, detector_cls = self._setup(services, monkeypatch)
        new_cfg = DetectionConfig(enabled=True, confidence=0.85)

        services.swap_detector(new_cfg)

        # One PersonDetector constructed with the new cfg.
        assert len(detector_cls.instances) == 1
        new_detector = detector_cls.instances[0]
        assert new_detector.cfg is new_cfg
        # Receiver got the fresh detector.
        assert receiver.swap_detector_calls == [new_detector]
        # Orchestrator now references the new detector.
        assert services._person_detector is new_detector

    def test_off_to_on_when_new_backend_unavailable_just_replaces_reference(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Off→on where the freshly-constructed detector has
        ``available=False`` (e.g. ``onnxruntime`` not installed).
        No pipeline change is meaningful – replacing the reference
        is enough to surface the latest cfg via runtime stats."""
        receiver, detector_cls = self._setup(
            services,
            monkeypatch,
            available=False,
        )
        new_cfg = DetectionConfig(enabled=True, confidence=0.9)

        services.swap_detector(new_cfg)

        new_detector = detector_cls.instances[0]
        assert receiver.swap_detector_calls == []
        assert services._person_detector is new_detector

    def test_unavailable_to_unavailable_replaces_reference_and_stops_old(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Re-probe sub-branch where the new backend ALSO fails to
        load. Replace the reference (so subsequent reload passes
        carry the latest cfg + ``missing_deps``) but skip the
        pipeline rebuild – the prior pipeline never wired an
        appsink for an unavailable detector either. The OLD detector
        is stopped so its worker (if any) doesn't keep running on
        stale config."""
        old_detector = _FakeDetector(available=False)
        receiver, detector_cls = self._setup(
            services,
            monkeypatch,
            existing_detector=old_detector,
            available=False,
        )
        new_cfg = DetectionConfig(enabled=True, confidence=0.9)

        services.swap_detector(new_cfg)

        new_detector = detector_cls.instances[0]
        # No pipeline rebuild attempted – both ends are unavailable
        # so the pipeline has no detection branch to drop or wire.
        assert receiver.swap_detector_calls == []
        # Reference replaced.
        assert services._person_detector is new_detector
        # Old detector stopped to drop any stale worker.
        assert old_detector.stopped is True

    def test_unavailable_to_available_swaps_pipeline(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Re-probe sub-branch where the new backend DOES load. Same
        path as off→on – the pipeline is rebuilt with the new
        detector wired into the appsink."""
        old_detector = _FakeDetector(available=False)
        receiver, detector_cls = self._setup(
            services,
            monkeypatch,
            existing_detector=old_detector,
            available=True,
        )
        new_cfg = DetectionConfig(enabled=True, confidence=0.9)

        services.swap_detector(new_cfg)

        new_detector = detector_cls.instances[0]
        assert receiver.swap_detector_calls == [new_detector]
        assert services._person_detector is new_detector

    def test_available_to_unavailable_rebuilds_pipeline_to_drop_branch(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When the prior detector was running (``available=True``)
        but the new one fails to load, the pipeline still has a
        detection branch wired into the OLD appsink. Rebuild via
        ``swap_detection_branch`` to drop the now-orphaned branch –
        otherwise the pipeline keeps feeding frames into a queue
        that nothing reads."""
        old_detector = _FakeDetector(available=True)
        receiver, detector_cls = self._setup(
            services,
            monkeypatch,
            existing_detector=old_detector,
            available=False,
        )
        new_cfg = DetectionConfig(enabled=True, confidence=0.9)

        services.swap_detector(new_cfg)

        new_detector = detector_cls.instances[0]
        # Pipeline rebuilt – the new (unavailable) detector takes
        # ownership of the receiver's detector slot, and the
        # rebuilt pipeline omits the detection branch because
        # ``need_detection`` is False for an unavailable detector.
        assert receiver.swap_detector_calls == [new_detector]
        assert services._person_detector is new_detector

    def test_inference_size_change_swaps_pipeline_against_fresh_detector(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``inference_size`` change with a running detector: rebuild
        the pipeline so the appsink caps match the new detector's
        ``input_resolution``."""
        old_detector = _FakeDetector()
        receiver, detector_cls = self._setup(
            services,
            monkeypatch,
            existing_detector=old_detector,
        )
        new_cfg = DetectionConfig(enabled=True, inference_size=640)

        services.swap_detector(new_cfg)

        new_detector = detector_cls.instances[0]
        assert receiver.swap_detector_calls == [new_detector]
        assert services._person_detector is new_detector

    def test_failure_attempts_rollback_to_prior_detector(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """On forward swap failure, orchestrator rebuilds against prior
        detector and reports the failure so the config is reverted."""
        old_detector = _FakeDetector()
        # Forward swap raises; rollback succeeds.
        receiver = _RecordingReceiver(
            swap_raises=[RuntimeError("new pipeline failed"), None],
        )
        _, detector_cls = self._setup(
            services,
            monkeypatch,
            receiver=receiver,
            existing_detector=old_detector,
        )
        new_cfg = DetectionConfig(enabled=True, confidence=0.95)
        failed: list[bool] = []

        services.swap_detector(new_cfg, on_failure=lambda: failed.append(True))

        assert failed == [True]
        new_detector = detector_cls.instances[0]
        # First call: forward swap with the new detector.
        assert receiver.swap_detector_calls[0] is new_detector
        # Second call: rollback to prior detector.
        assert receiver.swap_detector_calls[1] is old_detector
        # Reference restored to the old detector after rollback-success.
        assert services._person_detector is old_detector

    def test_rollback_failure_clears_detector_reference(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """When BOTH the forward swap AND the rollback raise, the
        receiver is in a known-bad state. Drop the detector
        reference so subsequent reload passes route through the
        off→on branch again instead of trying to call
        ``reload_config`` on a half-applied detector."""
        old_detector = _FakeDetector()
        receiver = _RecordingReceiver(
            swap_raises=[
                RuntimeError("primary failure"),
                RuntimeError("rollback also broke"),
            ],
        )
        _, _ = self._setup(
            services,
            monkeypatch,
            receiver=receiver,
            existing_detector=old_detector,
        )
        new_cfg = DetectionConfig(enabled=True, confidence=0.95)

        failed: list[bool] = []
        with caplog.at_level("ERROR", logger="openfollow.services"):
            services.swap_detector(new_cfg, on_failure=lambda: failed.append(True))

        assert failed == [True]
        assert any("primary failure" in str(r.exc_info[1]) for r in caplog.records if r.exc_info)

        # Rollback was attempted – both swap calls happened.
        assert len(receiver.swap_detector_calls) == 2
        # Detector reference cleared so subsequent reload pass starts
        # fresh through the off→on branch.
        assert services._person_detector is None
        assert any("rollback to prior detector failed" in r.message for r in caplog.records)

    @staticmethod
    def _deferred(services: AppRuntimeServices) -> tuple[list[Any], list[Any]]:
        """Hold work handed off and back instead of running it, to run in an order a test picks."""
        off_main: list[Any] = []
        on_main: list[Any] = []
        services._off_main_thread = off_main.append
        services._on_main_thread = on_main.append
        return off_main, on_main

    @staticmethod
    def _run_held(off_main: list[Any], on_main: list[Any]) -> None:
        """Run held work in hand-off order until none is left."""
        while off_main or on_main:
            (off_main or on_main).pop(0)()

    def test_the_detector_is_not_built_on_the_calling_thread(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        receiver, detector_cls = self._setup(services, monkeypatch)
        off_main, on_main = self._deferred(services)

        services.swap_detector(DetectionConfig(enabled=True))

        assert detector_cls.instances == []
        off_main.pop()()
        assert len(detector_cls.instances) == 1
        assert receiver.swap_detector_calls == []
        on_main.pop()()
        assert receiver.swap_detector_calls == detector_cls.instances
        assert services._person_detector is detector_cls.instances[0]

    def test_a_build_a_later_change_overtook_is_dropped(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        receiver, detector_cls = self._setup(services, monkeypatch)
        off_main, on_main = self._deferred(services)

        services.swap_detector(DetectionConfig(enabled=True, confidence=0.5))
        services.swap_detector(DetectionConfig(enabled=True, confidence=0.7))
        self._run_held(off_main, on_main)

        first, second = detector_cls.instances
        assert first.stop_calls == 1
        assert receiver.swap_detector_calls == [second]
        assert services._person_detector is second

    def test_switching_off_drops_a_detector_still_being_built(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        receiver, detector_cls = self._setup(services, monkeypatch)
        off_main, on_main = self._deferred(services)
        failed: list[bool] = []

        services.swap_detector(DetectionConfig(enabled=True), on_failure=lambda: failed.append(True))
        services.apply_detection_change(DetectionConfig(enabled=False))
        off_main.pop()()
        on_main.pop()()

        assert detector_cls.instances[0].stop_calls == 1
        assert receiver.swap_detector_calls == []
        assert services._person_detector is None
        assert failed == []

    def test_a_detector_that_cannot_be_built_reverts_the_change(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        receiver, _ = self._setup(services, monkeypatch)
        from openfollow.video import detection as detection_mod

        def broken(_cfg: Any) -> Any:
            raise RuntimeError("cv2 missing")

        monkeypatch.setattr(detection_mod, "PersonDetector", broken)
        failed: list[bool] = []

        services.swap_detector(DetectionConfig(enabled=True), on_failure=lambda: failed.append(True))

        assert failed == [True]
        assert receiver.swap_detector_calls == []

    def test_an_overtaken_build_that_fails_reverts_nothing(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._setup(services, monkeypatch)
        from openfollow.video import detection as detection_mod

        def broken(_cfg: Any) -> Any:
            raise RuntimeError("cv2 missing")

        monkeypatch.setattr(detection_mod, "PersonDetector", broken)
        off_main, on_main = self._deferred(services)
        failed: list[str] = []

        services.swap_detector(DetectionConfig(enabled=True), on_failure=lambda: failed.append("first"))
        services.swap_detector(DetectionConfig(enabled=True), on_failure=lambda: failed.append("second"))
        self._run_held(off_main, on_main)

        assert failed == ["second"]

    def test_a_receiver_gone_while_the_detector_was_built_reverts_the_change(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._setup(services, monkeypatch)
        off_main, on_main = self._deferred(services)
        failed: list[bool] = []

        services.swap_detector(DetectionConfig(enabled=True), on_failure=lambda: failed.append(True))
        services._app._video_receiver = None
        off_main.pop()()
        on_main.pop()()

        assert failed == [True]

    def test_the_detection_module_is_not_loaded_on_the_calling_thread(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its first import loads cv2 and onnxruntime, which takes long enough to stall the frame clock."""
        import sys
        import types

        receiver, detector_cls = self._setup(services, monkeypatch)
        loaded_on: list[threading.Thread] = []

        class _DetectionModule(types.ModuleType):
            def __getattr__(self, name: str) -> Any:
                if name != "PersonDetector":
                    raise AttributeError(name)
                loaded_on.append(threading.current_thread())
                return detector_cls

        monkeypatch.setitem(sys.modules, "openfollow.video.detection", _DetectionModule("openfollow.video.detection"))
        off_main, on_main = self._deferred(services)

        services.swap_detector(DetectionConfig(enabled=True))
        assert loaded_on == []
        self._run_held(off_main, on_main)

        assert len(loaded_on) == 1
        assert receiver.swap_detector_calls == detector_cls.instances

    def test_one_detector_is_built_at_a_time_and_the_newest_change_is_built_next(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        receiver, detector_cls = self._setup(services, monkeypatch)
        off_main, on_main = self._deferred(services)
        newest = DetectionConfig(enabled=True, confidence=0.9)

        services.swap_detector(DetectionConfig(enabled=True, confidence=0.5))
        services.swap_detector(DetectionConfig(enabled=True, confidence=0.7))
        services.swap_detector(newest)
        assert len(off_main) == 1
        off_main.pop()()
        on_main.pop()()
        assert len(off_main) == 1
        off_main.pop()()
        on_main.pop()()

        first, last = detector_cls.instances
        assert first.stop_calls == 1
        assert last.cfg is newest
        assert receiver.swap_detector_calls == [last]
        assert off_main == on_main == []

    def test_switching_off_drops_a_build_still_waiting_its_turn(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        receiver, detector_cls = self._setup(services, monkeypatch)
        off_main, on_main = self._deferred(services)

        services.swap_detector(DetectionConfig(enabled=True, confidence=0.5))
        services.swap_detector(DetectionConfig(enabled=True, confidence=0.7))
        services.apply_detection_change(DetectionConfig(enabled=False))
        off_main.pop()()
        on_main.pop()()

        assert len(detector_cls.instances) == 1
        assert off_main == []
        assert receiver.swap_detector_calls == []

    def test_a_build_is_pending_until_it_lands_or_detection_is_switched_off(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._setup(services, monkeypatch)
        off_main, on_main = self._deferred(services)
        assert services.detector_build_pending is False

        services.swap_detector(DetectionConfig(enabled=True))
        assert services.detector_build_pending is True
        off_main.pop()()
        assert services.detector_build_pending is True
        on_main.pop()()
        assert services.detector_build_pending is False

        services.swap_detector(DetectionConfig(enabled=True, confidence=0.6))
        services.swap_detector(DetectionConfig(enabled=True, confidence=0.7))
        assert services.detector_build_pending is True
        services.apply_detection_change(DetectionConfig(enabled=False))
        assert services.detector_build_pending is False

    def test_shutdown_drops_a_detector_still_being_built(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        receiver, detector_cls = self._setup(services, monkeypatch)
        off_main, on_main = self._deferred(services)

        services.swap_detector(DetectionConfig(enabled=True))
        services.shutdown()
        off_main.pop()()
        on_main.pop()()

        assert detector_cls.instances[0].stop_calls == 1
        assert receiver.swap_detector_calls == []
        assert services._person_detector is None

    def test_skip_rebuild_blocked_when_receiver_still_has_available_branch(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        old_detector = _FakeDetector(available=True)
        receiver = _RecordingReceiver(
            swap_raises=[
                RuntimeError("primary failure"),
                RuntimeError("rollback also broke"),
            ],
        )
        _, detector_cls = self._setup(
            services,
            monkeypatch,
            receiver=receiver,
            existing_detector=old_detector,
        )

        # Step 1: drive the rollback-failure path so the orchestrator
        # clears ``self._person_detector`` while the receiver retains
        # an available detector reference (assignment happens inside
        # ``swap_detection_branch`` before the raise).
        failed: list[bool] = []
        with caplog.at_level("ERROR", logger="openfollow.services"):
            services.swap_detector(
                DetectionConfig(enabled=True, confidence=0.9),
                on_failure=lambda: failed.append(True),
            )
        assert failed == [True]

        assert services._person_detector is None
        assert receiver._detector is not None
        assert receiver._detector.available is True

        # Step 2: a follow-up swap to a fresh unavailable detector.
        # Without the cross-check fix, ``old_was_available`` would be
        # False (services view) and the fast path would skip the
        # rebuild, leaving the orphan branch wired.
        _FakePersonDetector.available_default = False
        services.swap_detector(
            DetectionConfig(enabled=True, confidence=0.5),
        )

        new_detector = detector_cls.instances[-1]
        # Three swap calls total: forward (raised), rollback (raised),
        # and the rebuild from the follow-up call. Without the fix the
        # third call would never reach ``swap_detection_branch``.
        assert len(receiver.swap_detector_calls) == 3
        assert receiver.swap_detector_calls[-1] is new_detector
        assert services._person_detector is new_detector

    def test_pipeline_stuck_error_skips_rollback(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """``PipelineStuckError`` is the one failure mode where
        rollback is unsafe – the rollback would re-attach the shared
        sink to a new pipeline while the old one is still alive.
        Mirrors ``swap_video``: re-raise WITHOUT a rollback attempt."""
        from openfollow.video.receiver import PipelineStuckError

        old_detector = _FakeDetector()
        receiver = _RecordingReceiver(
            swap_raises=[PipelineStuckError("prior pipeline stuck"), None],
        )
        _, _ = self._setup(
            services,
            monkeypatch,
            receiver=receiver,
            existing_detector=old_detector,
        )
        new_cfg = DetectionConfig(enabled=True, confidence=0.95)

        failed: list[bool] = []
        with caplog.at_level("ERROR", logger="openfollow.services"):
            services.swap_detector(new_cfg, on_failure=lambda: failed.append(True))

        assert failed == [True]
        # Forward swap attempted exactly once – no rollback call.
        assert len(receiver.swap_detector_calls) == 1
        # Detector reference NOT mutated – the swap never reached the
        # update line, and skipping a rollback means the prior detector
        # is still attached. The dispatcher reverts stored config to
        # match.
        assert services._person_detector is old_detector
        assert any("blocked by stuck prior pipeline" in r.message for r in caplog.records)

    def test_raises_when_video_receiver_is_none(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If ``_video_receiver`` is None when the dispatcher routes
        a detection swap here, the swap can't apply. Silently
        returning would let ``_apply_with_fallback`` treat it as a
        success and commit ``app._config.detection`` to the new cfg
        even though no runtime change happened. Raise so the
        dispatcher reverts. Mirrors ``swap_video``'s same guard."""
        services._app._video_receiver = None
        new_cfg = DetectionConfig(enabled=True, confidence=0.9)

        with pytest.raises(RuntimeError, match="not initialised"):
            services.swap_detector(new_cfg)


# --------------------------------------------------------------------------- #
# apply_station_iface_change – planes that inherit the station interface
# --------------------------------------------------------------------------- #


class TestApplyStationIfaceChange:
    """Only planes with a blank pin follow the station default; a plane with
    its own pin must not be touched when the station moves."""

    def _services_with_otp(self, services: AppRuntimeServices, source_iface: str, *, enabled: bool = True):
        from dataclasses import replace

        services._app._config = replace(
            services._app._config,
            otp_output=OtpOutputConfig(
                enabled=enabled,
                system_number=1,
                port=5568,
                source_iface=source_iface,
            ),
        )
        calls: list[OtpOutputConfig] = []
        services.apply_otp_output_change = calls.append  # type: ignore[method-assign]
        return calls

    def test_blank_pin_is_repointed(self, services: AppRuntimeServices) -> None:
        services._app._otp_server = _FakeOtpServer()
        calls = self._services_with_otp(services, "")
        services.apply_station_iface_change()
        assert len(calls) == 1

    def test_own_pin_is_left_alone(self, services: AppRuntimeServices) -> None:
        """OTP pinned to its own interface is unaffected by the station moving –
        repointing it would silently override the operator's choice."""
        services._app._config.network_mode = "advanced"
        services._app._otp_server = _FakeOtpServer()
        calls = self._services_with_otp(services, "eth1")
        services.apply_station_iface_change()
        assert calls == []

    def test_disabled_output_is_left_alone(self, services: AppRuntimeServices) -> None:
        services._app._otp_server = _FakeOtpServer()
        calls = self._services_with_otp(services, "", enabled=False)
        services.apply_station_iface_change()
        assert calls == []

    def test_no_running_server_is_a_no_op(self, services: AppRuntimeServices) -> None:
        services._app._otp_server = None
        calls = self._services_with_otp(services, "")
        services.apply_station_iface_change()
        assert calls == []

    def _record_rttrpm(self, services: AppRuntimeServices, source_iface: str, *, enabled: bool = True):
        from dataclasses import replace

        services._app._config = replace(
            services._app._config,
            rttrpm_output=RttrpmOutputConfig(enabled=enabled, source_iface=source_iface),
        )
        calls: list[RttrpmOutputConfig] = []
        services.apply_rttrpm_output_change = calls.append  # type: ignore[method-assign]
        return calls

    def test_a_blank_pin_rttrpm_follows_even_when_it_is_not_running(self, services: AppRuntimeServices) -> None:
        """A station interface that was down at boot left no server to restart."""
        services._app._rttrpm_server = None
        calls = self._record_rttrpm(services, "")
        services.apply_station_iface_change()
        assert len(calls) == 1

    @pytest.mark.parametrize(("pin", "enabled"), [("eth1", True), ("", False)], ids=["own-pin", "disabled"])
    def test_rttrpm_with_its_own_pin_or_switched_off_is_left_alone(
        self, services: AppRuntimeServices, pin: str, enabled: bool
    ) -> None:
        services._app._config.network_mode = "advanced"
        calls = self._record_rttrpm(services, pin, enabled=enabled)
        services.apply_station_iface_change()
        assert calls == []

    def test_one_follower_failing_does_not_hold_the_others_back(self, services: AppRuntimeServices) -> None:
        services._app._otp_server = _FakeOtpServer()
        self._services_with_otp(services, "")

        def _otp_fails(_cfg: OtpOutputConfig) -> None:
            raise OSError("otp would not move")

        services.apply_otp_output_change = _otp_fails  # type: ignore[method-assign]
        rttrpm_calls = self._record_rttrpm(services, "")
        with pytest.raises(OSError, match="otp would not move"):
            services.apply_station_iface_change()
        assert len(rttrpm_calls) == 1


class TestOtpLiveRestartOnADownInterface:
    """The live path has the same hole as init: restarting with "" rebinds via
    the OS routing table, so a save while the interface is dark would move the
    output rather than stop it."""

    def test_stops_instead_of_restarting(self, services: AppRuntimeServices, monkeypatch) -> None:
        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils,
            "resolve_plane_source_ip",
            lambda pin, station="": ("", "down"),
        )

        class _Server:
            def __init__(self) -> None:
                self.stopped = 0
                self.restarts = 0
                self._system_number = 1
                self._port = 5568
                self._source_ip = "192.168.1.5"
                self._source_iface = "eth0"
                self._priority = 100

            def stop(self) -> None:
                self.stopped += 1

            def restart(self, **_kwargs: Any) -> None:
                self.restarts += 1

        server = _Server()
        services._app._otp_server = server
        services.apply_otp_output_change(
            OtpOutputConfig(enabled=True, system_number=1, port=5568, source_iface="eth_gone")
        )
        assert (server.stopped, server.restarts) == (1, 0)


class TestStationIfaceHotReloadFailsClosed:
    """A live Save must behave the same as a reboot on the same config.

    Startup refuses to start PSN when the configured station interface has no
    address. The hot-reload path used to resolve through the fail-open chain,
    so the identical config moved PSN onto the OS-primary interface after a
    Save and stopped it after a restart - and the panel meanwhile rendered
    "<iface> is down".
    """

    def _apply_iface_change(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
        *,
        new_iface: str,
        new_mcast: str | None = None,
    ) -> tuple[list[str], list[str]]:
        """Drive the dispatcher for a station-interface change on a host where
        ``new_iface`` does not exist. Returns (rebind calls, suspend calls)."""
        from openfollow import net_utils

        monkeypatch.setattr(net_utils.psutil, "net_if_addrs", dict)
        monkeypatch.setattr(net_utils, "get_primary_local_ipv4", lambda default="": "10.0.0.1")

        rebinds: list[str] = []
        suspends: list[str] = []
        monkeypatch.setattr(
            services,
            "apply_psn_source_ip_change",
            lambda ip, **_kw: rebinds.append(ip),
        )
        monkeypatch.setattr(services, "suspend_psn_planes", lambda **_kw: suspends.append("suspended"))
        monkeypatch.setattr(services, "apply_station_iface_change", lambda: None)

        app = services._app
        app._runtime_services = services
        app._refresh_psn_source_advisory = lambda: None  # type: ignore[method-assign]
        new_cfg = replace(
            app._config,
            psn_source_iface=new_iface,
            **({"psn_mcast_ip": new_mcast} if new_mcast else {}),
        )
        apply_runtime_config_changes(app, new_cfg)
        return rebinds, suspends

    def test_down_iface_suspends_instead_of_rebinding(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rebinds, suspends = self._apply_iface_change(services, monkeypatch, new_iface="ghost0")
        assert suspends == ["suspended"]
        assert rebinds == [], f"PSN was rebound to {rebinds!r} instead of stopping"

    def test_down_iface_suspends_on_the_combined_mcast_path(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Changing the multicast group in the same Save must not reopen the
        fall-through the single-field path just closed."""
        rebinds, suspends = self._apply_iface_change(
            services,
            monkeypatch,
            new_iface="ghost0",
            new_mcast="236.10.10.11",
        )
        assert suspends == ["suspended"]
        assert rebinds == []

    def test_a_live_interface_still_rebinds(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The fail-closed branch must not swallow the normal case."""
        import socket
        from types import SimpleNamespace

        from openfollow import net_utils

        monkeypatch.setattr(
            net_utils.psutil,
            "net_if_addrs",
            lambda: {"eth9": [SimpleNamespace(family=socket.AF_INET, address="172.16.9.9")]},
        )
        rebinds: list[str] = []
        suspends: list[str] = []
        monkeypatch.setattr(services, "apply_psn_source_ip_change", lambda ip, **_kw: rebinds.append(ip))
        monkeypatch.setattr(services, "suspend_psn_planes", lambda **_kw: suspends.append("suspended"))
        monkeypatch.setattr(services, "apply_station_iface_change", lambda: None)
        app = services._app
        app._runtime_services = services
        app._refresh_psn_source_advisory = lambda: None  # type: ignore[method-assign]
        apply_runtime_config_changes(app, replace(app._config, psn_source_iface="eth9"))
        assert rebinds == ["172.16.9.9"]
        assert suspends == []


class TestSuspendPsnPlanes:
    def test_stops_both_directions(self, services: AppRuntimeServices) -> None:
        """Both sides stop, or the station answers on one interface while
        advertising another."""

        class _Stoppable:
            def __init__(self) -> None:
                self.stopped = False

            def stop(self) -> None:
                self.stopped = True

        server = _Stoppable()
        receiver = _Stoppable()
        services._app._server = server  # type: ignore[assignment]
        services._app._psn_receiver = receiver  # type: ignore[assignment]
        services.suspend_psn_planes()
        assert server.stopped is True
        assert receiver.stopped is True

    def test_tolerates_planes_that_never_started(self, services: AppRuntimeServices) -> None:
        services._app._server = None
        services._app._psn_receiver = None
        services.suspend_psn_planes()  # must not raise
        services.suspend_psn_planes(mcast_ip="236.10.10.20")

    @pytest.mark.parametrize(("given", "expected"), [({}, []), ({"mcast_ip": "236.10.10.20"}, ["236.10.10.20"])])
    def test_a_group_given_is_where_both_directions_resume(
        self, services: AppRuntimeServices, given: dict[str, str], expected: list[str]
    ) -> None:
        events: list[str] = []
        services._app._server = SimpleNamespace(  # type: ignore[assignment]
            stop=lambda: events.append("server stopped"), set_mcast_ip=events.append
        )
        services._app._psn_receiver = SimpleNamespace(  # type: ignore[assignment]
            stop=lambda: events.append("receiver stopped"), set_group=events.append
        )
        services.suspend_psn_planes(**given)
        assert events == ["server stopped", "receiver stopped", *expected, *expected]

    @pytest.mark.parametrize("mode", ["simple", "advanced"])
    def test_the_station_interface_is_named_by_its_label(self, services: AppRuntimeServices, caplog, mode) -> None:
        services._app._server = None
        services._app._psn_receiver = None
        services._app._config.network_mode = mode
        services._app._config.psn_source_iface = "eth0"
        services._app._config.interface_labels = {"eth0": "Show LAN"}
        with caplog.at_level(logging.ERROR):
            services.suspend_psn_planes()
        assert "psn_source_iface Show LAN (eth0) has no address" in caplog.text


class TestStationFollowersDoNotBindOnADownInterface:
    """``_resolved_source_ip()`` collapses "configured but down" into ``""``,
    and every socket reads an empty source as auto-detect.

    PSN output already refused to start in that state, but the receiver and the
    marker-catalog sync took the collapsed value - so a station whose interface
    was down stopped sending while still joining the multicast group, and
    trading marker names with peers, on whatever interface the OS picked. Those
    are the surfaces that carry this station's identity.
    """

    @staticmethod
    def _down_station(services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> None:
        services._app._config = replace(services._app._config, psn_source_iface="ghost0")
        from openfollow import net_utils

        monkeypatch.setattr(net_utils.psutil, "net_if_addrs", dict)
        monkeypatch.setattr(net_utils, "get_primary_local_ipv4", lambda default="": "10.0.0.1")

    def test_psn_receiver_does_not_start(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> None:
        self._down_station(services, monkeypatch)
        built: list[object] = []
        started: list[int] = []
        monkeypatch.setattr(
            services_module,
            "PsnReceiver",
            lambda **kw: built.append(kw) or SimpleNamespace(start=lambda: started.append(1)),
        )
        services._app._psn_receiver = None
        services.init_psn_receiver()
        assert started == [], "receiver joined the multicast group on a down interface"
        assert built and built[0]["source_ip"] == "", "receiver was handed a borrowed address"
        assert services._app._psn_receiver is not None, (
            "a receiver that is absent cannot be repointed when the interface returns"
        )

    def test_psn_output_returns_when_the_interface_comes_back(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The gap this shape exists to close.

        A station booted with its pinned interface dark used to leave ``_server``
        None, which skips markers and every dependent output for the life of the
        process - and the observer's recovery only repoints a server that
        already exists, so it logged that output had resumed while nothing had.
        """
        self._down_station(services, monkeypatch)
        factory = _FakePsnServerFactory()
        monkeypatch.setattr(services_module, "PsnServer", factory)
        services.init_psn()
        server = services._app._server
        assert server is not None and server.start_called is False

        # The cable goes back in and the observer repoints the plane.
        services._app._psn_receiver = None
        services.apply_psn_source_ip_change("192.168.4.20")

        assert server.rebind_calls == ["192.168.4.20"], (
            "PSN never came back after the interface returned; it needs a restart"
        )

    def test_psn_receiver_still_starts_on_a_live_interface(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The refusal must not swallow the ordinary case."""
        from openfollow import net_utils

        services._app._config = replace(services._app._config, psn_source_iface="eth0")
        monkeypatch.setattr(
            net_utils.psutil,
            "net_if_addrs",
            lambda: {"eth0": [SimpleNamespace(family=socket.AF_INET, address="192.168.9.9")]},
        )
        built: list[dict] = []
        monkeypatch.setattr(
            services_module,
            "PsnReceiver",
            lambda **kw: built.append(kw) or SimpleNamespace(start=lambda: None),
        )
        services.init_psn_receiver()
        assert [k["source_ip"] for k in built] == ["192.168.9.9"]

    def test_resolved_source_ip_still_collapses_for_display_callers(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stats IP and the online-sync worker tolerate an unknown address;
        only the binding callers need the distinction."""
        self._down_station(services, monkeypatch)
        assert services._resolved_source_ip() == ""
        assert services.station_source_ip_or_none() is None


class TestRttrpmOnLoopback:
    """Loopback reaches only this Mac: a destination elsewhere is not sent through it."""

    def _on_lo0(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
        import socket as _socket

        from openfollow import net_utils

        monkeypatch.setattr(net_utils, "LOOPBACK_OFFERED", True)
        monkeypatch.setattr(
            net_utils.psutil,
            "net_if_addrs",
            lambda: {"lo0": [SimpleNamespace(family=_socket.AF_INET, address="127.0.0.1")]},
        )
        monkeypatch.setattr(services_module, "RttrpmServer", _FakeRttrpmServer)
        services._app._rttrpm_server = None
        # Simple mode: the station-wide interface carries every output.
        services._app._config = replace(
            services._app._config, psn_source_iface="lo0", rttrpm_output=RttrpmOutputConfig(enabled=True, host=host)
        )

    def test_a_destination_off_this_mac_is_not_started(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        every_feature_on: None,
    ) -> None:
        self._on_lo0(services, monkeypatch, "192.0.2.50")
        services.init_rttrpm()
        assert services._app._rttrpm_server is None
        assert "loopback reaches only this mac" in caplog.text
        # The Operator Screen says so too, until the output is switched off.
        assert services._status_flags["rttrpm_loopback"] == ("error", "RTTrPM: Loopback reaches only this Mac")
        services.apply_rttrpm_output_change(RttrpmOutputConfig(enabled=False))
        assert services._status_flags["rttrpm_loopback"] is None

    def test_a_destination_on_this_mac_is_sent(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, every_feature_on: None
    ) -> None:
        self._on_lo0(services, monkeypatch, "127.0.0.1")
        services.init_rttrpm()
        assert services._app._rttrpm_server is not None
        assert services._status_flags["rttrpm_loopback"] is None

    def test_a_destination_moved_onto_this_mac_clears_the_row(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, every_feature_on: None
    ) -> None:
        self._on_lo0(services, monkeypatch, "192.0.2.50")
        services.init_rttrpm()
        # As a save does: the config first, then the live apply.
        moved = RttrpmOutputConfig(enabled=True, host="127.0.0.1")
        services._app._config = replace(services._app._config, rttrpm_output=moved)
        services.apply_rttrpm_output_change(moved)
        assert services._status_flags["rttrpm_loopback"] is None

    def test_a_stranded_destination_gives_the_observer_no_plane_to_revive(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, every_feature_on: None
    ) -> None:
        self._on_lo0(services, monkeypatch, "192.0.2.50")
        planes = {plane.label: plane for plane in services._build_network_planes()}
        assert planes["RTTrPM output"].enabled() is False


# --------------------------------------------------------------------------- #
# Output axes
# --------------------------------------------------------------------------- #


class _AxesRecorder:
    def __init__(self) -> None:
        self.axes: list[str] = []

    def set_axes(self, axes: Any) -> None:
        self.axes.append(axes.code)


class TestOutputAxes:
    @pytest.fixture(autouse=True)
    def _hermetic_iface(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from openfollow import net_utils

        monkeypatch.setattr(net_utils, "resolve_plane_source_ip", lambda pin, station="": ("", "none"))

    def test_every_output_starts_on_its_configured_axes(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        services._app._config = replace(
            services._app._config,
            psn_source_iface="",
            psn_axes_up="y_upstage",
            otp_output=OtpOutputConfig(enabled=True, axes_up="y_toward_audience"),
            rttrpm_output=RttrpmOutputConfig(enabled=True, axes_swap_xy=True),
        )
        factory = _FakePsnServerFactory()
        monkeypatch.setattr(services_module, "PsnServer", factory)
        monkeypatch.setattr(services_module, "PsnReceiver", _FakePsnReceiver)
        monkeypatch.setattr(services_module, "OtpServer", _FakeOtpServer)
        monkeypatch.setattr(services_module, "RttrpmServer", _FakeRttrpmServer)
        services._app._controlled_ids = []

        services.init_psn()
        services._app._server = None
        services.init_psn_receiver()
        services._app._server = _FakePsnServer()
        services.init_otp()
        services.init_rttrpm()

        assert factory.last_kwargs["axes"].code == "X,Z,Y"
        assert services._app._psn_receiver.kwargs["axes"].code == "X,Z,Y"
        assert services._app._otp_server.kwargs["axes"].code == "X,Z,-Y"
        assert services._app._rttrpm_server.kwargs["axes"].code == "Y,X,Z"

    def test_the_web_server_advertises_the_psn_axes_from_the_start(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow import web

        monkeypatch.setattr(web, "ConfigWebServer", _FakeWebServer)
        services._preview_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._snapshot_provider = SimpleNamespace(get_snapshot=lambda: None)
        services._app._config = replace(services._app._config, psn_axes_flip_y=True, psn_mcast_ip="236.10.10.20")

        services.init_web_server()
        assert services._app._web_server.kwargs["psn_axes"] == "X,-Y,Z"
        assert services._app._web_server.kwargs["psn_group"] == "236.10.10.20"

    @pytest.mark.parametrize(
        ("configured", "advertised"),
        [("236.10.10.20", "236.10.10.20"), ("192.0.2.1", "236.10.10.10"), ("", "236.10.10.10")],
    )
    def test_the_beacon_names_the_configured_psn_group(
        self, services: AppRuntimeServices, configured: str, advertised: str
    ) -> None:
        groups: list[str] = []
        services._app._web_server = SimpleNamespace(update_psn_group=groups.append)
        services._app._config = replace(services._app._config, psn_mcast_ip=configured)

        services.advertise_psn_group()

        assert groups == [advertised]

    def test_a_psn_axes_change_reaches_the_sender_the_receiver_and_the_beacon(
        self, services: AppRuntimeServices
    ) -> None:
        server, receiver = _AxesRecorder(), _AxesRecorder()
        advertised: list[str] = []
        services._app._server = server
        services._app._psn_receiver = receiver
        services._app._web_server = SimpleNamespace(update_psn_axes=advertised.append)
        services._app._config = replace(services._app._config, psn_axes_up="y_toward_audience")

        services.apply_psn_axes_change()

        assert server.axes == receiver.axes == advertised == ["X,Z,-Y"]

    def test_an_output_axes_change_reaches_both_senders(self, services: AppRuntimeServices) -> None:
        otp, rttrpm = _AxesRecorder(), _AxesRecorder()
        services._app._otp_server = otp
        services._app._rttrpm_server = rttrpm
        services._app._config = replace(
            services._app._config,
            otp_output=OtpOutputConfig(axes_flip_x=True),
            rttrpm_output=RttrpmOutputConfig(axes_up="y_upstage"),
        )

        services.apply_output_axes_change()

        assert (otp.axes, rttrpm.axes) == (["-X,Y,Z"], ["X,Z,Y"])

    def test_no_running_output_is_no_error(self, services: AppRuntimeServices) -> None:
        for name in ("_server", "_psn_receiver", "_web_server", "_otp_server", "_rttrpm_server"):
            setattr(services._app, name, None)
        services.apply_psn_axes_change()
        services.apply_output_axes_change()
        services.advertise_psn_group()


class TestStationPower:
    """Restarting or shutting down the computer from the web or the Operator Screen."""

    @pytest.fixture
    def power(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
        from openfollow.runtime import station_power

        monkeypatch.setattr(services_module, "clear_detached_update_state", lambda: None)
        ran: list[str] = []
        offered = {station_power.RESTART, station_power.SHUTDOWN}
        services.station_power = SimpleNamespace(refresh=lambda: frozenset(offered), run=ran.append)  # type: ignore[assignment]
        services._app._web_commands = services_module.WebCommandQueue()
        services._on_main_thread = lambda work: work()  # type: ignore[assignment]
        recording = _FakeRecording()
        services._recording = recording  # type: ignore[assignment]
        return SimpleNamespace(ran=ran, offered=offered, recording=recording, station_power=station_power)

    @pytest.mark.parametrize(
        ("action", "reason"),
        [("restart", "recording:station_restart"), ("shutdown", "recording:station_shutdown")],
    )
    def test_a_recording_ends_with_the_action_as_its_reason_then_systemd_is_asked(
        self, services: AppRuntimeServices, power: SimpleNamespace, action: str, reason: str
    ) -> None:
        assert services.power_station(action) is None
        assert power.recording.order == [reason]
        assert power.ran == [action]
        assert services._app._web_commands.request_deb_update("openfollow") is False

    @pytest.mark.parametrize("second", ["restart", "shutdown"])
    def test_a_second_action_while_one_runs_changes_nothing(
        self, services: AppRuntimeServices, power: SimpleNamespace, second: str
    ) -> None:
        assert services.power_station("restart") is None
        assert services.power_station(second) is power.station_power.STARTED["restart"]
        assert power.ran == ["restart"]
        assert power.recording.order == ["recording:station_restart"]

    def test_an_action_this_station_does_not_offer_runs_nothing(
        self, services: AppRuntimeServices, power: SimpleNamespace
    ) -> None:
        power.offered.discard("shutdown")
        assert services.power_station("shutdown") is power.station_power.NOT_OFFERED
        assert power.ran == []
        assert power.recording.order == []

    def test_a_running_update_refuses_it_and_keeps_the_recording(
        self, services: AppRuntimeServices, power: SimpleNamespace
    ) -> None:
        services._app._web_commands.set_update_status("running")
        assert services.power_station("restart") is power.station_power.UPDATE_RUNNING
        assert power.ran == []
        assert power.recording.order == []

    def test_no_update_starts_while_the_recording_ends(
        self, services: AppRuntimeServices, power: SimpleNamespace
    ) -> None:
        queue = services._app._web_commands
        started: list[bool] = []
        services._on_main_thread = lambda work: (started.append(queue.request_deb_update("openfollow")), work())  # type: ignore[assignment,func-returns-value]
        assert services.power_station("restart") is None
        assert started == [False]
        assert power.ran == ["restart"]

    def test_the_command_runs_outside_the_queue_locks(
        self, services: AppRuntimeServices, power: SimpleNamespace
    ) -> None:
        queue = services._app._web_commands
        free: list[bool] = []

        def run(_action: str) -> None:
            free.append(queue._update_lock.acquire(blocking=False))
            queue._update_lock.release()

        services.station_power.run = run  # type: ignore[attr-defined]
        services.power_station("shutdown")
        assert free == [True]

    def test_a_recording_end_that_fails_releases_the_station(
        self, services: AppRuntimeServices, power: SimpleNamespace
    ) -> None:
        def stop(reason: str = "operator", detail: str = "") -> None:
            raise RuntimeError("disk gone")

        power.recording.stop = stop
        with pytest.raises(RuntimeError):
            services.power_station("restart")
        assert power.ran == []
        assert services._app._web_commands.request_deb_update("openfollow") is True

    def test_a_command_that_raises_otherwise_releases_the_station(
        self, services: AppRuntimeServices, power: SimpleNamespace
    ) -> None:
        def run(_action: str) -> None:
            raise OSError("no sudo")

        services.station_power.run = run  # type: ignore[attr-defined]
        with pytest.raises(OSError):
            services.power_station("restart")
        assert services._app._web_commands.request_deb_update("openfollow") is True

    def test_a_main_loop_that_does_not_answer_does_not_stop_it(
        self, services: AppRuntimeServices, power: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(services_module, "_RECORDING_ANSWER_S", 0.01)
        services._on_main_thread = lambda work: None  # type: ignore[assignment]
        assert services.power_station("shutdown") is None
        assert power.ran == ["shutdown"]

    def test_a_refused_command_says_why_and_lets_updates_start_again(
        self, services: AppRuntimeServices, power: SimpleNamespace
    ) -> None:
        from openfollow.privilege.broker import PrivilegeError

        def refused(_action: str) -> None:
            raise PrivilegeError("sudo: a password is required")

        services.station_power.run = refused  # type: ignore[attr-defined]
        assert services.power_station("restart") == power.station_power.Refusal(
            "The station could not be restarted.", "Details in Logs."
        )
        assert services._app._web_commands.request_deb_update("openfollow") is True

    def test_the_probe_runs_off_the_main_loop(self, services: AppRuntimeServices) -> None:
        probed = threading.Event()
        services.station_power = SimpleNamespace(refresh=probed.set)  # type: ignore[assignment]
        services.init_station_power()
        assert probed.wait(2.0)
