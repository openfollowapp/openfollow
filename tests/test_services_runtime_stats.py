# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for ``AppRuntimeServices`` runtime-stats plumbing.

This covers:

* ``_default_runtime_stats_snapshot`` – the bootstrap payload before the
  first ``publish_runtime_stats`` tick.
* ``_resolve_detection_missing_deps`` – TTL + signature cache over
  ``check_detection_dependencies``.
* ``publish_runtime_stats`` – throttling, receiver-present / receiver-absent
  branches, and the controller + detection sub-sections.
* ``get_runtime_stats_snapshot`` – defensive deep copy + the frame-clock
  liveness overlay.
* ``update_window_title`` – the canvas title delegate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

import openfollow.input.mouse3d as mouse3d_module
import openfollow.services as services_module
from openfollow.configuration import AppConfig
from openfollow.input.mouse3d_status import DeviceState, Mouse3DDeviceStatus, Mouse3DStatus
from openfollow.marker_catalog.sync import ControlValues, PeerSelection
from openfollow.power_health import PowerState
from openfollow.services import AppRuntimeServices
from openfollow.video.failure import ConnectionPhase, SourceKind, VideoFailure
from openfollow.video.source_limits import OverLimit, SourceReading, limits_snapshot
from openfollow.web.discovery import PeerInfo

pytestmark = pytest.mark.unit

# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #


class _DummyApp:
    def __init__(self, *, config: AppConfig | None = None) -> None:
        self._config = config or AppConfig(psn_system_name="OpenFollow Test")
        self._canvas = None
        self._video_receiver = None
        self._input_manager = None
        self._last_animate_time: float | None = None
        self._last_frame_completed: float | None = None
        self._frame_stalled = False
        self._detection_pin_states: dict[int, Any] = {}


@dataclass
class _SystemStats:
    cpu_percent: float = 30.0
    ram_percent: float = 42.0
    temperature: float | None = 55.5
    ip_address: str = "10.0.0.7"
    power: PowerState = field(default_factory=PowerState)


class _FakeSystemStatsCollector:
    def __init__(self, stats: _SystemStats | None = None) -> None:
        self._stats = stats or _SystemStats()

    @property
    def stats(self) -> _SystemStats:
        return self._stats


class _FakeOverlayRenderer:
    def __init__(self, fps: float = 59.75) -> None:
        self._fps = fps

    def measured_fps(self) -> float:
        return self._fps


@dataclass
class _FakeStatusMarker:
    """Models the real marker, including that readers take one snapshot.

    ``NdiStatusMarker`` publishes its fields as an immutable unit and
    requires multi-field readers to go through ``snapshot()``; a fake that also
    answered bare property reads would let that contract be broken silently.
    """

    status: SimpleNamespace = field(default_factory=lambda: SimpleNamespace(name="PLAYING"))
    is_connected: bool = True
    reconnect_attempt: int = 2
    error_message: str = "prev reset"
    failure: VideoFailure = VideoFailure.UNAUTHORIZED
    phase: ConnectionPhase = ConnectionPhase.DECODING
    source_name: str = "CAM1"

    def snapshot(self) -> _FakeStatusMarker:
        return self


class _FakeReceiver:
    def __init__(self) -> None:
        self.status_marker = _FakeStatusMarker()
        self.resolution = (1920, 1080)
        self.source_name = "CAM1"
        self.source_selection_active = False
        self.source_framerate = 59.94
        self.source_format = "I420"
        self.source_kind = SourceKind.REMOTE
        self.source_limits: SourceReading | None = None


class _FakeDetector:
    performance_stats: dict[str, Any] = {
        "enabled": True,
        "available": True,
        "running": True,
        "model": "yolov8n.onnx",
        "interval_ms": 100,
        "inference_count": 12,
        "inference_hz": 10.0,
        "inference_avg_ms": 9.5,
        "inference_p95_ms": 12.0,
        "inference_max_ms": 18.0,
        "inference_last_ms": 9.0,
        "inference_errors": 0,
        "sample_timeouts": 0,
        "sample_failures": 0,
        "detections_last": 2,
        "detections_avg": 1.7,
        "tracked_people": 2,
        "pinned_track_id": 42,
        "last_inference_age_ms": 12.0,
    }


class _FakeMouse3DManager:
    def __init__(self, status: Mouse3DStatus | None = None) -> None:
        self._status = status or Mouse3DStatus(enabled=False, supported=True, scanned=True)

    def status(self) -> Mouse3DStatus:
        return self._status


class _FakeInputManager:
    def __init__(
        self,
        items: list[dict] | None = None,
        mouse3d: Mouse3DStatus | None = None,
        keyboard: dict[str, Any] | None = None,
    ) -> None:
        self._items = items or []
        self.mouse3d_manager = _FakeMouse3DManager(mouse3d)
        self._keyboard = keyboard or {"poller": "fallback", "devices": None}
        self.pin_capture = {"slot": None, "seconds_left": 0.0, "result": None}

    def pin_capture_status(self) -> dict:
        return dict(self.pin_capture)

    def get_controller_info(self) -> list[dict]:
        return list(self._items)

    def keyboard_status(self) -> dict[str, Any]:
        return dict(self._keyboard)


class _FakeCanvas:
    def __init__(self) -> None:
        self.title_history: list[str] = []

    def set_title(self, title: str) -> None:
        self.title_history.append(title)


# --------------------------------------------------------------------------- #
# Construction helper
# --------------------------------------------------------------------------- #


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> AppRuntimeServices:
    """Construct a bare ``AppRuntimeServices`` with every hardware
    check neutralised.  The individual tests populate the fields they
    need.
    """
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
    return AppRuntimeServices(_DummyApp())


# --------------------------------------------------------------------------- #
# _default_runtime_stats_snapshot
# --------------------------------------------------------------------------- #


class TestDefaultRuntimeStatsSnapshot:
    def test_payload_shape(self, services: AppRuntimeServices) -> None:
        snap = services._default_runtime_stats_snapshot()
        assert set(snap) == {
            "timestamp",
            "system",
            "video",
            "controllers",
            "mouse3d",
            "keyboard",
            "network",
            "playback",
            "tracking",
            "hud",
            "marker_conflicts",
            "psn_axes",
            "latency",
        }
        assert snap["marker_conflicts"] == []
        assert snap["keyboard"] == {"poller": None, "devices": None}
        assert snap["network"] == {"alerts": [], "senders": []}
        assert snap["latency"] is None
        assert snap["system"]["cpu_percent"] == 0.0
        assert snap["video"]["connected"] is False
        assert snap["controllers"]["items"] == []
        # Same shape as a published snapshot, so /api/stats never changes schema at startup.
        assert snap["controllers"] == {
            "connected_count": 0,
            "missing_count": 0,
            "mapped_count": 0,
            "items": [],
            "pin_capture": {"slot": None, "seconds_left": 0.0, "result": None},
            "marker_choices": [],
        }
        assert snap["video"]["source_format"] == ""
        assert snap["video"]["limits"] == limits_snapshot(None)
        # Nothing scanned yet, so the 3D Mouse section claims neither a fault nor "none connected".
        assert snap["mouse3d"]["scanned"] is False
        assert snap["mouse3d"]["devices"] == []
        assert snap["tracking"]["enabled"] is False
        # Nothing read yet: not available, never healthy.
        assert snap["system"]["power"]["available"] is False
        assert snap["system"]["power"]["under_voltage"] is None
        assert snap["system"]["platform"] == {
            "supported": True,
            "name": "Raspberry Pi 5",
            "step": "",
            "warning": False,
        }

    def test_reflects_video_source_type_from_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(services_module, "gst_runtime_available", lambda: True)
        monkeypatch.setattr(
            services_module.AppRuntimeServices,
            "_setup_gc_tuning",
            staticmethod(lambda: None),
        )
        cfg = AppConfig(psn_system_name="X", video_source_type="rtsp")
        svc = AppRuntimeServices(_DummyApp(config=cfg))
        snap = svc._default_runtime_stats_snapshot()
        assert snap["video"]["source_type"] == "rtsp"


# --------------------------------------------------------------------------- #
# _resolve_detection_missing_deps – TTL cache
# --------------------------------------------------------------------------- #


class TestResolveDetectionMissingDeps:
    def _patch_check(self, monkeypatch: pytest.MonkeyPatch, values: list[list[str]]) -> list[Any]:
        calls: list[Any] = []

        def _spy(cfg: Any) -> list[str]:
            calls.append(cfg)
            return values[len(calls) - 1] if len(calls) <= len(values) else values[-1]

        # The function is re-imported inside the method via
        # ``from openfollow.video.detection import check_detection_dependencies``
        # so we patch it on that submodule.
        import openfollow.video.detection as detection_module

        monkeypatch.setattr(detection_module, "check_detection_dependencies", _spy)
        return calls

    def test_fresh_call_populates_cache(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._patch_check(monkeypatch, [["numpy", "onnx"]])
        cfg = services._app._config.detection

        out = services._resolve_detection_missing_deps(cfg, now_monotonic=100.0)
        assert out == ["numpy", "onnx"]
        assert len(calls) == 1
        # Cached signature reflects the arg.
        assert services._detection_deps_cache == ["numpy", "onnx"]

    def test_cache_hit_skips_underlying_call(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._patch_check(monkeypatch, [["x"]])
        cfg = services._app._config.detection
        services._resolve_detection_missing_deps(cfg, now_monotonic=100.0)
        services._resolve_detection_missing_deps(cfg, now_monotonic=102.0)  # within TTL
        # Only the first call actually invokes the underlying probe.
        assert len(calls) == 1

    def test_cache_expires_after_ttl(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._patch_check(monkeypatch, [["a"], ["b"]])
        cfg = services._app._config.detection
        services._resolve_detection_missing_deps(cfg, now_monotonic=100.0)
        services._resolve_detection_missing_deps(cfg, now_monotonic=200.0)  # > TTL
        assert len(calls) == 2

    def test_cache_invalidates_on_signature_change(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._patch_check(monkeypatch, [["a"], ["b"]])

        cfg_a = services._app._config.detection
        cfg_b = AppConfig(psn_system_name="x").detection
        # Force different repr by setting a different attribute on a shallow copy.
        from dataclasses import replace

        cfg_b = replace(cfg_b, model="yolov8s.onnx")

        services._resolve_detection_missing_deps(cfg_a, now_monotonic=100.0)
        services._resolve_detection_missing_deps(cfg_b, now_monotonic=100.0)
        assert len(calls) == 2

    def test_returns_list_is_defensively_copied(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_check(monkeypatch, [["a", "b"]])
        cfg = services._app._config.detection
        out = services._resolve_detection_missing_deps(cfg, now_monotonic=100.0)
        out.append("c")
        # Cache unaffected by caller mutation.
        assert services._detection_deps_cache == ["a", "b"]


# --------------------------------------------------------------------------- #
# publish_runtime_stats + get_runtime_stats_snapshot
# --------------------------------------------------------------------------- #


class TestPublishRuntimeStats:
    def _prime(
        self,
        services: AppRuntimeServices,
        *,
        receiver: _FakeReceiver | None = None,
        detector: _FakeDetector | None = None,
        input_manager: _FakeInputManager | None = None,
    ) -> None:
        services._system_stats = _FakeSystemStatsCollector()
        services._overlay_renderer = _FakeOverlayRenderer()
        services._person_detector = detector
        services._app._video_receiver = receiver
        services._app._input_manager = input_manager

    def test_publish_is_throttled_at_runtime_stats_interval(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prime(services)
        monkeypatch.setattr(
            services_module,
            "check_detection_dependencies",
            lambda cfg: [],
            raising=False,
        )
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        monkeypatch.setattr(services_module.time, "monotonic", lambda: 100.0)
        services.publish_runtime_stats()
        # Second call immediately after – throttled, snapshot unchanged.
        before = services.get_runtime_stats_snapshot()
        monkeypatch.setattr(services_module.time, "monotonic", lambda: 100.1)
        services.publish_runtime_stats()
        after = services.get_runtime_stats_snapshot()
        assert before == after

    def test_the_3d_mouse_status_is_the_managers_own(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        status = Mouse3DStatus(
            enabled=True,
            supported=True,
            scanned=True,
            devices=(
                Mouse3DDeviceStatus(
                    path="/dev/hidraw5",
                    product_name="SpaceMouse Wireless Receiver",
                    vendor_id=0x256F,
                    product_id=0xC62F,
                    port_key=None,
                    state=DeviceState.NO_PROFILE,
                ),
            ),
        )
        self._prime(services, input_manager=_FakeInputManager(mouse3d=status))
        services.publish_runtime_stats(force=True)
        assert services.get_runtime_stats_snapshot()["mouse3d"] == status.to_dict()

    @pytest.mark.parametrize("locked", [False, True])
    def test_the_surface_lock_is_read_when_asked(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, locked: bool
    ) -> None:
        """Overlaid at read time, so a lock shows even while the frame loop is stalled."""
        import openfollow.video.detection as det
        from openfollow.surface_lock import SurfaceLock

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        self._prime(services, input_manager=_FakeInputManager())
        services._app._surface_lock = SurfaceLock()
        services.publish_runtime_stats(force=True)
        services._app._surface_lock.apply(locked)
        assert services.get_runtime_stats_snapshot()["surface_lock"] == {"locked": locked}

    def test_the_keyboard_poller_is_the_input_managers_own(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        self._prime(services, input_manager=_FakeInputManager(keyboard={"poller": "evdev", "devices": 2}))
        services.publish_runtime_stats(force=True)
        assert services.get_runtime_stats_snapshot()["keyboard"] == {"poller": "evdev", "devices": 2}

    def test_without_input_no_keyboard_poller_is_published(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        self._prime(services)
        services.publish_runtime_stats(force=True)
        assert services.get_runtime_stats_snapshot()["keyboard"] == {"poller": None, "devices": None}

    @pytest.mark.parametrize("enabled", [True, False])
    def test_without_input_the_3d_mouse_reads_as_not_scanned(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, enabled: bool
    ) -> None:
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        monkeypatch.setattr(mouse3d_module, "_platform_supported", lambda: False)
        services._app._config.mouse3d.enabled = enabled
        self._prime(services)
        services.publish_runtime_stats(force=True)
        block = services.get_runtime_stats_snapshot()["mouse3d"]
        assert (block["enabled"], block["supported"], block["scanned"], block["devices"]) == (
            enabled,
            False,
            False,
            [],
        )

    def test_the_network_block_carries_the_rows_and_every_senders_record(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import errno

        import openfollow.send_health as send_health_module
        import openfollow.video.detection as det
        from openfollow.send_health import SendHealth

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        monkeypatch.setattr(send_health_module, "FAILING_AFTER_S", 0.0)
        psn = SendHealth("PSN", platform="darwin")
        psn.record_failure(OSError(errno.EHOSTUNREACH, "No route to host"), "236.10.10.10")
        psn.record_failure(OSError(errno.EHOSTUNREACH, "No route to host"), "236.10.10.10")
        services._app._server = SimpleNamespace(send_health=psn)
        services._app._otp_server = SimpleNamespace(send_health=SendHealth("OTP output"))
        self._prime(services)

        services.publish_runtime_stats(force=True)
        network = services.get_runtime_stats_snapshot()["network"]
        assert network["alerts"] == [
            {"text": send_health_module.LOCAL_NETWORK_TEXT, "action": send_health_module.LOCAL_NETWORK_ACTION}
        ]
        assert [(s["label"], s["state"], s["local_network"]) for s in network["senders"]] == [
            ("PSN", "failing", True),
            ("OTP output", "ok", False),
        ]

    def test_force_bypasses_throttle(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> None:
        self._prime(services)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        times = iter([100.0, 100.05, 100.10])
        monkeypatch.setattr(services_module.time, "monotonic", lambda: next(times))

        services.publish_runtime_stats()
        t1 = services._last_runtime_stats_publish
        services.publish_runtime_stats(force=True)
        t2 = services._last_runtime_stats_publish
        assert t2 > t1

    def test_receiver_present_populates_detailed_video_snapshot(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prime(services, receiver=_FakeReceiver())
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        video = services.get_runtime_stats_snapshot()["video"]
        assert video["source_label"] == "CAM1"
        assert video["pipeline_state"] == "playing"
        assert video["connected"] is True
        assert video["resolution"] == {"width": 1920, "height": 1080}
        assert video["source_fps"] == pytest.approx(59.94)
        assert video["source_format"] == "I420"
        # Machine-readable for support tooling, plus the sentence the panel and
        # the HUD both render, so the two cannot describe the same failure
        # differently.
        assert video["failure"] == "unauthorized"
        assert video["failure_text"] == "CAM1 rejected the login."
        assert video["phase"] == "decoding"
        # A receiver that has measured nothing publishes no verdict.
        assert video["limits"]["exceeded"] == []

    def test_a_source_over_the_limits_is_published_with_its_ids(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        receiver = _FakeReceiver()
        receiver.source_limits = SourceReading(3840, 2160, 59.94, (OverLimit.RESOLUTION, OverLimit.FRAME_RATE))
        self._prime(services, receiver=receiver)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        limits = services.get_runtime_stats_snapshot()["video"]["limits"]
        assert limits["exceeded"] == ["resolution_over_limit", "frame_rate_over_limit"]
        assert (limits["width"], limits["height"], limits["fps"]) == (3840, 2160, 59.94)
        assert limits["text"] == "Video arrives at 3840×2160 and 60 fps, over Full HD (1920×1080) and 30 fps."
        assert limits["action"] == "Set the camera or encoder to 1920×1080 at 30 fps or less."

    def test_a_local_camera_over_the_limits_is_pointed_at_the_station_s_settings(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        receiver = _FakeReceiver()
        receiver.source_kind = SourceKind.LOCAL
        receiver.source_limits = SourceReading(3840, 2160, None, (OverLimit.RESOLUTION,))
        self._prime(services, receiver=receiver)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        limits = services.get_runtime_stats_snapshot()["video"]["limits"]
        assert limits["action"] == (
            "Set the camera, or the signal into the capture card, to 1920×1080 at 30 fps or less, "
            "or lower the resolution and frame rate under Video Source."
        )

    def test_receiver_absent_uses_default_video_shape(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prime(services, receiver=None)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        video = services.get_runtime_stats_snapshot()["video"]
        assert video["pipeline_state"] == "disconnected"
        assert video["connected"] is False
        assert video["resolution"] == {"width": 0, "height": 0}
        # Same keys either way: a consumer must not have to branch on whether a
        # receiver happened to exist when the snapshot was taken.
        assert video["failure"] == "none"
        assert video["failure_text"] == ""
        assert video["phase"] == "starting"
        assert video["limits"] == limits_snapshot(None)

    def test_controller_counts_aggregate_mapped_vs_connected(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mgr = _FakeInputManager(
            items=[
                {
                    "controller_index": 0,
                    "name": "Xbox",
                    "connected": True,
                    "marker_id": 1,
                    "effective_speed": 1.0,
                    "backend": "pygame",
                },
                {
                    "controller_index": 1,
                    "name": "PS4",
                    "connected": True,
                    "marker_id": None,
                    "effective_speed": 1.0,
                    "backend": "pygame",
                },
                {
                    "controller_index": 2,
                    "name": "8BitDo",
                    "connected": False,
                    "marker_id": 2,
                    "effective_speed": 1.0,
                    "backend": "pygame",
                },
            ]
        )
        self._prime(services, input_manager=mgr)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        c = services.get_runtime_stats_snapshot()["controllers"]
        assert c["connected_count"] == 2
        # Mapped counts only connected controllers, so it never exceeds connected.
        assert c["mapped_count"] == 1
        # An entry without a state reads as missing once disconnected.
        assert c["missing_count"] == 1
        assert [item["name"] for item in c["items"]] == ["Xbox", "PS4", "8BitDo"]
        assert [item["state"] for item in c["items"]] == ["connected", "connected", "missing"]

    def test_controller_slots_carry_their_state_port_and_use(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mgr = _FakeInputManager(
            [
                {
                    "controller_index": 0,
                    "name": "GameSir",
                    "kind": "gamepad",
                    "state": "reserved",
                    "connected": False,
                    "marker_id": None,
                    "effective_speed": 0.0,
                    "backend": "",
                    "port_label": "USB 2, port 1",
                    "seconds_since_input": None,
                },
                {
                    "controller_index": 1,
                    "name": "SpaceNavigator",
                    "kind": "mouse3d",
                    "state": "connected",
                    "connected": True,
                    "marker_id": 11,
                    "effective_speed": 2.0,
                    "backend": "mouse3d",
                    "port_label": "USB 1, port 2",
                    "port_key": "usb:platform/xhci-hcd.0:2",
                    "slot_ref": "mouse3d|usb:platform/xhci-hcd.0:2|SpaceNavigator|connected",
                    "seconds_since_input": 0.25,
                },
            ]
        )
        self._prime(services, input_manager=mgr)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        c = services.get_runtime_stats_snapshot()["controllers"]
        assert (c["connected_count"], c["missing_count"], c["mapped_count"]) == (1, 0, 1)
        reserved, puck = c["items"]
        assert (reserved["state"], reserved["port_label"], reserved["seconds_since_input"]) == (
            "reserved",
            "USB 2, port 1",
            None,
        )
        assert (puck["kind"], puck["seconds_since_input"]) == ("mouse3d", 0.25)
        assert (puck["port_key"], reserved["port_key"]) == ("usb:platform/xhci-hcd.0:2", None)
        assert puck["slot_ref"] == "mouse3d|usb:platform/xhci-hcd.0:2|SpaceNavigator|connected"
        assert reserved["slot_ref"] == ""
        assert (puck["pinned"], reserved["pinned"]) == (False, False)

    def test_controller_slots_carry_their_pins_and_the_armed_pin_here(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mgr = _FakeInputManager(
            [
                {
                    "controller_index": 0,
                    "name": "GameSir",
                    "kind": "gamepad",
                    "state": "connected",
                    "connected": True,
                    "marker_id": 10,
                    "effective_speed": 1.0,
                    "backend": "joystick",
                    "pinned": True,
                }
            ]
        )
        mgr.pin_capture = {"slot": 0, "seconds_left": 6.5, "result": None}
        self._prime(services, input_manager=mgr)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        c = services.get_runtime_stats_snapshot()["controllers"]
        assert c["items"][0]["pinned"] is True
        assert c["pin_capture"] == {"slot": 0, "seconds_left": 6.5, "result": None}

    def test_controller_slots_offer_the_controlled_markers_to_pick(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        item = {"name": "Pad", "connected": True, "marker_id": None, "effective_speed": 0.0, "backend": "joystick"}
        self._prime(services, input_manager=_FakeInputManager([{**item, "controller_index": 0, "all_markers": True}]))
        services._app._controlled_ids = [4, 2]
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        c = services.get_runtime_stats_snapshot()["controllers"]
        assert c["marker_choices"] == [4, 2]
        assert c["items"][0]["all_markers"] is True

    def test_controller_items_publish_what_each_controller_cannot_do(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        item = {"name": "Pad", "connected": True, "marker_id": None, "effective_speed": 0.0, "backend": "joystick"}
        mgr = _FakeInputManager(
            [
                {**item, "controller_index": 0, "notes": ["buttons_unrecognised", "cannot_identify"]},
                {**item, "controller_index": 1},
            ]
        )
        self._prime(services, input_manager=mgr)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        items = services.get_runtime_stats_snapshot()["controllers"]["items"]
        assert [i["notes"] for i in items] == [["buttons_unrecognised", "cannot_identify"], []]

    def test_controller_items_publish_whether_the_slot_marker_is_parked(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The Controller Slots table reads ``parked`` off this snapshot to show the P."""
        item = {"name": "Pad", "connected": True, "effective_speed": 0.0, "backend": "joystick"}
        mgr = _FakeInputManager(
            [
                {**item, "controller_index": 0, "marker_id": 3, "parked": True},
                {**item, "controller_index": 1, "marker_id": 4, "parked": False},
                {**item, "controller_index": 2, "marker_id": None},
            ]
        )
        self._prime(services, input_manager=mgr)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        items = services.get_runtime_stats_snapshot()["controllers"]["items"]
        assert [i["parked"] for i in items] == [True, False, False]

    def test_detector_present_delegates_to_performance_stats(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prime(services, detector=_FakeDetector())
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        tracking = services.get_runtime_stats_snapshot()["tracking"]
        assert tracking["running"] is True
        assert tracking["pinned_track_id"] == 42
        assert tracking["missing_deps"] == []
        assert tracking["pin_status"] is None  # the pin has written nothing yet

    def test_pin_status_mirrors_what_the_detection_pin_wrote(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pin's own view of the one marker it drives sits beside the wire
        in /api/stats, so support can compare the two."""
        from openfollow.runtime.services_detection_pin import DetectionPinState

        self._prime(services, detector=_FakeDetector())
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        # A state that never wrote a status (a released or assist marker) is skipped.
        services._app._detection_pin_states[3] = DetectionPinState()
        services._app._detection_pin_states[7] = DetectionPinState(status=0.75)

        services.publish_runtime_stats(force=True)
        assert services.get_runtime_stats_snapshot()["tracking"]["pin_status"] == pytest.approx(0.75)

    def test_pin_status_is_none_without_a_detector(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prime(services)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        assert services.get_runtime_stats_snapshot()["tracking"]["pin_status"] is None

    def test_missing_deps_surface_into_tracking_section(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prime(services)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: ["onnxruntime"])

        services.publish_runtime_stats(force=True)
        tracking = services.get_runtime_stats_snapshot()["tracking"]
        assert tracking["missing_deps"] == ["onnxruntime"]

    def test_frame_liveness_is_read_live_not_taken_from_the_snapshot(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stalled frame loop freezes the published snapshot along with
        everything else, so the age has to be measured when the caller reads
        rather than when the loop last published. This is the one figure that
        can tell a reader the rest of the payload is stale."""
        self._prime(services)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services._app._last_frame_completed = 500.0
        monkeypatch.setattr(services_module.time, "perf_counter", lambda: 500.0)
        services.publish_runtime_stats(force=True)

        # The loop is now wedged: no further publish happens, only wall time moves.
        monkeypatch.setattr(services_module.time, "perf_counter", lambda: 512.0)
        assert services.get_runtime_stats_snapshot()["playback"]["seconds_since_last_frame"] == 12.0
        monkeypatch.setattr(services_module.time, "perf_counter", lambda: 530.0)
        assert services.get_runtime_stats_snapshot()["playback"]["seconds_since_last_frame"] == 30.0

    def test_stall_flag_mirrors_the_watchdog_verdict(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prime(services)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        services.publish_runtime_stats(force=True)

        assert services.get_runtime_stats_snapshot()["playback"]["stalled"] is False
        services._app._frame_stalled = True
        assert services.get_runtime_stats_snapshot()["playback"]["stalled"] is True

    def test_the_stale_threshold_is_published_for_the_ui(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The UI compares the age against this rather than a literal, so the
        chip and the four output protocols cannot drift apart on the threshold."""
        from openfollow.psn import MARKER_STALE_AFTER_S

        self._prime(services)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        services.publish_runtime_stats(force=True)
        assert services.get_runtime_stats_snapshot()["playback"]["stale_after_s"] == MARKER_STALE_AFTER_S

    def test_frame_age_is_none_before_the_first_frame(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prime(services)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        services.publish_runtime_stats(force=True)

        services._app._last_frame_completed = None
        assert services.get_runtime_stats_snapshot()["playback"]["seconds_since_last_frame"] is None

    def test_snapshot_is_deep_copied_on_read(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prime(services)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        a = services.get_runtime_stats_snapshot()
        a["controllers"]["items"].append("mutated")
        b = services.get_runtime_stats_snapshot()
        assert "mutated" not in b["controllers"]["items"]

    def test_system_stats_absent_falls_back_to_defaults(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        services._system_stats = None
        services._overlay_renderer = None  # also exercise the no-overlay branch
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        snap = services.get_runtime_stats_snapshot()
        assert snap["system"]["cpu_percent"] == 0.0
        assert snap["system"]["ram_percent"] == 0.0
        assert snap["system"]["temperature_c"] is None
        assert snap["system"]["ip"] == "N/A"
        assert snap["system"]["hud_fps"] == 0.0
        # No overlay renderer ⇒ nothing is drawing ⇒ no canvas to report.
        assert snap["system"]["output_resolution"] is None
        assert snap["system"]["power"] == PowerState().to_dict()

    def test_the_power_reading_is_published(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reading = PowerState(
            under_voltage=False, throttled=True, under_voltage_since_boot=True, throttled_since_boot=True
        )
        services._system_stats = _FakeSystemStatsCollector(_SystemStats(power=reading))
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        assert services.get_runtime_stats_snapshot()["system"]["power"] == {
            "available": True,
            "under_voltage": False,
            "throttled": True,
            "under_voltage_since_boot": True,
            "throttled_since_boot": True,
        }

    @pytest.mark.parametrize("developer_mode", [False, True], ids=["shown", "developer-mode"])
    def test_the_platform_verdict_is_published_and_reaches_the_alert(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, developer_mode: bool
    ) -> None:
        from openfollow import platform_support
        from openfollow.web.live_alerts import diagnostics_alerts

        monkeypatch.setattr(platform_support, "current", lambda: platform_support.PlatformSupport(False, "Windows"))
        services._app._config.ui.developer_mode = developer_mode
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        snap = services.get_runtime_stats_snapshot()
        assert snap["system"]["platform"] == {
            "supported": False,
            "name": "Windows",
            "step": platform_support.STEP,
            "warning": not developer_mode,
        }
        expected = None if developer_mode else ("Unsupported platform: Windows", platform_support.STEP)
        assert diagnostics_alerts(snap).platform == expected

    def test_system_stats_with_none_temperature(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stats = _SystemStats(temperature=None)
        services._system_stats = _FakeSystemStatsCollector(stats)
        services._overlay_renderer = _FakeOverlayRenderer()
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        snap = services.get_runtime_stats_snapshot()
        assert snap["system"]["temperature_c"] is None


# --------------------------------------------------------------------------- #
# Marker control conflicts: one decision for /api/stats and the HUD
# --------------------------------------------------------------------------- #


class _FakeCatalogSync:
    def __init__(self, peers: list[PeerSelection]) -> None:
        self._peers = peers

    def get_peer_selections(self) -> list[PeerSelection]:
        return list(self._peers)


class TestMarkerConflicts:
    @pytest.fixture(autouse=True)
    def _no_dependency_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

    @staticmethod
    def _station(services: AppRuntimeServices, controlled: list[int], peers: list[PeerSelection] | None) -> None:
        services._app._controlled_ids = controlled  # type: ignore[attr-defined]
        services._app._marker_catalog_sync = None if peers is None else _FakeCatalogSync(peers)  # type: ignore[attr-defined]

    def test_a_marker_a_peer_controls_too_is_published(self, services: AppRuntimeServices) -> None:
        self._station(services, [3, 4], [PeerSelection(station_id="p1", station_name="Stage Left", controlled_ids=[3])])
        services.publish_runtime_stats(force=True)
        assert services.get_runtime_stats_snapshot()["marker_conflicts"] == [
            {"marker_id": 3, "stations": ["Stage Left"], "this_station": True}
        ]

    def test_each_viewed_marker_one_peer_controls_is_drawn_from_that_peers_address(
        self, services: AppRuntimeServices
    ) -> None:
        peers = [
            PeerSelection(station_id="p1", station_name="Stage Left", controlled_ids=[3, 5], address="192.0.2.21"),
            PeerSelection(station_id="p2", station_name="FOH", controlled_ids=[5, 6], address="192.0.2.22"),
        ]
        self._station(services, [3], peers)
        services.publish_runtime_stats(force=True)
        assert services._remote_controllers == {6: "192.0.2.22"}
        self._station(services, [3], None)
        services.publish_runtime_stats(force=True)
        assert services._remote_controllers == {}

    @pytest.mark.parametrize(
        "peers",
        [
            pytest.param(None, id="no-catalog-sync"),
            pytest.param([], id="no-peers"),
            pytest.param([PeerSelection(station_id="p1", station_name="Stage Left", controlled_ids=[7])], id="other"),
        ],
    )
    def test_no_shared_marker_publishes_none(
        self, services: AppRuntimeServices, peers: list[PeerSelection] | None
    ) -> None:
        self._station(services, [3], peers)
        services.publish_runtime_stats(force=True)
        assert services.get_runtime_stats_snapshot()["marker_conflicts"] == []

    def test_a_conflict_that_ends_is_withdrawn(self, services: AppRuntimeServices) -> None:
        peer = PeerSelection(station_id="p1", station_name="Stage Left", controlled_ids=[3])
        self._station(services, [3], [peer])
        services.publish_runtime_stats(force=True)
        peer.controlled_ids = [4]
        services.publish_runtime_stats(force=True)
        assert services.get_runtime_stats_snapshot()["marker_conflicts"] == []

    def test_the_hud_is_handed_the_decision_the_stats_published(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._station(services, [3], [PeerSelection(station_id="p1", station_name="Stage Left", controlled_ids=[3])])
        services.publish_runtime_stats(force=True)
        handed: list[Any] = []

        def _build(app: Any, **kwargs: Any) -> object:
            handed.extend(kwargs["control_conflicts"])
            return object()

        monkeypatch.setattr(services_module, "build_marker_visual_state", _build)
        monkeypatch.setattr(services, "network_alerts", list)
        services.update_marker_visuals(1 / 60)
        assert [c.to_dict() for c in handed] == services.get_runtime_stats_snapshot()["marker_conflicts"]
        assert handed

    @pytest.mark.parametrize(
        ("controlled", "expected"),
        [([1], {5: ControlValues(2.0, 0.1, 3.0, "fast")}), ([5], {})],
        ids=["viewed-only", "controlled-here-too"],
    )
    def test_the_hud_is_handed_the_values_of_a_marker_one_peer_controls(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
        controlled: list[int],
        expected: dict[int, ControlValues],
    ) -> None:
        peer = PeerSelection(
            station_id="p1",
            station_name="FOH",
            controlled_ids=[5],
            control_values={5: ControlValues(2.0, 0.1, 3.0, "fast")},
        )
        self._station(services, controlled, [peer])
        services.publish_runtime_stats(force=True)
        handed: dict[int, ControlValues] = {}

        def _build(app: Any, **kwargs: Any) -> object:
            handed.update(kwargs["remote_values"])
            return object()

        monkeypatch.setattr(services_module, "build_marker_visual_state", _build)
        monkeypatch.setattr(services, "network_alerts", list)
        services.update_marker_visuals(1 / 60)
        assert handed == expected

    def test_without_a_catalog_sync_the_hud_is_handed_no_values(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._station(services, [1], None)
        services.publish_runtime_stats(force=True)
        handed: list[Any] = []
        monkeypatch.setattr(
            services_module, "build_marker_visual_state", lambda app, **kw: handed.append(kw["remote_values"])
        )
        monkeypatch.setattr(services, "network_alerts", list)
        services.update_marker_visuals(1 / 60)
        assert handed == [{}]


class _FakeWebServer:
    def __init__(self, peers: list[PeerInfo]) -> None:
        self.peers = peers

    def get_peers(self) -> list[PeerInfo]:
        return list(self.peers)


def _peer(name: str, ip: str, axes: str, group: str = "236.10.10.10") -> PeerInfo:
    return PeerInfo(name=name, ip=ip, web_port=80, version="0.0.0", last_seen=0.0, psn_axes=axes, psn_group=group)


class TestPsnAxes:
    @pytest.fixture(autouse=True)
    def _no_dependency_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

    @staticmethod
    def _publish(services: AppRuntimeServices, peers: list[PeerInfo] | None) -> dict[str, Any]:
        services._app._web_server = None if peers is None else _FakeWebServer(peers)  # type: ignore[attr-defined]
        services.publish_runtime_stats(force=True)
        return services.get_runtime_stats_snapshot()["psn_axes"]

    def test_the_default_payload_names_this_stations_axes(self, services: AppRuntimeServices) -> None:
        services._app._config.psn_axes_up = "y_upstage"
        services._app._config.psn_mcast_ip = "236.10.10.20"
        assert services._default_runtime_stats_snapshot()["psn_axes"] == {
            "code": "X,Z,Y",
            "group": "236.10.10.20",
            "differing_peers": [],
        }

    def test_stations_on_other_axes_are_published_and_raise_a_caution(self, services: AppRuntimeServices) -> None:
        peers = [
            _peer("Truss", "192.0.2.9", "X,Z,-Y"),
            _peer("Balcony", "192.0.2.7", "X,Y,Z"),
            _peer("balcony", "192.0.2.6", "-X,Y,Z"),
        ]
        services._app._config.psn_axes_flip_z = True
        published = self._publish(services, peers)

        assert published == {
            "code": "X,Y,-Z",
            "group": "236.10.10.10",
            "differing_peers": [
                {"name": "balcony", "ip": "192.0.2.6", "code": "-X,Y,Z", "group": "236.10.10.10"},
                {"name": "Balcony", "ip": "192.0.2.7", "code": "X,Y,Z", "group": "236.10.10.10"},
                {"name": "Truss", "ip": "192.0.2.9", "code": "X,Z,-Y", "group": "236.10.10.10"},
            ],
        }
        assert services._status_flags[services_module.PSN_AXES_FLAG] == (
            "caution",
            "PSN axes differ: balcony and 2 more",
        )

    @pytest.mark.parametrize(
        "peers",
        [
            pytest.param(None, id="no-web-server"),
            pytest.param([], id="no-peers"),
            pytest.param([_peer("Truss", "192.0.2.9", "X,Y,Z")], id="same-axes"),
            pytest.param([_peer("Truss", "192.0.2.9", "")], id="unknown-axes"),
        ],
    )
    def test_agreeing_or_unknown_stations_raise_nothing(
        self, services: AppRuntimeServices, peers: list[PeerInfo] | None
    ) -> None:
        assert self._publish(services, peers)["differing_peers"] == []
        assert services._status_flags[services_module.PSN_AXES_FLAG] is None

    @pytest.mark.parametrize(
        ("own_group", "peer_group"),
        [
            pytest.param("236.10.10.20", "236.10.10.20", id="both-on-one-group"),
            pytest.param("236.10.10.20", "236.10.10.10", id="peer-on-the-group-this-station-reads"),
            pytest.param("236.10.10.10", "236.10.10.20", id="this-station-on-the-group-the-peer-reads"),
            pytest.param("236.10.10.20", "", id="peer-names-no-group"),
            pytest.param("not a group", "236.10.10.30", id="own-group-unreadable"),
        ],
    )
    def test_stations_whose_psn_meets_raise_a_caution(
        self, services: AppRuntimeServices, own_group: str, peer_group: str
    ) -> None:
        services._app._config.psn_mcast_ip = own_group
        published = self._publish(services, [_peer("Truss", "192.0.2.9", "X,Z,-Y", peer_group)])
        assert [peer["name"] for peer in published["differing_peers"]] == ["Truss"]
        assert services._status_flags[services_module.PSN_AXES_FLAG] is not None

    def test_a_station_on_another_group_neither_reads_raises_nothing(self, services: AppRuntimeServices) -> None:
        services._app._config.psn_mcast_ip = "236.10.10.20"
        published = self._publish(services, [_peer("Truss", "192.0.2.9", "X,Z,-Y", "236.10.10.30")])
        assert published["differing_peers"] == []
        assert services._status_flags[services_module.PSN_AXES_FLAG] is None

    def test_a_caution_clears_once_the_stations_agree(self, services: AppRuntimeServices) -> None:
        peer = _peer("Truss", "192.0.2.9", "X,Z,-Y")
        self._publish(services, [peer])
        peer.psn_axes = "X,Y,Z"
        self._publish(services, [peer])
        assert services._status_flags[services_module.PSN_AXES_FLAG] is None


# --------------------------------------------------------------------------- #
# update_window_title
# --------------------------------------------------------------------------- #


class TestUpdateWindowTitle:
    def test_sets_canvas_title(self, services: AppRuntimeServices) -> None:
        canvas = _FakeCanvas()
        services._app._canvas = canvas
        services.update_window_title("My Show")
        assert canvas.title_history == ["My Show"]

    def test_empty_title_falls_back_to_default(self, services: AppRuntimeServices) -> None:
        canvas = _FakeCanvas()
        services._app._canvas = canvas
        services.update_window_title("   ")
        assert canvas.title_history == ["OpenFollow"]

    def test_canvas_without_set_title_is_ignored(self, services: AppRuntimeServices) -> None:
        # Canvas without ``set_title`` (e.g. not yet wired) must not crash.
        services._app._canvas = SimpleNamespace()
        services.update_window_title("X")  # should not raise


# --------------------------------------------------------------------------- #
# _gamepad_runtime_snapshot – diagnostics provider
# --------------------------------------------------------------------------- #


class TestMouse3dLatestButton:
    def test_none_without_input_manager(self, services: AppRuntimeServices) -> None:
        services._app._input_manager = None
        assert services._mouse3d_latest_button() is None

    def test_delegates_to_handler_with_short_budget(self, services: AppRuntimeServices) -> None:
        captured: dict[str, float] = {}

        def _detect(*, timeout: float) -> int:
            captured["timeout"] = timeout
            return 3

        services._app._input_manager = SimpleNamespace(
            mouse3d_manager=SimpleNamespace(detect_pressed_button=_detect),
        )
        assert services._mouse3d_latest_button() == 3
        # Bounded so the web request thread returns promptly (client re-polls).
        assert captured["timeout"] <= 0.5


class TestGamepadRuntimeSnapshot:
    def test_empty_when_no_input_manager(self, services: AppRuntimeServices) -> None:
        services._app._input_manager = None
        assert services._gamepad_runtime_snapshot() == []

    def test_returns_handler_snapshot_as_dicts(self, services: AppRuntimeServices) -> None:
        from openfollow.input.gamepad import ControllerRuntimeInfo

        info = ControllerRuntimeInfo(
            index=0,
            backend="sdl2_controller",
            name="Xbox",
            guid="g",
            num_axes=6,
            num_buttons=11,
            num_hats=1,
            is_game_controller=True,
            matches_calibration=False,
            calibration_stored=True,
            port_key="usb:h:1",
        )
        services._app._input_manager = SimpleNamespace(
            gamepad_handler=SimpleNamespace(runtime_snapshot=lambda: [info]),
        )
        out = services._gamepad_runtime_snapshot()
        assert out == [
            {
                "index": 0,
                "backend": "sdl2_controller",
                "name": "Xbox",
                "guid": "g",
                "num_axes": 6,
                "num_buttons": 11,
                "num_hats": 1,
                "is_game_controller": True,
                "matches_calibration": False,
                "calibration_stored": True,
                "port_key": "usb:h:1",
            }
        ]


# --------------------------------------------------------------------------- #
# Device figures – overlay redraw rate + output resolution
# --------------------------------------------------------------------------- #


class _FakeSizedCanvas:
    def __init__(self, size: tuple[int, int] = (1920, 1200)) -> None:
        self._size = size

    def get_canvas_size(self) -> tuple[int, int]:
        return self._size


class _TearingStatusMarker:
    """A marker that changes generation between bare property reads.

    The real ``NdiStatusMarker`` publishes its four fields as one immutable
    unit precisely because a writer on the GStreamer bus thread can land
    between a reader's property accesses. A fake that answers every read from
    the same object cannot tell the two reading styles apart, so this one
    advances on each bare read and freezes on ``snapshot()``.
    """

    _GENERATIONS = (
        SimpleNamespace(
            status=SimpleNamespace(name="CONNECTED"),
            is_connected=True,
            reconnect_attempt=0,
            error_message="",
            failure=VideoFailure.NONE,
            phase=ConnectionPhase.DECODING,
        ),
        SimpleNamespace(
            status=SimpleNamespace(name="DISCONNECTED"),
            is_connected=False,
            reconnect_attempt=3,
            error_message="Unauthorized",
            failure=VideoFailure.UNAUTHORIZED,
            phase=ConnectionPhase.STREAM_DESCRIBED,
        ),
    )

    def __init__(self) -> None:
        self._n = 0

    def _current(self) -> SimpleNamespace:
        return self._GENERATIONS[min(self._n, len(self._GENERATIONS) - 1)]

    def _advance(self) -> SimpleNamespace:
        current = self._current()
        self._n += 1
        return current

    @property
    def status(self) -> SimpleNamespace:
        return self._advance().status

    @property
    def is_connected(self) -> bool:
        return bool(self._advance().is_connected)

    @property
    def reconnect_attempt(self) -> int:
        return int(self._advance().reconnect_attempt)

    @property
    def error_message(self) -> str:
        return str(self._advance().error_message)

    def snapshot(self) -> SimpleNamespace:
        return self._current()


class TestStatusIsReadAsOneUnit:
    def test_a_mid_read_transition_cannot_publish_a_mixed_state(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Four separate reads can each land in a different generation.

        The Video panel decides whether to raise the failure banner from
        ``connected`` and ``error_message`` together, so a torn read can report
        a connected pipeline that is not connected - and swallow the banner for
        that poll.
        """
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        receiver = _FakeReceiver()
        receiver.status_marker = _TearingStatusMarker()  # type: ignore[assignment]
        services._system_stats = _FakeSystemStatsCollector()
        services._overlay_renderer = _FakeOverlayRenderer()
        services._app._video_receiver = receiver

        services.publish_runtime_stats(force=True)
        video = services.get_runtime_stats_snapshot()["video"]

        assert (video["pipeline_state"] == "connected") is video["connected"]
        assert bool(video["error_message"]) is not video["connected"]


class TestDeviceFigures:
    """The redraw rate and the canvas size describe the station, not the feed.

    An operator reading a healthy redraw rate next to a resolution concluded
    video was flowing when nothing had ever connected, so these two live under
    Device and the video section carries neither.
    """

    def _prime(
        self,
        services: AppRuntimeServices,
        *,
        hud_fps: float,
        canvas: Any,
        receiver: _FakeReceiver | None = None,
    ) -> None:
        services._system_stats = _FakeSystemStatsCollector()
        services._overlay_renderer = _FakeOverlayRenderer(fps=hud_fps)
        services._app._canvas = canvas
        services._app._video_receiver = receiver

    def _publish(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        services.publish_runtime_stats(force=True)
        return services.get_runtime_stats_snapshot()

    def test_without_an_operator_screen_there_are_no_hud_figures(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prime(services, hud_fps=0.0, canvas=None)
        services._hud_render = None
        assert self._publish(services, monkeypatch)["hud"] is None

    def test_the_operator_screen_s_figures_are_published_as_it_reports_them(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        figures = {"picture_ms": 9.5, "paint_ms": 1.25, "picture_refreshes": {"2": 60}, "render_thread_id": 4321}

        class _Hud:
            def stats(self) -> dict[str, Any]:
                return dict(figures)

        self._prime(services, hud_fps=30.0, canvas=_FakeSizedCanvas((1920, 1080)))
        services._hud_render = _Hud()  # type: ignore[assignment]
        assert self._publish(services, monkeypatch)["hud"] == figures

    def test_publishes_redraw_rate_and_live_canvas_under_device(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prime(services, hud_fps=59.75, canvas=_FakeSizedCanvas((1920, 1200)))
        snap = self._publish(services, monkeypatch)
        assert snap["system"]["hud_fps"] == 59.75
        assert snap["system"]["output_resolution"] == {"width": 1920, "height": 1200}

    @pytest.mark.parametrize("receiver", [None, _FakeReceiver()], ids=["no-receiver", "receiver"])
    def test_video_section_carries_no_device_figure(
        self,
        services: AppRuntimeServices,
        monkeypatch: pytest.MonkeyPatch,
        receiver: _FakeReceiver | None,
    ) -> None:
        """The redraw rate is not a third measurement of the feed, so it is not
        reported beside the ones that are. Both branches of the video snapshot
        are checked: the live one is the only one production takes.
        """
        self._prime(services, hud_fps=59.75, canvas=_FakeSizedCanvas(), receiver=receiver)
        snap = self._publish(services, monkeypatch)
        assert "fps" not in snap["video"]
        assert snap["system"]["hud_fps"] == 59.75

    def test_headless_station_reports_no_canvas(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no compositor frame clock nothing draws, and the window's
        allocation falls back to the *requested* size - which under fullscreen
        is routinely not the real canvas. Report nothing rather than that.
        """
        self._prime(services, hud_fps=0.0, canvas=_FakeSizedCanvas((1280, 720)))
        snap = self._publish(services, monkeypatch)
        assert snap["system"]["hud_fps"] == 0.0
        assert snap["system"]["output_resolution"] is None

    @pytest.mark.parametrize("canvas", [None, SimpleNamespace(), _FakeSizedCanvas((0, 0))])
    def test_unusable_canvas_reports_none(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, canvas: Any
    ) -> None:
        self._prime(services, hud_fps=59.75, canvas=canvas)
        snap = self._publish(services, monkeypatch)
        assert snap["system"]["output_resolution"] is None

    def test_a_raising_canvas_read_cannot_stall_the_frame_loop(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``publish_runtime_stats`` runs on the frame loop *ahead* of the
        liveness stamp. A raising GTK read here would stop
        ``_last_frame_completed`` advancing, so the watchdog would report a
        permanent stall - and freeze every other figure on the page - for a
        loop that is in fact running. One unreadable row is the cheap loss.
        """

        class _RaisingCanvas:
            def get_canvas_size(self) -> tuple[int, int]:
                raise RuntimeError("window is being destroyed")

        self._prime(services, hud_fps=59.75, canvas=_RaisingCanvas())
        snap = self._publish(services, monkeypatch)
        assert snap["system"]["output_resolution"] is None
        # The rest of the snapshot still published.
        assert snap["system"]["hud_fps"] == 59.75
        assert snap["system"]["ip"] == "10.0.0.7"

    def test_a_canvas_returning_the_wrong_shape_reports_none(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Same contract for the unpack: a non-pair raises ``ValueError``."""

        class _WrongShapeCanvas:
            def get_canvas_size(self) -> Any:
                return (1920, 1200, 60)

        self._prime(services, hud_fps=59.75, canvas=_WrongShapeCanvas())
        snap = self._publish(services, monkeypatch)
        assert snap["system"]["output_resolution"] is None


class TestTheSentenceNeverContradictsTheState:
    """``failure_text`` is published for support tooling to read literally."""

    def _video(self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch, failure: VideoFailure) -> dict:
        receiver = _FakeReceiver()
        receiver.status_marker.failure = failure
        receiver.status_marker.is_connected = failure is VideoFailure.NONE
        TestPublishRuntimeStats._prime(self, services, receiver=receiver)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])
        services.publish_runtime_stats(force=True)
        return services.get_runtime_stats_snapshot()["video"]

    def test_a_connect_attempt_does_not_claim_video_is_arriving(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Seen live: mid-swap the marker reads NONE while the feed is down,
        and the payload asserted "Video is arriving." beside connected=false."""
        video = self._video(services, monkeypatch, VideoFailure.NONE)
        assert video["failure_text"] == ""

    def test_an_unreadable_failure_publishes_no_sentence(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        video = self._video(services, monkeypatch, VideoFailure.UNKNOWN)
        assert video["failure_text"] == ""
        assert video["failure"] == "unknown"

    def test_a_classified_failure_still_publishes_one(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        video = self._video(services, monkeypatch, VideoFailure.UNREACHABLE)
        assert video["failure_text"] == "Nothing answered at CAM1."


class TestTheSentenceNamesTheSourceThatFailed:
    """Seen on a real NDI camera: the box read "Video from the video source
    stopped arriving" about a named source that had been on screen.

    Falling back to the picker clears the selection from the input's config, so
    a live read loses the name at the moment it matters most. The snapshot kept
    what it had when it connected.
    """

    def test_it_uses_the_name_the_verdict_was_published_with(
        self, services: AppRuntimeServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        receiver = _FakeReceiver()
        receiver.status_marker.failure = VideoFailure.STALLED
        receiver.status_marker.is_connected = False
        receiver.status_marker.source_name = "AIDA NDI POV (HX-Stream)"
        receiver.source_name = ""  # what the picker fallback leaves behind
        TestPublishRuntimeStats._prime(self, services, receiver=receiver)
        import openfollow.video.detection as det

        monkeypatch.setattr(det, "check_detection_dependencies", lambda cfg: [])

        services.publish_runtime_stats(force=True)
        video = services.get_runtime_stats_snapshot()["video"]

        assert "AIDA NDI POV (HX-Stream)" in video["failure_text"]
        assert "the video source" not in video["failure_text"]
