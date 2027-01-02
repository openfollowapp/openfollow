# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Unit tests for web route helpers: config section apply/serialise, web-PIN
and update-URL validators, peer SSRF / port guards, zone + wizard parsers, and
the detection-extras probes."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from types import SimpleNamespace

import pytest

import openfollow.video.inputs as inputs_module
from openfollow.configuration import (
    AppConfig,
    CameraConfig,
    OscDestinationConfig,
    OscDestinationsConfig,
    SlotMarkerConfig,
    SlotPinConfig,
)
from openfollow.input.control_frame import ControlFrame
from openfollow.lens_model import lens_warp_is_valid
from openfollow.net_utils import is_private_peer_ip
from openfollow.web.embedded_browser import APPLICATION_NAME
from openfollow.web.routes import (
    _as_int_list,
    _as_ip_list,
    _config_dict_redacted,
    _is_valid_service_name,
    _is_valid_web_pin,
    apply_section_data,
    get_section_data,
    osc_destinations_client_list,
    osc_destinations_script_json,
    strip_device_local_fields,
)

pytestmark = pytest.mark.unit


def test_is_valid_web_pin_accepts_empty_and_ascii_digits() -> None:
    assert _is_valid_web_pin("") is True  # empty disables auth
    assert _is_valid_web_pin("1234") is True
    assert _is_valid_web_pin("9" * 32) is True


def test_is_valid_web_pin_rejects_nondigit_overlong_nonascii() -> None:
    assert _is_valid_web_pin("abcd") is False
    assert _is_valid_web_pin("12 34") is False
    assert _is_valid_web_pin("9" * 33) is False
    assert _is_valid_web_pin("١٢٣٤") is False  # Arabic-Indic digits (not ASCII)


def test_config_dict_redacted_drops_device_local_fields() -> None:
    cfg = AppConfig(web_pin="1234", web_port=8080, station_fqdn="of-1.stage.example.com")
    cfg.detection.storage_path = "/mnt/nvme/openfollow/yolo"
    cfg.testpattern_selected_media = "0123456789abcdef"
    cfg.otp_output.source_iface = "eth1"
    d = _config_dict_redacted(cfg)
    assert "web_pin" not in d  # login credential never exported
    # a NIC name on this box; on a peer it would repin OTP to its own "eth1".
    assert "source_iface" not in d["otp_output"]
    # storage_path is an absolute path on the exporting host – stripped so it
    # can't land on (and break) another machine.
    assert "storage_path" not in d["detection"]
    # the selected media id references device-local gallery files that never
    # travel, so a foreign id would just dangle on another host.
    assert "testpattern_selected_media" not in d
    # the OSC multicast pin names a NIC on this box; carried to a station with
    # no such adapter it reads as a down pin and drops that station's
    # subscription until somebody finds the setting.
    assert "listen_iface" not in d["osc"]
    # names this box: two stations must never claim one name through a copied config.
    assert "station_fqdn" not in d
    assert d["web_port"] == 8080  # non-secret fields preserved


def test_config_dict_redacted_drops_slot_pins_and_markers() -> None:
    """A pin names a USB socket on this box and a pick one of its slots; a peer has neither."""
    cfg = AppConfig()
    cfg.controller.slot_pins = [SlotPinConfig(slot=2, key="usb:platform/xhci-hcd.1:1.4", label="Pad")]
    cfg.controller.slot_markers = [SlotMarkerConfig(slot=1, marker=4)]
    d = _config_dict_redacted(cfg)
    assert "slot_pins" not in d["controller"]
    assert "slot_markers" not in d["controller"]
    assert d["controller"]["deadzone"] == cfg.controller.deadzone


def test_the_touch_remote_switch_never_leaves_the_station_but_its_tuning_does() -> None:
    cfg = AppConfig()
    cfg.touch_remote.enabled = True
    cfg.touch_remote.stick_curve = 1.5
    exported = _config_dict_redacted(cfg)["touch_remote"]
    assert "enabled" not in exported
    assert exported["stick_curve"] == 1.5
    assert strip_device_local_fields("touch_remote", {"enabled": True, "z_step_m": 0.1}) == {"z_step_m": 0.1}


def test_the_operator_screen_override_never_leaves_the_station() -> None:
    cfg = AppConfig()
    cfg.display.operator_screen = "cairo"

    assert "operator_screen" not in _config_dict_redacted(cfg)["display"]


def test_config_dict_redacted_keeps_stream_credentials() -> None:
    """A deliberate split from ``web_pin``.

    A station PIN is that station's own login and must never travel. A camera
    password is the opposite: every station pointed at the same camera needs
    the same one, so stripping it would break the fleet-provisioning workflow
    export and peer broadcast exist for. It stays redacted in the diagnostics
    bundle, which is the artefact we ask operators to post publicly.
    """
    cfg = AppConfig(
        web_pin="1234",
        rtsp_user="operator",
        rtsp_password="hunter2",
        srt_passphrase="0123456789abcdef",
    )
    d = _config_dict_redacted(cfg)
    assert "web_pin" not in d
    assert d["rtsp_user"] == "operator"
    assert d["rtsp_password"] == "hunter2"
    assert d["srt_passphrase"] == "0123456789abcdef"


def test_broadcast_keeps_stream_credentials_on_the_video_source_section() -> None:
    scrubbed = strip_device_local_fields(
        "video_source",
        {
            "rtsp_password": "hunter2",
            "srt_passphrase": "key",
            "testpattern_selected_media": "0123456789abcdef",
        },
    )
    assert scrubbed["rtsp_password"] == "hunter2"
    assert scrubbed["srt_passphrase"] == "key"
    assert "testpattern_selected_media" not in scrubbed


def test_strip_device_local_fields_drops_detection_storage_path() -> None:
    scrubbed = strip_device_local_fields(
        "detection",
        {"storage_path": "/Users/dev/checkout/.openfollow-storage", "model": "yolov8n.onnx"},
    )
    assert "storage_path" not in scrubbed
    assert scrubbed["model"] == "yolov8n.onnx"  # non-local fields kept


@pytest.mark.parametrize("section", ["controller", "gamepad", "keyboard", "mouse"])
def test_strip_device_local_fields_drops_slot_pins(section: str) -> None:
    pin = {"slot": 2, "key": "usb:platform/xhci-hcd.1:1.4", "kind": "gamepad", "label": "Pad"}
    pick = {"slot": 1, "marker": 4}
    scrubbed = strip_device_local_fields(section, {"slot_pins": [pin], "slot_markers": [pick], "deadzone": 0.2})
    assert scrubbed == {"deadzone": 0.2}


@pytest.mark.parametrize("section", ["marker", "movement"])
@pytest.mark.parametrize("field", ["predicted_position_visible", "remote_input_visible", "remote_output_visible"])
def test_a_push_never_carries_how_this_station_views_markers(section: str, field: str) -> None:
    scrubbed = strip_device_local_fields(section, {field: True, "ball_size": 0.2})
    assert scrubbed == {"ball_size": 0.2}


@pytest.mark.parametrize("section", ["marker", "movement"])
def test_a_push_carries_the_prediction_profile_values(section: str) -> None:
    """The profiles' values are the rig's; every station steering it runs the same."""
    values = {"slow_prediction_ms": 150, "medium_return_ms": 300, "fast_smoothing_ms": 0, "fast_reversal": "glide"}
    assert strip_device_local_fields(section, {**values, "ball_size": 0.2}) == {**values, "ball_size": 0.2}


def test_interface_assignment_is_device_local_in_full() -> None:
    """Every row names a NIC on this box. A pin copied to a peer would repin
    that peer's PSN and OTP to an interface it may not even have."""
    from openfollow.web.routes import _INTERFACE_ASSIGNMENT_TARGETS

    payload = dict.fromkeys(_INTERFACE_ASSIGNMENT_TARGETS, "eth1")
    assert strip_device_local_fields("interface_assignment", payload) == {}


def test_interface_assignment_is_not_broadcastable() -> None:
    from openfollow.web.routes import _BROADCAST_EXCLUDED_SECTIONS

    assert "interface_assignment" in _BROADCAST_EXCLUDED_SECTIONS


def test_interface_assignment_get_matches_what_post_accepts() -> None:
    """GET used to 404 while POST silently wrote – the two must agree."""
    from openfollow.web.routes import _INTERFACE_ASSIGNMENT_TARGETS, get_section_data

    cfg = AppConfig(network_mode="advanced", psn_source_iface="eth0")
    cfg.otp_output.source_iface = "eth1"
    cfg.osc_destinations.destinations[0].source_iface = "eth2"
    data = get_section_data(cfg, "interface_assignment")
    assert data is not None
    assert set(data) == set(_INTERFACE_ASSIGNMENT_TARGETS) | {"osc_destinations.default.source_iface"}
    assert data["psn_source_iface"] == "eth0"
    assert data["otp_output.source_iface"] == "eth1"
    assert data["osc_destinations.default.source_iface"] == "eth2"

    # Everything GET returns, POST writes back to the same place.
    fresh = AppConfig(network_mode="advanced")
    assert apply_section_data(fresh, "interface_assignment", data) is True
    assert get_section_data(fresh, "interface_assignment") == data


def test_general_section_rejects_invalid_web_pin_and_port() -> None:
    cfg = AppConfig(web_pin="1234", web_port=80)
    apply_section_data(cfg, "general", {"web_pin": "abcd", "web_port": 99999})
    assert cfg.web_pin == "1234"  # invalid PIN rejected, current kept
    assert cfg.web_port == 80  # out-of-range port rejected


def test_general_section_accepts_valid_web_pin_and_port() -> None:
    cfg = AppConfig(web_pin="1234", web_port=80)
    apply_section_data(cfg, "general", {"web_pin": "5678", "web_port": 8080})
    assert cfg.web_pin == "5678"
    assert cfg.web_port == 8080


def test_general_strip_covers_pin_and_port() -> None:
    scrubbed = strip_device_local_fields(
        "general",
        {"web_pin": "1", "web_port": 80, "station_fqdn": "of-1.stage.example.com", "psn_system_name": "x"},
    )
    assert "web_pin" not in scrubbed
    assert "web_port" not in scrubbed
    assert "station_fqdn" not in scrubbed
    assert scrubbed["psn_system_name"] == "x"


def test_as_int_list_parses_csv_and_falls_back() -> None:
    assert _as_int_list("1, 2,3", [9]) == [1, 2, 3]
    assert _as_int_list("x, y", [9]) == [9]
    assert _as_int_list(None, [9]) == [9]


# --- JSON-config API path tolerates non-numeric / out-of-range input -----
# JSON decodes ``1e400`` to ``float('inf')`` and arbitrary-precision integers
# to Python ``int``. ``float(10**5000)`` and ``int(float('inf'))`` both raise
# ``OverflowError``; ``float('inf')`` succeeds but would crash ``draw_grid``
# downstream. The ``/api/config/<section>`` endpoint must fall back to the
# GridConfig defaults rather than 500 or persist a non-finite value. These
# exercise the public boundary (``apply_section_data``) rather than the
# private ``_as_float`` / ``_as_int`` helpers, so a refactor of the
# helpers shouldn't break these.


def test_apply_section_data_reads_the_control_direction_flip_from_an_older_peer() -> None:
    """An older station broadcasts the flip; dropping it would silently un-turn this station's controls."""
    config = AppConfig()

    assert apply_section_data(config, "movement", {"invert_control_direction": "true"}) is True

    assert config.marker.control_frame == "heading"
    assert config.marker.control_heading == pytest.approx(180.0)


def test_apply_section_data_reads_an_older_peers_unset_flip_as_stage_axes() -> None:
    """The flip off meant stage axes, so an older peer's push still turns a station back to them."""
    config = AppConfig()
    config.marker.control_frame = "heading"
    config.marker.control_heading = 180.0

    apply_section_data(config, "movement", {"invert_control_direction": "false"})

    assert config.marker.control_frame == "stage"


def test_movement_form_control_frame_reaches_the_input_mapping() -> None:
    """Form → config → the direction a stick push takes."""
    config = AppConfig()
    apply_section_data(config, "movement", {"control_frame": "heading", "control_heading": "90"})
    app = SimpleNamespace(_config=config, _camera=None, _canvas=None)

    vx, vy = ControlFrame(app).orient("keyboard", 0.0, 1.0, (0.0, 0.0, 0.0))  # type: ignore[arg-type]

    assert (vx, vy) == pytest.approx((1.0, 0.0))


@pytest.mark.parametrize(
    ("posted", "frame", "heading"),
    [
        ({"control_frame": "picture"}, "stage", 0.0),
        ({"control_frame": "camera", "control_heading": "abc"}, "camera", 0.0),
        ({"control_frame": "heading", "control_heading": "-90"}, "heading", 270.0),
        ({"control_frame": "heading", "control_heading": "1e400"}, "heading", 0.0),
        ({"control_frame": "heading", "control_heading": True}, "heading", 0.0),
    ],
)
def test_apply_section_data_movement_normalises_a_crafted_control_frame(
    posted: dict[str, object], frame: str, heading: float
) -> None:
    config = AppConfig()

    apply_section_data(config, "movement", posted)

    assert config.marker.control_frame == frame
    assert config.marker.control_heading == pytest.approx(heading)


def test_apply_section_data_camera_lens_distortion_roundtrips() -> None:
    config = AppConfig()
    ok = apply_section_data(config, "camera", {"lens_k1": "-0.15", "lens_k2": "0.03"})
    assert ok is True
    assert config.camera.lens_k1 == pytest.approx(-0.15)
    assert config.camera.lens_k2 == pytest.approx(0.03)


def test_apply_section_data_camera_lens_short_of_a_corner_is_pulled_back() -> None:
    config = AppConfig()
    ok = apply_section_data(config, "camera", {"lens_k1": "-1.5", "lens_k2": "-1.5", "lens_cx": "0.1"})
    assert ok is True
    # __post_init__ re-runs after the web save: the pair keeps its direction, short of the limit; the centre stays.
    k1, k2, cx = config.camera.lens_k1, config.camera.lens_k2, config.camera.lens_cx
    assert cx == 0.1
    assert lens_warp_is_valid(k1, k2, cx, 0.0)
    assert -1.5 < k1 < 0.0 and k2 == pytest.approx(k1)
    assert not lens_warp_is_valid(k1 * 1.02, k2 * 1.02, cx, 0.0)


@pytest.mark.parametrize(
    "posted,expected",
    [
        ({"lens_cx": "0.05", "lens_cy": "-0.02"}, (0.05, -0.02)),
        ({"lens_cx": "0.9", "lens_cy": "-1e9"}, (0.25, -0.25)),  # clamped as a hand-edited file is
        ({"lens_cx": "abc", "lens_cy": None}, (0.03, -0.04)),  # no number: the saved centre stays
        ({"lens_cx": "nan", "lens_cy": "inf"}, (0.0, 0.0)),  # parsed, then refused to the default
        ({"lens_cx": 10**400}, (0.03, -0.04)),
        ({"lens_cx": True}, (0.25, -0.04)),  # a JSON true is the number 1, clamped
        ({}, (0.03, -0.04)),  # a form without the centre keeps it
    ],
)
def test_apply_section_data_camera_lens_centre(posted: dict, expected: tuple[float, float]) -> None:
    config = AppConfig(camera=CameraConfig(lens_cx=0.03, lens_cy=-0.04))
    assert apply_section_data(config, "camera", posted) is True
    assert (config.camera.lens_cx, config.camera.lens_cy) == expected


def test_a_lens_centre_from_the_camera_form_moves_what_the_overlay_draws() -> None:
    import math

    import numpy as np

    from openfollow.configuration import effective_lens
    from openfollow.runtime.overlay_draw_scene import project
    from openfollow.scene.solver import camera_params, unproject_to_plane

    config = AppConfig()
    apply_section_data(config, "camera", {"lens_k1": "-0.3", "lens_k2": "0", "lens_cx": "0.05", "lens_cy": "-0.02"})
    params = camera_params(config.camera)
    # The floor point on the camera's axis is drawn at the lens centre: 0.05 D right and 0.02 D up.
    on_axis = unproject_to_plane(params, np.array([[960.0, 540.0]]), 1920.0, 1080.0, 0.0)
    drawn = project(params, on_axis, 1920, 1080, *effective_lens(config))[0]
    half_diag = 0.5 * math.hypot(1920.0, 1080.0)
    assert drawn == pytest.approx((960.0 + 0.05 * half_diag, 540.0 - 0.02 * half_diag), abs=1e-6)


def test_apply_section_data_camera_lens_distortion_keeps_a_wide_lens() -> None:
    config = AppConfig()
    ok = apply_section_data(config, "camera", {"lens_k1": "-0.47", "lens_k2": "0.25"})
    assert ok is True
    assert config.camera.lens_k1 == pytest.approx(-0.47)
    assert config.camera.lens_k2 == pytest.approx(0.25)


def test_apply_section_data_mouse3d_roundtrips() -> None:
    config = AppConfig()
    ok = apply_section_data(
        config,
        "mouse3d",
        {
            "enabled": True,
            "deadzone_pan_x": "0.2",
            "curve": "square",
            "map_pan_x": "z",
            "sens_pan_x": "2.5",
            "invert_lift": True,
            "btn_toggle_zones": "4",
        },
    )
    assert ok is True
    assert config.mouse3d.enabled is True
    assert config.mouse3d.deadzone_pan_x == pytest.approx(0.2)
    assert config.mouse3d.curve == "square"
    assert config.mouse3d.map_pan_x == "z"
    assert config.mouse3d.sens_pan_x == pytest.approx(2.5)
    assert config.mouse3d.invert_lift is True
    assert config.mouse3d.btn_toggle_zones == 4


@pytest.mark.parametrize("section", ["controller", "gamepad"])
def test_apply_section_data_gives_a_shared_button_to_the_field_that_changed(section: str) -> None:
    config = AppConfig()  # btn_reset is X
    apply_section_data(config, section, {"btn_toggle_help": "X"})
    assert config.controller.btn_toggle_help == "X"
    assert config.controller.btn_reset == ""


def test_apply_section_data_full_form_keeps_the_edited_field_when_it_races_the_steal() -> None:
    config = AppConfig()
    form = {name: getattr(config.controller, name) for name in ("btn_reset", "btn_toggle_help", "btn_settings")}
    form["btn_toggle_help"] = "X"  # saved before the form cleared btn_reset
    apply_section_data(config, "gamepad", form)
    assert (config.controller.btn_reset, config.controller.btn_toggle_help) == ("", "X")


def test_apply_section_data_two_changed_fields_on_one_button_keep_the_upper() -> None:
    config = AppConfig()
    apply_section_data(config, "gamepad", {"btn_toggle_help": "START", "btn_reset": "START"})
    assert (config.controller.btn_reset, config.controller.btn_toggle_help) == ("START", "")


def test_apply_section_data_key_goes_to_the_field_that_changed() -> None:
    config = AppConfig()  # key_move_z_down is e, above key_toggle_zones on the form
    apply_section_data(config, "keyboard", {"key_toggle_zones": "e"})
    assert (config.controller.key_move_z_down, config.controller.key_toggle_zones) == ("", "e")


def test_apply_section_data_mouse3d_button_goes_to_the_field_that_changed() -> None:
    config = AppConfig()  # btn_next_marker is 0
    apply_section_data(config, "mouse3d", {"btn_speed_up": "0"})
    assert (config.mouse3d.btn_next_marker, config.mouse3d.btn_speed_up) == (-1, 0)


@pytest.mark.parametrize(
    ("data", "move", "fader"),
    [
        ({"marker_fader_stick": "left_y"}, "left", ""),
        ({"move_xy_stick": "right"}, "right", ""),
    ],
)
def test_apply_section_data_move_stick_always_keeps_its_stick(data: dict[str, str], move: str, fader: str) -> None:
    config = AppConfig()
    config.controller.move_xy_stick = "left"
    config.controller.marker_fader_stick = "right_y"  # on the stick Move X/Y is not using
    apply_section_data(config, "gamepad", data)
    assert (config.controller.move_xy_stick, config.controller.marker_fader_stick) == (move, fader)


def test_as_button_index_none_is_unbound() -> None:
    from openfollow.web.routes import _as_button_index

    # A ``None`` value (cleared field) maps to the -1 unbound sentinel.
    assert _as_button_index(None, 5) == -1


@pytest.mark.parametrize("value", [True, False])
def test_as_button_index_rejects_bool(value: bool) -> None:
    from openfollow.web.routes import _as_button_index

    # ``bool`` is an ``int`` subclass, so without a guard a JSON ``true`` would
    # become button index 1. It must fall back to ``default`` so the JSON/peer
    # path agrees with a hand-edited TOML (``_coerce_int`` also rejects bool).
    assert _as_button_index(value, 5) == 5


def test_apply_section_data_mouse3d_json_bool_button_does_not_bind_index_1() -> None:
    config = AppConfig()
    config.mouse3d.btn_reset = 3  # currently bound
    # A JSON/peer body carrying a bool for a button field must not silently
    # bind index 1; it falls back to the current value, then __post_init__ keeps it.
    ok = apply_section_data(config, "mouse3d", {"btn_reset": True})
    assert ok is True
    assert config.mouse3d.btn_reset == 3


def test_apply_section_data_mouse3d_blank_button_unbinds() -> None:
    config = AppConfig()
    config.mouse3d.btn_reset = 5  # currently bound
    ok = apply_section_data(config, "mouse3d", {"btn_reset": "", "btn_toggle_zones": "2"})
    assert ok is True
    assert config.mouse3d.btn_reset == -1  # blank clears the bind (unbound)
    assert config.mouse3d.btn_toggle_zones == 2


def test_apply_section_data_mouse3d_clamps_and_falls_back() -> None:
    config = AppConfig()
    # __post_init__ re-runs after the web save, so a crafted POST is clamped /
    # falls back the same as a hand-edited config.toml would be.
    ok = apply_section_data(
        config,
        "mouse3d",
        {
            "sens_pan_x": "99",  # > 10 -> clamp 10
            "deadzone_pan_x": "5",  # > 1 -> clamp 1
            "map_pitch": "sideways",  # invalid -> default "none"
            "btn_reset": "-7",  # < -1 -> clamp -1 (unbound)
            "curve": "wobble",  # invalid -> default "linear"
        },
    )
    assert ok is True
    assert config.mouse3d.sens_pan_x == 10.0
    assert config.mouse3d.deadzone_pan_x == 1.0
    assert config.mouse3d.map_pitch == "none"
    assert config.mouse3d.btn_reset == -1
    assert config.mouse3d.curve == "linear"


def test_apply_section_data_grid_tolerates_huge_int_width() -> None:
    config = AppConfig()
    ok = apply_section_data(config, "grid", {"width": 10**5000})
    assert ok is True
    # ``float(10**5000)`` raises OverflowError → parser defaults → post_init
    # keeps the declared default.
    assert config.grid.width == 10.0


def test_apply_section_data_grid_tolerates_inf_thickness() -> None:
    config = AppConfig()
    ok = apply_section_data(config, "grid", {"thickness": float("inf")})
    assert ok is True
    # ``int(float('inf'))`` raises OverflowError.
    assert config.grid.thickness == 1


def test_apply_section_data_grid_rejects_inf_width_to_default() -> None:
    config = AppConfig()
    ok = apply_section_data(config, "grid", {"width": float("inf")})
    assert ok is True
    # ``float('inf')`` would slip through the parser's OverflowError catch,
    # but ``__post_init__``'s non-finite guard rejects it at the dataclass
    # boundary.
    assert config.grid.width == 10.0


def test_apply_section_data_camera_rejects_nan_fov_to_default() -> None:
    config = AppConfig()
    ok = apply_section_data(config, "camera", {"fov": float("nan")})
    assert ok is True
    # ``nan`` propagates through clamping unchanged; the non-finite guard
    # in ``_coerce_float`` drops it to the declared default.
    assert config.camera.fov == 60.0


def test_apply_section_data_grid_rejects_non_bool_origin_visible_to_default() -> None:
    """Non-bool values for origin_visible are rejected and revert to default."""
    config = AppConfig()
    ok = apply_section_data(config, "grid", {"origin_visible": 42})
    assert ok is True
    assert config.grid.origin_visible is False

    # Symmetry: a list / dict / None payload also falls back, regardless
    # of Python truthiness.
    for bad in ([1, 2, 3], {"k": 1}, None):
        config = AppConfig()
        ok = apply_section_data(config, "grid", {"origin_visible": bad})
        assert ok is True
        assert config.grid.origin_visible is False, f"non-bool origin_visible={bad!r} must fall back to default False"


def test_apply_section_data_validates_detection_fields() -> None:
    config = AppConfig()

    ok = apply_section_data(
        config,
        "detection",
        {
            "enabled": "true",
            "pin_point": "left",
            "inference_size": "100",
        },
    )

    assert ok is True
    assert config.detection.enabled is True
    assert config.detection.pin_point == "top"
    assert config.detection.inference_size == 160


def test_apply_section_data_general_updates_known_values(monkeypatch) -> None:
    monkeypatch.setattr(inputs_module, "get_available_input_ids", lambda: ["rtsp", "srt"])
    monkeypatch.setattr(inputs_module, "get_input_class", lambda _input_id: None)

    config = AppConfig(video_source_type="rtsp")
    ok = apply_section_data(
        config,
        "general",
        {
            "psn_system_name": "Updated Name",
        },
    )

    assert ok is True
    assert config.psn_system_name == "Updated Name"


def test_apply_section_data_general_ignores_marker_ids(monkeypatch) -> None:
    monkeypatch.setattr(inputs_module, "get_available_input_ids", lambda: ["rtsp"])
    monkeypatch.setattr(inputs_module, "get_input_class", lambda _input_id: None)

    config = AppConfig(video_source_type="rtsp")
    original_controlled = list(config.controlled_marker_ids)
    original_viewer = list(config.viewer_marker_ids)
    ok = apply_section_data(
        config,
        "general",
        {
            "controlled_marker_ids": "99",
            "viewer_marker_ids": "98",
            "parked_marker_ids": "99",
        },
    )
    assert ok is True
    assert config.controlled_marker_ids == original_controlled
    assert config.viewer_marker_ids == original_viewer
    assert config.parked_marker_ids == []


def test_apply_section_data_marker_ignores_marker_id_fields() -> None:
    config = AppConfig(
        controlled_marker_ids=[7],
        viewer_marker_ids=[7],
    )
    ok = apply_section_data(
        config,
        "marker",
        {
            "controlled_marker_ids": "1,2,3",
            "viewer_marker_ids": [4, 5],
        },
    )
    assert ok is True
    assert config.controlled_marker_ids == [7]
    assert config.viewer_marker_ids == [7]


def test_apply_section_data_video_source(monkeypatch) -> None:
    monkeypatch.setattr(inputs_module, "get_available_input_ids", lambda: ["rtsp", "srt"])
    monkeypatch.setattr(inputs_module, "get_input_class", lambda _input_id: None)

    config = AppConfig(video_source_type="rtsp")
    ok = apply_section_data(
        config,
        "video_source",
        {"video_source_type": "srt"},
    )

    assert ok is True
    assert config.video_source_type == "srt"


class TestStreamCredentialRoundTrip:
    """Save → read back → hot-reload, for the RTSP login and SRT passphrase.

    A credential that does not survive the round trip fails authentication with
    nothing on screen to explain it, which is the failure this form exists to
    end.
    """

    def test_saved_credentials_land_on_the_config(self) -> None:
        cfg = AppConfig(video_source_type="rtsp")
        ok = apply_section_data(
            cfg,
            "video_source",
            {
                "video_source_type": "rtsp",
                "rtsp_url": "rtsp://192.168.0.182:554/video/stream1",
                "rtsp_user": "  operator  ",
                "rtsp_password": "p@ss:word/1",
            },
        )
        assert ok is True
        assert cfg.rtsp_user == "operator"
        assert cfg.rtsp_password == "p@ss:word/1"

    def test_a_password_keeps_its_edge_whitespace(self) -> None:
        """Every other string field is trimmed on save. A credential is not:
        the whitespace may be part of it and is invisible in a password
        field, so trimming it would fail auth silently."""
        cfg = AppConfig(video_source_type="rtsp")
        apply_section_data(
            cfg,
            "video_source",
            {"video_source_type": "rtsp", "rtsp_password": "  padded  "},
        )
        assert cfg.rtsp_password == "  padded  "

    def test_saved_passphrase_lands_on_the_config(self) -> None:
        cfg = AppConfig(video_source_type="srt")
        apply_section_data(
            cfg,
            "video_source",
            {"video_source_type": "srt", "srt_passphrase": " 0123456789abcdef "},
        )
        assert cfg.srt_passphrase == " 0123456789abcdef "

    def test_credentials_read_back_into_the_section_view(self) -> None:
        cfg = AppConfig(rtsp_user="operator", rtsp_password="hunter2", srt_passphrase="key")
        data = get_section_data(cfg, "video_source")
        assert data is not None
        assert data["rtsp_user"] == "operator"
        assert data["rtsp_password"] == "hunter2"
        assert data["srt_passphrase"] == "key"

    @pytest.mark.parametrize(
        "input_id, field, value",
        [
            ("rtsp", "rtsp_user", "operator"),
            ("rtsp", "rtsp_password", "hunter2"),
            ("srt", "srt_passphrase", "key"),
        ],
    )
    def test_a_credential_edit_alone_triggers_the_live_swap(self, input_id: str, field: str, value: str) -> None:
        """Hot-reload is driven by ``config_changed``. A credential-only edit
        that did not register would leave the pipeline on the old login until
        an unrelated field happened to change."""
        from openfollow.video.inputs import get_input_class

        cls = get_input_class(input_id)
        assert cls is not None
        old = AppConfig(video_source_type=input_id)
        new = AppConfig(video_source_type=input_id, **{field: value})
        assert cls.config_changed(old, new) is True
        assert cls.config_changed(old, AppConfig(video_source_type=input_id)) is False


def test_get_section_data_returns_none_for_unknown_section() -> None:
    assert get_section_data(AppConfig(), "unknown-section") is None


def test_get_section_data_serializes_simple_sections() -> None:
    config = AppConfig()

    assert get_section_data(config, "camera") == asdict(config.camera)
    assert get_section_data(config, "detection") == asdict(config.detection)


def test_get_section_data_marker_excludes_selection_fields() -> None:
    """Per-marker control/view selection is owned by the inline
    catalog UI in the Markers & Zones tab and is persisted via
    ``/api/markers/selection`` – the marker section payload now
    carries visuals only."""
    config = AppConfig()
    payload = get_section_data(config, "marker")
    assert payload is not None
    # All of MarkerConfig's fields are still present.
    for key, value in asdict(config.marker).items():
        assert payload[key] == value
    # Selection fields are NOT in the marker payload any more.
    assert "controlled_marker_ids" not in payload
    assert "viewer_marker_ids" not in payload


def test_apply_section_data_marker_parses_boolean_and_float() -> None:
    config = AppConfig()

    ok = apply_section_data(
        config,
        "marker",
        {
            "ball_size": "0.25",
            "ball_visible": "false",
        },
    )

    assert ok is True
    assert config.marker.ball_size == 0.25
    assert config.marker.ball_visible is False


def test_apply_section_data_marker_cone_style_round_trips() -> None:
    config = AppConfig()

    ok = apply_section_data(
        config,
        "marker",
        {
            "marker_style": "cone",
            "cone_base_diameter": "0.45",
            "cone_top_diameter": "0.1",
            "cone_thickness": "4",
            "cone_filled": "false",
            "cone_opacity": "0.6",
            "cone_shaded": "false",
        },
    )

    assert ok is True
    assert config.marker.marker_style == "cone"
    assert config.marker.cone_base_diameter == 0.45
    assert config.marker.cone_top_diameter == 0.1
    assert config.marker.cone_thickness == 4
    assert config.marker.cone_filled is False
    assert config.marker.cone_opacity == 0.6
    assert config.marker.cone_shaded is False
    payload = get_section_data(config, "marker")
    assert payload is not None
    assert payload["marker_style"] == "cone"
    assert payload["cone_base_diameter"] == 0.45
    assert payload["cone_top_diameter"] == 0.1
    assert payload["cone_thickness"] == 4
    assert payload["cone_filled"] is False
    assert payload["cone_shaded"] is False
    assert payload["cone_opacity"] == 0.6


def test_apply_section_data_marker_repairs_bad_cone_values() -> None:
    """A crafted POST gets the same normalisation a hand-edited TOML would: an
    unknown style keeps the default and the thickness is clamped to its range."""
    config = AppConfig()
    config.marker.marker_style = "cone"

    ok = apply_section_data(
        config,
        "marker",
        {
            "marker_style": "sphere",
            "cone_base_diameter": "-2",
            "cone_top_diameter": "-1",
            "cone_thickness": "99",
            "cone_opacity": "7",
        },
    )

    assert ok is True
    assert config.marker.marker_style == "crosshair"
    assert config.marker.cone_base_diameter == 0.0
    assert config.marker.cone_top_diameter == 0.0
    assert config.marker.cone_thickness == 10
    assert config.marker.cone_opacity == 1.0


def test_apply_section_data_movement_parses_speed_and_position() -> None:
    config = AppConfig()

    ok = apply_section_data(
        config,
        "movement",
        {
            "min_speed": "0.5",
            "move_speed": "3.5",
            "max_speed": "10.0",
            "default_pos_x": "1.0",
        },
    )

    assert ok is True
    assert config.marker.min_speed == 0.5
    assert config.marker.move_speed == 3.5
    assert config.marker.max_speed == 10.0
    assert config.marker.default_pos_x == 1.0


def test_apply_section_data_controller_revalidates_deadzone() -> None:
    config = AppConfig()

    ok = apply_section_data(config, "controller", {"deadzone": "5.0"})

    assert ok is True
    assert config.controller.deadzone == 1.0


def test_apply_section_data_mouse_clamps_and_applies() -> None:
    # A crafted POST to the mouse section must round-trip through the
    # controller parser map + __post_init__ re-run: in-range values apply,
    # out-of-range values clamp.
    config = AppConfig()

    ok = apply_section_data(
        config,
        "mouse",
        {
            "mouse_hysteresis_px": "4",
            "mouse_smoothing": "0.3",
            "mouse_max_y": "999999",  # over the 10000 m cap
            "mouse_wheel_z_step": "0.5",
            "mouse_wheel_invert": "true",
            "mouse_double_click_reset": "false",
        },
    )

    assert ok is True
    assert config.controller.mouse_hysteresis_px == 4
    assert config.controller.mouse_smoothing == 0.3
    assert config.controller.mouse_max_y == 10000.0
    assert config.controller.mouse_wheel_z_step == 0.5
    assert config.controller.mouse_wheel_invert is True
    assert config.controller.mouse_double_click_reset is False


# --- __post_init__ re-run after web-form saves ---------------------------
# Every dataclass with validation in ``__post_init__`` must also have it
# re-run after a web-form save, otherwise a crafted POST that slips past
# the field parser (or mutates a field the parser leaves alone) persists
# an invalid value to config.toml. See "Validation contract" in
# docs/architecture/config.md.


def test_apply_section_data_grid_clamps_appearance_via_post_init() -> None:
    config = AppConfig()

    ok = apply_section_data(
        config,
        "grid",
        {"color": "not-a-color", "thickness": "0", "transparency": "9.0"},
    )

    assert ok is True
    # color falls back to default, thickness floor-clamped to 1,
    # transparency top-clamped to 1.0 – all via GridConfig.__post_init__.
    assert config.grid.color == "#545454"
    assert config.grid.thickness == 1
    assert config.grid.transparency == 1.0


def test_apply_section_data_camera_clamps_fov_via_post_init() -> None:
    config = AppConfig()

    ok = apply_section_data(config, "camera", {"fov": "500"})

    assert ok is True
    assert config.camera.fov == 179.0


def test_apply_section_data_movement_enforces_max_above_min_via_post_init() -> None:
    # The "movement" section carries speed limits; "marker" holds appearance.
    # Both share the same ``cfg.marker`` dataclass, so both re-run its post_init.
    config = AppConfig()

    ok = apply_section_data(
        config,
        "movement",
        {"min_speed": "5.0", "max_speed": "1.0"},
    )

    assert ok is True
    assert config.marker.min_speed == 5.0
    assert config.marker.max_speed == 5.0


def test_apply_section_data_otp_output_clamps_port_via_post_init() -> None:
    config = AppConfig()

    ok = apply_section_data(config, "otp_output", {"port": "70000"})

    assert ok is True
    assert config.otp_output.port == 65535


def test_apply_section_data_rttrpm_output_clamps_fps_via_post_init() -> None:
    config = AppConfig()

    ok = apply_section_data(config, "rttrpm_output", {"fps": "0"})

    assert ok is True
    assert config.rttrpm_output.fps == 1


def test_apply_section_data_detection_snaps_inference_size_via_post_init() -> None:
    config = AppConfig()

    ok = apply_section_data(
        config,
        "detection",
        {"inference_size": "2000"},
    )

    assert ok is True
    # post_init clamps to <=1280 and snaps to a multiple of 32.
    assert config.detection.inference_size == 1280


@pytest.mark.parametrize(
    "value",
    ["openfollow", "openfollow.service", "multi-user.target", "my_app@2", "a.b-c_d@e"],
)
def test_is_valid_service_name_accepts_systemd_unit_names(value: str) -> None:
    assert _is_valid_service_name(value) is True


@pytest.mark.parametrize(
    "value",
    [
        "",
        "  ",
        "-openfollow",  # leading dash: reads as systemctl option
        "--version",  # classic argument injection
        "bad service",
        "bad;rm",
    ],
)
def test_is_valid_service_name_rejects_unsafe_inputs(value: str) -> None:
    assert _is_valid_service_name(value) is False


def test_as_ip_list_accepts_comma_separated_string() -> None:
    assert _as_ip_list("127.0.0.1, 10.0.0.5 ,", []) == ["127.0.0.1", "10.0.0.5"]


def test_as_ip_list_accepts_json_list() -> None:
    assert _as_ip_list(["192.0.2.1", "198.51.100.7"], []) == ["192.0.2.1", "198.51.100.7"]


@pytest.mark.parametrize("ipv6", ["2001:db8::1", "fe80::1", "::1", "::ffff:192.0.2.9", "fe80::1%eth0"])
def test_as_ip_list_drops_ipv6_entries(ipv6: str) -> None:
    assert _as_ip_list(f"192.0.2.1, {ipv6}", []) == ["192.0.2.1"]
    assert _as_ip_list(["192.0.2.1", ipv6], []) == ["192.0.2.1"]


@pytest.mark.parametrize("submitted", ["2001:db8::1", "2001:db8::1, ::1", ["fe80::1"]])
def test_as_ip_list_of_ipv6_entries_only_keeps_the_previous_allowlist(submitted: object) -> None:
    """Fail closed: an all-IPv6 submission must not clear the filter to allow-all."""
    assert _as_ip_list(submitted, ["192.0.2.1"]) == ["192.0.2.1"]


def test_as_ip_list_drops_invalid_entries_silently() -> None:
    # Mix of valid and invalid – only valid ones survive.
    assert _as_ip_list(
        "127.0.0.1, not-an-ip, 10.0.0.5",
        [],
    ) == ["127.0.0.1", "10.0.0.5"]


def test_as_ip_list_all_invalid_preserves_default() -> None:
    """Fail closed on typos.

    Empty allowlist means "allow all" in OscInputHandler, so a
    submission of ``"192.168.1.999"`` (all invalid) must NOT silently
    become ``[]`` and disable the filter. Keep the existing default.
    """
    assert _as_ip_list("garbage", ["1.2.3.4"]) == ["1.2.3.4"]
    assert _as_ip_list("192.168.1.999", ["10.0.0.1"]) == ["10.0.0.1"]


def test_as_ip_list_empty_string_returns_empty_list() -> None:
    # Meaningful semantically: "clear the allowlist" is distinct from
    # "leave unchanged". The caller distinguishes via key presence.
    assert _as_ip_list("", ["keep me"]) == []


def test_as_ip_list_whitespace_only_csv_treated_as_explicit_empty() -> None:
    # Operator tried to clear the list, result has no characters after
    # strip – treat as explicit empty, not as a typo.
    assert _as_ip_list("   ,  ,", ["keep me"]) == []


def test_as_ip_list_empty_json_list_returns_empty() -> None:
    assert _as_ip_list([], ["keep me"]) == []


def test_as_ip_list_non_string_non_list_returns_default() -> None:
    assert _as_ip_list(None, ["keep me"]) == ["keep me"]
    assert _as_ip_list(42, ["keep me"]) == ["keep me"]


def test_apply_section_data_osc_parses_allowed_sender_ips() -> None:
    config = AppConfig()

    ok = apply_section_data(
        config,
        "osc",
        {"enabled": "true", "port": "9001", "allowed_sender_ips": "127.0.0.1, 192.168.1.10"},
    )

    assert ok is True
    assert config.osc.enabled is True
    assert config.osc.port == 9001
    assert config.osc.allowed_sender_ips == ["127.0.0.1", "192.168.1.10"]


@pytest.mark.parametrize(
    ("submitted", "saved"),
    [
        ("2001:db8::1", ["198.51.100.7"]),
        ("192.0.2.5, 2001:db8::1", ["192.0.2.5"]),
    ],
)
def test_apply_section_data_osc_refuses_ipv6_senders(submitted: str, saved: list[str]) -> None:
    config = AppConfig()
    config.osc.allowed_sender_ips = ["198.51.100.7"]

    assert apply_section_data(config, "osc", {"allowed_sender_ips": submitted}) is True

    assert config.osc.allowed_sender_ips == saved


def test_apply_section_data_rttrpm_output_parses_fields() -> None:
    config = AppConfig()

    ok = apply_section_data(
        config,
        "rttrpm_output",
        {"enabled": "true", "host": "192.168.1.50", "port": "36700", "fps": "30", "context": "42"},
    )

    assert ok is True
    assert config.rttrpm_output.enabled is True
    assert config.rttrpm_output.host == "192.168.1.50"
    assert config.rttrpm_output.port == 36700
    assert config.rttrpm_output.fps == 30
    assert config.rttrpm_output.context == 42


def test_apply_section_data_rttrpm_output_disabled_when_checkbox_absent() -> None:
    config = AppConfig()
    config.rttrpm_output.enabled = True

    ok = apply_section_data(config, "rttrpm_output", {"host": "10.0.0.1"})

    assert ok is True
    # enabled key absent → not updated by apply_section_data (checkbox handled by _save_section_from_form)
    assert config.rttrpm_output.host == "10.0.0.1"


def test_get_section_data_rttrpm_output() -> None:
    config = AppConfig()
    assert get_section_data(config, "rttrpm_output") == asdict(config.rttrpm_output)


# EosOutputConfig save-time tests removed – eos_output was deleted along with legacy OSC surfaces.
# The replacement osc_transmitters section has its own coverage.

# ---------------------------------------------------------------------------
# service name validation helper (update service restart target)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("svc", ["openfollow", "my-service", "systemd.slice", "a_b"])
def test_is_valid_service_name_accepts_normal_names(svc: str) -> None:
    assert _is_valid_service_name(svc) is True


@pytest.mark.parametrize(
    "svc",
    [
        "",
        "   ",
        "-payload",  # option-masquerade
        "--no-block",  # option-masquerade
        "service name",  # space
        "service;rm",  # shell metachar
        "service\x00stop",  # null byte
    ],
)
def test_is_valid_service_name_rejects_dangerous_inputs(svc: str) -> None:
    assert _is_valid_service_name(svc) is False


# ---------------------------------------------------------------------------
# Zone parsing helpers
# ---------------------------------------------------------------------------


def test_parse_vertices_accepts_list_of_pairs() -> None:
    from openfollow.web.routes import _parse_vertices

    result = _parse_vertices([[1.0, 2.0], (3, 4), [5.5, 6.5, 99]], current=[])
    # Each pair coerced to [float, float]; extra coords in third tuple ignored.
    assert result == [[1.0, 2.0], [3.0, 4.0], [5.5, 6.5]]


def test_parse_vertices_non_list_preserves_current() -> None:
    from openfollow.web.routes import _parse_vertices

    current = [[1.0, 2.0]]
    # null, str, dict – all non-list: must return current, not blank the polygon.
    assert _parse_vertices(None, current) == current
    assert _parse_vertices("garbage", current) == current
    assert _parse_vertices({"x": 1}, current) == current
    assert current == [[1.0, 2.0]]


def test_parse_vertices_drops_malformed_entries() -> None:
    from openfollow.web.routes import _parse_vertices

    result = _parse_vertices(
        [
            [1.0, 2.0],  # valid
            "not a pair",  # scalar string -> skipped
            [3.0],  # too short -> skipped
            ["x", "y"],  # non-numeric -> skipped via ValueError
            [None, 4.0],  # non-numeric -> skipped via TypeError
            [9.0, 10.0],  # valid
        ],
        current=[[99.0, 99.0]],
    )
    assert result == [[1.0, 2.0], [9.0, 10.0]]


def test_apply_zone_fields_parses_types_and_defaults_vertices() -> None:
    from openfollow.configuration import TriggerZoneConfig
    from openfollow.web.routes import _apply_zone_fields

    zone = TriggerZoneConfig()
    _apply_zone_fields(
        zone,
        {
            "name": "Stage Left",
            "color": "#FF0000",
            "send_osc": "false",
            "destination_id": "d1",
            "vertices": [[0, 0], [10, 0], [10, 10]],
            "ignored_unknown_field": "dropped-silently",
        },
    )

    assert zone.name == "Stage Left"
    assert zone.color == "#FF0000"
    assert zone.send_osc is False
    assert zone.destination_id == "d1"
    assert zone.vertices == [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0]]
    # Unknown keys must not create attributes on the dataclass.
    assert not hasattr(zone, "ignored_unknown_field")


def test_apply_zone_fields_preserves_vertices_when_key_absent() -> None:
    from openfollow.configuration import TriggerZoneConfig
    from openfollow.web.routes import _apply_zone_fields

    zone = TriggerZoneConfig()
    zone.vertices = [[0.0, 0.0], [1.0, 1.0]]
    _apply_zone_fields(zone, {"name": "New"})  # no vertices key at all
    assert zone.vertices == [[0.0, 0.0], [1.0, 1.0]]


# ---------------------------------------------------------------------------
# _apply_import_data
# ---------------------------------------------------------------------------


def test_apply_import_data_preserves_psn_source_iface() -> None:
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.psn_source_iface = "eth0"  # device-specific

    imported = {
        "psn_source_iface": "wlan0",  # attacker/other-device value
        "psn_system_name": "Imported",
    }
    new = _apply_import_data(current, imported)

    assert new.psn_source_iface == "eth0"  # device iface preserved
    assert new.psn_system_name == "Imported"


def test_apply_import_data_maps_a_zones_old_enabled_flag_onto_its_uses() -> None:
    from openfollow.web.routes import _apply_import_data

    zone = {"vertices": [[0, 0], [1, 0], [1, 1]], "enabled": False, "raise_markers": True}
    new = _apply_import_data(AppConfig(), {"trigger_zones": {"zones": [zone]}})
    imported = new.trigger_zones.zones[0]
    assert (imported.send_osc, imported.raise_markers) == (False, False)


def test_an_export_names_a_zones_osc_switch_as_an_older_version_reads_it() -> None:
    from openfollow.configuration import TriggerZoneConfig
    from openfollow.web.routes import _apply_import_data, _config_dict_redacted

    cfg = AppConfig()
    cfg.trigger_zones.zones = [TriggerZoneConfig(send_osc=False, raise_markers=True)]
    exported = _config_dict_redacted(cfg)
    assert exported["trigger_zones"]["zones"][0]["enabled"] is False
    zone = _apply_import_data(AppConfig(), exported).trigger_zones.zones[0]
    assert (zone.send_osc, zone.raise_markers) == (False, True)


def test_apply_import_data_reads_the_control_direction_flip_as_heading_180() -> None:
    """An exported config carrying ``invert_control_direction = true`` imports as Fixed heading 180."""
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(AppConfig(), {"marker": {"invert_control_direction": True}})

    assert new.marker.control_frame == "heading"
    assert new.marker.control_heading == pytest.approx(180.0)


@pytest.mark.parametrize("pushed", [False, True])
@pytest.mark.parametrize(
    ("extra", "marker_extra", "want"),
    [
        ({"video_source_type": "rtsp"}, {}, (5.0, 10.0)),
        ({"video_source_type": "rtsp"}, {"speed_defaults_revision": 2}, (2.0, 3.0)),
        ({}, {}, (2.0, 3.0)),
    ],
    ids=["former export", "export with the revision", "body naming single settings"],
)
def test_apply_import_data_moves_only_a_former_exports_speed_defaults(
    extra: dict[str, str], marker_extra: dict[str, int], want: tuple[float, float], pushed: bool
) -> None:
    from openfollow.web.routes import _apply_import_data

    data = {**extra, "marker": {"max_speed": 3.0, "move_speed": 2.0, **marker_extra}}
    new = _apply_import_data(AppConfig(), data, pushed=pushed)

    assert (new.marker.move_speed, new.marker.max_speed) == want
    assert data["marker"]["max_speed"] == 3.0


def test_apply_import_data_without_speeds_keeps_this_stations() -> None:
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.marker.move_speed, current.marker.max_speed = 1.5, 4.0
    new = _apply_import_data(current, {"video_source_type": "rtsp", "marker": {"ball_size": 0.2}})

    assert (new.marker.move_speed, new.marker.max_speed) == (1.5, 4.0)


@pytest.mark.parametrize(("revision", "want"), [({}, 50), ({"suggested_profiles_revision": 2}, 150)])
def test_apply_import_data_moves_only_a_0_6_0_exports_former_suggestions_on(
    revision: dict[str, int], want: int
) -> None:
    """An export without the revision had them as its defaults; one that names it had them chosen."""
    from openfollow.web.routes import _apply_import_data

    slow = {"slow_prediction_ms": 200, "slow_return_ms": 250, "slow_smoothing_ms": 150, "slow_reversal": "glide"}
    current = AppConfig()
    current.marker.slow_smoothing_ms = 300
    new = _apply_import_data(current, {"marker": {**slow, **revision}})

    assert new.marker.slow_smoothing_ms == want


def test_import_cannot_move_this_stations_web_ui() -> None:
    """An imported pin names a NIC on the exporting box. Adopting it would
    either dangle or move this station's config UI off the network the
    operator is on - and the import itself is how they would undo it, so the
    lockout would be self-sealing.

    No import path writes the field today; this pins that, so wiring it into
    an importable section has to come with a restore.
    """
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.web_bind_iface = "eth1"

    new = _apply_import_data(current, {"web_bind_iface": "wlan0", "psn_system_name": "Imported"})

    assert new.web_bind_iface == "eth1"
    assert new.psn_system_name == "Imported"


def test_interface_assignment_web_ui_pin_is_device_local() -> None:
    """The whole panel is device-local; the new row has to be covered by that
    same strip or a peer push could repoint this station's own web UI."""
    scrubbed = strip_device_local_fields("interface_assignment", {"web_bind_iface": "eth1"})
    assert scrubbed == {}


@pytest.mark.parametrize("raw", [None, "abc", 3, True, {"1": 1}])
def test_an_imported_marker_selection_that_is_not_a_list_reads_as_none(raw: object) -> None:
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(AppConfig(controlled_marker_ids=[1]), {"controlled_marker_ids": raw})

    assert new.controlled_marker_ids == []


def test_an_imported_marker_selection_keeps_positive_ids_once() -> None:
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(AppConfig(), {"controlled_marker_ids": [0, -1, True, "2", 2.0, 3, 3, 5]})

    assert new.controlled_marker_ids == [3, 5]


def test_an_imported_controlled_marker_is_viewed_too() -> None:
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(AppConfig(), {"controlled_marker_ids": [2], "viewer_marker_ids": [4]})

    assert new.viewer_marker_ids == [4, 2]


def test_an_import_restores_the_parked_markers_it_controls() -> None:
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(AppConfig(), {"controlled_marker_ids": [2, 3], "parked_marker_ids": [3, 4, True, "2", 3]})

    assert new.parked_marker_ids == [3]


def test_an_import_that_drops_a_controlled_marker_drops_its_park() -> None:
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(
        AppConfig(controlled_marker_ids=[1, 2], parked_marker_ids=[1, 2]), {"controlled_marker_ids": [2]}
    )

    assert new.parked_marker_ids == [2]


def test_a_push_leaves_this_stations_parked_markers() -> None:
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(
        AppConfig(controlled_marker_ids=[1, 2], parked_marker_ids=[1]),
        {"controlled_marker_ids": [1, 2], "parked_marker_ids": [2]},
        pushed=True,
    )

    assert new.parked_marker_ids == [1]


def test_an_export_carries_the_parked_markers() -> None:
    from openfollow.web.routes import _config_dict_redacted

    payload = _config_dict_redacted(AppConfig(controlled_marker_ids=[1, 2], parked_marker_ids=[2]))

    assert payload["parked_marker_ids"] == [2]


def test_an_import_without_a_marker_selection_keeps_this_stations() -> None:
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(AppConfig(controlled_marker_ids=[1], viewer_marker_ids=[1, 6]), {"camera": {"fov": 50.0}})

    assert (new.controlled_marker_ids, new.viewer_marker_ids) == ([1], [1, 6])


@pytest.mark.parametrize(
    ("path", "current", "raw", "read_as"),
    [
        ("detection.masks", [{"name": "Stage", "vertices": [[0.1, 0.1], [0.9, 0.1], [0.5, 0.9]]}], "abc", []),
        ("detection.masks_enabled", True, "abc", False),
        ("midi.patches", [{"id": 2, "alias": "Desk"}], 3, []),
        ("controller.button_raw_indices", {"A": 3}, "abc", {}),
        ("controller.swap_triggers", True, None, False),
        ("controller.mapped_controller_guid", "0300abcd", 3, ""),
        ("controller.button_name_style", "xbox", 3, "standard"),
        ("controller.button_name_style", "xbox", "ps5", "standard"),
        ("ui.developer_mode", True, "abc", False),
        ("paths.show_paths", False, "abc", True),
        ("network.backend", "nm", 3, "auto"),
        ("network.backend", "nm", "wifi", "auto"),
        ("update_include_prereleases", True, "abc", False),
        ("auto_update_check", False, None, True),
        ("time_sync_server", "ntp.example.com", "  ", "ptbtime1.ptb.de"),
    ],
)
def test_an_imported_station_setting_of_the_wrong_type_reads_as_a_load_reads_it(
    path: str, current: object, raw: object, read_as: object
) -> None:
    from openfollow.web.routes import _apply_import_data

    *section, name = path.split(".")
    station = AppConfig()
    owner = getattr(station, section[0]) if section else station
    setattr(owner, name, current)
    owner.__post_init__()
    assert getattr(owner, name) != read_as

    new = _apply_import_data(station, {section[0]: {name: raw}} if section else {name: raw})

    assert getattr(getattr(new, section[0]) if section else new, name) == read_as


def test_imported_virtual_faders_of_the_wrong_type_read_as_unmapped() -> None:
    from openfollow.configuration import VirtualFadersConfig
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.virtual_faders.faders[0].name = "Iris"

    new = _apply_import_data(current, {"virtual_faders": {"faders": "abc"}})

    assert new.virtual_faders == VirtualFadersConfig()


def test_an_imported_input_that_is_not_running_keeps_its_fields() -> None:
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(
        AppConfig(video_source_type="testpattern"),
        {"video_source_type": "testpattern", "ndi_source_name": "CAM-HOST (Camera 2)", "picam_width": "abc"},
    )

    assert new.ndi_source_name == "CAM-HOST (Camera 2)"
    assert new.picam_width == 1920


def test_apply_import_data_preserves_detection_storage_path() -> None:
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.detection.storage_path = "/mnt/nvme/openfollow/yolo"  # this device's path

    imported = {
        # A path from the exporting machine that would be unwritable here.
        "detection": {"storage_path": "/Users/dev/checkout/.openfollow-storage", "confidence": 0.5},
    }
    new = _apply_import_data(current, imported)

    assert new.detection.storage_path == "/mnt/nvme/openfollow/yolo"  # device path kept
    assert new.detection.confidence == 0.5  # other detection fields still import


@pytest.mark.parametrize("local_pin", ["", "eth_local"])
def test_apply_import_data_preserves_otp_source_iface(local_pin: str) -> None:
    """A blank pin follows the station interface; a foreign one would move this
    station's OTP output onto whatever adapter here shares the other box's name."""
    from openfollow.web.routes import _apply_import_data

    current = AppConfig(network_mode="advanced")
    current.otp_output.source_iface = local_pin

    imported = {"otp_output": {"source_iface": "eth_foreign", "port": 5569}}
    new = _apply_import_data(current, imported)

    assert new.otp_output.source_iface == local_pin
    assert new.otp_output.port == 5569  # other OTP fields still import


def test_export_leaves_out_the_sender_pins() -> None:
    cfg = AppConfig()
    cfg.rttrpm_output.source_iface = "eth1"
    cfg.osc_destinations.destinations[0].source_iface = "eth2"
    d = _config_dict_redacted(cfg)
    assert "source_iface" not in d["rttrpm_output"]
    assert all("source_iface" not in dest for dest in d["osc_destinations"]["destinations"])
    # The rest of each destination still travels.
    assert d["osc_destinations"]["destinations"][0]["host"] == "127.0.0.1"


def test_import_keeps_this_stations_destination_pins_by_id() -> None:
    """Destinations are rebuilt wholesale from the file, so each pin is carried
    over by id: a foreign pin never lands, and a new destination starts blank."""
    from openfollow.configuration import OscDestinationConfig, OscDestinationsConfig
    from openfollow.web.routes import _apply_import_data

    current = AppConfig(network_mode="advanced")
    current.osc_destinations = OscDestinationsConfig(
        destinations=[
            OscDestinationConfig(id="foh", host="198.51.100.20", source_iface="eth1"),
            OscDestinationConfig(id="gone", host="198.51.100.30", source_iface="eth2"),
        ]
    )
    imported = {
        "osc_destinations": {
            "destinations": [
                {"id": "foh", "host": "198.51.100.21", "source_iface": "eth_foreign"},
                {"id": "new", "host": "198.51.100.40", "source_iface": "eth_foreign"},
            ]
        }
    }
    new = _apply_import_data(current, imported)
    assert [(d.id, d.host, d.source_iface) for d in new.osc_destinations.destinations] == [
        ("foh", "198.51.100.21", "eth1"),
        ("new", "198.51.100.40", ""),
    ]


def test_import_keeps_this_stations_rttrpm_pin() -> None:
    from openfollow.web.routes import _apply_import_data

    current = AppConfig(network_mode="advanced")
    current.rttrpm_output.source_iface = "eth1"
    new = _apply_import_data(current, {"rttrpm_output": {"source_iface": "eth_foreign", "port": 36701}})
    assert new.rttrpm_output.source_iface == "eth1"
    assert new.rttrpm_output.port == 36701


def test_restore_defaults_clears_the_sender_pins() -> None:
    """Blank follows the station, whose own pin a reset keeps, so nothing drops
    off the network."""
    from openfollow.web.routes import reset_config_to_defaults

    current = AppConfig(psn_source_iface="eth0")
    current.rttrpm_output.source_iface = "eth1"
    current.osc_destinations.destinations[0].source_iface = "eth2"
    fresh = reset_config_to_defaults(current)
    assert fresh.psn_source_iface == "eth0"
    assert fresh.rttrpm_output.source_iface == ""
    assert fresh.osc_destinations.destinations[0].source_iface == ""


def test_full_config_round_trip_leaves_the_receivers_otp_pin_alone() -> None:
    """What broadcast-all sends a peer: one station's redacted dict, imported by
    another."""
    from openfollow.web.routes import _apply_import_data

    sender = AppConfig()
    sender.otp_output.source_iface = "eth1"
    sender.otp_output.enabled = True
    receiver = AppConfig()

    new = _apply_import_data(receiver, _config_dict_redacted(sender), pushed=True)

    assert new.otp_output.source_iface == ""
    assert new.otp_output.enabled is True


def test_broadcast_all_carries_paths_to_a_peer_that_keeps_its_own_active_flags() -> None:
    """Every station on one stage shares the floor coordinates, so paths are pushed;
    what is active, and whether paths are drawn, stays with each station."""
    from openfollow.configuration import PathConfig, PathPointConfig, PathsConfig
    from openfollow.web.routes import _apply_import_data, _strip_broadcast_excluded

    sender = AppConfig(
        paths=PathsConfig(
            show_paths=False,
            slide_time=1.5,
            paths=[PathConfig(name="cross", active=True, points=[PathPointConfig(0, 0, 0), PathPointConfig(4, 0, 0)])],
        )
    )
    receiver = AppConfig(paths=PathsConfig(paths=[PathConfig(name="cross", active=False)]))

    new = _apply_import_data(receiver, _strip_broadcast_excluded(_config_dict_redacted(sender)), pushed=True)

    assert [p.x for p in new.paths.paths[0].points] == [0.0, 4.0]
    assert new.paths.slide_time == 1.5
    assert new.paths.paths[0].active is False
    assert new.paths.show_paths is True


def test_apply_import_data_preserves_osc_listen_iface() -> None:
    """Device-local like ``psn_source_iface``. An imported pin naming an
    adapter this station does not have would silently drop its OSC multicast
    subscription."""
    from openfollow.web.routes import _apply_import_data

    current = AppConfig(network_mode="advanced")
    current.osc.listen_iface = "eth_local"

    imported = {"osc": {"listen_iface": "eth_foreign", "port": 9001}}
    new = _apply_import_data(current, imported)

    assert new.osc.listen_iface == "eth_local"  # device pin kept
    assert new.osc.port == 9001  # other OSC fields still import


def test_the_video_input_pin_never_leaves_this_station() -> None:
    """It names a NIC on this box: exported, broadcast or imported it would
    move another station's camera onto whatever adapter shares the name."""
    from openfollow.web.routes import _apply_import_data

    cfg = AppConfig(network_mode="advanced", video_source_type="srt", video_input_iface="eth1")
    assert "video_input_iface" not in _config_dict_redacted(cfg)
    scrubbed = strip_device_local_fields(
        "video_source", {"srt_host": "srt://192.0.2.20:5000", "video_input_iface": "eth1"}
    )
    assert scrubbed == {"srt_host": "srt://192.0.2.20:5000"}

    new = _apply_import_data(cfg, {"video_source_type": "srt", "video_input_iface": "eth9"})
    assert new.video_input_iface == "eth1"


def test_apply_import_data_preserves_testpattern_selected_media() -> None:
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.testpattern_selected_media = "0123456789abcdef"  # this device's gallery item

    imported = {
        # A selection from another station whose media files don't exist here.
        "testpattern_selected_media": "fedcba9876543210",
        "video_source_type": "testpattern",
    }
    new = _apply_import_data(current, imported)

    assert new.testpattern_selected_media == "0123456789abcdef"  # device selection kept


def test_apply_import_data_applies_every_section(monkeypatch) -> None:
    """Video source, outputs and detection off->on all apply from one import."""
    from openfollow.web.routes import _apply_import_data

    monkeypatch.setattr(inputs_module, "get_available_input_ids", lambda: ["rtsp", "srt"])
    monkeypatch.setattr(inputs_module, "get_input_class", lambda _id: None)

    current = AppConfig(video_source_type="rtsp")
    current.otp_output.enabled = False
    current.detection.enabled = False

    imported = {
        "video_source_type": "srt",
        "otp_output": {"enabled": True},
        "detection": {"enabled": True},  # – off→on now live
        "camera": {"pos_x": 42.0},
    }
    new = _apply_import_data(current, imported)

    assert new.video_source_type == "srt"  # applied
    assert new.detection.enabled is True  # applied
    assert new.otp_output.enabled is True  # applied
    assert new.camera.pos_x == pytest.approx(42.0)  # applied


def test_apply_import_data_replaces_trigger_zones_list() -> None:
    from openfollow.configuration import TriggerZoneConfig
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.trigger_zones.zones = [
        TriggerZoneConfig(name="Old A"),
        TriggerZoneConfig(name="Old B"),
    ]
    imported = {
        "trigger_zones": {
            "enabled": True,
            "zones": [
                {"name": "New 1", "vertices": [[0, 0], [1, 1]]},
                {"name": "New 2"},
                "not-a-dict",  # must be skipped silently
            ],
        },
    }
    new = _apply_import_data(current, imported)

    assert new.trigger_zones.enabled is True
    assert [z.name for z in new.trigger_zones.zones] == ["New 1", "New 2"]
    assert new.trigger_zones.zones[0].vertices == [[0.0, 0.0], [1.0, 1.0]]


def test_apply_import_data_round_trips_osc_transmitters_and_destinations() -> None:
    """Destinations + transmitters + zones travel through the config file so a
    ``destination_id`` and its target arrive together with references intact."""
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    imported = {
        "osc_destinations": {
            "destinations": [
                {"id": "console", "name": "Console", "host": "10.0.0.9", "port": 8000},
            ],
        },
        "osc_transmitters": {
            "transmitters": [
                {"id": "row1", "name": "Cue", "destination_id": "console"},
            ],
        },
        "trigger_zones": {
            "zones": [{"name": "Z", "destination_id": "console"}],
        },
    }
    new = _apply_import_data(current, imported)

    dests = new.osc_destinations.destinations
    assert any(d.id == "console" and d.host == "10.0.0.9" for d in dests)
    rows = new.osc_transmitters.transmitters
    assert rows[0].destination_id == "console"
    assert new.trigger_zones.zones[0].destination_id == "console"
    # The reference resolves on the importing device.
    assert new.osc_destinations.get(rows[0].destination_id) is not None


def test_strip_broadcast_excluded_drops_routing_sections() -> None:
    """OSC destinations / transmitters / zones export via file but are never
    real-time shared – the broadcast body omits them."""
    from openfollow.web.routes import _config_dict_redacted, _strip_broadcast_excluded

    full = _config_dict_redacted(AppConfig())
    # Sanity: the full export dict carries them.
    assert "osc_destinations" in full
    assert "osc_transmitters" in full
    assert "trigger_zones" in full

    broadcast = _strip_broadcast_excluded(full)
    assert "osc_destinations" not in broadcast
    assert "osc_transmitters" not in broadcast
    assert "trigger_zones" not in broadcast
    # A non-excluded section still travels.
    assert "camera" in broadcast


def test_apply_osc_destination_fields_coerces_and_normalises() -> None:
    from openfollow.configuration import OscDestinationConfig
    from openfollow.web.routes import _apply_osc_destination_fields

    dest = OscDestinationConfig(id="d1")
    _apply_osc_destination_fields(
        dest,
        {
            "name": "  Console  ",
            "host": "  10.0.0.5  ",
            "port": "70000",  # clamps to 65535
            "protocol": "tcp",
            "framing": "carrier-pigeon",  # snaps back to slip
        },
    )
    assert dest.name == "Console"
    assert dest.host == "10.0.0.5"
    assert dest.port == 65535
    assert dest.protocol == "tcp"
    assert dest.framing == "slip"
    # id is preserved (not minted).
    assert dest.id == "d1"


def test_apply_import_data_window_dims_and_pin_pass_through() -> None:
    """window_width/window_height are top-level fields not covered by any
    section parser – the importer has its own branch for them. web_pin is
    device-local and preserved across import (not overwritten)."""
    from openfollow.web.routes import _apply_import_data

    current = AppConfig(web_pin="4242")
    imported = {
        "window_width": "1920",
        "window_height": "1080",
        "web_pin": "9999",
    }
    new = _apply_import_data(current, imported)

    assert new.window_width == 1920
    assert new.window_height == 1080
    # Imported web_pin is ignored; this station keeps its own PIN.
    assert new.web_pin == "4242"


def test_an_imported_known_list_without_a_features_list_leaves_this_stations_alone() -> None:
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.ui.shown_features = ["zones"]

    new = _apply_import_data(current, {"ui": {"known_features": ["zones"], "unit_system": "imperial"}})

    assert (new.ui.shown_features, new.ui.unit_system) == (["zones"], "imperial")


@pytest.mark.parametrize("section", ["controller", "mouse3d"])
@pytest.mark.parametrize(
    ("exported", "imported"),
    [("log", "log"), ("square", "square"), ("quadratic", "square"), ("logarithmic", "linear"), ("s-law", "linear")],
)
def test_an_import_reads_the_curve_names_of_older_exports(section: str, exported: str, imported: str) -> None:
    from openfollow.web.routes import _apply_import_data

    payload = json.loads(json.dumps(_config_dict_redacted(AppConfig())))
    payload[section]["curve"] = exported
    assert getattr(_apply_import_data(AppConfig(), payload), section).curve == imported


def test_a_feature_switched_off_stays_off_through_export_and_import() -> None:
    from openfollow.web.routes import _apply_import_data

    source = AppConfig()
    source.ui.shown_features = ["zones"]
    payload = json.loads(json.dumps(_config_dict_redacted(source)))

    assert _apply_import_data(AppConfig(), payload).ui.shown_features == ["zones"]


def test_apply_import_data_applies_ui_section() -> None:
    """The exported ``[ui]`` block (unit_system + shown_features) round-trips on import."""
    from openfollow.configuration import FEATURE_KEYS
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    imported = {
        "ui": {"shown_features": ["paths", "zones"], "known_features": list(FEATURE_KEYS), "unit_system": "imperial"}
    }
    new = _apply_import_data(current, imported)

    assert new.ui.shown_features == ["zones", "paths"]
    assert new.ui.unit_system == "imperial"


def test_apply_import_data_drops_an_unknown_feature_key_and_applies_the_lens() -> None:
    """An imported feature list with an unknown key keeps the known ones; the lens applies."""
    from openfollow.configuration import effective_lens
    from openfollow.web.routes import _apply_import_data

    imported = {
        "camera": {"lens_k1": -0.2, "lens_k2": 0.05, "lens_cx": 0.03, "lens_cy": -0.01},
        "ui": {"shown_features": ["zones", "lens_distortion", "psn_input"]},
    }
    new = _apply_import_data(AppConfig(), imported)

    # Written before the OTP and Output prediction rows, so both read as on.
    assert new.ui.shown_features == ["zones", "psn_input", "otp", "output_prediction", "recording"]
    assert effective_lens(new) == pytest.approx((-0.2, 0.05, 0.03, -0.01))


@pytest.mark.parametrize("path", ["section", "import"])
def test_camera_sensor_and_focal_keys_are_dropped(path: str) -> None:
    """A POST /section/camera or an import that still carries the two keys applies like one without them."""
    from openfollow.web.routes import _apply_import_data

    camera = {"fov": "52.5", "pos_z": "7.0"}

    def apply(data: dict[str, str]) -> AppConfig:
        if path == "import":
            return _apply_import_data(AppConfig(), {"camera": data})
        cfg = AppConfig()
        assert apply_section_data(cfg, "camera", data) is True
        return cfg

    assert apply({**camera, "sensor_width_mm": "6.17", "focal_length_mm": "4.0"}) == apply(camera)


def test_apply_import_data_ui_round_trips_through_export_dict() -> None:
    """End-to-end: the export payload of a configured device imports cleanly
    on a default device, carrying the ``ui`` preferences across."""
    from openfollow.web.routes import _apply_import_data

    source = AppConfig()
    source.ui.shown_features = ["detection", "touch_remote"]
    source.ui.unit_system = "imperial"

    new = _apply_import_data(AppConfig(), _config_dict_redacted(source))

    assert new.ui.shown_features == ["detection", "touch_remote"]
    assert new.ui.unit_system == "imperial"


@pytest.mark.parametrize(
    "ui_payload",
    [
        {"shown_features": "garbage", "unit_system": "furlongs"},
        {"shown_features": None, "unit_system": None},
        {"shown_features": 1234, "unit_system": 5678},
    ],
)
def test_apply_import_data_ui_section_bad_values_reset_to_defaults(
    ui_payload,  # noqa: ANN001
) -> None:
    """A present-but-invalid ``ui`` field coerces to the *declared* defaults
    via __post_init__ – exactly like a TOML load. Starting from non-default ui
    values proves the importer does NOT silently preserve the current setting
    when the imported value is bad."""
    from openfollow.configuration import DEFAULT_SHOWN_FEATURES
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.ui.unit_system = "imperial"
    current.ui.shown_features = ["paths"]

    new = _apply_import_data(current, {"ui": ui_payload})

    assert new.ui.shown_features == list(DEFAULT_SHOWN_FEATURES)
    assert new.ui.unit_system == "metric"


def test_apply_import_data_ui_section_absent_field_preserves_current() -> None:
    """A field omitted from the ``ui`` payload preserves the device's current
    value; only fields actually present are applied."""
    from openfollow.web.routes import _apply_import_data

    def _current() -> AppConfig:
        cfg = AppConfig()
        cfg.ui.unit_system = "imperial"
        cfg.ui.shown_features = ["paths"]
        return cfg

    new = _apply_import_data(_current(), {"ui": {"unit_system": "metric"}})
    assert new.ui.unit_system == "metric"
    assert new.ui.shown_features == ["paths"]

    new = _apply_import_data(_current(), {"ui": {"shown_features": [], "known_features": ["otp"]}})
    assert new.ui.shown_features == ["zones", "midi", "psn_input", "output_prediction", "recording"]
    assert new.ui.unit_system == "imperial"


@pytest.mark.parametrize(
    ("ui_payload", "expected"),
    [
        ({"show_experimental_features": True}, "all"),
        ({"show_experimental_features": "on"}, "all"),
        ({"show_experimental_features": False}, ["paths"]),
        (
            {"show_experimental_features": True, "shown_features": ["midi"]},
            ["midi", "otp", "output_prediction", "recording"],
        ),
    ],
)
def test_apply_import_data_migrates_an_older_station_s_experimental_flag(ui_payload, expected) -> None:  # noqa: ANN001
    """An older station exports ``show_experimental_features``: true turns every offered feature on, false
    keeps this station's list, and a ``shown_features`` beside it wins."""
    from openfollow.configuration import OFFERED_FEATURES
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.ui.shown_features = ["paths"]
    new = _apply_import_data(current, {"ui": ui_payload})
    assert new.ui.shown_features == (list(OFFERED_FEATURES) if expected == "all" else expected)


def test_apply_import_data_non_dict_ui_section_preserves_current() -> None:
    """A malformed non-dict ``ui`` block is skipped entirely, leaving the
    device's current ui preferences untouched (not reset to defaults)."""
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.ui.unit_system = "imperial"
    current.ui.shown_features = ["paths"]

    new = _apply_import_data(current, {"ui": "not-a-dict"})

    assert new.ui.unit_system == "imperial"
    assert new.ui.shown_features == ["paths"]


# ---------------------------------------------------------------------------
# reset_config_to_defaults
# ---------------------------------------------------------------------------

# One distinctive value per preserved field. ``test_device_identity_fields_are_all_covered``
# pins this list against ``_DEVICE_IDENTITY_FIELDS`` so a new entry can't ship untested.
_DEVICE_IDENTITY_SAMPLES = [
    ("psn_source_iface", "eth0"),
    ("web_pin", "4821"),
    ("web_port", 8080),
    ("web_bind", "0.0.0.0"),
    ("web_bind_iface", "eth1"),
    ("station_fqdn", "of-1.stage.example.com"),
    ("network_mode", "advanced"),
    ("station_id", "f0e1d2c3b4a59687f0e1d2c3b4a59687"),
    ("markers_catalog_path", "/mnt/nvme/openfollow/markers.toml"),
    ("testpattern_selected_media", "0123456789abcdef"),
    ("detection.storage_path", "/mnt/nvme/openfollow/yolo"),
    ("controller.slot_pins", [SlotPinConfig(slot=2, key="usb:platform/xhci-hcd.1:1.4", label="Pad")]),
    ("controller.slot_markers", [SlotMarkerConfig(slot=2, marker=5)]),
    ("display.operator_screen", "cairo"),
]


def _set_path(cfg: AppConfig, path: str, value: object) -> None:
    parent, _, name = path.rpartition(".")
    setattr(getattr(cfg, parent) if parent else cfg, name, value)


def _get_path(cfg: AppConfig, path: str) -> object:
    parent, _, name = path.rpartition(".")
    return getattr(getattr(cfg, parent) if parent else cfg, name)


def test_device_identity_fields_are_all_covered() -> None:
    from openfollow.web.routes import _DEVICE_IDENTITY_FIELDS

    assert [path for path, _ in _DEVICE_IDENTITY_SAMPLES] == list(_DEVICE_IDENTITY_FIELDS)


def test_reset_config_to_defaults_returns_every_section_to_default() -> None:
    """A reset leaves nothing but the device-identity fields off the defaults."""
    from openfollow.web.routes import _DEVICE_IDENTITY_FIELDS, reset_config_to_defaults

    configured = AppConfig()
    configured.video_source_type = "srt"
    configured.window_width = 3840
    configured.controlled_marker_ids = [1, 2]
    configured.viewer_marker_ids = [1, 2, 3]
    configured.parked_marker_ids = [2]
    configured.marker_move_speeds = {1: 2.5}
    configured.auto_update_check = False
    configured.camera.pos_x = 9.5
    configured.grid.width = 42.0
    configured.marker.move_speed = 2.75
    configured.controller.deadzone = 0.4
    configured.detection.enabled = True
    configured.osc.port = 9999
    configured.trigger_zones.enabled = True
    configured.otp_output.enabled = True
    configured.ui.unit_system = "imperial"
    for path, value in _DEVICE_IDENTITY_SAMPLES:
        _set_path(configured, path, value)

    restored = asdict(reset_config_to_defaults(configured))
    defaults = asdict(AppConfig())
    for path in _DEVICE_IDENTITY_FIELDS:
        parent, _, name = path.rpartition(".")
        (restored[parent] if parent else restored).pop(name)
        (defaults[parent] if parent else defaults).pop(name)
    # The station name follows the preserved id, not the bare default – see below.
    restored.pop("psn_system_name")
    defaults.pop("psn_system_name")

    assert restored == defaults


@pytest.mark.parametrize("path,value", _DEVICE_IDENTITY_SAMPLES)
def test_reset_config_to_defaults_keeps_device_identity(path: str, value: object) -> None:
    from openfollow.web.routes import reset_config_to_defaults

    configured = AppConfig()
    _set_path(configured, path, value)
    assert _get_path(AppConfig(), path) != value, "sample must differ from the default"

    assert _get_path(reset_config_to_defaults(configured), path) == value


def test_reset_config_to_defaults_names_the_station_from_its_preserved_id() -> None:
    """The name a first run seeds, not the bare default that a later restart
    would silently replace."""
    from openfollow.marker_catalog import derive_station_name
    from openfollow.web.routes import reset_config_to_defaults

    configured = AppConfig()
    configured.station_id = "f0e1d2c3b4a59687f0e1d2c3b4a59687"
    configured.psn_system_name = "Front of House"

    restored = reset_config_to_defaults(configured)

    assert restored.psn_system_name == derive_station_name(configured.station_id)
    assert restored.psn_system_name != configured.psn_system_name


def test_reset_config_to_defaults_falls_back_to_the_plain_name_without_an_id() -> None:
    from openfollow.web.routes import reset_config_to_defaults

    # ``station_id`` is blank until the first run mints one.
    assert reset_config_to_defaults(AppConfig()).psn_system_name == AppConfig().psn_system_name


def test_reset_config_to_defaults_leaves_the_source_config_alone() -> None:
    from openfollow.web.routes import reset_config_to_defaults

    configured = AppConfig()
    configured.camera.pos_x = 9.5

    reset_config_to_defaults(configured)

    assert configured.camera.pos_x == 9.5


# ---------------------------------------------------------------------------
# _as_bool / _as_positive_int helpers – full branch coverage
# ---------------------------------------------------------------------------


def test_as_bool_accepts_literal_bool() -> None:
    from openfollow.web.routes import _as_bool

    assert _as_bool(True, False) is True
    assert _as_bool(False, True) is False


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("Yes", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("NO", False),
        ("off", False),
    ],
)
def test_as_bool_parses_truthy_and_falsy_strings(text: str, expected: bool) -> None:
    from openfollow.web.routes import _as_bool

    assert _as_bool(text, not expected) is expected


def test_as_bool_unknown_string_returns_default() -> None:
    from openfollow.web.routes import _as_bool

    assert _as_bool("maybe", True) is True
    assert _as_bool("maybe", False) is False


def test_as_bool_falls_back_to_default_for_other_types() -> None:
    """_as_bool accepts only real bool and recognized string forms; other types fall back to default."""
    from openfollow.web.routes import _as_bool

    # Ints, lists, dicts, None – none of these are accepted; the field's
    # declared default wins regardless of the value's "truthiness".
    assert _as_bool(0, True) is True
    assert _as_bool(0, False) is False
    assert _as_bool(2, True) is True
    assert _as_bool(2, False) is False
    assert _as_bool([], True) is True
    assert _as_bool([0], False) is False
    assert _as_bool({}, True) is True
    assert _as_bool({"k": 1}, False) is False
    assert _as_bool(None, True) is True
    assert _as_bool(None, False) is False


def test_as_positive_int_clamps_zero_and_negative_to_one() -> None:
    from openfollow.web.routes import _as_positive_int

    assert _as_positive_int(0, 5) == 1
    assert _as_positive_int(-3, 5) == 1
    assert _as_positive_int("bogus", 5) == 5  # falls back to default first
    # 0 as default is also clamped up – a divide-by-zero could happen otherwise.
    assert _as_positive_int("bogus", 0) == 1


# ---------------------------------------------------------------------------
# _peer_auth_headers
# ---------------------------------------------------------------------------


def test_peer_auth_headers_returns_empty_when_pin_empty() -> None:
    from openfollow.web.routes import _peer_auth_headers

    # No PIN configured -> unsigned requests; don't add spurious headers.
    assert _peer_auth_headers("", "POST", "/api/x", b"{}") == {}


def test_peer_auth_headers_includes_signature_and_timestamp_when_pin_set() -> None:
    from openfollow.web import peer_auth
    from openfollow.web.routes import _peer_auth_headers

    headers = _peer_auth_headers("sekret", "POST", "/api/config/camera", b"{}")
    assert peer_auth.TIMESTAMP_HEADER in headers
    assert peer_auth.SIGNATURE_HEADER in headers
    # Signature must be deterministic given same pin+body+path+method+timestamp,
    # so verify matches.
    ts = int(headers[peer_auth.TIMESTAMP_HEADER])
    sig = headers[peer_auth.SIGNATURE_HEADER]
    assert (
        peer_auth.verify(
            "sekret",
            "POST",
            "/api/config/camera",
            b"{}",
            str(ts),
            sig,
        )
        is True
    )


# ---------------------------------------------------------------------------
# _send_config_to_peer / _send_config_import_to_peer SSRF guards
# ---------------------------------------------------------------------------


def test_send_config_to_peer_refuses_public_ip(caplog) -> None:
    from openfollow.web.routes import _send_config_to_peer

    with caplog.at_level("WARNING", logger="openfollow.web.routes"):
        assert _send_config_to_peer("8.8.8.8", 80, "camera", {}, pin="", expected_port=80, sender="Stage Left") is False
    assert any("non-private" in r.message for r in caplog.records)


def test_send_config_import_to_peer_refuses_public_ip(caplog) -> None:
    from openfollow.web.routes import _send_config_import_to_peer

    with caplog.at_level("WARNING", logger="openfollow.web.routes"):
        assert _send_config_import_to_peer("1.1.1.1", 80, {}, pin="", expected_port=80, sender="Stage Left") is False
    assert any("non-private" in r.message for r in caplog.records)


def test_send_config_to_peer_posts_on_private_ip(monkeypatch) -> None:
    import openfollow.web.routes as routes_mod
    from openfollow.web.routes import _send_config_to_peer

    captured: dict[str, object] = {}

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["body"] = req.data
        return _FakeResp()

    monkeypatch.setattr(routes_mod.urllib.request, "urlopen", _fake_urlopen)

    ok = _send_config_to_peer(
        "10.0.0.5", 8080, "camera", {"pos_x": 1.5}, pin="", expected_port=8080, sender="Stage Left"
    )
    assert ok is True
    assert captured["url"] == "http://10.0.0.5:8080/api/config/camera?from=Stage%20Left"
    assert captured["method"] == "POST"
    assert b'"pos_x": 1.5' in captured["body"]  # type: ignore[operator]


def test_send_config_to_peer_returns_false_on_urlerror(monkeypatch) -> None:
    import urllib.error

    import openfollow.web.routes as routes_mod
    from openfollow.web.routes import _send_config_to_peer

    def _fail(req, timeout):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(routes_mod.urllib.request, "urlopen", _fail)

    assert _send_config_to_peer("10.0.0.5", 80, "camera", {}, pin="", expected_port=80, sender="Stage Left") is False


def _peer_answering(monkeypatch, status: int, body: bytes) -> None:
    import io
    import urllib.error

    import openfollow.web.routes as routes_mod

    def _answer(req, timeout):
        raise urllib.error.HTTPError(req.full_url, status, "refused", {}, io.BytesIO(body))  # type: ignore[arg-type]

    monkeypatch.setattr(routes_mod.urllib.request, "urlopen", _answer)


_PEER_REASON = {"error": "The settings file on this station is empty", "action": "Restart OpenFollow."}


@pytest.mark.parametrize("send", ["section", "import"])
def test_a_peer_that_said_why_it_did_not_apply_is_reported_with_its_reason(monkeypatch, send: str) -> None:
    from openfollow.web.discovery import PeerInfo
    from openfollow.web.routes import _broadcast_to_peers, _send_config_import_to_peer, _send_config_to_peer

    _peer_answering(monkeypatch, 409, json.dumps(_PEER_REASON).encode())
    peer = PeerInfo(name="Stage Right", ip="10.0.0.5", web_port=80, version="", last_seen=0.0)

    def _send(p: PeerInfo) -> bool:
        if send == "section":
            return _send_config_to_peer(p.ip, p.web_port, "grid", {}, expected_port=80, sender="Stage Left")
        return _send_config_import_to_peer(p.ip, p.web_port, {}, expected_port=80, sender="Stage Left")

    results = _broadcast_to_peers([peer], _send, 5.0)

    assert results == [
        {
            "name": "Stage Right",
            "ip": "10.0.0.5",
            "success": False,
            "reason": "The settings file on this station is empty. Restart OpenFollow.",
        }
    ]


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        (
            "empty-restorable",
            "its settings file is empty; restart it to restore the settings from its latest backup copy",
        ),
        ("empty", "its settings file is empty; restart it to start again with default settings"),
        (
            "unreadable",
            "its settings file could not be read; import a settings file or restore a backup there to replace it",
        ),
    ],
)
def test_a_peer_s_settings_file_is_named_as_its_own_not_the_sender_s(monkeypatch, kind: str, reason: str) -> None:
    from openfollow.web.routes import _PeerRefused, _send_config_to_peer

    answer = {
        "error": "The settings file on this station is empty",
        "action": "Restart OpenFollow.",
        "settings_file": kind,
    }
    _peer_answering(monkeypatch, 409, json.dumps(answer).encode())

    with pytest.raises(_PeerRefused) as refused:
        _send_config_to_peer("10.0.0.5", 80, "grid", {}, expected_port=80, sender="Stage Left")

    assert str(refused.value) == reason


@pytest.mark.parametrize("body", [b"", b"<html>no</html>", b"[1]", b'{"error": ""}', b'{"error": 3}'])
def test_a_peer_answer_without_a_reason_is_only_a_failure(monkeypatch, body: bytes) -> None:
    from openfollow.web.routes import _send_config_to_peer

    _peer_answering(monkeypatch, 500, body)

    assert _send_config_to_peer("10.0.0.5", 80, "grid", {}, expected_port=80, sender="Stage Left") is False


def test_a_peer_reason_without_a_usable_action_is_the_reason_alone(monkeypatch) -> None:
    from openfollow.web.routes import _PeerRefused, _send_config_to_peer

    _peer_answering(monkeypatch, 409, b'{"error": "Bad", "action": 7}')

    with pytest.raises(_PeerRefused, match=r"^Bad\.$"):
        _send_config_to_peer("10.0.0.5", 80, "grid", {}, expected_port=80, sender="Stage Left")


def test_send_config_import_to_peer_returns_false_on_timeout(monkeypatch) -> None:
    import openfollow.web.routes as routes_mod
    from openfollow.web.routes import _send_config_import_to_peer

    def _timeout(req, timeout):
        raise TimeoutError("socket timed out")

    monkeypatch.setattr(routes_mod.urllib.request, "urlopen", _timeout)

    assert _send_config_import_to_peer("10.0.0.5", 80, {}, pin="", expected_port=80, sender="Stage Left") is False


# ---------------------------------------------------------------------------
# _detection_export_script – source-checkout / packaged probe
# ---------------------------------------------------------------------------


def test_detection_export_script_found_in_source_checkout() -> None:
    from openfollow.web.routes import _detection_export_script

    # The dev loop runs from a source checkout, so the script resolves to the
    # repo's scripts/export_onnx.py.
    script = _detection_export_script()
    assert script is not None
    assert script.name == "export_onnx.py"
    assert script.is_file()


def test_detection_export_script_falls_back_to_packaged_path(monkeypatch, tmp_path) -> None:
    """When no pyproject is reachable (a packaged install), the helper finds the
    .deb's /usr/share/openfollow/scripts/export_onnx.py."""
    from openfollow.web import routes as routes_mod

    packaged = tmp_path / "export_onnx.py"
    packaged.write_text("# stub")

    # No pyproject ancestor: point __file__ resolution at a parentless fake.
    class _NoPyproject:
        def resolve(self):
            return self

        @property
        def parents(self):
            return []

    monkeypatch.setattr(routes_mod, "Path", lambda *_a, **_kw: _NoPyproject())
    monkeypatch.setattr(routes_mod, "_PACKAGED_EXPORT_SCRIPT", packaged)
    assert routes_mod._detection_export_script() == packaged


def test_detection_export_script_none_when_unreachable(monkeypatch, tmp_path) -> None:
    from openfollow.web import routes as routes_mod

    class _NoPyproject:
        def resolve(self):
            return self

        @property
        def parents(self):
            return []

    monkeypatch.setattr(routes_mod, "Path", lambda *_a, **_kw: _NoPyproject())
    monkeypatch.setattr(routes_mod, "_PACKAGED_EXPORT_SCRIPT", tmp_path / "missing.py")
    assert routes_mod._detection_export_script() is None


# ---------------------------------------------------------------------------
# _build_export_argv – frozen-bundle vs source/appliance invocation
# ---------------------------------------------------------------------------


def test_build_export_argv_source_runs_export_script(monkeypatch, tmp_path) -> None:
    """Non-frozen: run export_onnx.py with the venv interpreter."""
    from pathlib import Path

    from openfollow.web import routes as routes_mod

    monkeypatch.delattr(routes_mod.sys, "frozen", raising=False)
    script = tmp_path / "export_onnx.py"
    monkeypatch.setattr(routes_mod, "_detection_export_script", lambda: script)
    monkeypatch.setattr(routes_mod.sys, "executable", "/venv/bin/python")

    argv = routes_mod._build_export_argv("yolov8n.pt", 320, 17, Path("/store/models"))

    assert argv == [
        "/venv/bin/python",
        str(script),
        "yolov8n.pt",
        "--imgsz",
        "320",
        "--opset",
        "17",
        "--output-dir",
        "/store/models",
    ]


def test_build_export_argv_none_when_script_unreachable(monkeypatch, tmp_path) -> None:
    """Non-frozen with no script on disk: caller surfaces 'not found'."""
    from pathlib import Path

    from openfollow.web import routes as routes_mod

    monkeypatch.delattr(routes_mod.sys, "frozen", raising=False)
    monkeypatch.setattr(routes_mod, "_detection_export_script", lambda: None)

    assert routes_mod._build_export_argv("yolov8n.pt", 320, 17, Path("/store/models")) is None


def test_build_export_argv_frozen_reexecs_app(monkeypatch, tmp_path) -> None:
    """Frozen bundle: re-exec the app binary in --export mode, no script on disk."""
    from pathlib import Path

    from openfollow.web import routes as routes_mod

    monkeypatch.setattr(routes_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(routes_mod.sys, "executable", "/Applications/OpenFollow.app/Contents/MacOS/OpenFollow")

    # Must not consult the on-disk script in frozen mode.
    def _fail() -> None:
        raise AssertionError("frozen export must not probe for export_onnx.py on disk")

    monkeypatch.setattr(routes_mod, "_detection_export_script", _fail)

    argv = routes_mod._build_export_argv("yolo11n.pt", 640, 19, Path("/store/models"))

    assert argv == [
        "/Applications/OpenFollow.app/Contents/MacOS/OpenFollow",
        "--export",
        "yolo11n.pt",
        "--imgsz",
        "640",
        "--opset",
        "19",
        "--output-dir",
        "/store/models",
    ]


# ---------------------------------------------------------------------------
# _get_detection_missing_deps – graceful fallbacks
# ---------------------------------------------------------------------------


def test_get_detection_missing_deps_maps_cv2_to_opencv_python(monkeypatch) -> None:
    from openfollow.web import routes as routes_mod

    def _raise_cv2(_cfg):
        raise ModuleNotFoundError("No module named 'cv2'", name="cv2")

    monkeypatch.setattr(
        "openfollow.video.detection.check_detection_dependencies",
        _raise_cv2,
    )
    missing = routes_mod._get_detection_missing_deps(config=None)
    assert missing == ["opencv-python"]


def test_get_detection_missing_deps_passes_through_other_module_names(
    monkeypatch,
) -> None:
    from openfollow.web import routes as routes_mod

    def _raise_onnx(_cfg):
        raise ModuleNotFoundError(
            "No module named 'onnxruntime'",
            name="onnxruntime",
        )

    monkeypatch.setattr(
        "openfollow.video.detection.check_detection_dependencies",
        _raise_onnx,
    )
    missing = routes_mod._get_detection_missing_deps(config=None)
    assert missing == ["onnxruntime"]


def test_get_detection_missing_deps_falls_back_on_unexpected_failure(
    monkeypatch,
) -> None:
    from openfollow.web import routes as routes_mod

    def _explode(_cfg):
        raise RuntimeError("probe crashed")

    monkeypatch.setattr(
        "openfollow.video.detection.check_detection_dependencies",
        _explode,
    )
    missing = routes_mod._get_detection_missing_deps(config=None)
    assert missing == ["detection dependencies unavailable"]


# ---------------------------------------------------------------------------
# _get_detection_extras_status – conditional install/uninstall buttons
# ---------------------------------------------------------------------------


def _stub_find_spec(monkeypatch, *, present: set[str]) -> None:
    """Replace ``importlib.util.find_spec`` so the helper only sees
    the modules in ``present`` as installed. Tests inject this so
    they don't depend on whichever extras happen to be on the host."""
    from openfollow.web import routes as routes_mod

    def _fake(name: str):
        return object() if name in present else None

    monkeypatch.setattr(routes_mod.importlib.util, "find_spec", _fake)


def test_get_detection_extras_status_installed(monkeypatch) -> None:
    """Happy path: the backend installed → the extra reports True so the
    template renders an Uninstall button."""
    from openfollow.web import routes as routes_mod

    _stub_find_spec(monkeypatch, present={"onnxruntime"})
    assert routes_mod._get_detection_extras_status() == {"detection": True, "export": False}


def test_get_detection_extras_status_not_installed(monkeypatch) -> None:
    from openfollow.web import routes as routes_mod

    _stub_find_spec(monkeypatch, present=set())
    assert routes_mod._get_detection_extras_status() == {"detection": False, "export": False}


def test_get_detection_extras_status_export_installed(monkeypatch) -> None:
    """The optional export toolchain reports independently of the backend."""
    from openfollow.web import routes as routes_mod

    _stub_find_spec(monkeypatch, present={"ultralytics"})
    assert routes_mod._get_detection_extras_status() == {"detection": False, "export": True}


# ---------------------------------------------------------------------------
# _available_models – Model dropdown filter
# ---------------------------------------------------------------------------


def test_available_models_marks_entries_available_when_installed(monkeypatch, tmp_path) -> None:
    """With a blank storage path, availability tracks <cwd>/yolo/models."""
    from openfollow.web import routes as routes_mod

    monkeypatch.setattr(os.path, "ismount", lambda _p: False)  # no NVMe
    monkeypatch.chdir(tmp_path)
    models = tmp_path / "yolo" / "models"
    models.mkdir(parents=True)
    (models / "yolov8n.onnx").write_bytes(b"stub")
    (models / "yolo11s.onnx").write_bytes(b"stub")

    rows = routes_mod._available_models(
        {"detection": True},
        saved_value="yolov8n.onnx",
    )
    by_value = {value: avail for value, _label, avail in rows}
    assert by_value["yolov8n.onnx"] is True
    assert by_value["yolo11s.onnx"] is True
    # A catalogue model not on disk stays unavailable.
    assert by_value["yolo11x.onnx"] is False


def test_available_models_empty_storage_requires_file_on_disk(monkeypatch, tmp_path) -> None:
    """Blank storage + installed extra must NOT report a missing model available.

    A blank ``storage_path`` resolves to ``<cwd>/yolo`` (no NVMe); a model that
    exists nowhere on disk must render unavailable instead of trusting the
    installed extra alone.
    """
    from openfollow.web import routes as routes_mod

    monkeypatch.setattr(os.path, "ismount", lambda _p: False)  # no NVMe
    monkeypatch.chdir(tmp_path)  # no models dir present
    rows = routes_mod._available_models(
        {"detection": True},
        saved_value="yolo11m.onnx",
        storage_path="",
    )
    by_value = {value: avail for value, _label, avail in rows}
    assert by_value["yolo11m.onnx"] is False
    assert all(avail is False for avail in by_value.values())


def test_available_models_marks_entries_unavailable_when_not_installed() -> None:
    from openfollow.web import routes as routes_mod

    rows = routes_mod._available_models(
        {"detection": False},
        saved_value="yolov8n.onnx",
    )
    by_value = {value: avail for value, _label, avail in rows}
    assert all(avail is False for avail in by_value.values())


def test_available_models_surfaces_saved_value_outside_catalogue(monkeypatch, tmp_path) -> None:
    """A saved uncatalogued model that ISN'T on disk is preserved as a leading
    entry so saving the form doesn't silently drop the operator's value."""
    from openfollow.web import routes as routes_mod

    monkeypatch.setattr(os.path, "ismount", lambda _p: False)  # no NVMe
    monkeypatch.chdir(tmp_path)  # <cwd>/yolo/models absent -> nothing on disk

    rows = routes_mod._available_models(
        {"detection": True},
        saved_value="my-custom.onnx",
    )
    # Custom entry comes first so it's the natural ``selected`` candidate.
    assert rows[0][0] == "my-custom.onnx"
    assert rows[0][2] is False  # not on disk -> not selectable, but preserved


def test_available_models_does_not_duplicate_catalogue_entry() -> None:
    from openfollow.web import routes as routes_mod

    rows = routes_mod._available_models(
        {"detection": True},
        saved_value="yolov8n.onnx",
    )
    values = [value for value, _label, _avail in rows]
    assert values.count("yolov8n.onnx") == 1


def test_available_models_gates_catalogue_on_disk_presence(tmp_path) -> None:
    """With a storage path set, only models present on disk are selectable."""
    from openfollow.web import routes as routes_mod

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "yolo11m.onnx").write_bytes(b"stub")

    rows = routes_mod._available_models(
        {"detection": True},
        saved_value="yolo11m.onnx",
        storage_path=str(tmp_path),
    )
    by_value = {value: avail for value, _label, avail in rows}
    # On disk -> selectable.
    assert by_value["yolo11m.onnx"] is True
    # Catalogued but absent -> rendered disabled.
    assert by_value["yolov8n.onnx"] is False
    assert by_value["yolo11x.onnx"] is False


def test_available_models_surfaces_uncatalogued_disk_model(tmp_path) -> None:
    """A custom ``.onnx`` on disk shows up by filename and is selectable."""
    from openfollow.web import routes as routes_mod

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "my-custom.onnx").write_bytes(b"stub")

    rows = routes_mod._available_models(
        {"detection": True},
        saved_value="yolo11s.onnx",
        storage_path=str(tmp_path),
    )
    by_value = {value: (label, avail) for value, label, avail in rows}
    assert "my-custom.onnx" in by_value
    label, avail = by_value["my-custom.onnx"]
    assert label == "my-custom.onnx"
    assert avail is True


def _redirect_nvme_storage(monkeypatch, tmp_path):
    """Point the detection NVMe constants at ``tmp_path`` and pretend it's
    mounted, so blank-storage_path auto-detect is hermetic. Returns the
    detection-storage root the resolver will hand back."""
    from openfollow.video import detection as detection_mod

    nvme_root = tmp_path / "nvme"
    storage = nvme_root / "openfollow" / "yolo"
    monkeypatch.setattr(detection_mod, "_NVME_MOUNTPOINT", str(nvme_root))
    monkeypatch.setattr(detection_mod, "_NVME_DETECTION_STORAGE", str(storage))
    monkeypatch.setattr(os.path, "ismount", lambda p: p == str(nvme_root))
    return storage


def test_discover_storage_models_blank_uses_mounted_nvme(tmp_path, monkeypatch) -> None:
    """A blank storage_path scans the NVMe models dir when the drive is mounted."""
    from openfollow.web import routes as routes_mod

    storage = _redirect_nvme_storage(monkeypatch, tmp_path)
    (storage / "models").mkdir(parents=True)
    (storage / "models" / "yolo11s.onnx").write_bytes(b"stub")

    assert routes_mod._discover_storage_models("") == {"yolo11s.onnx"}


def test_discover_storage_models_blank_empty_without_nvme(monkeypatch, tmp_path) -> None:
    """A blank storage_path with no NVMe resolves to <cwd>/yolo/models; a missing
    dir yields an empty set (nothing on disk), never None."""
    from openfollow.web import routes as routes_mod

    monkeypatch.setattr(os.path, "ismount", lambda _p: False)
    monkeypatch.chdir(tmp_path)
    assert routes_mod._discover_storage_models("") == set()


def _disk_with(monkeypatch, free_gib: int, total_gib: int) -> None:
    """``shutil.disk_usage`` reports these sizes for a path that exists, and fails for one that does not."""
    import os
    import shutil
    from types import SimpleNamespace

    def usage(path: str) -> SimpleNamespace:
        if not os.path.exists(path):
            raise FileNotFoundError(path)
        return SimpleNamespace(total=total_gib * 2**30, used=(total_gib - free_gib) * 2**30, free=free_gib * 2**30)

    monkeypatch.setattr(shutil, "disk_usage", usage)


def test_detection_storage_info_reports_free_space(tmp_path, monkeypatch) -> None:
    from openfollow.web import routes as routes_mod

    _disk_with(monkeypatch, 12, 100)
    info = routes_mod._detection_storage_info(str(tmp_path))
    assert info["path"] == str(tmp_path / "models")
    assert info["free_bytes"] == 12 * 2**30
    assert info["total_bytes"] == 100 * 2**30
    assert info["free_h"].endswith("GiB")
    assert info["total_h"].endswith("GiB")


def test_detection_storage_info_walks_to_existing_ancestor(tmp_path, monkeypatch) -> None:
    """A not-yet-created storage dir reports its filesystem's space (the disk
    stat walks up to the nearest existing ancestor), and creates nothing."""
    from openfollow.web import routes as routes_mod

    _disk_with(monkeypatch, 12, 100)
    missing = tmp_path / "deep" / "nested" / "yolo"
    info = routes_mod._detection_storage_info(str(missing))
    assert info["free_bytes"] == 12 * 2**30
    assert not (tmp_path / "deep").exists()  # render created nothing


def test_detection_installed_models_lists_onnx_with_sizes(tmp_path) -> None:
    from openfollow.web import routes as routes_mod

    models = tmp_path / "models"
    models.mkdir()
    (models / "b.onnx").write_bytes(b"x" * 2048)
    (models / "a.onnx").write_bytes(b"y" * 1024)
    (models / "notes.txt").write_text("ignore me")

    out = routes_mod._detection_installed_models(str(tmp_path))
    names = [m["name"] for m in out]
    assert names == ["a.onnx", "b.onnx"]  # sorted, .txt skipped
    assert all(m["size_h"].endswith("MiB") for m in out)


def test_detection_installed_models_empty_when_dir_missing(tmp_path) -> None:
    from openfollow.web import routes as routes_mod

    assert routes_mod._detection_installed_models(str(tmp_path / "nope")) == []


def test_detection_installed_models_zero_size_on_stat_error(monkeypatch, tmp_path) -> None:
    """A file that disappears between ``iterdir`` and ``stat`` (or is otherwise
    unstattable) is listed with size 0 rather than crashing the render."""
    from pathlib import Path as RealPath

    from openfollow.web import routes as routes_mod

    models = tmp_path / "models"
    models.mkdir()
    (models / "a.onnx").write_bytes(b"x" * 10)

    monkeypatch.setattr(RealPath, "is_file", lambda self: self.suffix.lower() == ".onnx")

    def boom(self, *_a, **_kw):
        raise OSError("vanished")

    monkeypatch.setattr(RealPath, "stat", boom)

    out = routes_mod._detection_installed_models(str(tmp_path))
    assert out == [{"name": "a.onnx", "size_bytes": 0, "size_h": "0.0 MiB"}]


def test_format_gib_unknown_when_none() -> None:
    from openfollow.web import routes as routes_mod

    assert routes_mod._format_gib(None) == "?"


def test_detection_storage_info_unknown_when_disk_usage_fails(monkeypatch, tmp_path) -> None:
    """When the filesystem can't be stat'd, free/total are None and render as
    ``"?"`` instead of raising out of the section render."""
    import shutil

    from openfollow.web import routes as routes_mod

    def boom(_path):
        raise OSError("no such filesystem")

    monkeypatch.setattr(shutil, "disk_usage", boom)

    info = routes_mod._detection_storage_info(str(tmp_path))
    assert info["free_bytes"] is None
    assert info["total_bytes"] is None
    assert info["free_h"] == "?"
    assert info["total_h"] == "?"


def test_detection_export_script_break_when_checkout_lacks_script(monkeypatch, tmp_path) -> None:
    """A pyproject ancestor with no scripts/export_onnx.py stops the ancestor
    walk; with no packaged script either, the helper returns None."""
    import pathlib

    from openfollow.web import routes as routes_mod

    repo = tmp_path / "repo"
    pkg = repo / "openfollow" / "web"
    pkg.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[tool]\n")
    fake_file = pkg / "routes.py"
    fake_file.write_text("# stub")

    monkeypatch.setattr(routes_mod, "Path", lambda *_a, **_kw: pathlib.Path(str(fake_file)))
    monkeypatch.setattr(routes_mod, "_PACKAGED_EXPORT_SCRIPT", tmp_path / "missing.py")
    assert routes_mod._detection_export_script() is None


def test_available_models_disk_model_unavailable_without_extra(tmp_path) -> None:
    """A model on disk is still not selectable when onnxruntime is missing."""
    from openfollow.web import routes as routes_mod

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "yolo11m.onnx").write_bytes(b"stub")

    rows = routes_mod._available_models(
        {"detection": False},
        saved_value="yolo11m.onnx",
        storage_path=str(tmp_path),
    )
    by_value = {value: avail for value, _label, avail in rows}
    assert all(avail is False for avail in by_value.values())


def test_available_models_empty_models_dir_marks_all_unavailable(tmp_path) -> None:
    """A storage path whose models dir is empty disables every catalogue entry."""
    from openfollow.web import routes as routes_mod

    (tmp_path / "models").mkdir()

    rows = routes_mod._available_models(
        {"detection": True},
        saved_value="yolov8n.onnx",
        storage_path=str(tmp_path),
    )
    assert all(avail is False for _value, _label, avail in rows)


def test_available_models_nonexistent_models_dir_marks_unavailable(monkeypatch, tmp_path) -> None:
    """A storage path whose models dir doesn't exist disables every entry."""
    from openfollow.web import routes as routes_mod

    monkeypatch.chdir(tmp_path)  # no model files present
    rows = routes_mod._available_models(
        {"detection": True},
        saved_value="yolov8n.onnx",
        storage_path=str(tmp_path / "nope"),
    )
    by_value = {value: avail for value, _label, avail in rows}
    assert by_value["yolov8n.onnx"] is False


def test_available_models_saved_value_absent_on_disk_is_disabled(tmp_path) -> None:
    """A saved model that isn't on disk renders as an unavailable leading entry."""
    from openfollow.web import routes as routes_mod

    (tmp_path / "models").mkdir()

    rows = routes_mod._available_models(
        {"detection": True},
        saved_value="ghost.onnx",
        storage_path=str(tmp_path),
    )
    assert rows[0][0] == "ghost.onnx"
    assert rows[0][2] is False


# ---------------------------------------------------------------------------
# Model export helpers (TODO: ultralytics export extra)
# ---------------------------------------------------------------------------


def test_export_indicator_maps_to_ultralytics() -> None:
    from openfollow.web import routes as routes_mod

    assert routes_mod._DETECTION_EXTRA_INDICATOR["export"] == "ultralytics"
    assert routes_mod._DETECTION_EXTRA_INDICATOR["detection"] == "onnxruntime"


def test_catalogue_model_values_are_onnx_filenames() -> None:
    from openfollow.web import routes as routes_mod

    values = routes_mod._catalogue_model_values()
    assert "yolov8n.onnx" in values
    assert all(v.endswith(".onnx") for v in values)


@pytest.mark.parametrize("family", ["yolo12", "yolo26"])
def test_catalogue_offers_full_yolo12_and_yolo26_families(family: str) -> None:
    """The YOLO12 (GPU tier) and YOLO26 (edge tier) families are downloadable.

    Both are catalogued for every size and accepted by the export allowlist, so
    the export action can fetch + convert them to ONNX. The filenames use the
    Ultralytics ``yoloNN<size>`` ids (no "v"), which the export ``.onnx``->``.pt``
    strip turns into the right weight name.
    """
    from openfollow.web import routes as routes_mod

    values = routes_mod._catalogue_model_values()
    for size in ("n", "s", "m", "l", "x"):
        assert f"{family}{size}.onnx" in values


@pytest.mark.parametrize("present,expected", [(object(), True), (None, False)])
def test_export_tools_available_reflects_find_spec(monkeypatch, present, expected) -> None:
    import importlib.util

    from openfollow.web import routes as routes_mod

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: present if name == "ultralytics" else None)
    assert routes_mod._export_tools_available() is expected


@pytest.mark.parametrize(
    "raw,default,expected",
    [
        ("640", 320, 640),  # already a multiple of 32
        ("321", 320, 320),  # snapped down to nearest 32
        ("100", 320, 160),  # clamped up to floor
        ("5000", 320, 1280),  # clamped to ceiling
        ("", 416, 416),  # empty -> default
        ("abc", 512, 512),  # non-numeric -> default
    ],
)
def test_coerce_export_imgsz(raw: str, default: int, expected: int) -> None:
    from openfollow.web import routes as routes_mod

    assert routes_mod._coerce_export_imgsz(raw, default) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [("17", 17), ("3", 7), ("99", 22), ("", 17), ("x", 17)],
)
def test_coerce_export_opset(raw: str, expected: int) -> None:
    from openfollow.web import routes as routes_mod

    assert routes_mod._coerce_export_opset(raw) == expected


def test_resolved_models_dir_is_storage_models(tmp_path) -> None:
    from openfollow.web import routes as routes_mod

    assert routes_mod._resolved_models_dir(str(tmp_path)) == tmp_path / "models"


# ---------------------------------------------------------------------------
# _load_json_body
# ---------------------------------------------------------------------------


def test_load_json_body_returns_none_for_malformed_json(monkeypatch) -> None:
    from openfollow.web import routes as routes_mod

    class _FakeReq:
        class body:
            @staticmethod
            def read() -> bytes:
                return b"{not valid json"

    class _FakeResp:
        status = 200

    monkeypatch.setattr(routes_mod, "request", _FakeReq())
    monkeypatch.setattr(routes_mod, "response", _FakeResp())

    assert routes_mod._load_json_body() is None
    assert routes_mod.response.status == 400


def test_load_json_body_rejects_non_utf8_body(monkeypatch) -> None:
    from openfollow.web import routes as routes_mod

    class _FakeReq:
        class body:
            @staticmethod
            def read() -> bytes:
                return b"\xff\xfe"  # invalid UTF-8 → UnicodeDecodeError

    class _FakeResp:
        status = 200

    monkeypatch.setattr(routes_mod, "request", _FakeReq())
    monkeypatch.setattr(routes_mod, "response", _FakeResp())

    assert routes_mod._load_json_body() is None  # 400, not an uncaught 500
    assert routes_mod.response.status == 400


def test_is_safe_template_filename_rejects_nul_and_control_chars() -> None:
    from openfollow.web.routes import TEMPLATE_FILE_SUFFIX, _is_safe_template_filename

    good = f"osc_output.my-cue{TEMPLATE_FILE_SUFFIX}"
    assert _is_safe_template_filename(good) is True
    assert _is_safe_template_filename(f"osc_output.my\x00cue{TEMPLATE_FILE_SUFFIX}") is False
    assert _is_safe_template_filename(f"osc_output.my\ncue{TEMPLATE_FILE_SUFFIX}") is False


def test_load_json_body_rejects_null_as_invalid(monkeypatch) -> None:
    from openfollow.web import routes as routes_mod

    class _FakeReq:
        class body:
            @staticmethod
            def read() -> bytes:
                return b"null"

    class _FakeResp:
        status = 200

    monkeypatch.setattr(routes_mod, "request", _FakeReq())
    monkeypatch.setattr(routes_mod, "response", _FakeResp())

    assert routes_mod._load_json_body() is None
    assert routes_mod.response.status == 400


def test_load_json_body_returns_parsed_dict(monkeypatch) -> None:
    from openfollow.web import routes as routes_mod

    class _FakeReq:
        class body:
            @staticmethod
            def read() -> bytes:
                return b'{"a": 1, "b": [2, 3]}'

    class _FakeResp:
        status = 200

    monkeypatch.setattr(routes_mod, "request", _FakeReq())
    monkeypatch.setattr(routes_mod, "response", _FakeResp())

    assert routes_mod._load_json_body() == {"a": 1, "b": [2, 3]}
    assert routes_mod.response.status == 200


@pytest.mark.parametrize(
    "unknown_section",
    [
        "rttrpm_does_not_exist",  # plausible-looking typo near a real section
        "no-such-section",  # arbitrary garbage
        "",  # empty string
    ],
)
def test_apply_section_data_unknown_section_returns_false(unknown_section: str) -> None:
    cfg = AppConfig()
    assert apply_section_data(cfg, unknown_section, {"x": 1}) is False


@pytest.mark.parametrize(
    "ip",
    [
        "10.0.0.1",  # RFC 1918 class A
        "172.16.0.1",  # RFC 1918 class B
        "192.168.1.50",  # RFC 1918 class C
        "169.254.1.2",  # link-local
        "127.0.0.1",  # loopback (handy for test/loopback peers)
        "::1",  # IPv6 loopback – ipaddress.ip_address handles both families
        "::ffff:10.0.0.1",  # IPv4-mapped private → evaluated on the IPv4
    ],
)
def test_is_private_peer_ip_accepts_lan_addresses(ip: str) -> None:
    assert is_private_peer_ip(ip) is True


@pytest.mark.parametrize(
    "ip",
    [
        "8.8.8.8",  # public DNS
        "1.1.1.1",  # public
        "93.184.216.34",  # example.com (public)
        "not-an-ip",  # malformed
        "",  # empty
        "10.0.0.1:80",  # host:port in one string
        "0.0.0.0",  # unspecified – dials localhost on many stacks
        "::",  # IPv6 unspecified
        "::ffff:8.8.8.8",  # IPv4-mapped public must not slip past
    ],
)
def test_is_private_peer_ip_rejects_non_lan_addresses(ip: str) -> None:
    assert is_private_peer_ip(ip) is False


@pytest.mark.parametrize("section", ["general", "psn"])
@pytest.mark.parametrize("cleared", ["", "  ", "OpenFollow"])
def test_a_cleared_station_name_becomes_the_original_one_at_once(section: str, cleared: str) -> None:
    from openfollow.marker_catalog import derive_station_name

    cfg = AppConfig(station_id="0" * 32, psn_system_name="Front of House")
    assert apply_section_data(cfg, section, {"psn_system_name": cleared}) is True
    assert cfg.psn_system_name == derive_station_name(cfg.station_id) != "OpenFollow"
    apply_section_data(cfg, section, {"psn_system_name": "Balcony"})
    assert cfg.psn_system_name == "Balcony"


def test_apply_section_data_general_rejects_invalid_service_name(monkeypatch) -> None:
    monkeypatch.setattr(inputs_module, "get_available_input_ids", lambda: ["rtsp", "srt"])
    monkeypatch.setattr(inputs_module, "get_input_class", lambda _input_id: None)

    config = AppConfig(video_source_type="rtsp", update_service_name="openfollow")

    ok = apply_section_data(config, "general", {"update_service_name": "openfollow service"})

    assert ok is True
    # Invalid (contains a space) → original value preserved.
    assert config.update_service_name == "openfollow"


def test_apply_section_data_general_ignores_removed_git_pull_keys(monkeypatch) -> None:
    """A crafted POST carrying the removed git-pull fields must be ignored –
    no crash, nothing persisted – while the surviving .deb fields still save."""
    monkeypatch.setattr(inputs_module, "get_available_input_ids", lambda: ["rtsp", "srt"])
    monkeypatch.setattr(inputs_module, "get_input_class", lambda _input_id: None)

    config = AppConfig(video_source_type="rtsp")

    ok = apply_section_data(
        config,
        "general",
        {
            "update_source_url": "git@evil.example:bad.git",
            "update_repo_branch": "attacker",
            "update_allowed_hosts": "evil.example",
            "update_github_repo": "someone/fork",
            "update_service_name": "my-tracker",
        },
    )

    assert ok is True
    # Removed git-pull fields never materialise on the config.
    assert not hasattr(config, "update_source_url")
    assert not hasattr(config, "update_repo_branch")
    assert not hasattr(config, "update_allowed_hosts")
    # The .deb-release fields still save.
    assert config.update_github_repo == "someone/fork"
    assert config.update_service_name == "my-tracker"


# ---------------------------------------------------------------------------
# Section data shape validation across apply_section_data / get_section_data
# ---------------------------------------------------------------------------


def test_get_section_data_psn_returns_dedicated_psn_dict() -> None:
    """PSN section view is distinct from general with dedicated transport fields; psn_source_iface is the pin."""
    cfg = AppConfig()
    cfg.psn_system_name = "Stage A"
    cfg.psn_mcast_ip = "236.10.10.10"
    cfg.psn_source_iface = "eth0"
    cfg.psn_axes_up = "y_upstage"
    cfg.psn_axes_flip_y = True

    data = get_section_data(cfg, "psn")

    assert data == {
        "psn_system_name": "Stage A",
        "psn_mcast_ip": "236.10.10.10",
        "psn_source_iface": "eth0",
        "psn_axes_up": "y_upstage",
        "psn_axes_swap_xy": False,
        "psn_axes_flip_x": False,
        "psn_axes_flip_y": True,
        "psn_axes_flip_z": False,
    }


def test_apply_section_data_psn_updates_fields_and_strips_iface() -> None:
    """The "psn" branch only touches the PSN transport fields.
    ``psn_source_iface`` is stripped (mirrors AppConfig.__post_init__)
    so a value like ``" eth0 "`` doesn't desync the stored config
    from the runtime. Other fields are left alone."""
    cfg = AppConfig()
    cfg.web_pin = "untouched-pin"
    cfg.controlled_marker_ids = [9]

    ok = apply_section_data(
        cfg,
        "psn",
        {
            "psn_system_name": "PSN-Two",
            "psn_mcast_ip": "236.0.0.42",
            "psn_source_iface": "  eth0  ",
        },
    )

    assert ok is True
    assert cfg.psn_system_name == "PSN-Two"
    assert cfg.psn_mcast_ip == "236.0.0.42"
    assert cfg.psn_source_iface == "eth0"
    # PSN section must not bleed into general/web/marker fields.
    assert cfg.web_pin == "untouched-pin"
    assert cfg.controlled_marker_ids == [9]


@pytest.mark.parametrize("section", ["psn", "general"])
@pytest.mark.parametrize(
    ("posted", "stored"),
    [
        (" 236.0.0.42 ", "236.0.0.42"),
        ("", "236.10.10.10"),  # what the form's note promises for an emptied field
        ("  ", "236.10.10.10"),
        ("192.0.2.5", "239.1.2.3"),
        ("ff02::1", "239.1.2.3"),
        ("abc", "239.1.2.3"),
        (True, "239.1.2.3"),
        (None, "239.1.2.3"),
    ],
)
def test_apply_section_data_stores_only_a_multicast_group_for_psn(section: str, posted: object, stored: str) -> None:
    cfg = AppConfig(psn_mcast_ip="239.1.2.3")
    assert apply_section_data(cfg, section, {"psn_mcast_ip": posted}) is True
    assert cfg.psn_mcast_ip == stored


def test_apply_section_data_video_source_unknown_id_keeps_current(monkeypatch) -> None:
    monkeypatch.setattr(inputs_module, "get_available_input_ids", lambda: ["rtsp", "srt"])
    monkeypatch.setattr(inputs_module, "get_input_class", lambda _input_id: None)

    cfg = AppConfig(video_source_type="rtsp")
    ok = apply_section_data(cfg, "video_source", {"video_source_type": "totally-not-a-plugin"})
    assert ok is True
    assert cfg.video_source_type == "rtsp"


def test_apply_section_data_detection_accepts_valid_pin_point() -> None:
    """The valid-value arm of ``pin_point`` only assigns when the value matches
    the allowlist. Unlike the rejection arm (covered elsewhere), this exercises
    the *assignment* path."""
    cfg = AppConfig()
    cfg.detection.pin_point = "top"

    ok = apply_section_data(
        cfg,
        "detection",
        {"pin_point": "bottom"},
    )

    assert ok is True
    assert cfg.detection.pin_point == "bottom"


def test_apply_section_data_otp_output_runs_post_init_clamping() -> None:
    """The post-save ``__post_init__`` re-runs the same coercion that protects
    hand-edited config.toml – without it a crafted POST could persist e.g.
    a port outside [1, 65535]. Asserting on a clamped field proves the
    elif arm fired."""
    cfg = AppConfig()
    ok = apply_section_data(
        cfg,
        "otp_output",
        {"port": 999_999, "fps": 1000},
    )
    assert ok is True
    # OtpOutputConfig.__post_init__ clamps the port back into range.
    assert 1 <= cfg.otp_output.port <= 65535


def test_apply_section_data_rttrpm_output_runs_post_init_clamping() -> None:
    cfg = AppConfig()
    ok = apply_section_data(
        cfg,
        "rttrpm_output",
        {"fps": 0},
    )
    assert ok is True
    assert cfg.rttrpm_output.fps == 1


def test_apply_section_data_general_psn_source_iface_strips_whitespace(monkeypatch) -> None:
    """``general`` section – the same iface-name strip as the PSN
    section, but exercised via the general route's broader parser.
    Closes a missed branch where the field is present but
    whitespace-padded."""
    monkeypatch.setattr(inputs_module, "get_available_input_ids", lambda: ["rtsp"])
    monkeypatch.setattr(inputs_module, "get_input_class", lambda _input_id: None)

    cfg = AppConfig()
    ok = apply_section_data(cfg, "general", {"psn_source_iface": "  eth0\t"})
    assert ok is True
    assert cfg.psn_source_iface == "eth0"


# ---------------------------------------------------------------------------
# _apply_import_data – full-config import from a peer/backup
# ---------------------------------------------------------------------------


def test_apply_import_data_skips_non_dict_zone_entries() -> None:
    from openfollow.web.routes import _apply_import_data

    base = AppConfig()
    new = _apply_import_data(
        base,
        {
            "trigger_zones": {
                "zones": [
                    "not a dict",  # skipped
                    42,  # skipped
                    None,  # skipped
                    {"name": "ValidZone"},  # kept
                ],
            },
        },
    )
    assert [z.name for z in new.trigger_zones.zones] == ["ValidZone"]


def test_apply_import_data_imports_marker_section_via_both_parsers() -> None:
    """The ``marker`` import branch dispatches the same dict to both the
    "marker" (visuals) and "movement" (speeds/positions) parser maps –
    this is the only path the importer takes for the marker section. A
    regression here would split the field set across separate import
    branches."""
    from openfollow.web.routes import _apply_import_data

    base = AppConfig()
    new = _apply_import_data(
        base,
        {
            "marker": {
                "ball_visible": False,  # marker (visual) parser
                "min_speed": 0.42,  # movement parser
                "default_pos_x": 1.5,  # movement parser
            },
        },
    )
    assert new.marker.ball_visible is False
    assert new.marker.min_speed == pytest.approx(0.42)
    assert new.marker.default_pos_x == pytest.approx(1.5)


def test_apply_import_data_preserves_psn_source_ip_across_import() -> None:
    from openfollow.web.routes import _apply_import_data

    base = AppConfig()
    base.psn_source_ip = "10.10.10.10"

    new = _apply_import_data(base, {"psn_source_ip": "192.168.99.99"})

    assert new.psn_source_ip == "10.10.10.10"


def test_apply_import_data_applies_detection_and_output_tuning() -> None:
    """Detection, OTP and RTTrPM tuning apply alongside the always-live camera."""
    from openfollow.web.routes import _apply_import_data

    base = AppConfig()
    base.detection.confidence = 0.5
    base.otp_output.priority = 30  # real OtpOutputConfig field
    base.rttrpm_output.fps = 25  # real RttrpmOutputConfig field

    new = _apply_import_data(
        base,
        {
            "detection": {"confidence": 0.9},  # – live
            "otp_output": {"priority": 99},
            "rttrpm_output": {"fps": 60},
            "camera": {"pos_x": 7.5},  # always live
        },
    )

    # All sections applied – made detection live too.
    assert new.detection.confidence == pytest.approx(0.9)
    assert new.otp_output.priority == 99
    assert new.rttrpm_output.fps == 60
    assert new.camera.pos_x == pytest.approx(7.5)


# ---------------------------------------------------------------------------
# _send_config_import_to_peer – peer-broadcast helper
# ---------------------------------------------------------------------------


def test_send_config_import_to_peer_refuses_non_private_ip(caplog) -> None:
    import logging as _logging

    from openfollow.web.routes import _send_config_import_to_peer

    with caplog.at_level(_logging.WARNING, logger="openfollow.web.routes"):
        ok = _send_config_import_to_peer("8.8.8.8", 8000, {"x": 1}, expected_port=8000, sender="Stage Left")
    assert ok is False
    assert any("non-private" in rec.message.lower() for rec in caplog.records)


def test_send_config_import_to_peer_returns_true_on_http_200(monkeypatch) -> None:
    """Happy path: the peer accepts the imported config; the helper returns
    True so the broadcast aggregator marks the peer ``success=True``."""
    from openfollow.web import routes as routes_mod

    captured: dict = {}

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["timeout"] = timeout
        captured["body"] = req.data
        return _FakeResp()

    monkeypatch.setattr(routes_mod.urllib.request, "urlopen", _fake_urlopen)

    ok = routes_mod._send_config_import_to_peer(
        "198.51.100.5",
        8000,
        {"camera": {"pos_x": 1.0}},
        expected_port=8000,
        sender="Stage Left",
    )
    assert ok is True
    # Exact path the peer's bottle dispatcher expects – drift here would
    # break peer broadcasts silently (the receiver would 404 and the
    # import would never apply). The query marks it as a push.
    assert captured["url"] == "http://198.51.100.5:8000/api/config/import?from=Stage%20Left"
    assert captured["timeout"] == 10
    assert b'"camera"' in captured["body"]


def test_send_config_import_to_peer_returns_false_on_url_error(monkeypatch) -> None:
    from openfollow.web import routes as routes_mod

    def _boom(req, timeout):
        raise routes_mod.urllib.error.URLError("connection refused")

    monkeypatch.setattr(routes_mod.urllib.request, "urlopen", _boom)

    assert (
        routes_mod._send_config_import_to_peer("10.0.0.1", 8000, {}, expected_port=8000, sender="Stage Left") is False
    )


# ---------------------------------------------------------------------------
# _broadcast_to_peers – capacity / timeout exhaustion
# ---------------------------------------------------------------------------


def test_broadcast_to_peers_marks_remaining_peers_failed_when_overall_timeout_zero() -> None:
    """When the overall_timeout has already expired before any peer can be
    dispatched, the loop hits the capacity_exhausted break and the result
    list still contains an entry per input peer (all marked failed) so
    the UI can render a stable per-peer status."""
    from openfollow.web.discovery import PeerInfo
    from openfollow.web.routes import _broadcast_to_peers

    peers = [
        PeerInfo(name="A", ip="192.168.1.10", web_port=8000, version="0.1.0", last_seen=0.0),
        PeerInfo(name="B", ip="192.168.1.11", web_port=8000, version="0.1.0", last_seen=0.0),
    ]
    # Negative timeout guarantees ``remaining <= 0`` on the first iteration,
    # so no thread is ever spawned.
    results = _broadcast_to_peers(peers, lambda _peer: True, overall_timeout=-1.0)

    assert len(results) == len(peers)
    assert [r["ip"] for r in results] == ["192.168.1.10", "192.168.1.11"]
    assert all(r["success"] is False for r in results)


def test_broadcast_to_peers_returns_empty_for_empty_peer_list_short_circuits() -> None:
    """Short-circuit guard at the top – no semaphore acquire, no thread
    spawn. A regression that dropped this guard would still return
    correctly but burn semaphore slots / thread spawns under repeated
    no-op broadcasts."""
    from openfollow.web.routes import _broadcast_to_peers

    calls: list[str] = []

    def _send(_peer):
        calls.append("called")
        return True

    assert _broadcast_to_peers([], _send, overall_timeout=5.0) == []
    assert calls == []


# ---------------------------------------------------------------------------
# Misc tiny helpers that were previously only reached transitively
# ---------------------------------------------------------------------------


def test_as_str_returns_default_when_value_is_none() -> None:
    """``_as_str`` is the basic string coercer used by every section
    parser. The ``None`` short-circuit lets callers omit a key without
    blanking it – without this, an absent JSON value would coerce to
    ``"None"``, persisting the literal four-character string."""
    from openfollow.web.routes import _as_str

    assert _as_str(None, "kept-default") == "kept-default"
    # Non-None values still go through ``str()`` so ints/bools coerce.
    assert _as_str(42, "default") == "42"
    assert _as_str(True, "default") == "True"


def test_apply_import_data_ignores_zones_key_when_value_is_not_a_list() -> None:
    from openfollow.web.routes import _apply_import_data

    base = AppConfig()
    new = _apply_import_data(
        base,
        {
            "trigger_zones": {
                "enabled": True,
                "zones": {"not": "a list"},  # malformed; must be skipped
            },
        },
    )
    # Globals applied; zones list left untouched.
    assert new.trigger_zones.enabled is True
    assert new.trigger_zones.zones == base.trigger_zones.zones


# ---------------------------------------------------------------------------
# _is_on_device_request – the Operator Screen's embedded browser
# ---------------------------------------------------------------------------

_EMBEDDED_UA = f"Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/605.1.15 Safari/605.1.15 {APPLICATION_NAME}/0.5.1"
_SAFARI_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.6 Safari/605.1.15"


def _on_device(monkeypatch, environ: dict[str, str]) -> bool:
    from openfollow.web import routes as routes_mod

    class _FakeReq:
        pass

    req = _FakeReq()
    req.environ = environ
    monkeypatch.setattr(routes_mod, "request", req)
    return routes_mod._is_on_device_request()


@pytest.mark.parametrize("remote", ["127.0.0.1", "::1", "localhost", "  127.0.0.1  "])
def test_the_embedded_browser_on_loopback_is_on_device(monkeypatch, remote) -> None:
    assert _on_device(monkeypatch, {"REMOTE_ADDR": remote, "HTTP_USER_AGENT": _EMBEDDED_UA}) is True


@pytest.mark.parametrize(
    "user_agent",
    [
        _SAFARI_UA,
        "",
        f"Mozilla/5.0 {APPLICATION_NAME}X/1.0",
        f"Mozilla/5.0 X{APPLICATION_NAME}/1.0",
    ],
)
def test_another_browser_on_the_same_machine_is_not_on_device(monkeypatch, user_agent) -> None:
    """A Mac's own browser reaches the web UI over loopback too, and cannot close the embedded browser."""
    assert _on_device(monkeypatch, {"REMOTE_ADDR": "127.0.0.1", "HTTP_USER_AGENT": user_agent}) is False


def test_an_embedded_browser_without_a_version_is_on_device(monkeypatch) -> None:
    ua = f"Mozilla/5.0 {APPLICATION_NAME}"
    assert _on_device(monkeypatch, {"REMOTE_ADDR": "127.0.0.1", "HTTP_USER_AGENT": ua}) is True


def test_a_loopback_request_without_a_user_agent_is_not_on_device(monkeypatch) -> None:
    assert _on_device(monkeypatch, {"REMOTE_ADDR": "127.0.0.1"}) is False


@pytest.mark.parametrize("remote", ["192.0.2.42", "10.0.0.5", "203.0.113.7", ""])
def test_a_lan_client_naming_the_embedded_browser_is_not_on_device(monkeypatch, remote) -> None:
    assert _on_device(monkeypatch, {"REMOTE_ADDR": remote, "HTTP_USER_AGENT": _EMBEDDED_UA}) is False


def test_is_on_device_request_handles_a_missing_connection_address(monkeypatch) -> None:
    assert _on_device(monkeypatch, {"HTTP_USER_AGENT": _EMBEDDED_UA}) is False


def test_a_lan_client_claiming_loopback_in_forwarded_for_is_not_on_device(monkeypatch) -> None:
    from bottle import LocalRequest

    from openfollow.web import routes as routes_mod

    req = LocalRequest(
        {"REMOTE_ADDR": "192.0.2.5", "HTTP_X_FORWARDED_FOR": "127.0.0.1", "HTTP_USER_AGENT": _EMBEDDED_UA}
    )
    monkeypatch.setattr(routes_mod, "request", req)
    assert routes_mod._is_on_device_request() is False


def test_no_code_reads_bottles_forwarded_for_address() -> None:
    """Bottle's ``remote_addr`` / ``remote_route`` read a client-set X-Forwarded-For; ``REMOTE_ADDR`` is the peer."""
    import ast
    from pathlib import Path

    import openfollow

    root = Path(openfollow.__file__).parent
    offenders = []
    for path in sorted(root.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "remote_addr" not in source and "remote_route" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Attribute) and node.attr in ("remote_addr", "remote_route"):
                offenders.append(f"{path.relative_to(root)}:{node.lineno}")
    assert offenders == []


# ---------------------------------------------------------------------------
# _cancel_button_label – gamepad-button label for the on-device footer hint
# ---------------------------------------------------------------------------


def test_cancel_button_label_returns_configured_value() -> None:
    """The operator's mapped ``btn_menu_cancel`` (default "B") is the
    label the footer renders. Remapping to A / X / Y / etc. via the
    Button Detection wizard must flow through to the hint so the
    operator isn't told to press a button that no longer cancels."""
    from openfollow.configuration import AppConfig
    from openfollow.web import routes as routes_mod

    cfg = AppConfig()
    cfg.controller.btn_menu_cancel = "Y"
    assert routes_mod._cancel_button_label(cfg) == "Y"


def test_cancel_button_label_default_is_B() -> None:
    """Out-of-box config has ``btn_menu_cancel = "B"`` – the hint
    starts as the gamepad convention and stays correct until the
    operator remaps."""
    from openfollow.configuration import AppConfig
    from openfollow.web import routes as routes_mod

    cfg = AppConfig()
    assert routes_mod._cancel_button_label(cfg) == "B"


@pytest.mark.parametrize(
    ("style", "button", "word"),
    [("playstation", "B", "Circle"), ("xbox", "BACK", "View")],
)
def test_cancel_button_label_draws_the_symbol_with_its_word(style: str, button: str, word: str) -> None:
    from openfollow.configuration import AppConfig
    from openfollow.web import routes as routes_mod

    cfg = AppConfig()
    cfg.controller.button_name_style = style
    cfg.controller.btn_menu_cancel = button
    label = routes_mod._cancel_button_label(cfg)
    assert label.startswith('<span class="btn-symbol"><svg class="btn-symbol-icon"')
    assert f'<span class="visually-hidden">{word}</span>' in label


@pytest.mark.parametrize(("style", "word"), [("standard", "Back"), ("playstation", "Create"), ("nintendo", "Minus")])
def test_cancel_button_label_names_a_worded_button_in_the_style(style: str, word: str) -> None:
    from openfollow.configuration import AppConfig
    from openfollow.web import routes as routes_mod

    cfg = AppConfig()
    cfg.controller.button_name_style = style
    cfg.controller.btn_menu_cancel = "BACK"
    assert routes_mod._cancel_button_label(cfg) == word


@pytest.mark.parametrize("cleared", ["", "   "])
def test_cancel_button_label_falls_back_when_binding_cleared(cleared) -> None:
    """Empty / whitespace ``btn_menu_cancel`` (an operator cleared the
    binding via the web form) → fall back to the word ``"Cancel"`` so
    the footer renders ``<kbd>Cancel</kbd>`` instead of an empty
    key-cap hint."""
    from openfollow.configuration import AppConfig
    from openfollow.web import routes as routes_mod

    cfg = AppConfig()
    cfg.controller.btn_menu_cancel = cleared
    assert routes_mod._cancel_button_label(cfg) == "Cancel"


class TestPeerPortAllowlist:
    """Outbound peer connections may only target a plausible web port;
    the beacon-advertised port is otherwise an attacker-controlled SSRF."""

    def test_is_allowed_peer_port(self) -> None:
        from openfollow.web.routes import _is_allowed_peer_port

        assert _is_allowed_peer_port(8080, 9000) is True  # conventional default
        assert _is_allowed_peer_port(80, 9000) is True  # conventional default
        assert _is_allowed_peer_port(9000, 9000) is True  # matches configured
        assert _is_allowed_peer_port(31337, 8080) is False  # arbitrary beacon port
        assert _is_allowed_peer_port(22, 8080) is False  # internal-service probe

    def test_a_peer_serving_any_fallback_port_is_reachable(self) -> None:
        from openfollow.web.routes import _is_allowed_peer_port
        from openfollow.web.server import _FALLBACK_PORTS

        assert all(_is_allowed_peer_port(port, 80) for port in _FALLBACK_PORTS)

    @pytest.mark.parametrize(
        ("ip", "port", "refusal"),
        [
            ("10.0.0.5", 8080, ""),
            ("10.0.0.5", 80, ""),
            ("10.0.0.5", 9000, ""),
            ("10.0.0.5", 22, "Serves on port 22"),
            ("8.8.8.8", 9000, "Not a private address"),
            ("0.0.0.0", 9000, "Not a private address"),
            ("not-an-ip", 9000, "Not a private address"),
        ],
    )
    def test_a_station_row_checks_only_what_a_broadcast_may_reach(self, ip: str, port: int, refusal: str) -> None:
        from openfollow.web.routes import _peer_probe_refusal

        assert _peer_probe_refusal(ip, port, 9000) == refusal

    def test_send_config_to_peer_refuses_unexpected_port(self, caplog) -> None:
        from openfollow.web.routes import _send_config_to_peer

        with caplog.at_level("WARNING", logger="openfollow.web.routes"):
            ok = _send_config_to_peer("10.0.0.5", 31337, "camera", {}, pin="", expected_port=8080, sender="Stage Left")
        assert ok is False
        assert any("unexpected port" in r.message for r in caplog.records)

    def test_send_config_import_to_peer_refuses_unexpected_port(self, caplog) -> None:
        from openfollow.web.routes import _send_config_import_to_peer

        with caplog.at_level("WARNING", logger="openfollow.web.routes"):
            ok = _send_config_import_to_peer("10.0.0.5", 31337, {}, pin="", expected_port=8080, sender="Stage Left")
        assert ok is False
        assert any("unexpected port" in r.message for r in caplog.records)


class TestAllowedRequestHosts:
    """The CSRF host allowlist covers loopback, local IPs, and the
    device hostname so legitimate access isn't blocked."""

    def test_includes_loopback_and_hostname(self) -> None:
        import socket

        from openfollow.web.routes import _allowed_request_hosts

        hosts = _allowed_request_hosts()
        assert "127.0.0.1" in hosts
        assert "localhost" in hosts
        assert "::1" in hosts
        host = socket.gethostname().strip().lower()
        if host:
            assert host in hosts
            assert f"{host}.local" in hosts


def test_allowed_request_hosts_blank_hostname_falls_back(monkeypatch) -> None:
    """A blank ``socket.gethostname()`` leaves only loopback + local IPs
    in the allowlist (no empty/``.local`` host entries)."""
    import openfollow.web.routes as routes_mod

    monkeypatch.setattr(routes_mod.socket, "gethostname", lambda: "   ")
    hosts = routes_mod._allowed_request_hosts()
    assert "127.0.0.1" in hosts and "localhost" in hosts and "::1" in hosts
    assert "" not in hosts
    assert not any(h.endswith(".local") for h in hosts)


@pytest.fixture()
def bound_request():
    """Bind bottle's thread-local request to a hand-built WSGI environ."""
    from bottle import request

    def bind(**environ: str) -> None:
        request.bind({"REQUEST_METHOD": "POST", "PATH_INFO": "/", **environ})

    yield bind
    request.bind({})


@pytest.mark.parametrize(
    ("server_addr", "port", "address", "href"),
    [
        ("192.0.2.10", "80", "192.0.2.10", "http://192.0.2.10/"),
        ("192.0.2.10", "8080", "192.0.2.10", "http://192.0.2.10:8080/"),
        ("2001:db8::10", "8080", "2001:db8::10", "http://[2001:db8::10]:8080/"),
        ("::ffff:192.0.2.10", "80", "192.0.2.10", "http://192.0.2.10/"),
    ],
)
def test_a_refusal_offers_the_address_the_connection_arrived_on(
    bound_request, server_addr: str, port: str, address: str, href: str
) -> None:
    from openfollow.web.routes import _host_refusal

    bound_request(SERVER_ADDR=server_addr, SERVER_PORT=port)
    refusal = _host_refusal("station.example.com")
    assert refusal is not None
    assert (refusal.address, refusal.href) == (address, href)
    assert refusal.message == "This station does not accept changes made through station.example.com."
    assert refusal.action == f"Open it by its IP address: {address}"


@pytest.mark.parametrize("server_addr", ["127.0.0.1", "::1", "0.0.0.0", "", "not-an-address"])
def test_a_refusal_offers_no_address_the_browser_cannot_use(bound_request, server_addr: str) -> None:
    from openfollow.web.routes import _host_refusal

    bound_request(SERVER_ADDR=server_addr, SERVER_PORT="80")
    refusal = _host_refusal("station.example.com")
    assert refusal is not None
    assert (refusal.address, refusal.href) == (None, None)
    assert refusal.action == "Open it by its IP address."


@pytest.mark.parametrize("host", [None, "127.0.0.1", "localhost"])
def test_an_accepted_name_is_not_refused(bound_request, host: str | None) -> None:
    from openfollow.web.routes import _host_refusal

    bound_request(SERVER_ADDR="192.0.2.10")
    assert _host_refusal(host) is None


@pytest.mark.parametrize(
    ("host_header", "refused_host"),
    [
        ("station.example.com:8080", "station.example.com"),
        ("STATION.example.com", "station.example.com"),
        ("[2001:db8::1]:80", "2001:db8::1"),
        ("127.0.0.1:8080", None),
        ("[::1bad", None),
        ("", None),
    ],
)
def test_a_page_warns_by_the_name_in_its_host_header(bound_request, host_header: str, refused_host: str | None) -> None:
    from openfollow.web.routes import _page_host_context

    bound_request(REQUEST_METHOD="GET", HTTP_HOST=host_header)
    refusal = _page_host_context(AppConfig())["host_refusal"]
    assert (refusal.host if refusal else None) == refused_host


@pytest.mark.parametrize(
    ("headers", "navigation"),
    [
        ({"HTTP_HX_REQUEST": "true", "HTTP_SEC_FETCH_MODE": "navigate"}, False),
        ({"HTTP_SEC_FETCH_MODE": "navigate"}, True),
        ({"HTTP_SEC_FETCH_MODE": "cors", "HTTP_ACCEPT": "text/html"}, False),
        ({"HTTP_ACCEPT": "text/html,application/xhtml+xml"}, True),
        ({"HTTP_ACCEPT": "*/*"}, False),
        ({}, False),
    ],
)
def test_a_plain_form_post_is_told_apart_from_a_script(bound_request, headers: dict, navigation: bool) -> None:
    from openfollow.web.routes import _is_navigation

    bound_request(**headers)
    assert _is_navigation() is navigation


# ---------------------------------------------------------------------------
# OSC destinations: client list + <script>-safe JSON embedding
# ---------------------------------------------------------------------------


def test_osc_destinations_client_list_shape() -> None:
    cfg = AppConfig(
        osc_destinations=OscDestinationsConfig(
            destinations=[
                OscDestinationConfig(
                    id="d1",
                    name="A",
                    host="10.0.0.9",
                    port=9000,
                    protocol="tcp",
                    framing="length_prefix",
                )
            ]
        )
    )
    assert osc_destinations_client_list(cfg) == [
        {
            "id": "d1",
            "name": "A",
            "host": "10.0.0.9",
            "port": 9000,
            "protocol": "tcp",
            "framing": "length_prefix",
        }
    ]


def test_osc_destinations_script_json_escapes_script_breakout() -> None:
    """A destination name/host with ``</script>`` or ``&`` must not break out of
    the ``<script>`` block it is embedded in via ``{{! ... }}``."""
    import json

    cfg = AppConfig(
        osc_destinations=OscDestinationsConfig(
            destinations=[
                OscDestinationConfig(
                    id="d1",
                    name="</script><img src=x onerror=alert(1)>",
                    host="a&b",
                )
            ]
        )
    )
    out = osc_destinations_script_json(cfg)
    # No raw HTML-significant characters survive: a script element cannot be
    # closed, no tag can open, no entity is introduced.
    assert "</script>" not in out
    assert "<" not in out and ">" not in out and "&" not in out
    assert "\\u003c/script\\u003e" in out
    # The payload still round-trips: a JSON/JS parser decodes the escapes back.
    restored = json.loads(out)
    assert restored[0]["name"] == "</script><img src=x onerror=alert(1)>"
    assert restored[0]["host"] == "a&b"


# --- mouse partial: the scroll-wheel form on every platform -----------------


def _render_mouse_partial(platform: str, monkeypatch) -> str:
    import os.path
    import sys

    import bottle

    import openfollow.web as web_pkg

    tdir = os.path.join(os.path.dirname(web_pkg.__file__), "templates")
    if tdir not in bottle.TEMPLATE_PATH:
        bottle.TEMPLATE_PATH.insert(0, tdir)
    monkeypatch.setattr(sys, "platform", platform)
    bottle.TEMPLATES.clear()  # force a fresh render under the patched platform
    return bottle.template("partials/mouse", config=AppConfig(), saved=False)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_mouse_partial_renders_the_wheel_form_on_every_platform(monkeypatch, platform: str) -> None:
    # Wheel-Z works on macOS too, so its settings are never withheld there.
    out = _render_mouse_partial(platform, monkeypatch)
    assert 'name="mouse_wheel_z_enabled"' in out
    assert 'name="mouse_wheel_invert"' in out
    assert 'name="mouse_wheel_z_step"' in out
    assert "can not be changed by the Scroll Wheel" not in out


# ---------------------------------------------------------------------------
# Config diff vs defaults (diagnostics section C)
# ---------------------------------------------------------------------------


def test_config_diff_from_defaults_is_empty_for_a_fresh_config() -> None:
    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _config_diff_from_defaults

    assert _config_diff_from_defaults(AppConfig()) == []


@pytest.mark.parametrize("padding", [0, 60, 95])
def test_config_diff_from_defaults_shows_no_login_typed_into_an_address(padding: int) -> None:
    """A long value is cut in the list; the login goes before the cut."""
    from openfollow.web.routes import _config_diff_from_defaults

    cfg = AppConfig()
    uri = "rtsp://admin:StageCam55@192.0.2.9:554/stream"
    cfg.rtp_url = uri
    cfg.psn_system_name = "x" * padding + " " + uri
    shown = "\n".join(_config_diff_from_defaults(cfg))
    assert "rtp_url" in shown and "psn_system_name" in shown
    assert "Stage" not in shown and "admin" not in shown


def test_config_diff_from_defaults_names_each_changed_field() -> None:
    """Section C prints ~300 lines of effective config; the handful of values
    an operator actually changed is what triage reads."""
    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _config_diff_from_defaults

    cfg = AppConfig()
    cfg.video_source_type = "rtsp"
    cfg.controlled_marker_ids = [1, 2]
    lines = _config_diff_from_defaults(cfg)
    assert 'video_source_type = "rtsp"  (default "testpattern")' in lines
    assert "controlled_marker_ids = [1, 2]  (default [])" in lines


def test_config_diff_from_defaults_walks_nested_sections() -> None:
    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _config_diff_from_defaults

    cfg = AppConfig()
    default_pitch = AppConfig().camera.pitch
    cfg.camera.pitch = default_pitch - 20.0
    assert [line for line in _config_diff_from_defaults(cfg) if line.startswith("camera.pitch =")]


def test_config_diff_from_defaults_redacts_a_credential_field() -> None:
    """The diff must not reopen the leak the dump closed - it is the same
    artefact, attached to the same public issues."""
    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _config_diff_from_defaults

    cfg = AppConfig()
    cfg.rtsp_password = "hunter2"
    lines = _config_diff_from_defaults(cfg)
    joined = "\n".join(lines)
    assert "hunter2" not in joined
    assert "rtsp_password = ***  (default (empty))" in lines


def test_config_diff_from_defaults_strips_userinfo_from_a_uri_field() -> None:
    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _config_diff_from_defaults

    cfg = AppConfig()
    cfg.rtsp_url = "rtsp://admin:hunter2@198.51.100.10:554/video/stream1"
    joined = "\n".join(_config_diff_from_defaults(cfg))
    assert "hunter2" not in joined
    assert "rtsp://198.51.100.10:554/video/stream1" in joined


def test_config_diff_from_defaults_bounds_a_long_value() -> None:
    """One edited zone list must not swamp the section the diff exists to make
    skimmable."""
    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _config_diff_from_defaults

    cfg = AppConfig()
    cfg.psn_system_name = "x" * 400
    line = next(line for line in _config_diff_from_defaults(cfg) if line.startswith("psn_system_name"))
    assert "chars)" in line
    assert len(line) < 300


def test_config_diff_from_defaults_reports_a_key_absent_from_defaults() -> None:
    """A subtree with no counterpart in a fresh config has nothing to recurse
    against, so it is compared whole rather than silently skipped."""
    from openfollow.web.routes import _walk_config_diff

    assert _walk_config_diff({"added": {"a": 1}}, {}, "") == ["added = {'a': 1}  (default None)"]


# ---------------------------------------------------------------------------
# Active video-source endpoint (diagnostics reachability section)
# ---------------------------------------------------------------------------


def test_active_source_endpoint_resolves_through_the_plugin_registry() -> None:
    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _active_source_endpoint

    cfg = AppConfig()
    cfg.video_source_type = "rtsp"
    cfg.rtsp_url = "rtsp://198.51.100.10:554/video/stream1"
    assert _active_source_endpoint(cfg) == {
        "host": "198.51.100.10",
        "port": 554,
        "connection_oriented": True,
        "source_type": "rtsp",
        "problem": "",
    }


def test_active_source_endpoint_is_none_for_a_local_source() -> None:
    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _active_source_endpoint

    cfg = AppConfig()
    cfg.video_source_type = "testpattern"
    assert _active_source_endpoint(cfg) is None


def test_active_source_endpoint_reports_an_unknown_source_type_as_a_fault() -> None:
    """A hand-edited config can name a plugin that is not installed. That is
    not the same as "this input dials nothing", and reporting it as such hid
    the actual fault behind a reassuring line."""
    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _active_source_endpoint

    cfg = AppConfig()
    cfg.video_source_type = "no-such-plugin"
    endpoint = _active_source_endpoint(cfg)
    assert endpoint is not None
    assert "not a registered video input" in endpoint["problem"]


def test_active_source_endpoint_reports_an_unusable_port_rather_than_a_default() -> None:
    """Substituting 554 would have the bundle probe - and possibly report
    success for - an endpoint the pipeline never opens."""
    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _active_source_endpoint

    cfg = AppConfig()
    cfg.video_source_type = "rtsp"
    cfg.rtsp_url = "rtsp://cam.local:notaport/stream"
    endpoint = _active_source_endpoint(cfg)
    assert endpoint is not None
    assert endpoint["port"] == 0
    assert "port is not a usable number" in endpoint["problem"]


def test_active_source_endpoint_lets_a_plugin_failure_surface(monkeypatch) -> None:
    """A parser that raises is a failure, not an absence. Swallowing it here
    made the section say the input dials no remote host, which is a lie; the
    collector wraps this provider and reports it as unavailable instead, so
    the bundle still never raises."""
    import pytest as _pytest

    from openfollow.configuration import AppConfig
    from openfollow.video.inputs import get_registry
    from openfollow.web import diagnostics
    from openfollow.web.routes import _active_source_endpoint

    plugin = get_registry()["rtsp"]

    def _boom(_config):
        raise ValueError("bad url")

    monkeypatch.setattr(plugin, "source_endpoint", _boom)
    cfg = AppConfig()
    cfg.video_source_type = "rtsp"
    with _pytest.raises(ValueError, match="bad url"):
        _active_source_endpoint(cfg)

    # ...and the bundle renders it rather than aborting.
    rows = diagnostics.collect_source_reachability(
        diagnostics.DiagnosticsProviders(source_endpoint=lambda: _active_source_endpoint(cfg))
    )
    assert "bad url" in "\n".join(rows)


# ---------------------------------------------------------------------------
# Config file provenance
# ---------------------------------------------------------------------------


def test_config_file_paths_resolves_a_relative_catalog_against_the_config_dir() -> None:
    """The app resolves it that way, so reporting the raw relative value would
    name a file that exists only if the reader shares our working directory."""
    from types import SimpleNamespace

    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _config_file_paths

    cfg = AppConfig()
    cfg.markers_catalog_path = "markers.toml"
    server = SimpleNamespace(config_path="/etc/openfollow/config.toml")
    assert _config_file_paths(server, cfg) == [
        "/etc/openfollow/config.toml",
        "/etc/openfollow/markers.toml",
    ]


def test_config_file_paths_keeps_an_absolute_catalog_as_configured() -> None:
    from types import SimpleNamespace

    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _config_file_paths

    cfg = AppConfig()
    cfg.markers_catalog_path = "/var/lib/openfollow/markers.toml"
    server = SimpleNamespace(config_path="/etc/openfollow/config.toml")
    assert _config_file_paths(server, cfg)[1] == "/var/lib/openfollow/markers.toml"


def test_config_file_paths_falls_back_to_the_default_catalog_name() -> None:
    from types import SimpleNamespace

    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _config_file_paths

    cfg = AppConfig()
    cfg.markers_catalog_path = ""
    server = SimpleNamespace(config_path="/etc/openfollow/config.toml")
    assert _config_file_paths(server, cfg)[1] == "/etc/openfollow/markers.toml"


def test_detection_models_dir_points_at_the_models_subdirectory() -> None:
    from openfollow.configuration import AppConfig
    from openfollow.web.routes import _detection_models_dir

    cfg = AppConfig()
    cfg.detection.storage_path = "/mnt/nvme/openfollow/yolo"
    cfg.detection.model = "yolo26n.onnx"
    assert _detection_models_dir(cfg) == {
        "dir": "/mnt/nvme/openfollow/yolo/models",
        "configured": "yolo26n.onnx",
    }


# ---------------------------------------------------------------------------
# Interface labels name this box's adapters: they never travel, and a reset clears them.
# ---------------------------------------------------------------------------


def test_interface_labels_are_not_exported() -> None:
    cfg = AppConfig(interface_labels={"eth0": "Production"})
    assert "interface_labels" not in _config_dict_redacted(cfg)


def test_an_import_keeps_this_stations_interface_labels() -> None:
    from openfollow.web.routes import _apply_import_data

    current = AppConfig(interface_labels={"eth0": "Production"})
    new = _apply_import_data(current, {"interface_labels": {"eth0": "Foreign", "eth1": "Elsewhere"}})
    assert new.interface_labels == {"eth0": "Production"}


def test_restoring_defaults_clears_the_interface_labels() -> None:
    from openfollow.web.routes import reset_config_to_defaults

    current = AppConfig(psn_source_iface="eth0", interface_labels={"eth0": "Production"})
    reset = reset_config_to_defaults(current)
    assert reset.interface_labels == {}
    # The station pin it keeps still names the same adapter, labelled or not.
    assert reset.psn_source_iface == "eth0"


# ---------------------------------------------------------------------------
# The Surface Lock locks this station only: it never travels, and a reset clears it.
# ---------------------------------------------------------------------------


def test_the_surface_lock_is_not_exported() -> None:
    assert "surface_locked" not in _config_dict_redacted(AppConfig(surface_locked=True))


def test_a_pushed_general_section_cannot_lock_this_station() -> None:
    from openfollow.web.routes import apply_section_data

    data = strip_device_local_fields("general", {"surface_locked": True, "psn_system_name": "Stage"})
    assert "surface_locked" not in data
    cfg = AppConfig()
    apply_section_data(cfg, "general", {"surface_locked": True})
    assert cfg.surface_locked is False


@pytest.mark.parametrize("locked", [False, True])
def test_an_import_keeps_this_stations_surface_lock(locked: bool) -> None:
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(AppConfig(surface_locked=locked), {"surface_locked": not locked})
    assert new.surface_locked is locked


def test_restoring_defaults_unlocks_the_surface() -> None:
    from openfollow.web.routes import reset_config_to_defaults

    assert reset_config_to_defaults(AppConfig(surface_locked=True)).surface_locked is False


# ---------------------------------------------------------------------------
# The keyboard layout names the keyboard plugged into this box: it never travels, and a reset clears it.
# ---------------------------------------------------------------------------


def _with_keyboard_layout(layout: str = "de", variant: str = "nodeadkeys") -> AppConfig:
    cfg = AppConfig()
    cfg.controller.keyboard_layout = layout
    cfg.controller.keyboard_variant = variant
    return cfg


def test_the_keyboard_layout_is_not_exported() -> None:
    controller = _config_dict_redacted(_with_keyboard_layout())["controller"]
    assert "keyboard_layout" not in controller
    assert "keyboard_variant" not in controller
    # The rest of the section still travels.
    assert controller["key_reset"] == "x"


@pytest.mark.parametrize("section", ["controller", "gamepad", "keyboard", "mouse"])
def test_the_keyboard_layout_is_never_pushed_to_a_peer(section: str) -> None:
    """Every section that writes the controller config takes the two fields, so each one strips them."""
    pushed = strip_device_local_fields(
        section, {"keyboard_layout": "de", "keyboard_variant": "nodeadkeys", "key_reset": "c"}
    )
    assert pushed == {"key_reset": "c"}


def test_an_import_keeps_this_stations_keyboard_layout() -> None:
    from openfollow.web.routes import _apply_import_data

    current = _with_keyboard_layout("de", "nodeadkeys")
    new = _apply_import_data(
        current, {"controller": {"keyboard_layout": "jp", "keyboard_variant": "OADG109A", "key_reset": "c"}}
    )
    assert (new.controller.keyboard_layout, new.controller.keyboard_variant) == ("de", "nodeadkeys")
    assert new.controller.key_reset == "c"


def test_restoring_defaults_returns_the_keyboard_layout_to_system() -> None:
    from openfollow.web.routes import reset_config_to_defaults

    reset = reset_config_to_defaults(_with_keyboard_layout())
    assert (reset.controller.keyboard_layout, reset.controller.keyboard_variant) == ("", "")


# ---------------------------------------------------------------------------
# Station FQDN: saved from the General form, accepted as a host, never carried off the box.
# ---------------------------------------------------------------------------

_FQDN = "of-1.stage.example.com"


@pytest.mark.parametrize(
    ("posted", "stored"),
    [
        ("Of-1.Stage.Example.COM.", _FQDN),
        ("", ""),
        ("of-1.local", "other.example.com"),
        ("192.0.2.10", "other.example.com"),
        ("of-1", "other.example.com"),
    ],
    ids=["canonicalised", "blank-clears", "mdns-kept-out", "ip-kept-out", "one-label-kept-out"],
)
def test_the_general_form_saves_a_station_fqdn_only_when_it_is_valid(posted: str, stored: str) -> None:
    """A crafted POST past the blur check must not store a name the config load would blank."""
    cfg = AppConfig(station_fqdn="other.example.com")
    apply_section_data(cfg, "general", {"station_fqdn": posted})
    assert cfg.station_fqdn == stored


def test_the_general_form_leaves_the_fqdn_alone_when_it_does_not_post_it() -> None:
    cfg = AppConfig(station_fqdn=_FQDN)
    apply_section_data(cfg, "general", {"psn_system_name": "Stage Left"})
    assert cfg.station_fqdn == _FQDN


def test_the_configured_fqdn_is_an_accepted_host() -> None:
    from openfollow.web.routes import _allowed_request_hosts

    assert _FQDN in _allowed_request_hosts(_FQDN)
    assert _FQDN not in _allowed_request_hosts()


@pytest.mark.parametrize("host", [_FQDN, "OF-1.Stage.Example.COM", _FQDN + "."])
def test_a_change_through_the_configured_fqdn_is_accepted(bound_request, host: str) -> None:
    """Compared the way DNS compares names: case-insensitive, root dot ignored."""
    from openfollow.web.routes import _host_refusal

    bound_request(SERVER_ADDR="192.0.2.10")
    assert _host_refusal(host, _FQDN) is None
    assert _host_refusal(host, "") is not None


def test_a_change_through_another_name_is_still_refused_with_an_fqdn_set(bound_request) -> None:
    from openfollow.web.routes import _host_refusal

    bound_request(SERVER_ADDR="192.0.2.10")
    refusal = _host_refusal("station.example.com", _FQDN)
    assert refusal is not None
    assert refusal.message == "This station does not accept changes made through station.example.com."


@pytest.mark.parametrize("host_header", [f"{_FQDN}:8080", "Of-1.Stage.Example.COM", f"{_FQDN}."])
def test_a_page_opened_by_the_configured_fqdn_warns_of_nothing(bound_request, host_header: str) -> None:
    from openfollow.web.routes import _page_host_context

    bound_request(REQUEST_METHOD="GET", HTTP_HOST=host_header)
    assert _page_host_context(AppConfig(station_fqdn=_FQDN))["host_refusal"] is None
    assert _page_host_context(AppConfig())["host_refusal"] is not None


@pytest.mark.parametrize("current", [_FQDN, ""], ids=["named", "unnamed"])
def test_an_import_never_gives_this_station_another_stations_fqdn(current: str) -> None:
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(AppConfig(station_fqdn=current), {"station_fqdn": "foreign.example.com"})
    assert new.station_fqdn == current


_GOOD_MARKS = [
    {"id": 1, "kind": "known", "x": 5.0, "y": 0.0, "z": 0.0, "pin": [0.81, 0.94]},
    {"id": 2, "kind": "known", "x": -5.0, "y": 0.0, "z": 0.0, "pin": [0.14, 0.95]},
    {
        "id": 3,
        "kind": "triangulated",
        "from_a": 1,
        "from_b": 2,
        "distance_a": 21.4,
        "distance_b": 23.9,
        "z": 0.0,
        "pin": [0.4, 0.2],
    },
]


def test_calibration_marks_arrive_through_the_camera_section() -> None:
    cfg = AppConfig()
    data = {"calibration_mode": "advanced", "calibration_marks": [*_GOOD_MARKS, {**_GOOD_MARKS[0], "id": 4, "x": None}]}
    assert apply_section_data(cfg, "camera", data)
    assert cfg.camera.calibration_mode == "advanced"
    assert [(m.id, m.kind) for m in cfg.camera.calibration_marks] == [(1, "known"), (2, "known"), (3, "triangulated")]


_SOLVED = ("pos_x", "pos_y", "pos_z", "pitch", "yaw", "roll", "fov")


_RECORD = {
    "calibration_lens_rating": "good",
    "calibration_time": "2026-10-25T11:04:00+01:00",
    "calibration_source": "RTSP: rtsp://192.0.2.10/stream",
}


def _calibrated() -> AppConfig:
    cfg = AppConfig()
    apply_section_data(cfg, "camera", {"calibration_mode": "advanced", "calibration_marks": _GOOD_MARKS, **_RECORD})
    cfg.camera.calibration_height = 9.8
    return cfg


def _record(camera) -> dict[str, str]:
    return {name: getattr(camera, name) for name in _RECORD}


@pytest.mark.parametrize("name", _SOLVED)
def test_a_pose_or_fov_changed_without_marks_clears_the_calibration(name: str) -> None:
    cfg = _calibrated()
    assert apply_section_data(cfg, "camera", {name: getattr(cfg.camera, name) + 1.0})
    camera = cfg.camera
    assert (camera.calibration_mode, camera.calibration_marks, camera.calibration_height) == ("simple", [], None)
    assert _record(camera) == dict.fromkeys(_RECORD, "")


@pytest.mark.parametrize(
    ("posted", "expected"), [("10", 10.0), (2, 5.0), (500, 100.0), ("abc", 12.0), (None, 12.0), (True, 12.0)]
)
def test_the_point_accuracy_arrives_through_the_camera_section(posted, expected: float) -> None:
    cfg = AppConfig()
    cfg.camera.calibration_point_accuracy_mm = 12.0
    assert apply_section_data(cfg, "camera", {"calibration_point_accuracy_mm": posted})
    assert cfg.camera.calibration_point_accuracy_mm == expected


def test_a_cleared_calibration_keeps_the_point_accuracy() -> None:
    """It describes how the venue was measured, not one calibration."""
    cfg = _calibrated()
    cfg.camera.calibration_point_accuracy_mm = 10.0
    assert apply_section_data(cfg, "camera", {"pos_x": cfg.camera.pos_x + 1.0})
    assert (cfg.camera.calibration_marks, cfg.camera.calibration_point_accuracy_mm) == ([], 10.0)


@pytest.mark.parametrize("name", ["lens_k1", "lens_k2", "lens_cx", "lens_cy"])
def test_a_lens_changed_without_its_rating_clears_only_the_rating(name: str) -> None:
    """The rating describes the lens it was measured for; the points still describe the pose."""
    cfg = _calibrated()
    apply_section_data(cfg, "camera", {name: 0.01})
    assert (len(cfg.camera.calibration_marks), _record(cfg.camera)) == (3, {**_RECORD, "calibration_lens_rating": ""})


def test_a_lens_written_with_its_rating_keeps_it() -> None:
    cfg = _calibrated()
    apply_section_data(cfg, "camera", {"lens_k1": -0.1, "calibration_lens_rating": "loaded"})
    assert _record(cfg.camera) == {**_RECORD, "calibration_lens_rating": "loaded"}


def test_marks_written_with_their_record_keep_it() -> None:
    cfg = _calibrated()
    record = {"calibration_lens_rating": "user_input", "calibration_time": "2026-10-26T09:30:00-02:30"}
    apply_section_data(
        cfg, "camera", {"pos_x": 2.0, "calibration_marks": _GOOD_MARKS, **record, "calibration_source": "NDI®: Stage"}
    )
    assert _record(cfg.camera) == {**record, "calibration_source": "NDI®: Stage"}


@pytest.mark.parametrize("name", list(_RECORD))
@pytest.mark.parametrize("raw", ["missing", None, 3, ["good"]], ids=["missing", "none", "number", "list"])
def test_marks_written_without_one_of_their_record_clear_it(name: str, raw: object) -> None:
    """The record describes the marks it came with, never ones another write brought."""
    cfg = _calibrated()
    data = {"calibration_marks": _GOOD_MARKS, **_RECORD}
    if raw == "missing":
        del data[name]
    else:
        data[name] = raw
    apply_section_data(cfg, "camera", data)
    assert _record(cfg.camera) == {**_RECORD, name: ""}


@pytest.mark.parametrize("raw", ["DSL", None, {"id": 1}])
def test_a_pose_changed_with_marks_that_are_not_a_list_clears_the_calibration(raw: object) -> None:
    cfg = _calibrated()
    apply_section_data(cfg, "camera", {"pos_x": 1.0, "calibration_marks": raw})
    assert cfg.camera.calibration_marks == []


@pytest.mark.parametrize(
    "data",
    [{}, {"pos_x": 0.0}, {"lens_k1": 0.0, "calibration_height": 9.8}],
    ids=["nothing", "same pose", "same lens"],
)
def test_a_camera_write_that_keeps_the_pose_keeps_the_calibration(data: dict) -> None:
    cfg = _calibrated()
    apply_section_data(cfg, "camera", data)
    camera = cfg.camera
    assert (camera.calibration_mode, len(camera.calibration_marks), camera.calibration_height) == ("advanced", 3, 9.8)
    assert _record(camera) == _RECORD


def test_a_pose_written_with_its_marks_keeps_them() -> None:
    cfg = _calibrated()
    apply_section_data(cfg, "camera", {"pos_x": 2.0, "yaw": 15.0, "calibration_marks": _GOOD_MARKS[:2]})
    assert (cfg.camera.pos_x, [m.id for m in cfg.camera.calibration_marks]) == (2.0, [1, 2])


def test_another_section_never_touches_the_calibration() -> None:
    cfg = _calibrated()
    apply_section_data(cfg, "grid", {"spacing": 0.5})
    assert len(cfg.camera.calibration_marks) == 3
    assert _record(cfg.camera) == _RECORD


@pytest.mark.parametrize("raw", ["DSL", 3, None, {"id": 1}])
def test_calibration_marks_that_are_not_a_list_keep_the_saved_ones(raw: object) -> None:
    cfg = _calibrated()
    apply_section_data(cfg, "camera", {"calibration_marks": raw, "lens_k1": -0.1})
    assert [m.id for m in cfg.camera.calibration_marks] == [1, 2, 3]
    # The lens changed without its rating.
    assert (cfg.camera.lens_k1, _record(cfg.camera)) == (-0.1, {**_RECORD, "calibration_lens_rating": ""})


def test_a_calibration_mode_of_none_keeps_the_saved_one() -> None:
    cfg = AppConfig()
    apply_section_data(cfg, "camera", {"calibration_mode": "advanced", "calibration_marks": _GOOD_MARKS})
    apply_section_data(cfg, "camera", {"calibration_mode": None})
    assert (cfg.camera.calibration_mode, len(cfg.camera.calibration_marks)) == ("advanced", 3)


@pytest.mark.parametrize("raw", ["expert", "Advanced", "", 3, True])
def test_a_calibration_mode_off_the_list_reads_as_simple_and_keeps_only_corners(raw: object) -> None:
    cfg = AppConfig()
    apply_section_data(cfg, "camera", {"calibration_mode": "advanced", "calibration_marks": _GOOD_MARKS})
    apply_section_data(cfg, "camera", {"calibration_mode": raw})
    assert cfg.camera.calibration_mode == "simple"
    assert [m.id for m in cfg.camera.calibration_marks] == [1, 2]


@pytest.mark.parametrize(("raw", "expected"), [(9.8, 9.8), (12, 12.0), (-1.5, -1.5)])
def test_a_calibration_height_arrives_through_the_camera_section(raw: object, expected: float) -> None:
    cfg = AppConfig()
    assert apply_section_data(cfg, "camera", {"calibration_height": raw})
    assert cfg.camera.calibration_height == expected


def test_a_calibration_height_of_none_clears_the_saved_one() -> None:
    cfg = AppConfig()
    apply_section_data(cfg, "camera", {"calibration_height": 9.8})
    apply_section_data(cfg, "camera", {"calibration_height": None})
    assert cfg.camera.calibration_height is None


@pytest.mark.parametrize(
    "raw", [True, "abc", "12", [12.0], {"z": 1}], ids=["bool", "text", "numeric text", "list", "table"]
)
def test_a_calibration_height_that_is_no_number_keeps_the_saved_one(raw: object) -> None:
    cfg = AppConfig()
    apply_section_data(cfg, "camera", {"calibration_height": 9.8})
    apply_section_data(cfg, "camera", {"calibration_height": raw, "lens_k1": -0.1})
    assert (cfg.camera.calibration_height, cfg.camera.lens_k1) == (9.8, -0.1)


@pytest.mark.parametrize("raw", [10_000.5, -10_000.5, float("nan"), float("inf")], ids=["above", "below", "nan", "inf"])
def test_a_calibration_height_out_of_reach_is_dropped_by_the_section_write(raw: float) -> None:
    cfg = AppConfig()
    apply_section_data(cfg, "camera", {"calibration_height": 9.8})
    apply_section_data(cfg, "camera", {"calibration_height": raw})
    assert cfg.camera.calibration_height is None


def test_a_calibration_height_travels_with_an_export_and_an_import() -> None:
    from openfollow.web.routes import _apply_import_data

    camera = CameraConfig(calibration_mode="advanced", calibration_marks=_GOOD_MARKS, calibration_height=9.8)  # type: ignore[arg-type]
    exported = _config_dict_redacted(AppConfig(camera=camera))
    assert exported["camera"]["calibration_height"] == 9.8
    imported = _apply_import_data(AppConfig(), json.loads(json.dumps(exported)))
    assert imported.camera.calibration_height == 9.8


_CORNER_PINS = [[0.81, 0.94], [0.14, 0.95], [0.37, 0.61], [0.66, 0.6]]


def _station(width: float = 12.0, z_offset: float = 0.5) -> AppConfig:
    cfg = AppConfig()
    cfg.grid.width, cfg.grid.depth, cfg.grid.x_offset, cfg.grid.y_offset = width, 6.0, 1.0, 4.0
    cfg.grid.z_offset = z_offset
    return cfg


def test_calibration_marks_travel_with_an_export_and_an_import() -> None:
    """Not device-local: they describe the show's camera."""
    from openfollow.web.routes import _apply_import_data

    camera = CameraConfig(calibration_mode="advanced", calibration_marks=_GOOD_MARKS)  # type: ignore[arg-type]
    exported = _config_dict_redacted(AppConfig(camera=camera))
    assert [m["id"] for m in exported["camera"]["calibration_marks"]] == [1, 2, 3]
    imported = _apply_import_data(AppConfig(), json.loads(json.dumps(exported)))
    assert imported.camera.calibration_mode == "advanced"
    assert imported.camera.calibration_marks == camera.calibration_marks


def _simple_marks_at(width: float) -> list[dict]:
    hw = width / 2.0
    places = [(1.0 + hw, 1.0), (1.0 - hw, 1.0), (1.0 - hw, 7.0), (1.0 + hw, 7.0)]
    names = ("DSL", "DSR", "USR", "USL")
    return [
        {"id": i + 1, "name": n, "kind": "known", "x": x, "y": y, "z": 0.5, "pin": _CORNER_PINS[i]}
        for i, (n, (x, y)) in enumerate(zip(names, places, strict=True))
    ]


def test_simple_corners_follow_a_grid_write_and_lose_their_pins() -> None:
    cfg = _station()
    assert apply_section_data(
        cfg, "camera", {"calibration_mode": "simple", "calibration_marks": _simple_marks_at(12.0)}
    )
    assert [m.pin for m in cfg.camera.calibration_marks] == _CORNER_PINS
    assert apply_section_data(cfg, "grid", {"width": 10.0})
    assert [(m.x, m.y, m.pin) for m in cfg.camera.calibration_marks] == [
        (6.0, 1.0, []),
        (-4.0, 1.0, []),
        (-4.0, 7.0, []),
        (6.0, 7.0, []),
    ]


def test_a_grid_write_that_keeps_the_corners_keeps_their_pins() -> None:
    cfg = _station()
    assert apply_section_data(
        cfg, "camera", {"calibration_mode": "simple", "calibration_marks": _simple_marks_at(12.0)}
    )
    assert apply_section_data(cfg, "grid", {"spacing": 2.0})
    assert [m.pin for m in cfg.camera.calibration_marks] == _CORNER_PINS


def test_a_camera_write_with_corners_off_this_grid_moves_them_and_unpins_them() -> None:
    """A push from a station with another grid: its corners are this grid's, pinned on nothing here."""
    cfg = _station()
    assert apply_section_data(cfg, "camera", {"calibration_mode": "simple", "calibration_marks": _simple_marks_at(8.0)})
    assert [(m.x, m.pin) for m in cfg.camera.calibration_marks] == [(7.0, []), (-5.0, []), (-5.0, []), (7.0, [])]


def test_advanced_marks_never_follow_the_grid() -> None:
    cfg = _station()
    marks = [{**m, "kind": "known"} for m in _simple_marks_at(8.0)]
    assert apply_section_data(cfg, "camera", {"calibration_mode": "advanced", "calibration_marks": marks})
    assert apply_section_data(cfg, "grid", {"width": 10.0})
    assert [(m.x, m.pin) for m in cfg.camera.calibration_marks] == [
        (5.0, _CORNER_PINS[0]),
        (-3.0, _CORNER_PINS[1]),
        (-3.0, _CORNER_PINS[2]),
        (5.0, _CORNER_PINS[3]),
    ]


@pytest.mark.parametrize("how", ["import", "camera write"])
def test_unknown_camera_calibration_keys_are_dropped_by_a_write(how: str) -> None:
    from openfollow.web.routes import _apply_import_data

    station = _station()
    station.camera.calibration_height = 9.5
    point = {"corner_a": "DSL", "corner_b": "DSR", "distance_a": 21.4, "distance_b": 23.9, "pin_x": 0.4, "pin_y": 0.2}
    sent = {"lens_k1": -0.1, "corner_pins": _CORNER_PINS, "calibration_points": [point]}
    if how == "import":
        station = _apply_import_data(station, {"camera": sent})
    else:
        assert apply_section_data(station, "camera", sent)
    camera = station.camera
    assert (camera.lens_k1, camera.calibration_mode, camera.calibration_marks) == (-0.1, "simple", [])
    assert camera.calibration_height == 9.5
    exported = _config_dict_redacted(station)
    assert "corner_pins" not in exported["camera"]
    assert "calibration_points" not in exported["camera"]


def test_a_settings_file_restores_the_button_names() -> None:
    from openfollow.web.routes import _apply_import_data

    new = _apply_import_data(AppConfig(), {"controller": {"button_name_style": "playstation"}})

    assert new.controller.button_name_style == "playstation"


def test_a_push_leaves_this_stations_button_names() -> None:
    from openfollow.web.routes import _apply_import_data

    current = AppConfig()
    current.controller.button_name_style = "xbox"

    new = _apply_import_data(current, {"controller": {"button_name_style": "playstation"}}, pushed=True)

    assert new.controller.button_name_style == "xbox"


def test_prediction_profiles_travel_with_export_and_import() -> None:
    from openfollow.web.routes import _apply_import_data

    source = AppConfig(controlled_marker_ids=[1, 2], marker_prediction_profiles={1: "slow", 2: "fast"})
    payload = json.loads(json.dumps(_config_dict_redacted(source)))

    assert _apply_import_data(AppConfig(), payload).marker_prediction_profiles == {1: "slow", 2: "fast"}


def test_a_peer_push_keeps_the_receivers_own_profiles() -> None:
    """The chosen profiles belong to this station's marker selection, which a push leaves as it is."""
    from openfollow.web.routes import _apply_import_data

    source = AppConfig(controlled_marker_ids=[1], marker_prediction_profiles={1: "slow"})
    payload = json.loads(json.dumps(_config_dict_redacted(source)))
    receiver = AppConfig(controlled_marker_ids=[2], marker_prediction_profiles={2: "fast"})

    assert _apply_import_data(receiver, payload, pushed=True).marker_prediction_profiles == {2: "fast"}


@pytest.mark.parametrize("pushed", [False, True])
def test_the_profile_values_travel_with_a_file_and_with_a_push(pushed: bool) -> None:
    from openfollow.web.routes import _apply_import_data

    source = AppConfig()
    source.marker.medium_prediction_ms, source.marker.medium_reversal = 420, "ahead"
    payload = json.loads(json.dumps(_config_dict_redacted(source)))

    imported = _apply_import_data(AppConfig(), payload, pushed=pushed).marker
    assert (imported.medium_prediction_ms, imported.medium_reversal) == (420, "ahead")


def test_an_import_without_prediction_profiles_keeps_the_current_ones() -> None:
    from openfollow.web.routes import _apply_import_data

    current = AppConfig(controlled_marker_ids=[1], marker_prediction_profiles={1: "slow"})
    assert _apply_import_data(current, {}).marker_prediction_profiles == {1: "slow"}


@pytest.mark.parametrize("raw", [None, "abc", 5, {"1": "FAST", "x": "slow", "2": "turbo", "3": 2}])
def test_an_imported_profile_map_is_coerced(raw: object) -> None:
    from openfollow.web.routes import _apply_import_data

    expected = {1: "fast"} if isinstance(raw, dict) else {}
    current = AppConfig(controlled_marker_ids=[1, 2, 3])
    assert _apply_import_data(current, {"marker_prediction_profiles": raw}).marker_prediction_profiles == expected


# --------------------------------------------------------------------------- #
# Picture orientation
# --------------------------------------------------------------------------- #

_MASK = [[0.1, 0.2], [0.6, 0.2], [0.6, 0.9]]


def _oriented_station(orientation: str = "normal") -> AppConfig:
    from openfollow.configuration import DetectionMaskConfig

    cfg = _calibrated()
    cfg.video_source_type = "rtsp"
    cfg.rtsp_orientation = orientation
    cfg.camera.lens_k1, cfg.camera.lens_cx, cfg.camera.lens_cy = -0.1, 0.04, -0.02
    cfg.detection.masks = [DetectionMaskConfig(name="Stage", vertices=[list(v) for v in _MASK])]
    return cfg


def _flat(vertices: list[list[float]]) -> list[float]:
    return [c for vertex in vertices for c in vertex]


def _calibration(camera) -> tuple:
    return (camera.calibration_mode, len(camera.calibration_marks), camera.calibration_height, _record(camera))


_CALIBRATED = ("advanced", 3, 9.8, _RECORD)
_UNCALIBRATED = ("simple", 0, None, dict.fromkeys(_RECORD, ""))


@pytest.mark.parametrize(
    ("posted", "stored"),
    [
        ("rotate_180", "rotate_180"),
        ("mirror_vertical", "mirror_vertical"),
        (" rotate_180 ", "rotate_180"),
        ("sideways", "mirror_horizontal"),
        ("rotate-180", "mirror_horizontal"),
        ("", "mirror_horizontal"),
        (None, "mirror_horizontal"),
        (180, "mirror_horizontal"),
        (True, "mirror_horizontal"),
    ],
)
def test_a_saved_picture_orientation_is_one_of_the_four(posted: object, stored: str) -> None:
    """A value that is none of them changes nothing: as Normal it would turn the picture and clear the calibration."""
    cfg = AppConfig(video_source_type="srt", srt_orientation="mirror_horizontal")
    assert apply_section_data(cfg, "video_source", {"srt_orientation": posted})
    assert cfg.srt_orientation == stored


@pytest.mark.parametrize(
    ("old", "new", "lens", "mask"),
    [
        ("normal", "rotate_180", (-0.04, 0.02), [[0.9, 0.8], [0.4, 0.8], [0.4, 0.1]]),
        ("normal", "mirror_horizontal", (-0.04, -0.02), [[0.9, 0.2], [0.4, 0.2], [0.4, 0.9]]),
        ("normal", "mirror_vertical", (0.04, 0.02), [[0.1, 0.8], [0.6, 0.8], [0.6, 0.1]]),
        ("mirror_horizontal", "rotate_180", (0.04, 0.02), [[0.1, 0.8], [0.6, 0.8], [0.6, 0.1]]),
        ("rotate_180", "normal", (-0.04, 0.02), [[0.9, 0.8], [0.4, 0.8], [0.4, 0.1]]),
    ],
)
def test_a_new_orientation_clears_the_calibration_and_turns_the_masks_and_lens_centre(
    old: str, new: str, lens: tuple[float, float], mask: list[list[float]]
) -> None:
    cfg = _oriented_station(old)
    assert apply_section_data(cfg, "video_source", {"rtsp_orientation": new})
    assert cfg.rtsp_orientation == new
    assert _calibration(cfg.camera) == _UNCALIBRATED
    assert (cfg.camera.lens_cx, cfg.camera.lens_cy) == pytest.approx(lens)
    assert cfg.camera.lens_k1 == pytest.approx(-0.1)
    assert _flat(cfg.detection.masks[0].vertices) == pytest.approx(_flat(mask))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("normal", "rotate_180"),
        ("rotate_180", "normal"),
        ("mirror_horizontal", "mirror_vertical"),
        ("normal", "mirror_horizontal"),
        ("rotate_180", "mirror_vertical"),
    ],
)
def test_a_new_orientation_leaves_the_pose_to_the_next_calibration(old: str, new: str) -> None:
    """A camera hung the other way round was moved: no pose can be worked out from the old one."""
    cfg = _oriented_station(old)
    cfg.camera.roll = 10.0
    pose = {k: getattr(cfg.camera, k) for k in ("pos_x", "pos_y", "pos_z", "pitch", "yaw", "roll", "fov")}
    assert apply_section_data(cfg, "video_source", {"rtsp_orientation": new})
    assert {k: getattr(cfg.camera, k) for k in pose} == pose
    assert _calibration(cfg.camera) == _UNCALIBRATED


def test_an_import_stores_only_one_of_the_four_for_every_input() -> None:
    from openfollow.web.routes import _apply_import_data

    data = _config_dict_redacted(_oriented_station("normal"))
    data["srt_orientation"] = "ROTATE_180"
    data["v4l2_orientation"] = 180
    imported = _apply_import_data(_oriented_station("normal"), json.loads(json.dumps(data)))
    assert (imported.srt_orientation, imported.v4l2_orientation) == ("normal", "normal")


def test_an_import_with_an_orientation_that_is_none_of_them_keeps_the_stations() -> None:
    """Neither the section apply nor the every-input pass reads it as Normal under turned masks."""
    from openfollow.web.routes import _apply_import_data

    data = _config_dict_redacted(_oriented_station("rotate_180"))
    data["rtsp_orientation"] = "ROTATE_180"
    data["srt_orientation"] = None
    station = _oriented_station("rotate_180")
    station.srt_orientation = "mirror_vertical"
    imported = _apply_import_data(station, json.loads(json.dumps(data)))
    assert (imported.rtsp_orientation, imported.srt_orientation) == ("rotate_180", "mirror_vertical")
    assert _flat(imported.detection.masks[0].vertices) == pytest.approx(_flat(_MASK))


def test_an_input_whose_orientation_the_config_does_not_hold_reads_as_normal(monkeypatch) -> None:  # noqa: ANN001
    import openfollow.video.inputs as inputs

    class _Plugin:
        @staticmethod
        def orientation_field_name() -> str:
            return "added_orientation"

    monkeypatch.setattr(inputs, "get_input_class", lambda _type: _Plugin)
    cfg = _oriented_station("normal")
    assert apply_section_data(cfg, "grid", {"width": 12})
    assert _calibration(cfg.camera) == _CALIBRATED


@pytest.mark.parametrize(
    "data",
    [
        {"rtsp_orientation": "rotate_180", "rtsp_url": "rtsp://192.0.2.21/stream"},
        {"rtsp_orientation": "bogus-but-normal-before"},
        {"srt_orientation": "mirror_horizontal"},
        {"stall_timeout": "4"},
    ],
)
def test_a_save_that_keeps_the_active_inputs_orientation_keeps_the_calibration(data: dict) -> None:
    before = "rotate_180" if data.get("rtsp_orientation") == "rotate_180" else "normal"
    cfg = _oriented_station(before)
    assert apply_section_data(cfg, "video_source", data)
    assert _calibration(cfg.camera) == _CALIBRATED
    assert (cfg.camera.lens_cx, cfg.camera.lens_cy) == pytest.approx((0.04, -0.02))
    assert _flat(cfg.detection.masks[0].vertices) == pytest.approx(_flat(_MASK))


@pytest.mark.parametrize("posted", ["rotate-180", None, 180])
def test_an_orientation_that_is_none_of_them_keeps_the_calibration(posted: object) -> None:
    cfg = _oriented_station("rotate_180")
    assert apply_section_data(cfg, "video_source", {"rtsp_orientation": posted})
    assert cfg.rtsp_orientation == "rotate_180"
    assert _calibration(cfg.camera) == _CALIBRATED
    assert _flat(cfg.detection.masks[0].vertices) == pytest.approx(_flat(_MASK))


def test_another_input_with_another_orientation_is_not_an_orientation_change() -> None:
    """The picture is a different camera's; what was stored is for the source type, not turned."""
    cfg = _oriented_station("normal")
    cfg.srt_orientation = "rotate_180"
    assert apply_section_data(cfg, "video_source", {"video_source_type": "srt"})
    assert cfg.video_source_type == "srt"
    assert _flat(cfg.detection.masks[0].vertices) == pytest.approx(_flat(_MASK))
    assert (cfg.camera.lens_cx, cfg.camera.lens_cy) == pytest.approx((0.04, -0.02))


@pytest.mark.parametrize(
    ("held", "posted", "flipped"), [("rotate_180", "normal", True), ("normal", "mirror_vertical", False)]
)
def test_switching_to_an_input_with_a_new_orientation_turns_what_is_stored(
    held: str, posted: str, flipped: bool
) -> None:
    """The input switched to is judged against what it held: its picture turns over in the same save."""
    cfg = _oriented_station("normal")
    cfg.srt_orientation = held
    assert apply_section_data(cfg, "video_source", {"video_source_type": "srt", "srt_orientation": posted})
    assert _calibration(cfg.camera) == _UNCALIBRATED
    turned_x = [1.0 - x if flipped else x for x, _y in _MASK]
    assert _flat(cfg.detection.masks[0].vertices) == pytest.approx(
        _flat([[x, 1.0 - y] for x, (_x, y) in zip(turned_x, _MASK, strict=True)])
    )
    assert (cfg.camera.lens_cx, cfg.camera.lens_cy) == pytest.approx((-0.04 if flipped else 0.04, 0.02))


def test_an_import_keeps_the_files_calibration_and_masks_under_a_new_orientation() -> None:
    """The file's calibration was solved on its own corrected picture."""
    from openfollow.web.routes import _apply_import_data

    exported = _config_dict_redacted(_oriented_station("rotate_180"))
    imported = _apply_import_data(_oriented_station("normal"), json.loads(json.dumps(exported)))
    assert imported.rtsp_orientation == "rotate_180"
    assert _calibration(imported.camera) == _CALIBRATED
    assert (imported.camera.lens_cx, imported.camera.lens_cy) == pytest.approx((0.04, -0.02))
    assert _flat(imported.detection.masks[0].vertices) == pytest.approx(_flat(_MASK))


def _before_orientations(cfg: AppConfig) -> dict:
    return {k: v for k, v in _config_dict_redacted(cfg).items() if not k.endswith("_orientation")}


def test_an_import_from_before_orientations_brings_the_unturned_picture_its_calibration_was_made_on() -> None:
    from openfollow.web.routes import _apply_import_data

    imported = _apply_import_data(_oriented_station("rotate_180"), _before_orientations(_oriented_station("normal")))
    assert imported.rtsp_orientation == "normal"
    assert _calibration(imported.camera) == _CALIBRATED
    assert _flat(imported.detection.masks[0].vertices) == pytest.approx(_flat(_MASK))


@pytest.mark.parametrize(("pushed", "without"), [(True, ()), (False, ("video_source_type",))], ids=["push", "part"])
def test_a_push_or_a_part_of_an_export_leaves_the_orientation_alone(pushed: bool, without: tuple[str, ...]) -> None:
    from openfollow.web.routes import _apply_import_data

    data = {k: v for k, v in _before_orientations(_oriented_station("normal")).items() if k not in without}
    assert _apply_import_data(_oriented_station("rotate_180"), data, pushed=pushed).rtsp_orientation == "rotate_180"


@pytest.mark.parametrize("up", [3, "Z", "sideways", True])
def test_apply_section_data_psn_reads_an_unknown_up_axis_as_z_up(up: object) -> None:
    cfg = AppConfig(psn_axes_up="y_upstage")
    apply_section_data(cfg, "psn", {"psn_axes_up": up})
    assert cfg.psn_axes_up == "z"


def test_apply_section_data_psn_keeps_the_up_axis_on_none() -> None:
    cfg = AppConfig(psn_axes_up="y_upstage")
    apply_section_data(cfg, "psn", {"psn_axes_up": None})
    assert cfg.psn_axes_up == "y_upstage"


@pytest.mark.parametrize("raw", [None, "abc", 1, [True]])
def test_apply_section_data_psn_keeps_a_switch_it_cannot_read(raw: object) -> None:
    cfg = AppConfig(psn_axes_flip_x=True, psn_axes_swap_xy=False)
    apply_section_data(cfg, "psn", {"psn_axes_flip_x": raw, "psn_axes_swap_xy": raw})
    assert (cfg.psn_axes_flip_x, cfg.psn_axes_swap_xy) == (True, False)


def test_apply_section_data_psn_leaves_absent_axes_alone() -> None:
    cfg = AppConfig(psn_axes_up="y_upstage", psn_axes_flip_z=True)
    apply_section_data(cfg, "psn", {"psn_system_name": "Truss"})
    assert cfg.psn_axis_map.code == "X,Z,-Y"
