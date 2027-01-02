# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for ``build_marker_visual_state`` – the big per-frame overlay
snapshot builder.

The companion file ``test_services_marker_visuals.py`` already covers
``sync_grid_config`` / ``sync_marker_config`` / ``build_initial_overlay_state``
/ ``_populate_zone_overlay``.  This file drives the remaining public entry
point, ``build_marker_visual_state``, which:

* picks up controlled vs. viewer markers,
* shows the gamepad / move speed on controlled cards and the received
  velocity norm on viewer cards, broadcasting each controlled marker's
  estimated velocity,
* reuses the pre-allocated marker pool up to its size and spills to
  freshly-allocated instances above it,
* copies video-receiver state onto the overlay,
* forwards system / detection / button-detection state,
* emits the input-state flags (keyboard, controller, mouse) + hints.
"""

from __future__ import annotations

import math
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import numpy as np
import pypsn
import pytest

from openfollow import platform_support
from openfollow.button_names import ButtonNameStyle
from openfollow.configuration import AppConfig, MarkerConfig, UiConfig
from openfollow.marker_catalog.control_conflicts import ControlConflict, single_remote_controllers
from openfollow.marker_catalog.sync import ControlValues, PeerSelection
from openfollow.psn.marker import MARKER_STALE_AFTER_S, Marker
from openfollow.psn.receiver import PsnReceiver, PsnViewerReceiver
from openfollow.runtime.marker_velocity import _MAX_REPORTED_SPEED_MPS
from openfollow.runtime.overlay_draw_hud import draw_marker_card
from openfollow.runtime.overlay_draw_style import COLOR_BG_BASE, COLOR_WARNING_FILL
from openfollow.runtime.overlay_state import MarkerOverlayData, OverlayState
from openfollow.runtime.overlay_status_badge import draw_status_badge
from openfollow.runtime.services_detection_pin import get_or_create_manual_marker
from openfollow.runtime.services_marker_visuals import build_marker_visual_state, control_values
from openfollow.video.failure import VideoFailure
from tests._fake_cairo import FakeCairo, FakeRenderer

pytestmark = pytest.mark.unit

_FRAME_DT = 1.0 / 60.0
_ZERO = (0.0, 0.0, 0.0)

# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #


class _FakeMarker:
    def __init__(
        self,
        marker_id: int,
        pos: tuple[float, float, float] = (0.0, 0.0, 0.0),
        speed: tuple[float, float, float] = (0.0, 0.0, 0.0),
    ) -> None:
        self.marker_id = marker_id
        self.pos = pos
        self.speed = speed
        self.lift = 0.0
        self.prediction = (0.0, 0.0)
        self.smoothed: tuple[float, float, float] | None = None
        self.set_speed_calls: list[tuple[float, float, float]] = []

    @property
    def lifted_pos(self) -> tuple[float, float, float]:
        x, y, z = self.pos
        return (x, y, z + self.lift)

    @property
    def sent_pos(self) -> tuple[float, float, float]:
        if self.smoothed is not None:
            return self.smoothed
        x, y, z = self.lifted_pos
        return (x + self.prediction[0], y + self.prediction[1], z)

    def set_motion(
        self,
        speed: tuple[float, float, float],
        prediction: tuple[float, float],
        smoothed: tuple[float, float, float] | None,
        *,
        operator: tuple[float, float, float] | None = None,
    ) -> None:
        self.operator = operator
        self.set_speed(*speed)
        self.prediction = prediction
        self.smoothed = smoothed

    def set_pos(self, x: float, y: float, z: float) -> None:
        self.pos = (x, y, z)

    def set_speed(self, vx: float, vy: float, vz: float) -> None:
        self.set_speed_calls.append((vx, vy, vz))


class _FakePsnServer:
    def __init__(self, markers: dict[int, _FakeMarker]) -> None:
        self._markers = markers

    def get_marker(self, marker_id: int) -> _FakeMarker | None:
        return self._markers.get(marker_id)


class _FakePsnReceiver:
    def __init__(self, markers: dict[int, _FakeMarker], online: dict[int, bool] | None = None) -> None:
        self._markers = markers
        self._online = online or {}

    def get_marker(self, marker_id: int) -> _FakeMarker | None:
        return self._markers.get(marker_id)

    def is_marker_online(self, marker_id: int) -> bool:
        return bool(self._online.get(marker_id, True))


class _FakeInputManager:
    def __init__(
        self,
        marker_speeds: dict[int, float] | None = None,
        controller_info: list[dict] | None = None,
        keyboard_connected: bool = False,
        mouse3d_connected: bool = False,
        flash_marker: int | None = None,
    ) -> None:
        self._marker_speeds = marker_speeds or {}
        self._controller_info = controller_info or []
        self._kbd_connected = keyboard_connected
        self._flash_marker = flash_marker
        self.stick_moves: dict[int, tuple[tuple[float, float], tuple[float, float]]] = {}
        self.mouse3d_manager = SimpleNamespace(connected=mouse3d_connected)

    def take_stick_moves(self) -> dict[int, tuple[tuple[float, float], tuple[float, float]]]:
        moves, self.stick_moves = self.stick_moves, {}
        return moves

    def identify_flash_marker(self) -> int | None:
        return self._flash_marker

    def get_marker_gamepad_speeds(self) -> dict[int, float]:
        return dict(self._marker_speeds)

    def get_controller_info(self) -> list[dict]:
        return list(self._controller_info)

    def marker_cycle_active(self) -> bool:
        # Mirrors InputManager: one entry per unified controller slot.
        return len(self._controller_info) <= 1

    def is_keyboard_connected(self) -> bool:
        return self._kbd_connected


class _FakeVideoReceiver:
    def __init__(self) -> None:
        # The reader now consumes the status as one unit via ``snapshot()``.
        self.status_marker = SimpleNamespace(
            snapshot=lambda: SimpleNamespace(
                is_connected=True,
                reconnect_attempt=0,
                error_message="",
                failure=VideoFailure.NONE,
            ),
        )
        self.source_name = "NDI://CAM"
        self.source_selection_active = False
        self.showing_last_frame = False
        self.awaiting_new_source = False
        self.connected = False
        self.discovered_sources = ["CAM1", "CAM2"]
        self.selected_source_index = 1
        self.source_selection_title = "SELECT NDI"


class _FakeCamCfg:
    def __init__(
        self,
        pos_x: float = 0.0,
        pos_y: float = -6.0,
        pos_z: float = 2.5,
        pitch: float = -15.0,
        yaw: float = 0.0,
        roll: float = 0.0,
        fov: float = 60.0,
    ) -> None:
        self.pos_x = pos_x
        self.pos_y = pos_y
        self.pos_z = pos_z
        self.pitch = pitch
        self.yaw = yaw
        self.roll = roll
        self.fov = fov


class _FakeCamera:
    def __init__(self) -> None:
        self._cfg = _FakeCamCfg()

    def to_config(self) -> _FakeCamCfg:
        return self._cfg


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _build_app(
    *,
    controlled: list[int] | None = None,
    viewer: list[int] | None = None,
    server_markers: dict[int, _FakeMarker] | None = None,
    receiver_markers: dict[int, _FakeMarker] | None = None,
    online: dict[int, bool] | None = None,
    input_manager: _FakeInputManager | None = None,
    button_detection: Any = None,
    settings_menu_active: bool = False,
    show_hud_help: bool = True,
) -> SimpleNamespace:
    app = SimpleNamespace(
        _config=AppConfig(psn_system_name="X"),
        _controlled_ids=list(controlled or []),
        _viewer_ids=list(viewer or []),
        _selected_id=(controlled or [None])[0] if controlled else None,
        _server=_FakePsnServer(server_markers or {}),
        _psn_receiver=_FakePsnReceiver(receiver_markers or {}, online or {}),
        _input_manager=input_manager,
        _video_receiver=_FakeVideoReceiver(),
        _camera=_FakeCamera(),
        _video_aspect=None,
        _button_detection=button_detection,
        _settings_menu_active=settings_menu_active,
        _settings_menu_index=0,
        _settings_menu_banner="",
        _settings_menu_banner_action="",
        _source_type_selection_active=False,
        _available_source_types=[],
        _selected_source_type_index=0,
        _url_editor_active=False,
        _field_choice_active=False,
        _url_editor_field_label="",
        _url_editor_value="",
        _url_editor_banner="",
        _show_hud_help=show_hud_help,
        _runtime_services=SimpleNamespace(_zone_engine=None),
        _assist_manual={},
        _detection_pin_states={},
        _marker_velocity_states={},
    )
    # FakeApp mirrors get_marker_move_speed for per-marker speed reads.
    app.get_marker_move_speed = lambda mid: (
        app._config.marker_move_speeds.get(mid, app._config.marker.move_speed)
        if mid is not None
        else app._config.marker.move_speed
    )
    return app


def _build(
    app: SimpleNamespace,
    *,
    system_stats: Any = None,
    person_detector: Any = None,
    dt: float = _FRAME_DT,
    network_alerts: list[str] | None = None,
    control_conflicts: tuple[ControlConflict, ...] = (),
    remote_controllers: dict[int, str] | None = None,
    remote_values: dict[int, ControlValues] | None = None,
) -> OverlayState:
    # Controller badge is stamped from InputManager.get_controller_info.
    return build_marker_visual_state(
        app,
        system_stats=system_stats,
        person_detector=person_detector,
        cam_params_buffer=np.zeros(7, dtype=np.float64),
        dt=dt,
        network_alerts=network_alerts,
        control_conflicts=control_conflicts,
        remote_controllers=remote_controllers,
        remote_values=remote_values,
    )


# --------------------------------------------------------------------------- #
# System stats → state flow
# --------------------------------------------------------------------------- #


class TestSystemStatsFlow:
    def test_system_stats_none_leaves_defaults(self) -> None:
        app = _build_app()
        state = _build(app, system_stats=None)
        assert state.cpu_percent == 0.0
        assert state.ram_percent == 0.0
        assert state.temperature is None
        assert state.ip_text == ""

    def test_port_80_is_omitted_from_ip_text(self) -> None:
        app = _build_app()
        stats = SimpleNamespace(
            cpu_percent=40.1,
            ram_percent=66.5,
            temperature=58.0,
            ip_address="10.0.0.7",
            iface_name="",
            power_warning="",
        )
        collector = SimpleNamespace(update=lambda: stats)
        state = _build(app, system_stats=collector)
        assert state.cpu_percent == pytest.approx(40.1)
        assert state.ram_percent == pytest.approx(66.5)
        assert state.temperature == pytest.approx(58.0)
        assert state.ip_text == "10.0.0.7"

    def test_non_default_configured_port_is_shown(self) -> None:
        from dataclasses import replace

        app = _build_app()
        app._config = replace(app._config, web_port=9000)
        stats = SimpleNamespace(
            cpu_percent=0.0,
            ram_percent=0.0,
            temperature=None,
            ip_address="10.0.0.7",
            iface_name="",
            power_warning="",
        )
        collector = SimpleNamespace(update=lambda: stats)
        state = _build(app, system_stats=collector)
        assert state.ip_text == "10.0.0.7:9000"

    def test_web_server_display_port_overrides_config(self) -> None:
        app = _build_app()
        app._web_server = SimpleNamespace(display_port=8080)
        stats = SimpleNamespace(
            cpu_percent=0.0,
            ram_percent=0.0,
            temperature=None,
            ip_address="10.0.0.7",
            iface_name="",
            power_warning="",
        )
        collector = SimpleNamespace(update=lambda: stats)
        state = _build(app, system_stats=collector)
        assert state.ip_text == "10.0.0.7:8080"

    def test_unknown_ip_skips_port_suffix(self) -> None:
        app = _build_app()
        stats = SimpleNamespace(
            cpu_percent=0.0,
            ram_percent=0.0,
            temperature=None,
            ip_address="N/A",
            iface_name="",
            power_warning="",
        )
        collector = SimpleNamespace(update=lambda: stats)
        state = _build(app, system_stats=collector)
        assert state.ip_text == "N/A"

    def test_iface_name_appended_in_parens(self) -> None:
        """HUD shows IP address with interface name for multi-homed hosts."""
        app = _build_app()
        stats = SimpleNamespace(
            cpu_percent=0.0,
            ram_percent=0.0,
            temperature=None,
            ip_address="192.168.178.61",
            iface_name="eth0",
            power_warning="",
        )
        collector = SimpleNamespace(update=lambda: stats)
        state = _build(app, system_stats=collector)
        assert state.ip_text == "192.168.178.61 (eth0)"

    def test_iface_name_with_non_default_port(self) -> None:
        """The iface suffix follows the ``ip:port`` block so the
        whole composed value reads naturally."""
        from dataclasses import replace

        app = _build_app()
        app._config = replace(app._config, web_port=9000)
        stats = SimpleNamespace(
            cpu_percent=0.0,
            ram_percent=0.0,
            temperature=None,
            ip_address="10.0.0.7",
            iface_name="wlan0",
            power_warning="",
        )
        collector = SimpleNamespace(update=lambda: stats)
        state = _build(app, system_stats=collector)
        assert state.ip_text == "10.0.0.7:9000 (wlan0)"

    @pytest.mark.parametrize(
        "ip,expected",
        [("169.254.8.31", True), ("192.168.1.5", False), ("N/A", False)],
    )
    def test_link_local_address_is_flagged_as_a_fallback(
        self,
        ip: str,
        expected: bool,
    ) -> None:
        """The HUD qualifier hangs off this flag – a 169.254 address means
        DHCP never answered, not that the station is on the show LAN."""
        app = _build_app()
        stats = SimpleNamespace(
            cpu_percent=0.0,
            ram_percent=0.0,
            temperature=None,
            ip_address=ip,
            iface_name="eth0",
            power_warning="",
        )
        collector = SimpleNamespace(update=lambda: stats)
        state = _build(app, system_stats=collector)
        assert state.ip_is_fallback is expected


class TestNetworkAlerts:
    """The observer-to-HUD seam. Nothing asserted this end to end, so blanking
    the field left the whole suite green while the one surface an operator has
    during an outage silently went empty."""

    def test_alerts_reach_the_overlay_state(self) -> None:
        app = _build_app()
        state = _build(app, network_alerts=["PSN: eth0.10 is down"])
        assert state.network_alerts == ["PSN: eth0.10 is down"]

    def test_no_alerts_leaves_the_field_empty(self) -> None:
        app = _build_app()
        assert _build(app).network_alerts == []

    def test_each_outage_is_an_error_row_top_right(self) -> None:
        app = _build_app()
        state = _build(app, network_alerts=["PSN: eth0.10 is down", "OSC output: eth1 is down"])
        assert state.status_flags == [
            ("network_down_0", "PSN: eth0.10 is down", "error"),
            ("network_down_1", "OSC output: eth1 is down", "error"),
        ]

    def test_no_outage_adds_no_row(self) -> None:
        assert _build(_build_app()).status_flags == []

    def test_the_state_owns_its_copy(self) -> None:
        """The observer rebuilds its list each poll; the overlay must not hold
        a reference that mutates under the renderer mid-frame."""
        app = _build_app()
        alerts = ["PSN: eth0 is down"]
        state = _build(app, network_alerts=alerts)
        alerts.append("OTP output: eth1 is down")
        assert state.network_alerts == ["PSN: eth0 is down"]


class TestHostnameRow:
    def test_hostname_is_the_running_name_not_the_station_slug(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When the rename was skipped, advertising the desired slug would
        send the operator to a name avahi never answers on."""
        import openfollow.privilege.device_repair as device_repair

        monkeypatch.setattr(device_repair, "current_hostname", lambda: "raspberrypi")
        app = _build_app()
        app._config = replace(app._config, psn_system_name="Noble Bear")
        state = _build(app)
        assert state.hostname_text == "raspberrypi.local"

    def test_hostname_carries_a_non_default_port(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """On a fallback bind the UI is not on port 80, so a bare name would
        send the operator to a port with nothing listening."""
        import openfollow.privilege.device_repair as device_repair

        monkeypatch.setattr(device_repair, "current_hostname", lambda: "raspberrypi")
        app = _build_app()
        app._config = replace(app._config, web_port=8080)
        state = _build(app)
        assert state.hostname_text == "raspberrypi.local:8080"

    @pytest.mark.parametrize(("port", "shown"), [(80, ""), (8080, ":8080")])
    def test_the_station_fqdn_replaces_the_local_name(
        self,
        monkeypatch: pytest.MonkeyPatch,
        port: int,
        shown: str,
    ) -> None:
        """The bottom-left panel and the Settings card name the station the way the
        venue's DNS does, once it has a name there; even with no usable hostname."""
        import openfollow.privilege.device_repair as device_repair

        monkeypatch.setattr(device_repair, "current_hostname", lambda: "localhost")
        app = _build_app()
        app._config = replace(app._config, web_port=port, station_fqdn="of-1.stage.example.com")
        state = _build(app)
        assert state.hostname_text == "of-1.stage.example.com" + shown

    @pytest.mark.parametrize("name", ["", "localhost"])
    def test_unusable_hostname_yields_no_row(
        self,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
    ) -> None:
        import openfollow.privilege.device_repair as device_repair

        monkeypatch.setattr(device_repair, "current_hostname", lambda: name)
        app = _build_app()
        state = _build(app)
        assert state.hostname_text == ""


# --------------------------------------------------------------------------- #
# Video + iface + settings menu pass-through
# --------------------------------------------------------------------------- #


class TestVideoAndMenuState:
    def test_video_fields_mirror_receiver(self) -> None:
        app = _build_app()
        state = _build(app)
        assert state.video_connected is True
        assert state.source_label == "NDI://CAM"
        assert state.discovered_sources == ["CAM1", "CAM2"]
        assert state.source_selection_title == "SELECT NDI"

    def test_settings_menu_inactive_clears_items(self) -> None:
        app = _build_app(settings_menu_active=False)
        state = _build(app)
        assert state.settings_items == []
        assert state.settings_items_enabled == []
        assert state.settings_selected_index == 0

    def test_about_active_syncs_to_overlay_state(self) -> None:
        """_about_active state is mirrored to overlay for draw pass."""
        app = _build_app()
        app._about_active = True
        assert _build(app).about_active is True
        app._about_active = False
        assert _build(app).about_active is False

    @pytest.mark.parametrize(
        ("listed", "empty"),
        [(True, "No USB storage device found. Plug one in."), (False, "Looking for USB storage devices")],
    )
    def test_drive_picker_rows_sync_to_overlay_state(self, listed: bool, empty: str) -> None:
        from openfollow.runtime.removable_media import Media

        media = [
            Media("sdc1", "/dev/sdc1", "WD", "WD · APFS · 2.0 TB", None, False, "APFS can't be written"),
            Media("sda1", "/dev/sda1", "SanDisk Ultra", "SanDisk Ultra · FAT32 · 32 GB", None, True),
        ]
        app = _build_app()
        app._media_picker_active = True
        app._media_picker_title = "SAVE DIAGNOSTICS"
        app._media_picker_selected = ""
        app._media_watch = SimpleNamespace(snapshot=lambda: (media, listed))
        state = _build(app)
        assert (state.media_picker_active, state.media_picker_title) == (True, "SAVE DIAGNOSTICS")
        assert state.media_picker_items == [
            "WD · APFS · 2.0 TB (APFS can't be written)",
            "SanDisk Ultra · FAT32 · 32 GB",
        ]
        assert (state.media_picker_index, state.media_picker_empty) == (1, empty)
        assert state.media_picker_enabled == [False, True]
        app._media_picker_active = False
        state = _build(app)
        assert (state.media_picker_active, state.media_picker_items, state.media_picker_index) == (False, [], -1)
        assert state.media_picker_enabled == []

    def test_export_screen_lines_sync_to_overlay_state(self) -> None:
        from openfollow.runtime.diagnostics_export import WRITING, ExportStatus

        app = _build_app()
        app._media_export_active = True
        app._runtime_services.diagnostics_export = SimpleNamespace(
            status=lambda: ExportStatus(WRITING, "hud", "SanDisk Ultra", generation=1)
        )
        state = _build(app)
        assert state.media_export_active is True
        assert state.media_export_lines == ("Writing to SanDisk Ultra", "The export continues in the background.", None)
        app._runtime_services.diagnostics_export = None
        state = _build(app)
        assert (state.media_export_active, state.media_export_lines) == (False, ("", "", None))

    def test_settings_menu_active_builds_items(self, monkeypatch: pytest.MonkeyPatch) -> None:
        app = _build_app(settings_menu_active=True)
        app._settings_menu_index = 2

        from openfollow.runtime import app_modes

        monkeypatch.setattr(
            app_modes,
            "build_settings_menu_items",
            lambda a: (
                ["Option A", "Option B", "Option C"],
                [True, False, True],
                ["", "Linux only", ""],
                [True, False, True],
            ),
        )
        state = _build(app)
        assert state.settings_items == ["Option A", "Option B", "Option C"]
        assert state.settings_items_enabled == [True, False, True]
        assert state.settings_items_disabled_reasons == ["", "Linux only", ""]
        assert state.settings_selected_index == 2

    def test_settings_menu_banner_passes_through_to_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        app = _build_app(settings_menu_active=True)
        app._settings_menu_banner = "Configured IP unavailable."
        app._settings_menu_banner_action = "Pick another interface."

        from openfollow.runtime import app_modes

        monkeypatch.setattr(
            app_modes,
            "build_settings_menu_items",
            lambda a: (["X"], [True], [""], [False]),
        )
        state = _build(app)
        assert state.settings_menu_banner == "Configured IP unavailable."
        assert state.settings_menu_banner_action == "Pick another interface."

    def test_settings_menu_inactive_clears_banner(self) -> None:
        app = _build_app(settings_menu_active=False)
        app._settings_menu_banner = "stale"
        app._settings_menu_banner_action = "stale step"
        state = _build(app)
        assert state.settings_menu_banner == ""
        assert state.settings_menu_banner_action == ""

    def test_url_editor_passes_through_to_state(
        self,
    ) -> None:
        app = _build_app()
        app._url_editor_active = True
        app._url_editor_field_label = "RTSP URL"
        app._url_editor_value = "rtsp://1.2.3.4"
        app._url_editor_banner = "RTSP needs URL."
        state = _build(app)
        assert state.url_editor_active is True
        assert state.url_editor_field_label == "RTSP URL"
        assert state.url_editor_value == "rtsp://1.2.3.4"
        assert state.url_editor_banner == "RTSP needs URL."

    def test_url_editor_inactive_clears_state(
        self,
    ) -> None:
        app = _build_app()
        app._url_editor_active = False
        app._url_editor_field_label = "stale"
        app._url_editor_value = "stale"
        app._url_editor_banner = "stale"
        state = _build(app)
        assert state.url_editor_active is False
        assert state.url_editor_field_label == ""
        assert state.url_editor_value == ""
        assert state.url_editor_banner == ""

    def test_field_choice_picker_passes_through_to_state(
        self,
    ) -> None:
        app = _build_app()
        app._field_choice_active = True
        app._field_choice_field_label = "Pattern"
        app._field_choice_items = ["50% Grey", "Stage Scene"]
        app._field_choice_selected_index = 1
        state = _build(app)
        assert state.field_choice_active is True
        assert state.field_choice_title == "Pattern"
        assert state.field_choice_items == ["50% Grey", "Stage Scene"]
        assert state.field_choice_selected_index == 1

    def test_source_type_selection_passes_through_to_state(
        self,
    ) -> None:
        app = _build_app()
        app._source_type_selection_active = True
        app._available_source_types = [
            ("ndi", "NDI"),
            ("rtsp", "RTSP"),
            ("testpattern", "Test Pattern"),
        ]
        app._selected_source_type_index = 1
        state = _build(app)
        assert state.source_type_selection_active is True
        assert state.available_source_types == [
            ("ndi", "NDI"),
            ("rtsp", "RTSP"),
            ("testpattern", "Test Pattern"),
        ]
        assert state.selected_source_type_index == 1


# --------------------------------------------------------------------------- #
# Marker population
# --------------------------------------------------------------------------- #


class TestMarkerPopulation:
    def test_controlled_marker_pulled_from_server(self) -> None:
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1, pos=(1.0, 2.0, 3.0))},
        )
        state = _build(app)
        assert [t.marker_id for t in state.markers] == [1]
        t0 = state.markers[0]
        assert (t0.x, t0.y, t0.z) == (1.0, 2.0, 3.0)
        assert t0.online is True  # controlled is always online

    def test_viewer_only_marker_pulled_from_receiver(self) -> None:
        app = _build_app(
            controlled=[],
            viewer=[5],
            receiver_markers={5: _FakeMarker(5, pos=(3.0, 4.0, 5.0))},
            online={5: True},
        )
        state = _build(app)
        assert [t.marker_id for t in state.markers] == [5]
        assert state.markers[0].online is True

    def test_offline_viewer_marker_marked_offline(self) -> None:
        app = _build_app(
            viewer=[5],
            receiver_markers={5: _FakeMarker(5)},
            online={5: False},
        )
        state = _build(app)
        assert state.markers[0].online is False

    def test_missing_marker_is_silently_dropped(self) -> None:
        app = _build_app(controlled=[1], viewer=[1])  # no server marker
        state = _build(app)
        assert state.markers == []

    def test_each_card_carries_its_catalog_name_colour_size_and_marker_fader(self) -> None:
        app = _build_app(viewer=[1, 2], receiver_markers={1: _FakeMarker(1), 2: _FakeMarker(2)})
        app._config = replace(app._config, marker=replace(app._config.marker, ball_size=0.4))
        app._marker_catalog = SimpleNamespace(get=lambda mid: SimpleNamespace(name=f"Lead {mid}", color=f"#00000{mid}"))
        app._runtime_services._virtual_faders = SimpleNamespace(fader_count=0, marker_fader_value=lambda mid: mid / 10)
        state = _build(app)
        assert [(t.name, t.color, t.radius, t.marker_fader) for t in state.markers] == [
            ("Lead 1", "#000001", 0.4, 0.1),
            ("Lead 2", "#000002", 0.4, 0.2),
        ]

    def test_a_state_handed_over_is_never_changed_by_later_frames(self) -> None:
        """The HUD render thread may still be drawing a state while several later frames build."""
        markers = {1: _FakeMarker(1)}
        app = _build_app(viewer=[1], receiver_markers=markers)
        first = _build(app)
        drawn = [(t.marker_id, t.x, t.y) for t in first.markers]
        later = []
        # A slow picture spans several frames, all built while it is drawn.
        for step in range(5):
            markers[1].pos = (4.0 + step, 5.0, 0.0)
            app._viewer_ids = [] if step % 2 else [1]
            later.append(_build(app))
        assert all(state is not first for state in later)
        assert [(t.marker_id, t.x, t.y) for t in first.markers] == drawn


# --------------------------------------------------------------------------- #
# Speed derivation
# --------------------------------------------------------------------------- #


class TestSpeedDerivation:
    def test_controlled_with_gamepad_speed_uses_it(self) -> None:
        mgr = _FakeInputManager(marker_speeds={1: 7.5})
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1)},
            input_manager=mgr,
        )
        state = _build(app)
        assert state.markers[0].speed == pytest.approx(7.5)
        # The gamepad-scaled setting is a card value only. The wire carries the
        # marker's velocity, which is zero while it stands still.
        assert app._server._markers[1].set_speed_calls == [_ZERO]

    def test_controlled_without_gamepad_speed_falls_back_to_move_speed(self) -> None:
        """The card shows the move-speed setting; the wire must not. A still
        marker publishing its setting reads as a constant +x velocity to any
        receiver that dead-reckons between packets."""
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1)},
        )  # no input manager
        state = _build(app)
        assert state.markers[0].speed == pytest.approx(app._config.marker.move_speed)
        assert app._server._markers[1].set_speed_calls == [_ZERO]

    def test_controlled_without_gamepad_uses_per_marker_speed_when_set(self) -> None:
        """Per-marker speed override is used when no controller is attached."""
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1)},
        )
        app._config.marker_move_speeds = {1: 5.5}
        state = _build(app)
        assert state.markers[0].speed == pytest.approx(5.5)
        assert app._server._markers[1].set_speed_calls == [_ZERO]

    def test_controlled_marker_absent_from_viewer_ids_still_gets_its_speed_write(self) -> None:
        """``controlled_marker_ids`` and ``viewer_marker_ids`` are edited
        independently, and PSN broadcasts every controlled marker. The write is
        what stamps the tracker's PSN timestamp, so a marker this station drives
        without viewing must not go stale on the wire while it is transmitted."""
        app = _build_app(
            controlled=[1],
            viewer=[],
            server_markers={1: _FakeMarker(1)},
        )
        state = _build(app)

        assert state.markers == []  # not viewed: no card
        assert app._server._markers[1].set_speed_calls == [_ZERO]

    def test_speed_write_happens_once_per_frame_for_a_viewed_controlled_marker(self) -> None:
        """Moving the write out of the viewer loop must not double-stamp a
        marker that is both controlled and viewed."""
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1)},
        )
        _build(app)
        assert app._server._markers[1].set_speed_calls == [_ZERO]

    def test_a_stationary_controlled_marker_is_still_rewritten_every_frame(
        self,
    ) -> None:
        """The write is the marker's freshness stamp, and every output protocol
        reads that stamp to decide whether the position on the wire is still
        live (see ``openfollow.psn.marker.is_marker_stale``). Gating it on
        movement would make a deliberately still marker report as stale: PSN
        would publish it invalid, RTTrPM would stop sending it, and OSC rows
        would go quiet - all while the operator is holding it exactly where
        they want it. The value is zero; the write is not skipped."""
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1)},
        )
        for _ in range(3):
            _build(app)
        assert app._server._markers[1].set_speed_calls == [_ZERO] * 3

    def test_unregistered_controlled_marker_is_skipped(self) -> None:
        """A controlled id the server has not registered yet (mid hot-reload)
        must not raise on the frame path."""
        app = _build_app(controlled=[1, 2], viewer=[], server_markers={1: _FakeMarker(1)})
        _build(app)
        assert app._server._markers[1].set_speed_calls == [_ZERO]

    def test_viewer_without_gamepad_speed_uses_marker_velocity_norm(self) -> None:
        # Velocity (3, 4, 0) → ‖v‖ = 5.
        app = _build_app(
            viewer=[9],
            receiver_markers={9: _FakeMarker(9, speed=(3.0, 4.0, 0.0))},
        )
        state = _build(app)
        assert state.markers[0].speed == pytest.approx(5.0)

    @pytest.mark.parametrize("axis", [0, 1, 2])
    @pytest.mark.parametrize("velocity", [1.5, -0.4])
    def test_moving_controlled_marker_broadcasts_velocity_on_the_moved_axis(self, axis: int, velocity: float) -> None:
        """The wire carries how the marker actually moves: signed, on the axis
        it moves along, zero on the others."""
        marker = _FakeMarker(1)
        app = _build_app(controlled=[1], viewer=[1], server_markers={1: marker})
        for _ in range(60):
            pos = list(marker.pos)
            pos[axis] += velocity * _FRAME_DT
            marker.set_pos(pos[0], pos[1], pos[2])
            _build(app)
        expected = [0.0, 0.0, 0.0]
        expected[axis] = velocity
        assert marker.set_speed_calls[-1] == pytest.approx(tuple(expected), abs=1e-6)

    def test_controlled_card_keeps_the_move_speed_while_the_wire_carries_velocity(self) -> None:
        """The card is the operator's speed-setting readout (what R / T and the
        bumpers adjust); the wire is the marker's motion. They are different
        quantities and stay that way."""
        marker = _FakeMarker(1)
        app = _build_app(controlled=[1], viewer=[1], server_markers={1: marker})
        for _ in range(60):
            x, y, z = marker.pos
            marker.set_pos(x + 0.4 * _FRAME_DT, y, z)
            state = _build(app)
        assert state.markers[0].speed == pytest.approx(app._config.marker.move_speed)
        assert marker.set_speed_calls[-1] == pytest.approx((0.4, 0.0, 0.0), abs=1e-6)

    def test_first_frame_of_a_newly_controlled_marker_writes_zero(self) -> None:
        """No reference position yet: the seed frame reports zero rather than
        treating the marker's position as a displacement from the origin. The
        marker starts one slow frame's travel from the origin, so a reference
        that silently defaulted there would publish an ordinary velocity that
        no clamp or deadband would flatten back to zero."""
        marker = _FakeMarker(1, pos=(0.6 * _FRAME_DT, 0.0, 0.0))
        app = _build_app(controlled=[1], viewer=[1], server_markers={1: marker})
        _build(app)
        assert marker.set_speed_calls == [_ZERO]

    def test_velocity_state_is_pruned_when_a_marker_leaves_the_controlled_set(self) -> None:
        m1, m2 = _FakeMarker(1), _FakeMarker(2)
        app = _build_app(controlled=[1, 2], viewer=[], server_markers={1: m1, 2: m2})
        _build(app)
        assert set(app._marker_velocity_states) == {1, 2}

        app._controlled_ids = [1]
        _build(app)
        assert set(app._marker_velocity_states) == {1}

        # Re-added a little way from where it left: the estimate restarts at
        # the new position (zero); it does not read the move as 6 m/s from the
        # old reference.
        m2.set_pos(0.1, 0.0, 0.0)
        app._controlled_ids = [1, 2]
        _build(app)
        assert m2.set_speed_calls[-1] == _ZERO

    def test_repositioned_marker_writes_a_bounded_velocity_not_a_spike(self) -> None:
        """A reset / OSC snap moves the marker metres in one frame. As a rate
        that is hundreds of m/s, which a dead-reckoning console would
        extrapolate; the wire never carries more than the ceiling."""
        marker = _FakeMarker(1)
        app = _build_app(controlled=[1], viewer=[1], server_markers={1: marker})
        _build(app)
        marker.set_pos(5.0, 0.0, 0.0)
        _build(app)
        assert marker.set_speed_calls[-1][0] == pytest.approx(0.3 * _MAX_REPORTED_SPEED_MPS)

    def test_a_drag_faster_than_the_ceiling_is_not_reported_as_standing_still(self) -> None:
        """A grabbed marker follows the cursor with no glide by default, so an
        ordinary flick moves it far faster than the ceiling. Publishing zero
        there would be the same bug in the other direction: a marker the
        operator can see moving, reported as parked."""
        marker = _FakeMarker(1)
        app = _build_app(controlled=[1], viewer=[1], server_markers={1: marker})
        _build(app)
        for _ in range(60):
            x, y, z = marker.pos
            marker.set_pos(x + 35.0 * _FRAME_DT, y, z)
            _build(app)
        assert marker.set_speed_calls[-1][0] == pytest.approx(_MAX_REPORTED_SPEED_MPS, abs=1e-6)

    def test_frame_dt_reaches_the_estimate(self) -> None:
        """Half a second of the same motion sampled at 60 and at 30 fps lands on
        the same wire velocity: fails if ``dt`` is not threaded through or the
        alpha is not rescaled for it."""

        def run(dt: float, frames: int) -> tuple[float, float, float]:
            marker = _FakeMarker(1)
            app = _build_app(controlled=[1], viewer=[1], server_markers={1: marker})
            _build(app, dt=dt)
            for _ in range(frames):
                x, y, z = marker.pos
                marker.set_pos(x, y + 1.0 * dt, z)
                _build(app, dt=dt)
            return marker.set_speed_calls[-1]

        fast = run(1.0 / 60.0, 30)
        slow = run(1.0 / 30.0, 15)
        assert fast == pytest.approx(slow, abs=1e-9)
        assert 0.0 < fast[1] < 1.0


class TestSpeedRoundTrip:
    """Sender motion → real PSN wire format → real receiver → viewer card."""

    def test_sender_motion_shows_as_that_speed_on_the_viewer_card(self) -> None:
        # Sender: a real Marker this station controls, moving upstage at 1.5 m/s.
        sender_marker = Marker(1, "S")
        sender = _build_app(controlled=[1], viewer=[1], server_markers={1: sender_marker})
        for _ in range(90):
            x, y, z = sender_marker.pos
            sender_marker.set_pos(x, y + 1.5 * _FRAME_DT, z)
            _build(sender)

        # Wire: encode what PsnServer would send and parse it as a peer would.
        info = pypsn.PsnInfo(timestamp=0, version_high=2, version_low=0, frame_id=0, packet_count=1)
        packet = pypsn.PsnDataPacket(info=info, trackers=[sender_marker.to_psn_marker()])
        parsed = pypsn.parse_psn_packet(pypsn.prepare_psn_data_packet_bytes(packet))
        receiver = PsnReceiver()
        receiver._on_packet(parsed)
        received = receiver.get_marker(1)
        assert received is not None
        assert received.speed == pytest.approx((0.0, 1.5, 0.0), abs=1e-3)  # float32 wire

        # Viewer: the card on the peer station reads the received velocity.
        viewer = _build_app(viewer=[1], receiver_markers={1: received}, online={1: True})
        state = _build(viewer)
        assert state.markers[0].speed == pytest.approx(1.5, abs=1e-3)
        cr = FakeCairo()
        draw_marker_card(
            FakeRenderer(state=state),
            cr,
            x=0,
            y=0,
            w=180,
            h=64,
            t=state.markers[0],
            selected=False,
            state=state,
        )
        assert any("1.50 m/s" in text for text in cr.show_text_strings())


# --------------------------------------------------------------------------- #
# Camera, detection, button-detection
# --------------------------------------------------------------------------- #


class TestExternalStateSnapshots:
    def test_camera_params_are_copied_from_app_camera(self) -> None:
        app = _build_app()
        state = _build(app)
        # Pos_x=0, Pos_y=-6, Pos_z=2.5 from _FakeCamera defaults.
        np.testing.assert_allclose(
            state.camera_params,
            [0.0, -6.0, 2.5, -15.0, 0.0, 0.0, 60.0],
        )

    def test_camera_params_are_defensive_copy(self) -> None:
        buf = np.zeros(7, dtype=np.float64)
        app = _build_app()
        state = build_marker_visual_state(
            app,
            system_stats=None,
            person_detector=None,
            cam_params_buffer=buf,
            dt=_FRAME_DT,
        )
        buf[0] = 999.0  # mutate the scratch buffer
        assert state.camera_params[0] != 999.0

    def test_detector_populates_detection_fields(self) -> None:
        app = _build_app()
        dets = [object(), object()]
        detector = SimpleNamespace(detections=dets)
        state = _build(app, person_detector=detector)
        assert state.detections is dets
        # Defaults come from DetectionConfig.
        assert state.detection_show_boxes is True
        assert state.detection_show_labels is True
        assert state.detection_box_color == "#808080"
        assert state.detection_box_thickness == 2

    def test_no_detector_leaves_detection_defaults(self) -> None:
        app = _build_app()
        state = _build(app, person_detector=None)
        assert state.detections == []

    def test_button_detection_is_snapshotted(self) -> None:
        sentinel = object()
        bd = SimpleNamespace(get_state=lambda: sentinel)
        app = _build_app(button_detection=bd)
        state = _build(app)
        assert state.button_detection is sentinel

    def test_no_button_detection_sets_field_to_none(self) -> None:
        app = _build_app(button_detection=None)
        state = _build(app)
        assert state.button_detection is None


# --------------------------------------------------------------------------- #
# Input-state flags
# --------------------------------------------------------------------------- #


class TestButtonNameStyle:
    @pytest.mark.parametrize(
        ("configured", "style"),
        [
            ("standard", ButtonNameStyle.STANDARD),
            ("xbox", ButtonNameStyle.XBOX),
            ("playstation", ButtonNameStyle.PLAYSTATION),
            ("nintendo", ButtonNameStyle.NINTENDO),
        ],
    )
    def test_the_hud_names_buttons_in_the_configured_style(self, configured: str, style: ButtonNameStyle) -> None:
        app = _build_app()
        app._config.controller.button_name_style = configured
        assert _build(app).button_name_style is style

    def test_a_saved_change_reaches_the_next_frame(self) -> None:
        app = _build_app()
        assert _build(app).button_name_style is ButtonNameStyle.STANDARD
        app._config.controller.button_name_style = "playstation"
        assert _build(app).button_name_style is ButtonNameStyle.PLAYSTATION


class TestInputFlags:
    def test_no_input_manager_flags_all_false(self) -> None:
        app = _build_app(input_manager=None)
        state = _build(app)
        assert state.keyboard_connected is False
        assert state.controller_connected is False

    def test_keyboard_connected_reflects_manager_and_config(self) -> None:
        mgr = _FakeInputManager(keyboard_connected=True)
        app = _build_app(input_manager=mgr)
        state = _build(app)
        assert state.keyboard_connected is True

    def test_controller_connected_requires_connected_backend(self) -> None:
        mgr = _FakeInputManager(
            controller_info=[
                {
                    "connected": True,
                    "marker_id": 1,
                    "name": "XBox",
                    "controller_index": 0,
                    "effective_speed": 1.0,
                    "backend": "pygame",
                },
            ]
        )
        app = _build_app(input_manager=mgr)
        state = _build(app)
        assert state.controller_connected is True

    def test_controller_disconnected_reports_false(self) -> None:
        mgr = _FakeInputManager(
            controller_info=[
                {
                    "connected": False,
                    "marker_id": None,
                    "name": "X",
                    "controller_index": 0,
                    "effective_speed": 1.0,
                    "backend": "pygame",
                },
            ]
        )
        app = _build_app(input_manager=mgr)
        state = _build(app)
        assert state.controller_connected is False

    def test_3d_mouse_alone_does_not_report_controller_connected(self) -> None:
        # A connected 3D mouse is a unified controller (it gets a card badge) but
        # has its own help section; it must NOT light the gamepad help/status,
        # which advertises L-Stick / DPAD / bumper controls a puck doesn't have.
        mgr = _FakeInputManager(
            controller_info=[
                {
                    "connected": True,
                    "marker_id": None,
                    "name": "3D Mouse",
                    "controller_index": 0,
                    "effective_speed": 0.0,
                    "backend": "mouse3d",
                },
            ]
        )
        app = _build_app(input_manager=mgr)
        app._config.controller.enabled = True
        state = _build(app)
        assert state.controller_connected is False

    def test_gamepad_alongside_3d_mouse_still_reports_connected(self) -> None:
        mgr = _FakeInputManager(
            controller_info=[
                {
                    "connected": True,
                    "marker_id": None,
                    "name": "3D Mouse",
                    "controller_index": 0,
                    "effective_speed": 0.0,
                    "backend": "mouse3d",
                },
                {
                    "connected": True,
                    "marker_id": 1,
                    "name": "Pad",
                    "controller_index": 1,
                    "effective_speed": 1.0,
                    "backend": "pygame",
                },
            ]
        )
        app = _build_app(input_manager=mgr)
        app._config.controller.enabled = True
        state = _build(app)
        assert state.controller_connected is True


class TestMouse3dHelpBindings:
    """The HUD help overlay surfaces the 3D mouse axis / button map."""

    def test_populated_when_enabled_and_connected(self) -> None:
        mgr = _FakeInputManager(mouse3d_connected=True)
        app = _build_app(input_manager=mgr)
        app._config.mouse3d.enabled = True
        state = _build(app)
        assert state.mouse3d_connected is True
        # Axis map mirrors the per-axis targets from config (tuned defaults).
        assert state.mouse3d_axis_map["pan_x"] == "x"
        assert state.mouse3d_axis_map["yaw"] == "speed"
        # Button map drops the ``btn_`` prefix and carries the raw index.
        assert state.mouse3d_buttons["next_marker"] == 0
        assert state.mouse3d_buttons["prev_marker"] == 1

    def test_off_when_feature_disabled(self) -> None:
        mgr = _FakeInputManager(mouse3d_connected=True)
        app = _build_app(input_manager=mgr)
        app._config.mouse3d.enabled = False
        state = _build(app)
        assert state.mouse3d_connected is False

    def test_off_when_device_disconnected(self) -> None:
        mgr = _FakeInputManager(mouse3d_connected=False)
        app = _build_app(input_manager=mgr)
        app._config.mouse3d.enabled = True
        state = _build(app)
        assert state.mouse3d_connected is False

    def test_off_without_input_manager(self) -> None:
        app = _build_app(input_manager=None)
        app._config.mouse3d.enabled = True
        state = _build(app)
        assert state.mouse3d_connected is False


# --------------------------------------------------------------------------- #
# Controller binding stamped on marker cards + unbound list + HUD help flag
#
# Controller badge is on each marker card; unbound pads shown in Settings menu.
# --------------------------------------------------------------------------- #


class TestControllerBindingOnMarkerCard:
    def test_marker_card_gets_controller_idx_when_pad_bound(self) -> None:
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1)},
            input_manager=_FakeInputManager(
                controller_info=[
                    {
                        "connected": True,
                        "marker_id": 1,
                        "name": "X",
                        "controller_index": 0,
                        "effective_speed": 1.0,
                        "backend": "pygame",
                    },
                ]
            ),
        )
        state = _build(app)
        assert state.markers[0].controller_idx == 0
        assert state.markers[0].controller_connected is True
        assert state.markers[0].is_controlled is True

    def test_marker_card_disconnected_pad_marks_connected_false(self) -> None:
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1)},
            input_manager=_FakeInputManager(
                controller_info=[
                    {
                        "connected": False,
                        "marker_id": 1,
                        "name": "X",
                        "controller_index": 0,
                        "effective_speed": 1.0,
                        "backend": "pygame",
                    },
                ]
            ),
        )
        state = _build(app)
        assert state.markers[0].controller_idx == 0
        assert state.markers[0].controller_connected is False

    def test_marker_without_pad_has_none_controller_idx(self) -> None:
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1)},
        )
        state = _build(app)
        assert state.markers[0].controller_idx is None
        assert state.markers[0].controller_connected is False
        assert state.markers[0].is_controlled is True

    def test_viewer_only_marker_has_is_controlled_false(self) -> None:
        # Marker 9 is in viewer_marker_ids but NOT in controlled_marker_ids.
        app = _build_app(
            viewer=[9],
            receiver_markers={9: _FakeMarker(9, speed=(0.0, 0.0, 0.0))},
        )
        state = _build(app)
        assert state.markers[0].is_controlled is False
        assert state.markers[0].controller_idx is None

    @pytest.mark.parametrize(
        ("slot_kind", "kind"), [("gamepad", "gamepad"), ("mouse3d", "mouse3d"), ("joystick", "gamepad")]
    )
    def test_unbound_controllers_collected_with_their_kind(self, slot_kind: str, kind: str) -> None:
        """A 3D mouse with no marker is as unbound as a gamepad, named by its slot kind; any other kind is a gamepad."""
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1)},
            input_manager=_FakeInputManager(
                controller_info=[
                    {
                        "connected": True,
                        "marker_id": 1,
                        "name": "X",
                        "controller_index": 0,
                        "effective_speed": 1.0,
                        "backend": "pygame",
                    },
                    {
                        "connected": True,
                        "marker_id": None,
                        "name": "Y",
                        "controller_index": 2,
                        "effective_speed": 1.0,
                        "kind": slot_kind,
                    },
                ]
            ),
        )
        state = _build(app)
        assert state.unbound_controllers == [(2, kind)]

    def test_disconnected_unbound_controller_is_dropped(self) -> None:
        """A pad that's both disconnected AND unbound carries no actionable
        information (operator can't see it nor route it) – drop it from
        the Settings menu list."""
        app = _build_app(
            input_manager=_FakeInputManager(
                controller_info=[
                    {
                        "connected": False,
                        "marker_id": None,
                        "name": "Y",
                        "controller_index": 2,
                        "effective_speed": 1.0,
                        "backend": "pygame",
                    },
                ]
            ),
        )
        state = _build(app)
        assert state.unbound_controllers == []


class TestControllerTextAndHelp:
    def test_hud_help_flag_propagates(self) -> None:
        app = _build_app(show_hud_help=False)
        state = _build(app)
        assert state.show_hud_help is False


# --------------------------------------------------------------------------- #
# Virtual fader display stack
# --------------------------------------------------------------------------- #


class _FakeVirtualFaderBus:
    """Minimal :class:`VirtualFaderBus` stand-in. Public surface only:
    ``fader_count`` / ``name`` / ``value`` / ``is_picked_up`` /
    ``show_on_display`` – that's everything
    :func:`build_marker_visual_state` reads."""

    def __init__(self, faders: list[dict]) -> None:
        self._faders = faders
        self.fader_count = len(faders)

    def name(self, index: int) -> str:
        return self._faders[index - 1]["name"]

    def value(self, index: int) -> float:
        return self._faders[index - 1]["value"]

    def is_picked_up(self, index: int) -> bool:
        return self._faders[index - 1]["picked_up"]

    def show_on_display(self, index: int) -> bool:
        return self._faders[index - 1]["show"]


class TestVirtualFaderStack:
    """``build_marker_visual_state`` populates
    ``state.virtual_faders_display`` from the running fader bus.
    Only faders whose ``show_on_display`` is ``True`` produce an
    entry; the order tracks the fader's index so the renderer's
    bottom-up stack matches operator expectations."""

    def test_no_runtime_services_leaves_empty(
        self,
    ) -> None:
        """Boot / mid-restart windows have no runtime services
        attached. The default state field is empty and the renderer
        draws nothing – same path as "no fader configured to show"."""
        app = _build_app()
        # ``_build_app`` already sets ``_runtime_services`` to a
        # namespace without ``_virtual_faders`` – the helper's
        # getattr guard treats a missing attribute as "no bus".
        state = _build(app)
        assert state.virtual_faders_display == []

    def test_no_bus_attached_leaves_empty(
        self,
    ) -> None:
        app = _build_app()
        app._runtime_services = SimpleNamespace(_virtual_faders=None)
        state = _build(app)
        assert state.virtual_faders_display == []

    def test_only_show_on_display_faders_appear(
        self,
    ) -> None:
        app = _build_app()
        bus = _FakeVirtualFaderBus(
            [
                {
                    "name": "Master",
                    "value": 0.5,
                    "picked_up": True,
                    "show": True,
                },
                {
                    "name": "Hidden",
                    "value": 0.25,
                    "picked_up": True,
                    "show": False,
                },
                {
                    "name": "Aux",
                    "value": 0.75,
                    "picked_up": False,
                    "show": True,
                },
            ]
        )
        app._runtime_services = SimpleNamespace(_virtual_faders=bus)
        state = _build(app)
        # Two entries: Master (index 1) + Aux (index 3). The
        # show-off middle fader is excluded.
        assert len(state.virtual_faders_display) == 2
        assert [vf.name for vf in state.virtual_faders_display] == [
            "Master",
            "Aux",
        ]
        # Ordering preserved + per-fader fields plumbed through.
        master, aux = state.virtual_faders_display
        assert master.index == 1
        assert master.value == 0.5
        assert master.picked_up is True
        assert aux.index == 3
        assert aux.value == 0.75
        assert aux.picked_up is False

    def test_pool_reuse_clears_stale_entries(
        self,
    ) -> None:
        app = _build_app()
        bus_with = _FakeVirtualFaderBus(
            [
                {
                    "name": "Master",
                    "value": 0.5,
                    "picked_up": True,
                    "show": True,
                },
            ]
        )
        app._runtime_services = SimpleNamespace(_virtual_faders=bus_with)
        state = _build(app)
        assert len(state.virtual_faders_display) == 1
        # Rebuild with no bus – the same pool slot gets reset.
        app._runtime_services = SimpleNamespace(_virtual_faders=None)
        state = _build(app)
        assert state.virtual_faders_display == []


# --------------------------------------------------------------------------- #
# Status flags
# --------------------------------------------------------------------------- #


class TestStatusFlagsSnapshot:
    """``build_marker_visual_state`` snapshots every truthy entry
    in :attr:`AppRuntimeServices._status_flags` into
    :attr:`OverlayState.status_flags`. The badge renderer reads
    that list directly; ``None`` / empty values are filtered out
    so a cleared condition doesn't paint a stale row."""

    def test_no_runtime_services_leaves_empty(
        self,
    ) -> None:
        app = _build_app()
        # Default ``_runtime_services`` SimpleNamespace has no
        # ``_status_flags`` attribute – the helper's getattr guard
        # treats that as "no flags".
        state = _build(app)
        assert state.status_flags == []

    def test_truthy_entries_surface_in_order(
        self,
    ) -> None:
        app = _build_app()
        # ``dict`` preserves insertion order; Python 3.7+ guarantees
        # this, so the badge stack reads consistently across frames.
        flags: dict[str, str | None] = {}
        flags["midi_unavailable"] = "MIDI backend error"
        flags["midi_patch_missing"] = "Patch missing: Workspace 1"
        app._runtime_services = SimpleNamespace(_status_flags=flags)
        state = _build(app)
        assert state.status_flags == [
            ("midi_unavailable", "MIDI backend error", "error"),
            ("midi_patch_missing", "Patch missing: Workspace 1", "error"),
        ]

    def test_none_values_filtered_out(
        self,
    ) -> None:
        app = _build_app()
        flags: dict[str, str | None] = {
            "midi_unavailable": None,  # cleared
            "midi_patch_missing": "Patch missing",
            "spurious": "",  # also falsy
        }
        app._runtime_services = SimpleNamespace(_status_flags=flags)
        state = _build(app)
        assert state.status_flags == [
            ("midi_patch_missing", "Patch missing", "error"),
        ]

    def test_severity_tuple_value_maps_to_info(
        self,
    ) -> None:
        """A subsystem can write a ``(severity, message)`` tuple to pick the
        badge styling; a plain string keeps the back-compat ``"error"``."""
        app = _build_app()
        flags: dict[str, object] = {
            "update_available": ("info", "Update available"),
            "midi_unavailable": "Backend down",
            # A tuple whose message is empty is a cleared condition too – it
            # must be filtered out, same as a None / empty string value.
            "cleared": ("info", ""),
        }
        app._runtime_services = SimpleNamespace(_status_flags=flags)
        state = _build(app)
        assert state.status_flags == [
            ("midi_unavailable", "Backend down", "error"),
            ("update_available", "Update available", "info"),
        ]

    def test_malformed_tuple_value_degrades_without_raising(
        self,
    ) -> None:
        """The ``(severity, message)`` contract is 2-arity, but the build
        runs on the per-frame path – an off-spec tuple (wrong length) must
        degrade gracefully rather than raise ``ValueError`` and abort the
        frame. Missing severity falls back to ``"error"``; a tuple with no
        message is filtered out like an empty/None value."""
        app = _build_app()
        flags: dict[str, object] = {
            # 1-tuple: no message → filtered out (same as empty string).
            "short": ("info",),
            # 3-tuple: takes the first two (severity, message); extra ignored.
            "long": ("info", "Three parts", "ignored"),
            # 0-tuple: nothing usable → filtered.
            "empty": (),
        }
        app._runtime_services = SimpleNamespace(_status_flags=flags)
        state = _build(app)
        assert state.status_flags == [
            ("long", "Three parts", "info"),
        ]

    def test_faults_come_before_notices_whoever_raised_them(
        self,
    ) -> None:
        """The badge folds rows past its first few into "+N more"; a held
        notice must never push a fault there."""
        app = _build_app()
        flags: dict[str, object] = {
            "pushed_settings": ("info", "Settings pushed from Stage Left"),
            "diagnostics_export": ("success", "Diagnostics saved to SanDisk Ultra"),
            "late_caution": ("caution", "Caution"),
            "midi_unavailable": "Backend down",
        }
        app._runtime_services = SimpleNamespace(_status_flags=flags)
        state = _build(app)
        assert [row[2] for row in state.status_flags] == ["error", "caution", "info", "success"]
        assert state.status_flags[0] == ("midi_unavailable", "Backend down", "error")

    def test_a_message_that_is_not_text_is_drawn_as_its_text(
        self,
    ) -> None:
        """Cairo measures and draws only text; any other value raised inside
        the draw callback and took the whole HUD down to "Overlay Error"."""
        app = _build_app()
        flags: dict[str, object] = {
            "count": ("info", 5),
            "listed": ("info", ["oops"]),
            "bare": 7,
        }
        app._runtime_services = SimpleNamespace(_status_flags=flags)
        state = _build(app)
        assert state.status_flags == [
            ("bare", "7", "error"),
            ("count", "5", "info"),
            ("listed", "['oops']", "info"),
        ]
        cr = FakeCairo()
        draw_status_badge(FakeRenderer(state=state), cr, state, 1920, 1080)
        assert {"5", "['oops']", "7"} <= set(cr.show_text_strings())

    def test_pool_reuse_clears_stale_flags(
        self,
    ) -> None:
        app = _build_app()
        flags1: dict[str, str | None] = {"midi_unavailable": "boom"}
        app._runtime_services = SimpleNamespace(_status_flags=flags1)
        state = _build(app)
        assert len(state.status_flags) == 1
        # Subsystems cleared the flag – the next build must NOT see
        # the previous frame's entry.
        app._runtime_services = SimpleNamespace(_status_flags={})
        state = _build(app)
        assert state.status_flags == []


def _controller_entry(unified_idx: int, *, name: str = "Pad", connected: bool = True) -> dict:
    """A unified controller-info entry as ``get_controller_info`` returns."""
    return {
        "controller_index": unified_idx,
        "name": name,
        "connected": connected,
        "marker_id": None,
        "effective_speed": 1.0,
        "backend": "pygame",
    }


class TestMultiControllerMarkerCycle:
    """Marker next/prev cycling is hidden when ≥2 controllers (gamepads +
    3D mice, the unified slot space) are connected."""

    def test_single_controller_enables_cycle(self) -> None:
        app = _build_app(input_manager=_FakeInputManager(controller_info=[_controller_entry(0)]))
        state = _build(app)
        assert state.marker_cycle_enabled is True
        # The bindings stay in the label dicts; only the help row is gated.
        assert "next_marker" in state.button_labels
        assert "prev_marker" in state.button_labels

    def test_two_gamepads_disable_cycle(self) -> None:
        app = _build_app(
            input_manager=_FakeInputManager(
                controller_info=[_controller_entry(0), _controller_entry(1)],
            )
        )
        state = _build(app)
        assert state.marker_cycle_enabled is False

    def test_gamepad_plus_3d_mouse_disables_cycle(self) -> None:
        """A 3D mouse paired with a gamepad is two unified controllers, so
        cycling is suppressed for both – the cross-type case."""
        app = _build_app(
            input_manager=_FakeInputManager(
                controller_info=[
                    _controller_entry(0, name="3D Mouse"),
                    _controller_entry(1),
                ],
            )
        )
        state = _build(app)
        assert state.marker_cycle_enabled is False

    def test_no_input_manager_enables_cycle(self) -> None:
        """No input manager (early startup) keeps cycling enabled – zero
        controllers behaves like a single controller (``<= 1``)."""
        app = _build_app(input_manager=None)
        state = _build(app)
        assert state.marker_cycle_enabled is True


# --------------------------------------------------------------------------- #
# Operator-message views
# --------------------------------------------------------------------------- #


class _FakeCatalogEntry:
    def __init__(self, name: str, color: str) -> None:
        self.name = name
        self.color = color


class _FakeCatalog:
    def __init__(self, entries: dict[int, tuple[str, str]]) -> None:
        self._entries = entries

    def get(self, marker_id: int) -> Any:
        hit = self._entries.get(marker_id)
        return _FakeCatalogEntry(*hit) if hit is not None else None


def _attach_store(app: SimpleNamespace, store: Any, catalog: Any = None) -> None:
    app._runtime_services._operator_message_store = store
    # Section defaults off; enable for the populated-path tests.
    app._config.operator_messages.enabled = True
    if catalog is not None:
        app._marker_catalog = catalog


class TestOperatorMessageViews:
    def test_no_store_leaves_empty(self) -> None:
        app = _build_app()
        state = _build(app)
        assert state.operator_messages == []
        assert state.operator_message_overflow == 0

    def test_broadcast_and_keyed_populate_newest_first(self) -> None:
        from openfollow.operator_messages import OperatorMessageStore

        app = _build_app(controlled=[3])
        store = OperatorMessageStore(clock=lambda: 0.0)
        store.add("bcast", marker_id=0, duration_s=0.0)
        store.add("forM3", info="detail", marker_id=3, duration_s=0.0)
        _attach_store(app, store, _FakeCatalog({3: ("Spot 3", "#0652dd")}))

        state = _build(app)
        views = state.operator_messages
        assert [v.message for v in views] == ["forM3", "bcast"]  # newest-first
        keyed, bcast = views
        assert keyed.marker_name == "Spot 3"
        assert keyed.marker_color == "#0652dd"
        assert keyed.info == "detail"
        assert bcast.marker_id == 0
        assert bcast.marker_name == "" and bcast.marker_color == ""
        assert state.operator_message_position == "bottom"
        assert state.operator_message_overflow == 0

    def test_switched_off_messages_still_show_the_apps_own_prompts(self) -> None:
        from openfollow.operator_messages import OperatorMessageStore

        app = _build_app()
        store = OperatorMessageStore(clock=lambda: 0.0)
        store.add("from OSC")
        store.add("Press a button on the controller for C2", from_app=True)
        _attach_store(app, store)
        app._config.operator_messages.enabled = False

        state = _build(app)
        assert [v.message for v in state.operator_messages] == ["Press a button on the controller for C2"]
        assert state.operator_message_overflow == 0

    def test_keyed_without_catalog_entry_uses_palette_fallback(self) -> None:
        from openfollow.operator_messages import OperatorMessageStore

        app = _build_app(controlled=[5])
        store = OperatorMessageStore(clock=lambda: 0.0)
        store.add("x", marker_id=5)
        _attach_store(app, store, _FakeCatalog({}))  # no entry for 5

        state = _build(app)
        view = state.operator_messages[0]
        assert view.marker_name == ""  # → renderer paints "M5"
        assert view.marker_color.startswith("#")  # palette fallback colour

    def test_expired_filtered_forever_kept(self) -> None:
        from openfollow.operator_messages import OperatorMessageStore

        app = _build_app()
        # Store clock pinned to 0; the builder snapshots at real
        # monotonic() (>> 0), so the 1 s message is already expired while
        # the forever (duration 0) one survives.
        store = OperatorMessageStore(clock=lambda: 0.0)
        store.add("gone", marker_id=0, duration_s=1.0)
        store.add("kept", marker_id=0, duration_s=0.0)
        _attach_store(app, store)

        state = _build(app)
        assert [v.message for v in state.operator_messages] == ["kept"]
        assert all(v.is_forever for v in state.operator_messages)

    def test_max_visible_caps_with_overflow(self) -> None:
        from openfollow.operator_messages import OperatorMessageStore

        app = _build_app()  # default max_visible = 5
        store = OperatorMessageStore(clock=lambda: 0.0)
        for i in range(7):
            store.add(f"m{i}", marker_id=0, duration_s=0.0)
        _attach_store(app, store)

        state = _build(app)
        assert len(state.operator_messages) == 5
        assert state.operator_message_overflow == 2
        # Newest five kept.
        assert [v.message for v in state.operator_messages] == ["m6", "m5", "m4", "m3", "m2"]

    def test_position_from_config(self) -> None:
        from openfollow.operator_messages import OperatorMessageStore

        app = _build_app()
        app._config.operator_messages.position = "top"
        store = OperatorMessageStore(clock=lambda: 0.0)
        store.add("x", marker_id=0)
        _attach_store(app, store)

        state = _build(app)
        assert state.operator_message_position == "top"

    def test_disabled_section_renders_no_views(self) -> None:
        from openfollow.operator_messages import OperatorMessageStore

        app = _build_app()
        store = OperatorMessageStore(clock=lambda: 0.0)
        store.add("x", marker_id=0)
        _attach_store(app, store)
        app._config.operator_messages.enabled = False  # flip back off after attach

        state = _build(app)
        assert state.operator_messages == []


class TestLatencyWarningCard:
    """While a Measure dialog shows its warnings, the Operator Screen shows one operator-message card of its own."""

    def _app(self, clock: list[float]) -> tuple[SimpleNamespace, Any]:
        from openfollow.runtime.latency_warning import LatencyWarning

        app = _build_app()
        warning = LatencyWarning(clock=lambda: clock[0])
        app._web_commands = SimpleNamespace(latency_warning=warning)
        return app, warning

    def test_the_card_shows_with_operator_messages_switched_off(self) -> None:
        from openfollow.operator_messages import OperatorMessageStore
        from openfollow.runtime import latency_warning as lw

        clock = [100.0]
        app, warning = self._app(clock)
        store = OperatorMessageStore(clock=lambda: 0.0)
        store.add("osc", marker_id=0, duration_s=0.0)
        _attach_store(app, store)
        app._config.operator_messages.enabled = False
        app._config.operator_messages.position = "top"
        app._config.operator_messages.scale = 1.5
        warning.renew(warning.token())

        state = _build(app)
        (card,) = state.operator_messages
        assert (card.message, card.info) == (lw.MESSAGE, lw.INFO)
        assert card.marker_id == 0 and card.is_forever
        assert (card.headline, card.headline_level) == (lw.HEADLINE, "caution")
        assert (state.operator_message_position, state.operator_message_scale) == ("top", 1.5)

    def test_the_card_is_one_more_beside_the_osc_messages(self) -> None:
        from openfollow.operator_messages import OperatorMessageStore
        from openfollow.runtime import latency_warning as lw

        clock = [100.0]
        app, warning = self._app(clock)
        store = OperatorMessageStore(clock=lambda: 0.0)
        for i in range(7):
            store.add(f"m{i}", marker_id=0, duration_s=0.0)
        _attach_store(app, store)
        warning.renew(warning.token())

        state = _build(app)
        assert [v.message for v in state.operator_messages] == [lw.MESSAGE, "m6", "m5", "m4", "m3", "m2"]
        assert state.operator_message_overflow == 2

    def test_the_card_goes_once_no_dialog_renewed_it_for_a_few_seconds(self) -> None:
        from openfollow.runtime import latency_warning as lw

        clock = [100.0]
        app, warning = self._app(clock)
        token = warning.token()
        warning.renew(token)
        clock[0] += lw.STALE_S
        warning.renew(token)
        clock[0] += lw.STALE_S
        assert len(_build(app).operator_messages) == 1
        clock[0] += 0.5
        assert _build(app).operator_messages == []

    def test_the_operator_screen_draws_the_card_without_a_countdown(self) -> None:
        from openfollow.runtime import latency_warning as lw
        from openfollow.runtime.overlay_draw_messages import draw_operator_messages

        app, warning = self._app([100.0])
        warning.renew(warning.token())
        state = _build(app)
        cr = FakeCairo()
        draw_operator_messages(FakeRenderer(state=state), cr, state, 1280, 720)
        assert cr.find_texts(lw.MESSAGE)
        assert cr.find_texts("The Operator Screen will flash black and white.")
        assert cr.rects == []


# --------------------------------------------------------------------------- #
# Detection assist-mode AI-output ghost
# --------------------------------------------------------------------------- #


class TestZoneLiftOnTheScreen:
    """A zone's lift is drawn where it is sent: the card's Z, the floor elements, the broadcast velocity."""

    def test_a_lifted_marker_is_drawn_at_its_sent_z(self) -> None:
        marker = _FakeMarker(1, pos=(1.0, 2.0, 1.25))
        marker.lift = 0.5
        state = _build(_build_app(controlled=[1], viewer=[1], server_markers={1: marker}))
        drawn = state.markers[0]
        assert (drawn.x, drawn.y, drawn.z, drawn.lift) == (1.0, 2.0, 1.75, 0.5)
        assert marker.pos == (1.0, 2.0, 1.25)

    def test_a_received_marker_is_drawn_unlifted(self) -> None:
        received = _FakeMarker(2, pos=(1.0, 2.0, 1.25))
        state = _build(_build_app(viewer=[2], receiver_markers={2: received}))
        assert (state.markers[0].z, state.markers[0].lift) == (1.25, 0.0)

    def test_the_assist_anchor_and_its_ghost_are_both_lifted(self) -> None:
        marker = _FakeMarker(1, pos=(2.0, 3.0, 0.0))
        marker.lift = 0.4
        app = _build_app(controlled=[1], viewer=[1], server_markers={1: marker})
        app._config.detection.enabled = True
        app._config.ui = UiConfig(shown_features=["detection"])
        app._config.detection.pin_mode = "assist"
        get_or_create_manual_marker(app, 1).set_pos(7.0, 8.0, 1.0)
        state = _build(app)
        drawn = {m.is_ghost: m for m in state.markers}
        assert (drawn[False].z, drawn[False].lift) == (pytest.approx(1.4), 0.4)
        assert (drawn[True].z, drawn[True].lift) == (pytest.approx(0.4), 0.4)

    def test_a_lift_easing_in_moves_the_broadcast_velocity(self) -> None:
        marker = _FakeMarker(1, pos=(1.0, 2.0, 1.0))
        app = _build_app(controlled=[1], viewer=[1], server_markers={1: marker})
        for _ in range(60):
            marker.lift += 0.3 * _FRAME_DT
            _build(app)
        assert marker.set_speed_calls[-1] == pytest.approx((0.0, 0.0, 0.3), abs=1e-6)


def _set_fast(app: SimpleNamespace, *, prediction_ms: int, return_ms: int, smoothing_ms: int, reversal: str) -> None:
    cfg = app._config.marker
    cfg.fast_prediction_ms, cfg.fast_return_ms, cfg.fast_smoothing_ms = prediction_ms, return_ms, smoothing_ms
    cfg.fast_reversal = reversal


def _shift(marker: Marker) -> tuple[float, float]:
    """The X/Y prediction a marker sends on top of where it really is."""
    sent, real = marker.sent_pos, marker.lifted_pos
    return (sent[0] - real[0], sent[1] - real[1])


class TestOutputPrediction:
    """The prediction rides on what every output sends; the station itself keeps the real position."""

    @staticmethod
    def _app(
        *,
        horizon_ms: int | None = 500,
        feature: bool = True,
        return_ms: int = 400,
        smoothing_ms: int = 0,
        reversal: str = "glide",
    ) -> tuple[SimpleNamespace, Marker]:
        """Marker 1 on the Fast profile, set to these values; ``horizon_ms=None`` leaves it Off."""
        marker = Marker(1, "T1")
        marker.set_pos(0.0, 0.0, 1.0)
        app = _build_app(controlled=[1], viewer=[1], server_markers={1: marker})  # type: ignore[dict-item]
        if horizon_ms is not None:
            app._config.marker_prediction_profiles = {1: "fast"}
            _set_fast(app, prediction_ms=horizon_ms, return_ms=return_ms, smoothing_ms=smoothing_ms, reversal=reversal)
        others = [k for k in app._config.ui.shown_features if k != "output_prediction"]
        app._config.ui.shown_features = [*others, "output_prediction"] if feature else others
        return app, marker

    @staticmethod
    def _walk(app: SimpleNamespace, marker: Marker, *, vx: float, frames: int = 120) -> OverlayState:
        state = _build(app)
        for _ in range(frames):
            x, y, z = marker.pos
            marker.set_pos(x + vx * _FRAME_DT, y, z)
            state = _build(app)
        return state

    def test_a_moving_marker_is_sent_ahead_by_velocity_times_horizon(self) -> None:
        app, marker = self._app(horizon_ms=500)
        self._walk(app, marker, vx=1.5)
        x, y, z = marker.pos
        assert marker.sent_pos == pytest.approx((x + 0.75, y, z), abs=1e-3)

    def test_the_station_draws_the_real_position(self) -> None:
        app, marker = self._app(horizon_ms=1000)
        state = self._walk(app, marker, vx=1.0)
        drawn = state.markers[0]
        assert (drawn.x, drawn.y, drawn.z) == pytest.approx(marker.pos)

    def test_the_prediction_never_feeds_the_broadcast_velocity(self) -> None:
        predicted_app, predicted = self._app(horizon_ms=1000)
        plain_app, plain = self._app(horizon_ms=None)
        self._walk(predicted_app, predicted, vx=1.2)
        self._walk(plain_app, plain, vx=1.2)
        assert predicted.speed == pytest.approx(plain.speed)
        assert predicted.speed[0] == pytest.approx(1.2, abs=1e-3)

    def test_the_feature_off_sends_the_real_position(self) -> None:
        app, marker = self._app(horizon_ms=1000, feature=False)
        self._walk(app, marker, vx=1.0)
        assert marker.sent_pos == marker.pos

    def test_switching_the_feature_off_takes_a_running_prediction_back_over_its_return_time(self) -> None:
        app, marker = self._app(horizon_ms=1000, return_ms=400)
        self._walk(app, marker, vx=1.0)
        app._config.ui.shown_features = [k for k in app._config.ui.shown_features if k != "output_prediction"]
        _build(app)
        assert _shift(marker)[0] > 0.9
        for _ in range(90):
            _build(app)
        assert _shift(marker) == (0.0, 0.0)

    def test_the_feature_off_runs_every_marker_off_smoothing_included(self) -> None:
        app, marker = self._app(horizon_ms=500, smoothing_ms=500, feature=False)
        self._walk(app, marker, vx=1.5)
        assert marker.sent_pos == marker.pos

    def test_each_marker_runs_its_own_profile(self) -> None:
        fast, slow = Marker(1, "T1"), Marker(2, "T2")
        app = _build_app(controlled=[1, 2], viewer=[1, 2], server_markers={1: fast, 2: slow})  # type: ignore[dict-item]
        app._config.marker_prediction_profiles = {1: "fast", 2: "slow"}
        _set_fast(app, prediction_ms=500, return_ms=0, smoothing_ms=0, reversal="glide")
        app._config.marker.slow_prediction_ms, app._config.marker.slow_smoothing_ms = 200, 0
        for _ in range(120):
            for marker in (fast, slow):
                x, y, z = marker.pos
                marker.set_pos(x + _FRAME_DT, y, z)
            _build(app)
        assert _shift(fast)[0] == pytest.approx(0.5, abs=1e-3)
        assert _shift(slow)[0] == pytest.approx(0.2, abs=1e-3)

    def test_a_marker_on_off_is_not_predicted(self) -> None:
        app, marker = self._app(horizon_ms=None)
        self._walk(app, marker, vx=1.0)
        assert marker.sent_pos == marker.pos

    def test_a_still_marker_is_not_predicted(self) -> None:
        app, marker = self._app(horizon_ms=1000)
        for _ in range(30):
            _build(app)
        assert _shift(marker) == (0.0, 0.0)

    def test_a_stop_overshoots_then_settles(self) -> None:
        app, marker = self._app(horizon_ms=1000)
        self._walk(app, marker, vx=1.5)
        _build(app)
        assert marker.sent_pos[0] > marker.pos[0] + 0.5
        for _ in range(240):
            _build(app)
        assert marker.sent_pos == pytest.approx(marker.pos)

    def test_a_snap_is_never_thrown_past_its_target(self) -> None:
        """A repositioning leaves a decaying velocity behind; no frame sends a prediction from it."""
        app, marker = self._app(horizon_ms=1000)
        _build(app)
        marker.set_pos(10.0, 0.0, 1.0)
        predictions = []
        for _ in range(120):
            _build(app)
            predictions.append(math.hypot(*_shift(marker)))
        assert max(predictions) == 0.0
        assert marker.sent_pos == marker.pos

    def test_walking_on_after_a_snap_predictions_again(self) -> None:
        app, marker = self._app(horizon_ms=500)
        _build(app)
        marker.set_pos(10.0, 0.0, 1.0)
        self._walk(app, marker, vx=1.0, frames=150)
        assert _shift(marker)[0] == pytest.approx(0.5, abs=1e-3)

    def test_a_short_nudge_is_sent_less_than_its_full_prediction(self) -> None:
        app, marker = self._app(horizon_ms=500)
        self._walk(app, marker, vx=1.5, frames=10)
        assert 0.0 < _shift(marker)[0] < 0.75 / 2

    def test_no_return_time_takes_the_prediction_back_within_a_few_frames(self) -> None:
        app, marker = self._app(horizon_ms=500, return_ms=0)
        self._walk(app, marker, vx=1.5)
        for _ in range(15):
            _build(app)
        assert _shift(marker) == (0.0, 0.0)

    def test_a_stop_eases_back_over_the_return_time(self) -> None:
        app, marker = self._app(horizon_ms=500, return_ms=1000)
        self._walk(app, marker, vx=1.5)
        for _ in range(15):
            _build(app)
        assert _shift(marker)[0] > 0.5
        for _ in range(180):
            _build(app)
        assert _shift(marker) == (0.0, 0.0)

    def test_a_changed_return_time_applies_from_the_next_frame(self) -> None:
        app, marker = self._app(horizon_ms=500, return_ms=2000)
        self._walk(app, marker, vx=1.5)
        for _ in range(10):
            _build(app)
        assert _shift(marker)[0] > 0.6
        app._config.marker.fast_return_ms = 0
        _build(app)
        assert _shift(marker) == (0.0, 0.0)

    def test_a_received_marker_is_never_predicted(self) -> None:
        received = Marker(2, "R", remote=True)
        app = _build_app(viewer=[2], receiver_markers={2: received})  # type: ignore[dict-item]
        app._config.marker_prediction_profiles = {2: "fast"}
        app._config.ui.shown_features = [*app._config.ui.shown_features, "output_prediction"]
        _build(app)
        assert _shift(received) == (0.0, 0.0)


class TestPredictionProfiles:
    """Profiles change live, mid-move, and a reversal may jump the sent point."""

    @staticmethod
    def _app() -> tuple[SimpleNamespace, Marker]:
        """Marker 1 with every profile at its suggested values, starting Off."""
        app, marker = TestOutputPrediction._app(horizon_ms=None)
        app._config.marker = MarkerConfig()
        return app, marker

    def test_switching_profiles_mid_move_never_jumps(self) -> None:
        app, marker = self._app()
        sent = []
        for profile in ("off", "fast", "slow", "medium", "off"):
            app._config.marker_prediction_profiles = {} if profile == "off" else {1: profile}
            for _ in range(90):
                x, y, z = marker.pos
                marker.set_pos(x + 1.5 * _FRAME_DT, y, z)
                _build(app)
                sent.append(_sent_x(marker))
        steps = [abs(b - a) for a, b in zip(sent, sent[1:], strict=False)]
        # Walking moves it 0.025 m a frame; a jump would move it by the whole 0.45 m lead at once.
        # Off takes the lead back over the return time the profile had, as a stop would.
        assert max(steps) < 0.06
        assert marker.sent_pos == marker.pos

    @pytest.mark.parametrize(("profile", "most_behind"), [("slow", 0.04), ("medium", 0.0), ("fast", 0.0)])
    def test_a_start_from_rest_is_sent_without_delay_except_a_little_on_slow(
        self, profile: str, most_behind: float
    ) -> None:
        app, marker = self._app()
        app._config.marker_prediction_profiles = {1: profile}
        for _ in range(30):
            _build(app)
        behind = []
        for _ in range(60):
            x, y, z = marker.pos
            marker.set_pos(x + 2.0 * _FRAME_DT, y, z)
            _build(app)
            behind.append(marker.pos[0] - _sent_x(marker))
        assert max(behind) <= most_behind + 1e-9
        assert (max(behind) > 0.01) is (profile == "slow")

    @pytest.mark.parametrize(("profile", "jumps"), [("slow", False), ("medium", True), ("fast", True)])
    def test_a_reversal_jumps_only_where_the_profile_says(self, profile: str, jumps: bool) -> None:
        app, marker = self._app()
        app._config.marker_prediction_profiles = {1: profile}
        TestOutputPrediction._walk(app, marker, vx=2.0)
        sent = []
        for _ in range(30):
            x, y, z = marker.pos
            marker.set_pos(x - 2.0 * _FRAME_DT, y, z)
            _build(app)
            sent.append(_sent_x(marker))
        biggest = max(abs(b - a) for a, b in zip(sent, sent[1:], strict=False))
        assert (biggest > 0.25) is jumps

    def test_a_jump_ahead_lands_ahead_without_smoothing_it_away(self) -> None:
        app, marker = self._app()
        app._config.marker.fast_smoothing_ms = 500
        app._config.marker_prediction_profiles = {1: "fast"}
        TestOutputPrediction._walk(app, marker, vx=2.0)
        # Read right after the jump: later the smoothing trails the new direction anyway.
        for _ in range(8):
            x, y, z = marker.pos
            marker.set_pos(x - 2.0 * _FRAME_DT, y, z)
            _build(app)
        assert _sent_x(marker) < marker.pos[0] - 0.3

    def test_a_jump_to_the_marker_without_smoothing_sends_the_marker(self) -> None:
        app, marker = self._app()
        app._config.marker.medium_smoothing_ms = 0
        app._config.marker_prediction_profiles = {1: "medium"}
        TestOutputPrediction._walk(app, marker, vx=2.0)
        assert _sent_x(marker) > marker.pos[0] + 0.3
        for _ in range(6):
            x, y, z = marker.pos
            marker.set_pos(x - 2.0 * _FRAME_DT, y, z)
            _build(app)
        # Reversed 0.1 s ago, past the 50 ms hold: the jump left only the new direction's first build-up.
        assert abs(_sent_x(marker) - marker.pos[0]) < 0.1

    @staticmethod
    def _leads(*, stick: bool, other_writer: bool = False) -> list[float]:
        """The prediction of each frame of a walk from rest; *other_writer* moves the marker beside the stick."""
        app, marker = TestOutputPrediction._app(horizon_ms=300, return_ms=150)
        app._input_manager = _FakeInputManager()
        _build(app)
        leads = []
        for _ in range(60):
            x, y, z = marker.pos
            if other_writer:
                x += 0.5 * _FRAME_DT
            after = x + (1.0 if other_writer else 1.5) * _FRAME_DT
            marker.set_pos(after, y, z)
            if stick:
                app._input_manager.stick_moves = {1: ((x, y), (after, y))}
            _build(app)
            leads.append(_shift(marker)[0])
        return leads

    def test_a_stick_gets_its_prediction_sooner_than_any_other_input(self) -> None:
        stick, other = self._leads(stick=True), self._leads(stick=False)
        assert stick[15] > 0.9 * 0.45
        assert other[15] < 0.5 * 0.45
        assert stick[-1] == pytest.approx(0.45, abs=0.01)

    def test_a_marker_moved_by_more_than_the_stick_keeps_the_usual_prediction(self) -> None:
        assert self._leads(stick=True, other_writer=True) == pytest.approx(self._leads(stick=False))

    def test_the_card_names_a_profile_that_is_not_off(self) -> None:
        app, marker = self._app()
        app._config.marker_prediction_profiles = {1: "medium"}
        (card,) = _build(app).markers
        assert card.prediction_profile == "medium"
        app._config.marker_prediction_profiles = {}
        (card,) = _build(app).markers
        assert card.prediction_profile == ""

    def test_the_card_names_no_profile_while_the_feature_is_off(self) -> None:
        app, marker = self._app()
        app._config.marker_prediction_profiles = {1: "fast"}
        app._config.ui.shown_features = [k for k in app._config.ui.shown_features if k != "output_prediction"]
        (card,) = _build(app).markers
        assert card.prediction_profile == ""


class TestPredictedPositionGhost:
    """Predicted position: a ghost where the outputs send each controlled marker."""

    @staticmethod
    def _app(*, horizon_ms: int = 500, shown: bool = True, feature: bool = True) -> tuple[SimpleNamespace, Marker]:
        app, marker = TestOutputPrediction._app(horizon_ms=horizon_ms, feature=feature)
        app._config.marker.predicted_position_visible = shown
        return app, marker

    @staticmethod
    def _ghosts(state: OverlayState) -> list[MarkerOverlayData]:
        return [m for m in state.markers if m.is_ghost]

    def test_a_moving_marker_has_a_ghost_where_it_is_sent(self) -> None:
        app, marker = self._app()
        state = TestOutputPrediction._walk(app, marker, vx=1.5)
        (ghost,) = self._ghosts(state)
        (solid,) = [m for m in state.markers if not m.is_ghost]
        assert (ghost.x, ghost.y, ghost.z) == pytest.approx(marker.sent_pos)
        assert ghost.x - solid.x == pytest.approx(0.75, abs=1e-3)
        assert (solid.x, solid.y, solid.z) == pytest.approx(marker.pos)
        assert (ghost.marker_id, ghost.is_controlled, ghost.speed) == (1, False, None)

    def test_the_ghost_carries_a_zones_lift(self) -> None:
        app, marker = self._app()
        marker.set_lift(0.5)
        state = TestOutputPrediction._walk(app, marker, vx=1.5)
        (ghost,) = self._ghosts(state)
        assert (ghost.z, ghost.lift) == pytest.approx((marker.pos[2] + 0.5, 0.5))

    def test_no_ghost_while_the_setting_is_off(self) -> None:
        app, marker = self._app(shown=False)
        state = TestOutputPrediction._walk(app, marker, vx=1.5)
        assert _shift(marker)[0] > 0.5
        assert self._ghosts(state) == []

    def test_no_ghost_while_the_feature_is_off(self) -> None:
        app, marker = self._app(feature=False)
        assert self._ghosts(TestOutputPrediction._walk(app, marker, vx=1.5)) == []

    def test_a_marker_at_rest_has_no_ghost(self) -> None:
        app, marker = self._app()
        TestOutputPrediction._walk(app, marker, vx=1.5)
        for _ in range(90):
            state = _build(app)
        assert self._ghosts(state) == []

    def test_the_ghost_follows_the_return_after_a_stop(self) -> None:
        app, marker = self._app()
        TestOutputPrediction._walk(app, marker, vx=1.5)
        for _ in range(15):
            state = _build(app)
        (ghost,) = self._ghosts(state)
        assert ghost.x == pytest.approx(marker.sent_pos[0])
        assert ghost.x > marker.pos[0] + 0.3

    @pytest.mark.parametrize(("horizon_ms", "drawn"), [(20, False), (40, True)])
    def test_a_lead_under_a_centimetre_draws_no_ghost(self, horizon_ms: int, drawn: bool) -> None:
        app, marker = self._app(horizon_ms=horizon_ms)
        state = TestOutputPrediction._walk(app, marker, vx=0.45)
        lead = math.hypot(*_shift(marker))
        assert (lead >= 0.01) is drawn
        assert 0.005 < lead < 0.02
        assert len(self._ghosts(state)) == int(drawn)

    def _assist(self, *, shown: bool) -> tuple[SimpleNamespace, Marker]:
        app, marker = self._app(shown=shown)
        app._config.detection.enabled = True
        app._config.ui.shown_features = [*app._config.ui.shown_features, "detection"]
        app._config.detection.pin_mode = "assist"
        get_or_create_manual_marker(app, 1).set_pos(-4.0, 1.0, 1.0)
        return app, marker

    def test_in_ai_assisted_the_one_ghost_moves_to_where_it_is_sent(self) -> None:
        app, marker = self._assist(shown=True)
        state = TestOutputPrediction._walk(app, marker, vx=1.5)
        (ghost,) = self._ghosts(state)
        (solid,) = [m for m in state.markers if not m.is_ghost]
        assert (ghost.x, ghost.y) == pytest.approx(marker.sent_pos[:2])
        assert ghost.x - marker.pos[0] == pytest.approx(0.75, abs=1e-3)
        assert (solid.x, solid.y) == (-4.0, 1.0)

    def test_in_ai_assisted_the_viewer_stream_sends_the_anchor_as_the_operator_position(self) -> None:
        app, marker = self._assist(shown=False)
        marker.set_lift(0.5)
        TestOutputPrediction._walk(app, marker, vx=1.5)
        tracker = marker.to_viewer_tracker()
        assert (tracker.trgtpos.x, tracker.trgtpos.y, tracker.trgtpos.z) == (-4.0, 1.0, 1.5)
        assert (tracker.pos.x, tracker.pos.y, tracker.pos.z) == pytest.approx(marker.sent_pos)

    def test_without_ai_assisted_the_viewer_stream_sends_the_position_as_the_operator_position(self) -> None:
        app, marker = self._app(shown=False)
        TestOutputPrediction._walk(app, marker, vx=1.5)
        tracker = marker.to_viewer_tracker()
        assert (tracker.trgtpos.x, tracker.trgtpos.y, tracker.trgtpos.z) == marker.pos
        assert tracker.pos.x - tracker.trgtpos.x == pytest.approx(0.75, abs=1e-3)

    def test_in_ai_assisted_without_the_setting_the_ghost_stays_on_the_ai_output(self) -> None:
        app, marker = self._assist(shown=False)
        state = TestOutputPrediction._walk(app, marker, vx=1.5)
        (ghost,) = self._ghosts(state)
        assert _shift(marker)[0] > 0.5
        assert (ghost.x, ghost.y) == pytest.approx(marker.pos[:2])


def _sent_x(marker: Marker) -> float:
    return marker.sent_pos[0]


class TestOutputSmoothing:
    """Every output sends a point that eases after the marker; the station keeps the real position."""

    @staticmethod
    def _app(smoothing_ms: int = 500) -> tuple[SimpleNamespace, Marker]:
        return TestOutputPrediction._app(horizon_ms=0, smoothing_ms=smoothing_ms)

    def test_no_smoothing_sends_the_position_as_it_is(self) -> None:
        app, marker = self._app(0)
        TestOutputPrediction._walk(app, marker, vx=1.0)
        assert marker.sent_pos == marker.pos
        assert marker.speed == pytest.approx((1.0, 0.0, 0.0), abs=1e-3)

    def test_a_walk_is_sent_behind_by_twice_the_time_constant(self) -> None:
        app, marker = self._app(500)
        TestOutputPrediction._walk(app, marker, vx=1.0, frames=240)
        lag = marker.pos[0] - _sent_x(marker)
        # Less half a frame's step: the target holds still within each frame.
        assert lag == pytest.approx(2 * 0.5 / 3.89 - 0.5 * _FRAME_DT, abs=1e-3)
        assert marker.sent_pos[1:] == pytest.approx(marker.pos[1:])

    def test_the_station_draws_the_real_position(self) -> None:
        app, marker = self._app(500)
        state = TestOutputPrediction._walk(app, marker, vx=1.0)
        (drawn,) = state.markers
        assert (drawn.x, drawn.y, drawn.z) == pytest.approx(marker.pos)

    def test_the_sent_speed_never_steps_from_rest_or_at_a_stop(self) -> None:
        app, marker = self._app(500)
        for _ in range(30):
            _build(app)
        speeds = [marker.speed[0]]
        for frame in range(240):
            if frame < 120:
                x, y, z = marker.pos
                marker.set_pos(x + 1.0 * _FRAME_DT, y, z)
            _build(app)
            speeds.append(marker.speed[0])
        steps = [abs(b - a) for a, b in zip(speeds, speeds[1:], strict=False)]
        # A walk that starts or stops at once would step a whole 1 m/s.
        assert max(steps) < 0.1
        assert max(speeds) < 1.0 + 1e-3

    def test_a_stop_never_sends_the_point_past_the_marker(self) -> None:
        app, marker = self._app(500)
        TestOutputPrediction._walk(app, marker, vx=1.5)
        sent = []
        for _ in range(180):
            _build(app)
            sent.append(_sent_x(marker))
        assert sent == sorted(sent)
        assert max(sent) <= marker.pos[0]
        assert sent[-1] == pytest.approx(marker.pos[0], abs=1e-3)

    def test_the_setting_is_the_time_a_move_takes_to_come_within_a_tenth(self) -> None:
        app, marker = self._app(500)
        for _ in range(30):
            _build(app)
        marker.set_pos(1.0, 0.0, 1.0)
        frames = 0
        while _sent_x(marker) < 0.9:
            _build(app)
            frames += 1
        assert frames * _FRAME_DT == pytest.approx(0.5, abs=2 * _FRAME_DT)

    def test_z_is_smoothed_too(self) -> None:
        app, marker = self._app(500)
        for _ in range(30):
            _build(app)
        marker.set_pos(0.0, 0.0, 2.0)
        _build(app)
        assert 1.0 < marker.sent_pos[2] < 1.1

    def test_a_reset_is_sent_in_one_frame(self) -> None:
        app, marker = self._app(1000)
        TestOutputPrediction._walk(app, marker, vx=1.0)
        marker.set_pos(-6.0, 4.0, 1.0)
        _build(app)
        assert marker.sent_pos == pytest.approx(marker.pos)
        # The jump's speed is not carried on: the point stays where the marker landed.
        for _ in range(60):
            _build(app)
            assert math.dist(marker.sent_pos, marker.pos) < 1e-9

    def test_a_long_reset_lands_still(self) -> None:
        app, marker = self._app(1000)
        TestOutputPrediction._walk(app, marker, vx=1.0)
        marker.set_pos(-6.0, 4.0, 1.0)
        _build(app)
        assert marker.speed == (0.0, 0.0, 0.0)

    def test_a_fast_drag_slowing_down_never_steps_its_speed(self) -> None:
        app, marker = self._app(500)
        speeds = []
        for frame in range(90):
            x, y, z = marker.pos
            marker.set_pos(x + (15.0 if frame < 60 else 9.0) * _FRAME_DT, y, z)
            _build(app)
            speeds.append(math.hypot(*marker.speed))
        assert min(speeds[30:]) > 5.0
        assert max(abs(b - a) for a, b in zip(speeds, speeds[1:], strict=False)) < 1.5

    def test_a_reset_from_rest_is_sent_in_one_frame(self) -> None:
        app, marker = self._app(1000)
        for _ in range(30):
            _build(app)
        marker.set_pos(5.0, 0.0, 1.0)
        _build(app)
        assert marker.sent_pos == pytest.approx(marker.pos)

    def test_a_position_written_between_frames_is_sent_from_the_next_frame(self) -> None:
        app, marker = self._app(500)
        TestOutputPrediction._walk(app, marker, vx=1.0)
        before = marker.sent_pos
        x, y, z = marker.pos
        marker.set_pos(x + 1.0, y, z)
        assert marker.sent_pos == before

    def test_switching_it_off_fades_the_lag_out_instead_of_stepping(self) -> None:
        app, marker = self._app(500)
        TestOutputPrediction._walk(app, marker, vx=1.0)
        assert _sent_x(marker) < marker.pos[0] - 0.1
        app._config.marker.fast_smoothing_ms = 0
        previous = _sent_x(marker)
        _build(app)
        assert _sent_x(marker) - previous < 0.1
        for _ in range(120):
            _build(app)
        assert marker.sent_pos == marker.pos

    def test_switching_it_on_starts_from_where_the_marker_is(self) -> None:
        app, marker = self._app(0)
        TestOutputPrediction._walk(app, marker, vx=1.0)
        app._config.marker.fast_smoothing_ms = 500
        _build(app)
        assert marker.sent_pos == pytest.approx(marker.pos)

    def test_it_smooths_the_predicted_point(self) -> None:
        """With a prediction of about twice the time constant the lag is made up."""
        app, marker = TestOutputPrediction._app(horizon_ms=257, smoothing_ms=500)
        TestOutputPrediction._walk(app, marker, vx=1.0, frames=300)
        assert _sent_x(marker) == pytest.approx(marker.pos[0], abs=0.01)

    def test_a_stall_moves_the_point_as_far_as_its_time(self) -> None:
        stepped_app, stepped = self._app(500)
        stalled_app, stalled = self._app(500)
        for app in (stepped_app, stalled_app):
            for _ in range(30):
                _build(app)
        stepped.set_pos(0.5, 0.0, 1.0)
        stalled.set_pos(0.5, 0.0, 1.0)
        for _ in range(12):
            _build(stepped_app)
        _build(stalled_app, dt=12 * _FRAME_DT)
        assert _sent_x(stalled) == pytest.approx(_sent_x(stepped), rel=1e-9)


class TestSentPositionGhost:
    """The ghost marks the whole sent point: prediction and smoothing, Z included."""

    def test_a_smoothed_marker_has_a_ghost_where_it_is_sent(self) -> None:
        app, marker = TestOutputSmoothing._app(500)
        app._config.marker.predicted_position_visible = True
        state = TestOutputPrediction._walk(app, marker, vx=1.0)
        (ghost,) = [m for m in state.markers if m.is_ghost]
        assert (ghost.x, ghost.y, ghost.z) == pytest.approx(marker.sent_pos)

    def test_the_ghost_trails_a_raised_marker(self) -> None:
        app, marker = TestOutputSmoothing._app(500)
        app._config.marker.predicted_position_visible = True
        marker.set_lift(0.25)
        for _ in range(30):
            _build(app)
        marker.set_pos(0.0, 0.0, 2.0)
        state = _build(app)
        (ghost,) = [m for m in state.markers if m.is_ghost]
        assert (ghost.z, ghost.lift) == pytest.approx((marker.sent_pos[2], 0.25))
        assert ghost.z < marker.pos[2] + 0.25 - 0.5

    def test_a_received_marker_never_has_a_ghost(self) -> None:
        """Its position can move between the two reads; a ghost would flicker a packet ahead."""
        received = _FakeMarker(2, pos=(1.0, 2.0, 0.0))
        received.smoothed = (1.5, 2.0, 0.0)
        app = _build_app(viewer=[2], receiver_markers={2: received}, online={2: True})
        app._config.marker.predicted_position_visible = True
        assert [m for m in _build(app).markers if m.is_ghost] == []

    def test_no_ghost_while_the_setting_is_off(self) -> None:
        app, marker = TestOutputSmoothing._app(500)
        state = TestOutputPrediction._walk(app, marker, vx=1.0)
        assert [m for m in state.markers if m.is_ghost] == []


class TestAssistGhostOverlay:
    def _assist_app(self, anchor_pos: tuple[float, float, float]) -> SimpleNamespace:
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1, pos=(2.0, 3.0, 0.0))},
        )
        app._config.detection.enabled = True
        app._config.ui = UiConfig(shown_features=["detection"])
        app._config.detection.pin_mode = "assist"
        anchor = get_or_create_manual_marker(app, 1)
        anchor.set_pos(*anchor_pos)
        return app

    def test_solid_marker_at_anchor_ghost_at_broadcast_when_assist_active(self) -> None:
        app = self._assist_app((7.0, 8.0, 0.0))
        state = _build(app)

        normals = [m for m in state.markers if not m.is_ghost]
        ghosts = [m for m in state.markers if m.is_ghost]
        # The solid carded marker sits at the operator-steered anchor…
        assert len(normals) == 1
        assert normals[0].marker_id == 1
        assert normals[0].is_controlled
        assert (normals[0].x, normals[0].y) == (7.0, 8.0)
        # …plus one ghost entry at the registered (broadcast) AI-output position.
        assert len(ghosts) == 1
        assert ghosts[0].marker_id == 1
        assert not ghosts[0].is_controlled
        assert (ghosts[0].x, ghosts[0].y) == (2.0, 3.0)

    def test_no_ghost_entry_when_assist_inactive(self) -> None:
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1, pos=(2.0, 3.0, 0.0))},
        )  # default AppConfig detection is disabled → assist inactive
        state = _build(app)
        assert all(not m.is_ghost for m in state.markers)

    def test_ghost_at_broadcast_position_when_anchor_unseeded(self) -> None:
        # Assist resolves a pinned id but the anchor isn't seeded yet (the
        # overlay built before the first pin update). The AI-output ghost still
        # renders at the broadcast position; the solid marker coincides with it
        # until the operator moves the anchor.
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1, pos=(2.0, 3.0, 0.0))},
        )
        app._config.detection.enabled = True
        app._config.ui = UiConfig(shown_features=["detection"])
        app._config.detection.pin_mode = "assist"
        app._assist_manual.clear()  # assist active, but no anchor seeded yet
        state = _build(app)

        ghosts = [m for m in state.markers if m.is_ghost]
        normals = [m for m in state.markers if not m.is_ghost]
        assert len(ghosts) == 1
        assert (ghosts[0].x, ghosts[0].y) == (2.0, 3.0)
        # Solid marker falls back to the broadcast position, coinciding.
        assert len(normals) == 1
        assert (normals[0].x, normals[0].y) == (2.0, 3.0)

    def test_every_controlled_marker_gets_its_own_ghost_and_anchor(self) -> None:
        # Assist refines *every* controlled marker: each one yields a dim ghost
        # at its broadcast position and moves its solid card to its own anchor.
        app = _build_app(
            controlled=[1, 2],
            viewer=[1, 2],
            server_markers={
                1: _FakeMarker(1, pos=(2.0, 3.0, 0.0)),
                2: _FakeMarker(2, pos=(4.0, 5.0, 0.0)),
            },
        )
        app._config.detection.enabled = True
        app._config.ui = UiConfig(shown_features=["detection"])
        app._config.detection.pin_mode = "assist"
        get_or_create_manual_marker(app, 1).set_pos(10.0, 11.0, 0.0)
        get_or_create_manual_marker(app, 2).set_pos(20.0, 21.0, 0.0)

        state = _build(app)

        ghosts = {m.marker_id: m for m in state.markers if m.is_ghost}
        normals = {m.marker_id: m for m in state.markers if not m.is_ghost}
        # One ghost per controlled marker, each at its broadcast position…
        assert set(ghosts) == {1, 2}
        assert (ghosts[1].x, ghosts[1].y) == (2.0, 3.0)
        assert (ghosts[2].x, ghosts[2].y) == (4.0, 5.0)
        assert all(not g.is_controlled for g in ghosts.values())
        # …and each solid card sits at its own operator-steered anchor.
        assert set(normals) == {1, 2}
        assert (normals[1].x, normals[1].y) == (10.0, 11.0)
        assert (normals[2].x, normals[2].y) == (20.0, 21.0)


class TestAttachedDetectionBox:
    def _app(self, catalog: Any = None) -> SimpleNamespace:
        app = _build_app(
            controlled=[1, 2],
            viewer=[1, 2],
            server_markers={
                1: _FakeMarker(1, pos=(2.0, 3.0, 0.0)),
                2: _FakeMarker(2, pos=(4.0, 5.0, 0.0)),
            },
        )
        if catalog is not None:
            app._marker_catalog = catalog
        return app

    def test_attached_track_maps_to_marker_colour(self) -> None:
        # The pin state for marker 1 says track 4 is attached → the dict maps
        # track 4 to marker 1's catalog colour.
        app = self._app(_FakeCatalog({1: ("Spot 1", "#0652dd")}))
        app._detection_pin_states[1] = SimpleNamespace(attached_track_id=4, attached_marker_id=1)
        detector = SimpleNamespace(detections=[])
        state = _build(app, person_detector=detector)
        assert state.detection_attached_colors == {4: "#0652dd"}

    def test_two_attached_tracks_map_to_two_marker_colours(self) -> None:
        # Assist drives every controlled marker, so several boxes can be
        # attached at once – each painted in its own marker's colour.
        app = self._app(_FakeCatalog({1: ("Spot 1", "#0652dd"), 2: ("Spot 2", "#ff0000")}))
        app._detection_pin_states[1] = SimpleNamespace(attached_track_id=4, attached_marker_id=1)
        app._detection_pin_states[2] = SimpleNamespace(attached_track_id=7, attached_marker_id=2)
        detector = SimpleNamespace(detections=[])
        state = _build(app, person_detector=detector)
        assert state.detection_attached_colors == {4: "#0652dd", 7: "#ff0000"}

    def test_no_attachment_leaves_empty_map(self) -> None:
        app = self._app()  # no pin states recorded
        detector = SimpleNamespace(detections=[])
        state = _build(app, person_detector=detector)
        assert state.detection_attached_colors == {}

    def test_pin_state_without_attachment_is_skipped(self) -> None:
        app = self._app()
        # A pin state with no live attachment (gliding home / replace miss)
        # contributes no entry.
        app._detection_pin_states[1] = SimpleNamespace(attached_track_id=None, attached_marker_id=None)
        detector = SimpleNamespace(detections=[])
        state = _build(app, person_detector=detector)
        assert state.detection_attached_colors == {}


class TestMissingControllerSurfaces:
    """A missing controller shows on its card and in the status badge; Identify lights one card."""

    @staticmethod
    def _slot(**overrides: Any) -> dict[str, Any]:
        info: dict[str, Any] = {
            "controller_index": 0,
            "name": "GameSir-G7 SE",
            "state": "connected",
            "connected": True,
            "marker_id": 5,
            "effective_speed": 1.0,
            "backend": "joystick",
        }
        info.update(overrides)
        return info

    def test_a_missing_controller_gets_a_status_row(self) -> None:
        app = _build_app(
            controlled=[5],
            server_markers={5: _FakeMarker(5)},
            input_manager=_FakeInputManager(controller_info=[self._slot(state="missing", connected=False)]),
        )
        state = _build(app)
        assert ("controller_missing_0", "C1 missing · marker 5 · GameSir-G7 SE", "error") in state.status_flags

    def test_a_network_outage_row_comes_before_missing_controllers(self) -> None:
        """Rows past the badge's visible few collapse into "+N more"; lost stage
        data must not be the one hidden there."""
        app = _build_app(
            controlled=[5],
            server_markers={5: _FakeMarker(5)},
            input_manager=_FakeInputManager(controller_info=[self._slot(state="missing", connected=False)]),
        )
        state = _build(app, network_alerts=["PSN: eth0.10 is down", "OTP output: eth0.20 is down"])
        assert [key for key, _message, _level in state.status_flags] == [
            "network_down_0",
            "network_down_1",
            "controller_missing_0",
        ]

    def test_a_missing_row_leaves_out_what_it_does_not_know(self) -> None:
        missing = self._slot(controller_index=2, state="missing", connected=False, marker_id=None, name="")
        app = _build_app(input_manager=_FakeInputManager(controller_info=[missing]))
        state = _build(app)
        assert ("controller_missing_2", "C3 missing", "error") in state.status_flags

    @pytest.mark.parametrize("slot_state", ["connected", "reserved"])
    def test_only_a_missing_controller_raises_a_row(self, slot_state: str) -> None:
        slot = self._slot(state=slot_state, connected=slot_state == "connected")
        app = _build_app(controlled=[5], input_manager=_FakeInputManager(controller_info=[slot]))
        state = _build(app)
        assert not any(key.startswith("controller_missing") for key, _msg, _sev in state.status_flags)

    def test_identify_lights_only_the_chosen_card(self) -> None:
        app = _build_app(
            controlled=[1, 2],
            viewer=[1, 2],
            server_markers={1: _FakeMarker(1), 2: _FakeMarker(2)},
            input_manager=_FakeInputManager(flash_marker=2),
        )
        state = _build(app)
        assert {m.marker_id: m.identify_flash for m in state.markers} == {1: False, 2: True}

    def test_no_identify_lights_no_card(self) -> None:
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1)},
            input_manager=_FakeInputManager(),
        )
        state = _build(app)
        assert state.markers[0].identify_flash is False


class TestControlConflictSurfaces:
    """Markers another station controls too: one red status row for all of them, and each card red."""

    @staticmethod
    def _app(controlled: list[int], names: dict[int, str] | None = None) -> SimpleNamespace:
        app = _build_app(
            controlled=controlled,
            viewer=controlled,
            server_markers={mid: _FakeMarker(mid) for mid in controlled},
            input_manager=_FakeInputManager(),
        )
        if names is not None:
            entries = {mid: SimpleNamespace(name=name, color="#ff0000") for mid, name in names.items()}
            app._marker_catalog = SimpleNamespace(get=entries.get)
        return app

    @staticmethod
    def _conflicts(*marker_ids: int, this_station: bool = True) -> tuple[ControlConflict, ...]:
        return tuple(
            ControlConflict(marker_id=mid, stations=("Stage Left",), this_station=this_station) for mid in marker_ids
        )

    @staticmethod
    def _conflict_rows(state: OverlayState) -> list[tuple[str, str, str]]:
        return [row for row in state.status_flags if row[0].startswith("control_conflict")]

    def test_one_marker_reads_its_id_and_catalog_name(self) -> None:
        state = _build(self._app([3], {3: "Lead"}), control_conflicts=self._conflicts(3))
        assert self._conflict_rows(state) == [("control_conflict", "Control conflict: Marker 3 (Lead)", "error")]
        cr = FakeCairo()
        draw_status_badge(FakeRenderer(state=state), cr, state, 1920, 1080)
        assert "Control conflict: Marker 3 (Lead)" in " ".join(cr.show_text_strings())

    @pytest.mark.parametrize(
        "names",
        [
            pytest.param(None, id="no-catalog"),
            pytest.param({}, id="no-entry"),
            pytest.param({3: ""}, id="empty-name"),
            pytest.param({3: "   "}, id="blank-name"),
        ],
    )
    def test_one_marker_without_a_catalog_name_reads_its_id(self, names: dict[int, str] | None) -> None:
        state = _build(self._app([3], names), control_conflicts=self._conflicts(3))
        assert self._conflict_rows(state) == [("control_conflict", "Control conflict: Marker 3", "error")]

    @pytest.mark.parametrize(
        ("marker_ids", "row"),
        [
            pytest.param((5, 3, 4), "Control conflict: Markers 3, 4, 5", id="adjacent"),
            # A set of these iterates 9, 3, 12, so only a sort puts them in order.
            pytest.param((12, 3, 9), "Control conflict: Markers 3, 9, 12", id="set-order-differs"),
        ],
    )
    def test_several_markers_share_one_row_in_ascending_order(self, marker_ids: tuple[int, ...], row: str) -> None:
        names = {mid: f"Lead {mid}" for mid in marker_ids}
        state = _build(self._app(sorted(marker_ids), names), control_conflicts=self._conflicts(*marker_ids))
        assert self._conflict_rows(state) == [("control_conflict", row, "error")]

    @pytest.mark.parametrize(
        ("marker_ids", "row"),
        [
            pytest.param([1, 2, 3, 4, 5, 6], "Control conflict: Markers 1, 2, 3, 4, 5, 6", id="fits-exactly"),
            pytest.param([1, 2, 3, 4, 5, 6, 7], "Control conflict: Markers 1, 2, 3, 4, 5, …", id="one-too-many"),
            pytest.param(list(range(10, 21)), "Control conflict: Markers 10, 11, 12, …", id="two-digit-ids"),
            pytest.param([1, 2, 3, 4, 5, 60000], "Control conflict: Markers 1, 2, 3, 4, 5, …", id="long-last-id"),
            pytest.param([10000, 20000, 30000], "Control conflict: Markers 10000, 20000, …", id="five-digit-ids"),
        ],
    )
    def test_a_long_list_is_cut_to_the_badge_width(self, marker_ids: list[int], row: str) -> None:
        state = _build(self._app(marker_ids), control_conflicts=self._conflicts(*marker_ids))
        assert self._conflict_rows(state) == [("control_conflict", row, "error")]

    def test_a_conflict_between_two_other_stations_raises_no_row_here(self) -> None:
        state = _build(self._app([3], {3: "Lead"}), control_conflicts=self._conflicts(3, this_station=False))
        assert state.status_flags == []
        assert state.markers[0].control_conflict is False

    def test_only_this_stations_conflicts_are_listed(self) -> None:
        conflicts = (*self._conflicts(3), *self._conflicts(4, this_station=False))
        state = _build(self._app([3, 4], {3: "Lead"}), control_conflicts=conflicts)
        assert self._conflict_rows(state) == [("control_conflict", "Control conflict: Marker 3 (Lead)", "error")]

    def test_the_card_of_every_conflicting_marker_turns_red(self) -> None:
        state = _build(self._app([3, 4, 5]), control_conflicts=self._conflicts(3, 4))
        fills: dict[int, bool] = {}
        for marker in state.markers:
            cr = FakeCairo()
            draw_marker_card(FakeRenderer(state=state), cr, x=0, y=0, w=180, h=64, t=marker, selected=False)
            fills[marker.marker_id] = ("rgba", *COLOR_WARNING_FILL) in cr.calls
            assert (("rgb", *COLOR_BG_BASE) in cr.calls) is not fills[marker.marker_id]
        assert fills == {3: True, 4: True, 5: False}

    def test_the_conflict_row_comes_after_network_outages_and_before_missing_controllers(self) -> None:
        missing = {
            "controller_index": 0,
            "name": "",
            "state": "missing",
            "connected": False,
            "marker_id": 3,
            "effective_speed": 1.0,
            "backend": "joystick",
        }
        app = self._app([3, 4])
        app._input_manager = _FakeInputManager(controller_info=[missing])
        app._runtime_services = SimpleNamespace(_status_flags={"midi_unavailable": ("info", "MIDI off")})
        state = _build(app, network_alerts=["PSN: eth0 is down"], control_conflicts=self._conflicts(3, 4))
        assert [key for key, _message, _level in state.status_flags] == [
            "network_down_0",
            "control_conflict",
            "controller_missing_0",
            "midi_unavailable",
        ]


class TestUnsupportedPlatform:
    """The warning's two Operator Screen surfaces: the corner row and the Settings menu's box."""

    _ROW = "Unsupported platform: macOS. Errors are expected. Never use this setup in a show!"

    @pytest.fixture(autouse=True)
    def _on_macos(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(platform_support, "current", lambda: platform_support.PlatformSupport(False, "macOS"))

    @staticmethod
    def _menu(app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> OverlayState:
        from openfollow.runtime import app_modes

        monkeypatch.setattr(app_modes, "build_settings_menu_items", lambda a: (["X"], [True], [""], [False]))
        return _build(app)

    def test_the_row_is_the_last_error_and_comes_before_a_caution(self) -> None:
        app = _build_app()
        app._runtime_services = SimpleNamespace(_status_flags={"midi_unavailable": ("caution", "MIDI off")})
        state = _build(app, network_alerts=["PSN: eth0 is down"])
        assert state.status_flags == [
            ("network_down_0", "PSN: eth0 is down", "error"),
            ("platform", self._ROW, "error"),
            ("midi_unavailable", "MIDI off", "caution"),
        ]

    def test_developer_mode_hides_the_row(self) -> None:
        app = _build_app()
        app._config.ui.developer_mode = True
        assert _build(app).status_flags == []

    def test_a_supported_platform_adds_no_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(platform_support, "current", lambda: platform_support.PlatformSupport(True, "Debian 13"))
        assert _build(_build_app()).status_flags == []

    def test_the_settings_menu_carries_the_title(self, monkeypatch: pytest.MonkeyPatch) -> None:
        state = self._menu(_build_app(settings_menu_active=True), monkeypatch)
        assert state.settings_platform_warning == "Unsupported platform: macOS"

    def test_developer_mode_hides_the_settings_box(self, monkeypatch: pytest.MonkeyPatch) -> None:
        app = _build_app(settings_menu_active=True)
        app._config.ui.developer_mode = True
        assert self._menu(app, monkeypatch).settings_platform_warning == ""

    def test_a_closed_menu_carries_no_title(self) -> None:
        assert _build(_build_app()).settings_platform_warning == ""


@pytest.mark.parametrize(("reason", "level"), [("software", "caution"), ("no-device", "error")])
def test_a_kiosk_fallback_is_a_corner_row(monkeypatch: pytest.MonkeyPatch, reason: str, level: str) -> None:
    from openfollow import kiosk_display

    fallback = kiosk_display.detect({kiosk_display.KIOSK_DISPLAY_ENV: reason})
    assert fallback is not None
    monkeypatch.setattr(kiosk_display, "current", lambda: fallback)
    assert _build(_build_app()).status_flags == [("kiosk_display", fallback.title, level)]


class TestTheLastPicture:
    """While the display holds a lost source's last picture the HUD says so, and says when video is back."""

    @staticmethod
    def _held_app(*, held: bool = True) -> SimpleNamespace:
        app = _build_app()
        app._video_receiver.showing_last_frame = held
        return app

    def test_the_card_names_the_bound_settings_key_and_button(self) -> None:
        app = self._held_app()
        app._config.controller.key_settings = "m"
        app._config.controller.btn_settings = "BACK"
        app._config.controller.button_name_style = "playstation"
        state = _build(app)
        assert state.video_still is True
        assert state.video_still_keys == ("M", "Create")

    def test_under_the_surface_lock_no_key_is_offered(self) -> None:
        app = self._held_app()
        app._surface_lock = SimpleNamespace(locked=True, watch=SimpleNamespace(progress=0.0))
        state = _build(app)
        assert state.video_still is True
        assert state.video_still_keys == ()

    @pytest.mark.parametrize("waiting", [True, False])
    def test_a_picture_held_for_a_new_source_says_so(self, waiting: bool) -> None:
        app = self._held_app()
        app._video_receiver.awaiting_new_source = waiting
        assert _build(app).video_still_waiting is waiting

    def test_while_video_arrives_there_is_no_card(self) -> None:
        state = _build(self._held_app(held=False))
        assert (state.video_still, state.video_still_keys) == (False, ())

    def test_the_still_picture_shows_no_detection_boxes(self) -> None:
        state = _build(self._held_app(), person_detector=SimpleNamespace(detections=[object()]))
        assert state.detections == []

    def test_video_recovered_is_a_success_row_from_the_frame_that_ends_the_still_picture(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from openfollow.runtime import services_marker_visuals as visuals
        from openfollow.runtime.still_image import RecoveryNotice

        now = [100.0]
        monkeypatch.setattr(visuals.time, "monotonic", lambda: now[0])
        app = self._held_app()
        app._runtime_services = SimpleNamespace(_status_flags={}, video_recovery=RecoveryNotice())
        assert ("video_recovered", "Video recovered", "success") not in _build(app).status_flags
        app._video_receiver.showing_last_frame = False
        assert ("video_recovered", "Video recovered", "success") not in _build(app).status_flags
        app._video_receiver.connected = True
        assert ("video_recovered", "Video recovered", "success") in _build(app).status_flags
        now[0] = 110.0
        assert ("video_recovered", "Video recovered", "success") not in _build(app).status_flags

    def test_a_source_cleared_over_the_still_picture_owes_the_next_source_no_recovered_row(self) -> None:
        from openfollow.runtime.still_image import RecoveryNotice

        app = self._held_app()
        app._runtime_services = SimpleNamespace(_status_flags={}, video_recovery=RecoveryNotice())
        _build(app)
        receiver = app._video_receiver
        receiver.showing_last_frame = False
        cleared = SimpleNamespace(
            is_connected=False,
            reconnect_attempt=0,
            error_message="",
            failure=VideoFailure.NOT_CONFIGURED,
            source_name="",
        )
        receiver.status_marker = SimpleNamespace(snapshot=lambda: cleared)
        _build(app)
        receiver.status_marker = SimpleNamespace(
            snapshot=lambda: SimpleNamespace(
                is_connected=True, reconnect_attempt=0, error_message="", failure=VideoFailure.NONE, source_name=""
            )
        )
        receiver.connected = True
        assert ("video_recovered", "Video recovered", "success") not in _build(app).status_flags


def _with_prediction(app: SimpleNamespace, on: bool) -> None:
    others = [k for k in app._config.ui.shown_features if k != "output_prediction"]
    app._config.ui.shown_features = [*others, "output_prediction"] if on else others


class TestControlValuesSent:
    """What the catalog beacon says about each controlled marker: what its own card shows."""

    def test_each_controlled_marker_sends_its_move_speed_range_and_profile(self) -> None:
        app = _build_app(controlled=[1, 2], viewer=[1])
        app._config.marker.min_speed, app._config.marker.max_speed = 0.2, 4.0
        app._config.marker_move_speeds = {1: 1.3}
        app._config.marker_prediction_profiles = {1: "fast"}
        _with_prediction(app, True)
        default = app._config.marker.move_speed
        assert control_values(app) == {
            1: ControlValues(speed=1.3, min_speed=0.2, max_speed=4.0, profile="fast"),
            2: ControlValues(speed=default, min_speed=0.2, max_speed=4.0, profile="off"),
        }

    def test_a_pad_driven_marker_sends_the_pads_speed_as_its_card_shows_it(self) -> None:
        app = _build_app(
            controlled=[1],
            viewer=[1],
            server_markers={1: _FakeMarker(1)},
            input_manager=_FakeInputManager(marker_speeds={1: 2.5}),
        )
        app._config.marker_move_speeds = {1: 1.3}
        (card,) = _build(app).markers
        assert control_values(app)[1].speed == card.speed == 2.5

    def test_a_profile_counts_as_off_while_output_prediction_is_off(self) -> None:
        app = _build_app(controlled=[1])
        app._config.marker_prediction_profiles = {1: "fast"}
        _with_prediction(app, False)
        assert control_values(app)[1].profile == "off"

    def test_a_station_controlling_nothing_sends_nothing(self) -> None:
        assert control_values(_build_app(viewer=[3])) == {}


class TestRemoteMarkerCard:
    """The card of a marker another station controls, from the values its beacon carries."""

    @staticmethod
    def _app() -> SimpleNamespace:
        received = _FakeMarker(5, speed=(0.3, 0.4, 0.0))
        return _build_app(viewer=[5], receiver_markers={5: received}, online={5: True})

    @pytest.mark.parametrize(("profile", "shown"), [("fast", "fast"), ("slow", "slow"), ("off", "")])
    def test_the_card_shows_the_controlling_stations_values(self, profile: str, shown: str) -> None:
        values = {5: ControlValues(speed=2.0, min_speed=0.2, max_speed=4.0, profile=profile)}
        (card,) = _build(self._app(), remote_values=values).markers
        assert (card.is_controlled, card.speed, card.prediction_profile, card.speed_range) == (
            False,
            2.0,
            shown,
            (0.2, 4.0),
        )

    def test_the_profile_shows_whatever_this_stations_own_feature_is(self) -> None:
        app = self._app()
        _with_prediction(app, False)
        values = {5: ControlValues(speed=2.0, min_speed=0.2, max_speed=4.0, profile="medium")}
        (card,) = _build(app, remote_values=values).markers
        assert card.prediction_profile == "medium"

    @pytest.mark.parametrize("remote_values", [None, {}, {6: ControlValues(2.0, 0.2, 4.0, "fast")}])
    def test_without_values_the_card_shows_the_received_psn_speed(self, remote_values: object) -> None:
        (card,) = _build(self._app(), remote_values=remote_values).markers  # type: ignore[arg-type]
        assert (card.speed, card.prediction_profile, card.speed_range) == (pytest.approx(0.5), "", None)

    def test_a_marker_this_station_controls_ignores_received_values(self) -> None:
        app = _build_app(controlled=[5], viewer=[5], server_markers={5: _FakeMarker(5)})
        app._config.marker_move_speeds = {5: 1.1}
        values = {5: ControlValues(speed=2.0, min_speed=0.2, max_speed=4.0, profile="fast")}
        (card,) = _build(app, remote_values=values).markers
        assert (card.is_controlled, card.speed, card.prediction_profile, card.speed_range) == (True, 1.1, "", None)


_PEER = "192.0.2.21"
_OTHER_PEER = "192.0.2.22"
_RECEIVED = (3.0, 3.0, 0.0)
_OPERATOR = (1.5, 1.0, 0.4)
_OUTPUT = (2.0, 1.0, 0.4)


class TestViewerStreamCards:
    """A viewed marker one other station controls, drawn as this station's Remote Markers settings choose."""

    @staticmethod
    def _app(
        *, view_input: bool = True, view_output: bool = True, sent_shown: bool = False
    ) -> tuple[SimpleNamespace, PsnViewerReceiver, list[float]]:
        now = [100.0]
        stream = PsnViewerReceiver(clock=lambda: now[0])
        app = _build_app(viewer=[2], receiver_markers={2: _FakeMarker(2, pos=_RECEIVED)}, online={2: True})
        app._psn_receiver.viewer_positions = stream.positions
        app._config.marker.remote_input_visible = view_input
        app._config.marker.remote_output_visible = view_output
        app._config.marker.predicted_position_visible = sent_shown
        return app, stream, now

    @staticmethod
    def _send(
        stream: PsnViewerReceiver,
        sender: str,
        *,
        output: tuple[float, float, float] = _OUTPUT,
        operator: tuple[float, float, float] = _OPERATOR,
    ) -> None:
        zero = pypsn.PsnVector3(0.0, 0.0, 0.0)
        tracker = pypsn.PsnTracker(
            tracker_id=2,
            pos=pypsn.PsnVector3(*output),
            speed=zero,
            ori=zero,
            accel=zero,
            trgtpos=pypsn.PsnVector3(*operator),
            status=1.0,
        )
        stream._on_packet(pypsn.PsnDataPacket(info=None, trackers=[tracker]), sender)

    @staticmethod
    def _controllers(*addresses: str) -> dict[int, str]:
        peers = [
            PeerSelection(station_id=f"s{index}", station_name=f"S{index}", controlled_ids=[2], address=address)
            for index, address in enumerate(addresses)
        ]
        return single_remote_controllers([], peers)

    @staticmethod
    def _drawn(state: OverlayState) -> tuple[MarkerOverlayData, list[MarkerOverlayData]]:
        (card,) = [m for m in state.markers if not m.is_ghost]
        return card, [m for m in state.markers if m.is_ghost]

    def test_the_card_sits_at_the_operator_position_and_the_ghost_at_the_output(self) -> None:
        app, stream, _ = self._app()
        self._send(stream, _PEER)
        card, ghosts = self._drawn(_build(app, remote_controllers=self._controllers(_PEER)))
        assert (card.x, card.y, card.z, card.lift) == (*_OPERATOR, 0.0)
        assert (card.is_controlled, card.online) == (False, True)
        (ghost,) = ghosts
        assert (ghost.x, ghost.y, ghost.z, ghost.lift) == (*_OUTPUT, 0.0)
        assert (ghost.marker_id, ghost.is_controlled, ghost.speed) == (2, False, None)

    @pytest.mark.parametrize("sent_shown", [True, False])
    def test_viewed_as_input_only_the_card_sits_at_the_operator_position(self, sent_shown: bool) -> None:
        app, stream, _ = self._app(view_output=False, sent_shown=sent_shown)
        self._send(stream, _PEER)
        card, ghosts = self._drawn(_build(app, remote_controllers=self._controllers(_PEER)))
        assert ((card.x, card.y, card.z), ghosts) == (_OPERATOR, [])

    def test_viewed_as_output_only_the_card_sits_at_the_output(self) -> None:
        app, stream, _ = self._app(view_input=False, sent_shown=True)
        self._send(stream, _PEER)
        self._assert_todays_card(_build(app, remote_controllers=self._controllers(_PEER)))

    def test_the_sent_position_setting_does_not_hide_the_remote_output(self) -> None:
        app, stream, _ = self._app(sent_shown=False)
        self._send(stream, _PEER)
        _, ghosts = self._drawn(_build(app, remote_controllers=self._controllers(_PEER)))
        assert [(g.x, g.y, g.z) for g in ghosts] == [_OUTPUT]

    @pytest.mark.parametrize("streamed", [True, False])
    def test_viewed_neither_way_a_remote_marker_is_not_drawn(self, streamed: bool) -> None:
        app, stream, _ = self._app(view_input=False, view_output=False)
        if streamed:
            self._send(stream, _PEER)
        state = _build(app, remote_controllers=self._controllers(_PEER))
        assert state.markers == []

    def test_viewed_neither_way_this_stations_own_marker_is_still_drawn(self) -> None:
        own = Marker(2, "Two")
        own.set_pos(*_RECEIVED)
        app, _, _ = self._app(view_input=False, view_output=False)
        app._controlled_ids = [2]
        app._server = _FakePsnServer({2: own})  # type: ignore[dict-item]
        card, _ = self._drawn(_build(app))
        assert (card.x, card.y, card.z, card.is_controlled) == (*_RECEIVED, True)

    @pytest.mark.parametrize(("offset", "drawn"), [(0.009, False), (0.011, True)])
    def test_a_ghost_under_a_centimetre_away_is_not_drawn(self, offset: float, drawn: bool) -> None:
        app, stream, _ = self._app()
        self._send(stream, _PEER, output=(_OPERATOR[0] + offset, _OPERATOR[1], _OPERATOR[2]))
        _, ghosts = self._drawn(_build(app, remote_controllers=self._controllers(_PEER)))
        assert len(ghosts) == int(drawn)

    def _assert_todays_card(self, state: OverlayState) -> None:
        card, ghosts = self._drawn(state)
        assert ((card.x, card.y, card.z), ghosts) == (_RECEIVED, [])

    def test_no_entry_for_a_second_falls_back_to_the_output(self) -> None:
        app, stream, now = self._app()
        self._send(stream, _PEER)
        now[0] += MARKER_STALE_AFTER_S
        self._assert_todays_card(_build(app, remote_controllers=self._controllers(_PEER)))

    def test_a_marker_two_stations_control_falls_back_to_the_output(self) -> None:
        app, stream, _ = self._app()
        self._send(stream, _PEER)
        self._send(stream, _OTHER_PEER)
        self._assert_todays_card(_build(app, remote_controllers=self._controllers(_PEER, _OTHER_PEER)))

    def test_a_sender_without_the_stream_falls_back_to_the_output(self) -> None:
        app, _, _ = self._app()
        self._assert_todays_card(_build(app, remote_controllers=self._controllers(_PEER)))

    def test_an_entry_from_another_address_than_the_controllers_falls_back_to_the_output(self) -> None:
        app, stream, _ = self._app()
        self._send(stream, _OTHER_PEER)
        self._assert_todays_card(_build(app, remote_controllers=self._controllers(_PEER)))

    def test_a_marker_no_peer_announces_falls_back_to_the_output(self) -> None:
        app, stream, _ = self._app()
        self._send(stream, _PEER)
        self._assert_todays_card(_build(app))

    def test_a_streamed_card_still_shows_the_controlling_stations_values(self) -> None:
        app, stream, _ = self._app()
        self._send(stream, _PEER)
        values = {2: ControlValues(speed=2.0, min_speed=0.2, max_speed=4.0, profile="fast")}
        card, _ = self._drawn(_build(app, remote_controllers=self._controllers(_PEER), remote_values=values))
        assert ((card.x, card.y, card.z), card.speed, card.prediction_profile, card.speed_range) == (
            _OPERATOR,
            2.0,
            "fast",
            (0.2, 4.0),
        )

    def test_a_marker_this_station_controls_is_never_drawn_from_the_stream(self) -> None:
        own = Marker(2, "Two")
        own.set_pos(*_RECEIVED)
        app, stream, _ = self._app()
        app._controlled_ids = [2]
        app._server = _FakePsnServer({2: own})  # type: ignore[dict-item]
        self._send(stream, _PEER)
        card, _ = self._drawn(_build(app, remote_controllers={2: _PEER}))
        assert (card.x, card.y, card.z, card.is_controlled) == (*_RECEIVED, True)
