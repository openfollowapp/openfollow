# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""A save from a page opened earlier: the fields it names as unchanged keep what the station holds now."""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import openfollow.web.discovery as discovery_module
from openfollow.configuration import (
    AppConfig,
    MidiPatch,
    OscDestinationConfig,
    OscTransmitterConfig,
    VirtualFaderConfig,
    load_config,
    save_config,
)
from openfollow.web.server import ConfigWebServer
from tests._ports import live_on_free_port

pytestmark = pytest.mark.integration

_PACKAGE = Path(__file__).parent.parent / "openfollow"
_PARTIALS = _PACKAGE / "web" / "templates" / "partials"
_INPUTS = _PACKAGE / "video" / "inputs"


@pytest.fixture
def live_server(tmp_path, monkeypatch):  # noqa: ANN001, ANN201
    for cls in (discovery_module.BeaconSender, discovery_module.BeaconReceiver):
        monkeypatch.setattr(cls, "start", lambda self: None)
        monkeypatch.setattr(cls, "stop", lambda self: None)
    path = str(tmp_path / "config.toml")
    with live_on_free_port(
        lambda port: ConfigWebServer(config_path=path, host="127.0.0.1", port=port, system_name="TestSystem")
    ) as (server, base):
        yield server, base


def _edit(server: ConfigWebServer, change: Callable[[AppConfig], Any]) -> None:
    """What another browser, the Operator Screen or a push stored meanwhile."""
    cfg = load_config(server.config_path)
    change(cfg)
    save_config(cfg, server.config_path)


def _save(base: str, path: str, form: dict[str, str], unchanged: str) -> None:
    body = urllib.parse.urlencode({**form, "_unchanged": unchanged}).encode()
    with urllib.request.urlopen(urllib.request.Request(base + path, data=body, method="POST"), timeout=5) as r:
        assert r.status == 200


def test_an_unchanged_field_keeps_what_another_browser_saved(live_server) -> None:  # noqa: ANN001
    server, base = live_server
    _edit(server, lambda c: setattr(c.grid, "width", 22.0))
    _save(base, "/section/grid", {"width": "10", "depth": "7", "visible": "on"}, "width")
    grid = load_config(server.config_path).grid
    assert (grid.width, grid.depth) == (22.0, 7.0)


@pytest.mark.parametrize("stored", [True, False])
def test_an_unchanged_box_keeps_its_state_whether_it_was_sent_or_not(live_server, stored: bool) -> None:  # noqa: ANN001
    server, base = live_server
    _edit(server, lambda c: setattr(c.grid, "visible", stored))
    # The old page shows the opposite: a ticked box is sent, an unticked one is not.
    _save(base, "/section/grid", {"depth": "7"} if stored else {"depth": "7", "visible": "on"}, "visible")
    assert load_config(server.config_path).grid.visible is stored


@pytest.mark.parametrize("names", ["", ",", "nothing_here", "width ", "x" * 5000])
def test_names_that_match_nothing_leave_an_ordinary_save(live_server, names: str) -> None:  # noqa: ANN001
    server, base = live_server
    _edit(server, lambda c: setattr(c.grid, "visible", True))
    _save(base, "/section/grid", {"width": "12"}, names)
    grid = load_config(server.config_path).grid
    assert (grid.width, grid.visible) == (12.0, False)


def test_a_feature_switched_elsewhere_survives_an_unrelated_save(live_server) -> None:  # noqa: ANN001
    server, base = live_server
    _edit(server, lambda c: setattr(c.ui, "shown_features", ["midi"]))
    _save(
        base,
        "/section/general",
        {"features_submitted": "1", "zones": "on", "rttrpm": "on"},
        "zones,midi",
    )
    shown = load_config(server.config_path).ui.shown_features
    assert ("midi" in shown, "zones" in shown, "rttrpm" in shown) == (True, False, True)


def test_psn_settings_keep_what_changed_elsewhere(live_server) -> None:  # noqa: ANN001
    server, base = live_server
    _edit(server, lambda c: setattr(c, "psn_axes_flip_x", True))
    _save(base, "/section/psn", {"psn_mcast_ip": "236.10.10.11"}, "psn_axes_flip_x")
    cfg = load_config(server.config_path)
    assert (cfg.psn_axes_flip_x, cfg.psn_mcast_ip) == (True, "236.10.10.11")


def test_an_edited_source_field_is_stored_when_the_station_moved_to_another_type(live_server) -> None:  # noqa: ANN001
    server, base = live_server

    def moved(cfg: AppConfig) -> None:
        cfg.video_source_type = "srt"
        cfg.srt_host = "srt://192.0.2.9:9000"

    _edit(server, moved)
    _save(
        base,
        "/section/video_source",
        {"video_source_type": "rtsp", "rtsp_url": "rtsp://192.0.2.5/new", "srt_host": ""},
        "video_source_type,srt_host",
    )
    cfg = load_config(server.config_path)
    assert (cfg.video_source_type, cfg.rtsp_url, cfg.srt_host) == (
        "srt",
        "rtsp://192.0.2.5/new",
        "srt://192.0.2.9:9000",
    )


def test_detection_keeps_the_tracking_mode_chosen_elsewhere(live_server) -> None:  # noqa: ANN001
    server, base = live_server

    def on(cfg: AppConfig) -> None:
        cfg.detection.enabled = True
        cfg.detection.pin_mode = "assist"

    _edit(server, on)
    _save(base, "/section/detection/tracking", {"tracking_state": "off", "max_persons": "3"}, "tracking_state")
    detection = load_config(server.config_path).detection
    assert (detection.enabled, detection.pin_mode, detection.max_persons) == (True, "assist", 3)


def test_a_fader_keeps_what_changed_elsewhere(live_server) -> None:  # noqa: ANN001
    server, base = live_server

    def source(cfg: AppConfig) -> None:
        cfg.virtual_faders.faders[0] = VirtualFaderConfig(
            name="Old", source_kind="midi", source_midi_number=7, color="#112233", show_on_display=True
        )

    _edit(server, source)
    _save(
        base,
        "/section/midi/faders/1",
        {"name": "Haze", "source_kind": "", "source_midi_number": "0", "color": "#000000"},
        "default_value,show_on_display,source_kind,source_patch,source_midi_type,source_midi_channel,"
        "source_midi_number,color",
    )
    fader = load_config(server.config_path).virtual_faders.faders[0]
    assert (fader.name, fader.source_kind, fader.source_midi_number) == ("Haze", "midi", 7)
    assert (fader.color, fader.show_on_display) == ("#112233", True)


@pytest.mark.parametrize(
    ("unchanged", "expected"),
    [("device", ("New", "Pad A")), ("alias", ("Stored", "")), ("", ("New", ""))],
)
def test_a_midi_patch_keeps_the_half_that_was_not_edited(live_server, unchanged: str, expected: Any) -> None:  # noqa: ANN001
    server, base = live_server
    _edit(server, lambda c: setattr(c.midi, "patches", [MidiPatch(id=1, alias="Stored", port_name="Pad A")]))
    _save(base, "/section/midi/patches/1", {"alias": "New", "device": ""}, unchanged)
    patch = load_config(server.config_path).midi.patches[0]
    assert (patch.alias, patch.port_name) == expected


def test_a_transmitter_keeps_what_changed_elsewhere(live_server) -> None:  # noqa: ANN001
    server, base = live_server
    row = OscTransmitterConfig(name="Row", enabled=True, address="/stored", args=[])
    _edit(server, lambda c: setattr(c.osc_transmitters, "transmitters", [row]))
    _save(
        base,
        f"/section/osc_binding/{row.id}",
        {
            "name": "Renamed",
            "osc_message": "/old",
            "trigger.type": "hotkey",
            "trigger.key": "a",
        },
        "enabled,osc_message,trigger.type,trigger.key,trigger.modifiers",
    )
    saved = load_config(server.config_path).osc_transmitters.transmitters[0]
    assert (saved.name, saved.enabled, saved.address, saved.trigger.kind) == ("Renamed", True, "/stored", "stream")


def test_a_destination_keeps_what_changed_elsewhere(live_server) -> None:  # noqa: ANN001
    server, base = live_server
    dest = OscDestinationConfig(name="Desk", host="192.0.2.7", port=8000)
    _edit(server, lambda c: setattr(c.osc_destinations, "destinations", [dest]))
    _save(base, f"/section/osc_destination/{dest.id}", {"host": "192.0.2.1", "port": "9000"}, "host")
    saved = load_config(server.config_path).osc_destinations.destinations[0]
    assert (saved.host, saved.port) == ("192.0.2.7", 9000)


def test_apply_to_all_stations_keeps_what_changed_elsewhere(live_server) -> None:  # noqa: ANN001
    server, base = live_server
    _edit(server, lambda c: setattr(c.grid, "width", 22.0))
    body = json.dumps({"width": "10", "depth": "7", "_unchanged": "width"}).encode()
    req = urllib.request.Request(
        base + "/api/config/grid/broadcast", data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200
    grid = load_config(server.config_path).grid
    assert (grid.width, grid.depth) == (22.0, 7.0)


# Hidden inputs of a section form the page never edits, or which say what the form is.
_NOT_A_SETTING = {"_units", "features_submitted", "editing_iface", "swap_triggers", "iface", "key", "latency"}


def test_every_hidden_setting_says_what_it_was_loaded_with() -> None:
    """A hidden input's value is its own attribute: without ``data-was`` an old page sends it every time."""
    bare = [
        f"{path.name}: {name}"
        for path in (*_PARTIALS.glob("*.tpl"), *_INPUTS.glob("*.py"))
        for tag in re.findall(r"""<input\s+type="hidden".*?>[\s'"]*$""", path.read_text(encoding="utf-8"), re.S | re.M)
        for name in re.findall(r'\bname="([^"]+)"', tag.split("<input")[1])
        if "data-was=" not in tag and name not in _NOT_A_SETTING
    ]
    assert bare == []
