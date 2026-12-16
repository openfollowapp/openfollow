# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Status & Diagnostics alerts: the boxes carry no role, one announcer speaks them."""

from __future__ import annotations

from typing import Any

import pytest
from bottle import html_escape, template

from openfollow.axes import PSN_AXES_STEP
from openfollow.input.mouse3d_status import DeviceState, Mouse3DDeviceStatus, Mouse3DStatus
from openfollow.send_health import LOCAL_NETWORK_ACTION, LOCAL_NETWORK_TEXT
from openfollow.video.source_limits import OverLimit, SourceReading, limits_snapshot
from openfollow.web import server as _server_module  # noqa: F401 - registers tpl path
from openfollow.web.live_alerts import diagnostics_alerts
from tests._status_boxes import render_alerts, render_boxes

pytestmark = pytest.mark.unit

_MISSING_PAD = {
    "controller_index": 1,
    "state": "missing",
    "marker_id": 5,
    "name": "Xbox Wireless Controller",
    "port_label": "USB 2, port 2",
}


_LOCAL_NETWORK = {"text": LOCAL_NETWORK_TEXT, "action": LOCAL_NETWORK_ACTION}


def _stats(**sections: Any) -> dict[str, Any]:
    stats: dict[str, Any] = {"video": {"connected": True}, "controllers": {"items": []}, "tracking": {}}
    stats.update(sections)
    return stats


def _every_box() -> dict[str, Any]:
    return _stats(
        video={
            "connected": False,
            "failure": "unreachable",
            "failure_text": "Nothing answered at the camera's address.",
            "failure_action": "Check the address and port.",
            "error_message": "Could not open resource for reading.",
        },
        controllers={"items": [{"controller_index": 0, "state": "connected"}, _MISSING_PAD]},
        tracking={"enabled": True, "missing_deps": ["onnxruntime"]},
        network={
            "alerts": [
                _LOCAL_NETWORK,
                {"text": "PSN: eth0.10 is down", "action": "Check the cable."},
                {"text": "OTP output: eth1 is down", "action": ""},
            ]
        },
    )


def test_everything_the_boxes_say_is_spoken_in_page_order() -> None:
    assert diagnostics_alerts(_every_box()).spoken() == [
        "Nothing answered at the camera's address. Check the address and port.",
        "macOS refuses this station's network sends. "
        "Turn on OpenFollow under System Settings → Privacy & Security → Local Network.",
        "PSN: eth0.10 is down. Check the cable.",
        "OTP output: eth1 is down",
        "C2 missing · marker 5 · Xbox Wireless Controller (USB 2, port 2)",
        "Missing packages: onnxruntime. Install them from the Person Detection section, then restart.",
    ]


@pytest.mark.parametrize(
    ("video", "expected"),
    [
        ({"connected": True, "error_message": "stale"}, None),
        ({"connected": False}, None),
        ({"connected": False, "error_message": "raw", "failure": "unknown", "failure_text": "hidden"}, ("raw", "")),
        ({"connected": False, "failure": "none", "failure_text": "stale", "error_message": "raw"}, ("raw", "")),
    ],
    ids=["connected", "no-reason", "unknown-shows-raw", "none-shows-raw"],
)
def test_the_video_alert_matches_the_box(video: dict[str, Any], expected: tuple[str, str] | None) -> None:
    assert diagnostics_alerts(_stats(video=video)).video == expected


def test_a_controller_line_leaves_out_what_it_does_not_know() -> None:
    alerts = diagnostics_alerts(_stats(controllers={"items": [{"controller_index": 2, "state": "missing"}]}))
    assert alerts.controllers == ("C3 missing",)


@pytest.mark.parametrize(
    "network",
    [{}, {"alerts": []}, {"alerts": [{"text": "", "action": "stray"}]}],
    ids=["no-block", "no-rows", "empty-row"],
)
def test_no_network_row_says_nothing(network: dict[str, Any]) -> None:
    assert diagnostics_alerts(_stats(network=network)).network == ()


@pytest.mark.parametrize(
    ("row", "spoken"),
    [
        ({"text": "PSN: eth0 is down", "action": "Check the cable."}, "PSN: eth0 is down. Check the cable."),
        ({"text": "Sends stopped.", "action": "Check the cable."}, "Sends stopped. Check the cable."),
        ({"text": "Is it down?", "action": "Check the cable."}, "Is it down? Check the cable."),
        ({"text": "PSN: eth0 is down", "action": ""}, "PSN: eth0 is down"),
    ],
    ids=["no-stop", "stop", "question", "no-action"],
)
def test_a_row_and_its_next_step_are_read_as_two_sentences(row: dict[str, str], spoken: str) -> None:
    assert diagnostics_alerts(_stats(network={"alerts": [row]})).spoken() == [spoken]


def test_a_network_row_moving_on_is_announced_again() -> None:
    first = diagnostics_alerts(_stats(network={"alerts": [_LOCAL_NETWORK]})).key()
    cleared = diagnostics_alerts(_stats(network={"alerts": []})).key()
    assert first != cleared


def test_switched_off_detection_raises_no_alert() -> None:
    assert diagnostics_alerts(_stats(tracking={"enabled": False, "missing_deps": ["onnxruntime"]})).detection is None


def test_the_key_changes_only_with_what_is_said() -> None:
    first = diagnostics_alerts(_every_box()).key()
    assert diagnostics_alerts(_every_box()).key() == first
    changed = _every_box()
    changed["tracking"]["missing_deps"] = ["onnxruntime", "opencv-python"]
    assert diagnostics_alerts(changed).key() != first
    # A metric the boxes don't show moving on is not a change.
    moved = _every_box()
    moved["system"] = {"cpu_percent": 91.0}
    assert diagnostics_alerts(moved).key() == first


def test_the_panel_boxes_carry_no_role() -> None:
    html = render_boxes(_every_box())
    assert html.count('class="notice error"') == 6
    assert "role=" not in html
    assert "aria-live" not in html


def test_the_announcer_speaks_them_and_polls_with_its_key() -> None:
    stats = _every_box()
    html = render_alerts(stats)
    alerts = diagnostics_alerts(stats)
    assert html.startswith(
        '<div id="diagnostics-alerts" class="visually-hidden" role="alert" aria-live="assertive" aria-atomic="true"'
    )
    assert f'hx-get="/section/diagnostics/alerts?key={alerts.key()}"' in html
    assert 'hx-swap="outerHTML"' in html
    for line in alerts.spoken():
        assert f"<p>{html_escape(line)}</p>" in html


def test_a_quiet_announcer_says_nothing() -> None:
    assert "<p>" not in render_alerts(_stats())


def test_the_video_source_box_keeps_its_polite_role() -> None:
    html = template(
        "partials/video_error_box",
        failure_text="Nothing answered.",
        error_message="",
        action="",
        token="t",
        scope="source",
        live="status",
    )
    assert 'role="status" aria-live="polite" aria-atomic="true"' in html


def _power(**flags: bool | None) -> dict[str, Any]:
    power: dict[str, Any] = {
        "available": True,
        "under_voltage": False,
        "throttled": False,
        "under_voltage_since_boot": False,
        "throttled_since_boot": False,
    }
    power.update(flags)
    return _stats(system={"power": power})


_UV_NOW = (
    "error",
    "Power supply under voltage now.",
    "Use a 5 V 5 A supply or unplug bus-powered USB devices.",
)
_HOT_NOW = ("error", "CPU throttled now: the Pi is too hot.", "Check the fan and airflow.")
_UV_PAST = ("caution", "Under voltage reported since the station last started.", "")
_HOT_PAST = ("caution", "CPU throttling reported since the station last started.", "")


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ({}, []),
        ({"under_voltage": True, "under_voltage_since_boot": True}, [_UV_NOW]),
        ({"throttled": True, "throttled_since_boot": True}, [_HOT_NOW]),
        ({"under_voltage_since_boot": True}, [_UV_PAST]),
        ({"throttled_since_boot": True}, [_HOT_PAST]),
        ({"under_voltage_since_boot": True, "throttled_since_boot": True}, [_UV_PAST, _HOT_PAST]),
        ({"under_voltage_since_boot": True, "throttled": True, "throttled_since_boot": True}, [_HOT_NOW, _UV_PAST]),
        ({"under_voltage": True, "throttled": True, "throttled_since_boot": True}, [_UV_NOW]),
        ({"under_voltage": True, "throttled_since_boot": True}, [_UV_NOW, _HOT_PAST]),
    ],
    ids=[
        "healthy",
        "under-voltage-now",
        "too-hot-now",
        "under-voltage-past",
        "throttled-past",
        "both-past",
        "errors-first",
        "supply-named-over-heat",
        "past-throttle-beside-live-supply",
    ],
)
def test_a_power_alert_is_an_error_while_active_and_a_caution_after(
    flags: dict[str, bool], expected: list[tuple[str, str, str]]
) -> None:
    alerts = diagnostics_alerts(_power(**flags)).power
    assert [(a.level, a.text, a.step) for a in alerts] == expected


@pytest.mark.parametrize(
    "stats",
    [
        _stats(),
        _stats(system={}),
        _stats(system={"power": None}),
        _power(
            available=False,
            under_voltage=None,
            throttled=None,
            under_voltage_since_boot=None,
            throttled_since_boot=None,
        ),
    ],
    ids=["no-system", "no-power", "power-null", "not-available"],
)
def test_a_host_that_cannot_tell_shows_no_power_alert(stats: dict[str, Any]) -> None:
    assert diagnostics_alerts(stats).power == ()
    html = render_boxes(stats)
    assert "notice warning" not in html
    assert "under voltage" not in html


def test_the_power_boxes_take_their_level_component() -> None:
    html = render_boxes(_power(under_voltage=True, throttled_since_boot=True))
    assert html.count('class="notice error"') == 1
    assert html.count('class="notice warning"') == 1
    assert (
        "<div>Power supply under voltage now.</div>\n"
        '            <div class="notice-sub">Use a 5 V 5 A supply or unplug bus-powered USB devices.</div>'
    ) in html
    caution = html[html.index('class="notice warning"') :]
    assert caution.split("</div>\n        </div>")[0].endswith(
        "<div>CPU throttling reported since the station last started."
    )
    assert "role=" not in html


def test_the_announcer_speaks_the_power_alerts_after_the_controllers() -> None:
    stats = _power(under_voltage=True, throttled_since_boot=True)
    stats["controllers"] = {"items": [_MISSING_PAD]}
    assert diagnostics_alerts(stats).spoken() == [
        "C2 missing · marker 5 · Xbox Wireless Controller (USB 2, port 2)",
        "Power supply under voltage now. Use a 5 V 5 A supply or unplug bus-powered USB devices.",
        "CPU throttling reported since the station last started.",
    ]
    html = render_alerts(stats)
    assert "<p>CPU throttling reported since the station last started.</p>" in html


def _mouse3d(state: DeviceState) -> dict[str, Any]:
    device = Mouse3DDeviceStatus(
        path="DevSrvsID:1",
        product_name="SpaceNavigator",
        vendor_id=0x046D,
        product_id=0xC626,
        port_key=None,
        state=state,
    )
    return Mouse3DStatus(enabled=True, scanned=True, devices=(device,)).to_dict()


def test_a_3d_mouse_fault_is_a_box_spoken_after_the_controllers() -> None:
    stats = _power(under_voltage=True)
    stats["controllers"] = {"items": [_MISSING_PAD]}
    stats["mouse3d"] = _mouse3d(DeviceState.NOT_PERMITTED)
    assert diagnostics_alerts(stats).spoken() == [
        "C2 missing · marker 5 · Xbox Wireless Controller (USB 2, port 2)",
        "SpaceNavigator (046d:c626) was found, but OpenFollow is not allowed to open it. "
        "Reinstall OpenFollow, then replug the 3D Mouse.",
        "Power supply under voltage now. Use a 5 V 5 A supply or unplug bus-powered USB devices.",
    ]
    html = render_boxes(stats)
    assert (
        "<div>SpaceNavigator (046d:c626) was found, but OpenFollow is not allowed to open it.</div>\n"
        '            <div class="notice-sub">Reinstall OpenFollow, then replug the 3D Mouse.</div>'
    ) in html


def test_a_puck_held_by_the_driver_points_at_the_sections_button() -> None:
    stats = _stats(mouse3d=_mouse3d(DeviceState.HELD_BY_DRIVER))
    assert diagnostics_alerts(stats).mouse3d == (
        (
            "SpaceNavigator (046d:c626) is held by 3Dconnexion's driver.",
            "Quit the driver in the 3D Mouse Input section.",
        ),
    )
    html = render_boxes(stats)
    assert "<button" not in html
    assert "role=" not in html


@pytest.mark.parametrize("state", [DeviceState.OPEN, DeviceState.OPENING])
def test_a_working_3d_mouse_raises_no_box(state: DeviceState) -> None:
    assert diagnostics_alerts(_stats(mouse3d=_mouse3d(state))).mouse3d == ()


def test_the_key_changes_when_a_3d_mouse_fault_clears() -> None:
    held = diagnostics_alerts(_stats(mouse3d=_mouse3d(DeviceState.HELD_BY_DRIVER))).key()
    assert diagnostics_alerts(_stats(mouse3d=_mouse3d(DeviceState.OPEN))).key() != held


def test_the_key_changes_when_a_power_alert_ends() -> None:
    live = diagnostics_alerts(_power(under_voltage=True, under_voltage_since_boot=True)).key()
    assert diagnostics_alerts(_power(under_voltage_since_boot=True)).key() != live


_OVER = limits_snapshot(SourceReading(3840, 2160, 60.0, (OverLimit.RESOLUTION, OverLimit.FRAME_RATE)))


def _over_limits(**video: Any) -> dict[str, Any]:
    return _stats(video={"connected": True, "limits": _OVER, **video})


def test_a_source_over_the_limits_is_a_box_beside_the_video_panel() -> None:
    html = render_boxes(_over_limits())
    video = html[: html.index('<h3 class="stat-panel-title">This Station</h3>')]
    assert video.count('class="notice error"') == 1
    assert "<div>Video arrives at 3840×2160 and 60 fps, over Full HD (1920×1080) and 30 fps.</div>" in video
    assert '<div class="notice-sub">Set the camera or encoder to 1920×1080 at 30 fps or less.</div>' in video
    assert 'id="video-error-stats-limits-' in video
    assert "role=" not in video


@pytest.mark.parametrize(
    "limits",
    [None, {}, limits_snapshot(None), limits_snapshot(SourceReading(1920, 1080, 30.0, ()))],
    ids=["absent", "empty", "unmeasured", "within"],
)
def test_a_source_within_the_limits_raises_no_box(limits: dict[str, Any] | None) -> None:
    stats = _stats(video={"connected": True, "limits": limits})
    assert diagnostics_alerts(stats).video_limits is None
    assert 'class="notice error"' not in render_boxes(stats)


def test_the_announcer_speaks_the_limits_after_the_video_failure() -> None:
    stats = _over_limits(
        connected=False,
        failure="stalled",
        failure_text="Video stopped arriving.",
        failure_action="Check the camera.",
    )
    assert diagnostics_alerts(stats).spoken()[:2] == [
        "Video stopped arriving. Check the camera.",
        "Video arrives at 3840×2160 and 60 fps, over Full HD (1920×1080) and 30 fps. "
        "Set the camera or encoder to 1920×1080 at 30 fps or less.",
    ]


def test_the_key_changes_when_the_source_comes_within_the_limits() -> None:
    over = diagnostics_alerts(_over_limits()).key()
    assert diagnostics_alerts(_stats(video={"connected": True, "limits": limits_snapshot(None)})).key() != over


def _platform(warning: bool, **extra: Any) -> dict[str, Any]:
    return _stats(system={"platform": {"supported": False, "name": "Windows", "warning": warning, **extra}})


def test_an_unsupported_platform_is_an_error_box_and_spoken_first() -> None:
    stats = _platform(True)
    stats["controllers"] = {"items": [_MISSING_PAD]}
    alerts = diagnostics_alerts(stats)
    assert alerts.platform is not None
    assert alerts.platform[0] == "Unsupported platform: Windows"
    assert alerts.spoken()[0] == (
        "Unsupported platform: Windows. OpenFollow is not developed to work on this platform and errors are "
        "expected. No support is provided. Never use this setup in a show!"
    )
    html = render_boxes(stats)
    assert (
        "<div>Unsupported platform: Windows</div>\n"
        '            <div class="notice-sub">OpenFollow is not developed to work on this platform and errors are '
        "expected. No support is provided. Never use this setup in a show!</div>"
    ) in html
    assert html.index("Unsupported platform: Windows") < html.index("C2 missing")
    assert "role=" not in html


@pytest.mark.parametrize(
    "stats", [_platform(False), _stats(), _stats(system={"platform": None})], ids=["hidden", "absent", "null"]
)
def test_no_platform_alert_while_the_warning_is_hidden(stats: dict[str, Any]) -> None:
    assert diagnostics_alerts(stats).platform is None
    assert "Unsupported platform" not in render_boxes(stats)


def test_the_platform_box_carries_the_step_the_stats_publish() -> None:
    step = (
        "GDM starts a desktop at boot, which can keep the Operator Screen off the display. "
        "Set the station to boot to the console over SSH and restart the station."
    )
    name = "Debian GNU/Linux 13 (trixie) with a desktop"
    stats = _platform(True, name=name, step=step)
    assert diagnostics_alerts(stats).spoken()[0] == f"Unsupported platform: {name}. {step}"
    assert f'<div class="notice-sub">{html_escape(step)}</div>' in render_boxes(stats)


def test_the_key_changes_when_the_warning_shows() -> None:
    assert diagnostics_alerts(_platform(True)).key() != diagnostics_alerts(_platform(False)).key()


def _psn_axes(*peers: dict[str, str]) -> dict[str, Any]:
    return _stats(psn_axes={"code": "X,Y,Z", "differing_peers": list(peers)})


_TRUSS = {"name": "Truss", "ip": "192.0.2.9", "code": "X,Z,-Y"}


def test_a_station_on_other_psn_axes_is_a_caution_box_with_its_step() -> None:
    html = render_boxes(_psn_axes(_TRUSS))
    assert (
        '<div class="notice warning">\n'
        "            <div>PSN axes differ from Truss.</div>\n"
        f'            <div class="notice-sub">{html_escape(PSN_AXES_STEP)}</div>\n'
        "        </div>"
    ) in html
    assert "role=" not in html


@pytest.mark.parametrize(
    "stats",
    [_stats(), _stats(psn_axes=None), _psn_axes()],
    ids=["no-section", "section-null", "no-differing-station"],
)
def test_agreeing_stations_raise_no_psn_axes_box(stats: dict[str, Any]) -> None:
    assert diagnostics_alerts(stats).psn_axes is None
    assert "PSN axes" not in render_boxes(stats)


def test_the_announcer_speaks_the_psn_axes_after_the_power_alerts() -> None:
    stats = _power(throttled_since_boot=True)
    stats["psn_axes"] = {"code": "X,Y,Z", "differing_peers": [_TRUSS]}
    assert diagnostics_alerts(stats).spoken() == [
        "CPU throttling reported since the station last started.",
        f"PSN axes differ from Truss. {PSN_AXES_STEP}",
    ]


def test_the_key_changes_when_the_stations_agree_again() -> None:
    assert diagnostics_alerts(_psn_axes(_TRUSS)).key() != diagnostics_alerts(_psn_axes()).key()
