# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""System tests for ConfigWebServer – real HTTP requests against a live server.

Spins up a Bottle server on a free localhost port.  Multicast beacon I/O is
stubbed out so tests run offline and without network privileges.  Every test
that hits a template validates end-to-end rendering; every config POST test
re-reads the saved file to confirm persistence.
"""

from __future__ import annotations

import html
import io
import json
import os
import re
import socket
import sys
import tarfile
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import wsgiref.util
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

import openfollow
import openfollow.services as services_module
import openfollow.web.discovery as discovery_module
from openfollow.configuration import (
    MOUSE3D_AXIS_FORM_LABELS,
    AppConfig,
    CalibrationMarkConfig,
    CameraConfig,
    OscTransmitterConfig,
    load_config,
    save_config,
)
from openfollow.marker_catalog import MarkerCatalog, derive_station_name
from openfollow.palette import AUTO_PICK_ORDER
from openfollow.runtime.overlay_links import DISCORD, INSTAGRAM, SUPPORT
from openfollow.web import diagnostics, peer_auth
from openfollow.web import whats_new as whats_new_module
from openfollow.web.embedded_browser import APPLICATION_NAME
from openfollow.web.labels import destination_option, destination_target
from openfollow.web.routes import apply_section_data
from openfollow.web.server import ConfigWebServer
from tests._ports import live_on_free_port, start_on_free_port

pytestmark = pytest.mark.integration

# ---------------------------------------------------------------------------
# Infrastructure
# ---------------------------------------------------------------------------


@pytest.fixture()
def live_server(tmp_path, monkeypatch):
    """ConfigWebServer on a free localhost port; beacon I/O stubbed out."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    config_path = tmp_path / "config.toml"
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="TestSystem",
        )
    ) as (server, base):
        yield server, base


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _get(base: str, path: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(f"{base}{path}", timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def _get_json(base: str, path: str) -> tuple[int, dict]:
    status, body = _get(base, path)
    return status, json.loads(body)


def _post_json(base: str, path: str, data: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def _post_raw_json(base: str, path: str, payload: object, method: str = "POST") -> tuple[int, dict]:
    """Post an arbitrary JSON value (not necessarily a dict) and parse the response."""
    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def _post_form_full(
    base: str, path: str, data: dict, *, headers: dict[str, str] | None = None
) -> tuple[int, str, dict]:
    """Form POST returning ``(status, body, headers_dict)``."""
    req = urllib.request.Request(
        f"{base}{path}",
        data=urllib.parse.urlencode(data).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode(), dict(r.headers.items())
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), dict(e.headers.items())


def _post_form(base: str, path: str, data: dict) -> tuple[int, str]:
    status, body, _ = _post_form_full(base, path, data)
    return status, body


def _no_redirect_opener() -> urllib.request.OpenerDirector:
    """Return an opener that surfaces 3xx responses instead of following them.

    Tests assert on the Location header + status code; following the
    redirect would lose that information.
    """

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_a, **_kw):
            return None

    return urllib.request.build_opener(_NoRedirect)


# ---------------------------------------------------------------------------
# HTML page smoke tests – any template rendering error surfaces here
# ---------------------------------------------------------------------------


def test_index_page_renders(live_server) -> None:
    server, base = live_server
    status, body = _get(base, "/")
    assert status == 200
    assert len(body) > 200


def test_index_page_populates_detection_partial_context(live_server) -> None:
    """Initial render supplies same context as /section/detection for
    dropdowns and static catalogue entries."""
    _, base = live_server
    status, body = _get(base, "/")
    assert status == 200
    sec_status, section = _get(base, "/section/detection")
    assert sec_status == 200
    # The "Download Model" group renders only when ``catalogue_unavailable`` is
    # non-empty, i.e. when the route passed ``detection_available_models`` rather
    # than the empty-list fallback. Compare the index render against the canonical
    # section route instead of an absolute string: if the index dropped the
    # context it would diverge here, and the check stays correct regardless of how
    # many catalogue models happen to be on disk in the test cwd.
    assert ("Download Model" in body) == ("Download Model" in section)


def test_index_page_uses_locally_bundled_htmx(live_server) -> None:
    _, base = live_server
    status, body = _get(base, "/")
    assert status == 200
    # Local bundle, cache-busted with the build identity (``?v=…``) so an
    # app update can't be masked by a stale browser copy.
    assert re.search(r'<script src="/assets/htmx\.min\.js\?v=[^"]+"></script>', body)
    # Negative CDN list catches a copy-paste reintroduction even if the
    # positive assertion above passes via an additional script tag.
    for cdn in ("unpkg.com", "cdn.jsdelivr.net", "cdnjs.cloudflare.com"):
        assert cdn not in body, f"CDN reference reintroduced: {cdn!r}"


def test_index_page_offers_restore_defaults_outside_the_form_gate(live_server) -> None:
    """The control is a plain button, not a form submit: ``refreshFormGate``
    disables every ``button[type="submit"].save-btn`` while a validation error
    is on screen, and a destructive action that saves no form must stay
    clickable."""
    _, base = live_server
    status, body = _get(base, "/")
    assert status == 200

    match = re.search(r"<button[^>]*id=\"restore-defaults-btn\"[^>]*>", body)
    assert match, "Restore Defaults button missing from the General tab"
    button = match.group(0)
    assert 'onclick="restoreDefaults()"' in button
    assert 'type="button"' in button
    assert "save-btn" not in button
    assert "/api/config/reset" in body


@pytest.mark.parametrize("tab", ["general", "camera-grid"])
def test_index_tab_opens_the_setup_wizard(live_server, tab) -> None:
    _, base = live_server
    status, body = _get(base, "/")
    assert status == 200

    start = body.index(f'id="tab-{tab}"')
    end = body.find('class="tab-content', start)
    pane = body[start : end if end != -1 else len(body)]
    assert re.search(r'<a href="/wizard"[^>]*>Open Setup Wizard</a>', pane)


def test_update_banner_and_footer_flag_shown_when_available(live_server, monkeypatch) -> None:
    # The background online-sync worker publishes a discovered version via the
    # command queue; the index page renders the banner (General section) and the
    # footer flag, and the section-reload route renders the banner too. Force a
    # Linux platform: the .deb installer (and so the whole Software Update
    # surface) is Pi-only, hidden on the macOS host that may run the suite.
    from openfollow.web import routes

    monkeypatch.setattr(routes.sys, "platform", "linux")

    server, base = live_server
    server._command_queue.set_update_available("0.4.0")

    status, body = _get(base, "/")
    assert status == 200
    assert "Version 0.4.0 is available." in body  # General-section banner
    assert '<span class="update-flag">Update available: v0.4.0</span>' in body  # footer flag

    status_section, section = _get(base, "/section/general")
    assert status_section == 200
    assert "Version 0.4.0 is available." in section


def test_wizard_page_shows_update_footer_flag(live_server, monkeypatch) -> None:
    # The footer "Update available" flag is global chrome, not limited to the
    # config landing page: an update is most often discovered during setup.
    from openfollow.web import routes

    monkeypatch.setattr(routes.sys, "platform", "linux")

    server, base = live_server
    server._command_queue.set_update_available("0.4.0")

    status, body = _get(base, "/wizard")
    assert status == 200
    assert '<span class="update-flag">Update available: v0.4.0</span>' in body  # footer flag


def test_update_banner_and_footer_hidden_on_unsupported_platform(live_server, monkeypatch) -> None:
    # macOS can't run the .deb installer, so neither the Software Update banner
    # nor the footer flag surfaces even when a newer release was discovered.
    from openfollow.web import routes

    monkeypatch.setattr(routes.sys, "platform", "darwin")

    server, base = live_server
    server._command_queue.set_update_available("0.4.0")

    status, body = _get(base, "/")
    assert status == 200
    assert "Version 0.4.0 is available." not in body
    assert '<span class="update-flag">' not in body

    status_section, section = _get(base, "/section/general")
    assert status_section == 200
    assert "Version 0.4.0 is available." not in section


def _software_update_section(body: str) -> str:
    start = body.index('id="general-software-update-section"')
    return body[start : body.index("<script>", start)]


def test_update_banner_hidden_when_up_to_date(live_server, monkeypatch) -> None:
    from openfollow.web import routes

    monkeypatch.setattr(routes.sys, "platform", "linux")

    server, base = live_server
    server._command_queue.set_update_available("")  # default / up to date

    status, body = _get(base, "/")
    assert status == 200
    # The ``.update-flag`` class also appears in base.tpl's CSS, so assert on the element.
    assert '<span class="update-flag">' not in body
    for page in (body, _get(base, "/section/general")[1]):
        section = _software_update_section(page)
        assert 'class="notice"' not in section
        assert "Install Latest Version Online" in section
        assert "Install .ofupdate File" in section


@pytest.mark.parametrize("path", ["/", "/section/general"])
def test_update_actions_disabled_through_the_routes_while_an_install_runs(live_server, monkeypatch, path) -> None:
    from openfollow.web import routes

    monkeypatch.setattr(routes.sys, "platform", "linux")

    server, base = live_server
    server._command_queue.set_update_available("0.4.0")
    server.set_update_status("running", message="Installing")

    status, body = _get(base, path)
    assert status == 200
    actions = _software_update_section(body).split('<div class="actions">', 1)[1]
    controls = re.findall(r"<(?:button|input)\b[^>]*>", actions)
    assert len(controls) == 3
    assert all(" disabled" in c for c in controls)


_SLOT_ITEMS = [
    {
        "controller_index": 0,
        "name": "GameSir",
        "kind": "gamepad",
        "state": "missing",
        "connected": False,
        "marker_id": 10,
        "port_label": "USB 2, port 1",
        "port_key": "usb:h:1",
        "slot_ref": "gamepad|usb:h:1|GameSir|missing",
        "seconds_since_input": None,
    },
    {
        "controller_index": 1,
        "name": "SpaceNavigator",
        "kind": "mouse3d",
        "state": "connected",
        "connected": True,
        "marker_id": 11,
        "port_label": "USB 1, port 2",
        "port_key": "usb:h:2",
        "slot_ref": 'mouse3d|usb:h:2|Space "Navigator" <1>|connected',
        "seconds_since_input": 0.2,
    },
    {
        "controller_index": 2,
        "name": "8BitDo",
        "kind": "gamepad",
        "state": "reserved",
        "connected": False,
        "marker_id": None,
        "port_label": "no stable port",
        "port_key": None,
        "seconds_since_input": None,
    },
]


@pytest.fixture()
def slots_server(tmp_path, monkeypatch):
    """A live server whose runtime stats carry a missing, a connected and a reserved slot."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)
    stats: dict = {"controllers": {"connected_count": 1, "missing_count": 1, "items": list(_SLOT_ITEMS)}}
    catalog = MarkerCatalog()
    catalog.upsert(10, "Lead & <Keys>", "#E0A030")
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(tmp_path / "config.toml"),
            host="127.0.0.1",
            port=port,
            system_name="TestSystem",
            runtime_stats_provider=lambda: stats,
            marker_catalog_provider=lambda: catalog,
        )
    ) as (server, base):
        yield server, base, stats


def _row(body: str, slot: str) -> str:
    start = body.index(f'<th scope="row">{slot}</th>')
    return body[start : body.index("</tr>", start)]


@pytest.mark.parametrize("path", ["/section/controller_slots", "/"])
def test_controller_slots_name_each_marker_in_its_colour(slots_server, path: str) -> None:
    """A slot's marker reads as its HUD card does: the catalog name and colour, or
    ``Marker <id>`` in the palette colour while the catalog has no entry."""
    _, base, _ = slots_server
    _, body = _get(base, path)
    named, unnamed, empty = _row(body, "C1"), _row(body, "C2"), _row(body, "C3")
    assert '<span class="slot-marker-dot" style="--marker-color: #e0a030"></span>Lead &amp; &lt;Keys&gt; (10)' in named
    palette = AUTO_PICK_ORDER[11 % len(AUTO_PICK_ORDER)].lower()
    assert f'<span class="slot-marker-dot" style="--marker-color: {palette}"></span>Marker 11</span>' in unnamed
    assert "slot-marker" not in empty
    assert "<td>-</td>" in empty


def test_a_parked_slot_marker_carries_the_p_badge(slots_server) -> None:
    """The slot keeps its marker; a blue P after it says the controller in that slot idles."""
    _, base, stats = slots_server
    stats["controllers"]["items"] = [dict(_SLOT_ITEMS[0], parked=True), dict(_SLOT_ITEMS[1], parked=False)]
    _, body = _get(base, "/section/controller_slots")
    parked, free = _row(body, "C1"), _row(body, "C2")
    assert (
        'Lead &amp; &lt;Keys&gt; (10)<span class="park-badge"><span aria-hidden="true">P</span>'
        '<span class="visually-hidden">Parked</span></span></span>' in parked
    )
    assert "park-badge" not in free


def test_controller_slots_table_shows_every_state(slots_server) -> None:
    _, base, _ = slots_server
    status, body = _get(base, "/section/controller_slots")
    assert status == 200
    missing, connected, reserved = _row(body, "C1"), _row(body, "C2"), _row(body, "C3")
    assert '<span class="slot-kind">Gamepad<span class="slot-state missing">Missing</span></span>' in missing
    assert '<span class="slot-port">on USB 2, port 1</span>' in missing
    assert '<span class="slot-kind">3D Mouse<span class="slot-state">Connected</span></span>' in connected
    assert '<span class="slot-kind">Gamepad<span class="slot-state">Reserved</span></span>' in reserved
    assert '<span class="slot-port">no stable port</span>' in reserved


def test_each_slot_lists_what_its_controller_cannot_do(slots_server) -> None:
    _, base, stats = slots_server
    items = stats["controllers"]["items"]
    items[0] = {**_SLOT_ITEMS[0], "notes": ["buttons_unrecognised", "cannot_identify"]}
    items[1] = {**_SLOT_ITEMS[1], "notes": ["button_map_other_model"]}
    items[2] = {**_SLOT_ITEMS[2], "notes": ["a_note_from_a_newer_station"]}
    _, body = _get(base, "/section/controller_slots")
    assert (
        '<div class="slot-notes"><span class="slot-note">Buttons not recognised</span>'
        '<span class="slot-note-fact">Can&#039;t identify</span></div>'
    ) in _row(body, "C1")
    assert '<div class="slot-notes"><span class="slot-note">Button map is for another model</span></div>' in (
        _row(body, "C2")
    )
    assert "slot-notes" not in _row(body, "C3")


def test_a_controller_that_can_do_everything_has_no_notes(slots_server) -> None:
    _, base, _ = slots_server
    _, body = _get(base, "/section/controller_slots")
    assert "slot-notes" not in body.split("<tbody>", 1)[1]


def test_the_activity_dot_follows_a_connected_controllers_name(slots_server) -> None:
    _, base, _ = slots_server
    _, body = _get(base, "/section/controller_slots")
    assert '<td>SpaceNavigator<span class="slot-activity is-active" role="img" aria-label="In use"></span></td>' in (
        _row(body, "C2")
    )
    assert "slot-activity" not in _row(body, "C1") and "slot-activity" not in _row(body, "C3")


def test_each_slot_offers_only_the_action_its_state_allows(slots_server) -> None:
    """Identify on a connected slot, Forget (destructive) on a missing one, and Pin here on every slot."""
    _, base, _ = slots_server
    _, body = _get(base, "/section/controller_slots")
    missing, connected, reserved = _row(body, "C1"), _row(body, "C2"), _row(body, "C3")
    assert '<button type="button" class="danger small" hx-post="/section/controller_slots/forget/0"' in missing
    assert "/identify/" not in missing
    assert '<button type="button" class="secondary small" hx-post="/section/controller_slots/identify/1"' in connected
    assert "/forget/" not in connected
    assert "/identify/" not in reserved and "/forget/" not in reserved
    for index, row in enumerate((missing, connected, reserved)):
        assert f'hx-post="/section/controller_slots/pin/{index}"' in row
        assert "/unpin/" not in row


def test_a_slot_with_a_controller_picks_from_the_controlled_markers(slots_server) -> None:
    _, base, stats = slots_server
    stats["controllers"]["marker_choices"] = [11, 10]
    _, body = _get(base, "/section/controller_slots")
    connected, missing, reserved = _row(body, "C2"), _row(body, "C1"), _row(body, "C3")
    assert 'aria-label="Marker for C2" hx-post="/section/controller_slots/marker/1" hx-trigger="change"' in connected
    assert '<option value="11" selected>Marker 11</option>' in connected
    assert '<option value="10">Lead &amp; &lt;Keys&gt; (10)</option>' in connected
    assert '<option value="10" selected>' in missing
    assert "<select" not in reserved
    # The template's line joins render nothing of their own.
    for row in (connected, missing):
        cell = row[row.index('<span class="slot-marker">') : row.index("<select")]
        assert "\\" not in cell


def test_a_slot_without_a_marker_says_so_in_its_picker(slots_server) -> None:
    _, base, stats = slots_server
    stats["controllers"]["marker_choices"] = [10]
    stats["controllers"]["items"][1] = {**_SLOT_ITEMS[1], "marker_id": None}
    _, body = _get(base, "/section/controller_slots")
    row = _row(body, "C2")
    assert '<option value="" selected disabled>No marker</option>' in row
    assert "slot-marker-dot" not in row


def test_a_lone_slot_drives_all_markers(slots_server) -> None:
    _, base, stats = slots_server
    stats["controllers"]["marker_choices"] = [10, 11]
    stats["controllers"]["items"][1] = {**_SLOT_ITEMS[1], "all_markers": True}
    _, body = _get(base, "/section/controller_slots")
    row = _row(body, "C2")
    assert "<td>All markers</td>" in row
    assert "<select" not in row


@pytest.mark.parametrize(
    ("extra", "before_badge"),
    [({}, "</select>"), ({"all_markers": True}, "<td>All markers")],
)
def test_a_parked_marker_carries_the_p_badge_in_the_picker_and_for_a_lone_slot(
    slots_server, extra: dict[str, Any], before_badge: str
) -> None:
    _, base, stats = slots_server
    stats["controllers"]["marker_choices"] = [10, 11]
    badge = (
        '<span class="park-badge"><span aria-hidden="true">P</span><span class="visually-hidden">Parked</span></span>'
    )
    stats["controllers"]["items"][1] = {**_SLOT_ITEMS[1], **extra, "parked": True}
    _, body = _get(base, "/section/controller_slots")
    assert before_badge + badge in _row(body, "C2")
    stats["controllers"]["items"][1] = {**_SLOT_ITEMS[1], **extra, "parked": False}
    _, body = _get(base, "/section/controller_slots")
    assert "park-badge" not in _row(body, "C2")


def test_no_picker_while_pin_here_waits_or_nothing_is_controlled(slots_server) -> None:
    _, base, stats = slots_server
    _, body = _get(base, "/section/controller_slots")
    assert "<select" not in body
    stats["controllers"]["marker_choices"] = [10, 11]
    stats["controllers"]["pin_capture"] = {"slot": 2, "seconds_left": 5.0, "result": None}
    _, body = _get(base, "/section/controller_slots")
    assert "<select" not in body


def test_the_slots_poll_waits_while_a_picker_is_open(slots_server) -> None:
    _, base, _ = slots_server
    _, page = _get(base, "/")
    section = page[page.index('id="controller-slots-content"') :]
    assert "!this.querySelector('select:focus')" in section[: section.index(">")]


def test_a_picked_marker_is_queued_with_the_slot_the_row_showed(slots_server) -> None:
    server, base, _ = slots_server
    ref = _SLOT_ITEMS[1]["slot_ref"]
    status, body = _post_form(base, "/section/controller_slots/marker/1", {"ref": ref, "marker_id": "10"})
    assert status == 200
    assert "slot-table" in body
    assert server._command_queue.consume_slot_marker_picks() == [(1, ref, 10)]


@pytest.mark.parametrize("value", ["", "abc", "-3", "1.5", "9" * 5000])
def test_a_pick_that_names_no_marker_is_refused(slots_server, value: str) -> None:
    server, base, _ = slots_server
    status, body = _post_form(base, "/section/controller_slots/marker/1", {"ref": "r", "marker_id": value})
    assert status == 400
    assert json.loads(body) == {
        "error": "The station received no marker.",
        "action": "Pick one of the controlled markers.",
    }
    assert server._command_queue.consume_slot_marker_picks() == []


def test_a_pinned_slot_names_its_socket_and_offers_unpin(slots_server) -> None:
    _, base, stats = slots_server
    stats["controllers"]["items"][1] = {**_SLOT_ITEMS[1], "pinned": True}
    _, body = _get(base, "/section/controller_slots")
    row = _row(body, "C2")
    assert '<span class="slot-port">Pinned to USB 1, port 2</span>' in row
    assert 'hx-post="/section/controller_slots/unpin/1"' in row
    assert 'hx-post="/section/controller_slots/pin/1"' in row


def test_an_empty_slot_reads_empty_and_can_only_be_pinned(slots_server) -> None:
    _, base, stats = slots_server
    stats["controllers"]["items"][2] = {
        "controller_index": 2,
        "name": "",
        "kind": "",
        "state": "empty",
        "connected": False,
        "marker_id": None,
        "port_key": None,
        "slot_ref": "|||empty|",
    }
    _, body = _get(base, "/section/controller_slots")
    row = _row(body, "C3")
    assert '<span class="slot-state">Empty</span>' in row
    assert "Gamepad" not in row and "slot-port" not in row
    assert row.count("<button") == 1 and 'hx-post="/section/controller_slots/pin/2"' in row


def test_an_armed_slot_counts_down_and_offers_only_cancel(slots_server) -> None:
    _, base, stats = slots_server
    stats["controllers"]["pin_capture"] = {"slot": 1, "seconds_left": 7.2, "result": None}
    _, body = _get(base, "/section/controller_slots")
    armed = _row(body, "C2")
    assert '<span class="slot-waiting">Press a button · 8 s</span>' in armed
    assert 'hx-post="/section/controller_slots/cancel-pin/1"' in armed
    assert "/identify/" not in armed
    # One capture at a time: no other row offers Pin here meanwhile, but Forget stays.
    assert "/pin/" not in body.replace("/cancel-pin/", "")
    assert 'hx-post="/section/controller_slots/forget/0"' in _row(body, "C1")


@pytest.mark.parametrize(
    ("result", "line"),
    [
        (
            {"slot": 1, "outcome": "pinned", "detail": "USB 1, port 2"},
            '<p class="slot-result ok">C2 pinned to USB 1, port 2.</p>',
        ),
        (
            {"slot": 1, "outcome": "no_port", "detail": "8BitDo <Pro>"},
            '<p class="slot-result error">8BitDo &lt;Pro&gt; has no stable port and can\'t be pinned.</p>',
        ),
        (
            {"slot": 1, "outcome": "no_slot", "detail": ""},
            '<p class="slot-result error">That controller holds no slot, so it can\'t be pinned.</p>',
        ),
        (
            {"slot": 1, "outcome": "timeout", "detail": ""},
            '<p class="slot-result">No button was pressed. C2 was not pinned.</p>',
        ),
    ],
)
def test_the_latest_pin_here_says_how_it_ended(slots_server, result: dict, line: str) -> None:
    _, base, stats = slots_server
    stats["controllers"]["pin_capture"] = {"slot": None, "seconds_left": 0.0, "result": result}
    _, body = _get(base, "/section/controller_slots")
    assert line in body


@pytest.mark.parametrize("result", [None, {"slot": 1, "outcome": "cancelled", "detail": ""}])
def test_no_result_line_without_news(slots_server, result: dict | None) -> None:
    _, base, stats = slots_server
    stats["controllers"]["pin_capture"] = {"slot": None, "seconds_left": 0.0, "result": result}
    _, body = _get(base, "/section/controller_slots")
    assert "slot-result" not in body


def test_the_slot_actions_sit_at_the_right_edge(slots_server) -> None:
    # ``.data-table td`` aligns every cell left; a bare ``.row-actions`` rule loses to it.
    _, base, _ = slots_server
    _, page = _get(base, "/")
    _, body = _get(base, "/section/controller_slots")
    assert '<td class="row-actions">' in body
    rule = page[page.index(".data-table td.row-actions {") :]
    assert "text-align: right;" in rule[: rule.index("}")]


def test_an_idle_controller_has_an_unlit_dot(slots_server) -> None:
    _, base, stats = slots_server
    stats["controllers"]["items"][1] = {**_SLOT_ITEMS[1], "seconds_since_input": 4.0}
    _, body = _get(base, "/section/controller_slots")
    assert 'class="slot-activity" role="img" aria-label="Idle"' in _row(body, "C2")


def test_no_controllers_says_so(slots_server) -> None:
    _, base, stats = slots_server
    stats["controllers"] = {}
    _, body = _get(base, "/section/controller_slots")
    assert "No controller connected." in body


@pytest.mark.parametrize(("action", "index"), [("identify", 1), ("forget", 0), ("pin", 0), ("unpin", 1)])
def test_slot_actions_are_queued_with_the_slot_the_row_showed(slots_server, action: str, index: int) -> None:
    server, base, stats = slots_server
    stats["controllers"]["items"][1] = {**_SLOT_ITEMS[1], "pinned": True}
    _, table = _get(base, "/section/controller_slots")
    row = _row(table, f"C{index + 1}")
    ref = _SLOT_ITEMS[index]["slot_ref"]
    button = row[row.index(f'hx-post="/section/controller_slots/{action}/{index}"') :]
    vals = button[button.index("hx-vals='") + len("hx-vals='") :]
    assert json.loads(html.unescape(vals[: vals.index("'")])) == {"ref": ref}
    status, body = _post_form(base, f"/section/controller_slots/{action}/{index}", {"ref": ref})
    assert status == 200
    assert "slot-table" in body
    assert server._command_queue.consume_slot_actions() == [(action, index, ref)]


def test_cancel_is_queued_from_the_armed_row(slots_server) -> None:
    server, base, stats = slots_server
    stats["controllers"]["pin_capture"] = {"slot": 1, "seconds_left": 3.0, "result": None}
    status, body = _post_form(base, "/section/controller_slots/cancel-pin/1", {})
    assert status == 200
    assert server._command_queue.consume_slot_actions() == [("cancel-pin", 1, "")]


@pytest.mark.parametrize("path", ["/section/controller_slots/delete/0", "/section/controller_slots/identify/one"])
def test_anything_else_is_not_a_slot_action(slots_server, path: str) -> None:
    server, base, _ = slots_server
    status, _ = _post_form(base, path, {})
    assert status == 404
    assert server._command_queue.consume_slot_actions() == []


def test_the_input_tab_opens_with_the_controller_slots(slots_server) -> None:
    _, base, _ = slots_server
    _, body = _get(base, "/")
    tab = body[body.index('id="tab-input"') :]
    assert tab.index('id="controller-slots-section"') < tab.index('id="gamepad-section"')
    assert 'data-help="controller_slots"' in tab
    assert 'id="controller-slots-content"' in tab
    assert (
        "hx-trigger=\"every 1s [pollShown(this) && !this.querySelector('select:focus')], "
        'poll-shown[pollShown(this)] from:body"'
    ) in tab


def test_status_names_each_missing_controller(slots_server) -> None:
    _, base, _ = slots_server
    _, body = _get(base, "/section/diagnostics")
    assert "1 connected · 1 missing" in body
    # No role: the panel is swapped every second, and the announcer speaks the box.
    box = body[body.index('<div class="notice error">') :]
    assert box.index("<div>C1 missing · marker 10 · GameSir (USB 2, port 1)</div>") < box.index("</div>\n")


def test_status_without_missing_controllers_raises_no_warning(slots_server) -> None:
    _, base, stats = slots_server
    stats["controllers"] = {"connected_count": 1, "missing_count": 0, "items": [_SLOT_ITEMS[1]]}
    _, body = _get(base, "/section/diagnostics")
    assert "1 connected<" in body
    assert re.search(r"C\d+ missing", body) is None


@pytest.fixture()
def after_in_app_update(tmp_path, monkeypatch):
    """The installer's state as a fresh start after an in-app update finds it.

    Requested before ``live_server`` so the server's queue starts from it.
    """
    state_file = tmp_path / "update-state.json"
    state_file.write_text('{"state":"restarting","message":"","error":""}')
    seen_file = tmp_path / "whats-new-seen"
    monkeypatch.setattr(services_module, "_DETACHED_UPDATE_STATE_FILE", str(state_file))
    monkeypatch.setattr(services_module, "_WHATS_NEW_SEEN_FILE", str(seen_file))
    return seen_file


_AFTER_UPDATE_TRIGGER = "document.addEventListener('DOMContentLoaded', openfollowShowWelcome)"


@pytest.fixture()
def after_a_failed_install(tmp_path, monkeypatch):
    """The installer's state as the start it makes after a failed install finds it."""
    state_file = tmp_path / "update-state.json"
    state_file.write_text('{"state":"failed","message":"Update failed.","error":"E: dpkg error","ts":1}')
    monkeypatch.setattr(services_module, "_DETACHED_UPDATE_STATE_FILE", str(state_file))
    monkeypatch.setattr(services_module, "_WHATS_NEW_SEEN_FILE", str(tmp_path / "whats-new-seen"))
    # The Software Update section renders only where the .deb updater can run.
    monkeypatch.setattr("openfollow.web.routes._deb_update_supported", lambda: True)


def test_a_failed_install_is_reported_by_the_station_it_restarted(after_a_failed_install, live_server) -> None:
    _, base = live_server
    status, data = _get_json(base, "/api/update-status")
    assert (status, data) == (200, {"state": "failed", "message": "Update failed.", "error": "E: dpkg error"})
    _, body = _get(base, "/")
    assert '<div class="notice error">' in body
    assert "<div>Update failed.</div>" in body
    assert '<div class="notice-sub">E: dpkg error</div>' in body
    assert _AFTER_UPDATE_TRIGGER not in body


def test_the_update_steps_do_not_open_on_an_ordinary_start(live_server) -> None:
    _, base = live_server
    for path in ("/", "/wizard"):
        status, body = _get(base, path)
        assert status == 200
        assert _AFTER_UPDATE_TRIGGER not in body


def test_the_update_steps_open_on_every_full_page_after_an_in_app_update(after_in_app_update, live_server) -> None:
    _, base = live_server
    for path in ("/", "/wizard"):
        status, body = _get(base, path)
        assert status == 200
        assert _AFTER_UPDATE_TRIGGER in body


def test_dismissing_the_update_steps_closes_them_for_the_station(after_in_app_update, live_server) -> None:
    _, base = live_server
    status, data = _post_json(base, "/api/whats-new/dismiss", {})
    assert (status, data) == (200, {"ok": True})
    assert after_in_app_update.read_text() == openfollow.__version__
    assert _AFTER_UPDATE_TRIGGER not in _get(base, "/")[1]


def test_whats_new_serves_the_notes_for_the_installed_release(live_server, tmp_path, monkeypatch) -> None:
    _, base = live_server
    notes = tmp_path / "whatsnew.md"
    notes.write_text(f"v{openfollow.__version__}\n\n## Controllers\n", encoding="utf-8")
    monkeypatch.setattr(whats_new_module, "WHATS_NEW_FILE", notes)
    monkeypatch.setattr(whats_new_module, "STATE_DIR", tmp_path)
    status, data = _get_json(base, "/api/whats-new")
    assert status == 200
    assert data.pop("welcome_html")
    assert data == {"version": openfollow.__version__, "matches": True, "html": "<h2>Controllers</h2>\n"}

    notes.write_text("v0.0.1\n\n## Something older\n", encoding="utf-8")
    _, data = _get_json(base, "/api/whats-new")
    assert data.pop("welcome_html")
    assert data == {"version": openfollow.__version__, "matches": False, "html": ""}


_SUPPORT_REQUEST = (
    "OpenFollow is free, non-commercial software without outside funding. "
    "If it is useful for you or your work, please consider donating to support its development."
)


def _welcome(base: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(whats_new_module, "STATE_DIR", tmp_path)
    _, data = _get_json(base, "/api/whats-new")
    return data["welcome_html"]


def _cards(welcome: str) -> list[str]:
    return re.findall(r'<section class="(?:welcome-card|support-card)".*?</section>', welcome, re.S)


def test_the_welcome_step_offers_discord_instagram_and_support_as_equals(live_server, tmp_path, monkeypatch) -> None:
    """Three cards in that order, each one QR code and one link; only Support takes its own edge."""
    _, base = live_server
    cards = _cards(_welcome(base, tmp_path, monkeypatch))
    expected = [
        ("welcome-card", DISCORD, "Join Discord", "Ask questions and talk to other people who use OpenFollow."),
        ("welcome-card", INSTAGRAM, "Open Instagram", 'tag <strong class="welcome-handle">@openfollowapp</strong>'),
        ("support-card", SUPPORT, "Donate", _SUPPORT_REQUEST),
    ]
    assert len(cards) == len(expected)
    for card, (cls, code, label, text) in zip(cards, expected, strict=True):
        assert card.startswith(f'<section class="{cls}"')
        assert re.findall(r'<a [^>]*href="([^"]+)"[^>]*>([^<]+)</a>', card) == [(code.url, label)]
        assert len(re.findall(r"M\d+ \d+h1v1h-1z", card)) == sum(row.count("#") for row in code.symbol)
        assert text in card
        # Offline contract: nothing in it loads from anywhere.
        assert "src=" not in card
    assert 'class="support-heart"' in cards[2]


def test_the_welcome_step_names_no_backup_when_the_update_made_none(live_server, tmp_path, monkeypatch) -> None:
    _, base = live_server
    assert "notice" not in _welcome(base, tmp_path, monkeypatch)


@pytest.mark.parametrize(
    ("error", "level", "line"),
    [
        ("", "success", "The settings of v0.5.1 were backed up before the update."),
        ("disk <full>", "warning", "The settings could not be backed up before the update: disk &lt;full&gt;"),
    ],
)
def test_the_welcome_step_opens_with_the_backup_the_update_made(
    live_server, tmp_path, monkeypatch, error: str, level: str, line: str
) -> None:
    _, base = live_server
    (tmp_path / "backups").mkdir()
    record = {"from": "0.5.1", "to": openfollow.__version__, "archive": "of-1.ofbackup", "error": error, "ts": "x"}
    (tmp_path / "backups" / "last-backup.json").write_text(json.dumps(record), encoding="utf-8")
    welcome = _welcome(base, tmp_path, monkeypatch)
    notice = welcome[welcome.index('<div class="notice') :]
    assert notice.startswith(f'<div class="notice {level}">')
    assert f"<div>{line}</div>" in notice
    assert welcome.index('<div class="notice') < welcome.index("<section")


def _css_rule(body: str, selector: str) -> dict[str, str]:
    found = re.search(rf"\n {re.escape(selector)} \{{([^}}]*)\}}", body)
    assert found, selector
    return dict(part.strip().split(": ", 1) for part in found.group(1).split(";") if part.strip())


def test_the_welcome_cards_share_one_shape(live_server) -> None:
    """Equal in weight: Support differs from the other two in its edge alone."""
    _, base = live_server
    _, body = _get(base, "/")
    welcome, support = _css_rule(body, ".welcome-card"), _css_rule(body, ".support-card")
    assert welcome.pop("border") == "1px solid var(--border)"
    assert support.pop("border") == "1.5px dashed var(--support-border)"
    assert welcome == support
    assert _css_rule(body, ".welcome-card .qr") == _css_rule(body, ".support-card .qr")


@pytest.mark.parametrize("selector", [".support-card", ".welcome-card"])
def test_the_cards_are_padded_evenly(live_server, selector: str) -> None:
    _, base = live_server
    _, body = _get(base, "/about")
    assert len(_css_rule(body, selector)["padding"].split()) == 1


def test_the_update_steps_read_at_a_narrower_width_than_the_large_dialog(live_server) -> None:
    _, base = live_server
    _, body = _get(base, "/")
    steps = body[body.index("function _openWelcome(") : body.index("async function openfollowShowWelcome(")]
    assert steps.count("size: 'notes'") == 2
    notes = re.search(r"\.modal-card\.modal-card-notes \{ width: min\((\d+)px, 100%\)", body)
    large = re.search(r"\.modal-card\.modal-card-large \{ width: min\((\d+)px, 100%\)", body)
    assert notes and large and int(notes.group(1)) < int(large.group(1))


def test_the_dialog_header_has_room_for_a_step_counter(live_server) -> None:
    _, base = live_server
    _, body = _get(base, "/")
    header = body[body.index('<div class="modal-header">') :]
    header = header[: header.index("</div>")]
    assert header.index('id="modal-title"') < header.index('<span class="modal-step" id="modal-step" hidden>')
    assert header.index('id="modal-step"') < header.index('class="modal-close"')


def test_select_options_have_explicit_dark_background(live_server) -> None:
    # Regression guard: the native <select> dropdown popup does not inherit
    # the select's dark background. Firefox renders the option list on the
    # OS-default white surface, so our light --text colour on <option>s was
    # near-invisible (the "contrastless video source picker" bug report).
    # The fix pins an explicit dark background on option/optgroup; pin it so a
    # future base.tpl edit can't silently drop it and bring back the white
    # popup. Match the rule shape, not exact whitespace.
    _, base = live_server
    status, body = _get(base, "/")
    assert status == 200
    rule = re.search(
        r"option[^{}]*\{[^{}]*background-color\s*:\s*var\(--bg-deep\)",
        body,
    )
    assert rule is not None, "option dropdown popup lost its explicit dark background"


def test_body_background_fade_is_viewport_sized(live_server) -> None:
    # Regression guard: the yellow->green page fade is painted on <body>. If it
    # sizes to the body's content box, the fade stretches with page length – a
    # short section compresses it, a long one (Detection) spreads it over
    # thousands of pixels, so the same fade lands in a different place per
    # section. The fix keys the gradient height to the viewport (100vh) and
    # fills below it with the matching base colour. Pin the viewport sizing so a
    # future base.tpl edit can't silently reintroduce the page-length coupling.
    _, base = live_server
    status, body = _get(base, "/")
    assert status == 200
    rule = re.search(
        r"body\s*\{[^{}]*background-size\s*:\s*100%\s+100vh",
        body,
    )
    assert rule is not None, "body background fade is no longer viewport-sized (100vh)"


def test_index_page_preserves_scroll_across_poll_swaps(live_server) -> None:
    # Regression guard: the Overview tab's 1s Status & Diagnostics poll (and the
    # 5s server-overview swap) replace whole DOM subtrees, which
    # destroys Firefox's scroll-anchor node and snaps the viewport to the top
    # on every tick. The fix re-pins the scroll position after automatic
    # (poll / ``load``) swaps. Pin the wiring so a future base.tpl edit can't
    # silently drop it and reintroduce the jump.
    _, base = live_server
    status, body = _get(base, "/")
    assert status == 200
    # Captures scroll before an automatic swap and restores it after.
    assert "htmx:beforeSwap" in body
    assert "window.scrollTo(" in body
    # Gates on user-vs-poll so Save / click swaps still scroll naturally –
    # without this discriminator the handler would over-pin user actions.
    assert "triggeringEvent" in body
    # Only captures when a swap will actually occur – an error / no-swap
    # response fires beforeSwap but never afterSwap, which would otherwise
    # leave a stale position for a later poll to restore to.
    assert "shouldSwap" in body


def test_htmx_static_asset_is_served(live_server) -> None:
    _, base = live_server
    with urllib.request.urlopen(f"{base}/assets/htmx.min.js", timeout=5) as r:
        assert r.status == 200
        # ``.js`` resolves to ``text/javascript`` or ``application/javascript``
        # depending on the mimetypes database; either is a JS MIME the browser
        # will execute.
        ct = r.headers.get("Content-Type", "")
        assert "javascript" in ct.lower(), f"unexpected Content-Type: {ct!r}"
        body = r.read()
    # htmx ships as a UMD bundle; the wrapper preamble is a stable
    # content-shape check.
    assert body.startswith(b"(function("), "asset is not the htmx UMD bundle"
    # Generous floor: catches a truncated/placeholder asset but survives a
    # future htmx upgrade.
    assert len(body) > 30_000


def test_bundled_assets_are_cache_busted(live_server) -> None:
    # Every bundled ``/assets/...`` reference on the page must carry a
    # ``?v=<build>`` token. Without it, a browser on the offline LAN keeps
    # the previous release's cached JS after an app update – the picker /
    # units scripts silently run stale code (the "Box Color reverts on
    # save" report: an old color-picker.js updated the swatch but not the
    # hidden input, so Save submitted the old value).
    _, base = live_server
    status, body = _get(base, "/")
    assert status == 200
    refs = re.findall(r'(?:src|href)="(/assets/[^"]+)"', body)
    assert refs, "no bundled asset references found on the page"
    unversioned = [r for r in refs if "?v=" not in r]
    assert not unversioned, f"asset references missing a ?v= cache-bust token: {unversioned}"


def test_versioned_asset_is_immutably_cacheable(live_server) -> None:
    # A versioned URL is safe to cache hard: a new build changes the token,
    # so the URL changes. This is what makes the cache-bust effective – the
    # browser keeps the asset until the version moves, then refetches.
    _, base = live_server
    with urllib.request.urlopen(f"{base}/assets/js/color-picker.js?v=testbuild", timeout=5) as r:
        assert r.status == 200
        cc = r.headers.get("Cache-Control", "")
    assert "immutable" in cc, f"versioned asset not immutably cacheable: {cc!r}"
    assert "max-age=31536000" in cc, f"versioned asset missing long max-age: {cc!r}"


def test_unversioned_asset_must_revalidate(live_server) -> None:
    # A request without the token (direct hit / unversioned reference) must
    # revalidate, so it can never pin a stale copy across an app update.
    _, base = live_server
    with urllib.request.urlopen(f"{base}/assets/js/color-picker.js", timeout=5) as r:
        assert r.status == 200
        cc = r.headers.get("Cache-Control", "")
    assert "no-cache" in cc, f"unversioned asset is not forced to revalidate: {cc!r}"


def test_color_picker_js_syncs_hidden_input(live_server) -> None:
    # The picker's commit path must write the sibling hidden ``<input>`` (the
    # value the form actually submits), not only the swatch's visible state.
    # If a refactor drops the hidden-input sync, the swatch shows the new
    # colour but Save submits the old value – exactly the reverts-on-save
    # report. Pin the wiring in the served asset.
    _, base = live_server
    with urllib.request.urlopen(f"{base}/assets/js/color-picker.js", timeout=5) as r:
        assert r.status == 200
        js = r.read().decode()
    assert "nextElementSibling" in js
    assert "hidden.value = hex" in js


def test_detection_box_color_round_trips(live_server) -> None:
    # End-to-end guard for the reported field: a POSTed Box Color persists to
    # disk *and* comes back in the re-rendered partial (the HTMX swap body),
    # so a save can't silently revert server-side.
    server, base = live_server
    status, body = _post_form(
        base,
        "/section/detection/inference",
        {
            "confidence": "0.5",
            "interval_ms": "100",
            "max_persons": "5",
            "show_boxes": "on",
            "show_labels": "on",
            "box_color": "#ff00aa",
            "box_thickness": "3",
        },
    )
    assert status == 200
    assert load_config(server.config_path).detection.box_color == "#ff00aa"
    # The swap response the browser renders must show the new colour, not the old.
    assert 'name="box_color" value="#ff00aa"' in body
    assert 'data-value="#ff00aa"' in body


@pytest.mark.parametrize(("interval_ms", "label"), [(100, "10 FPS"), (50, "20 FPS"), (3000, "0.333 FPS")])
def test_the_detection_rate_list_shows_the_saved_rate(live_server, interval_ms: int, label: str) -> None:
    """A rate set in the file and missing in the list would be shown, and saved, as the first one."""
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.detection.interval_ms = interval_ms
    save_config(cfg, server.config_path)
    _, body = _get(base, "/section/detection")
    rates = body.split('name="interval_ms"')[1].split("</select>")[0]
    assert rates.count("selected") == 1
    assert f'value="{interval_ms}" selected>{label}<' in rates


def test_asset_version_changes_when_an_asset_changes(tmp_path, monkeypatch) -> None:
    # The token is a content fingerprint: editing any bundled asset must change
    # it (so the next server start refetches), and an unchanged dir must keep
    # the same token (so caches survive a restart that ships no asset changes).
    from openfollow.web import routes

    monkeypatch.setattr(routes, "_WEB_STATIC_DIR", tmp_path)
    (tmp_path / "app.js").write_text("one")
    first = routes._compute_asset_version()
    assert len(first) == 12 and all(c in "0123456789abcdef" for c in first)
    assert routes._compute_asset_version() == first, "unchanged dir changed the token"
    (tmp_path / "app.js").write_text("two")
    assert routes._compute_asset_version() != first, "edited asset did not bust the token"


def test_asset_version_falls_back_without_bundled_assets(tmp_path, monkeypatch) -> None:
    # A non-standard install with no static files still gets a non-empty token
    # from the build identity, so asset URLs never collapse to a bare ``?v=``.
    from openfollow import __commit__, __version__
    from openfollow.web import routes

    monkeypatch.setattr(routes, "_WEB_STATIC_DIR", tmp_path)  # empty dir
    assert routes._compute_asset_version() == (__commit__ or __version__)


@pytest.mark.parametrize(
    "section",
    [
        "general",
        "camera",
        "grid",
        "movement",
        "marker",
        "controller",
        "osc",
        "detection",
    ],
)
def test_section_partial_renders(live_server, section: str) -> None:
    _, base = live_server
    status, body = _get(base, f"/section/{section}")
    assert status == 200, f"/section/{section} returned {status}"
    assert len(body) > 50


def test_overview_partial_renders(live_server) -> None:
    _, base = live_server
    status, body = _get(base, "/section/overview")
    assert status == 200
    assert len(body) > 10


def test_overview_poll_returns_peer_rows_without_section_shell(live_server) -> None:
    # Flicker fix: the 5s overview poll swaps ONLY the peer rows, not the whole
    # section via outerHTML. The fragment must carry peer markup but NOT the
    # section shell (head / fold key / Refresh) – re-rendering the shell every
    # tick is what made the section flash.
    _, base = live_server
    status, body = _get(base, "/section/overview")
    assert status == 200
    assert "peer-item" in body  # the local-server row is always present
    assert "Station Network" not in body
    assert "data-fold-key" not in body
    assert 'class="section"' not in body


def test_overview_says_station_default_is_down_rather_than_showing_its_address(live_server) -> None:
    server, base = live_server
    server.suspend_beacons()
    status, body = _get(base, "/section/overview")
    assert status == 200
    assert '<span class="peer-address">Station default interface down</span>' in body


def test_index_overview_section_polls_only_peer_rows(live_server) -> None:
    # The polling element is the inner peer list (#overview-peers), gated on its
    # section being shown – not the whole section via outerHTML, which flickered.
    _, base = live_server
    status, body = _get(base, "/")
    assert status == 200
    peers = body[body.index('id="overview-peers"') :].split(">", 1)[0]
    assert 'hx-trigger="every 5s [pollShown(this)], poll-shown[pollShown(this)] from:body"' in peers


def test_station_network_is_the_first_box_of_status_and_diagnostics(live_server) -> None:
    _, base = live_server
    _, body = _get(base, "/")
    overview = body[body.index('id="tab-overview"') : body.index('id="tab-general"')]
    # The Overview tab is one section.
    assert overview.count('class="section"') == 1
    section = overview[overview.index('id="diagnostics-section"') :]
    # The tab's only section is always open: no fold key, so no Collapse toggle.
    assert "data-fold-key" not in section.split(">", 1)[0]
    box = section[section.index('<section class="stat-panel stations-box">') : section.index("</section>")]
    assert '<h3 class="stat-panel-title">Station Network</h3>' in box
    assert 'id="overview-peers"' in box
    # Its rows poll on their own, above the 1 s boxes.
    assert section.index("stations-box") < section.index('id="diagnostics-live"')


def test_video_source_failure_fragment_is_empty_while_healthy(live_server) -> None:
    """The Camera & Grid tab polls this every few seconds. With no failure it
    must swap in nothing, not an empty red box."""
    _, base = live_server
    status, body = _get(base, "/section/video_source/failure")
    assert status == 200
    assert body.strip() == ""


def test_video_source_failure_fragment_carries_the_box(live_server, monkeypatch) -> None:
    """The fragment is what makes a failure appear on a page that was already
    open; the section itself never re-renders."""
    server, base = live_server
    monkeypatch.setattr(
        server,
        "get_runtime_stats",
        lambda: {
            "video": {
                "failure": "unreachable",
                "failure_text": "Nothing answered at 192.0.2.10:554.",
                "failure_action": "Check the camera is powered.",
                "error_message": "Could not open resource.",
            }
        },
    )
    status, body = _get(base, "/section/video_source/failure")

    assert status == 200
    assert "Nothing answered at 192.0.2.10:554." in body
    assert "Check the camera is powered." in body
    # Its own id namespace, or the Status & Diagnostics poll steals the node.
    assert 'id="video-error-source-' in body
    # The same polite live region as the section's own render of the box.
    assert 'role="status" aria-live="polite" aria-atomic="true"' in body
    # The pipeline's own wording is not shown where there is a classification.
    assert "Could not open resource." not in body


def test_video_source_failure_fragment_carries_the_limits_box(live_server, monkeypatch) -> None:
    """A source over the limits plays on, so it has no failure; the fragment still swaps its box in."""
    from openfollow.video.source_limits import OverLimit, SourceReading, limits_snapshot

    server, base = live_server
    limits = limits_snapshot(SourceReading(1920, 1080, 60.0, (OverLimit.FRAME_RATE,)))
    monkeypatch.setattr(server, "get_runtime_stats", lambda: {"video": {"connected": True, "limits": limits}})
    status, body = _get(base, "/section/video_source/failure")

    assert status == 200
    assert "Video arrives at 60 fps, over 30 fps." in body
    assert "Set the camera or encoder to 1920×1080 at 30 fps or less." in body
    assert 'id="video-error-source-limits-' in body
    assert body.count('class="notice error"') == 1


def test_unknown_section_returns_404(live_server) -> None:
    _, base = live_server
    status, _ = _get(base, "/section/nonexistent")
    assert status == 404


def test_network_interfaces_by_name_returns_iface_keyed_options(
    live_server,
    monkeypatch,
) -> None:
    """Interface dropdown options keyed by name with IP as label suffix."""
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {
            "eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")],
            "wlan0": [SimpleNamespace(family=_socket.AF_INET, address="10.0.0.5")],
        },
    )
    _, base = live_server
    status, body = _get(base, "/network/interfaces/by_name")
    assert status == 200
    # Value = iface name, label = "iface – ip".
    assert 'value="eth0"' in body
    assert "eth0 – 192.168.178.59" in body
    assert 'value="wlan0"' in body
    # Auto-detect option always present.
    assert 'value=""' in body and "Auto-detect" in body


def test_network_interfaces_by_name_marks_pinned_iface_not_available(
    live_server,
    monkeypatch,
) -> None:
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {
            "eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")],
        },
    )
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.psn_source_iface = "wlan0_gone"
    save_config(cfg, server.config_path)

    status, body = _get(base, "/network/interfaces/by_name")
    assert status == 200
    assert '<option value="wlan0_gone" selected>wlan0_gone – not connected</option>' in body


def test_network_interfaces_by_name_current_param_overrides_psn_default(
    live_server,
    monkeypatch,
) -> None:
    """``?current=<iface>`` (the OTP picker) selects that iface, not the PSN
    default, so each picker highlights its own pin."""
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {
            "eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")],
            "wlan0": [SimpleNamespace(family=_socket.AF_INET, address="10.0.0.5")],
        },
    )
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.psn_source_iface = "eth0"
    save_config(cfg, server.config_path)

    status, body = _get(base, "/network/interfaces/by_name?current=wlan0")
    assert status == 200
    assert 'value="wlan0" selected' in body
    assert 'value="eth0" selected' not in body


def test_network_interfaces_by_name_empty_current_does_not_fall_back_to_psn(
    live_server,
    monkeypatch,
) -> None:
    """An unpinned OTP picker sends ``?current=`` (present, empty); it must NOT
    inherit the PSN default – nothing is pre-selected."""
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {"eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")]},
    )
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.psn_source_iface = "eth0"
    save_config(cfg, server.config_path)

    status, body = _get(base, "/network/interfaces/by_name?current=")
    assert status == 200
    # The PSN default must not leak into an empty OTP pin.
    assert "selected" not in body


def test_psn_save_preserves_pin_now_that_the_picker_moved(live_server) -> None:
    """The PSN section no longer posts ``psn_source_iface`` – its picker moved
    to Interface Assignment. Saving PSN must leave the pin alone rather than
    clearing it, which is the silent-data-loss trap of dropping a form field."""
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.psn_source_iface = "eth0"
    save_config(cfg, server.config_path)

    status, _body = _post_form(
        base,
        "/section/psn",
        {"psn_system_name": "Stage Left", "psn_mcast_ip": "236.10.10.10"},
    )
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.psn_system_name == "Stage Left"
    assert saved.psn_source_iface == "eth0"


def test_otp_save_preserves_pin_now_that_the_picker_moved(live_server) -> None:
    """Same guard for OTP: its Save posts no ``source_iface`` any more."""
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.otp_output.source_iface = "eth1"
    save_config(cfg, server.config_path)

    status, _body = _post_form(
        base,
        "/section/otp_output",
        {"port": "5568", "system_number": "3", "priority": "100"},
    )
    assert status == 200

    saved = load_config(server.config_path)
    saved.network_mode = "advanced"
    assert saved.otp_output.system_number == 3
    assert saved.otp_output.source_iface == "eth1"


def test_interface_assignment_renders_rows_with_resolved_addresses(
    live_server,
    monkeypatch,
) -> None:
    """The panel shows where each plane will actually bind, including rows
    left on "follow station" – an empty cell would hide the indirection."""
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {
            "eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")],
            "eth1": [SimpleNamespace(family=_socket.AF_INET, address="10.0.0.9")],
        },
    )
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.psn_source_iface = "eth0"
    cfg.otp_output.source_iface = "eth1"
    save_config(cfg, server.config_path)

    status, body = _get(base, "/section/interface_assignment")
    assert status == 200
    assert "Station default" in body
    assert "OTP output" in body
    # PSN follows the station pin and has no picker of its own.
    assert "PSN in / out" in body
    assert 'name="psn_source_iface"' in body
    assert 'name="otp_output.source_iface"' in body
    # Both resolved addresses are on screen: the station's and the OTP pin's.
    assert "192.168.178.59" in body
    assert "10.0.0.9" in body


def test_interface_assignment_shows_a_down_interface_as_an_error(
    live_server,
    monkeypatch,
) -> None:
    """A configured interface with no address must not render as some other
    interface's address – the plane will not send there."""
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {"eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")]},
    )
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.psn_source_iface = "eth0"
    cfg.otp_output.source_iface = "eth_gone"
    save_config(cfg, server.config_path)

    status, body = _get(base, "/section/interface_assignment")
    assert status == 200
    # Scope to the OTP row: the station-following rows legitimately carry the
    # station address, and it must not leak into OTP's cell.
    otp_row = body[body.index("OTP output") :].split("</tr>", 1)[0]
    assert '<span class="stat-chip off">Not connected</span>' in otp_row
    assert "192.168.178.59" not in otp_row


def _patch_ifaces(monkeypatch, ifaces: dict[str, str]) -> None:
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {name: [SimpleNamespace(family=_socket.AF_INET, address=addr)] for name, addr in ifaces.items()},
    )


def _advanced(server) -> None:
    """Put the live server's station in Advanced, where the per-plane pins live."""
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    save_config(cfg, server.config_path)


def test_interface_assignment_has_a_web_ui_row(live_server, monkeypatch) -> None:
    """The web UI gets its own pin rather than following the station: a
    station pinned to a lighting VLAN would otherwise take its own config UI
    off the office LAN as a side effect."""
    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59", "eth1": "10.0.0.9"})
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.psn_source_iface = "eth0"
    cfg.web_bind_iface = "eth1"
    save_config(cfg, server.config_path)

    status, body = _get(base, "/section/interface_assignment")
    assert status == 200
    assert 'name="web_bind_iface"' in body
    web_row = body[body.index("Web UI") :].split("</tr>", 1)[0]
    assert "10.0.0.9" in web_row
    assert "192.168.178.59" not in web_row


def test_interface_assignment_web_ui_row_defaults_to_all_interfaces(live_server) -> None:
    """Blank is not "down" for this row - unpinned means every interface, and
    reading it as an error would alarm every stock station."""
    _server, base = live_server
    _status, body = _get(base, "/section/interface_assignment")
    web_row = body[body.index("Web UI") :].split("</tr>", 1)[0]
    assert "All interfaces" in web_row
    assert "is down" not in web_row


def test_interface_assignment_web_ui_row_reads_as_the_wildcard_when_the_pin_is_down(
    live_server,
    monkeypatch,
) -> None:
    """Unlike the protocol rows, a down pin here is not an error: the runtime
    serves on every interface rather than failing closed, so the row has to
    say that instead of implying the UI is unreachable."""
    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59"})
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.web_bind_iface = "eth_gone"
    save_config(cfg, server.config_path)

    _status, body = _get(base, "/section/interface_assignment")
    web_row = body[body.index("Web UI") :].split("</tr>", 1)[0]
    assert "eth_gone is down - all interfaces" in web_row
    assert "192.168.178.59" not in web_row


def test_interface_assignment_web_ui_row_is_read_only_under_a_literal_bind(live_server, monkeypatch) -> None:
    """``web_bind`` outranks the interface picker, so an editable picker there
    could never take effect - and with the pin blank it would report "All
    interfaces" for a UI answering at exactly one."""
    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59"})
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.web_bind = "192.168.178.59"
    save_config(cfg, server.config_path)

    _status, body = _get(base, "/section/interface_assignment")
    web_row = body[body.index("Web UI") :].split("</tr>", 1)[0]
    assert 'name="web_bind_iface"' not in web_row, "the picker cannot apply while web_bind is set"
    assert "web_bind in config.toml" in web_row
    assert "192.168.178.59" in web_row


def test_interface_assignment_web_ui_row_stays_editable_without_one(live_server, monkeypatch) -> None:
    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59"})
    _server, base = live_server
    _status, body = _get(base, "/section/interface_assignment")
    web_row = body[body.index("Web UI") :].split("</tr>", 1)[0]
    assert 'name="web_bind_iface"' in web_row


def test_interface_assignment_web_ui_pin_warns_with_the_surviving_url(live_server, monkeypatch) -> None:
    """The address that stops working is the one the operator is reading this
    on, so the warning has to name the replacement before the restart."""
    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59", "eth1": "10.0.0.9"})
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.web_bind_iface = "eth1"
    save_config(cfg, server.config_path)

    _status, body = _get(base, "/section/interface_assignment")
    assert "http://10.0.0.9" in body
    # Names the on-screen escape, so a lockout has a documented way back.
    assert "Network screen" in body


def test_interface_assignment_unpinned_web_ui_shows_no_warning(live_server) -> None:
    _server, base = live_server
    _status, body = _get(base, "/section/interface_assignment")
    assert "After a restart the web UI answers only on" not in body


def test_interface_assignment_web_ui_pin_offers_a_restart(live_server, monkeypatch) -> None:
    """The listening socket can't be moved under the request being served on
    it, so this one pin needs a restart the other rows don't."""
    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59", "eth1": "10.0.0.9"})
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.web_bind_iface = "eth1"
    save_config(cfg, server.config_path)

    _status, body = _get(base, "/section/interface_assignment")
    # Its own red action, not a second kind of Save, through the shared restart flow.
    tag_start = body.rindex("<button", 0, body.index('onclick="openfollowRestart('))
    button = body[tag_start : body.index("</button>", tag_start)]
    assert 'type="button" class="danger"' in button
    assert button.endswith(">Restart OpenFollow")
    assert "Save &amp; Restart" not in body


def test_interface_assignment_offers_a_restart_for_a_pin_to_a_down_interface(
    live_server,
    monkeypatch,
) -> None:
    """A pin naming a down interface resolves to the same wildcard the server
    is already on, so comparing addresses reports nothing pending – and the
    operator is never told the pin has not taken effect."""
    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59"})
    server, base = live_server
    monkeypatch.setattr(
        server,
        "_web_bind_advisory_provider",
        lambda: {"status": "", "banner": "", "resolved_ip": "", "bind_at_start": "", "iface_at_start": ""},
        raising=False,
    )
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.web_bind_iface = "eth_gone"
    save_config(cfg, server.config_path)

    _status, body = _get(base, "/section/interface_assignment")
    assert "openfollowRestart(" in body


def test_interface_assignment_offers_no_restart_once_the_pin_is_in_force(
    live_server,
    monkeypatch,
) -> None:
    """Self-clearing: after the restart the recorded pin equals the saved one
    and the button goes away, even though the pin never resolved."""
    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59"})
    server, base = live_server
    monkeypatch.setattr(
        server,
        "_web_bind_advisory_provider",
        lambda: {"status": "down", "banner": "", "resolved_ip": "", "bind_at_start": "", "iface_at_start": "eth_gone"},
        raising=False,
    )
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.web_bind_iface = "eth_gone"
    save_config(cfg, server.config_path)

    _status, body = _get(base, "/section/interface_assignment")
    assert "openfollowRestart(" not in body


def test_interface_assignment_names_the_address_a_restart_moves_the_web_ui_to(live_server, monkeypatch) -> None:
    _patch_ifaces(monkeypatch, {"eth1": "10.0.0.9"})
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.web_bind_iface = "eth1"
    save_config(cfg, server.config_path)
    status, body = _get(base, "/section/interface_assignment")
    assert status == 200
    assert "After a restart the web UI answers only on http://10.0.0.9" in body


_IA_STATUS = "/section/interface_assignment/status"


def _ia_status(base: str, seen: str | None = None) -> tuple[str, str | None]:
    """The poll's body and the event its ``HX-Trigger`` header names, if any."""
    query = "" if seen is None else "?" + urllib.parse.urlencode({"seen": seen})
    status, body, headers = _raw_request(base, _IA_STATUS + query, headers={}, method="GET")
    assert status == 200
    return body, {k.lower(): v for k, v in headers.items()}.get("hx-trigger")


def _ia_fingerprint(body: str) -> str:
    match = re.search(r'id="ia-options-fp" data-fp="([0-9a-f]+)"', body)
    assert match is not None
    return match.group(1)


def _ia_address(body: str, slot: str) -> str:
    match = re.search(rf'<span id="{slot}"[^>]*>\n(.*?)\n</span>', body, re.S)
    assert match is not None
    return match.group(1).strip()


def test_the_interface_assignment_poll_replaces_every_address_cell_and_no_picker(live_server, monkeypatch) -> None:
    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59", "eth1": "10.0.0.9"})
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.psn_source_iface = "eth0"
    cfg.otp_output.source_iface = "eth1"
    save_config(cfg, server.config_path)

    _status, panel = _get(base, "/section/interface_assignment")
    body, _event = _ia_status(base)
    cells = re.findall(r'<span id="(ia-addr-[^"]+)">', panel)
    assert len(cells) == len(re.findall(r"<tr class=", panel)) > 5
    assert re.findall(r'<span id="(ia-addr-[^"]+)" hx-swap-oob="true">', body) == cells
    # An unsaved choice lives in the pickers, so the poll never sends one.
    assert "<select" not in body
    assert _ia_address(body, "ia-addr-otp_output-2e-source_iface") == "10.0.0.9"


def test_the_interface_assignment_poll_tells_apart_ids_that_differ_by_punctuation(live_server, monkeypatch) -> None:
    from openfollow.configuration import OscDestinationConfig

    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59", "eth1": "10.0.0.9"})
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.psn_source_iface = "eth0"
    cfg.osc_destinations.destinations = [
        OscDestinationConfig(id="media.v2", name="A", host="198.51.100.1", source_iface="eth1"),
        OscDestinationConfig(id="media-v2", name="B", host="198.51.100.2", source_iface="eth0"),
    ]
    save_config(cfg, server.config_path)

    _status, panel = _get(base, "/section/interface_assignment")
    cells = re.findall(r'<span id="(ia-addr-[^"]+)">', panel)
    assert len(set(cells)) == len(cells)
    body, _event = _ia_status(base)
    assert re.findall(r'<span id="(ia-addr-[^"]+)" hx-swap-oob="true">', body) == cells
    assert "10.0.0.9" in _ia_address(body, "ia-addr-osc_destinations-2e-media-2e-v2-2e-source_iface")
    assert "192.168.178.59" in _ia_address(body, "ia-addr-osc_destinations-2e-media-2d-v2-2e-source_iface")


@pytest.mark.parametrize(
    ("present", "chip"),
    [({"eth0": "192.168.178.59"}, "Not connected"), ({"eth0": "192.168.178.59", "eth1": None}, "Interface down")],
    ids=["unplugged", "no-address"],
)
def test_the_interface_assignment_poll_shows_an_outage_without_a_scan(live_server, monkeypatch, present, chip) -> None:
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59", "eth1": "10.0.0.9"})
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.psn_source_iface = "eth0"
    cfg.otp_output.source_iface = "eth1"
    save_config(cfg, server.config_path)
    _get(base, "/section/interface_assignment")

    # A present interface without an IPv4 address still lists, under a link-layer entry.
    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {
            name: [SimpleNamespace(family=_socket.AF_INET if addr else _socket.AF_INET6, address=addr or "fe80::1")]
            for name, addr in present.items()
        },
    )
    body, _event = _ia_status(base)
    assert _ia_address(body, "ia-addr-otp_output-2e-source_iface") == f'<span class="stat-chip off">{chip}</span>'
    assert _ia_address(body, "ia-addr-psn_source_iface") == "192.168.178.59"


def _relabel(server: Any, _monkeypatch: Any) -> None:
    cfg = load_config(server.config_path)
    cfg.interface_labels = {"eth1": "Lighting"}
    save_config(cfg, server.config_path)


@pytest.mark.parametrize(
    "change",
    [
        _relabel,
        lambda _server, monkeypatch: _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59"}),
        lambda _server, monkeypatch: _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59", "eth1": "10.0.0.10"}),
        lambda _server, monkeypatch: _patch_ifaces(
            monkeypatch, {"eth0": "192.168.178.59", "eth1": "10.0.0.9", "eth2": "10.1.0.9"}
        ),
    ],
    ids=["label-saved", "adapter-unplugged", "address-changed", "adapter-plugged-in"],
)
def test_the_interface_assignment_poll_reloads_the_pickers_once_their_list_changes(
    live_server, monkeypatch, change
) -> None:
    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59", "eth1": "10.0.0.9"})
    server, base = live_server
    _status, panel = _get(base, "/section/interface_assignment")
    seen = _ia_fingerprint(panel)
    body, event = _ia_status(base, seen)
    assert event is None
    assert _ia_fingerprint(body) == seen

    change(server, monkeypatch)
    body, event = _ia_status(base, seen)
    assert event == "iface-options-changed"
    changed = _ia_fingerprint(body)
    assert changed != seen
    # The page keeps the new fingerprint, so the next poll is quiet again.
    assert _ia_status(base, changed)[1] is None


def test_the_interface_assignment_poll_without_a_fingerprint_reloads_nothing(live_server) -> None:
    _server, base = live_server
    assert _ia_status(base)[1] is None


def test_the_interface_assignment_panel_polls_and_its_pickers_can_reload_in_place(live_server) -> None:
    _server, base = live_server
    _status, panel = _get(base, "/section/interface_assignment")
    poller = panel[panel.rindex("<div", 0, panel.index(f'hx-get="{_IA_STATUS}"')) :].split("</div>", 1)[0]
    assert 'hx-trigger="every 5s [pollShown(this)], poll-shown[pollShown(this)] from:body"' in poller
    assert 'hx-swap="none"' in poller and 'hx-target="this"' in poller
    assert 'document.getElementById("ia-options-fp").dataset.fp' in poller
    selects = re.findall(r'<select [^>]*data-options-url="([^"]+)"[^>]*hx-get="([^"]+)"', panel)
    assert len(selects) == panel.count("<select ") > 3
    for options_url, load_url in selects:
        assert load_url.startswith(options_url + "&current=")
    _status, page = _get(base, "/")
    assert "document.addEventListener('iface-options-changed', refreshIfacePickers);" in page


def test_interface_assignment_offers_no_restart_when_the_bind_already_matches(live_server) -> None:
    """Self-clearing: once the server is listening on what the config asks
    for, the restart button goes away on its own rather than staying as
    permanent noise."""
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.web_bind = server.bind_host
    save_config(cfg, server.config_path)

    _status, body = _get(base, "/section/interface_assignment")
    assert "openfollowRestart(" not in body


def test_interface_assignment_saves_the_web_ui_pin(live_server, monkeypatch) -> None:
    _patch_ifaces(monkeypatch, {"eth0": "192.168.178.59", "eth1": "10.0.0.9"})
    server, base = live_server
    _advanced(server)
    status, _body = _post_form(
        base,
        "/section/interface_assignment",
        {"psn_source_iface": "eth0", "otp_output.source_iface": "", "web_bind_iface": "eth1"},
    )
    assert status == 200
    assert load_config(server.config_path).web_bind_iface == "eth1"


def test_interface_assignment_surfaces_the_runtime_fallback(tmp_path, monkeypatch) -> None:
    """When the pin missed at boot the panel has to say the UI is serving
    everywhere. A panel that showed only the configured pin would let the
    operator believe a bind that never happened."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)
    config_path = tmp_path / "config.toml"
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="TestSystem",
            web_bind_advisory_provider=lambda: {
                "status": "down",
                "banner": "Web UI is pinned to 'eth7', which has no address.",
                "resolved_ip": "",
            },
        )
    ) as (_server, base):
        _status, body = _get(base, "/section/interface_assignment")
    assert "Web UI is pinned to &#039;eth7&#039;, which has no address." in body


def test_interface_assignment_renders_and_saves_the_sender_rows(live_server, monkeypatch) -> None:
    """RTTrPM and each OSC destination get a picker on the panel, and a save
    writes the destination pin to disk."""
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {"eth1": [SimpleNamespace(family=_socket.AF_INET, address="10.0.0.9")]},
    )
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.rttrpm_output.source_iface = "eth1"
    save_config(cfg, server.config_path)

    status, body = _get(base, "/section/interface_assignment")
    assert status == 200
    assert 'name="rttrpm_output.source_iface"' in body
    assert 'name="osc_destinations.default.source_iface"' in body
    assert "OSC Destination Default" in body
    assert 'data-feature="rttrpm"' in body

    status, _ = _post_form(
        base,
        "/section/interface_assignment",
        {"osc_destinations.default.source_iface": "eth1", "rttrpm_output.source_iface": "eth1"},
    )
    assert status == 200
    saved = load_config(server.config_path)
    saved.network_mode = "advanced"
    assert saved.osc_destinations.destinations[0].source_iface == "eth1"
    assert saved.rttrpm_output.source_iface == "eth1"


def _pin_osc_destinations(cfg: Any, pin: str) -> None:
    for dest in cfg.osc_destinations.destinations:
        dest.source_iface = pin


_SENDER_POINTERS = {
    "/section/otp_output": lambda cfg, pin: setattr(cfg.otp_output, "source_iface", pin),
    "/section/rttrpm_output": lambda cfg, pin: setattr(cfg.rttrpm_output, "source_iface", pin),
    "/section/osc": lambda cfg, pin: setattr(cfg.osc, "listen_iface", pin),
    "/section/osc_destinations": _pin_osc_destinations,
}


@pytest.mark.parametrize("path", sorted(_SENDER_POINTERS))
@pytest.mark.parametrize(
    ("pin", "shown"), [("", diagnostics.FOLLOWS_STATION_DEFAULT), ("eth7", "eth7")], ids=["blank", "pinned"]
)
def test_sender_sections_point_to_the_panel_with_their_own_pin(live_server, path: str, pin: str, shown: str) -> None:
    """Each section shows its row's pin read-only, and Station default's wording only when it is blank."""
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    _SENDER_POINTERS[path](cfg, pin)
    save_config(cfg, server.config_path)

    status, body = _get(base, path)
    assert status == 200
    assert f'<span class="ia-pointer-value">{shown}</span>' in body
    assert "goToSection('general', 'interface-assignment')" in body
    assert 'name="source_iface"' not in body


def test_interface_assignment_scan_rerenders_the_panel(live_server) -> None:
    """Scan re-renders instead of refreshing the pickers in place: an in-place
    refresh re-marked the SAVED value as selected and silently discarded an
    unsaved choice."""
    _server, base = live_server
    _status, body = _get(base, "/section/interface_assignment")
    assert 'hx-get="/section/interface_assignment"' in body
    assert 'hx-target="#interface-assignment-section"' in body
    # The pickers load once and are not re-fetched by Scan.
    assert "click from:#refresh-iface-assignment" not in body


def test_interface_assignment_pickers_have_accessible_names(live_server) -> None:
    """A <th scope="row"> names cells, not a nested control."""
    _server, base = live_server
    _status, body = _get(base, "/section/interface_assignment")
    assert 'aria-label="Station default interface"' in body
    assert 'aria-label="OTP output interface"' in body


def test_protocol_sections_link_switches_to_the_general_tab(live_server) -> None:
    """A bare href="#id" does nothing when the target sits in a display:none
    tab, so the pointer had no effect at all."""
    server, base = live_server
    _advanced(server)
    for path in ("/section/psn", "/section/otp_output", "/section/osc"):
        _status, body = _get(base, path)
        assert "goToSection('general', 'interface-assignment')" in body


def test_interface_assignment_save_round_trips_to_disk(
    live_server,
    monkeypatch,
) -> None:
    """One POST writes pins that live on different owning dataclasses."""
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {
            "eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")],
            "eth1": [SimpleNamespace(family=_socket.AF_INET, address="10.0.0.9")],
        },
    )
    server, base = live_server
    _advanced(server)

    status, body = _post_form(
        base,
        "/section/interface_assignment",
        {
            "psn_source_iface": "eth0",
            "otp_output.source_iface": "eth1",
            "osc.listen_iface": "eth1",
        },
    )
    assert status == 200
    assert "saved" in body

    saved = load_config(server.config_path)
    saved.network_mode = "advanced"
    assert saved.psn_source_iface == "eth0"
    assert saved.otp_output.source_iface == "eth1"
    # The panel is the only editing surface for the OSC pin, so the dotted form
    # key, the template's submission and the on-disk field have to agree end to
    # end - a unit test on ``apply_section_data`` alone cannot see a mismatch
    # between them.
    assert saved.osc.listen_iface == "eth1"


def test_interface_assignment_save_can_clear_a_pin(
    live_server,
    monkeypatch,
) -> None:
    """Selecting "follow station interface" must undo a pin – otherwise a
    plane can be moved onto its own NIC but never moved back."""
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {"eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")]},
    )
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.otp_output.source_iface = "eth1"
    save_config(cfg, server.config_path)

    status, _body = _post_form(
        base,
        "/section/interface_assignment",
        {"psn_source_iface": "eth0", "otp_output.source_iface": ""},
    )
    assert status == 200
    assert load_config(server.config_path).otp_output.source_iface == ""


def test_network_interfaces_by_name_blank_station_relabels_empty_option(
    live_server,
    monkeypatch,
) -> None:
    """Per-plane pickers ask for ``?blank=station``: an empty pin there means
    "follow the station interface", not "let the OS choose", and the label has
    to say so or the indirection is invisible."""
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {"eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")]},
    )
    _server, base = live_server

    status, body = _get(base, "/network/interfaces/by_name?blank=station&current=")
    assert status == 200
    assert "Follow station default interface" in body
    assert "Auto-detect" not in body


def test_network_interfaces_by_name_unknown_blank_falls_back_to_auto_detect(
    live_server,
    monkeypatch,
) -> None:
    """The blank label is allow-listed, never interpolated – an unknown (or
    crafted) ``?blank=`` renders the default wording rather than reaching the
    HTML."""
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    monkeypatch.setattr(
        net_utils_mod.psutil,
        "net_if_addrs",
        lambda: {"eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")]},
    )
    _server, base = live_server

    status, body = _get(base, "/network/interfaces/by_name?blank=%3Cscript%3E&current=")
    assert status == 200
    assert "Auto-detect" in body
    assert "<script>" not in body


# ---------------------------------------------------------------------------
# JSON API – shape and content
# ---------------------------------------------------------------------------


def test_api_info_returns_expected_fields(live_server) -> None:
    server, base = live_server
    status, data = _get_json(base, "/api/info")
    assert status == 200
    assert data["name"] == "TestSystem"
    assert "ip" in data
    assert data["port"] == server.port
    # Must reflect the real package version, not the legacy "0.1.0" placeholder.
    assert data["version"] == openfollow.__version__


def test_api_info_and_peers_name_the_fallback_port_served(tmp_path, monkeypatch) -> None:
    from openfollow.web import server as server_mod

    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        configured = taken.getsockname()[1]

        def _factory(port: int) -> ConfigWebServer:
            monkeypatch.setattr(server_mod, "_FALLBACK_PORTS", (port,))
            return ConfigWebServer(
                config_path=str(tmp_path / "config.toml"), host="127.0.0.1", port=configured, system_name="TestSystem"
            )

        with live_on_free_port(_factory) as (_server, base):
            _status, info = _get_json(base, "/api/info")
            _status, peers = _get_json(base, "/api/peers")

    served = int(base.rsplit(":", 1)[1])
    assert served != configured
    assert info["port"] == served
    assert peers["local"]["port"] == served


def test_api_stats_returns_json(live_server) -> None:
    _, base = live_server
    status, data = _get_json(base, "/api/stats")
    assert status == 200
    assert isinstance(data, dict)


def test_api_update_status_returns_json(live_server) -> None:
    _, base = live_server
    status, data = _get_json(base, "/api/update-status")
    assert status == 200
    assert isinstance(data, dict)


def test_api_peers_returns_local_and_peers_keys(live_server) -> None:
    server, base = live_server
    status, data = _get_json(base, "/api/peers")
    assert status == 200
    assert "local" in data
    assert "peers" in data
    local = data["local"]
    assert local["name"] == "TestSystem"
    assert local["port"] == server.port
    # local.version must be the real package version, not the "0.1.0" placeholder.
    assert local["version"] == openfollow.__version__


def test_api_config_returns_full_config(live_server) -> None:
    _, base = live_server
    status, data = _get_json(base, "/api/config")
    assert status == 200
    # Spot-check top-level keys that must always exist
    for key in ("video_source_type", "psn_system_name", "camera", "grid", "marker"):
        assert key in data, f"Missing key: {key}"


@pytest.mark.parametrize(
    "section",
    [
        "general",
        "video_source",
        "camera",
        "grid",
        "movement",
        "marker",
        "controller",
        "osc",
        "detection",
    ],
)
def test_api_get_section_returns_dict(live_server, section: str) -> None:
    _, base = live_server
    status, data = _get_json(base, f"/api/config/{section}")
    assert status == 200, f"/api/config/{section} returned {status}"
    assert isinstance(data, dict)


def test_api_get_unknown_section_returns_404(live_server) -> None:
    _, base = live_server
    status, data = _get_json(base, "/api/config/doesnotexist")
    assert status == 404
    assert "error" in data


# ---------------------------------------------------------------------------
# Config persistence – POST then re-read the saved file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/api/config/camera", "/api/config/camera/broadcast"])
@pytest.mark.parametrize("payload", [[1, 2], [], "abc", 5, True])
def test_a_section_body_that_is_no_object_is_refused(live_server, path: str, payload: object) -> None:
    server, base = live_server
    before = load_config(server.config_path)
    status, data = _post_raw_json(base, path, payload)
    assert (status, data) == (400, {"error": "Expected a JSON object"})
    assert load_config(server.config_path) == before


def test_api_post_camera_persists_values(live_server) -> None:
    server, base = live_server
    status, data = _post_json(base, "/api/config/camera", {"pos_x": 3.5, "pos_z": 7.0})
    assert status == 200
    assert data.get("success") is True

    saved = load_config(server.config_path)
    assert saved.camera.pos_x == pytest.approx(3.5)
    assert saved.camera.pos_z == pytest.approx(7.0)


def test_api_post_osc_persists_enabled_flag(live_server) -> None:
    server, base = live_server
    status, data = _post_json(base, "/api/config/osc", {"enabled": True, "port": 9001})
    assert status == 200
    assert data.get("success") is True

    saved = load_config(server.config_path)
    assert saved.osc.enabled is True
    assert saved.osc.port == 9001


def test_api_post_grid_persists_dimensions(live_server) -> None:
    server, base = live_server
    status, data = _post_json(base, "/api/config/grid", {"width": 30.0, "depth": 20.0})
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.grid.width == pytest.approx(30.0)
    assert saved.grid.depth == pytest.approx(20.0)


def test_api_post_grid_max_height_round_trips(live_server) -> None:
    """``max_height`` saves and loads as a positive float like other dimensions."""
    server, base = live_server
    _post_json(base, "/api/config/grid", {"max_height": 4.0})
    saved = load_config(server.config_path)
    assert saved.grid.max_height == pytest.approx(4.0)


def test_api_post_grid_max_height_emptied_clears_to_zero(live_server) -> None:
    server, base = live_server
    # First: set a non-zero height.
    _post_json(base, "/api/config/grid", {"max_height": 4.0})
    saved = load_config(server.config_path)
    assert saved.grid.max_height == pytest.approx(4.0)
    # Then: clear via empty string. Must collapse to 0 (= unset).
    _post_json(base, "/api/config/grid", {"max_height": ""})
    saved = load_config(server.config_path)
    assert saved.grid.max_height == 0.0


def test_api_post_grid_max_height_negative_collapses_to_zero(live_server) -> None:
    """Negative ``max_height`` collapses to 0 in ``GridConfig.__post_init__``;
    the save round-trip must produce 0, not -2."""
    server, base = live_server
    _post_json(base, "/api/config/grid", {"max_height": -2.0})
    saved = load_config(server.config_path)
    assert saved.grid.max_height == 0.0


def test_api_post_movement_persists_speed_settings(live_server) -> None:
    server, base = live_server
    status, data = _post_json(
        base,
        "/api/config/movement",
        {"min_speed": 0.5, "move_speed": 2.5, "max_speed": 5.0},
    )
    assert status == 200
    assert data.get("success") is True

    saved = load_config(server.config_path)
    assert saved.marker.min_speed == pytest.approx(0.5)
    assert saved.marker.move_speed == pytest.approx(2.5)
    assert saved.marker.max_speed == pytest.approx(5.0)


def test_api_post_movement_persists_default_position(live_server) -> None:
    server, base = live_server
    status, data = _post_json(
        base,
        "/api/config/movement",
        {"default_pos_x": 1.0, "default_pos_y": -2.0, "default_pos_z": 3.5},
    )
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.marker.default_pos_x == pytest.approx(1.0)
    assert saved.marker.default_pos_y == pytest.approx(-2.0)
    assert saved.marker.default_pos_z == pytest.approx(3.5)


def test_api_post_unknown_section_returns_404(live_server) -> None:
    _, base = live_server
    status, data = _post_json(base, "/api/config/bogus", {"x": 1})
    assert status == 404
    assert "error" in data


def test_api_post_invalid_json_returns_400(live_server) -> None:
    _, base = live_server
    req = urllib.request.Request(
        f"{base}/api/config/camera",
        data=b"not json {{{{",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code
    assert status == 400


# ---------------------------------------------------------------------------
# Form POST routes – templates must render after save
# ---------------------------------------------------------------------------


def test_form_post_camera_renders_saved_partial(live_server) -> None:
    _, base = live_server
    status, body = _post_form(base, "/section/camera", {"pos_x": "1.5", "pos_y": "-5.0", "pos_z": "4.0"})
    assert status == 200
    assert len(body) > 50


_HELD_PINS = [[0.8, 0.9], [0.2, 0.9], [0.3, 0.6], [0.7, 0.6]]
# The default grid's corners: DSL, DSR, USR, USL.
_DEFAULT_CORNERS = [(5.0, 0.0, 0.0), (-5.0, 0.0, 0.0), (-5.0, 6.0, 0.0), (5.0, 6.0, 0.0)]


def _corner_marks(pins=_HELD_PINS, corners=_DEFAULT_CORNERS) -> list[dict]:
    return [
        {"id": n, "name": name, "kind": "known", "x": x, "y": y, "z": z, "pin": pin}
        for n, (name, (x, y, z), pin) in enumerate(zip(("DSL", "DSR", "USR", "USL"), corners, pins, strict=True), 1)
    ]


def _held_camera(mode: str = "simple") -> CameraConfig:
    marks = _corner_marks()
    if mode == "advanced":
        marks.append(
            {
                "id": 5,
                "kind": "triangulated",
                "from_a": 1,
                "from_b": 2,
                "distance_a": 21.4,
                "distance_b": 23.9,
                "z": 0.0,
                "pin": [0.4, 0.2],
            }
        )
    return CameraConfig(calibration_mode=mode, calibration_marks=marks)  # type: ignore[arg-type]


def _held(cfg_camera) -> list[tuple]:
    return [(m.id, m.x, m.y, m.z, m.pin) for m in cfg_camera.calibration_marks]


def test_a_pose_posted_without_marks_clears_the_calibration(live_server) -> None:
    """The marks describe the pose the Setup Wizard solved; a pose written by anything else leaves none behind."""
    server, base = live_server
    camera = _held_camera("advanced")
    camera.calibration_height = 9.8
    save_config(AppConfig(camera=camera), server.config_path)
    status, _body = _post_form(base, "/section/camera", {"pos_x": "1.5", "pos_y": "-5.0", "pos_z": "4.0"})
    assert status == 200
    saved = load_config(server.config_path).camera
    assert (saved.pos_x, saved.calibration_mode, saved.calibration_marks, saved.calibration_height) == (
        1.5,
        "simple",
        [],
        None,
    )


def test_a_camera_write_that_keeps_the_pose_keeps_the_calibration(live_server) -> None:
    server, base = live_server
    camera = _held_camera("advanced")
    camera.calibration_height = 9.8
    save_config(AppConfig(camera=camera), server.config_path)
    status, _body = _post_json(base, "/api/config/camera", {"lens_k1": -0.2, "pos_x": camera.pos_x})
    assert status == 200
    saved = load_config(server.config_path).camera
    assert (saved.lens_k1, saved.calibration_mode, saved.calibration_height) == (-0.2, "advanced", 9.8)
    assert [m.id for m in saved.calibration_marks] == [1, 2, 3, 4, 5]


def test_the_setup_wizard_s_pose_with_its_marks_keeps_them(live_server) -> None:
    server, base = live_server
    save_config(AppConfig(camera=_held_camera("advanced")), server.config_path)
    marks = [asdict(m) for m in _held_camera("advanced").calibration_marks][:4]
    status, _body = _post_json(
        base,
        "/api/config/camera",
        {"pos_x": 2.0, "yaw": 12.0, "calibration_mode": "advanced", "calibration_marks": marks},
    )
    assert status == 200
    saved = load_config(server.config_path).camera
    assert (saved.pos_x, saved.yaw, [m.id for m in saved.calibration_marks]) == (2.0, 12.0, [1, 2, 3, 4])


def test_an_import_bringing_a_pose_without_marks_clears_the_calibration(live_server) -> None:
    server, base = live_server
    save_config(AppConfig(camera=_held_camera("advanced")), server.config_path)
    status, _ = _post_json(base, "/api/config/import", {"camera": {"pos_x": 3.0, "fov": 40.0}})
    assert status == 200
    saved = load_config(server.config_path).camera
    assert (saved.pos_x, saved.fov, saved.calibration_marks) == (3.0, 40.0, [])


def _post_grid(base: str, how: str, fields: dict) -> int:
    if how == "form":
        return _post_form(base, "/section/grid", {k: str(v) for k, v in fields.items()})[0]
    return _post_json(base, "/api/config/grid" if how == "api" else "/api/config/grid/broadcast", fields)[0]


@pytest.mark.parametrize("how", ["form", "api", "broadcast"])
@pytest.mark.parametrize(
    "moved", [{"width": 12.0}, {"depth": 8.0}, {"x_offset": 0.5}, {"y_offset": 2.0}, {"z_offset": 0.3}]
)
def test_a_grid_write_that_moves_the_corners_moves_and_unpins_simples_corners(live_server, how: str, moved) -> None:
    """Simple's corners are the grid's: they move with it, and their pins were placed on the old ones."""
    from openfollow.configuration import grid_corner_positions

    server, base = live_server
    save_config(AppConfig(camera=_held_camera()), server.config_path)
    assert _post_grid(base, how, moved) == 200
    cfg = load_config(server.config_path)
    g = cfg.grid
    corners = grid_corner_positions(g.width, g.depth, g.x_offset, g.y_offset, g.z_offset)
    assert corners != [list(c) for c in _DEFAULT_CORNERS]
    assert cfg.camera.calibration_mode == "simple"
    assert _held(cfg.camera) == [(n, *corner, []) for n, corner in enumerate(corners, start=1)]


@pytest.mark.parametrize("how", ["form", "api"])
def test_a_grid_write_in_advanced_leaves_the_marks_as_they_are(live_server, how: str) -> None:
    """Advanced's marks are the operator's own measurements, not the grid's corners."""
    server, base = live_server
    save_config(AppConfig(camera=_held_camera("advanced")), server.config_path)
    before = _held(load_config(server.config_path).camera)
    assert _post_grid(base, how, {"width": 12.0, "z_offset": 0.3}) == 200
    assert _held(load_config(server.config_path).camera) == before


@pytest.mark.parametrize("how", ["form", "api", "broadcast"])
@pytest.mark.parametrize(
    "kept", [{"spacing": 0.5}, {"max_height": 4.0}, {"width": 10.0, "depth": 6.0}, {"width": 10.0004}]
)
def test_a_grid_write_that_leaves_the_corners_keeps_the_corner_pins(live_server, how: str, kept: dict) -> None:
    server, base = live_server
    save_config(AppConfig(camera=_held_camera()), server.config_path)
    assert _post_grid(base, how, kept) == 200
    assert [m.pin for m in load_config(server.config_path).camera.calibration_marks] == _HELD_PINS


def test_an_imperial_grid_form_save_of_the_same_grid_keeps_the_corner_pins(live_server) -> None:
    """The form shows each length to a hundredth of an inch; posting it back unchanged is no move."""
    from openfollow.configuration import GridConfig
    from openfollow.units import UnitSystem, format_length

    server, base = live_server
    cfg = AppConfig(camera=_held_camera(), grid=GridConfig(width=10.37, y_offset=2.91))
    cfg.ui.unit_system = "imperial"
    # Pinned on this grid's own corners.
    for mark, pin in zip(cfg.camera.calibration_marks, _HELD_PINS, strict=True):
        mark.pin = list(pin)
    save_config(cfg, server.config_path)
    assert [m.pin for m in load_config(server.config_path).camera.calibration_marks] == _HELD_PINS
    shown = {
        name: format_length(getattr(cfg.grid, name), UnitSystem.IMPERIAL)
        for name in ("width", "depth", "x_offset", "y_offset", "z_offset")
    }
    assert _post_grid(base, "form", shown) == 200
    assert [m.pin for m in load_config(server.config_path).camera.calibration_marks] == _HELD_PINS


_ITS_PINS = [[0.1, 0.9], [0.9, 0.9], [0.8, 0.5], [0.2, 0.5]]
_WIDE_CORNERS = [(6.0, 0.0, 0.0), (-6.0, 0.0, 0.0), (-6.0, 6.0, 0.0), (6.0, 6.0, 0.0)]


@pytest.mark.parametrize(
    ("camera", "grid", "marks"),
    [
        # another grid and no marks of its own: this station's corners move and lose their pins
        ({"lens_k1": -0.1}, {"width": 12.0}, _corner_marks([[]] * 4, _WIDE_CORNERS)),
        # its own marks, on its own grid
        (
            {"calibration_marks": _corner_marks(_ITS_PINS, _WIDE_CORNERS)},
            {"width": 12.0},
            _corner_marks(_ITS_PINS, _WIDE_CORNERS),
        ),
        # the same corners
        ({"lens_k1": -0.1}, {"spacing": 0.5}, _corner_marks()),
    ],
)
def test_an_import_applies_the_grid_before_the_camera(live_server, camera, grid, marks) -> None:
    server, base = live_server
    save_config(AppConfig(camera=_held_camera()), server.config_path)
    status, _ = _post_json(base, "/api/config/import", {"camera": camera, "grid": grid})
    assert status == 200
    assert _held(load_config(server.config_path).camera) == [(m["id"], m["x"], m["y"], m["z"], m["pin"]) for m in marks]


def _calibration_rows(camera_html: str) -> tuple[str, list[list[str]]]:
    start = camera_html.index('<details class="inline-advanced" id="camera-calibration-marks">')
    group = camera_html[start : camera_html.index("</table>", start)]
    assert "<input" not in group and "<select" not in group
    title = re.search(r"<summary>(.*?)</summary>", group)
    assert title is not None
    body = group[group.index("<tbody>") :]
    rows = [re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row) for row in re.findall(r"<tr>(.*?)</tr>", body, re.S)]
    return title.group(1), rows


@pytest.mark.parametrize(("mode", "kind"), [("simple", "Simple"), ("advanced", "Advanced")])
def test_the_camera_tab_lists_the_calibration_marks_read_only(live_server, mode: str, kind: str) -> None:
    server, base = live_server
    camera = _held_camera(mode)
    camera.calibration_marks[1].pin = []
    if mode == "advanced":
        camera.calibration_marks[4].position = [2.5, 9.0, 0.0]
    save_config(AppConfig(camera=camera), server.config_path)
    status, html_text = _get(base, "/section/camera")
    assert status == 200
    shown_title, rows = _calibration_rows(html_text)
    assert shown_title == "Calibration points"
    readout = _readout(_camera_section(html_text))
    assert readout["Type"] == kind
    # Each kind counts its pinned points; Simple's points are its corners.
    assert readout["Pinned"] == ("3 of 4 corners" if mode == "simple" else "3 of 4 known points, 1 triangulated point")
    # Without video there is no picture to count an error in.
    assert rows[0] == ["DSL", "Known point", "X = 5.000 m<br>Y = 0.000 m<br>Z = 0.000 m", "–", "Yes", "–"]
    assert rows[1] == ["DSR", "Known point", "X = -5.000 m<br>Y = 0.000 m<br>Z = 0.000 m", "–", "No", "–"]
    assert len(rows) == (4 if mode == "simple" else 5)
    if mode == "advanced":
        assert rows[4] == [
            "P5",
            "Triangulated point",
            "X = 2.500 m<br>Y = 9.000 m<br>Z = 0.000 m",
            "DSL 21.400 m<br>DSR 23.900 m",
            "Yes",
            "–",
        ]


def test_the_camera_tab_shows_a_distance_point_no_solve_placed_without_a_position(live_server) -> None:
    server, base = live_server
    save_config(AppConfig(camera=_held_camera("advanced")), server.config_path)
    _, rows = _calibration_rows(_get(base, "/section/camera")[1])
    assert rows[4][2] == "–"


@pytest.mark.parametrize(
    ("units", "height", "shown"),
    [
        ("metric", 9.8, "Fixed at 9.800 m"),
        ("metric", 12.0, "Fixed at 12.000 m"),
        ("imperial", 9.8, "Fixed at 32 ft 1.83 in"),
        ("metric", None, None),
    ],
    ids=["metric", "whole metres", "imperial", "not entered"],
)
def test_the_camera_tab_shows_the_calibrations_camera_height_read_only(live_server, units, height, shown) -> None:
    server, base = live_server
    camera = _held_camera("advanced")
    camera.calibration_height = height
    cfg = AppConfig(camera=camera)
    cfg.ui.unit_system = units
    save_config(cfg, server.config_path)
    html_text = _get(base, "/section/camera")[1]
    assert _readout(_camera_section(html_text)).get("Camera height") == shown


def test_without_marks_the_camera_tab_has_no_calibration_group(live_server) -> None:
    _, base = live_server
    status, html_text = _get(base, "/section/camera")
    assert status == 200
    assert "camera-calibration-marks" not in html_text
    assert _readout(_camera_section(html_text))["Type"] == "None"


def test_form_post_osc_renders_saved_partial(live_server) -> None:
    _, base = live_server
    status, body = _post_form(base, "/section/osc", {"enabled": "true", "port": "8765"})
    assert status == 200


def test_form_post_osc_saves_multicast_group(live_server) -> None:
    # The [osc] multicast_group field round-trips through save.
    _, base = live_server
    status, body = _post_form(
        base,
        "/section/osc",
        {"enabled": "true", "port": "8765", "multicast_group": "239.10.10.10"},
    )
    assert status == 200
    assert "239.10.10.10" in body


def test_form_post_operator_messages_renders_saved_partial(live_server) -> None:
    # The [operator_messages] section saves + re-renders.
    _, base = live_server
    status, body = _post_form(
        base,
        "/section/operator_messages",
        {"enabled": "true", "position": "top", "max_visible": "3"},
    )
    assert status == 200
    assert "operator-messages-section" in body


def test_form_post_movement_renders_saved_partial(live_server) -> None:
    _, base = live_server
    status, body = _post_form(
        base,
        "/section/movement",
        {"min_speed": "0.2", "move_speed": "1.5", "max_speed": "4.0"},
    )
    assert status == 200
    assert "movement-section" in body


def test_form_post_movement_reads_the_former_invert_flag_as_the_control_frame(live_server) -> None:
    """A page served before the control frame posts the flag; it lands as a camera looking downstage."""
    server, base = live_server
    status, _body = _post_form(base, "/section/movement", {"invert_control_direction": "on"})
    assert status == 200
    cfg = load_config(server.config_path)
    assert (cfg.marker.control_frame, cfg.marker.control_heading) == ("heading", 180.0)


def test_form_post_gamepad_renders_saved_partial(live_server) -> None:
    _, base = live_server
    status, body = _post_form(base, "/section/gamepad", {"enabled": "true", "deadzone": "0.1"})
    assert status == 200
    assert "gamepad-section" in body


def test_form_post_gamepad_persists_new_button_fields(live_server) -> None:
    server, base = live_server
    status, _ = _post_form(
        base,
        "/section/gamepad",
        {
            "enabled": "true",
            "deadzone": "0.15",
            "btn_next_marker": "RB",
            "btn_prev_marker": "LB",
            "btn_settings": "START",
            "btn_menu_confirm": "A",
            "btn_menu_cancel": "B",
        },
    )
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.controller.btn_next_marker == "RB"
    assert saved.controller.btn_prev_marker == "LB"
    assert saved.controller.btn_settings == "START"
    assert saved.controller.btn_menu_confirm == "A"
    assert saved.controller.btn_menu_cancel == "B"


def test_gamepad_buttons_are_named_the_standard_way_until_a_family_is_chosen(live_server) -> None:
    _, base = live_server
    status, body = _get(base, "/section/gamepad")
    assert status == 200
    assert '<option value="standard" selected>Standard</option>' in body
    assert '<option value="BACK" selected>Back</option>' in body
    assert '<option value="LB" selected>Left Bumper</option>' in body
    assert "<td>A</td>" in body
    assert "btn-symbol" not in body


@pytest.mark.parametrize(
    ("style", "options", "cell"),
    [
        (
            "playstation",
            ['<option value="X" selected>Square</option>', '<option value="LB" selected>L1</option>'],
            '<td><span class="btn-symbol">',
        ),
        (
            "xbox",
            ['<option value="BACK" selected>View</option>', '<option value="LB" selected>LB</option>'],
            "<td>A</td>",
        ),
        (
            "nintendo",
            [
                '<option value="BACK" selected>Minus</option>',
                '<option value="START" >Plus</option>',
                '<option value="LB" selected>L</option>',
            ],
            "<td>A</td>",
        ),
    ],
)
def test_a_saved_button_name_style_names_the_buttons_and_keeps_the_bindings(
    live_server, style: str, options: list[str], cell: str
) -> None:
    server, base = live_server
    status, body = _post_form(
        base,
        "/section/gamepad",
        {"enabled": "true", "deadzone": "0.15", "button_name_style": style, "btn_reset": "X", "btn_settings": "BACK"},
    )
    assert status == 200
    saved = load_config(server.config_path).controller
    assert (saved.button_name_style, saved.btn_reset, saved.btn_settings) == (style, "X", "BACK")
    assert f'<option value="{style}" selected>' in body
    assert all(option in body for option in options)
    assert cell in body


def test_the_detection_table_shows_a_symbol_with_its_word_for_screen_readers(live_server) -> None:
    _, base = live_server
    _post_form(base, "/section/gamepad", {"enabled": "true", "deadzone": "0.15", "button_name_style": "playstation"})
    status, body = _get(base, "/section/gamepad")
    assert status == 200
    row = body[body.index("<tbody>") :]
    row = row[: row.index("</tr>")]
    assert '<svg class="btn-symbol-icon"' in row
    assert 'aria-hidden="true"' in row
    assert '<span class="visually-hidden">Cross</span>' in row
    # The select options for the same button stay words.
    assert '<option value="A" >Cross</option>' in body


@pytest.mark.parametrize("bad", ["ps5", "Xbox", "", "1"])
def test_form_post_gamepad_unknown_button_name_style_saves_standard(live_server, bad: str) -> None:
    server, base = live_server
    _post_form(base, "/section/gamepad", {"enabled": "true", "deadzone": "0.15", "button_name_style": bad})
    assert load_config(server.config_path).controller.button_name_style == "standard"


@pytest.mark.parametrize("bad", ["ps5", "Xbox", "1"])
def test_validate_gamepad_button_name_style_refuses_an_unknown_family(live_server, bad: str) -> None:
    _, base = live_server
    status, body = _get(base, f"/api/validate/gamepad/button_name_style?button_name_style={bad}")
    assert status == 200
    assert "field-error-msg" in body


def test_form_post_gamepad_invalid_button_falls_back_to_default(live_server) -> None:
    server, base = live_server
    status, _ = _post_form(
        base,
        "/section/gamepad",
        {
            "enabled": "true",
            "deadzone": "0.15",
            "btn_next_marker": "NOT_A_BUTTON",
        },
    )
    assert status == 200
    saved = load_config(server.config_path)
    # ControllerConfig.__post_init__ reverts unknown names to the default.
    assert saved.controller.btn_next_marker == "DPAD_RIGHT"


def test_form_post_keyboard_renders_saved_partial(live_server) -> None:
    _, base = live_server
    status, body = _post_form(base, "/section/keyboard", {"keyboard_enabled": "true"})
    assert status == 200
    assert "keyboard-section" in body


def test_form_post_keyboard_persists_new_fields(live_server) -> None:
    server, base = live_server
    status, _ = _post_form(
        base,
        "/section/keyboard",
        {
            "keyboard_enabled": "true",
            "key_next_marker": "n",
            "key_prev_marker": "p",
            "key_settings": "g",
        },
    )
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.controller.key_next_marker == "n"
    assert saved.controller.key_prev_marker == "p"
    assert saved.controller.key_settings == "g"


def test_form_post_keyboard_movement_collision_reverts_to_default(live_server) -> None:
    server, base = live_server
    # 'w' is part of the WASD layout – action bindings must refuse it.
    status, _ = _post_form(
        base,
        "/section/keyboard",
        {
            "keyboard_enabled": "true",
            "key_settings": "w",
        },
    )
    assert status == 200
    saved = load_config(server.config_path)
    assert saved.controller.key_settings == "m"


def test_form_post_keyboard_persists_movement_layout(live_server) -> None:
    server, base = live_server
    status, _ = _post_form(
        base,
        "/section/keyboard",
        {
            "keyboard_enabled": "true",
            "key_move_layout": "ijkl",
        },
    )
    assert status == 200
    saved = load_config(server.config_path)
    assert saved.controller.key_move_layout == "ijkl"


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_form_post_mouse_saves_the_wheel_settings_on_every_platform(live_server, monkeypatch, platform) -> None:
    # An unticked checkbox is absent from the POST and must save as off; no
    # platform may skip the wheel fields.
    monkeypatch.setattr(sys, "platform", platform)
    server, base = live_server
    status, _ = _post_form(base, "/section/mouse", {"mouse_enabled": "true", "mouse_wheel_z_step": "0.4"})
    assert status == 200
    saved = load_config(server.config_path)
    assert saved.controller.mouse_wheel_z_enabled is False
    assert saved.controller.mouse_wheel_z_step == pytest.approx(0.4)


_TRUE_FALSE_DROPDOWNS = [
    pytest.param("/section/marker", "z_display_from_stage", lambda c: c.marker.z_display_from_stage, id="z-readout"),
    pytest.param(
        "/section/mouse", "mouse_wheel_invert", lambda c: c.controller.mouse_wheel_invert, id="wheel-direction"
    ),
    pytest.param("/section/gamepad", "invert_y", lambda c: c.controller.invert_y, id="stick-y-axis"),
    pytest.param("/section/mouse3d", "invert_pan_x", lambda c: c.mouse3d.invert_pan_x, id="3d-mouse-direction"),
    pytest.param(
        "/section/operator_messages",
        "route_by_marker",
        lambda c: c.operator_messages.route_by_marker,
        id="message-routing",
    ),
]


def _selected_options(body: str, name: str) -> list[str]:
    select = body.split(f'name="{name}"', 1)[1].split("</select>", 1)[0]
    return re.findall(r'<option value="([^"]*)" selected>', select)


@pytest.mark.parametrize(("path", "field", "read"), _TRUE_FALSE_DROPDOWNS)
@pytest.mark.parametrize("value", [True, False])
def test_a_true_false_dropdown_saves_and_shows_the_chosen_option(live_server, path, field, read, value) -> None:
    # A dropdown always posts its value, so "false" has to save False.
    server, base = live_server
    status, body = _post_form(base, path, {field: str(value).lower()})
    assert status == 200
    assert read(load_config(server.config_path)) is value
    assert _selected_options(body, field) == [str(value).lower()]


@pytest.mark.parametrize(("path", "field", "read"), _TRUE_FALSE_DROPDOWNS)
@pytest.mark.parametrize("value", [True, False])
def test_a_post_without_the_dropdown_keeps_its_value(live_server, path, field, read, value) -> None:
    server, base = live_server
    _post_form(base, path, {field: str(value).lower()})
    status, _ = _post_form(base, path, {})
    assert status == 200
    assert read(load_config(server.config_path)) is value


def test_each_3d_mouse_axis_direction_is_named_after_its_axis(live_server) -> None:
    # Six selects share the visible label "Direction"; the axis tells them apart.
    _, base = live_server
    status, body = _get(base, "/section/mouse3d")
    assert status == 200
    for axis, label in MOUSE3D_AXIS_FORM_LABELS:
        ids = re.search(rf'<select id="m3d-invert-{axis}"[^>]*aria-labelledby="([^"]+)"', body).group(1).split()
        names = [html.unescape(re.search(rf'id="{i}">([^<]*)<', body).group(1)) for i in ids]
        assert names == [label, "Direction"]


def test_form_post_mouse_renders_saved_partial(live_server) -> None:
    _, base = live_server
    status, body = _post_form(base, "/section/mouse", {"mouse_enabled": "true"})
    assert status == 200
    assert "mouse-section" in body


# ---------------------------------------------------------------------------
# Restart flag
# ---------------------------------------------------------------------------


def test_api_create_zone_rejects_non_object_json(live_server) -> None:
    _, base = live_server
    status, body = _post_raw_json(base, "/api/zones", ["not", "a", "dict"])
    assert status == 400
    assert "error" in body


def test_api_update_zone_rejects_non_object_json(live_server) -> None:
    """A JSON list/scalar at PUT /api/zones/<i> must 400, not silently no-op."""
    _, base = live_server
    # Create a real zone first so the update target exists.
    status, body = _post_raw_json(base, "/api/zones", {"name": "Z0"})
    assert status == 200
    idx = body.get("index", 0)
    status, body = _post_raw_json(base, f"/api/zones/{idx}", "string, not an object", method="PUT")
    assert status == 400
    assert "error" in body


def test_api_create_zone_rejects_null_json(live_server) -> None:
    """A JSON ``null`` body at POST /api/zones must 400 with an error body.

    ``json.loads(\"null\")`` returns None without raising, so the route must
    reject it explicitly rather than treating it as a successful parse.
    """
    _, base = live_server
    status, body = _post_raw_json(base, "/api/zones", None)
    assert status == 400
    assert "error" in body


def test_api_update_zone_rejects_null_json(live_server) -> None:
    """A JSON ``null`` body at PUT /api/zones/<i> must 400 with an error body."""
    _, base = live_server
    status, body = _post_raw_json(base, "/api/zones", {"name": "Zn"})
    assert status == 200
    idx = body.get("index", 0)
    status, body = _post_raw_json(base, f"/api/zones/{idx}", None, method="PUT")
    assert status == 400
    assert "error" in body


def test_api_update_zone_ignores_non_list_vertices(live_server) -> None:
    _, base = live_server
    good_verts = [[0.0, 0.0], [4.0, 0.0], [4.0, 4.0], [0.0, 4.0]]
    status, body = _post_raw_json(base, "/api/zones", {"name": "Z", "vertices": good_verts})
    assert status == 200
    idx = body.get("index", 0)

    # Malformed vertices (null) – route should accept (200) but keep the polygon.
    status, _ = _post_raw_json(base, f"/api/zones/{idx}", {"vertices": None}, method="PUT")
    assert status == 200

    status, zones_body = _get_json(base, "/api/zones")
    vertices_after = zones_body["zones"][idx]["vertices"]
    assert vertices_after == good_verts


# ---------------------------------------------------------------------------
# Restart flag
# ---------------------------------------------------------------------------


def test_save_never_restarts(live_server, monkeypatch) -> None:
    _patch_ifaces(monkeypatch, {"eth1": "10.0.0.9"})
    server, base = live_server
    _advanced(server)
    status, _body = _post_form(
        base,
        "/section/interface_assignment?restart=1",
        {"psn_source_iface": "", "otp_output.source_iface": "", "web_bind_iface": "eth1"},
    )
    assert status == 200
    assert load_config(server.config_path).web_bind_iface == "eth1"
    assert server.check_restart_requested() is False


@pytest.mark.parametrize("state", ["queued", "running", "restarting"])
def test_api_restart_waits_for_a_running_update(live_server, state: str) -> None:
    server, base = live_server
    server.set_update_status(state=state)
    status, body = _post_json(base, "/api/restart", {})
    assert status == 409
    assert body == {"error": "An update is running.", "action": "Restart once it has finished."}
    assert server.check_restart_requested() is False


def test_api_restart_goes_ahead_once_the_update_failed(live_server) -> None:
    server, base = live_server
    server.set_update_status(state="failed")
    status, body = _post_json(base, "/api/restart", {})
    assert (status, body) == (200, {"success": True, "instance": server.instance_id})
    assert server.check_restart_requested() is True


def test_post_interface_assignment_without_restart_flag_queues_nothing(live_server, monkeypatch) -> None:
    """A plain Save of the protocol rows is live-applied; queueing a restart
    for those would interrupt a running show for no reason."""
    _patch_ifaces(monkeypatch, {"eth1": "10.0.0.9"})
    server, base = live_server
    status, _body = _post_form(
        base,
        "/section/interface_assignment",
        {"psn_source_iface": "", "otp_output.source_iface": "eth1", "web_bind_iface": ""},
    )
    assert status == 200
    assert server.check_restart_requested() is False


# ---------------------------------------------------------------------------
# Peer authentication (HMAC-signed requests)
# ---------------------------------------------------------------------------


@pytest.fixture()
def pin_protected_server(tmp_path, monkeypatch):
    """Variant of ``live_server`` that starts with a configured web PIN."""
    yield from _serve_with_pin(tmp_path, monkeypatch)


@pytest.fixture()
def frozen_throttle_pin_server(tmp_path, monkeypatch):
    """``pin_protected_server`` whose login throttle never sees time pass, so a lockout cannot expire mid-test."""
    import openfollow.web.routes as routes_module
    from openfollow.web.login_throttle import LoginThrottle

    monkeypatch.setattr(routes_module, "LoginThrottle", lambda **kw: LoginThrottle(**kw, clock=lambda: 1000.0))
    yield from _serve_with_pin(tmp_path, monkeypatch)


def _serve_with_pin(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    config_path = tmp_path / "config.toml"

    # Write a config with a PIN before the server starts; ``_check_auth``
    # reads the pin from disk on every request via ``load_config``.
    initial = AppConfig()
    initial.web_pin = "sekret"
    save_config(initial, str(config_path))

    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="TestSystem",
        )
    ) as (server, base):
        yield server, base, "sekret"


def _signed_post(base: str, path: str, body_bytes: bytes, pin: str) -> int:
    timestamp, signature = peer_auth.sign(pin, "POST", path, body_bytes)
    req = urllib.request.Request(
        f"{base}{path}",
        data=body_bytes,
        headers={
            "Content-Type": "application/json",
            peer_auth.TIMESTAMP_HEADER: str(timestamp),
            peer_auth.SIGNATURE_HEADER: signature,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def _post_json_status(base: str, path: str, data: dict) -> int:
    """POST JSON and return only the HTTP status code.

    Unlike ``_post_json``, this tolerates non-JSON error bodies (e.g.,
    bottle's default HTML 401 page).
    """
    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_api_requires_auth_when_pin_configured(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    # No cookie, no signature → 401.
    assert _post_json_status(base, "/api/config/camera", {"pos_x": 1.0}) == 401


def test_api_accepts_valid_hmac_signature(pin_protected_server) -> None:
    server, base, pin = pin_protected_server
    body = json.dumps({"pos_x": 2.5}).encode("utf-8")
    status = _signed_post(base, "/api/config/camera", body, pin)

    assert status == 200
    saved = load_config(server.config_path)
    assert saved.camera.pos_x == pytest.approx(2.5)


def test_api_rejects_replayed_signed_request(pin_protected_server) -> None:
    """A valid signed request is single-use within the window: re-sending the
    exact same (timestamp, signature) is rejected as a replay."""
    _, base, pin = pin_protected_server
    path = "/api/config/camera"
    body = json.dumps({"pos_x": 3.5}).encode("utf-8")
    timestamp, signature = peer_auth.sign(pin, "POST", path, body)
    headers = {
        "Content-Type": "application/json",
        peer_auth.TIMESTAMP_HEADER: str(timestamp),
        peer_auth.SIGNATURE_HEADER: signature,
    }

    def _send() -> int:
        req = urllib.request.Request(f"{base}{path}", data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    assert _send() == 200  # first use accepted
    assert _send() == 401  # identical signature replayed → rejected


def test_api_rejects_invalid_hmac_signature(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    body = json.dumps({"pos_x": 2.5}).encode("utf-8")
    # Sign with the wrong PIN.
    status = _signed_post(base, "/api/config/camera", body, "wrong-pin")

    assert status == 401


def test_api_rejects_tampered_body(pin_protected_server) -> None:
    server, base, pin = pin_protected_server
    original = json.dumps({"pos_x": 2.5}).encode("utf-8")
    timestamp, signature = peer_auth.sign(pin, "POST", "/api/config/camera", original)
    # Sign the original body but send a different one.
    tampered = json.dumps({"pos_x": 999.0}).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/api/config/camera",
        data=tampered,
        headers={
            "Content-Type": "application/json",
            peer_auth.TIMESTAMP_HEADER: str(timestamp),
            peer_auth.SIGNATURE_HEADER: signature,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code

    assert status == 401
    saved = load_config(server.config_path)
    assert saved.camera.pos_x != pytest.approx(999.0)


def test_api_does_not_accept_legacy_x_auth_pin_header(pin_protected_server) -> None:
    """The X-Auth-Pin header must no longer authenticate."""
    _, base, pin = pin_protected_server
    body = json.dumps({"pos_x": 3.5}).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/api/config/camera",
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Auth-Pin": pin,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code

    assert status == 401


def test_login_endpoint_remains_accessible_without_auth(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    status, body = _get(base, "/login")
    assert status == 200
    assert "pin" in body.lower()


@pytest.mark.parametrize("pin", [None, "definitely-wrong"], ids=["page", "wrong-pin"])
def test_the_login_page_shows_no_station_state(pin_protected_server, pin: str | None) -> None:
    _, base, _ = pin_protected_server
    status, body = _get(base, "/login") if pin is None else _post_form(base, "/login", {"pin": pin})
    assert status == 200
    assert 'id="diagnostics-section"' not in body
    assert "/section/diagnostics" not in body
    assert 'class="stat-panel' not in body


def test_privilege_modal_poll_unauth_returns_empty_no_redirect(pin_protected_server) -> None:
    server, base, _ = pin_protected_server
    # Park a privilege request so an authenticated poll would have
    # something to render – proves the unauth path returns empty by
    # CHOICE, not by absence of state.
    server._command_queue.request_privilege_password(
        reason="should not leak to unauth client",
        capability_name="network.nm.con_mod",
    )
    status, body = _get(base, "/system/privilege/password/modal")
    assert status == 200
    assert "privilege-password-input" not in body
    assert "should not leak to unauth client" not in body


def test_about_page_renders_all_tabs(live_server) -> None:
    """/about is a single tabbed page carrying every legal document inline."""
    _, base = live_server
    status, body = _get(base, "/about")
    assert status == 200
    # Tab bar (main-UI style) with the four tabs.
    assert 'class="tab-bar"' in body
    assert 'data-tab="about-license"' in body
    assert 'data-tab="about-third-party"' in body
    assert 'data-tab="about-written-offer"' in body
    # About tab: §5(d) notice + source link + license-texts pointer.
    assert "OpenFollow v" in body
    # The short git commit follows the release number in both the footer and the
    # About version row when running from a checkout (None on a no-.git install).
    from openfollow import __commit__, __version__

    if __commit__:
        assert f"OpenFollow v{__version__} ({__commit__})" in body  # footer
        assert f"v{__version__} ({__commit__})" in body  # About version row
    assert "AGPL-3.0-or-later" in body
    assert "WITHOUT ANY WARRANTY" in body
    assert "all rights reserved" in body
    assert "https://github.com/openfollowapp/openfollow" in body
    assert "/usr/share/common-licenses/" in body
    # License tab: verbatim AGPL + plain-text link.
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in body
    assert 'href="/about/license.txt"' in body
    # Notices tab: SBOM note + the rendered notices document.
    assert "A Software Bill of Materials (SPDX) is included" in body
    assert "Third-Party Notices" in body
    assert "<table" in body
    # Offer tab.
    assert "Written Offer for Source Code" in body
    assert "three (3) years" in body


def test_about_page_carries_the_support_card(live_server) -> None:
    """The full card, linking the website's stable address and never a payment page:
    a station keeps this release's text and address for as long as it runs it."""
    _, base = live_server
    status, body = _get(base, "/about")
    assert status == 200
    card = body[body.index('<aside class="support-card"') :]
    card = card[: card.index("</aside>")]
    assert 'href="https://openfollow.app/support-openfollow"' in card
    assert ">openfollow.app/support-openfollow</a>" in card
    assert _SUPPORT_REQUEST in card
    assert 'class="qr"' in card
    assert "buymeacoffee" not in card
    assert "own money" not in card
    # Offline contract: nothing in it loads from anywhere.
    assert "src=" not in card


@pytest.mark.parametrize("card", ["support-card", "welcome-card"])
def test_the_qr_steps_aside_on_a_phone(live_server, card: str) -> None:
    """On a phone the code would be scanned by the screen showing it; the link stays."""
    _, base = live_server
    _, body = _get(base, "/about")
    rule = re.search(rf"@media \(max-width: (\d+)px\) \{{ \.{card} \.qr \{{ display: none; \}} \}}", body)
    assert rule and int(rule.group(1)) <= 640
    assert ".support-card-url { display: none" not in body


def test_about_page_exposes_no_config_state(live_server) -> None:
    _, base = live_server
    status, body = _get(base, "/about")
    assert status == 200
    # The pill *element* (which would render config.psn_system_name) must
    # not appear. Match the element's class attribute, not the bare class
    # name – the latter also occurs in base.tpl's CSS, which is always
    # present regardless of whether ``config`` was passed.
    assert 'class="station-name-pill hero-station-pill"' not in body


def test_about_license_txt_serves_plain_text(live_server) -> None:
    """/about/license.txt serves the bundled AGPLv3 text as plain text."""
    _, base = live_server
    with urllib.request.urlopen(f"{base}/about/license.txt", timeout=5) as r:
        status = r.status
        content_type = r.headers.get("Content-Type", "")
        body = r.read().decode()
    assert status == 200
    assert content_type.startswith("text/plain")
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in body


def test_about_license_txt_redirects_to_gnu_when_unbundled(live_server, monkeypatch) -> None:
    """No bundled LICENSE -> /about/license.txt redirects to the FSF copy."""
    import openfollow.web.routes as routes_module

    _, base = live_server
    monkeypatch.setattr(routes_module, "_license_file_path", lambda: None)
    opener = _no_redirect_opener()
    try:
        with opener.open(f"{base}/about/license.txt", timeout=5) as resp:
            status = resp.status
            location = resp.headers.get("Location", "")
    except urllib.error.HTTPError as e:
        status = e.code
        location = e.headers.get("Location", "")
    assert status in (301, 302, 303, 307, 308)
    assert "gnu.org" in location


def test_about_license_tab_fallback_when_unbundled(live_server, monkeypatch) -> None:
    """No bundled LICENSE -> the License tab shows the gnu.org link."""
    import openfollow.web.routes as routes_module

    _, base = live_server
    monkeypatch.setattr(routes_module, "_read_license_text", lambda: None)
    status, body = _get(base, "/about")
    assert status == 200
    assert "gnu.org/licenses/agpl-3.0" in body


def test_about_page_accessible_without_auth(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    status, body = _get(base, "/about")
    assert status == 200
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in body  # license tab content inline
    status, _ = _get(base, "/about/license.txt")
    assert status == 200


def test_license_footer_present_on_index(live_server) -> None:
    """Every page rebases base.tpl, so the clean license/version footer
    (with its link to /about) renders on the index page."""
    _, base = live_server
    status, body = _get(base, "/")
    assert status == 200
    assert 'class="license-footer"' in body
    assert "OpenFollow v" in body
    assert 'href="/about"' in body


_WHATS_NEW_LINK = (
    '<button type="button" class="whats-new-link" onclick="openfollowShowWhatsNew()">(What\'s new)</button>'
)


@pytest.mark.parametrize("path", ["/", "/wizard"])
def test_the_footer_reopens_whats_new_on_a_signed_in_page_at_any_time(live_server, path: str) -> None:
    """No update pending, yet the link is there and the opener it calls is on the page."""
    server, base = live_server
    assert server.whats_new_pending() is False
    status, body = _get(base, path)
    assert status == 200
    footer = body[body.index('<footer class="license-footer"') :]
    assert _WHATS_NEW_LINK in footer[: footer.index("</footer>")]
    assert "async function openfollowShowWhatsNew()" in body


def test_the_whats_new_link_is_not_on_a_page_before_sign_in(pin_protected_server) -> None:
    """Its notes come from a signed-in route, so the login and About pages leave it out."""
    _, base, _ = pin_protected_server
    for path in ("/login", "/about"):
        status, body = _get(base, path)
        assert status == 200
        assert "whats-new-link" not in body.split("</style>")[-1]


def test_hero_logo_links_to_overview(live_server) -> None:
    """base.tpl wraps the hero logo in a link back to the overview ("/"),
    so the logo is a clickable way home on every page."""
    _, base = live_server
    status, body = _get(base, "/")
    assert status == 200
    assert 'class="hero-logo-link" href="/"' in body
    assert '<img class="hero-logo"' in body


def test_hero_panel_sits_on_the_page_background(live_server) -> None:
    """The page header draws no box: no background, border or pattern, the logo sits on the page."""
    _, base = live_server
    _, body = _get(base, "/")
    assert '<header class="hero-panel">' in body
    rule = re.search(r"\.hero-panel \{([^}]*)\}", body)
    assert rule and "padding:" in rule.group(1)
    assert "background" not in rule.group(1)
    assert "border" not in rule.group(1)
    assert not re.search(r"\.hero-panel::?(before|after)", body)
    assert "radial-gradient(circle" not in body


def test_page_background_is_the_plain_fade(live_server) -> None:
    """The page background is one top-to-bottom fade with no coloured glow over it."""
    _, base = live_server
    _, body = _get(base, "/")
    rule = re.search(r"\n body \{([^}]*)\}", body)
    assert rule
    images = re.search(r"background-image:([^;]*);", rule.group(1))
    assert images and images.group(1).strip().startswith("linear-gradient(180deg")
    assert "radial-gradient" not in body


def test_license_footer_has_no_rule_above_it(live_server) -> None:
    _, base = live_server
    _, body = _get(base, "/")
    rule = re.search(r"\.license-footer \{([^}]*)\}", body)
    assert rule and "border" not in rule.group(1)


def _hero(body: str) -> str:
    start = body.index('<header class="hero-panel">')
    return body[start : body.index("</header>", start)]


def test_logout_sits_in_the_header_right_of_the_station_name(pin_protected_server) -> None:
    _, base, pin = pin_protected_server
    req = urllib.request.Request(f"{base}/", headers={"Cookie": _login_cookie(base, pin)})
    with urllib.request.urlopen(req, timeout=5) as r:
        body = r.read().decode()
    hero = _hero(body)
    assert hero.index("hero-station-pill") < hero.index('<form method="POST" action="/logout">')
    assert '<button type="submit" class="secondary small">Logout</button>' in hero
    assert body.count('action="/logout"') == 1


def test_no_logout_in_the_header_without_a_pin(live_server) -> None:
    _, base = live_server
    _, body = _get(base, "/")
    assert "hero-station-pill" in _hero(body)
    assert 'action="/logout"' not in body


def test_login_page_header_has_no_logout(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    _, body = _get(base, "/login")
    assert 'action="/logout"' not in _hero(body)


def test_about_page_has_back_to_overview_link(live_server) -> None:
    """/about offers an explicit way back to the overview – both the textual
    back link and the clickable hero logo from base.tpl."""
    _, base = live_server
    status, body = _get(base, "/about")
    assert status == 200
    assert 'class="about-back-link" href="/"' in body
    assert "Back to overview" in body
    assert 'class="hero-logo-link" href="/"' in body


def test_about_doc_tabs_fallback_when_unbundled(live_server, monkeypatch) -> None:
    """No bundled notices/offer -> those tabs degrade to a link, page still 200."""
    import openfollow.web.routes as routes_module

    _, base = live_server
    monkeypatch.setattr(routes_module, "_third_party_notices_html", lambda: None)
    monkeypatch.setattr(routes_module, "_written_offer_html", lambda: None)
    status, body = _get(base, "/about")
    assert status == 200
    assert "isn't bundled" in body
    assert "openfollow.app" in body


def test_api_rejects_signed_request_over_body_size_cap(pin_protected_server, monkeypatch) -> None:
    _, base, pin = pin_protected_server
    monkeypatch.setattr(peer_auth, "MAX_SIGNED_BODY_SIZE", 100)

    body = b"x" * 500  # > cap, with a valid Content-Length header
    timestamp, signature = peer_auth.sign(pin, "POST", "/api/config/camera", body)
    req = urllib.request.Request(
        f"{base}/api/config/camera",
        data=body,
        headers={
            "Content-Type": "application/json",
            peer_auth.TIMESTAMP_HEADER: str(timestamp),
            peer_auth.SIGNATURE_HEADER: signature,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code

    assert status == 413


def test_successful_login_sets_samesite_strict_cookie(pin_protected_server) -> None:
    """Auth cookie must carry SameSite=Strict to prevent CSRF attacks.
    Without it, a malicious page could trigger config changes."""
    _, base, pin = pin_protected_server
    req = urllib.request.Request(
        f"{base}/login",
        data=urllib.parse.urlencode({"pin": pin}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    # urllib follows redirects by default; we need the raw 303 response
    # so we can inspect the Set-Cookie header.

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_a, **_kw):
            return None

    opener = urllib.request.build_opener(_NoRedirect)

    try:
        resp = opener.open(req, timeout=5)
        headers = resp.headers
    except urllib.error.HTTPError as e:
        headers = e.headers

    cookie_headers = headers.get_all("Set-Cookie") or []
    auth_cookies = [c for c in cookie_headers if c.startswith("_openfollow_auth=")]
    assert auth_cookies, f"No auth cookie in response headers: {cookie_headers}"

    attrs = auth_cookies[0].lower()
    assert "samesite=strict" in attrs, f"Auth cookie missing SameSite=Strict: {auth_cookies[0]}"
    assert "httponly" in attrs, f"Auth cookie missing HttpOnly: {auth_cookies[0]}"


# ---------------------------------------------------------------------------
# Threaded WSGI + parallel peer fan-out
# ---------------------------------------------------------------------------


def test_threaded_server_handles_concurrent_requests(live_server, monkeypatch) -> None:
    import concurrent.futures
    import time as _time

    from openfollow.web import routes as routes_mod

    _, base = live_server

    original_asdict = routes_mod.asdict

    def _slow_asdict(obj):
        _time.sleep(1.0)
        return original_asdict(obj)

    monkeypatch.setattr(routes_mod, "asdict", _slow_asdict)

    def _hit(path: str) -> tuple[float, int]:
        t0 = _time.monotonic()
        status, _ = _get(base, path)
        return _time.monotonic() - t0, status

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(_hit, "/api/config")
        # Give the slow request a head-start so it's definitely mid-sleep
        # before the fast request arrives. With 0.05 s the slow request
        # has ~0.95 s of sleep remaining when the fast one is issued.
        _time.sleep(0.05)
        fast = pool.submit(_hit, "/api/info")

        fast_elapsed, fast_status = fast.result(timeout=3.0)
        slow_elapsed, slow_status = slow.result(timeout=3.0)

    assert slow_status == 200 and fast_status == 200
    # Under the single-threaded server, fast would be queued behind slow
    # (>= 0.95 s). With the threaded server it should complete well
    # within 0.5 s. Margin generous enough to stay robust on busy CI.
    assert fast_elapsed < 0.5, (
        f"/api/info took {fast_elapsed:.3f}s while /api/config was in flight – "
        "WSGI server is not processing requests concurrently."
    )


def test_threading_wsgi_server_rejects_when_handler_cap_exhausted(live_server, monkeypatch) -> None:
    import threading as _threading
    import time as _time

    from openfollow.web import server as server_module

    _, base = live_server

    cap = server_module._REQUEST_MAX_CONCURRENT
    sem = _threading.BoundedSemaphore(cap)
    monkeypatch.setattr(server_module, "_request_semaphore", sem)

    # Exhaust every slot on the fresh semaphore.
    held = 0
    try:
        for _ in range(cap):
            assert sem.acquire(blocking=False), "fresh semaphore must start fully free"
            held += 1

        t0 = _time.monotonic()
        status, body = _get(base, "/api/info")
        elapsed = _time.monotonic() - t0

        assert status == 503, f"expected 503 when handler cap exhausted, got {status}: {body!r}"
        # Rejection must be fast – the whole point is that threads don't
        # accumulate. A proper reject sends immediately and closes.
        assert elapsed < 2.0, f"rejection took {elapsed:.2f}s – rejected requests must terminate quickly"
    finally:
        for _ in range(held):
            sem.release()

    # Sanity: after releasing all slots, the server handles requests normally.
    status, _ = _get(base, "/api/info")
    assert status == 200


def test_broadcast_to_peers_runs_sends_in_parallel(monkeypatch) -> None:
    import time as _time

    from openfollow.web.discovery import PeerInfo
    from openfollow.web.routes import _broadcast_to_peers

    peers = [
        PeerInfo(name=f"P{i}", ip=f"10.0.0.{10 + i}", web_port=80, version="0.1.0", last_seen=_time.monotonic())
        for i in range(10)
    ]

    def _send(_peer: PeerInfo) -> bool:
        _time.sleep(0.3)
        return True

    t0 = _time.monotonic()
    results = _broadcast_to_peers(peers, _send, overall_timeout=5.0)
    elapsed = _time.monotonic() - t0

    assert len(results) == len(peers)
    assert all(r["success"] for r in results)
    # A conservative upper bound: 10 sends sequentially would take 3.0s;
    # parallel should finish in ~0.3s + thread overhead. 1.5s leaves lots
    # of slack for busy CI without weakening the assertion.
    assert elapsed < 1.5, f"fan-out took {elapsed:.2f}s – likely serial"


def test_broadcast_to_peers_honours_overall_timeout(monkeypatch) -> None:
    """Slow peers beyond the overall timeout are reported as failed rather
    than holding the request thread open indefinitely.
    """
    import time as _time

    from openfollow.web.discovery import PeerInfo
    from openfollow.web.routes import _broadcast_to_peers

    fast = PeerInfo("Fast", "10.0.0.10", 80, "0.1.0", _time.monotonic())
    slow = PeerInfo("Slow", "10.0.0.11", 80, "0.1.0", _time.monotonic())

    def _send(peer: PeerInfo) -> bool:
        if peer.name == "Slow":
            _time.sleep(2.0)
        return True

    t0 = _time.monotonic()
    results = _broadcast_to_peers([fast, slow], _send, overall_timeout=0.3)
    elapsed = _time.monotonic() - t0

    assert elapsed < 1.5, "broadcast must return without waiting out the slow peer"
    by_name = {r["name"]: r for r in results}
    assert by_name["Fast"]["success"] is True
    assert by_name["Slow"]["success"] is False


def test_broadcast_to_peers_reports_exception_as_failure() -> None:
    import time as _time

    from openfollow.web.discovery import PeerInfo
    from openfollow.web.routes import _broadcast_to_peers

    good = PeerInfo("Good", "10.0.0.10", 80, "0.1.0", _time.monotonic())
    bad = PeerInfo("Bad", "10.0.0.11", 80, "0.1.0", _time.monotonic())

    def _send(peer: PeerInfo) -> bool:
        if peer.name == "Bad":
            raise RuntimeError("simulated peer error")
        return True

    results = _broadcast_to_peers([good, bad], _send, overall_timeout=2.0)

    by_name = {r["name"]: r for r in results}
    assert by_name["Good"]["success"] is True
    assert by_name["Bad"]["success"] is False


def test_broadcast_to_peers_returns_empty_for_empty_peer_list() -> None:
    from openfollow.web.routes import _broadcast_to_peers

    called = {"n": 0}

    def _send(_peer):
        called["n"] += 1
        return True

    assert _broadcast_to_peers([], _send, overall_timeout=1.0) == []
    assert called["n"] == 0


def test_broadcast_to_peers_caps_max_workers() -> None:
    import threading as _threading
    import time as _time

    from openfollow.web.discovery import PeerInfo
    from openfollow.web.routes import _BROADCAST_MAX_WORKERS, _broadcast_to_peers

    peer_count = _BROADCAST_MAX_WORKERS + 8
    peers = [
        PeerInfo(name=f"P{i}", ip=f"10.0.0.{10 + i}", web_port=80, version="0.1.0", last_seen=_time.monotonic())
        for i in range(peer_count)
    ]

    live = 0
    peak = 0
    counter_lock = _threading.Lock()

    def _send(_peer: PeerInfo) -> bool:
        nonlocal live, peak
        with counter_lock:
            live += 1
            peak = max(peak, live)
        _time.sleep(0.2)
        with counter_lock:
            live -= 1
        return True

    results = _broadcast_to_peers(peers, _send, overall_timeout=10.0)

    assert len(results) == peer_count
    assert all(r["success"] for r in results)
    assert peak <= _BROADCAST_MAX_WORKERS, (
        f"peak concurrency {peak} exceeded cap {_BROADCAST_MAX_WORKERS} – worker pool is not bounded"
    )


def test_broadcast_to_peers_caps_max_peers() -> None:
    import threading as _threading
    import time as _time

    from openfollow.web.discovery import PeerInfo
    from openfollow.web.routes import _BROADCAST_MAX_PEERS, _broadcast_to_peers

    overflow = 5
    peer_count = _BROADCAST_MAX_PEERS + overflow
    peers = [
        PeerInfo(
            name=f"P{i}",
            ip=f"10.0.{(i // 256) % 256}.{i % 256}",
            web_port=80,
            version="0.1.0",
            last_seen=_time.monotonic(),
        )
        for i in range(peer_count)
    ]

    calls: list[str] = []
    calls_lock = _threading.Lock()

    def _send(peer: PeerInfo) -> bool:
        with calls_lock:
            calls.append(peer.ip)
        return True

    results = _broadcast_to_peers(peers, _send, overall_timeout=5.0)

    assert len(results) == peer_count, "result list must match input peer list length"
    # Order must match input list so UI rendering is stable.
    assert [r["ip"] for r in results] == [p.ip for p in peers]

    successes = [r for r in results if r["success"]]
    failures = [r for r in results if not r["success"]]
    assert len(successes) == _BROADCAST_MAX_PEERS, (
        f"expected exactly {_BROADCAST_MAX_PEERS} successes (the cap), got {len(successes)}"
    )
    assert len(failures) == overflow, (
        f"expected {overflow} peers beyond the cap to be reported failed, got {len(failures)}"
    )
    # Skipped peers must be the trailing slice – confirms deterministic truncation.
    skipped_ips = {r["ip"] for r in failures}
    assert skipped_ips == {p.ip for p in peers[_BROADCAST_MAX_PEERS:]}

    # Crucially: _send must never be called for skipped peers.
    assert len(calls) == _BROADCAST_MAX_PEERS
    assert set(calls).isdisjoint(skipped_ips)


def test_broadcast_to_peers_total_thread_count_bounded_under_rapid_broadcasts() -> None:
    import threading as _threading
    import time as _time

    from openfollow.web.discovery import PeerInfo
    from openfollow.web.routes import _BROADCAST_MAX_WORKERS, _broadcast_to_peers

    # Hold each send long enough that many broadcasts overlap.
    send_release = _threading.Event()

    def _send(_peer: PeerInfo) -> bool:
        send_release.wait(timeout=5.0)
        return True

    peers_per_broadcast = 32  # well above _BROADCAST_MAX_WORKERS
    broadcasts = 6  # 6 × 32 = 192 peers scheduled while blocked

    def _do_broadcast(idx: int) -> None:
        peers = [
            PeerInfo(
                name=f"P{i}",
                ip=f"10.{idx}.{i // 256}.{i % 256}",
                web_port=80,
                version="0.1.0",
                last_seen=_time.monotonic(),
            )
            for i in range(peers_per_broadcast)
        ]
        _broadcast_to_peers(peers, _send, overall_timeout=10.0)

    callers: list[_threading.Thread] = []
    try:
        for broadcast_idx in range(broadcasts):
            t = _threading.Thread(
                target=_do_broadcast,
                args=(broadcast_idx,),
                daemon=True,
                name=f"broadcast-caller-{broadcast_idx}",
            )
            t.start()
            callers.append(t)

        # Give broadcasts time to spawn as many workers as they can before
        # we measure. Without the fix, each broadcast would spawn 32
        # threads up front (192 total) that then block on the semaphore.
        # With the fix, spawning is gated on slot acquisition, so at most
        # _BROADCAST_MAX_WORKERS worker threads are live.
        _time.sleep(0.3)

        live_workers = [t for t in _threading.enumerate() if t.name.startswith("peer-broadcast-")]
        assert len(live_workers) <= _BROADCAST_MAX_WORKERS, (
            f"live broadcast threads {len(live_workers)} exceed cap "
            f"{_BROADCAST_MAX_WORKERS} – rapid broadcasts are accumulating "
            "blocked threads (acquire-before-spawn regression)"
        )
    finally:
        send_release.set()
        for t in callers:
            t.join(timeout=10.0)


def test_broadcast_to_peers_releases_slot_when_thread_spawn_fails(monkeypatch) -> None:
    import threading as _threading
    import time as _time

    from openfollow.web import routes as _routes
    from openfollow.web.discovery import PeerInfo

    # Snapshot the current available slot count via non-blocking acquires,
    # then release them back.
    def _available_slots() -> int:
        taken = 0
        while _routes._broadcast_semaphore.acquire(blocking=False):
            taken += 1
        for _ in range(taken):
            _routes._broadcast_semaphore.release()
        return taken

    # Other tests in this file may have left slow background workers
    # still holding a slot (e.g. overall-timeout tests return before
    # their slow peer completes). Snapshot the current available count
    # and assert the delta rather than an absolute value.
    before = _available_slots()

    # Force Thread.start() to raise on every spawn attempt. The peer send
    # should never be invoked, and every acquired slot must be released.
    real_thread = _threading.Thread

    def _boom_thread(*args, **kwargs):
        t = real_thread(*args, **kwargs)

        def _failing_start() -> None:
            raise RuntimeError("simulated: can't start new thread")

        t.start = _failing_start  # type: ignore[method-assign]
        return t

    monkeypatch.setattr(_threading, "Thread", _boom_thread)
    monkeypatch.setattr(_routes.threading, "Thread", _boom_thread)

    send_calls = {"n": 0}

    def _send(_peer: PeerInfo) -> bool:
        send_calls["n"] += 1
        return True

    peers = [
        PeerInfo(name=f"P{i}", ip=f"10.0.0.{10 + i}", web_port=80, version="0.1.0", last_seen=_time.monotonic())
        for i in range(5)
    ]

    results = _routes._broadcast_to_peers(peers, _send, overall_timeout=2.0)

    assert len(results) == len(peers)
    assert all(r["success"] is False for r in results), "all peers must be reported failed when spawn fails"
    assert send_calls["n"] == 0, "send must not be invoked when spawn fails"

    after = _available_slots()
    assert after == before, f"semaphore slot leaked: {before - after} slots permanently consumed after spawn failures"


def test_broadcast_to_peers_workers_are_daemon_threads() -> None:
    import threading as _threading
    import time as _time

    from openfollow.web.discovery import PeerInfo
    from openfollow.web.routes import _broadcast_to_peers

    captured: list[_threading.Thread] = []
    captured_lock = _threading.Lock()

    def _send(_peer: PeerInfo) -> bool:
        with captured_lock:
            captured.append(_threading.current_thread())
        return True

    peers = [
        PeerInfo(name=f"P{i}", ip=f"10.0.0.{10 + i}", web_port=80, version="0.1.0", last_seen=_time.monotonic())
        for i in range(3)
    ]

    results = _broadcast_to_peers(peers, _send, overall_timeout=5.0)

    assert all(r["success"] for r in results)
    assert len(captured) == len(peers)
    for t in captured:
        assert t.daemon, (
            f"broadcast worker {t.name!r} is not a daemon thread – in-flight sends would delay interpreter shutdown"
        )


# ---------------------------------------------------------------------------
# Detection install / uninstall endpoints
# ---------------------------------------------------------------------------


def _stub_package_command(monkeypatch, fake_fn):
    """Replace ``routes._run_package_command`` with ``fake_fn``.

    The helper is the only way the install/uninstall routes touch
    ``subprocess`` – stubbing it keeps tests from monkeypatching
    ``subprocess.Popen`` globally, which used to catch unrelated calls
    (e.g. the discovery thread shelling out to ``git``).

    ``fake_fn(argv, *, timeout)`` must return ``(returncode, tail_text)``
    or raise ``subprocess.TimeoutExpired`` / ``OSError`` to exercise the
    failure branches.
    """
    from openfollow.web import routes as routes_mod

    monkeypatch.setattr(routes_mod, "_run_package_command", fake_fn)


def _wait_for_install_terminal(server, *, timeout: float = 3.0) -> dict:
    """Block up to ``timeout`` seconds until the detection install
    worker publishes a terminal state, then return that snapshot.

    The install/uninstall routes run pip on a background daemon
    thread. Tests that exercise
    a stubbed ``_run_package_command`` need to wait for the worker
    to publish its result before asserting on the section render –
    polling the in-memory state is faster and more reliable than
    polling the HTTP endpoint.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = server.get_detection_install_status()
        if snapshot.get("state") in {"success", "error"}:
            return snapshot
        time.sleep(0.02)
    return server.get_detection_install_status()


def test_detection_section_has_no_dependency_view(live_server) -> None:
    """The Dependencies install/uninstall view was removed – deps come from
    install-detection.sh. Neither the buttons nor their routes appear."""
    _, base = live_server
    status, body = _get(base, "/section/detection")
    assert status == 200
    assert "/section/detection/install" not in body
    assert "/section/detection/uninstall" not in body
    assert ">Dependencies</h3>" not in body
    assert 'name="storage_path"' not in body


def test_detection_section_running_state_emits_polling_div(live_server) -> None:
    server, base = live_server
    server.try_claim_detection_install(
        action="export",
        extra="yolo11n.onnx",
        message="Exporting `yolo11n.onnx`...",
    )
    try:
        status, body = _get(base, "/section/detection")
    finally:
        server.set_detection_install_status(state="idle")

    assert status == 200
    assert 'hx-trigger="every 1s [!document.hidden], poll-shown from:body"' in body
    assert "Exporting `yolo11n.onnx`" in body


def test_detection_section_polling_dismisses_terminal_state(live_server) -> None:
    """The polling endpoint clears the status slot after rendering a terminal
    banner so subsequent re-renders don't keep showing it forever."""
    server, base = live_server
    server.try_claim_detection_install(action="export", extra="yolo11n.onnx")
    server.set_detection_install_status(
        state="success",
        message="Exported `yolo11n.onnx`.",
        tail="ok",
    )
    status, body = _get(base, "/section/detection")
    assert status == 200
    assert "Exported `yolo11n.onnx`" in body
    # State is auto-cleared after a polling render of a terminal state.
    assert server.get_detection_install_status()["state"] == "idle"


def test_detection_section_renders_pin_marker_id_dropdown(live_server) -> None:
    """The Pin To Marker dropdown lists each controlled marker plus the
    ``Currently selected (controller)`` sentinel option."""
    from openfollow.configuration import load_config, save_config

    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.controlled_marker_ids = [1, 3, 7]
    save_config(cfg, server.config_path)

    status, body = _get(base, "/section/detection")
    assert status == 200
    assert 'name="pin_marker_id"' in body
    assert 'value="-1"' in body  # the "Currently selected" sentinel
    # Each controlled marker shows up as an explicit option.
    for marker_id in (1, 3, 7):
        assert f'value="{marker_id}"' in body


def test_detection_section_surfaces_pin_marker_id_when_not_in_controlled_ids(
    live_server,
    monkeypatch,
    tmp_path,
) -> None:
    from openfollow.configuration import load_config, save_config

    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.controlled_marker_ids = [1, 3]
    cfg.detection.pin_marker_id = 9  # not in controlled_marker_ids
    save_config(cfg, server.config_path)

    status, body = _get(base, "/section/detection")
    assert status == 200
    # Narrow to the pin_marker_id select to avoid matching the
    # ``Marker {{marker_id}}`` strings in other sections.
    select_start = body.index('<select name="pin_marker_id">')
    select_end = body.index("</select>", select_start)
    select_html = body[select_start:select_end]
    assert 'value="9" selected disabled' in select_html
    assert "Marker 9 (unavailable)" in select_html
    # The sentinel option must NOT be selected when an unavailable
    # explicit ID survives.
    assert 'value="-1" >' in select_html or 'value="-1">' in select_html


# ---------------------------------------------------------------------------
# Model export endpoint
# ---------------------------------------------------------------------------


def _config_with_storage(storage: str):
    from openfollow.configuration import AppConfig

    cfg = AppConfig()
    cfg.detection.storage_path = storage
    return cfg


def test_export_rejects_unknown_model(live_server) -> None:
    _, base = live_server
    status, body = _post_form(base, "/section/detection/export", {"export_model": "totally-made-up"})
    assert status == 200
    assert "Unknown model" in body
    assert "totally-made-up" in body


def test_export_requires_export_tools(live_server, monkeypatch) -> None:
    from openfollow.web import routes as routes_mod

    _, base = live_server
    monkeypatch.setattr(routes_mod, "_export_tools_available", lambda: False)
    status, body = _post_form(base, "/section/detection/export", {"export_model": "yolov8n.onnx"})
    assert status == 200
    assert "model export tools" in body.lower()


def test_export_reports_missing_script(live_server, monkeypatch) -> None:
    from openfollow.web import routes as routes_mod

    _, base = live_server
    monkeypatch.setattr(routes_mod, "_export_tools_available", lambda: True)
    monkeypatch.setattr(routes_mod, "_detection_export_script", lambda: None)
    status, body = _post_form(base, "/section/detection/export", {"export_model": "yolov8n.onnx"})
    assert status == 200
    assert "Export script not found" in body


def _stub_export_script(monkeypatch, tmp_path):
    """Point the export at a stub script + an explicit storage path so the
    kickoff reaches the worker without an NVMe or a real ultralytics."""
    from openfollow.web import routes as routes_mod

    script = tmp_path / "export_onnx.py"
    script.write_text("# stub\n")
    storage = tmp_path / "store"
    storage.mkdir()
    monkeypatch.setattr(routes_mod, "_export_tools_available", lambda: True)
    monkeypatch.setattr(routes_mod, "_detection_export_script", lambda: script)
    save_config(_config_with_storage(str(storage)), str(tmp_path / "config.toml"))
    return script, storage


def test_export_kicks_off_worker_and_reports_success(live_server, monkeypatch, tmp_path) -> None:
    server, base = live_server
    script, storage = _stub_export_script(monkeypatch, tmp_path)

    captured: dict = {}

    def _fake(argv, *, timeout):
        captured["argv"] = list(argv)
        return 0, "export ok"

    _stub_package_command(monkeypatch, _fake)

    status, _ = _post_form(
        base,
        "/section/detection/export",
        {"export_model": "yolov8n.onnx", "imgsz": "320", "opset": "17"},
    )
    assert status == 200
    snapshot = _wait_for_install_terminal(server)
    assert snapshot["state"] == "success"
    assert "Exported" in snapshot["message"] and "yolov8n.onnx" in snapshot["message"]
    # The export targets the .pt source, the requested imgsz/opset, and the
    # storage models dir, via the interpreter running the web process.
    argv = captured["argv"]
    assert argv[0] == sys.executable
    assert argv[1] == str(script)
    assert argv[2] == "yolov8n.pt"
    assert "--imgsz" in argv and "320" in argv
    assert "--opset" in argv and "17" in argv
    assert str(storage / "models") in argv


def test_export_reports_subprocess_failure(live_server, monkeypatch, tmp_path) -> None:
    server, base = live_server
    _stub_export_script(monkeypatch, tmp_path)
    _stub_package_command(monkeypatch, lambda _argv, *, timeout: (1, "ultralytics blew up\ntraceback"))

    status, _ = _post_form(base, "/section/detection/export", {"export_model": "yolov8n.onnx"})
    assert status == 200
    snapshot = _wait_for_install_terminal(server)
    assert snapshot["state"] == "error"
    assert "exit 1" in snapshot["message"]
    assert "traceback" in snapshot["tail"]


def test_export_reports_timeout(live_server, monkeypatch, tmp_path) -> None:
    import subprocess as _real_subprocess

    server, base = live_server
    _stub_export_script(monkeypatch, tmp_path)

    def _boom(_argv, *, timeout):
        raise _real_subprocess.TimeoutExpired(cmd="export", timeout=timeout)

    _stub_package_command(monkeypatch, _boom)
    status, _ = _post_form(base, "/section/detection/export", {"export_model": "yolov8n.onnx"})
    assert status == 200
    snapshot = _wait_for_install_terminal(server)
    assert snapshot["state"] == "error"
    assert "timed out" in snapshot["message"].lower()


def test_export_reports_launch_failure(live_server, monkeypatch, tmp_path) -> None:
    server, base = live_server
    _stub_export_script(monkeypatch, tmp_path)

    def _boom(_argv, *, timeout):
        raise OSError("no such file")

    _stub_package_command(monkeypatch, _boom)
    status, _ = _post_form(base, "/section/detection/export", {"export_model": "yolov8n.onnx"})
    assert status == 200
    snapshot = _wait_for_install_terminal(server)
    assert snapshot["state"] == "error"
    assert "Failed to launch the export" in snapshot["message"]


def test_export_handles_unexpected_worker_exception(live_server, monkeypatch, tmp_path) -> None:
    server, base = live_server
    _stub_export_script(monkeypatch, tmp_path)

    def _boom(_argv, *, timeout):
        raise RuntimeError("unexpected blow-up inside the worker")

    _stub_package_command(monkeypatch, _boom)
    status, _ = _post_form(base, "/section/detection/export", {"export_model": "yolov8n.onnx"})
    assert status == 200
    snapshot = _wait_for_install_terminal(server)
    assert snapshot["state"] == "error"
    assert "unexpected error" in snapshot["message"].lower()
    assert server.try_claim_detection_install(action="export", extra="yolov8n.onnx") is True


def test_export_releases_slot_when_worker_spawn_fails(live_server, monkeypatch, tmp_path) -> None:
    """If ``Thread.start()`` raises, the export must publish a terminal error
    and release the shared slot rather than wedge at ``running``."""
    import types

    from openfollow.web import routes as routes_mod

    server, base = live_server
    _stub_export_script(monkeypatch, tmp_path)

    class _RaisingThread:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(routes_mod, "threading", types.SimpleNamespace(Thread=_RaisingThread))

    status, body = _post_form(base, "/section/detection/export", {"export_model": "yolov8n.onnx"})
    assert status == 200
    assert "worker" in body.lower()
    snapshot = server.get_detection_install_status()
    assert snapshot["state"] == "error"
    assert server.try_claim_detection_install(action="export", extra="yolov8n.onnx") is True


def test_export_rejected_while_another_export_in_progress(live_server, monkeypatch, tmp_path) -> None:
    server, base = live_server
    _stub_export_script(monkeypatch, tmp_path)
    # Occupy the shared slot so a second export can't claim it.
    assert server.try_claim_detection_install(action="export", extra="yolo11n.onnx") is True
    try:
        status, body = _post_form(base, "/section/detection/export", {"export_model": "yolov8n.onnx"})
        assert status == 200
        assert "in progress" in body
    finally:
        server.set_detection_install_status(state="idle")


def _seed_storage_model(monkeypatch, tmp_path, name: str = "yolo11n.onnx"):
    """Create <tmp>/store/models/<name> and point the station's config at that storage."""

    storage = tmp_path / "store"
    (storage / "models").mkdir(parents=True)
    model = storage / "models" / name
    model.write_bytes(b"stub-onnx")
    save_config(_config_with_storage(str(storage)), str(tmp_path / "config.toml"))
    return model


def test_delete_model_removes_file_and_reports(live_server, monkeypatch, tmp_path) -> None:
    _, base = live_server
    model = _seed_storage_model(monkeypatch, tmp_path)

    status, body = _post_form(base, "/section/detection/models/delete", {"model": "yolo11n.onnx"})
    assert status == 200
    assert "Deleted" in body and "yolo11n.onnx" in body
    assert not model.exists()


def test_delete_model_rejects_unknown_name(live_server, monkeypatch, tmp_path) -> None:
    _, base = live_server
    model = _seed_storage_model(monkeypatch, tmp_path)

    status, body = _post_form(base, "/section/detection/models/delete", {"model": "ghost.onnx"})
    assert status == 200
    assert "Cannot delete unknown model" in body
    assert model.exists()  # the real model is untouched


def test_delete_model_rejects_path_traversal(live_server, monkeypatch, tmp_path) -> None:
    _, base = live_server
    # A file outside the models dir that a traversal would try to reach.
    secret = tmp_path / "store" / "secret.txt"
    _seed_storage_model(monkeypatch, tmp_path)
    secret.write_text("keep me")

    status, body = _post_form(base, "/section/detection/models/delete", {"model": "../secret.txt"})
    assert status == 200
    assert "Cannot delete unknown model" in body
    assert secret.exists()  # traversal refused


def test_delete_model_reports_unlink_failure(live_server, monkeypatch, tmp_path) -> None:
    """A filesystem error during the actual delete surfaces as a banner, not a
    500 – the model stays on disk."""
    import pathlib

    _, base = live_server
    model = _seed_storage_model(monkeypatch, tmp_path)

    def boom(self, *_a, **_kw):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(pathlib.Path, "unlink", boom)

    status, body = _post_form(base, "/section/detection/models/delete", {"model": "yolo11n.onnx"})
    assert status == 200
    assert "Could not delete" in body and "yolo11n.onnx" in body
    assert model.exists()  # the failed delete left the file in place


def test_run_package_command_returns_rc_and_tail() -> None:
    from openfollow.web.routes import _run_package_command

    rc, tail = _run_package_command(
        [sys.executable, "-c", "print('hello'); print('world')"],
        timeout=10,
    )
    assert rc == 0
    # Split because the helper joins with "\n"; both lines must survive.
    lines = tail.splitlines()
    assert "hello" in lines
    assert "world" in lines


def test_run_package_command_raises_on_timeout() -> None:
    import subprocess as _real_subprocess

    from openfollow.web.routes import _run_package_command

    with pytest.raises(_real_subprocess.TimeoutExpired):
        _run_package_command(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=1,
        )


def test_run_package_command_does_not_hang_when_child_ignores_kill(monkeypatch) -> None:
    import subprocess as _real_subprocess

    from openfollow.web import routes as routes_mod

    class _StubStdout:
        def __init__(self) -> None:
            self.closed = False

        def __iter__(self):
            # Yields nothing so the drainer thread exits immediately. The real
            # wedge would block on read(); the code calls ``close()`` regardless.
            return iter(())

        def close(self) -> None:
            self.closed = True

    class _StubProc:
        def __init__(self) -> None:
            self.stdout = _StubStdout()
            self.kill_called = False
            self._wait_calls = 0

        def wait(self, timeout=None):
            self._wait_calls += 1
            raise _real_subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0)

        def kill(self) -> None:
            self.kill_called = True

    stub = _StubProc()

    def _fake_popen(argv, **kwargs):
        return stub

    monkeypatch.setattr(routes_mod.subprocess, "Popen", _fake_popen)

    with pytest.raises(_real_subprocess.TimeoutExpired):
        routes_mod._run_package_command(["fake"], timeout=1)

    assert stub.kill_called is True
    # stdout must be closed on the wedged-child path so the drainer thread
    # can exit and the bounded join in ``finally`` returns.
    assert stub.stdout.closed is True


def test_run_package_command_truncates_to_bounded_tail(monkeypatch) -> None:
    from openfollow.web import routes as routes_mod

    monkeypatch.setattr(routes_mod, "_SUBPROCESS_TAIL_LINES", 5)

    rc, tail = routes_mod._run_package_command(
        [
            sys.executable,
            "-c",
            "import sys\nfor i in range(200):\n    sys.stdout.write(f'line-{i}\\n')\n",
        ],
        timeout=10,
    )
    assert rc == 0
    lines = tail.splitlines()
    assert len(lines) == 5
    # Last N lines are retained; earlier lines must be dropped.
    assert lines[-1] == "line-199"
    assert lines[0] == "line-195"


# ---------------------------------------------------------------------------
# Config export / import endpoints
# ---------------------------------------------------------------------------


def test_api_config_export_returns_json_attachment(live_server) -> None:
    """/api/config/export returns the full config as a JSON-bodied attachment
    named ``<psn_system_name>.ofsettings`` (content-type stays JSON;
    only the download extension is custom)."""
    server, base = live_server
    # The filename comes from the on-disk config's psn_system_name, not the
    # ConfigWebServer constructor arg. Persist an explicit name so the test
    # asserts on real behaviour rather than the AppConfig default.
    cfg = load_config(server.config_path)
    cfg.psn_system_name = "ExportedName"
    save_config(cfg, server.config_path)

    req = urllib.request.Request(f"{base}/api/config/export", method="GET")
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 200
        assert resp.headers.get("Content-Type", "").startswith("application/json")
        disposition = resp.headers.get("Content-Disposition", "")
        assert "attachment" in disposition
        # Full filename token, tightly pinned: the sanitised system name plus the extension.
        assert 'filename="ExportedName.ofsettings"' in disposition
        body = json.loads(resp.read().decode())
    # Exported config must contain the top-level sections.
    assert "camera" in body
    assert "grid" in body


@pytest.mark.parametrize(
    ("system_name", "file_name"),
    [("Straße 2", "Strasse-2"), ("Café Süd", "Cafe-Sud"), ("Москва", "Moskva"), ("\ue000\U000f0000", "--")],
)
def test_api_config_export_spells_the_file_name_in_ascii(live_server, system_name: str, file_name: str) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.psn_system_name = system_name
    save_config(cfg, server.config_path)

    with urllib.request.urlopen(f"{base}/api/config/export", timeout=5) as resp:
        assert f'filename="{file_name}.ofsettings"' in resp.headers.get("Content-Disposition", "")
        assert json.loads(resp.read().decode())["psn_system_name"] == system_name


def test_import_picker_accepts_both_settings_extensions(live_server) -> None:
    """Stations exported ``.openfollowsettings`` before ``.ofsettings``; those files must keep importing."""
    _, base = live_server
    _, body = _get(base, "/")
    assert 'id="config-import-file" accept=".ofsettings,.openfollowsettings"' in body


def test_api_config_export_sanitises_unsafe_system_name(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    config_path = tmp_path / "config.toml"

    # Write config with a risky system name.
    cfg = AppConfig()
    cfg.psn_system_name = "Name with / and ; chars"
    save_config(cfg, str(config_path))

    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name=cfg.psn_system_name,
        )
    ) as (_server, base):
        with urllib.request.urlopen(f"{base}/api/config/export", timeout=5) as resp:
            disposition = resp.headers.get("Content-Disposition", "")
            resp.read()

        # Forward slash and semicolon must be replaced with '-'.
        assert "/" not in disposition.split('filename="', 1)[1].split('"')[0]
        assert ";" not in disposition.split('filename="', 1)[1].split('"')[0]


def test_api_config_import_rejects_non_object_json(live_server) -> None:
    _, base = live_server
    status, body = _post_raw_json(
        base,
        "/api/config/import",
        ["not", "a", "dict"],
    )
    assert status == 400
    assert "error" in body


def test_api_config_import_rejects_null_body(live_server) -> None:
    _, base = live_server
    status, body = _post_raw_json(base, "/api/config/import", None)
    assert status == 400
    assert "error" in body


def test_api_config_import_rejects_malformed_json(live_server) -> None:
    _, base = live_server
    req = urllib.request.Request(
        f"{base}/api/config/import",
        data=b"{not valid",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code
    assert status == 400


def test_api_config_import_saves_changes_immediately(live_server) -> None:
    server, base = live_server
    status, body = _post_json(
        base,
        "/api/config/import",
        {"camera": {"pos_x": 7.25}, "psn_system_name": "Imported"},
    )
    assert status == 200
    assert body.get("success") is True

    saved = load_config(server.config_path)
    assert saved.camera.pos_x == pytest.approx(7.25)
    assert saved.psn_system_name == "Imported"


def test_api_config_import_detection_off_to_on_saves_live(
    live_server,
) -> None:
    server, base = live_server
    before = load_config(server.config_path)
    original_detection = before.detection.enabled

    status, body = _post_json(
        base,
        "/api/config/import",
        {"detection": {"enabled": not original_detection}},
    )
    assert status == 200
    assert body.get("success") is True

    saved = load_config(server.config_path)
    assert saved.detection.enabled == (not original_detection)


def test_api_config_import_otp_change_saves_live(
    live_server,
) -> None:
    server, base = live_server
    before = load_config(server.config_path)
    original_enabled = before.otp_output.enabled

    status, body = _post_json(
        base,
        "/api/config/import",
        {"otp_output": {"enabled": not original_enabled, "priority": 42}},
    )
    assert status == 200
    assert body.get("success") is True

    saved = load_config(server.config_path)
    assert saved.otp_output.enabled == (not original_enabled)
    assert saved.otp_output.priority == 42


def test_api_config_import_applies_a_push_from_an_older_station(live_server) -> None:
    """Stations on 0.5.0-rc1 and earlier push Broadcast All to ``?skip_restart=1``."""
    server, base = live_server
    before = load_config(server.config_path)

    status, body = _post_json(
        base,
        "/api/config/import?skip_restart=1",
        {
            "detection": {"enabled": not before.detection.enabled},
            "camera": {"pos_x": 99.0},
        },
    )
    assert status == 200
    assert body.get("success") is True

    saved = load_config(server.config_path)
    assert saved.detection.enabled == (not before.detection.enabled)
    assert saved.camera.pos_x == pytest.approx(99.0)


def _archived_config(server: ConfigWebServer, archive: str) -> dict[str, Any]:
    """The ``config.toml`` inside one of the web UI's settings backups."""
    path = Path(server.config_path).parent / "backups" / "web" / archive
    with tarfile.open(path, "r:gz") as tar:
        member = tar.extractfile("config.toml")
        assert member is not None
        return tomllib.loads(member.read().decode())


def _block_backups(server: ConfigWebServer) -> None:
    """A file where the backups folder goes, so no backup can be written."""
    (Path(server.config_path).parent / "backups").write_text("not a folder")


def test_api_config_import_backs_up_the_settings_it_replaces(live_server) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.camera.pos_x = 1.5
    save_config(cfg, server.config_path)

    status, body = _post_json(base, "/api/config/import", {"camera": {"pos_x": 7.25}})
    assert status == 200
    assert body.get("success") is True
    assert "-import-" in body["backup"]
    assert "backup_error" not in body
    assert _archived_config(server, body["backup"])["camera"]["pos_x"] == pytest.approx(1.5)
    assert load_config(server.config_path).camera.pos_x == pytest.approx(7.25)


@pytest.mark.parametrize("path", ["/api/config/import", "/api/config/reset"])
def test_the_backup_does_not_wait_for_the_write_lock(live_server, path: str) -> None:
    """The main loop takes the lock too, so a slow archive must not be written under it."""
    import threading

    from openfollow.configuration import config_write_lock

    server, base = live_server
    web = Path(server.config_path).parent / "backups" / "web"
    answers: list[tuple[int, dict]] = []
    with config_write_lock:
        sender = threading.Thread(target=lambda: answers.append(_post_json(base, path, {})))
        sender.start()
        deadline = time.monotonic() + 5
        while not (web.is_dir() and any(web.iterdir())) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert web.is_dir() and any(web.iterdir())
        assert answers == []
    sender.join(5)
    assert answers[0][0] == 200


def test_api_config_import_goes_ahead_when_no_backup_can_be_made(live_server) -> None:
    server, base = live_server
    _block_backups(server)

    status, body = _post_json(base, "/api/config/import", {"camera": {"pos_x": 7.25}})
    assert status == 200
    assert body.get("success") is True
    assert body["backup_error"]
    assert "backup" not in body
    assert load_config(server.config_path).camera.pos_x == pytest.approx(7.25)


# ---------------------------------------------------------------------------
# Settings another station pushed here
# ---------------------------------------------------------------------------


def _push(base: str, path: str, data: dict, sender: str = "Stage Left") -> tuple[int, dict]:
    return _post_json(base, f"{path}?from={urllib.parse.quote(sender, safe='')}", data)


def _pushes(server: ConfigWebServer) -> list[tuple[str, str, str, str]]:
    return [(p.station, p.address, p.what, p.backup_error) for p in server.pushed_settings.snapshot()[0]]


def test_a_pushed_import_is_recorded_and_backed_up_as_a_push(live_server) -> None:
    server, base = live_server
    status, body = _push(base, "/api/config/import", {"camera": {"pos_x": 7.25}})
    assert status == 200
    assert "-push-" in body["backup"]
    assert _pushes(server) == [("Stage Left", "127.0.0.1", "every shared setting", "")]
    assert load_config(server.config_path).camera.pos_x == pytest.approx(7.25)


def test_a_push_names_the_address_it_came_from_not_a_forwarded_one(live_server) -> None:
    server, base = live_server
    req = urllib.request.Request(
        f"{base}/api/config/grid?from=Stage%20Left",
        data=json.dumps({"width": 12.0}).encode(),
        headers={"Content-Type": "application/json", "X-Forwarded-For": "203.0.113.9"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 200
    assert _pushes(server)[0][1] == "127.0.0.1"


@pytest.mark.parametrize("path", ["/api/config/grid", "/api/config/no_such_section"])
def test_a_pushed_section_backup_does_not_wait_for_the_write_lock(live_server, path: str) -> None:
    """A known section is archived before the lock; an unknown one is refused before any archive."""
    import threading

    from openfollow.configuration import config_write_lock

    server, base = live_server
    web = Path(server.config_path).parent / "backups" / "web"
    answers: list[tuple[int, dict]] = []
    known = path.endswith("grid")
    with config_write_lock:
        sender = threading.Thread(target=lambda: answers.append(_push(base, path, {"width": 12.0})))
        sender.start()
        if known:
            deadline = time.monotonic() + 5
            while not (web.is_dir() and any(web.iterdir())) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert web.is_dir() and any(web.iterdir())
        else:
            sender.join(5)
            assert answers and answers[0][0] == 404
            assert not web.exists()
    sender.join(5)
    assert answers[0][0] == (200 if known else 404)


def test_an_import_from_this_page_is_no_push(live_server) -> None:
    server, base = live_server
    status, body = _post_json(base, "/api/config/import", {"camera": {"pos_x": 7.25}})
    assert status == 200
    assert "-import-" in body["backup"]
    assert _pushes(server) == []


def test_a_pushed_section_is_recorded_and_backed_up_as_a_push(live_server) -> None:
    server, base = live_server
    status, body = _push(base, "/api/config/grid", {"width": 12.0})
    assert status == 200
    assert "-push-" in body["backup"]
    assert _pushes(server) == [("Stage Left", "127.0.0.1", "Grid", "")]
    assert load_config(server.config_path).grid.width == pytest.approx(12.0)


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/api/config/import", {"psn_system_name": "Stage Left", "camera": {"pos_x": 7.25}}),
        ("/api/config/psn", {"psn_system_name": "Stage Left", "psn_mcast_ip": "236.10.10.11"}),
    ],
)
def test_a_push_never_renames_the_station_it_lands_on(live_server, path: str, payload: dict) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.psn_system_name = "Front of House"
    save_config(cfg, server.config_path)

    status, _body = _push(base, path, payload)
    assert status == 200
    saved = load_config(server.config_path)
    assert saved.psn_system_name == "Front of House"
    # The rest of the push still applies.
    assert (saved.camera.pos_x, saved.psn_mcast_ip) != (AppConfig().camera.pos_x, AppConfig().psn_mcast_ip)


def test_a_push_from_an_older_station_is_recorded_unnamed_and_keeps_the_name(live_server) -> None:
    """Stations on 0.5.0-rc1 and earlier push every setting to ``?skip_restart=1``, their name included."""
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.psn_system_name = "Front of House"
    save_config(cfg, server.config_path)

    status, body = _post_json(
        base, "/api/config/import?skip_restart=1", {"psn_system_name": "Stage Left", "camera": {"pos_x": 7.25}}
    )
    assert status == 200
    assert "-push-" in body["backup"]
    assert _pushes(server) == [("", "127.0.0.1", "every shared setting", "")]
    saved = load_config(server.config_path)
    assert saved.psn_system_name == "Front of House"
    assert saved.camera.pos_x == pytest.approx(7.25)


@pytest.mark.parametrize(
    ("section", "label"),
    [
        ("osc", "OSC"),
        ("otp_output", "OTP output"),
        ("rttrpm_output", "RTTrPM output"),
        ("psn", "PSN"),
        ("mouse3d", "3D mouse"),
        ("video_source", "Video source"),
    ],
)
def test_a_pushed_section_is_named_as_the_operator_knows_it(live_server, section: str, label: str) -> None:
    server, base = live_server
    status, _body = _push(base, f"/api/config/{section}", {"unused": 1})
    assert status == 200
    assert _pushes(server)[0][2] == label


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/api/config/interface_assignment", {"psn": "eth0"}),
        ("/api/config/psn", {"psn_system_name": "Stage Left"}),
    ],
)
def test_a_push_carrying_nothing_this_station_shares_is_no_push(live_server, path: str, payload: dict) -> None:
    # A device-local section, or a station name alone, is stripped to nothing.
    server, base = live_server
    status, body = _push(base, path, payload)
    assert status == 200
    assert "backup" not in body
    assert _pushes(server) == []
    assert not (Path(server.config_path).parent / "backups").exists()


def test_a_section_write_that_is_no_push_records_and_backs_up_nothing(live_server) -> None:
    server, base = live_server
    status, body = _post_json(base, "/api/config/camera", {"pos_x": 2.0})
    assert status == 200
    assert body == {"success": True}
    assert _pushes(server) == []
    assert not (Path(server.config_path).parent / "backups").exists()


def test_a_push_to_an_unknown_section_records_nothing(live_server) -> None:
    server, base = live_server
    status, _body = _push(base, "/api/config/no_such_section", {"x": 1})
    assert status == 404
    assert _pushes(server) == []


def test_a_push_whose_backup_failed_carries_the_reason(live_server) -> None:
    server, base = live_server
    _block_backups(server)
    status, body = _push(base, "/api/config/import", {"camera": {"pos_x": 7.25}})
    assert status == 200
    assert _pushes(server)[0][3] == body["backup_error"] != ""


@pytest.mark.parametrize(
    ("sent", "shown"),
    [
        ("Bühne Links", "Bühne Links"),
        ("Stage\nLeft\x1b[31m", "StageLeft[31m"),
        ("x" * 200, "x" * 128),
        ("  ", ""),
    ],
)
def test_the_pushing_station_name_is_cleaned(live_server, sent: str, shown: str) -> None:
    server, base = live_server
    status, _body = _push(base, "/api/config/import", {}, sender=sent)
    assert status == 200
    assert _pushes(server)[0][0] == shown


@pytest.mark.parametrize("sender", ["send_config_import", "send_config_section"])
def test_a_signed_push_from_the_real_sender_is_verified_and_recorded(pin_protected_server, sender: str) -> None:
    from openfollow.web import routes as routes_mod

    server, base, _pin = pin_protected_server
    port = int(base.rsplit(":", 1)[1])
    if sender == "send_config_import":
        ok = routes_mod._send_config_import_to_peer(
            "127.0.0.1", port, {"camera": {"pos_x": 3.0}}, pin="sekret", expected_port=port, sender="Bühne Links"
        )
        what = "every shared setting"
    else:
        ok = routes_mod._send_config_to_peer(
            "127.0.0.1", port, "grid", {"width": 9.0}, pin="sekret", expected_port=port, sender="Bühne Links"
        )
        what = "Grid"
    assert ok is True
    assert _pushes(server) == [("Bühne Links", "127.0.0.1", what, "")]


def test_a_push_signed_with_the_wrong_pin_is_refused_and_not_recorded(pin_protected_server) -> None:
    from openfollow.web import routes as routes_mod

    server, base, _pin = pin_protected_server
    port = int(base.rsplit(":", 1)[1])
    ok = routes_mod._send_config_import_to_peer("127.0.0.1", port, {}, pin="wrong", expected_port=port, sender="X")
    assert ok is False
    assert _pushes(server) == []


def test_the_pushed_settings_api_lists_newest_first(live_server) -> None:
    server, base = live_server
    server.pushed_settings.record("A", "198.51.100.1", "Grid")
    second = server.pushed_settings.record("B", "198.51.100.2", "every setting", "No space left on device")
    status, body = _get_json(base, "/api/pushed-settings")
    assert status == 200
    assert body["earlier"] == 0
    newest = body["pushes"][0]
    assert re.fullmatch(r"\d\d:\d\d", newest.pop("time"))
    assert newest == {
        "id": second.id,
        "station": "B",
        "address": "198.51.100.2",
        "what": "every setting",
        "backup_error": "No space left on device",
    }
    assert [p["station"] for p in body["pushes"]] == ["B", "A"]
    assert body["run"] == server.pushed_settings.run
    assert body["received"] == 2


def test_removing_the_warning_keeps_a_push_that_arrived_since(live_server) -> None:
    server, base = live_server
    server.pushed_settings.record("A", "198.51.100.1", "Grid")
    seen = server.pushed_settings.record("B", "198.51.100.2", "Grid")
    server.pushed_settings.record("C", "198.51.100.3", "Camera")
    status, body = _post_json(base, "/api/pushed-settings/remove", {"upto": seen.id, "run": server.pushed_settings.run})
    assert (status, body) == (200, {"success": True})
    assert [p[0] for p in _pushes(server)] == ["C"]


@pytest.mark.parametrize("payload", [{"upto": 5, "run": "an-earlier-run"}, {"upto": 5}])
def test_a_removal_read_from_another_run_is_refused(live_server, payload) -> None:
    # Ids start at 1 on every run: an id from before a restart names a push the page never showed.
    server, base = live_server
    server.pushed_settings.record("A", "198.51.100.1", "Grid")
    status, body = _post_json(base, "/api/pushed-settings/remove", payload)
    assert status == 409
    assert body["error"]
    assert [p[0] for p in _pushes(server)] == ["A"]


@pytest.mark.parametrize("payload", [{}, {"upto": "3"}, {"upto": True}, {"upto": None}, [1]])
def test_removing_the_warning_needs_a_push_id(live_server, payload) -> None:
    server, base = live_server
    server.pushed_settings.record("A", "198.51.100.1", "Grid")
    status, body = _post_json(base, "/api/pushed-settings/remove", payload)
    assert status == 400
    assert body["error"]
    assert [p[0] for p in _pushes(server)] == ["A"]


# ---------------------------------------------------------------------------
# Restore defaults
# ---------------------------------------------------------------------------


def test_api_config_reset_restores_defaults_and_keeps_device_fields(live_server) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.camera.pos_x = 9.5
    cfg.grid.width = 42.0
    cfg.controlled_marker_ids = [1, 2]
    cfg.psn_system_name = "Front of House"
    # Device-local: must survive so the operator keeps the station on the air.
    cfg.web_port = 8123
    cfg.psn_source_iface = "eth0"
    cfg.detection.storage_path = "/mnt/nvme/openfollow/yolo"
    save_config(cfg, server.config_path)

    status, body = _post_json(base, "/api/config/reset", {})
    assert status == 200
    assert body.get("success") is True
    # A reset also touches fields the hot-reload dispatcher never applies, so
    # it only completes across a restart.
    assert body.get("needs_restart") is True
    assert body.get("restarting") is True
    # The process the browser waits to see replaced.
    assert body.get("instance") == server.instance_id
    assert server.check_restart_requested() is True

    defaults = AppConfig()
    saved = load_config(server.config_path)
    assert saved.camera.pos_x == pytest.approx(defaults.camera.pos_x)
    assert saved.grid.width == pytest.approx(defaults.grid.width)
    assert saved.controlled_marker_ids == []
    assert saved.psn_system_name != "Front of House"
    assert body["station_name"] == saved.psn_system_name
    assert saved.web_port == 8123
    assert saved.psn_source_iface == "eth0"
    assert saved.detection.storage_path == "/mnt/nvme/openfollow/yolo"


@pytest.mark.parametrize("hostname", ["front-of-house", "a-name-of-its-own"])
def test_api_config_reset_names_the_address_the_station_moves_to(live_server, monkeypatch, hostname: str) -> None:
    server, base = live_server
    monkeypatch.setattr("openfollow.privilege.device_repair.current_hostname", lambda: hostname)
    cfg = load_config(server.config_path)
    cfg.station_id = "0" * 32
    cfg.psn_system_name = "Front of House"
    save_config(cfg, server.config_path)

    _, body = _post_json(base, "/api/config/reset", {})
    slug = load_config(server.config_path).psn_system_name.lower().replace(" ", "-")
    # A host that never took the station's name keeps its address.
    port = base.rsplit(":", 1)[1]
    assert body.get("address") == (f"http://{slug}.local:{port}/" if hostname == "front-of-house" else None)


def test_api_config_reset_of_a_station_with_its_first_name_names_nothing(live_server) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.station_id = "0" * 32
    cfg.psn_system_name = derive_station_name(cfg.station_id)
    save_config(cfg, server.config_path)
    _, body = _post_json(base, "/api/config/reset", {})
    assert body["success"] is True
    assert "station_name" not in body and "address" not in body


@pytest.mark.parametrize("state", ["queued", "running", "restarting"])
def test_api_config_reset_waits_for_a_running_update_and_writes_nothing(live_server, state: str) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.grid.width = 42.0
    save_config(cfg, server.config_path)
    server.set_update_status(state=state)

    status, body = _post_json(base, "/api/config/reset", {})

    assert status == 409
    assert body == {"error": "An update is running.", "action": "Restore defaults once it has finished."}
    assert load_config(server.config_path).grid.width == pytest.approx(42.0)
    # No backup either: the reset wrote nothing.
    assert not (Path(server.config_path).parent / "backups").exists()
    assert server.check_restart_requested() is False


def test_api_config_reset_goes_ahead_once_the_update_failed(live_server) -> None:
    server, base = live_server
    server.set_update_status(state="failed")
    status, body = _post_json(base, "/api/config/reset", {})
    assert (status, body["success"]) == (200, True)
    assert server.check_restart_requested() is True


def test_an_update_asked_for_while_defaults_are_written_is_refused_for_their_restart(live_server, monkeypatch) -> None:
    """Queued between the write and the restart, the update would leave the reset file under the old config."""
    import threading

    import openfollow.services as services_module
    import openfollow.web.routes as routes_module

    server, base = live_server
    monkeypatch.setattr(services_module, "clear_detached_update_state", lambda: None)
    real_save = routes_module.save_config
    queued: list[bool] = []
    restart_seen: list[bool] = []
    workers: list[threading.Thread] = []

    def ask_for_an_update() -> None:
        queued.append(server.request_deb_update("openfollow"))
        # Read the moment the update went through.
        restart_seen.append(server.check_restart_requested())

    def save_while_an_update_is_asked_for(cfg: AppConfig, path: Any) -> None:
        real_save(cfg, path)
        worker = threading.Thread(target=ask_for_an_update)
        worker.start()
        worker.join(timeout=0.2)
        assert worker.is_alive(), "an update was queued between the write and its restart"
        workers.append(worker)

    monkeypatch.setattr(routes_module, "save_config", save_while_an_update_is_asked_for)
    status, body = _post_json(base, "/api/config/reset", {})
    workers[0].join(timeout=5)

    assert (status, body["success"], body["restarting"]) == (200, True, True)
    # It waited for the write, then found the restart pending.
    assert (queued, restart_seen) == ([False], [True])
    assert server.get_update_status()["state"] == "idle"


def test_a_reset_never_answers_restarting_without_a_restart(live_server, monkeypatch) -> None:
    """An update queued while the backup is made refuses the reset, which then writes nothing."""
    import openfollow.services as services_module
    import openfollow.web.routes as routes_module

    server, base = live_server
    monkeypatch.setattr(services_module, "clear_detached_update_state", lambda: None)
    cfg = load_config(server.config_path)
    cfg.grid.width = 42.0
    save_config(cfg, server.config_path)
    real_backup = routes_module._backup_before

    def back_up_then_queue_an_update(config_path: str, kind: str) -> dict[str, str]:
        fields = real_backup(config_path, kind)
        assert server.request_deb_update("openfollow") is True
        return fields

    monkeypatch.setattr(routes_module, "_backup_before", back_up_then_queue_an_update)
    status, body = _post_json(base, "/api/config/reset", {})

    assert status == 409
    assert body == {"error": "An update is running.", "action": "Restore defaults once it has finished."}
    assert load_config(server.config_path).grid.width == pytest.approx(42.0)
    assert server.check_restart_requested() is False


def test_api_config_reset_backs_up_the_settings_it_replaces(live_server) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.grid.width = 42.0
    save_config(cfg, server.config_path)

    status, body = _post_json(base, "/api/config/reset", {})
    assert status == 200
    assert body.get("success") is True
    assert "-defaults-" in body["backup"]
    assert _archived_config(server, body["backup"])["grid"]["width"] == pytest.approx(42.0)
    assert load_config(server.config_path).grid.width == pytest.approx(AppConfig().grid.width)


def test_api_config_reset_goes_ahead_when_no_backup_can_be_made(live_server) -> None:
    server, base = live_server
    _block_backups(server)

    status, body = _post_json(base, "/api/config/reset", {})
    assert status == 200
    assert body.get("success") is True
    assert body["backup_error"]
    assert server.check_restart_requested() is True


def test_api_config_reset_keeps_the_web_pin_authenticating(pin_protected_server) -> None:
    """A reset that cleared the PIN would lock the operator out of the only
    interface an offline show LAN has."""
    server, base, pin = pin_protected_server

    assert _signed_post(base, "/api/config/reset", b"", pin) == 200

    assert load_config(server.config_path).web_pin == pin
    assert _post_json_status(base, "/api/config/camera", {"pos_x": 1.0}) == 401


def test_api_config_reset_refuses_a_cross_origin_form_post(live_server) -> None:
    """A reset is bodyless, so without an origin check a plain auto-submitting
    form on an attacker page would wipe an unprotected station - no preflight
    and no read of the response needed. This server has no PIN set."""
    server, base = live_server
    before = load_config(server.config_path)
    before.camera.pos_x = 7.5
    save_config(before, server.config_path)

    req = urllib.request.Request(
        f"{base}/api/config/reset",
        data=b"",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "http://attacker.example",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code

    assert status == 403
    # Nothing was written, so the station is untouched.
    assert load_config(server.config_path).camera.pos_x == pytest.approx(7.5)
    assert server.check_restart_requested() is False


# ---------------------------------------------------------------------------
# Export, Restore Defaults, import
# ---------------------------------------------------------------------------

# What a file import restores and a push leaves as it is.
_RESTORED_BY_A_FILE_ONLY = (
    "controlled_marker_ids",
    "viewer_marker_ids",
    "detection.masks",
    "detection.masks_enabled",
    "ndi_source_name",
    "rtsp_url",
    "picam_camera_name",
    "v4l2_device",
    "avf_unique_id",
    "mouse3d.enabled",
    "operator_messages.enabled",
    "midi.patches",
    "virtual_faders.faders",
    "controller.button_raw_indices",
    "controller.swap_triggers",
    "controller.mapped_controller_guid",
    "controller.button_name_style",
    "ui.developer_mode",
    "paths.show_paths",
    "marker.predicted_position_visible",
    "marker.remote_input_visible",
    "marker.remote_output_visible",
    "network.backend",
    "update_include_prereleases",
    "auto_update_check",
    "time_sync_server",
)
_CHANGED_STRINGS = (
    "Cam 2",
    "192.0.2.10",
    "#336699",
    "imperial",
    "replace",
    "bottom",
    "nm",
    "H265",
    "720p",
    "rotate_180",
    "x",
)
# Settings the web UI checks harder than a config.toml load does.
_CHANGED_VALUES = {
    "update_github_repo": "stage-crew/openfollow",
    "update_service_name": "openfollow-stage",
    "controller.button_name_style": "playstation",
}


def _leaves(tree: dict[str, Any], prefix: tuple[str, ...] = ()) -> Any:
    for key, value in tree.items():
        if isinstance(value, dict) and value:
            yield from _leaves(value, (*prefix, key))
        else:
            yield ".".join((*prefix, key)), value


def _at(tree: dict[str, Any], path: str) -> Any:
    for key in path.split("."):
        tree = tree[key]
    return tree


def _put(tree: dict[str, Any], path: str, value: Any) -> None:
    *parents, name = path.split(".")
    for key in parents:
        tree = tree[key]
    tree[name] = value


def _changed(value: Any) -> list[Any]:
    if isinstance(value, bool):
        return [not value]
    if isinstance(value, int):
        return [value + 1, 2, 0]
    if isinstance(value, float):
        return [value + 0.5, value / 2 + 0.01, 0.3]
    if isinstance(value, str):
        return [s for s in _CHANGED_STRINGS if s != value]
    return []


def _without_none(tree: Any) -> Any:
    if isinstance(tree, dict):
        return {k: _without_none(v) for k, v in tree.items() if v is not None}
    if isinstance(tree, list):
        return [_without_none(v) for v in tree]
    return tree


def _export(base: str) -> dict[str, Any]:
    with urllib.request.urlopen(f"{base}/api/config/export", timeout=5) as resp:
        return json.loads(resp.read().decode())


def _save_every_setting_changed(config_path: str, defaults: dict[str, Any]) -> None:
    """Write a config.toml whose every exported setting differs from ``defaults`` where a load keeps the change."""
    import copy
    from dataclasses import asdict

    import tomli_w

    data = copy.deepcopy(defaults)
    data["controlled_marker_ids"] = [3, 5]
    data["viewer_marker_ids"] = [3, 5, 7]
    data["detection"]["masks"] = [{"name": "Stage", "vertices": [[0.1, 0.1], [0.9, 0.1], [0.5, 0.9]], "enabled": False}]
    data["midi"]["patches"] = [{"id": 2, "alias": "Desk", "serial": "", "port_name": "Desk", "product": "Desk"}]
    data["virtual_faders"]["faders"][0]["name"] = "Iris"
    data["controller"]["button_raw_indices"] = {"A": 3}
    data["osc"]["allowed_sender_ips"] = ["192.0.2.7"]
    # The input stays one every host offers; the others are the ones a station remembers.
    pending = {
        path: [_CHANGED_VALUES[path]] if path in _CHANGED_VALUES else options
        for path, value in _leaves(defaults)
        if path != "video_source_type" and (options := _changed(value))
    }
    while pending:
        for path, options in pending.items():
            _put(data, path, options[0])
        Path(config_path).write_text(tomli_w.dumps(_without_none(data)), encoding="utf-8")
        kept = asdict(load_config(config_path, strict=True))
        for path in list(pending):
            if _at(kept, path) == pending[path][0]:
                del pending[path]
                continue
            pending[path].pop(0)
            if not pending[path]:
                _put(data, path, _at(defaults, path))
                del pending[path]
    Path(config_path).write_text(tomli_w.dumps(_without_none(data)), encoding="utf-8")


def test_an_export_restore_defaults_import_round_trip_restores_every_exported_setting(live_server) -> None:
    server, base = live_server
    defaults = _export(base)
    _save_every_setting_changed(server.config_path, defaults)
    exported = _export(base)
    changed = {path for path, value in _leaves(defaults) if _at(exported, path) != value}
    assert set(_RESTORED_BY_A_FILE_ONLY) <= changed

    assert _post_json(base, "/api/config/reset", {})[0] == 200
    assert _export(base)["controlled_marker_ids"] == []
    status, body = _post_json(base, "/api/config/import", exported)

    assert (status, body["success"]) == (200, True)
    restored = _export(base)
    assert [path for path, _ in _leaves(defaults) if _at(restored, path) != _at(exported, path)] == []


def test_a_push_leaves_what_only_a_file_import_restores(live_server) -> None:
    server, base = live_server
    defaults = _export(base)
    _save_every_setting_changed(server.config_path, defaults)
    sent = _export(base)
    save_config(AppConfig(), server.config_path)
    before = _export(base)

    status, _ = _push(base, "/api/config/import", sent)

    assert status == 200
    after = _export(base)
    assert after["camera"] == sent["camera"]
    assert [path for path in _RESTORED_BY_A_FILE_ONLY if _at(after, path) != _at(before, path)] == []


# ---------------------------------------------------------------------------
# Auth hook: HX-Redirect for browser htmx requests, body-size cap, cookie
# ---------------------------------------------------------------------------


def test_auth_hx_request_returns_hx_redirect_header(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    req = urllib.request.Request(
        f"{base}/section/camera",
        headers={"HX-Request": "true"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
            hx_redirect = r.headers.get("HX-Redirect", "")
            body = r.read()
    except urllib.error.HTTPError as e:
        status = e.code
        hx_redirect = e.headers.get("HX-Redirect", "")
        body = e.read()

    # Empty body with HX-Redirect set to /login.
    assert status == 200 or status == 204
    assert hx_redirect == "/login"
    assert body in (b"", b"{}")


def test_auth_non_htmx_browser_redirects_to_login(pin_protected_server) -> None:
    """Plain GET without cookie or signature must 302 → /login for browser UX."""
    _, base, _ = pin_protected_server

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(f"{base}/", method="GET")
    try:
        resp = opener.open(req, timeout=5)
        location = resp.headers.get("Location", "")
        status = resp.status
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location", "")
        status = e.code

    assert status in (302, 303)
    assert "/login" in location


def test_auth_api_path_returns_401_not_redirect(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    req = urllib.request.Request(f"{base}/api/config", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code
    assert status == 401


def test_auth_assets_path_bypasses_auth(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    # Any asset path – the route serves static files; we just need to see
    # auth doesn't 401/redirect before the route runs. 404 is acceptable
    # because the requested asset may not exist; 401/302 is NOT.
    req = urllib.request.Request(
        f"{base}/assets/does-not-exist.css",
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code
    assert status not in (401, 302, 303)


@pytest.mark.parametrize("path", ["/section/diagnostics", "/section/diagnostics/alerts"])
def test_auth_status_needs_the_pin(pin_protected_server, path: str) -> None:
    """Station state (video source, errors, controller names) is not shown before login."""
    _, base, _ = pin_protected_server
    req = urllib.request.Request(f"{base}{path}", headers={"HX-Request": "true"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            hx_redirect = r.headers.get("HX-Redirect", "")
            body = r.read()
    except urllib.error.HTTPError as e:
        hx_redirect = e.headers.get("HX-Redirect", "")
        body = e.read()
    assert hx_redirect == "/login"
    assert b'class="stat-panel"' not in body


def test_auth_signed_request_over_declared_content_length_is_rejected(
    pin_protected_server,
    monkeypatch,
) -> None:
    """Body size cap must be enforced – oversize declarations are rejected."""
    _, base, pin = pin_protected_server
    # Shrink the cap to something we can exceed with a small payload.
    monkeypatch.setattr(peer_auth, "MAX_SIGNED_BODY_SIZE", 16)

    body = json.dumps({"pos_x": 2.5, "field": "x" * 32}).encode("utf-8")
    assert len(body) > 16
    timestamp, signature = peer_auth.sign(pin, "POST", "/api/config/camera", body)
    req = urllib.request.Request(
        f"{base}/api/config/camera",
        data=body,
        headers={
            "Content-Type": "application/json",
            peer_auth.TIMESTAMP_HEADER: str(timestamp),
            peer_auth.SIGNATURE_HEADER: signature,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code
    assert status == 413


def test_auth_cookie_authenticates_subsequent_requests(pin_protected_server) -> None:
    _, base, pin = pin_protected_server
    req = urllib.request.Request(
        f"{base}/login",
        data=urllib.parse.urlencode({"pin": pin}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_a, **_kw):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        resp = opener.open(req, timeout=5)
        set_cookies = resp.headers.get_all("Set-Cookie") or []
    except urllib.error.HTTPError as e:
        set_cookies = e.headers.get_all("Set-Cookie") or []

    auth_cookie = next(
        (c for c in set_cookies if c.startswith("_openfollow_auth=")),
        None,
    )
    assert auth_cookie is not None
    cookie_value = auth_cookie.split(";", 1)[0]  # e.g., _openfollow_auth=<encoded>

    # Reuse the cookie on a protected GET.
    req2 = urllib.request.Request(
        f"{base}/api/config",
        headers={"Cookie": cookie_value},
        method="GET",
    )
    with urllib.request.urlopen(req2, timeout=5) as r:
        assert r.status == 200
        json.loads(r.read().decode())  # valid JSON body


def _login_cookie(base: str, pin: str) -> str:
    """The ``name=value`` auth cookie a browser gets for logging in with ``pin``."""

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_a, **_kw):
            return None

    req = urllib.request.Request(
        f"{base}/login",
        data=urllib.parse.urlencode({"pin": pin}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        set_cookies = urllib.request.build_opener(_NoRedirect).open(req, timeout=5).headers.get_all("Set-Cookie")
    except urllib.error.HTTPError as e:
        set_cookies = e.headers.get_all("Set-Cookie")
    return next(c for c in set_cookies or [] if c.startswith("_openfollow_auth=")).split(";", 1)[0]


def _info_with_cookie(base: str, cookie: str) -> dict:
    req = urllib.request.Request(f"{base}/api/info", headers={"Cookie": cookie})
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.status == 200
        return json.loads(r.read().decode())


def test_a_restarted_openfollow_lets_the_logged_in_browser_ask_whether_it_is_back(pin_protected_server) -> None:
    """The cookie is signed with the PIN, not per process, so the new process answers the
    browser that asked the old one to restart, with a new instance."""
    server, base, pin = pin_protected_server
    cookie = _login_cookie(base, pin)
    before = _info_with_cookie(base, cookie)["instance"]
    assert before == server.instance_id
    with live_on_free_port(
        lambda port: ConfigWebServer(config_path=server.config_path, host="127.0.0.1", port=port)
    ) as (_restarted, restarted_base):
        assert _info_with_cookie(restarted_base, cookie)["instance"] not in ("", before)


def _changing_the_pin(base: str, path: str, pin: str, cookie: str = "") -> str:
    """Save ``pin`` through ``path``; the auth cookie the answer sets, or an empty string."""
    as_json = path.startswith("/api/")
    body = json.dumps({"web_pin": pin}) if as_json else urllib.parse.urlencode({"web_pin": pin})
    headers = {"Content-Type": "application/json" if as_json else "application/x-www-form-urlencoded"}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(f"{base}{path}", data=body.encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=5) as answer:
        set_cookies = answer.headers.get_all("Set-Cookie") or []
    return next((c.split(";", 1)[0] for c in set_cookies if c.startswith("_openfollow_auth=")), "")


@pytest.mark.parametrize("path", ["/section/general", "/api/config/general/broadcast"])
def test_the_browser_that_changes_the_pin_stays_logged_in(live_server, path: str) -> None:
    """The cookie is signed with the PIN, so the old one no longer counts: the next save would be lost."""
    server, base = live_server

    def status(cookie: str) -> int:
        req = urllib.request.Request(f"{base}/api/config/grid", headers={"Cookie": cookie})
        try:
            with urllib.request.urlopen(req, timeout=5) as answer:
                return answer.status
        except urllib.error.HTTPError as e:
            return e.code

    first = _changing_the_pin(base, path, "1234")
    assert load_config(server.config_path).web_pin == "1234"
    assert status(first) == 200
    second = _changing_the_pin(base, path, "5678", first)
    assert (status(second), status(first)) == (200, 401)
    # A save that leaves the PIN alone, or removes it, sets no cookie.
    assert _changing_the_pin(base, path, "5678", second) == ""
    assert _changing_the_pin(base, path, "", second) == ""
    assert load_config(server.config_path).web_pin == ""


@pytest.mark.parametrize("grace_s", [60.0, 0.0], ids=["just changed", "a while ago"])
def test_a_poll_that_crosses_a_pin_change_leaves_the_page_where_it_is(live_server, monkeypatch, grace_s) -> None:
    """It carries the old login, or none when the PIN is new, and must not send the page that changed it to /login."""
    monkeypatch.setattr("openfollow.web.routes._PIN_CHANGE_GRACE_S", grace_s)
    _server, base = live_server

    def polled(cookie: str, method: str = "GET") -> tuple[int, str]:
        req = urllib.request.Request(f"{base}/section/grid", headers={"HX-Request": "true", "Cookie": cookie})
        req.method = method
        with urllib.request.urlopen(req, timeout=5) as answer:
            return answer.status, answer.headers.get("HX-Redirect", "")

    to_login, crossed = (200, "/login"), (204, "")
    first = _changing_the_pin(base, "/section/general", "1234")
    assert polled("") == (crossed if grace_s else to_login)
    assert polled("", "POST") == to_login
    second = _changing_the_pin(base, "/section/general", "5678", first)
    assert polled(first) == (crossed if grace_s else to_login)
    assert polled("") == to_login
    assert polled(second)[0] == 200


def test_auth_invalid_signature_fails_closed(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    body = b'{"pos_x": 2.5}'
    # Valid-looking timestamp with a bogus signature.
    req = urllib.request.Request(
        f"{base}/api/config/camera",
        data=body,
        headers={
            "Content-Type": "application/json",
            peer_auth.TIMESTAMP_HEADER: str(int(time.time())),
            peer_auth.SIGNATURE_HEADER: "00" * 32,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
    except urllib.error.HTTPError as e:
        status = e.code
    assert status == 401


def test_post_general_ignores_removed_git_pull_fields(live_server, monkeypatch) -> None:
    """A crafted POST /section/general carrying the removed git-pull fields
    must be accepted without error and persist none of them – only the
    surviving .deb fields are honoured."""
    from openfollow.video import inputs as inputs_module

    monkeypatch.setattr(inputs_module, "get_available_input_ids", lambda: ["rtsp", "srt"])
    monkeypatch.setattr(inputs_module, "get_input_class", lambda _id: None)

    server, base = live_server
    cfg = load_config(server.config_path)

    status, _body = _post_form(
        base,
        "/section/general",
        {
            "psn_system_name": cfg.psn_system_name,
            "psn_mcast_ip": cfg.psn_mcast_ip,
            "web_port": str(cfg.web_port),
            "update_source_url": "git@evil.example.com:bad.git",
            "update_repo_branch": "attacker",
            "update_allowed_hosts": "evil.example.com",
            "update_service_name": "openfollow",
        },
    )
    assert status == 200

    after = load_config(server.config_path)
    assert not hasattr(after, "update_source_url")
    assert not hasattr(after, "update_repo_branch")
    assert not hasattr(after, "update_allowed_hosts")


def test_post_general_updates_github_repo_only_when_valid(live_server, monkeypatch) -> None:
    """POST /section/general with ``update_github_repo`` persists a valid
    ``owner/repo`` slug but ignores a malformed one (keeping the existing
    value), exercising both arms of the ``_is_valid_github_repo`` guard."""
    from openfollow.video import inputs as inputs_module

    monkeypatch.setattr(inputs_module, "get_available_input_ids", lambda: ["rtsp"])
    monkeypatch.setattr(inputs_module, "get_input_class", lambda _id: None)

    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.update_github_repo = "owner/old-repo"
    save_config(cfg, server.config_path)

    base_form = {
        "psn_system_name": cfg.psn_system_name,
        "psn_mcast_ip": cfg.psn_mcast_ip,
        "web_port": str(cfg.web_port),
    }

    # A valid slug replaces the stored value.
    status, _ = _post_form(base, "/section/general", {**base_form, "update_github_repo": "owner/new-repo"})
    assert status == 200
    assert load_config(server.config_path).update_github_repo == "owner/new-repo"

    # A malformed slug is rejected and the previous value is kept.
    status, _ = _post_form(base, "/section/general", {**base_form, "update_github_repo": "not a repo!"})
    assert status == 200
    assert load_config(server.config_path).update_github_repo == "owner/new-repo"


# ---------------------------------------------------------------------------
# Section / general / login / update lifecycle handlers
# ---------------------------------------------------------------------------


def test_login_page_redirects_when_no_pin_configured(live_server) -> None:
    _, base = live_server

    opener = _no_redirect_opener()
    try:
        with opener.open(f"{base}/login", timeout=5) as resp:
            status = resp.status
            location = resp.headers.get("Location", "")
    except urllib.error.HTTPError as e:
        status = e.code
        location = e.headers.get("Location", "")

    assert status in (302, 303)
    assert location.endswith("/")


def test_login_submit_redirects_when_no_pin_configured(live_server) -> None:
    _, base = live_server

    opener = _no_redirect_opener()
    req = urllib.request.Request(
        f"{base}/login",
        data=urllib.parse.urlencode({"pin": "anything"}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=5) as resp:
            status = resp.status
            location = resp.headers.get("Location", "")
    except urllib.error.HTTPError as e:
        status = e.code
        location = e.headers.get("Location", "")

    assert status in (302, 303)
    assert location.endswith("/")


# Any LAN client can send these; a station is never behind a proxy that sets them.
_FORGED_FORWARDED = {"X-Forwarded-Host": "attacker.example", "X-Forwarded-Proto": "https"}


def _redirect_with_forged_forwarded(
    base: str, method: str, path: str, form: dict | None = None, cookie: str = ""
) -> tuple[int, str]:
    """``(status, Location)`` of a request carrying attacker-set X-Forwarded-* headers."""
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    headers = dict(_FORGED_FORWARDED)
    if cookie:
        headers["Cookie"] = cookie
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with _no_redirect_opener().open(req, timeout=5) as resp:
            return resp.status, resp.headers.get("Location", "")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location", "")


@pytest.mark.parametrize(
    ("method", "path", "form", "expected"),
    [
        ("GET", "/", None, "/login"),
        ("POST", "/login", {"pin": "sekret"}, "/"),
    ],
)
def test_pin_redirects_ignore_forwarded_headers(pin_protected_server, method, path, form, expected) -> None:
    """An attacker-set X-Forwarded-Host / -Proto never reaches a Location header."""
    _, base, _ = pin_protected_server
    assert _redirect_with_forged_forwarded(base, method, path, form) == (303, expected)


def test_logout_redirect_ignores_forwarded_headers(pin_protected_server) -> None:
    _, base, pin = pin_protected_server
    cookie = _login_cookie(base, pin)
    assert _redirect_with_forged_forwarded(base, "POST", "/logout", {}, cookie) == (303, "/login")


@pytest.mark.parametrize(("method", "form"), [("GET", None), ("POST", {"pin": "anything"})])
def test_login_without_pin_redirect_ignores_forwarded_headers(live_server, method, form) -> None:
    _, base = live_server
    assert _redirect_with_forged_forwarded(base, method, "/login", form) == (303, "/")


def test_license_redirect_ignores_forwarded_headers(live_server, monkeypatch) -> None:
    import openfollow.web.routes as routes_module

    _, base = live_server
    monkeypatch.setattr(routes_module, "_license_file_path", lambda: None)
    assert _redirect_with_forged_forwarded(base, "GET", "/about/license.txt") == (
        303,
        "https://www.gnu.org/licenses/agpl-3.0.txt",
    )


def test_login_submit_renders_error_template_on_invalid_pin(pin_protected_server) -> None:
    _, base, _ = pin_protected_server

    status, body = _post_form(base, "/login", {"pin": "definitely-wrong"})

    assert status == 200
    # The template renders *something* indicating the PIN was rejected.
    # The exact wording is in the bundled template, not the route, so
    # asserting "incorrect"/"invalid" would couple to copy. Asserting the
    # form is re-rendered (still has the pin input) covers the branch.
    assert 'name="pin"' in body or "PIN" in body
    assert '<div class="notice error" role="alert">' in body


def test_repeated_wrong_pin_locks_out_with_retry_after(frozen_throttle_pin_server) -> None:
    _, base, _ = frozen_throttle_pin_server

    status1, _, _ = _post_form_full(base, "/login", {"pin": "wrong-1"})
    assert status1 == 200  # first failure renders template, no penalty yet

    status2, _, headers2 = _post_form_full(base, "/login", {"pin": "wrong-2"})
    assert status2 == 429
    # ``Retry-After`` is part of the 429 contract – without it a polite
    # client can't tell when to come back, defeating the UX rationale
    # for a graceful lockout vs a hard ban.
    assert "Retry-After" in headers2
    assert int(headers2["Retry-After"]) >= 1


def test_lockout_blocks_correct_pin_during_window(frozen_throttle_pin_server) -> None:
    """Even the correct PIN is rejected with 429 while the IP is locked
    out. Otherwise an attacker could probe whether their *guess* matches
    by timing the response – a 200 vs 429 split would leak whether they
    happened to guess right just before being locked out."""
    _, base, pin = frozen_throttle_pin_server

    _post_form_full(base, "/login", {"pin": "wrong-1"})
    status, _, _ = _post_form_full(base, "/login", {"pin": pin})

    assert status == 429


def test_successful_login_clears_lockout_counter(pin_protected_server) -> None:
    _, base, pin = pin_protected_server

    # Fail once, wait out the 1 s lockout, then succeed. The success is
    # a 303 to ``/`` which urllib would auto-follow into a 200 from the
    # protected index – so use a non-following opener to observe the
    # actual login response.
    _post_form_full(base, "/login", {"pin": "wrong"})
    time.sleep(1.1)
    opener = _no_redirect_opener()
    req = urllib.request.Request(
        f"{base}/login",
        data=urllib.parse.urlencode({"pin": pin}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=5) as r:
            status_ok = r.status
    except urllib.error.HTTPError as e:
        status_ok = e.code
    assert status_ok in (302, 303)

    # Fresh sequence: first failure renders template (counter = 1).
    status1, _, _ = _post_form_full(base, "/login", {"pin": "wrong-again"})
    assert status1 == 200
    # Second failure is the one that triggers 429 – same as the first
    # test. If the success had failed to clear history, we'd be deep in
    # the curve and the second wrong attempt would lock for >1 s.
    _, _, headers2 = _post_form_full(base, "/login", {"pin": "wrong-again-2"})
    assert int(headers2["Retry-After"]) <= 2


def _signed_post_full(
    base: str,
    path: str,
    body_bytes: bytes,
    *,
    signature: str,
    timestamp: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    """Send a signed POST with a caller-supplied signature/timestamp pair.

    Lets tests forge invalid signatures to exercise the throttle's
    peer-auth-failure path without the cooperation of ``peer_auth.sign``.
    """
    req = urllib.request.Request(
        f"{base}{path}",
        data=body_bytes,
        headers={
            "Content-Type": "application/json",
            peer_auth.TIMESTAMP_HEADER: timestamp,
            peer_auth.SIGNATURE_HEADER: signature,
            **(headers or {}),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers.items())
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items())


def test_peer_auth_signature_failure_locks_out(frozen_throttle_pin_server) -> None:
    """Peer-auth signature path is subject to rate-limit throttle like login."""
    _, base, _ = frozen_throttle_pin_server

    body = b'{"pos_x": 1.0}'
    bogus_sig = "0" * 64  # SHA-256 hex length, but never a valid HMAC

    # Use a current timestamp so we trip the signature-mismatch path,
    # not the timestamp-window-exceeded path.
    ts = str(int(time.time()))

    status1, _ = _signed_post_full(
        base,
        "/api/config/camera",
        body,
        signature=bogus_sig,
        timestamp=ts,
    )
    assert status1 == 401  # first bogus signature → 401, throttle armed

    status2, headers2 = _signed_post_full(
        base,
        "/api/config/camera",
        body,
        signature=bogus_sig,
        timestamp=ts,
    )
    assert status2 == 429
    assert "Retry-After" in headers2


def test_a_forwarded_for_header_does_not_escape_the_login_lockout(frozen_throttle_pin_server) -> None:
    """The lockout follows the connection: any client can set X-Forwarded-For."""
    _, base, _ = frozen_throttle_pin_server

    status1, _, _ = _post_form_full(base, "/login", {"pin": "wrong-1"}, headers={"X-Forwarded-For": "203.0.113.1"})
    assert status1 == 200
    status2, _, _ = _post_form_full(base, "/login", {"pin": "wrong-2"}, headers={"X-Forwarded-For": "203.0.113.2"})
    assert status2 == 429


def test_a_forwarded_for_header_does_not_escape_the_peer_lockout(frozen_throttle_pin_server) -> None:
    _, base, _ = frozen_throttle_pin_server
    body = b'{"pos_x": 1.0}'
    ts = "0"  # any rejected signature counts as a failure, a stale one included

    status1, _ = _signed_post_full(
        base, "/api/config/camera", body, signature="0" * 64, timestamp=ts, headers={"X-Forwarded-For": "203.0.113.1"}
    )
    assert status1 == 401
    status2, _ = _signed_post_full(
        base, "/api/config/camera", body, signature="0" * 64, timestamp=ts, headers={"X-Forwarded-For": "203.0.113.2"}
    )
    assert status2 == 429


def _embedded_browser_page(base: str, path: str = "/", headers: dict[str, str] | None = None) -> str:
    ua = {"User-Agent": f"Mozilla/5.0 AppleWebKit/605.1.15 {APPLICATION_NAME}/0.5.1"}
    req = urllib.request.Request(f"{base}{path}", headers={**ua, **(headers or {})})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.read().decode()


def test_a_forwarded_for_header_does_not_decide_the_on_device_footer(live_server) -> None:
    """The embedded browser is recognised by its loopback connection, whatever a header says."""
    _, base = live_server
    body = _embedded_browser_page(base, headers={"X-Forwarded-For": "198.51.100.7"})
    assert '<footer class="on-device-footer">' in body


def test_another_browser_on_the_station_gets_no_on_device_footer(live_server) -> None:
    """A Mac's own browser reaches the web UI over loopback too, and cannot close the embedded browser."""
    _, base = live_server
    safari = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.6 Safari/605.1.15"
    req = urllib.request.Request(f"{base}/", headers={"User-Agent": safari})
    with urllib.request.urlopen(req, timeout=5) as resp:
        body = resp.read().decode()
    assert '<footer class="on-device-footer">' not in body
    assert "closes the embedded browser" not in body


def test_the_on_device_footer_names_the_controller_button_and_esc(live_server) -> None:
    """Both ways to close the embedded browser: the mapped cancel button on a controller, Esc on a keyboard."""
    _, base = live_server
    body = _embedded_browser_page(base)
    footer = body[body.index('<footer class="on-device-footer">') :]
    footer = footer[: footer.index("</footer>")]
    assert "<kbd>B</kbd> on a controller or <kbd>Esc</kbd> on a keyboard closes the embedded browser" in footer


def test_the_on_device_footer_draws_the_cancel_buttons_symbol(live_server) -> None:
    server, base = live_server
    _post_form(base, "/section/gamepad", {"enabled": "true", "deadzone": "0.15", "button_name_style": "playstation"})
    body = _embedded_browser_page(base)
    footer = body[body.index('<footer class="on-device-footer">') :]
    footer = footer[: footer.index("</footer>")]
    kbd = footer[footer.index("<kbd>") : footer.index("</kbd>")]
    assert '<svg class="btn-symbol-icon"' in kbd
    assert '<span class="visually-hidden">Circle</span>' in kbd


def test_logout_clears_cookie_and_redirects_to_login(live_server) -> None:
    """POST /logout deletes the auth cookie and 303s to /login. Even on a
    PIN-less server the route must exist and behave. ``delete_cookie``
    works by emitting a Set-Cookie with an expired Max-Age/Expires –
    asserting on cookie *name* alone wouldn't catch a regression where
    the route stopped emitting the expiry."""
    _, base = live_server

    opener = _no_redirect_opener()
    req = urllib.request.Request(f"{base}/logout", data=b"", method="POST")
    try:
        with opener.open(req, timeout=5) as resp:
            status = resp.status
            location = resp.headers.get("Location", "")
            set_cookies = resp.headers.get_all("Set-Cookie") or []
    except urllib.error.HTTPError as e:
        status = e.code
        location = e.headers.get("Location", "")
        set_cookies = e.headers.get_all("Set-Cookie") or []

    assert status in (302, 303)
    assert location.endswith("/login")

    auth_cookies = [c for c in set_cookies if "_openfollow_auth=" in c]
    assert auth_cookies, "logout must emit a Set-Cookie for _openfollow_auth"
    # An expired cookie is the actual deletion signal – ``Max-Age=0``,
    # negative Max-Age, or an ``Expires=`` date in the past. A regression
    # that drops the expiry would still produce a Set-Cookie header but
    # leave the cookie alive on the browser.
    assert any("max-age=0" in c.lower() or "max-age=-" in c.lower() or "expires=" in c.lower() for c in auth_cookies)


@pytest.mark.parametrize(
    ("path", "section_id"),
    [
        ("/section/general", 'id="general-network-section"'),
        ("/section/video_source", 'id="video-source-section"'),
        ("/section/psn", 'id="psn-section"'),
    ],
)
def test_a_section_save_never_restarts(live_server, path: str, section_id: str) -> None:
    """Restarting is the Restart buttons' own step; a save only saves."""
    server, base = live_server
    status, body = _post_form(base, path, {})
    assert status == 200
    assert section_id in body
    assert server.check_restart_requested() is False


def test_update_video_source_post_renders_video_source_partial(live_server) -> None:
    """A form POST saves and re-renders the video source partial.
    Asserts on stable IDs to catch regressions in partial rendering."""
    server, base = live_server
    status, body = _post_form(
        base,
        "/section/video_source",
        {"video_source_type": "rtsp"},
    )
    assert status == 200
    assert 'id="video-source-section"' in body
    assert 'id="general-network-section"' not in body
    assert 'id="general-software-update-section"' not in body

    saved = load_config(server.config_path)
    assert saved.video_source_type == "rtsp"


@pytest.mark.parametrize(
    ("form", "announced"),
    [
        ({"rtsp_orientation": "rotate_180"}, "rotate_180"),
        ({"rtsp_orientation": "normal"}, None),
        ({"srt_orientation": "rotate_180"}, None),
        ({"video_source_type": "srt", "srt_orientation": "mirror_vertical"}, "mirror_vertical"),
        ({"video_source_type": "testpattern"}, None),
    ],
    ids=["turned", "kept", "another-input", "switched-and-turned", "no-orientation"],
)
def test_a_save_that_turns_the_picture_tells_the_page(live_server, form: dict, announced: str | None) -> None:
    """The mask editor holds the masks as they were before the save turned them."""
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.video_source_type = "rtsp"
    save_config(cfg, server.config_path)
    status, _body, headers = _post_form_full(base, "/section/video_source", form)
    assert status == 200
    expected = json.dumps({"picture-orientation-changed": announced}) if announced else None
    assert headers.get("Hx-Trigger") == expected


def test_the_camera_box_reloads_when_the_picture_was_turned(live_server) -> None:
    """The save cleared the calibration the box shows."""
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.video_source_type = "rtsp"
    cfg.camera.calibration_mode = "simple"
    cfg.camera.calibration_marks = [CalibrationMarkConfig(id=1, name="Corner 1", x=0.0, y=0.0, z=0.0)]
    save_config(cfg, server.config_path)
    box = _get(base, "/section/camera")[1]
    assert "<dd>Simple</dd>" in box
    form = box[box.index('<form id="camera-section"') :].split(">", 1)[0]
    assert 'hx-get="/section/camera"' in form
    assert 'hx-trigger="picture-orientation-changed from:body"' in form
    _post_form_full(base, "/section/video_source", {"rtsp_orientation": "rotate_180"})
    assert "<dd>Simple</dd>" not in _get(base, "/section/camera")[1]


class _LookupsStarted:
    """A resolver that records each lookup started and has answered none."""

    def __init__(self) -> None:
        self.started: list[str] = []

    def prefetch(self, host: str) -> None:
        self.started.append(host)

    def lookup(self, host: str, wait_s: float) -> Any:
        from openfollow.net_utils import HostLookup

        return HostLookup("pending")

    def cached(self, host: str) -> tuple[str, ...]:
        return ()


@pytest.mark.parametrize(("pin", "started"), [("eth1", ["camera.example"]), ("", [])], ids=["pinned", "unpinned"])
def test_saving_a_source_starts_the_lookup_its_pin_check_reads(
    live_server, monkeypatch: pytest.MonkeyPatch, pin: str, started: list[str]
) -> None:
    """The name resolves before the saved source is applied, so its first build reads the answer."""
    from openfollow.video.inputs import _pin

    resolver = _LookupsStarted()
    monkeypatch.setattr(_pin, "_resolver", resolver)
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.psn_source_iface = ""
    cfg.video_input_iface = pin
    save_config(cfg, server.config_path)

    status, _body = _post_form(
        base, "/section/video_source", {"video_source_type": "rtsp", "rtsp_url": "rtsp://camera.example:554/stream"}
    )

    assert status == 200
    assert resolver.started == started


@pytest.mark.parametrize(("pin", "started"), [("eth1", ["camera.example"]), ("", [])], ids=["pinned", "unpinned"])
def test_pinning_the_video_input_starts_the_lookup_its_pin_check_reads(
    live_server, monkeypatch: pytest.MonkeyPatch, pin: str, started: list[str]
) -> None:
    """A pin saved in the Assignment panel resolves its camera before the input is rebuilt under it."""
    from openfollow.video.inputs import _pin
    from openfollow.web import routes as routes_module

    resolver = _LookupsStarted()
    monkeypatch.setattr(_pin, "_resolver", resolver)
    # The panel's own Address column asks the shared resolver; it must not reach the network.
    monkeypatch.setattr(routes_module, "HOST_RESOLVER", _LookupsStarted())
    _patch_ifaces(monkeypatch, {"eth0": "192.0.2.10", "eth1": "198.51.100.10"})
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.psn_source_iface = ""
    cfg.video_source_type = "rtsp"
    cfg.rtsp_url = "rtsp://camera.example:554/stream"
    save_config(cfg, server.config_path)

    status, _body = _post_form(base, "/section/interface_assignment", {"video_input_iface": pin})

    assert status == 200
    assert load_config(server.config_path).video_input_iface == pin
    assert resolver.started == started


def test_a_pin_saved_for_an_unregistered_source_type_starts_no_lookup(
    live_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openfollow.video.inputs import _pin

    resolver = _LookupsStarted()
    monkeypatch.setattr(_pin, "_resolver", resolver)
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.network_mode = "advanced"
    cfg.video_source_type = "not-an-input"
    save_config(cfg, server.config_path)

    status, _body = _post_form(base, "/section/interface_assignment", {"video_input_iface": "eth1"})

    assert status == 200
    assert resolver.started == []


def test_deb_update_dispatches_request(live_server, monkeypatch) -> None:
    """POST /section/general/deb-update queues a deb update when idle."""
    from openfollow.web import server as server_module

    server, base = live_server
    captured: dict = {}

    def _fake_request_deb_update(self, service_name):
        captured["service_name"] = service_name
        return True

    monkeypatch.setattr(
        server_module.ConfigWebServer,
        "request_deb_update",
        _fake_request_deb_update,
    )

    status, body = _post_form(base, "/section/general/deb-update", {})
    assert status == 200
    assert captured["service_name"] == "openfollow"


def test_deb_update_falls_back_to_default_when_service_name_invalid(live_server, monkeypatch) -> None:
    """An invalid update_service_name in config must not block the update –
    the route falls back to 'openfollow' so the button always works."""
    from openfollow.web import server as server_module

    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.update_service_name = "--no-block"
    save_config(cfg, server.config_path)

    captured: dict = {}

    def _fake_request_deb_update(self, service_name):
        captured["service_name"] = service_name
        return True

    monkeypatch.setattr(
        server_module.ConfigWebServer,
        "request_deb_update",
        _fake_request_deb_update,
    )

    status, body = _post_form(base, "/section/general/deb-update", {})
    assert status == 200
    assert captured.get("service_name") == "openfollow"


def test_deb_update_reports_when_already_running(live_server, monkeypatch) -> None:
    """request_deb_update returns False when another update is in flight;
    the route must surface an 'already running' message."""
    from openfollow.web import server as server_module

    server, base = live_server
    monkeypatch.setattr(
        server_module.ConfigWebServer,
        "request_deb_update",
        lambda *_a, **_kw: False,
    )

    status, body = _post_form(base, "/section/general/deb-update", {})
    assert status == 200
    assert "already running" in body


def test_an_update_asked_for_while_a_restart_is_pending_is_refused_and_says_why(live_server) -> None:
    server, base = live_server
    server._command_queue.request_restart()
    status, body = _post_form(base, "/section/general/deb-update", {})
    assert status == 200
    assert json.loads(body) == {"ok": False, "error": "OpenFollow is restarting. Start the update once it is back."}
    assert server._command_queue.get_update_status()["state"] == "idle"


def test_deb_update_check_returns_json_available(live_server, monkeypatch) -> None:
    """GET /section/general/deb-update/check returns JSON the General-tab
    modal uses to decide whether to offer the install."""
    import openfollow.runtime.deb_update as deb_update_mod

    _, base = live_server
    monkeypatch.setattr(
        deb_update_mod,
        "_fetch_latest_release",
        lambda repo, **kw: {"tag_name": "v99.0.0", "assets": []},
    )
    status, body = _get_json(base, "/section/general/deb-update/check")
    assert status == 200
    assert body["ok"] is True
    assert body["available"] is True
    assert body["latest"] == "99.0.0"


_SAVED_UPDATE_SOURCE = AppConfig(update_github_repo="stage-crew/openfollow", update_include_prereleases=True)


def _check_asks_for(base: str, monkeypatch) -> tuple[str, bool]:
    import openfollow.runtime.deb_update as deb_update_mod

    asked: list[tuple[str, bool]] = []

    def _fetch(repo, *, include_prereleases=False):
        asked.append((repo, include_prereleases))
        return {"tag_name": "v0.0.1", "assets": []}

    monkeypatch.setattr(deb_update_mod, "_fetch_latest_release", _fetch)
    # A pre-release build always asks for pre-releases.
    monkeypatch.setattr(openfollow, "__version__", "1.0.0")
    status, body = _get_json(base, "/section/general/deb-update/check")
    assert (status, body["ok"]) == (200, True)
    return asked[0]


def test_deb_update_check_asks_for_what_the_station_started_with(tmp_path, monkeypatch) -> None:
    """A saved change (an import) waits for the next start, as it does for the installer."""
    for beacon in (discovery_module.BeaconSender, discovery_module.BeaconReceiver):
        monkeypatch.setattr(beacon, "start", lambda self: None)
        monkeypatch.setattr(beacon, "stop", lambda self: None)
    config_path = tmp_path / "config.toml"
    save_config(_SAVED_UPDATE_SOURCE, str(config_path))
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="TestSystem",
            update_source_provider=lambda: ("openfollowapp/openfollow", False),
        )
    ) as (_, base):
        assert _check_asks_for(base, monkeypatch) == ("openfollowapp/openfollow", False)


def test_deb_update_check_unwired_asks_for_the_saved_settings(live_server, monkeypatch) -> None:
    server, base = live_server
    save_config(_SAVED_UPDATE_SOURCE, server.config_path)

    assert _check_asks_for(base, monkeypatch) == ("stage-crew/openfollow", True)


def test_deb_update_check_surfaces_error_as_json(live_server, monkeypatch) -> None:
    """A network/API failure during check returns ok=False with the error
    message rather than a 500 – the modal shows it as feedback."""
    import openfollow.runtime.deb_update as deb_update_mod

    _, base = live_server

    def _raise(repo, **kw):
        raise RuntimeError("GitHub unreachable")

    monkeypatch.setattr(deb_update_mod, "_fetch_latest_release", _raise)
    status, body = _get_json(base, "/section/general/deb-update/check")
    assert status == 200
    assert body["ok"] is False
    assert "GitHub unreachable" in body["error"]


# ---------------------------------------------------------------------------
# Offline upload install – POST /section/general/deb-upload
# ---------------------------------------------------------------------------


def _post_upload(
    base: str,
    path: str,
    *,
    filename: str | None = "openfollow_0.2.4_arm64.ofupdate",
    content: bytes = b"FAKEBUNDLE",
) -> tuple[int, dict]:
    """POST a file as the raw request body and parse the JSON reply.

    The route reads the filename from a ``?filename=`` query param and streams
    the body straight to disk (no multipart). ``filename=None`` omits the param
    (covers the 'No file selected' branch)."""
    url = f"{base}{path}"
    if filename is not None:
        url += f"?filename={urllib.parse.quote(filename)}"
    req = urllib.request.Request(
        url,
        data=content,
        headers={"Content-Type": "application/octet-stream"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def test_deb_upload_rejects_when_no_file(live_server) -> None:
    _, base = live_server
    status, body = _post_upload(base, "/section/general/deb-upload", filename=None)
    assert status == 200
    assert body["ok"] is False
    assert "No file" in body["error"]


def test_deb_upload_rejects_unsupported_extension(live_server) -> None:
    _, base = live_server
    status, body = _post_upload(base, "/section/general/deb-upload", filename="evil.exe")
    assert status == 200
    assert body["ok"] is False
    assert "Unsupported file type" in body["error"]


def test_deb_upload_rejects_raw_deb(live_server) -> None:
    # A bare .deb (no signature wrapper) is no longer installable – only the
    # signed .ofupdate bundle is accepted.
    _, base = live_server
    status, body = _post_upload(base, "/section/general/deb-upload", filename="openfollow_0.2.4_arm64.deb")
    assert status == 200
    assert body["ok"] is False
    assert "Unsupported file type" in body["error"]


def test_deb_upload_rejects_oversized_body(live_server, monkeypatch) -> None:
    import openfollow.web.routes as routes_mod

    _, base = live_server
    monkeypatch.setattr(routes_mod, "_MAX_UPLOAD_BYTES", 4)  # smaller than our body
    status, body = _post_upload(base, "/section/general/deb-upload", content=b"way too big")
    assert status == 200
    assert body["ok"] is False
    assert "too large" in body["error"]


def test_deb_upload_rejects_empty_body(live_server) -> None:
    _, base = live_server
    status, body = _post_upload(base, "/section/general/deb-upload", content=b"")
    assert status == 200
    assert body["ok"] is False
    assert "Empty" in body["error"]


def test_deb_upload_plain_deb_stages_and_queues(live_server, monkeypatch) -> None:
    """A valid bundle is staged under the temp prefix, verified, and queued;
    a newer version is not flagged as a downgrade."""
    import openfollow.runtime.deb_update as deb_update_mod
    from openfollow.web import server as server_module

    server, base = live_server
    captured: dict = {}

    monkeypatch.setattr(
        deb_update_mod,
        "verify_and_extract_bundle",
        lambda bundle, staging: bundle + ".d/openfollow_0.2.4_arm64.deb",
    )
    monkeypatch.setattr(
        deb_update_mod,
        "validate_uploaded_deb",
        lambda path, arch: {"Package": "openfollow", "Version": "99.0.0", "Architecture": arch},
    )

    def _fake_queue(self, service_name, *, deb_path=None):
        captured["service_name"] = service_name
        captured["deb_path"] = deb_path
        return True

    monkeypatch.setattr(server_module.ConfigWebServer, "request_local_update", _fake_queue)

    status, body = _post_upload(base, "/section/general/deb-upload")
    assert status == 200
    assert body["ok"] is True
    assert body["version"] == "99.0.0"
    assert body["downgrade"] is False
    # Staged under the temp prefix so the existing sudoers rule applies.
    assert captured["deb_path"].startswith("/tmp/openfollow-update-")
    # Cleanup the staged file (the worker would normally do this).
    try:
        os.unlink(captured["deb_path"])
    except OSError:
        pass


def test_deb_upload_flags_downgrade(live_server, monkeypatch) -> None:
    import openfollow
    import openfollow.runtime.deb_update as deb_update_mod
    from openfollow.web import server as server_module

    _, base = live_server
    # Pin the installed version so the comparison is independent of the
    # dev/CI version stamp.
    monkeypatch.setattr(openfollow, "__version__", "9.9.9")
    monkeypatch.setattr(
        deb_update_mod,
        "verify_and_extract_bundle",
        lambda bundle, staging: bundle + ".d/openfollow_0.0.1_arm64.deb",
    )
    monkeypatch.setattr(
        deb_update_mod,
        "validate_uploaded_deb",
        lambda path, arch: {"Package": "openfollow", "Version": "0.0.1", "Architecture": arch},
    )
    staged: dict = {}

    def _fake_queue(self, service_name, *, deb_path=None):
        staged["deb_path"] = deb_path
        return True

    monkeypatch.setattr(server_module.ConfigWebServer, "request_local_update", _fake_queue)

    status, body = _post_upload(base, "/section/general/deb-upload")
    assert status == 200
    assert body["ok"] is True
    assert body["downgrade"] is True
    try:
        os.unlink(staged["deb_path"])
    except (OSError, KeyError):
        pass


def test_deb_upload_invalid_deb_returns_error(live_server, monkeypatch) -> None:
    import openfollow.runtime.deb_update as deb_update_mod

    _, base = live_server

    def _bad(path, arch):
        raise RuntimeError("Uploaded package is 'vlc', expected 'openfollow'.")

    monkeypatch.setattr(
        deb_update_mod,
        "verify_and_extract_bundle",
        lambda bundle, staging: bundle + ".d/openfollow_0.2.4_arm64.deb",
    )
    monkeypatch.setattr(deb_update_mod, "validate_uploaded_deb", _bad)
    status, body = _post_upload(base, "/section/general/deb-upload")
    assert status == 200
    assert body["ok"] is False
    assert "expected 'openfollow'" in body["error"]


def test_deb_upload_reports_when_already_running(live_server, monkeypatch) -> None:
    import openfollow.runtime.deb_update as deb_update_mod
    from openfollow.web import server as server_module

    _, base = live_server
    monkeypatch.setattr(
        deb_update_mod,
        "verify_and_extract_bundle",
        lambda bundle, staging: bundle + ".d/openfollow_0.2.4_arm64.deb",
    )
    monkeypatch.setattr(
        deb_update_mod,
        "validate_uploaded_deb",
        lambda path, arch: {"Package": "openfollow", "Version": "99.0.0", "Architecture": arch},
    )
    monkeypatch.setattr(server_module.ConfigWebServer, "request_local_update", lambda *a, **kw: False)
    status, body = _post_upload(base, "/section/general/deb-upload")
    assert status == 200
    assert body["ok"] is False
    assert "already running" in body["error"]


def test_an_upload_while_a_restart_is_pending_is_refused_and_says_why(live_server, monkeypatch) -> None:
    import openfollow.runtime.deb_update as deb_update_mod

    server, base = live_server
    monkeypatch.setattr(
        deb_update_mod,
        "verify_and_extract_bundle",
        lambda bundle, staging: bundle + ".d/openfollow_0.2.4_arm64.deb",
    )
    monkeypatch.setattr(
        deb_update_mod,
        "validate_uploaded_deb",
        lambda path, arch: {"Package": "openfollow", "Version": "99.0.0", "Architecture": arch},
    )
    server._command_queue.request_restart()
    status, body = _post_upload(base, "/section/general/deb-upload")
    assert status == 200
    assert body == {"ok": False, "error": "OpenFollow is restarting. Start the update once it is back."}
    assert server._command_queue.get_update_status()["state"] == "idle"


def test_deb_upload_falls_back_to_default_service_name(live_server, monkeypatch) -> None:
    """An invalid update_service_name in config must not block the upload –
    the route falls back to 'openfollow' (mirrors the online updater)."""
    import openfollow.runtime.deb_update as deb_update_mod
    from openfollow.web import server as server_module

    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.update_service_name = "--no-block"
    save_config(cfg, server.config_path)

    captured: dict = {}
    monkeypatch.setattr(
        deb_update_mod,
        "verify_and_extract_bundle",
        lambda bundle, staging: bundle + ".d/openfollow_0.2.4_arm64.deb",
    )
    monkeypatch.setattr(
        deb_update_mod,
        "validate_uploaded_deb",
        lambda path, arch: {"Package": "openfollow", "Version": "99.0.0", "Architecture": arch},
    )

    def _fake_queue(self, service_name, *, deb_path=None):
        captured["service_name"] = service_name
        captured["deb_path"] = deb_path
        return True

    monkeypatch.setattr(server_module.ConfigWebServer, "request_local_update", _fake_queue)

    status, body = _post_upload(base, "/section/general/deb-upload")
    assert status == 200
    assert body["ok"] is True
    assert captured["service_name"] == "openfollow"
    try:
        os.unlink(captured["deb_path"])
    except (OSError, KeyError):
        pass


def test_update_psn_persists_and_renders_partial(live_server) -> None:
    """Form POST to /section/psn updates the PSN transport fields and
    re-renders the partial – exercises the dedicated PSN update route
    (separate from /section/general which also accepts those keys)."""
    server, base = live_server
    status, body = _post_form(
        base,
        "/section/psn",
        {
            "psn_system_name": "PSN-A",
            "psn_mcast_ip": "236.10.10.20",
            "psn_source_iface": "  eth0  ",
        },
    )
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.psn_system_name == "PSN-A"
    assert saved.psn_mcast_ip == "236.10.10.20"
    assert saved.psn_source_iface == "eth0"


def test_psn_section_renders_source_advisory_when_pin_missed(
    tmp_path,
    monkeypatch,
) -> None:
    """When pinned interface is unavailable, PSN section renders advisory banner with auto-detected IP."""
    banner = "Pinned network interface 'wlan0_gone' is not available. Using auto-detected 192.168.178.61."
    server, base = _live_server_with_zone_providers(
        tmp_path,
        monkeypatch,
        psn_source_advisory_provider=lambda: {
            "status": "primary",
            "banner": banner,
            "resolved_ip": "192.168.178.61",
        },
    )
    try:
        status, body = _get(base, "/section/psn")
        assert status == 200
        # Assert on a quote-free slice – bottle HTML-escapes the
        # apostrophes around the iface name (``&#039;``) in the live body.
        assert "is not available. Using auto-detected 192.168.178.61." in body
        assert 'class="notice warning"' in body
    finally:
        server.stop()


def test_psn_section_no_advisory_when_pin_honoured(live_server) -> None:
    server, base = live_server
    status, body = _get(base, "/section/psn")
    assert status == 200
    assert "is not available" not in body


def test_get_psn_source_advisory_empty_without_provider(tmp_path) -> None:
    """No provider wired (tests / dev hosts) → all-empty advisory so the
    PSN partial renders no banner."""
    server = ConfigWebServer(config_path=str(tmp_path / "config.toml"))
    assert server.get_psn_source_advisory() == {
        "status": "",
        "banner": "",
        "resolved_ip": "",
    }


def test_latest_mouse3d_button_uses_provider(tmp_path) -> None:
    """The 3D Mouse Detect bridge returns the live handler's held button."""
    server = ConfigWebServer(
        config_path=str(tmp_path / "config.toml"),
        mouse3d_button_provider=lambda: 2,
    )
    assert server.latest_mouse3d_button() == 2


def test_latest_mouse3d_button_none_without_provider(tmp_path) -> None:
    server = ConfigWebServer(config_path=str(tmp_path / "config.toml"))
    assert server.latest_mouse3d_button() is None


def test_section_mouse3d_detect_route_returns_json(live_server) -> None:
    _server, base = live_server
    with urllib.request.urlopen(f"{base}/section/mouse3d/detect", timeout=5) as r:
        status, body = r.status, r.read().decode()
        # Live per-click data must not be served from a browser/proxy cache.
        cache_control = r.headers.get("Cache-Control")
    assert status == 200
    assert cache_control == "no-store"
    # No provider wired in the live server -> button is null.
    assert json.loads(body) == {"button": None}


def test_section_mouse3d_post_saves(live_server) -> None:
    _server, base = live_server
    data = urllib.parse.urlencode({"enabled": "on", "curve": "linear", "sens_pan_x": "2.0"}).encode()
    req = urllib.request.Request(
        f"{base}/section/mouse3d",
        data=data,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        status, body = r.status, r.read().decode()
    assert status == 200
    assert "3D Mouse Input" in body  # the re-rendered partial


def test_get_psn_source_advisory_swallows_provider_error(tmp_path) -> None:

    def boom() -> dict:
        raise RuntimeError("app gone")

    server = ConfigWebServer(
        config_path=str(tmp_path / "config.toml"),
        psn_source_advisory_provider=boom,
    )
    assert server.get_psn_source_advisory() == {
        "status": "",
        "banner": "",
        "resolved_ip": "",
    }


def test_start_button_detection_calls_command_queue(live_server, monkeypatch) -> None:
    """The wizard kick-off endpoint forwards to ``request_button_detection``
    on the server and re-renders the gamepad partial with
    ``detection_started=True``. Spy on the request method so a regression
    that drops the call would fail the test, and assert on the stable
    "Wizard running on app display" template token that only renders
    when ``detection_started`` is set."""
    server, base = live_server

    request_calls: list[bool] = []
    monkeypatch.setattr(
        server,
        "request_button_detection",
        lambda: request_calls.append(True),
    )

    status, body = _post_form(base, "/section/gamepad/detect-buttons", {})
    assert status == 200
    assert request_calls == [True]
    # Stable template token gated on ``detection_started=True``.
    assert "Wizard running on app display" in body


def test_cancel_button_detection_calls_command_queue(live_server, monkeypatch) -> None:
    """Cancel endpoint forwards to cancel_button_detection and re-renders the gamepad partial."""
    server, base = live_server

    cancel_calls: list[bool] = []
    monkeypatch.setattr(
        server,
        "cancel_button_detection",
        lambda: cancel_calls.append(True),
    )
    # The re-render reads the live active flag; force it on so the
    # response still carries the in-progress status + Cancel button
    # (the cancel is async – drained on the next main-loop tick).
    monkeypatch.setattr(server, "is_button_detection_active", lambda: True)

    status, body = _post_form(
        base,
        "/section/gamepad/cancel-button-detection",
        {},
    )
    assert status == 200
    assert cancel_calls == [True]
    assert "Cancel wizard" in body


def test_update_otp_output_post_renders_partial(live_server) -> None:
    server, base = live_server
    status, body = _post_form(
        base,
        "/section/otp_output",
        {"enabled": "on", "port": "5570"},
    )
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.otp_output.enabled is True
    assert saved.otp_output.port == 5570


def test_update_rttrpm_output_post_renders_partial(live_server) -> None:
    """RTTrPM output partial route – same bool-fields contract as OTP."""
    server, base = live_server
    status, body = _post_form(
        base,
        "/section/rttrpm_output",
        {"enabled": "on", "fps": "30"},
    )
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.rttrpm_output.enabled is True
    assert saved.rttrpm_output.fps == 30


def test_update_trigger_zones_post_renders_partial(live_server) -> None:
    server, base = live_server
    status, _ = _post_form(
        base,
        "/section/trigger_zones",
        {"enabled": "on", "debounce_ms": "150"},
    )
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.trigger_zones.enabled is True
    # ``show_overlay`` was not in the form, so the bool-fields treatment
    # must clear it to False rather than leave it stale.
    assert saved.trigger_zones.show_overlay is False
    assert saved.trigger_zones.debounce_ms == 150


@pytest.mark.parametrize(
    ("form", "highlight"), [({"highlight_occupied": "on"}, True), ({}, False)], ids=["ticked", "cleared"]
)
def test_the_occupied_highlight_saves_from_the_trigger_zones_form(live_server, form: dict, highlight: bool) -> None:
    server, base = live_server
    status, body = _post_form(base, "/section/trigger_zones", form)
    assert status == 200
    assert load_config(server.config_path).trigger_zones.highlight_occupied is highlight
    box = body[body.index('id="trigger-zones-highlight-occupied"') :].split(">", 1)[0]
    assert ("checked" in box) is highlight


@pytest.mark.parametrize("raw", ["abc", "", "2"])
def test_a_crafted_occupied_highlight_saves_as_ticked(live_server, raw: str) -> None:
    # A checkbox sent at all is ticked, whatever its value.
    server, base = live_server
    status, _ = _post_form(base, "/section/trigger_zones", {"highlight_occupied": raw})
    assert status == 200
    assert load_config(server.config_path).trigger_zones.highlight_occupied is True


def test_osc_destinations_crud_round_trip(live_server) -> None:
    """Add → save → duplicate → delete a destination through the web routes."""
    server, base = live_server

    # Add: a fresh destination lands on top of the seeded "Default".
    status, body = _post_form(base, "/section/osc_destinations/add", {})
    assert status == 200
    cfg = load_config(server.config_path)
    assert len(cfg.osc_destinations.destinations) == 2
    new_id = cfg.osc_destinations.destinations[-1].id

    # Save: edit the new destination's connection.
    status, _ = _post_form(
        base,
        f"/section/osc_destination/{new_id}",
        {"name": "Console", "host": "10.0.0.9", "port": "9001", "protocol": "tcp", "framing": "slip"},
    )
    assert status == 200
    saved = load_config(server.config_path).osc_destinations.get(new_id)
    assert saved is not None
    assert saved.name == "Console"
    assert saved.host == "10.0.0.9"
    assert saved.port == 9001
    assert saved.protocol == "tcp"

    # Duplicate then delete.
    status, _ = _post_form(base, f"/section/osc_destination/{new_id}/duplicate", {})
    assert status == 200
    assert len(load_config(server.config_path).osc_destinations.destinations) == 3
    status, _ = _post_form(base, f"/section/osc_destination/{new_id}/delete", {})
    assert status == 200
    after = load_config(server.config_path).osc_destinations
    assert after.get(new_id) is None


def test_api_zones_includes_live_destinations(live_server) -> None:
    """The zone-editor poll carries the shared destinations, so adding one in
    the OSC Destinations section reaches the zone dropdown without a reload."""
    server, base = live_server

    # The seeded "Default" destination is present from the start, with the
    # endpoint fields the dropdown renders.
    status, body = _get_json(base, "/api/zones")
    assert status == 200
    default = next(d for d in body["destinations"] if d["id"] == "default")
    assert set(default) == {"id", "name", "host", "port", "protocol", "framing"}

    # Add a destination via the section route; the next poll reflects it.
    status, _ = _post_form(base, "/section/osc_destinations/add", {})
    assert status == 200
    new_id = load_config(server.config_path).osc_destinations.destinations[-1].id
    status, body2 = _get_json(base, "/api/zones")
    assert status == 200
    assert new_id in [d["id"] for d in body2["destinations"]]


def test_the_osc_lists_carry_what_their_script_needs(live_server) -> None:
    """row-edits.js shows a changed destination in every transmitter, and a failed save needs its actions row."""
    server, base = live_server
    cfg = load_config(server.config_path)
    dest = cfg.osc_destinations.destinations[0]
    cfg.osc_transmitters.transmitters = [OscTransmitterConfig(name="Row", destination_id=dest.id)]
    save_config(cfg, server.config_path)
    _, body = _get(base, "/section/osc_destinations")
    assert f'data-option="{destination_option(dest)}" data-target="{destination_target(dest)}"' in body
    assert '<div class="actions">\n <button type="button" class="save-btn"' in body
    _, body = _get(base, "/section/osc_bindings")
    assert f'data-destination-id="{dest.id}">{destination_target(dest)}</span>' in body
    assert "/assets/js/row-edits.js" in _get(base, "/")[1]


def test_osc_destinations_section_get_renders(live_server) -> None:
    """``GET /section/osc_destinations`` renders the destinations partial."""
    _, base = live_server
    status, body = _get(base, "/section/osc_destinations")
    assert status == 200
    assert "OSC Destinations" in body


def test_osc_destination_save_partial_form_leaves_absent_fields_untouched(
    live_server,
) -> None:
    """A save that omits fields updates only what's posted – the parser loop
    skips absent fields rather than clobbering them with defaults."""
    server, base = live_server
    seeded = load_config(server.config_path).osc_destinations.destinations[0]
    original_name = seeded.name
    status, _ = _post_form(
        base,
        f"/section/osc_destination/{seeded.id}",
        {"host": "10.1.2.3"},  # only host – name/port/protocol/framing absent
    )
    assert status == 200
    saved = load_config(server.config_path).osc_destinations.get(seeded.id)
    assert saved is not None
    assert saved.host == "10.1.2.3"
    assert saved.name == original_name


def test_osc_destination_save_unknown_id_404(live_server) -> None:
    _, base = live_server
    status, _ = _post_form(base, "/section/osc_destination/no-such", {"host": "1.2.3.4"})
    assert status == 404


def test_osc_destination_duplicate_unknown_id_404(live_server) -> None:
    _, base = live_server
    status, _ = _post_form(base, "/section/osc_destination/no-such/duplicate", {})
    assert status == 404


def test_osc_destination_delete_unknown_id_is_noop(live_server) -> None:
    server, base = live_server
    before = len(load_config(server.config_path).osc_destinations.destinations)
    status, body = _post_form(base, "/section/osc_destination/no-such/delete", {})
    assert status == 200
    assert "OSC Destinations" in body
    after = len(load_config(server.config_path).osc_destinations.destinations)
    assert after == before


def test_osc_destination_move_reorders_and_guards_edges(live_server) -> None:
    """move up/down swaps neighbours; edge moves and an unknown direction are
    no-ops; an unknown id is a 404."""
    server, base = live_server
    # Seeded "Default" sits at index 0; add two more for a clear ordering.
    _post_form(base, "/section/osc_destinations/add", {})
    _post_form(base, "/section/osc_destinations/add", {})
    dests = load_config(server.config_path).osc_destinations.destinations
    assert len(dests) == 3
    first_id, second_id, third_id = (d.id for d in dests)

    def _order() -> list[str]:
        return [d.id for d in load_config(server.config_path).osc_destinations.destinations]

    _post_form(base, f"/section/osc_destination/{second_id}/move", {"direction": "up"})
    assert _order()[:2] == [second_id, first_id]

    _post_form(base, f"/section/osc_destination/{second_id}/move", {"direction": "down"})
    assert _order()[:2] == [first_id, second_id]

    # Top-up and bottom-down: target == idx → no swap, no save.
    _post_form(base, f"/section/osc_destination/{first_id}/move", {"direction": "up"})
    _post_form(base, f"/section/osc_destination/{third_id}/move", {"direction": "down"})
    assert _order() == [first_id, second_id, third_id]

    # Unknown direction → no-op.
    _post_form(base, f"/section/osc_destination/{first_id}/move", {"direction": "sideways"})
    assert _order() == [first_id, second_id, third_id]

    status, _ = _post_form(
        base,
        "/section/osc_destination/no-such/move",
        {"direction": "up"},
    )
    assert status == 404


def test_osc_destination_noop_move_does_not_flash_saved(live_server) -> None:
    """A boundary move (top row up) changes nothing, so the re-render must NOT
    carry the 'saved' state – an operator shouldn't see a saved flash for an
    action that did nothing. A real move does flash saved."""
    server, base = live_server
    first_id = load_config(server.config_path).osc_destinations.destinations[0].id
    _post_form(base, "/section/osc_destinations/add", {})
    second_id = load_config(server.config_path).osc_destinations.destinations[-1].id

    # No-op: top row up → no swap, no 'saved'.
    _status, body = _post_form(base, f"/section/osc_destination/{first_id}/move", {"direction": "up"})
    assert "osc-destinations-section" in body
    assert "section saved" not in body

    # Real move: second row up → flashes saved.
    _status, body = _post_form(base, f"/section/osc_destination/{second_id}/move", {"direction": "up"})
    assert "section saved" in body


def test_osc_binding_dangling_destination_shows_missing_option(live_server) -> None:
    """A row whose ``destination_id`` points at a deleted destination renders a
    selected '(missing destination)' option, so the dropdown reflects the
    stored dangling id instead of silently falling back to '(none)'."""
    server, base = live_server
    _post_form(base, "/section/osc_bindings/add", {})
    row_id = load_config(server.config_path).osc_transmitters.transmitters[0].id
    _post_form(base, f"/section/osc_binding/{row_id}", {"destination_id": "ghost-id"})

    status, body = _get(base, "/section/osc_bindings")
    assert status == 200
    assert "(missing destination)" in body


def test_osc_destinations_use_drag_handle_not_arrow_buttons(live_server) -> None:
    """Destinations reorder via the same ⋮⋮ drag handle as transmitters; the
    per-row ↑/↓ arrow buttons are gone from the UI (the /move route stays as a
    stable JSON-API surface)."""
    _, base = live_server
    status, body = _get(base, "/section/osc_destinations")
    assert status == 200
    assert "osc-destination-drag-handle" in body
    assert 'data-reorder-url="/section/osc_destinations/reorder"' in body
    assert "↑" not in body
    assert "↓" not in body


def test_osc_destinations_reorder_applies_full_ordering(live_server) -> None:
    """The drag-handle UI POSTs the complete id ordering: [A,B,C] -> [C,A,B]."""
    server, base = live_server
    _post_form(base, "/section/osc_destinations/add", {})
    _post_form(base, "/section/osc_destinations/add", {})
    a, b, c = (d.id for d in load_config(server.config_path).osc_destinations.destinations)
    status, _ = _post_form(base, "/section/osc_destinations/reorder", {"order": f"{c},{a},{b}"})
    assert status == 200
    after = [d.id for d in load_config(server.config_path).osc_destinations.destinations]
    assert after == [c, a, b]


def test_osc_destinations_reorder_drops_unknown_keeps_missing(live_server) -> None:
    """A stale post with a phantom id and an omitted real id: phantom dropped,
    omitted destination appended so nothing is lost."""
    server, base = live_server
    _post_form(base, "/section/osc_destinations/add", {})
    _post_form(base, "/section/osc_destinations/add", {})
    a, b, c = (d.id for d in load_config(server.config_path).osc_destinations.destinations)
    _post_form(base, "/section/osc_destinations/reorder", {"order": f"{c},ghost-id,{a}"})
    after = [d.id for d in load_config(server.config_path).osc_destinations.destinations]
    assert after == [c, a, b]


def test_osc_destinations_reorder_empty_order_is_noop(live_server) -> None:
    """Empty / whitespace ``order`` must not drop destinations."""
    server, base = live_server
    _post_form(base, "/section/osc_destinations/add", {})
    before = [d.id for d in load_config(server.config_path).osc_destinations.destinations]
    status, _ = _post_form(base, "/section/osc_destinations/reorder", {"order": "  "})
    assert status == 200
    after = [d.id for d in load_config(server.config_path).osc_destinations.destinations]
    assert after == before


def test_osc_destinations_reorder_no_change_is_idempotent(live_server) -> None:
    """Posting the existing order is a no-op (the permutation matches what's on
    disk, so no save) while still re-rendering successfully."""
    server, base = live_server
    _post_form(base, "/section/osc_destinations/add", {})
    before = [d.id for d in load_config(server.config_path).osc_destinations.destinations]
    status, _ = _post_form(base, "/section/osc_destinations/reorder", {"order": ",".join(before)})
    assert status == 200
    after = [d.id for d in load_config(server.config_path).osc_destinations.destinations]
    assert after == before


def test_osc_destinations_collapsed_summary_shows_host_port(live_server) -> None:
    """The collapsed destination row shows host:port right after the name plus a
    protocol badge, so a folded destination stays identifiable at a glance."""
    server, base = live_server
    seeded = load_config(server.config_path).osc_destinations.destinations[0]
    _post_form(
        base,
        f"/section/osc_destination/{seeded.id}",
        {"name": "Console", "host": "10.5.5.5", "port": "9001", "protocol": "udp", "framing": "slip"},
    )
    _, body = _get(base, "/section/osc_destinations")
    assert "osc-destination-addr" in body
    assert "10.5.5.5:9001" in body
    assert "osc-destination-proto-badge" in body
    assert "UDP" in body


def test_broadcast_section_rejects_non_shareable_sections(live_server) -> None:
    """OSC routing + zones travel by file only – a section broadcast of them
    is refused with 403, never pushed to peers."""
    _, base = live_server
    for section in ("osc_destinations", "osc_transmitters", "trigger_zones"):
        status, payload = _post_json(base, f"/api/config/{section}/broadcast", {"enabled": True})
        assert status == 403, f"{section} should not be broadcastable"
        assert "not shareable" in payload.get("error", "").lower()


def test_update_detection_inference_toggles_only_display_bools(live_server) -> None:
    """The Sensitivity & Overlay box owns only ``show_boxes`` / ``show_labels``
    as bool fields. Saving it must not flip ``enabled`` (tracking owns that):
    an absent checkbox coerces to False, a present one to True, and the
    detection enabled state is untouched."""
    server, base = live_server

    # Enable detection via the tracking box first; the inference save below
    # must leave that state alone.
    _post_form(base, "/section/detection/tracking", {"tracking_state": "replace"})

    status, _ = _post_form(
        base,
        "/section/detection/inference",
        {
            "confidence": "0.42",
            "show_boxes": "on",
        },
    )
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.detection.confidence == pytest.approx(0.42)
    # Present checkbox → True; absent checkbox → False.
    assert saved.detection.show_boxes is True
    assert saved.detection.show_labels is False
    # The inference box does not own ``enabled`` – tracking's state survives.
    assert saved.detection.enabled is True


def test_update_detection_models_saves_selected_model(live_server) -> None:
    """The Detection Model box's quality-tier radios POST ``model``; the chosen
    value persists and does not disturb the tracking state owned by another box."""
    server, base = live_server
    # Turn detection on via the tracking box first.
    _post_form(base, "/section/detection/tracking", {"tracking_state": "assist"})

    status, _ = _post_form(base, "/section/detection/models", {"model": "yolo26m.onnx"})
    assert status == 200
    saved = load_config(server.config_path)
    assert saved.detection.model == "yolo26m.onnx"
    # Saving the Models box leaves the tracking state alone.
    assert saved.detection.enabled is True
    assert saved.detection.pin_mode == "assist"


def test_update_detection_tracking_assist_enables_with_assist_mode(live_server) -> None:
    """``tracking_state=assist`` enables detection and selects assist mode."""
    server, base = live_server
    status, _ = _post_form(base, "/section/detection/tracking", {"tracking_state": "assist"})
    assert status == 200
    saved = load_config(server.config_path)
    assert saved.detection.enabled is True
    assert saved.detection.pin_mode == "assist"


def test_update_detection_tracking_replace_enables_with_replace_mode(live_server) -> None:
    """``tracking_state=replace`` enables detection and selects replace mode."""
    server, base = live_server
    status, _ = _post_form(base, "/section/detection/tracking", {"tracking_state": "replace"})
    assert status == 200
    saved = load_config(server.config_path)
    assert saved.detection.enabled is True
    assert saved.detection.pin_mode == "replace"


def test_update_detection_tracking_off_disables_and_keeps_last_mode(live_server) -> None:
    """``tracking_state=off`` disables detection but leaves ``pin_mode`` intact
    so re-enabling restores the operator's last mode."""
    server, base = live_server
    # Establish a non-default mode, then turn tracking off.
    _post_form(base, "/section/detection/tracking", {"tracking_state": "replace"})
    status, _ = _post_form(base, "/section/detection/tracking", {"tracking_state": "off"})
    assert status == 200
    saved = load_config(server.config_path)
    assert saved.detection.enabled is False
    # ``off`` does not touch pin_mode.
    assert saved.detection.pin_mode == "replace"


def test_api_video_snapshot_returns_503_when_no_preview_provider(live_server) -> None:
    _, base = live_server
    status, _ = _get(base, "/api/video/snapshot")
    assert status == 503


def test_api_video_snapshot_full_returns_503_when_no_full_provider(live_server) -> None:
    """Same contract as the preview snapshot for the wizard-only full-res
    endpoint."""
    _, base = live_server
    status, _ = _get(base, "/api/video/snapshot/full")
    assert status == 503


def test_api_info_and_api_restart_name_the_running_process(live_server) -> None:
    """A browser waiting out a restart tells the old process from the new one by this."""
    server, base = live_server
    _status, first = _get_json(base, "/api/info")
    _status, second = _get_json(base, "/api/info")
    status, restart = _post_json(base, "/api/restart", {})
    assert status == 200
    assert re.fullmatch(r"[0-9a-f]{16}", first["instance"])
    assert first["instance"] == second["instance"] == restart["instance"] == server.instance_id


def test_every_web_server_is_a_new_instance(tmp_path) -> None:
    servers = [ConfigWebServer(config_path=str(tmp_path / "config.toml"), host="127.0.0.1", port=0) for _ in range(2)]
    assert servers[0].instance_id != servers[1].instance_id


def test_api_restart_post_requests_restart_via_command_queue(live_server) -> None:
    """The JSON /api/restart endpoint every Restart button calls enqueues a
    restart and answers success."""
    server, base = live_server
    assert server.check_restart_requested() is False

    status, body = _post_json(base, "/api/restart", {})
    assert status == 200
    assert body == {"success": True, "instance": server.instance_id}
    assert server.check_restart_requested() is True


# ---------------------------------------------------------------------------
# Zones CRUD success paths + import confirm/skip + broadcast
# ---------------------------------------------------------------------------


def _put_json(base: str, path: str, data: dict) -> tuple[int, dict]:
    return _post_raw_json(base, path, data, method="PUT")


def _delete(base: str, path: str) -> tuple[int, dict]:
    req = urllib.request.Request(f"{base}{path}", method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def test_api_create_zone_appends_with_index_in_response(live_server) -> None:
    """POST /api/zones appends a new zone and returns its index. Without
    this, the editor can't map the new row to a server-side zone for
    follow-up PUTs."""
    server, base = live_server

    status, body = _post_json(base, "/api/zones", {"name": "ZoneOne"})
    assert status == 200
    assert body.get("success") is True
    assert isinstance(body.get("index"), int) and body["index"] >= 0

    saved = load_config(server.config_path)
    assert saved.trigger_zones.zones[body["index"]].name == "ZoneOne"


def test_api_update_zone_replaces_fields_for_existing_index(live_server) -> None:
    """PUT /api/zones/<i> applies the field subset in-place (no full-zone
    replacement) so partial edits don't blank fields the editor didn't
    send."""
    server, base = live_server
    create_status, create_body = _post_json(base, "/api/zones", {"name": "Original"})
    assert create_status == 200
    idx = create_body["index"]

    update_status, update_body = _put_json(
        base,
        f"/api/zones/{idx}",
        {"name": "Renamed"},
    )
    assert update_status == 200
    assert update_body.get("success") is True

    saved = load_config(server.config_path)
    assert saved.trigger_zones.zones[idx].name == "Renamed"


def test_api_update_zone_returns_404_for_out_of_range_index(live_server) -> None:
    _, base = live_server
    status, body = _put_json(base, "/api/zones/9999", {"name": "Phantom"})
    assert status == 404
    assert "out of range" in str(body.get("error", "")).lower()


@pytest.mark.parametrize("kind", ["zones", "detection/masks"])
def test_an_entry_named_by_its_id_is_found_wherever_it_is(live_server, kind: str) -> None:
    """The page's position is one too high: another browser deleted the entry before it."""
    server, base = live_server
    ids = [_post_json(base, f"/api/{kind}", {"name": name})[1]["id"] for name in ("A", "B", "C")]

    def names() -> list[str]:
        cfg = load_config(server.config_path)
        return [entry.name for entry in (cfg.trigger_zones.zones if kind == "zones" else cfg.detection.masks)]

    listed = _get_json(base, f"/api/{kind}")[1][kind.rsplit("/", 1)[-1]]
    assert [entry["id"] for entry in listed] == ids
    assert _delete(base, f"/api/{kind}/0")[0] == 200
    assert _put_json(base, f"/api/{kind}/1?id={ids[1]}", {"name": "Stage"})[0] == 200
    assert names() == ["Stage", "C"]
    assert _delete(base, f"/api/{kind}/1?id={ids[1]}")[0] == 200
    assert names() == ["C"]
    for status, body in (
        _put_json(base, f"/api/{kind}/0?id={ids[1]}", {"name": "Lost"}),
        _delete(base, f"/api/{kind}/0?id={ids[1]}"),
    ):
        assert status == 404
        assert body["error"].endswith("was deleted somewhere else.")
    assert names() == ["C"]


def test_a_zone_named_by_its_id_is_duplicated_and_tested(live_server, monkeypatch) -> None:
    server, base = live_server
    ids = [_post_json(base, "/api/zones", {"name": name})[1]["id"] for name in ("A", "B")]
    sent: list[tuple[int, str]] = []
    monkeypatch.setattr(server, "trigger_zone_test_send", lambda *a: sent.append(a) or {"success": True})
    _delete(base, "/api/zones/0")
    assert _post_json(base, f"/api/zones/1/test_send?which=first&id={ids[1]}", {})[0] == 200
    assert sent == [(0, "first")]
    status, copied = _post_json(base, f"/api/zones/1/duplicate?id={ids[1]}", {})
    zones = load_config(server.config_path).trigger_zones.zones
    assert status == 200 and copied["id"] not in ids
    assert [(zone.id, zone.name) for zone in zones] == [(ids[1], "B"), (copied["id"], "B (copy)")]
    for path in ("duplicate?", "test_send?which=first&"):
        assert _post_json(base, f"/api/zones/0/{path}id={ids[0]}", {})[0] == 404
    assert len(sent) == 1


def test_api_update_zone_returns_404_for_negative_index(live_server) -> None:
    _, base = live_server
    status, body = _put_json(base, "/api/zones/-1", {"name": "Phantom"})
    assert status == 404
    assert "out of range" in str(body.get("error", "")).lower()


# ---------------------------------------------------------------------------
# ``triggered_by`` round-trip, Duplicate, Test send and Diagnostics in /api/zones GET
# ---------------------------------------------------------------------------


def test_api_create_zone_persists_triggered_by_list(live_server) -> None:
    """POST /api/zones with a ``triggered_by`` list saves a coerced
    ``list[int]`` – strings get coerced silently per ``_parse_triggered_by``."""
    server, base = live_server
    status, body = _post_json(
        base,
        "/api/zones",
        {
            "name": "Filtered",
            "triggered_by": [0, "1", 5],
        },
    )
    assert status == 200
    saved = load_config(server.config_path)
    assert saved.trigger_zones.zones[body["index"]].triggered_by == [0, 1, 5]


def test_api_update_zone_round_trips_triggered_by(live_server) -> None:
    server, base = live_server
    _, c = _post_json(base, "/api/zones", {"name": "Z"})
    idx = c["index"]
    status, body = _put_json(
        base,
        f"/api/zones/{idx}",
        {"triggered_by": [3, 7]},
    )
    assert status == 200
    assert body.get("success") is True
    saved = load_config(server.config_path)
    assert saved.trigger_zones.zones[idx].triggered_by == [3, 7]


def test_api_update_zone_triggered_by_omitted_preserves_filter(live_server) -> None:
    server, base = live_server
    _, c = _post_json(
        base,
        "/api/zones",
        {
            "name": "Z",
            "triggered_by": [4],
        },
    )
    idx = c["index"]
    _put_json(base, f"/api/zones/{idx}", {"send_osc": False})
    saved = load_config(server.config_path)
    assert saved.trigger_zones.zones[idx].triggered_by == [4]


def test_api_list_zones_exposes_triggered_by_and_diagnostics(live_server) -> None:
    server, base = live_server
    _, c = _post_json(base, "/api/zones", {"name": "Z"})
    idx = c["index"]

    status, payload = _get_json(base, "/api/zones")
    assert status == 200
    zone_payload = next(z for z in payload["zones"] if z["index"] == idx)
    assert zone_payload["triggered_by"] == []
    diag = zone_payload["diagnostics"]
    assert diag["is_occupied"] is False
    assert diag["count"] == 0
    assert diag["occupants"] == []
    assert diag["last_event_address"] == ""


def test_api_zone_duplicate_clones_in_place(live_server) -> None:
    server, base = live_server
    _, c = _post_json(
        base,
        "/api/zones",
        {
            "name": "Original",
            "triggered_by": [1, 2],
            "osc_address_first_entry": "/orig/enter",
        },
    )
    idx = c["index"]

    req = urllib.request.Request(f"{base}/api/zones/{idx}/duplicate", method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        body = json.loads(r.read().decode() or "{}")
    assert body.get("success") is True
    new_idx = body["index"]
    saved = load_config(server.config_path)
    assert saved.trigger_zones.zones[new_idx].name == "Original (copy)"
    assert saved.trigger_zones.zones[new_idx].triggered_by == [1, 2]
    assert saved.trigger_zones.zones[new_idx].osc_address_first_entry == "/orig/enter"


@pytest.mark.parametrize(
    ("sent", "uses"),
    [({"enabled": False}, (False, True)), ({"enabled": True}, (True, True)), ({"send_osc": False}, (False, True))],
    ids=["old-off", "old-on", "send-osc"],
)
def test_api_zone_put_maps_the_old_enabled_flag_onto_the_uses(live_server, sent: dict, uses: tuple) -> None:
    server, base = live_server
    _, c = _post_json(base, "/api/zones", {"name": "Z", "raise_markers": True})
    _put_json(base, f"/api/zones/{c['index']}", sent)
    zone = load_config(server.config_path).trigger_zones.zones[c["index"]]
    assert (zone.send_osc, zone.raise_markers) == uses


def test_api_list_zones_reports_faults_and_usage(live_server) -> None:
    _, base = live_server
    _, broken = _post_json(base, "/api/zones", {"name": "Broken", "destination_id": ""})
    _, idle = _post_json(base, "/api/zones", {"name": "Idle", "send_osc": False})
    _, payload = _get_json(base, "/api/zones")
    zones = {z["index"]: z for z in payload["zones"]}

    assert zones[broken["index"]]["send_osc"] is True
    assert [f["text"] for f in zones[broken["index"]]["faults"]] == ["No destination", "No OSC addresses set"]
    assert zones[broken["index"]]["faults"][0] == {
        "text": "No destination",
        "field": "destination_id",
        "message": "Choose a destination, or turn Send OSC off.",
    }
    # Trigger Zones is off on a fresh station: a zone sending OSC says so.
    assert zones[broken["index"]]["usage"] == "OSC off"
    assert zones[idle["index"]]["faults"] == []
    assert zones[idle["index"]]["usage"] == "Not used"
    assert (zones[broken["index"]]["in_use"], zones[idle["index"]]["in_use"]) == (True, False)


@pytest.mark.parametrize("unreadable", [None, 42, "abc"], ids=["none", "number", "text"])
def test_an_unreadable_old_flag_leaves_a_zones_osc_as_it_was(live_server, unreadable: object) -> None:
    server, base = live_server
    _, c = _post_json(base, "/api/zones", {"name": "Quiet", "send_osc": False})
    _put_json(base, f"/api/zones/{c['index']}", {"enabled": unreadable})
    assert load_config(server.config_path).trigger_zones.zones[c["index"]].send_osc is False


def test_toggling_a_zone_with_the_old_flag_keeps_its_z_offset_tick(live_server) -> None:
    server, base = live_server
    _, c = _post_json(base, "/api/zones", {"name": "Riser", "raise_markers": True, "z_offset": 1.0})
    _put_json(base, f"/api/zones/{c['index']}", {"enabled": False})
    _put_json(base, f"/api/zones/{c['index']}", {"enabled": True})
    zone = load_config(server.config_path).trigger_zones.zones[c["index"]]
    assert (zone.send_osc, zone.raise_markers) == (True, True)


def test_a_zone_address_of_the_wrong_type_still_lists(live_server) -> None:
    """A hand-edited ``osc_address_first_entry = 5`` must not take the editor down."""
    import tomllib

    import tomli_w

    server, base = live_server
    _post_json(base, "/api/zones", {"name": "Z"})
    path = Path(server.config_path)
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    data["trigger_zones"]["zones"][-1]["osc_address_first_entry"] = 5
    path.write_bytes(tomli_w.dumps(data).encode())
    status, payload = _get_json(base, "/api/zones")
    assert status == 200
    assert "No OSC addresses set" in [f["text"] for f in payload["zones"][-1]["faults"]]


# -- zone heights through the zone routes ----------------------------------------


def test_api_zone_heights_round_trip(live_server) -> None:
    server, base = live_server
    _, c = _post_json(base, "/api/zones", {"name": "Riser", "z_offset": 0.6, "raise_markers": True})
    idx = c["index"]
    _put_json(base, f"/api/zones/{idx}", {"height_transition_s": "1.5"})
    zone = load_config(server.config_path).trigger_zones.zones[idx]
    assert (zone.z_offset, zone.raise_markers, zone.height_transition_s) == (0.6, True, 1.5)
    _, payload = _get_json(base, "/api/zones")
    listed = next(z for z in payload["zones"] if z["index"] == idx)
    assert (listed["z_offset"], listed["raise_markers"], listed["height_transition_s"]) == (0.6, True, 1.5)


@pytest.mark.parametrize(
    ("field", "sent", "kept"),
    [
        ("z_offset", 99, 20.0),
        ("z_offset", -99, -10.0),
        ("height_transition_s", 60, 10.0),
        ("height_transition_s", -1, 0.0),
    ],
)
def test_api_zone_heights_out_of_range_clamp(live_server, field: str, sent: float, kept: float) -> None:
    server, base = live_server
    _, c = _post_json(base, "/api/zones", {"name": "Z"})
    _put_json(base, f"/api/zones/{c['index']}", {field: sent})
    assert getattr(load_config(server.config_path).trigger_zones.zones[c["index"]], field) == kept


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("z_offset", None),
        ("z_offset", "abc"),
        ("z_offset", True),
        ("raise_markers", None),
        ("raise_markers", "abc"),
        ("raise_markers", 1),
        ("height_transition_s", None),
        ("height_transition_s", "abc"),
        ("height_transition_s", False),
    ],
)
def test_api_zone_heights_wrong_type_keeps_the_saved_value(live_server, field: str, bad: object) -> None:
    server, base = live_server
    _, c = _post_json(
        base, "/api/zones", {"name": "Z", "z_offset": 0.4, "raise_markers": True, "height_transition_s": 2}
    )
    before = getattr(load_config(server.config_path).trigger_zones.zones[c["index"]], field)
    status, _ = _put_json(base, f"/api/zones/{c['index']}", {field: bad})
    assert status == 200
    assert getattr(load_config(server.config_path).trigger_zones.zones[c["index"]], field) == before


def test_api_zone_duplicate_copies_the_zone_heights(live_server) -> None:
    server, base = live_server
    _, c = _post_json(
        base, "/api/zones", {"name": "Riser", "z_offset": 0.4, "raise_markers": True, "height_transition_s": 0.8}
    )
    req = urllib.request.Request(f"{base}/api/zones/{c['index']}/duplicate", method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        new_idx = json.loads(r.read().decode())["index"]
    zones = load_config(server.config_path).trigger_zones.zones
    clone = zones[new_idx]
    assert (clone.name, clone.z_offset, clone.raise_markers, clone.height_transition_s) == (
        "Riser (copy)",
        0.4,
        True,
        0.8,
    )


def test_api_zone_duplicate_404_for_unknown_index(live_server) -> None:
    _, base = live_server
    req = urllib.request.Request(f"{base}/api/zones/9999/duplicate", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
        raise AssertionError("expected 404")
    except urllib.error.HTTPError as e:
        assert e.code == 404


def test_api_zone_test_send_400_for_unknown_which(live_server) -> None:
    _, base = live_server
    _, c = _post_json(base, "/api/zones", {"name": "Z"})
    idx = c["index"]
    req = urllib.request.Request(
        f"{base}/api/zones/{idx}/test_send?which=bogus",
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
        raise AssertionError("expected 400")
    except urllib.error.HTTPError as e:
        assert e.code == 400


def test_api_zone_test_send_503_when_no_provider_attached(live_server) -> None:
    _, base = live_server
    _, c = _post_json(base, "/api/zones", {"name": "Z"})
    idx = c["index"]
    req = urllib.request.Request(
        f"{base}/api/zones/{idx}/test_send?which=first",
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
        raise AssertionError("expected 503")
    except urllib.error.HTTPError as e:
        assert e.code == 503


def _live_server_with_zone_providers(tmp_path, monkeypatch, **providers):
    """Server fixture variant that wires zone diagnostics + test-send
    providers so the positive-path code in ``server.py`` and ``routes.py``
    is exercised. Mirrors the OSC-bindings ``_live_server_with_providers``
    helper but stays scoped to this file (no cross-import)."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)
    config_path = tmp_path / "config.toml"
    return start_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="TestSystem",
            **providers,
        )
    )


def test_api_list_zones_uses_diagnostics_provider_when_attached(
    tmp_path,
    monkeypatch,
) -> None:
    """When a ``zone_diagnostics_provider`` is wired, the GET response
    surfaces its dict for each zone instead of the zero-state fallback.
    Pins both the server-layer pass-through and the route-layer ``diag
    is not None`` branch."""
    captured: list[int] = []

    def diag_provider(idx: int) -> dict:
        captured.append(idx)
        return {
            "is_occupied": True,
            "count": 2,
            "occupants": [{"kind": "marker", "id": 0}, {"kind": "detection", "id": 5}],
            "last_event_time": 12.5,
            "last_event_address": "/zone/enter",
        }

    server, base = _live_server_with_zone_providers(
        tmp_path,
        monkeypatch,
        zone_diagnostics_provider=diag_provider,
    )
    try:
        _, c = _post_json(base, "/api/zones", {"name": "Z"})
        idx = c["index"]
        status, payload = _get_json(base, "/api/zones")
        assert status == 200
        zone_payload = next(z for z in payload["zones"] if z["index"] == idx)
        assert zone_payload["diagnostics"]["last_event_address"] == "/zone/enter"
        assert zone_payload["diagnostics"]["count"] == 2
        assert idx in captured
    finally:
        server.stop()


def test_api_zone_test_send_invokes_provider_and_returns_result(
    tmp_path,
    monkeypatch,
) -> None:
    """When a ``zone_test_send`` provider is wired, the route forwards
    ``which`` to it and ships the provider's dict back. Exercises both
    the server-layer pass-through and the route-layer non-empty
    success path (``return json.dumps(result)``)."""
    calls: list[tuple[int, str]] = []

    def fake_send(idx: int, which: str) -> dict:
        calls.append((idx, which))
        return {"success": True, "address": "/zone/enter", "args": [1]}

    server, base = _live_server_with_zone_providers(
        tmp_path,
        monkeypatch,
        zone_test_send=fake_send,
    )
    try:
        _, c = _post_json(base, "/api/zones", {"name": "Z"})
        idx = c["index"]
        req = urllib.request.Request(
            f"{base}/api/zones/{idx}/test_send?which=first",
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            body = json.loads(r.read().decode())
        assert body == {"success": True, "address": "/zone/enter", "args": [1]}
        assert calls == [(idx, "first")]
    finally:
        server.stop()


def test_api_zone_test_send_404_when_provider_reports_out_of_range(
    tmp_path,
    monkeypatch,
) -> None:
    """Zone provider errors are mapped to 404 response instead of 200."""

    def fake_send(idx: int, which: str) -> dict:
        return {"error": "Zone index out of range"}

    server, base = _live_server_with_zone_providers(
        tmp_path,
        monkeypatch,
        zone_test_send=fake_send,
    )
    try:
        # Index 0 is fine for the route's URL routing; the provider
        # decides the response.
        _, c = _post_json(base, "/api/zones", {"name": "Z"})
        idx = c["index"]
        req = urllib.request.Request(
            f"{base}/api/zones/{idx}/test_send?which=first",
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                r.read()
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as e:
            assert e.code == 404
            body = json.loads(e.read().decode())
            assert "out of range" in body["error"].lower()
    finally:
        server.stop()


def test_api_zone_test_send_400_when_provider_reports_payload_error(
    tmp_path,
    monkeypatch,
) -> None:
    """Provider returns ``{"error": "unclosed quote in field: ..."}``
    when the configured field has malformed shlex syntax. That's a
    400 (bad config payload), not a 200 success."""

    def fake_send(idx: int, which: str) -> dict:
        return {"error": "unclosed quote in field: No closing quotation"}

    server, base = _live_server_with_zone_providers(
        tmp_path,
        monkeypatch,
        zone_test_send=fake_send,
    )
    try:
        _, c = _post_json(base, "/api/zones", {"name": "Z"})
        idx = c["index"]
        req = urllib.request.Request(
            f"{base}/api/zones/{idx}/test_send?which=first",
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                r.read()
            raise AssertionError("expected 400")
        except urllib.error.HTTPError as e:
            assert e.code == 400
            body = json.loads(e.read().decode())
            assert "unclosed" in body["error"].lower()
    finally:
        server.stop()


def test_parse_triggered_by_non_list_value_returns_current() -> None:
    """A scalar / dict / null payload must fall back to ``current`` –
    same defensive shape as ``_parse_vertices``. Without this guard a
    malformed POST (e.g. ``{"triggered_by": null}``) would silently
    nuke the filter."""
    from openfollow.web.routes import _parse_triggered_by

    assert _parse_triggered_by(None, [1, 2]) == [1, 2]
    assert _parse_triggered_by("not a list", [3]) == [3]
    assert _parse_triggered_by({"x": 1}, []) == []


def test_parse_triggered_by_drops_non_coercible_entries() -> None:
    """A permissive client may smuggle un-coercible entries (``None`` /
    non-numeric strings); drop them rather than reject the whole list,
    so a partially-bad payload still applies the salvageable filter."""
    from openfollow.web.routes import _parse_triggered_by

    assert _parse_triggered_by([0, "abc", None, "1"], []) == [0, 1]


def test_api_delete_zone_removes_existing_zone(live_server) -> None:
    """Happy delete path – the zones list shrinks by one; subsequent gets
    don't surface the removed zone."""
    server, base = live_server
    _, c1 = _post_json(base, "/api/zones", {"name": "ToKeep"})
    _, c2 = _post_json(base, "/api/zones", {"name": "ToDelete"})
    target_idx = c2["index"]

    status, body = _delete(base, f"/api/zones/{target_idx}")
    assert status == 200
    assert body.get("success") is True

    saved = load_config(server.config_path)
    names = [z.name for z in saved.trigger_zones.zones]
    assert "ToKeep" in names
    assert "ToDelete" not in names


def test_api_delete_zone_returns_404_for_out_of_range_index(live_server) -> None:
    """Symmetric guard with the PUT route – out-of-range deletes 404 rather
    than silently no-op'ing."""
    _, base = live_server
    status, body = _delete(base, "/api/zones/9999")
    assert status == 404
    assert "out of range" in str(body.get("error", "")).lower()


def test_api_delete_zone_returns_404_for_negative_index(live_server) -> None:
    """Same negative-index guard as the PUT route."""
    _, base = live_server
    status, body = _delete(base, "/api/zones/-1")
    assert status == 404
    assert "out of range" in str(body.get("error", "")).lower()


def test_api_list_zones_returns_globals_grid_zones_and_markers(live_server) -> None:
    _, base = live_server
    status, data = _get_json(base, "/api/zones")
    assert status == 200
    assert {"globals", "grid", "zones", "markers"}.issubset(set(data.keys()))
    # Markers come from the marker_positions provider – empty in the
    # default fixture (no provider wired).
    assert data["markers"] == []


# ---------------------------------------------------------------------------
# Detection mask CRUD (/api/detection/masks)
# ---------------------------------------------------------------------------


def test_api_create_detection_mask_appends_with_index(live_server) -> None:
    server, base = live_server
    verts = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]
    status, body = _post_json(base, "/api/detection/masks", {"name": "Stage", "vertices": verts})
    assert status == 200
    assert body.get("success") is True
    idx = body.get("index")
    assert isinstance(idx, int) and idx >= 0

    saved = load_config(server.config_path)
    assert saved.detection.masks[idx].name == "Stage"
    assert saved.detection.masks[idx].vertices == verts


def test_api_list_detection_masks_round_trips(live_server) -> None:
    _, base = live_server
    _post_json(base, "/api/detection/masks", {"name": "M0", "vertices": [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]]})
    status, data = _get_json(base, "/api/detection/masks")
    assert status == 200
    assert isinstance(data.get("masks"), list)
    assert data["masks"][0]["name"] == "M0"
    assert data["masks"][0]["enabled"] is True
    assert data["masks"][0]["vertices"] == [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]]


def test_api_update_detection_mask_applies_partial_fields(live_server) -> None:
    server, base = live_server
    _, c = _post_json(base, "/api/detection/masks", {"name": "Orig", "vertices": [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]]})
    idx = c["index"]
    status, body = _put_json(base, f"/api/detection/masks/{idx}", {"enabled": False})
    assert status == 200
    assert body.get("success") is True

    saved = load_config(server.config_path)
    assert saved.detection.masks[idx].enabled is False
    # Partial PUT must not blank the polygon it didn't send.
    assert saved.detection.masks[idx].vertices == [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]]


def test_api_update_detection_mask_404_for_out_of_range(live_server) -> None:
    _, base = live_server
    status, body = _put_json(base, "/api/detection/masks/9999", {"name": "Phantom"})
    assert status == 404
    assert "out of range" in str(body.get("error", "")).lower()


def test_api_delete_detection_mask_removes_existing(live_server) -> None:
    server, base = live_server
    _, c1 = _post_json(base, "/api/detection/masks", {"name": "Keep"})
    _, c2 = _post_json(base, "/api/detection/masks", {"name": "Drop"})
    status, body = _delete(base, f"/api/detection/masks/{c2['index']}")
    assert status == 200
    assert body.get("success") is True

    names = [m.name for m in load_config(server.config_path).detection.masks]
    assert names == ["Keep"]


def test_api_delete_detection_mask_404_for_out_of_range(live_server) -> None:
    _, base = live_server
    status, body = _delete(base, "/api/detection/masks/-1")
    assert status == 404
    assert "out of range" in str(body.get("error", "")).lower()


def test_api_create_detection_mask_rejects_non_object_body(live_server) -> None:
    _, base = live_server
    status, body = _post_raw_json(base, "/api/detection/masks", ["not", "a", "dict"])
    assert status == 400
    assert "object" in str(body.get("error", "")).lower()


def test_api_list_detection_masks_includes_master_flag(live_server) -> None:
    _, base = live_server
    status, data = _get_json(base, "/api/detection/masks")
    assert status == 200
    # The masking master switch ships off.
    assert data.get("masks_enabled") is False


def test_api_set_detection_masks_enabled_persists(live_server) -> None:
    server, base = live_server
    status, body = _post_json(base, "/api/detection/masks/enabled", {"enabled": True})
    assert status == 200
    assert body.get("masks_enabled") is True
    assert load_config(server.config_path).detection.masks_enabled is True

    status, body = _post_json(base, "/api/detection/masks/enabled", {"enabled": False})
    assert status == 200
    assert body.get("masks_enabled") is False
    assert load_config(server.config_path).detection.masks_enabled is False


def test_api_set_detection_masks_enabled_rejects_non_object_body(live_server) -> None:
    _, base = live_server
    status, body = _post_raw_json(base, "/api/detection/masks/enabled", ["nope"])
    assert status == 400
    assert "object" in str(body.get("error", "")).lower()


def test_api_set_detection_masks_enabled_rejects_null_body(live_server) -> None:
    _, base = live_server
    status, body = _post_raw_json(base, "/api/detection/masks/enabled", None)
    assert status == 400
    assert "Invalid JSON" in str(body.get("error", ""))


def test_api_create_detection_mask_rejects_null_body(live_server) -> None:
    _, base = live_server
    status, body = _post_raw_json(base, "/api/detection/masks", None)
    assert status == 400
    assert "Invalid JSON" in str(body.get("error", ""))


def test_api_update_detection_mask_rejects_null_body(live_server) -> None:
    _, base = live_server
    status, body = _post_raw_json(base, "/api/detection/masks/0", None, method="PUT")
    assert status == 400
    assert "Invalid JSON" in str(body.get("error", ""))


def test_api_update_detection_mask_rejects_non_object_body(live_server) -> None:
    _, base = live_server
    status, body = _post_raw_json(base, "/api/detection/masks/0", "a string", method="PUT")
    assert status == 400
    assert "object" in str(body.get("error", "")).lower()


def test_api_create_detection_mask_drops_garbage_vertices(live_server) -> None:
    server, base = live_server
    # A crafted payload with non-numeric, short, and wrong-type vertices:
    # the shared parser drops them before persistence.
    payload = {"name": "M", "vertices": [[0.0, 0.0], ["x", 1], [0.5], "nope", [1.0, 1.0]]}
    status, body = _post_json(base, "/api/detection/masks", payload)
    assert status == 200
    saved = load_config(server.config_path)
    assert saved.detection.masks[body["index"]].vertices == [[0.0, 0.0], [1.0, 1.0]]


def test_api_broadcast_all_marks_the_push_with_this_station_name(live_server, monkeypatch) -> None:
    from types import SimpleNamespace

    from openfollow.web import routes as routes_mod

    senders: list[str] = []
    payloads: list[dict] = []

    def _fake_send(ip: str, port: int, data: dict, pin: str = "", *, expected_port: int, sender: str) -> bool:
        senders.append(sender)
        payloads.append(data)
        return True

    monkeypatch.setattr(routes_mod, "_send_config_import_to_peer", _fake_send)
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.psn_system_name = "Front of House"
    save_config(cfg, server.config_path)
    monkeypatch.setattr(server, "get_peers", lambda: [SimpleNamespace(name="peer", ip="10.0.0.99", web_port=80)])

    status, _body = _post_json(base, "/api/config/broadcast-all", {})
    assert status == 200
    assert senders == ["Front of House"]
    # Each peer keeps its own station name.
    assert "psn_system_name" not in payloads[0]
    assert "camera" in payloads[0]


def test_api_broadcast_all_returns_empty_results_when_no_peers(live_server) -> None:
    _, base = live_server
    status, body = _post_json(base, "/api/config/broadcast-all", {})
    assert status == 200
    assert body.get("success") is True
    assert body.get("peer_results") == []


def test_api_broadcast_section_returns_empty_results_when_no_peers(live_server) -> None:
    server, base = live_server
    status, body = _post_json(
        base,
        "/api/config/grid/broadcast",
        {"width": 12.5},
    )
    assert status == 200
    assert body.get("success") is True
    assert body.get("local_updated") is True
    assert body.get("peer_results") == []

    saved = load_config(server.config_path)
    assert saved.grid.width == pytest.approx(12.5)


@pytest.mark.parametrize(
    ("units", "typed", "metres"),
    [
        ("imperial", "40", 12.192),
        ("imperial", "5 ft 6 in", 1.6764),
        ("imperial", 12.5, 12.5),
        ("metric", "40", 40.0),
    ],
    ids=["feet", "feet and inches", "a JSON number", "metres"],
)
def test_a_broadcast_grid_reaches_every_station_in_metres(live_server, monkeypatch, units, typed, metres) -> None:
    from types import SimpleNamespace

    from openfollow.web import routes as routes_mod

    sent: list[dict] = []
    monkeypatch.setattr(
        routes_mod,
        "_send_config_to_peer",
        lambda ip, port, section, data, pin="", **_kw: sent.append(dict(data)) or True,
    )
    server, base = live_server
    monkeypatch.setattr(server, "get_peers", lambda: [SimpleNamespace(name="peer", ip="10.0.0.99", web_port=80)])
    cfg = load_config(server.config_path)
    cfg.ui.unit_system = units
    save_config(cfg, server.config_path)

    status, _ = _post_json(base, "/api/config/grid/broadcast", {"width": typed})

    assert status == 200
    saved = load_config(server.config_path).grid
    assert saved.width == pytest.approx(metres)
    assert sent == [asdict(saved)]


@pytest.mark.parametrize("posted", [{}, {"pos_x": 4.5, "calibration_marks": []}], ids=["empty", "crafted"])
def test_the_camera_broadcast_sends_the_saved_camera_with_its_calibration(live_server, monkeypatch, posted) -> None:
    from types import SimpleNamespace

    from openfollow.web import routes as routes_mod

    sent: list[dict] = []
    monkeypatch.setattr(
        routes_mod,
        "_send_config_to_peer",
        lambda ip, port, section, data, pin="", **_kw: sent.append(dict(data)) or True,
    )
    server, base = live_server
    monkeypatch.setattr(server, "get_peers", lambda: [SimpleNamespace(name="peer", ip="10.0.0.99", web_port=80)])
    camera = _held_camera("advanced")
    camera.pos_x, camera.calibration_height = 1.25, 9.8
    camera.calibration_lens_rating, camera.calibration_time = "fair", "2026-10-25T11:04:00+01:00"
    camera.calibration_source = "NDI®: Stage"
    save_config(AppConfig(camera=camera), server.config_path)
    status, body = _post_json(base, "/api/config/camera/broadcast", posted)
    assert status == 200 and body.get("success") is True
    (data,) = sent
    assert (data["pos_x"], data["calibration_mode"], data["calibration_height"]) == (1.25, "advanced", 9.8)
    assert [m["id"] for m in data["calibration_marks"]] == [1, 2, 3, 4, 5]
    # A station receiving it keeps the pose with its marks and what describes them.
    receiver = AppConfig()
    assert apply_section_data(receiver, "camera", data)
    assert (receiver.camera.pos_x, len(receiver.camera.calibration_marks)) == (1.25, 5)
    got = receiver.camera
    assert (got.calibration_lens_rating, got.calibration_time, got.calibration_source) == (
        "fair",
        "2026-10-25T11:04:00+01:00",
        "NDI®: Stage",
    )
    assert load_config(server.config_path).camera == camera


def test_api_update_section_psn_ignores_psn_source_iface(live_server) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.psn_source_iface = "eth0"
    save_config(cfg, server.config_path)

    status, body = _post_json(
        base,
        "/api/config/psn",
        {
            "psn_system_name": "Broadcast Stage",
            "psn_source_iface": "wlan0",  # MUST NOT take effect locally
        },
    )
    assert status == 200
    assert body.get("success") is True

    after = load_config(server.config_path)
    # Local iface pin preserved.
    assert after.psn_source_iface == "eth0"
    # Non-device-local PSN fields applied as expected.
    assert after.psn_system_name == "Broadcast Stage"


def test_api_broadcast_section_psn_strips_iface_from_peer_payload(
    live_server,
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from openfollow.web import routes as routes_mod

    captured_payloads: list[dict] = []

    def _fake_send(
        ip: str, port: int, section: str, data: dict, pin: str = "", *, expected_port: int, sender: str
    ) -> bool:
        captured_payloads.append({"section": section, "data": dict(data), "sender": sender})
        return True

    monkeypatch.setattr(routes_mod, "_send_config_to_peer", _fake_send)

    # Inject a fake peer so the broadcaster actually forwards.
    server, base = live_server
    fake_peer = SimpleNamespace(
        name="fake-peer",
        ip="10.0.0.99",
        web_port=80,
    )
    monkeypatch.setattr(server, "get_peers", lambda: [fake_peer])

    status, body = _post_json(
        base,
        "/api/config/psn/broadcast",
        {
            "psn_system_name": "Broadcasted",
            "psn_mcast_ip": "236.10.10.10",
            "psn_source_iface": "eth0",
        },
    )
    assert status == 200
    assert body.get("success") is True

    # Local-apply path uses the unscrubbed data – broadcaster IS saving
    # their own PSN form, so their local iface gets set.
    after = load_config(server.config_path)
    assert after.psn_source_iface == "eth0"
    assert after.psn_system_name == "Broadcasted"

    # Peer-forward payload had ``psn_source_iface`` stripped.
    assert len(captured_payloads) == 1
    sent = captured_payloads[0]
    assert sent["section"] == "psn"
    assert "psn_source_iface" not in sent["data"]
    # Each peer keeps its own station name.
    assert "psn_system_name" not in sent["data"]
    assert sent["data"]["psn_mcast_ip"] == "236.10.10.10"
    # Marked as a push from this station, under the name it now has.
    assert sent["sender"] == "Broadcasted"


def test_api_broadcast_section_returns_404_for_unknown_section(live_server) -> None:
    _, base = live_server
    status, body = _post_json(
        base,
        "/api/config/no-such-section/broadcast",
        {"x": 1},
    )
    assert status == 404
    assert "error" in body


def test_get_section_psn_partial_includes_local_ips(live_server) -> None:
    """GET /section/psn must inject ``local_ips`` into the template – the
    template needs the list to render the source-IP dropdown. A regression
    here would render an empty selector."""
    _, base = live_server
    status, body = _get(base, "/section/psn")
    assert status == 200
    # Section template includes the PSN field labels.
    assert "psn" in body.lower()


def test_get_section_video_source_partial_includes_input_fragments(live_server) -> None:
    """GET /section/video_source merges in plugin-provided HTML fragments
    via ``_build_input_template_data`` – without that branch the per-input
    config UI would never render."""
    _, base = live_server
    status, body = _get(base, "/section/video_source")
    assert status == 200
    # Must mention at least one registered input by name.
    assert "rtsp" in body.lower() or "video" in body.lower()


def test_a_saved_picture_orientation_is_the_one_the_dropdown_shows(live_server) -> None:
    server, base = live_server
    status, _body = _post_form(
        base,
        "/section/video_source",
        {"video_source_type": "rtsp", "rtsp_url": "rtsp://192.0.2.20:554/stream1", "rtsp_orientation": "rotate_180"},
    )
    assert status == 200
    assert load_config(server.config_path).rtsp_orientation == "rotate_180"

    _, body = _get(base, "/section/video_source")
    dropdown = re.search(r'<select id="video-rtsp-orientation" name="rtsp_orientation">(.*?)</select>', body, re.S)
    assert dropdown is not None
    assert '<label for="video-rtsp-orientation">Picture orientation</label>' in body
    assert re.findall(r'<option value="(\w+)"( selected)?>([^<]+)</option>', dropdown.group(1)) == [
        ("normal", "", "Normal"),
        ("rotate_180", " selected", "Rotate 180°"),
        ("mirror_horizontal", "", "Mirror horizontally"),
        ("mirror_vertical", "", "Mirror vertically"),
    ]
    assert 'name="testpattern_orientation"' not in body


def test_update_grid_post_persists_and_renders_partial(live_server) -> None:
    server, base = live_server
    status, body = _post_form(
        base,
        "/section/grid",
        {"width": "25", "depth": "15", "origin_visible": "on"},
    )
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.grid.width == pytest.approx(25.0)
    assert saved.grid.depth == pytest.approx(15.0)
    assert saved.grid.origin_visible is True


def test_update_grid_post_toggles_visible(live_server) -> None:
    """The Show Grid checkbox: ticked -> True, omitted -> False. Omitting it
    must hide the grid, not silently preserve the prior True default."""
    server, base = live_server

    status, _ = _post_form(base, "/section/grid", {"width": "25"})
    assert status == 200
    assert load_config(server.config_path).grid.visible is False

    status, _ = _post_form(base, "/section/grid", {"width": "25", "visible": "on"})
    assert status == 200
    assert load_config(server.config_path).grid.visible is True


def test_update_marker_post_persists_visual_booleans(live_server) -> None:
    """POST /section/marker exercises the longest bool-fields list in the
    routes module. Boxes ticked → True, omitted → False."""
    server, base = live_server
    status, _ = _post_form(
        base,
        "/section/marker",
        {
            "ball_visible": "on",
            "crosshair_visible": "on",
            # z_line + ground_circle + ground_circle_filled all omitted
            # -> coerced to False.
        },
    )
    assert status == 200

    saved = load_config(server.config_path)
    assert saved.marker.ball_visible is True
    assert saved.marker.crosshair_visible is True
    assert saved.marker.z_line is False
    assert saved.marker.ground_circle is False


@pytest.mark.parametrize(("form", "want"), [({"predicted_position_visible": "on"}, True), ({}, False)])
def test_marker_save_sets_the_predicted_position_ghost(live_server, form: dict[str, str], want: bool) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.marker.predicted_position_visible = not want
    save_config(cfg, server.config_path)

    status, _ = _post_form(base, "/section/marker", {"ball_visible": "on", **form})

    assert status == 200
    assert load_config(server.config_path).marker.predicted_position_visible is want


@pytest.mark.parametrize("shown", [True, False])
def test_marker_visuals_renders_the_predicted_position_group(live_server, shown: bool) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.marker.predicted_position_visible = shown
    save_config(cfg, server.config_path)

    status, body = _get(base, "/section/marker")

    assert status == 200
    group = re.search(
        r'<div class="group">\s*<h3 class="group-title">Sent Position</h3>(.*?)</div>\s*</div>\s*</div>', body, re.S
    )
    assert group is not None
    field = re.search(r'<input[^>]*name="predicted_position_visible"[^>]*>', group.group(1))
    assert field is not None
    assert ("checked" in field.group(0)) is shown
    assert "Show where the outputs send it" in group.group(1)


@pytest.mark.parametrize(
    ("form", "want"),
    [
        ({"remote_input_visible": "on", "remote_output_visible": "on"}, (True, True)),
        ({"remote_output_visible": "on"}, (False, True)),
        ({}, (False, False)),
    ],
)
def test_marker_save_sets_how_remote_markers_are_viewed(
    live_server, form: dict[str, str], want: tuple[bool, bool]
) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.marker.remote_input_visible, cfg.marker.remote_output_visible = (not want[0], not want[1])
    save_config(cfg, server.config_path)

    status, _ = _post_form(base, "/section/marker", {"ball_visible": "on", **form})

    assert status == 200
    saved = load_config(server.config_path).marker
    assert (saved.remote_input_visible, saved.remote_output_visible) == want


@pytest.mark.parametrize(("view_input", "view_output"), [(True, False), (False, True)])
def test_marker_visuals_renders_the_remote_markers_group(live_server, view_input: bool, view_output: bool) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.marker.remote_input_visible, cfg.marker.remote_output_visible = view_input, view_output
    save_config(cfg, server.config_path)

    status, body = _get(base, "/section/marker")

    assert status == 200
    group = re.search(
        r'<div class="group">\s*<h3 class="group-title">Remote Markers</h3>(.*?)</div>\s*</div>\s*</div>\s*</div>',
        body,
        re.S,
    )
    assert group is not None
    for name, shown, label in (
        ("remote_input_visible", view_input, "View remote markers as input"),
        ("remote_output_visible", view_output, "View remote markers as output"),
    ):
        field = re.search(rf'<input[^>]*name="{name}"[^>]*>', group.group(1))
        assert field is not None
        assert ("checked" in field.group(0)) is shown
        assert label in group.group(1)


_PROFILE_TIMES = [
    (f"{profile}_{key}", hi)
    for profile in ("slow", "medium", "fast")
    for key, hi in (("prediction_ms", 1000), ("return_ms", 2000), ("smoothing_ms", 1000))
]


@pytest.mark.parametrize(("field", "hi"), _PROFILE_TIMES)
@pytest.mark.parametrize(("raw", "want"), [("120", 120), ("0", 0), ("-20", 0), ("99999", None)])
def test_movement_save_sets_a_profile_time(live_server, field: str, hi: int, raw: str, want: int | None) -> None:
    server, base = live_server

    status, _ = _post_form(base, "/section/movement", {field: raw})

    assert status == 200
    assert getattr(load_config(server.config_path).marker, field) == (hi if want is None else want)


@pytest.mark.parametrize(("field", "hi"), _PROFILE_TIMES)
def test_movement_save_keeps_a_profile_time_on_a_bad_value(live_server, field: str, hi: int) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    setattr(cfg.marker, field, 77)
    save_config(cfg, server.config_path)

    _post_form(base, "/section/movement", {field: "soon"})

    assert getattr(load_config(server.config_path).marker, field) == 77


@pytest.mark.parametrize(("raw", "want"), [("ahead", "ahead"), ("Marker", "marker"), ("jump", "glide")])
def test_movement_save_sets_a_reversal(live_server, raw: str, want: str) -> None:
    server, base = live_server

    _post_form(base, "/section/movement", {"slow_reversal": raw})

    assert load_config(server.config_path).marker.slow_reversal == want


def test_marker_movement_renders_the_profile_table_with_the_feature(live_server) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.marker.medium_return_ms, cfg.marker.fast_reversal = 1250, "marker"
    save_config(cfg, server.config_path)

    status, body = _get(base, "/section/movement")

    assert status == 200
    group = re.search(r'<div class="group" data-feature="output_prediction">(.*?)</table>', body, re.S)
    assert group is not None
    rows = re.findall(r'<th scope="row">(\w+)</th>', group.group(1))
    assert rows == ["Off", "Slow", "Medium", "Fast"]
    field = re.search(r'<input[^>]*name="medium_return_ms"[^>]*>', group.group(1))
    assert field is not None
    assert 'value="1250"' in field.group(0)
    assert 'data-suggested="150"' in field.group(0)
    reversal = re.search(r'<select name="fast_reversal".*?</select>', group.group(1), re.S)
    assert reversal is not None
    assert re.search(r'<option value="marker" selected>Jump to marker</option>', reversal.group(0))
    # Off is a row of text: nothing in it is saved.
    assert 'name="off_' not in body
    assert 'name="medium_return_ms"' not in _get(base, "/section/marker")[1]


def test_restore_suggested_values_fills_every_profile_field_from_its_suggestion(live_server) -> None:
    _, base = live_server

    body = _get(base, "/section/movement")[1]

    suggested = dict(re.findall(r'name="(\w+)"[^>]*data-suggested="(\w+)"', body))
    assert suggested == {
        "slow_prediction_ms": "200",
        "slow_return_ms": "250",
        "slow_smoothing_ms": "50",
        "slow_reversal": "glide",
        "medium_prediction_ms": "300",
        "medium_return_ms": "150",
        "medium_smoothing_ms": "0",
        "medium_reversal": "marker",
        "fast_prediction_ms": "300",
        "fast_return_ms": "150",
        "fast_smoothing_ms": "0",
        "fast_reversal": "ahead",
    }
    assert re.search(r'<button type="button" class="secondary small"[^>]*>Restore suggested values</button>', body)


def test_marker_save_preserves_the_control_frame(live_server) -> None:
    """The control frame lives on MarkerConfig but is rendered by the *movement*
    section, so saving a visual toggle must not reset the operator's controls."""
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.marker.control_frame = "heading"
    cfg.marker.control_heading = 90.0
    save_config(cfg, server.config_path)

    status, _ = _post_form(base, "/section/marker", {"ball_visible": "on"})
    assert status == 200
    saved = load_config(server.config_path).marker
    assert (saved.control_frame, saved.control_heading) == ("heading", pytest.approx(90.0))


@pytest.mark.parametrize("frame", ["stage", "heading", "camera", "screen"])
def test_movement_form_saves_the_control_frame(live_server, frame) -> None:  # noqa: ANN001
    server, base = live_server
    status, _ = _post_form(base, "/section/movement", {"control_frame": frame, "control_heading": "45"})
    assert status == 200
    saved = load_config(server.config_path).marker
    assert saved.control_frame == frame
    assert saved.control_heading == pytest.approx(45.0)


@pytest.mark.parametrize(("frame", "hidden"), [("heading", False), ("stage", True), ("screen", True)])
def test_movement_form_shows_the_heading_for_a_fixed_heading_only(live_server, frame, hidden) -> None:  # noqa: ANN001
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.marker.control_frame = frame
    save_config(cfg, server.config_path)

    status, body = _post_form(base, "/section/movement", {"control_frame": frame})
    assert status == 200
    field = re.search(r'<div class="field" id="movement-control-heading-field"([^>]*)>', body)
    assert field is not None
    assert ("hidden" in field.group(1)) is hidden
    assert re.search(rf'<option value="{frame}"\s+selected>', body)


def test_api_video_snapshot_returns_jpeg_when_provider_yields_bytes(
    tmp_path,
    monkeypatch,
) -> None:
    """Happy path for the preview snapshot endpoint: when a provider is
    wired and returns bytes, the route returns image/jpeg with cache-busting
    headers. Use a fresh ConfigWebServer (the live_server fixture wires no
    snapshot provider)."""
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    config_path = tmp_path / "config.toml"
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="SnapTest",
            preview_snapshot_provider=lambda: b"\xff\xd8\xff\xe0jpegbody",
            full_snapshot_provider=lambda: b"\xff\xd8\xff\xe0fulljpeg",
        )
    ) as (_server, base):
        with urllib.request.urlopen(f"{base}/api/video/snapshot", timeout=5) as r:
            assert r.status == 200
            assert r.headers.get("Content-Type", "").startswith("image/jpeg")
            assert r.headers.get("Cache-Control") == "no-store"
            assert r.read() == b"\xff\xd8\xff\xe0jpegbody"

        with urllib.request.urlopen(f"{base}/api/video/snapshot/full", timeout=5) as r:
            assert r.status == 200
            assert r.headers.get("Content-Type", "").startswith("image/jpeg")
            assert r.read() == b"\xff\xd8\xff\xe0fulljpeg"


def test_get_wizard_page_renders(live_server) -> None:
    _, base = live_server
    status, body = _get(base, "/wizard")
    assert status == 200
    assert len(body) > 200


def test_api_broadcast_section_rejects_malformed_json(live_server) -> None:
    _, base = live_server
    req = urllib.request.Request(
        f"{base}/api/config/camera/broadcast",
        data=b"{not json",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status = r.status
            body = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        status = e.code
        body = json.loads(e.read().decode() or "{}")
    assert status == 400
    assert "error" in body


def test_ndi_video_input_plugin_route_is_registered_and_callable(live_server) -> None:
    from openfollow.video.inputs import get_registry

    _, base = live_server

    registry = get_registry()
    if "ndi" not in registry:
        pytest.skip("NDI input plugin not registered in this build")

    status, body = _get(base, "/video-input/ndi/sources")
    assert status == 200
    # The handler renders an <option> for each discovered NDI source.
    # Empty source lists still emit the placeholder option, so the
    # tag presence is a stable assertion across hosts.
    assert "<option" in body


# ---------------------------------------------------------------------------
# /api/validate/<section>/<field> – on-blur validation
# ---------------------------------------------------------------------------


def test_validate_endpoint_valid_returns_empty_body(live_server) -> None:
    """A coercible value within bounds → 200 + empty body."""
    _, base = live_server
    status, body = _get(base, "/api/validate/camera/fov?fov=60")
    assert status == 200
    assert body == ""


def test_validate_endpoint_invalid_returns_error_span(live_server) -> None:
    """Out-of-range value → 200 + ``<span class="field-error-msg">…</span>``."""
    _, base = live_server
    status, body = _get(base, "/api/validate/camera/fov?fov=200")
    assert status == 200
    assert 'class="field-error-msg"' in body
    assert "FOV" in body


def test_validate_endpoint_type_error(live_server) -> None:
    _, base = live_server
    status, body = _get(base, "/api/validate/camera/fov?fov=wide")
    assert status == 200
    assert 'class="field-error-msg"' in body


@pytest.mark.parametrize(("saved_k2", "short"), [(0.0, True), (0.3, False)])
def test_validate_endpoint_reads_an_empty_lens_sibling_as_its_saved_value(live_server, saved_k2, short) -> None:
    # The save keeps the saved value of a field left empty, so the blur check judges that lens.
    _, base = live_server
    assert _post_json(base, "/api/config/camera", {"lens_k1": 0.0, "lens_k2": saved_k2})[0] == 200
    status, body = _get(base, "/api/validate/camera/lens_k1?lens_k1=-1.2&lens_k2=")
    assert status == 200
    assert ("This pair cannot follow the picture out to its corners." in body) is short


def test_validate_endpoint_names_a_lens_centre_that_stops_the_overlay_short(live_server) -> None:
    _, base = live_server
    status, body = _get(base, "/api/validate/camera/lens_cx?lens_cx=0.1&lens_k1=-0.9&lens_k2=0&lens_cy=0")
    assert status == 200
    assert "This lens centre stops the overlay short of the picture&#x27;s corners." in body


@pytest.mark.parametrize(
    ("posted", "saved"),
    [
        ({"lens_cx": "0.05", "lens_cy": "-0.02"}, (-0.3, 0.0, 0.05, -0.02)),
        ({"lens_cx": "7", "lens_cy": "abc"}, (-0.3, 0.0, 0.25, 0.0)),
        # Valid about the frame centre, not with this centre: the pair is pulled back
        # (1 - 0.9 t s reaches 0 at s = 1.1^2), the centre kept.
        ({"lens_k1": "-0.9", "lens_cx": "0.1"}, (-0.99 / 1.21, 0.0, 0.1, 0.0)),
    ],
)
def test_a_crafted_camera_post_saves_the_lens_centre_as_a_hand_edited_file_would(live_server, posted, saved) -> None:
    server, base = live_server
    status, _ = _post_form(base, "/section/camera", {"lens_k1": "-0.3", "lens_k2": "0", **posted})
    assert status == 200
    camera = load_config(server.config_path).camera
    assert (camera.lens_k1, camera.lens_k2, camera.lens_cx, camera.lens_cy) == pytest.approx(saved)


# The Camera tab's lens centre, in pixels of the live video.
_HD_1080 = 0.5 * (1920**2 + 1080**2) ** 0.5
_CENTRE = (28 / _HD_1080, -16 / _HD_1080)


@pytest.fixture()
def video_server(tmp_path, monkeypatch):
    """A station whose live video is 1920 x 1080, its lens centre 28 px right and 16 px up."""
    for cls in (discovery_module.BeaconSender, discovery_module.BeaconReceiver):
        monkeypatch.setattr(cls, "start", lambda self: None)
        monkeypatch.setattr(cls, "stop", lambda self: None)
    cfg = AppConfig()
    cfg.camera.lens_k1, cfg.camera.lens_k2 = -0.31, -0.01
    cfg.camera.lens_cx, cfg.camera.lens_cy = _CENTRE
    save_config(cfg, str(tmp_path / "config.toml"))
    stats: dict = {"video": {"resolution": {"width": 1920, "height": 1080}}}
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(tmp_path / "config.toml"),
            host="127.0.0.1",
            port=port,
            system_name="TestSystem",
            runtime_stats_provider=lambda: stats,
        )
    ) as (server, base):
        yield server, base, stats


def _camera_section(body: str) -> str:
    start = body.index('<form id="camera-section"')
    return body[start : body.index("</form>", start)]


def _readout(section: str) -> dict[str, str]:
    return dict(re.findall(r"<dt>(.*?)</dt>\s*<dd>(.*?)</dd>", section))


@pytest.mark.parametrize("path", ["/section/camera", "/"])
def test_the_camera_tab_shows_the_camera_and_edits_nothing(video_server, path: str) -> None:
    server, base, _ = video_server
    cfg = load_config(server.config_path)
    cfg.camera.pos_x, cfg.camera.pos_y, cfg.camera.pos_z = 1.5, -5.0, 4.0
    cfg.camera.pitch, cfg.camera.yaw, cfg.camera.roll, cfg.camera.fov = -20.25, 3.5, 0.0, 42.0
    save_config(cfg, server.config_path)
    _, body = _get(base, path)
    section = _camera_section(body)
    for editable in ("<input", "<select", "<textarea", '<button type="submit"', "hx-post"):
        assert editable not in section, editable
    # Its primary action opens the Setup Wizard, which sets everything shown.
    assert re.findall(r'class="[^"]*save-btn[^"]*"', section) == ['class="btn-link save-btn"']
    assert '<a href="/wizard" class="btn-link save-btn">Open Setup Wizard</a>' in section
    assert _readout(section) == {
        "Position X": "1.500 m",
        "Position Y": "-5.000 m",
        "Position Z": "4.000 m",
        "Pitch": "-20.25°",
        "Yaw": "3.50°",
        "Roll": "0.00°",
        "Horizontal Field of View": "42.00°",
        "Barrel / fisheye": "-0.310",
        "Corner correction": "-0.010",
        # Up is positive on the screen, y runs down in the config.
        "Right of the picture centre": "28 px",
        "Above the picture centre": "16 px",
        "Type": "None",
    }
    assert "onclick=\"broadcastSection('camera', this.form)\"" in section


def test_a_value_that_rounds_to_zero_reads_without_a_sign(video_server) -> None:
    server, base, _ = video_server
    cfg = load_config(server.config_path)
    cfg.camera.roll, cfg.camera.lens_k2 = -0.001, -0.0003
    save_config(cfg, server.config_path)
    _, body = _get(base, "/section/camera")
    readout = _readout(_camera_section(body))
    assert (readout["Roll"], readout["Corner correction"]) == ("0.00°", "0.000")


def test_the_camera_tab_shows_lengths_in_the_station_s_units(video_server) -> None:
    server, base, _ = video_server
    cfg = load_config(server.config_path)
    cfg.ui.unit_system, cfg.camera.pos_x = "imperial", 1.5
    save_config(cfg, server.config_path)
    _, body = _get(base, "/section/camera")
    assert _readout(_camera_section(body))["Position X"] == "4 ft 11.06 in"


def test_a_lens_centre_at_the_bound_reads_within_the_setup_wizard_s_bound(video_server) -> None:
    # At 1280 x 720 the bound is 183.58 px: rounding alone shows 184, one pixel past the Setup Wizard's 183.
    server, base, stats = video_server
    cfg = load_config(server.config_path)
    cfg.camera.lens_k1 = cfg.camera.lens_k2 = 0.0
    cfg.camera.lens_cx, cfg.camera.lens_cy = 0.25, 0.25
    save_config(cfg, server.config_path)
    stats["video"] = {"resolution": {"width": 1280, "height": 720}}
    _, body = _get(base, "/section/camera")
    readout = _readout(_camera_section(body))
    assert (readout["Right of the picture centre"], readout["Above the picture centre"]) == ("183 px", "-183 px")


@pytest.mark.parametrize("resolution", [{"width": 0, "height": 0}, None], ids=["no size", "no video stats"])
def test_without_video_the_lens_centre_reads_no_video(video_server, resolution) -> None:
    _, base, stats = video_server
    stats["video"] = {"resolution": resolution} if resolution else {}
    _, body = _get(base, "/section/camera")
    readout = _readout(_camera_section(body))
    assert (readout["Right of the picture centre"], readout["Above the picture centre"]) == ("No video", "No video")


def _pinned_camera(cfg: AppConfig, misses: dict[int, float], size: tuple[int, int] = (1920, 1080)) -> CameraConfig:
    """``cfg``'s camera with the Simple corners pinned where it sees them, lens included, each miss px to the right."""
    import numpy as np

    from openfollow.scene.solver import apply_overlay_distortion, camera_params, project_points

    cam = cfg.camera
    marks = _corner_marks()
    world = np.array([[m["x"], m["y"], m["z"]] for m in marks], dtype=np.float64)
    seen = apply_overlay_distortion(
        project_points(camera_params(cam), world, *size), *size, cam.lens_k1, cam.lens_k2, cam.lens_cx, cam.lens_cy
    )
    for mark, (x, y) in zip(marks, seen, strict=True):
        mark["pin"] = [(x + misses.get(mark["id"], 0.0)) / size[0], y / size[1]]
    return CameraConfig(**{**asdict(cam), "calibration_mode": "simple", "calibration_marks": marks})


_RECORDED = {
    "calibration_lens_rating": "good",
    "calibration_time": "2026-10-26T09:30:42-02:30",
    "calibration_source": "RTSP: rtsp://192.0.2.10/stream",
}


def test_the_calibration_column_shows_what_the_setup_wizard_recorded(video_server) -> None:
    server, base, _ = video_server
    cfg = load_config(server.config_path)
    cfg.camera = _pinned_camera(cfg, {1: 2.5, 3: 0.6})
    for name, value in _RECORDED.items():
        setattr(cfg.camera, name, value)
    cfg.camera.calibration_marks[1].pin = []
    save_config(cfg, server.config_path)
    _, body = _get(base, "/section/camera")
    section = _camera_section(body)
    readout = _readout(section[section.index('id="camera-calibration"') :])
    # The time reads as the browser that saved it wrote it, in its own offset.
    assert readout == {
        "Type": "Simple",
        "Calibrated": "2026-10-26 09:30",
        "Video source": "RTSP: rtsp://192.0.2.10/stream",
        "Lens rating": "Good",
        "Pinned": "3 of 4 corners",
        "Accuracy": "Within 2.5 px",
    }
    _, rows = _calibration_rows(section)
    assert [row[-1] for row in rows] == ["2.5 px", "–", "0.6 px", "0.0 px"]


@pytest.mark.parametrize(
    ("rating", "shown"),
    [
        ("excellent", "Excellent"),
        ("good", "Good"),
        ("fair", "Fair"),
        ("poor", "Poor"),
        ("user_input", "User input"),
        ("loaded", "Loaded"),
        ("opencv", "OpenCV calibration"),
    ],
)
def test_the_calibration_column_names_each_lens_rating(video_server, rating: str, shown: str) -> None:
    server, base, _ = video_server
    cfg = load_config(server.config_path)
    cfg.camera = _pinned_camera(cfg, {})
    cfg.camera.calibration_lens_rating = rating
    save_config(cfg, server.config_path)
    assert _readout(_camera_section(_get(base, "/section/camera")[1]))["Lens rating"] == shown


def test_a_calibration_without_a_record_shows_none_of_its_rows(video_server) -> None:
    server, base, _ = video_server
    cfg = load_config(server.config_path)
    cfg.camera = _pinned_camera(cfg, {})
    save_config(cfg, server.config_path)
    readout = _readout(_camera_section(_get(base, "/section/camera")[1]))
    assert not {"Calibrated", "Video source", "Lens rating"} & set(readout)
    assert (readout["Pinned"], readout["Accuracy"]) == ("4 corners", "Within 0.0 px")


def test_the_accuracy_is_counted_in_the_live_video_s_pixels(video_server) -> None:
    # The pins are fractions of the picture: a 3 px miss at 1920 wide is 2 px at 1280.
    server, base, stats = video_server
    cfg = load_config(server.config_path)
    cfg.camera = _pinned_camera(cfg, {2: 3.0})
    save_config(cfg, server.config_path)
    stats["video"] = {"resolution": {"width": 1280, "height": 720}}
    assert _readout(_camera_section(_get(base, "/section/camera")[1]))["Accuracy"] == "Within 2.0 px"


def test_the_accuracy_reads_no_video_without_a_picture(video_server) -> None:
    server, base, stats = video_server
    cfg = load_config(server.config_path)
    cfg.camera = _pinned_camera(cfg, {1: 2.0})
    save_config(cfg, server.config_path)
    stats["video"] = {}
    section = _camera_section(_get(base, "/section/camera")[1])
    assert _readout(section)["Accuracy"] == "No video"
    assert [row[-1] for row in _calibration_rows(section)[1]] == ["–"] * 4


def test_without_pins_there_is_no_accuracy(video_server) -> None:
    server, base, _ = video_server
    cfg = load_config(server.config_path)
    cfg.camera = _pinned_camera(cfg, {})
    for mark in cfg.camera.calibration_marks:
        mark.pin = []
    save_config(cfg, server.config_path)
    readout = _readout(_camera_section(_get(base, "/section/camera")[1]))
    assert readout["Pinned"] == "0 of 4 corners" and "Accuracy" not in readout


def test_a_recorded_video_source_is_shown_as_text(video_server) -> None:
    server, base, _ = video_server
    cfg = load_config(server.config_path)
    cfg.camera = _pinned_camera(cfg, {})
    cfg.camera.calibration_source = 'NDI®: <img src=x onerror="alert(1)">'
    save_config(cfg, server.config_path)
    section = _camera_section(_get(base, "/section/camera")[1])
    assert "<img" not in section
    assert _readout(section)["Video source"] == "NDI®: &lt;img src=x onerror=&quot;alert(1)&quot;&gt;"


_WIZARD_SAVE = {
    "calibration_mode": "simple",
    "calibration_marks": _corner_marks(),
    "calibration_time": "2026-10-25T11:04:00+01:00",
}


@pytest.mark.parametrize(
    ("source_type", "label", "recorded"),
    [
        ("rtsp", "rtsp://192.0.2.10/stream", "RTSP: rtsp://192.0.2.10/stream"),
        ("srt", "SRT srt://192.0.2.10:5000", "SRT srt://192.0.2.10:5000"),
        ("ndi", "Stage (Left)", "NDI®: Stage (Left)"),
        ("testpattern", "Media Gallery (Clip)", "Media Gallery (Clip)"),
        ("no_such_input", "Something", "Something"),
        ("rtsp", "", ""),
    ],
    ids=["rtsp", "srt", "ndi", "gallery", "unknown input", "no label"],
)
def test_a_setup_wizard_save_records_the_video_source_the_station_shows(
    video_server, source_type: str, label: str, recorded: str
) -> None:
    server, base, stats = video_server
    stats["video"] = {"resolution": {"width": 1920, "height": 1080}, "source_type": source_type, "source_label": label}
    status, _ = _post_json(base, "/api/config/camera", _WIZARD_SAVE)
    assert status == 200
    assert load_config(server.config_path).camera.calibration_source == recorded


def test_a_setup_wizard_save_without_video_stats_records_no_source(video_server) -> None:
    server, base, stats = video_server
    stats.clear()
    assert _post_json(base, "/api/config/camera", _WIZARD_SAVE)[0] == 200
    camera = load_config(server.config_path).camera
    assert (camera.calibration_time, camera.calibration_source) == ("2026-10-25T11:04:00+01:00", "")


@pytest.mark.parametrize(
    ("path", "data"),
    [
        ("/api/config/camera", {**_WIZARD_SAVE, "calibration_source": "SRT srt://192.0.2.20:5000"}),
        ("/api/config/camera?from=Peer", {**_WIZARD_SAVE, "calibration_source": "SRT srt://192.0.2.20:5000"}),
        ("/api/config/camera?from=Peer", _WIZARD_SAVE),
        ("/api/config/camera", {k: v for k, v in _WIZARD_SAVE.items() if k != "calibration_time"}),
    ],
    ids=["brought", "pushed", "pushed without", "no time"],
)
def test_only_a_setup_wizard_save_is_stamped_with_this_station_s_source(video_server, path: str, data: dict) -> None:
    """A source brought, or a push from a station that showed another, is never this station's."""
    server, base, stats = video_server
    stats["video"] = {
        "resolution": {"width": 1920, "height": 1080},
        "source_type": "rtsp",
        "source_label": "rtsp://192.0.2.10/s",
    }
    assert _post_json(base, path, data)[0] == 200
    assert load_config(server.config_path).camera.calibration_source == data.get("calibration_source", "")


def test_validate_endpoint_advisory_note(live_server) -> None:
    """Cross-field auto-correct surfaces as a ``field-note-msg`` span."""
    _, base = live_server
    status, body = _get(
        base,
        "/api/validate/movement/max_speed?max_speed=0.5&min_speed=2.0",
    )
    assert status == 200
    assert 'class="field-note-msg"' in body
    assert "Min Speed" in body


def test_validate_endpoint_inference_size_snap_note(live_server) -> None:
    _, base = live_server
    status, body = _get(
        base,
        "/api/validate/detection/inference_size?inference_size=200",
    )
    assert status == 200
    assert 'class="field-note-msg"' in body


_SYMBOL_HTML = '<svg class="btn-symbol-icon"'


def _get_checked(base: str, path: str, query: dict[str, str]) -> tuple[str, dict | None]:
    """Body plus the ``bindingChecked`` event of an ``HX-Trigger`` header, if any."""
    with urllib.request.urlopen(f"{base}{path}?{urllib.parse.urlencode(query)}", timeout=5) as r:
        header = r.headers.get("HX-Trigger")
        return r.read().decode(), (json.loads(header)["bindingChecked"] if header else None)


@pytest.mark.parametrize(
    ("style", "word", "symbol"),
    [("standard", "Y", False), ("nintendo", "Y", False), ("playstation", "Triangle", True)],
)
def test_validate_binding_notes_name_the_button_in_the_saved_style(live_server, style, word, symbol) -> None:
    """The notes use the saved style, as the selectors beside them do, whatever the form's unsaved choice."""
    _, base = live_server
    _post_form(base, "/section/gamepad", {"enabled": "true", "deadzone": "0.15", "button_name_style": style})
    unsaved = "playstation" if style != "playstation" else "standard"
    body, event = _get_checked(
        base,
        "/api/validate/gamepad/btn_reset",
        {"btn_reset": "Y", "btn_toggle_help": "Y", "btn_settings": "BACK", "button_name_style": unsaved},
    )
    [moved] = event["moved"]
    assert body.endswith("taken from Toggle Help</span>")
    assert (_SYMBOL_HTML in body) is symbol
    assert (_SYMBOL_HTML in moved["html"]) is symbol
    if symbol:
        assert f'<span class="visually-hidden">{word}</span>' in body
    else:
        assert f"{word} taken from Toggle Help" in body
    # Once the button moves on, the note reads as plain words.
    assert f'data-lost-text="{word} was taken"' in moved["html"]


@pytest.mark.parametrize(("button", "word"), [("BACK", "Minus"), ("START", "Plus")])
def test_a_nintendo_mark_in_a_binding_note_is_spelled_out(live_server, button: str, word: str) -> None:
    """A lone "-" in the red note would read as the unbound option's dash."""
    _, base = live_server
    _post_form(base, "/section/gamepad", {"enabled": "true", "deadzone": "0.15", "button_name_style": "nintendo"})
    body, event = _get_checked(
        base,
        "/api/validate/gamepad/btn_reset",
        {"btn_reset": button, "btn_toggle_help": button, "btn_settings": "" if button == "BACK" else "BACK"},
    )
    [moved] = event["moved"]
    assert f"{word} taken from Toggle Help" in body
    assert f"{word} moved to Reset Marker" in moved["html"]
    assert f'data-lost-text="{word} was taken"' in moved["html"]


def test_validate_binding_takes_a_shared_button_and_names_both_fields(live_server) -> None:
    _, base = live_server
    body, event = _get_checked(
        base, "/api/validate/gamepad/btn_reset", {"btn_reset": "Y", "btn_toggle_help": "Y", "btn_settings": "BACK"}
    )
    assert 'class="field-note-msg"' in body
    assert "Y taken from Toggle Help" in body
    assert event["field"] == "btn_reset"
    [moved] = event["moved"]
    assert (moved["field"], moved["unbound"]) == ("btn_toggle_help", "")
    assert 'class="field-warn-msg"' in moved["html"]
    assert "Y moved to Reset Marker" in moved["html"]
    assert 'data-moved-to="btn_reset"' in moved["html"]
    assert 'data-lost-text="Y was taken"' in moved["html"]


@pytest.mark.parametrize(
    ("path", "query"),
    [
        ("/api/validate/gamepad/btn_reset", {"btn_reset": "START", "btn_toggle_help": "Y"}),
        ("/api/validate/gamepad/btn_menu_cancel", {"btn_menu_cancel": "B", "btn_toggle_zones": "B"}),
    ],
)
def test_validate_binding_without_a_clash_takes_nothing(live_server, path: str, query: dict[str, str]) -> None:
    _, base = live_server
    body, event = _get_checked(base, path, query)
    assert body == ""
    assert event["moved"] == []


def test_validate_binding_key_takes_the_key(live_server) -> None:
    _, base = live_server
    body, event = _get_checked(base, "/api/validate/keyboard/key_reset", {"key_reset": "h", "key_toggle_help": "h"})
    assert "H taken from Toggle Help" in body
    assert event["moved"][0]["field"] == "key_toggle_help"


def test_validate_binding_invalid_key_is_an_error_and_takes_nothing(live_server) -> None:
    _, base = live_server
    body, event = _get_checked(base, "/api/validate/keyboard/key_reset", {"key_reset": "w", "key_toggle_help": "w"})
    assert 'class="field-error-msg"' in body
    assert event is None


def test_validate_binding_mouse3d_button_takes_the_index(live_server) -> None:
    _, base = live_server
    body, event = _get_checked(
        base, "/api/validate/mouse3d/btn_reset", {"btn_reset": "0", "btn_next_marker": "0", "btn_prev_marker": "1"}
    )
    assert "Button 0 taken from Next marker" in body
    assert [m["field"] for m in event["moved"]] == ["btn_next_marker"]


def test_validate_fader_stick_on_the_move_stick_is_an_error(live_server) -> None:
    _, base = live_server
    body, event = _get_checked(
        base, "/api/validate/gamepad/marker_fader_stick", {"marker_fader_stick": "left_y", "move_xy_stick": "left"}
    )
    assert 'class="field-error-msg"' in body
    assert "Left Stick moves the marker (Move X/Y)." in body
    assert event is None


def test_validate_move_stick_takes_the_fader_stick(live_server) -> None:
    _, base = live_server
    body, event = _get_checked(
        base, "/api/validate/gamepad/move_xy_stick", {"move_xy_stick": "right", "marker_fader_stick": "right_y"}
    )
    assert "Right Stick Y taken from Marker fader stick" in body
    assert event["moved"][0]["field"] == "marker_fader_stick"
    assert "Right Stick Y moved to Move X/Y" in event["moved"][0]["html"]


def test_validate_move_stick_leaving_the_fader_stick_rechecks_it(live_server) -> None:
    _, base = live_server
    body, event = _get_checked(
        base, "/api/validate/gamepad/move_xy_stick", {"move_xy_stick": "right", "marker_fader_stick": "left_y"}
    )
    assert body == ""
    assert event == {"field": "move_xy_stick", "moved": [], "recheck": ["marker_fader_stick"]}


@pytest.mark.parametrize(
    ("field", "value", "caution"),
    [
        ("trigger.button", "Y", "Also 'Toggle Help' on gamepad input"),
        ("trigger.button", "A", ""),
        ("trigger.key", "x", "Also 'Reset Marker' on keyboard input"),
        ("trigger.key", "p", ""),
    ],
)
def test_validate_osc_trigger_on_an_action_input_is_a_caution(
    live_server, field: str, value: str, caution: str
) -> None:
    _, base = live_server
    status, body = _get(base, f"/api/validate/osc_binding/{field}?{urllib.parse.urlencode({field: value})}")
    assert status == 200
    if caution:
        assert 'class="field-caution-msg"' in body
        assert caution in html.unescape(body)
    else:
        assert body == ""


def test_validate_osc_trigger_ignores_a_switched_off_gamepad(live_server, tmp_path) -> None:
    config = AppConfig()
    config.controller.enabled = False
    save_config(config, str(tmp_path / "config.toml"))
    _, base = live_server
    _status, body = _get(base, "/api/validate/osc_binding/trigger.button?trigger.button=B")
    assert body == ""


def test_validate_endpoint_unknown_section_returns_404(live_server) -> None:
    _, base = live_server
    status, _body = _get(base, "/api/validate/nope/fov?fov=60")
    assert status == 404


def test_validate_endpoint_unknown_field_returns_404(live_server) -> None:
    _, base = live_server
    status, _body = _get(base, "/api/validate/camera/unknown?unknown=1")
    assert status == 404


def test_validate_endpoint_html_escapes_error_text(live_server) -> None:
    """Error copy is HTML-escaped so injected markup can't break the swap."""
    _, base = live_server
    # ``detection/model`` has a max_len rule, so an over-long value trips an
    # error whose text is HTML-escaped before it lands in the swap target.
    status, body = _get(
        base,
        "/api/validate/detection/model?model=" + ("x" * 600),
    )
    assert status == 200
    assert "<script>" not in body


def test_validate_endpoint_requires_auth(pin_protected_server) -> None:
    _, base, _pin = pin_protected_server
    status, _body = _get(base, "/api/validate/camera/fov?fov=60")
    assert status == 401


def test_validate_reuses_request_scoped_config_cache(live_server) -> None:
    _, base = live_server
    status, body = _get(
        base,
        "/api/validate/general/update_service_name?update_service_name=openfollow",
    )
    assert status == 200
    # A valid service name passes – the response body is empty (no error span).
    assert body == ""


class _CountingCache:
    """Stands in for the request config cache, counting the copies taken."""

    def __init__(self) -> None:
        from openfollow.web.config_cache import ParsedConfigCache

        self._real = ParsedConfigCache()
        self.taken = 0

    def load(self, path: str):  # noqa: ANN201 - returns the real cache's AppConfig
        self.taken += 1
        return self._real.load(path)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/", 200),
        ("/api/markers/catalog", 200),
        # Polled every 250 ms while a MIDI capture runs; the row lookup reads the config.
        ("/section/osc/midi/learn/poll/no-such-row", 404),
        ("/section/midi", 200),
        ("/section/midi/faders/1/detail", 200),
    ],
)
def test_a_request_takes_one_copy_of_the_config_and_parses_nothing_itself(
    live_server, monkeypatch, path, expected
) -> None:
    """``_check_auth`` (before_request) takes the request's copy; the handler reuses it."""
    import openfollow.web.routes as routes_mod

    server, base = live_server
    save_config(AppConfig(), server.config_path)
    cache = _CountingCache()
    parses: list[str] = []
    real_load = routes_mod.load_config_for_save
    monkeypatch.setattr(routes_mod, "_CONFIG_CACHE", cache)
    monkeypatch.setattr(routes_mod, "load_config_for_save", lambda p: parses.append(p) or real_load(p))
    status, _ = _get(base, path)
    assert status == expected
    assert cache.taken == 1
    assert parses == []


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/section/osc/midi/learn/arm/no-such-row", 404),
        ("/section/midi/faders/99", 200),
    ],
)
def test_a_midi_post_that_writes_nothing_parses_nothing_itself(live_server, monkeypatch, path, expected) -> None:
    import openfollow.web.routes as routes_mod

    server, base = live_server
    save_config(AppConfig(), server.config_path)
    cache = _CountingCache()
    parses: list[str] = []
    real_load = routes_mod.load_config_for_save
    monkeypatch.setattr(routes_mod, "_CONFIG_CACHE", cache)
    monkeypatch.setattr(routes_mod, "load_config_for_save", lambda p: parses.append(p) or real_load(p))
    status, _ = _post_form(base, path, {})
    assert status == expected
    assert cache.taken == 1
    assert parses == []


# ---------------------------------------------------------------------------
# ``/api/validate/zone/<field>`` endpoints serve the four per-zone OSC address fields
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    [
        "osc_address_first_entry",
        "osc_address_additional_entry",
        "osc_address_partial_exit",
        "osc_address_final_exit",
    ],
)
def test_validate_zone_osc_field_valid_returns_empty(live_server, field) -> None:
    _, base = live_server
    status, body = _get(
        base,
        f"/api/validate/zone/{field}?{field}=/zone/enter",
    )
    assert status == 200
    assert body == ""


@pytest.mark.parametrize(
    "field",
    [
        "osc_address_first_entry",
        "osc_address_additional_entry",
        "osc_address_partial_exit",
        "osc_address_final_exit",
    ],
)
def test_validate_zone_osc_field_quoted_args_valid(live_server, field) -> None:
    """Quoted args (e.g. /cmd "Go Cue 1" 1.5) pass blur validation."""
    _, base = live_server
    raw = '/cmd "Go Cue 1" 1.5'
    status, body = _get(
        base,
        f"/api/validate/zone/{field}?{field}=" + urllib.parse.quote(raw, safe=""),
    )
    assert status == 200
    assert body == ""


@pytest.mark.parametrize(
    "field",
    [
        "osc_address_first_entry",
        "osc_address_additional_entry",
        "osc_address_partial_exit",
        "osc_address_final_exit",
    ],
)
def test_validate_zone_osc_field_unclosed_quote_returns_error(
    live_server,
    field,
) -> None:
    """Unclosed quote → ``field-error-msg`` so the JS handler can flip
    aria-invalid and surface the message inline."""
    _, base = live_server
    raw = '/cmd "unclosed'
    status, body = _get(
        base,
        f"/api/validate/zone/{field}?{field}=" + urllib.parse.quote(raw, safe=""),
    )
    assert status == 200
    assert 'class="field-error-msg"' in body
    assert "Unclosed quote" in body


@pytest.mark.parametrize(
    ("field", "raw", "valid"),
    [
        ("z_offset", "0.4", True),
        ("z_offset", "-10", True),
        ("z_offset", "20.5", False),
        ("z_offset", "abc", False),
        ("height_transition_s", "0", True),
        ("height_transition_s", "10", True),
        ("height_transition_s", "-0.1", False),
        ("height_transition_s", "11", False),
        ("height_transition_s", "abc", False),
    ],
)
def test_validate_zone_height_fields(live_server, field: str, raw: str, valid: bool) -> None:
    _, base = live_server
    status, body = _get(base, f"/api/validate/zone/{field}?{field}={raw}")
    assert status == 200
    assert (body == "") is valid
    assert ('class="field-error-msg"' in body) is not valid


def test_validate_zone_z_offset_reads_an_imperial_length(live_server) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.ui.unit_system = "imperial"
    save_config(cfg, server.config_path)
    ok = _get(base, "/api/validate/zone/z_offset?z_offset=" + urllib.parse.quote("1 ft 6 in"))
    too_high = _get(base, "/api/validate/zone/z_offset?z_offset=" + urllib.parse.quote("70 ft"))
    assert ok == (200, "")
    assert 'class="field-error-msg"' in too_high[1]


def test_validate_zone_unknown_field_returns_404(live_server) -> None:
    """A field not in ``FIELD_RULES["zone"]`` (e.g. ``name``) returns
    404. The JS hookup only attaches blur handlers to the four registered
    OSC address fields, so this only catches a future drift where a new
    field name lands in the JS without a matching FIELD_RULES entry."""
    _, base = live_server
    status, _body = _get(base, "/api/validate/zone/name?name=foo")
    assert status == 404


# ===========================================================================
# Privilege broker web surface (modal, submit, cancel, install)
# ===========================================================================


def test_privilege_password_modal_renders_empty_when_idle(live_server) -> None:
    """The polling GET returns an empty partial when no broker call is
    parked – the global modal container in base.tpl then renders no
    overlay."""
    _server, base = live_server
    status, body = _get(base, "/system/privilege/password/modal")
    assert status == 200
    # Empty partial = no input element, no submit button.
    assert "privilege-password-input" not in body


def test_privilege_password_modal_renders_when_pending(live_server) -> None:
    server, base = live_server
    server._command_queue.request_privilege_password(
        reason="Apply network changes",
        capability_name="network.nm.con_mod",
    )
    status, body = _get(base, "/system/privilege/password/modal")
    assert status == 200
    assert "privilege-password-input" in body
    assert "Apply network changes" in body


def test_privilege_password_submit_forwards_to_queue(live_server) -> None:
    server, base = live_server
    server._command_queue.request_privilege_password(
        reason="x",
        capability_name="y",
    )
    status, _body = _post_form(
        base,
        "/system/privilege/password",
        {"password": "hunter2"},
    )
    assert status == 200
    assert server._command_queue.consume_privilege_password(timeout=0.5) == "hunter2"


def test_privilege_password_submit_empty_is_treated_as_cancel(live_server) -> None:
    server, base = live_server
    server._command_queue.request_privilege_password(
        reason="x",
        capability_name="y",
    )
    status, _body = _post_form(
        base,
        "/system/privilege/password",
        {"password": ""},
    )
    assert status == 200
    assert server._command_queue.consume_privilege_password(timeout=0.5) is None


def test_privilege_password_submit_noop_when_no_prompt(live_server) -> None:
    server, base = live_server
    status, _body = _post_form(
        base,
        "/system/privilege/password",
        {"password": "hunter2"},
    )
    assert status == 200
    # Now request a prompt and verify the consume is empty (nothing
    # was leaked from the prior submit).
    server._command_queue.request_privilege_password(
        reason="x",
        capability_name="y",
    )
    assert server._command_queue.consume_privilege_password(timeout=0.05) is None


def test_privilege_password_cancel_route_wakes_worker(live_server) -> None:
    server, base = live_server
    server._command_queue.request_privilege_password(
        reason="x",
        capability_name="y",
    )
    status, _body = _post_form(base, "/system/privilege/password/cancel", {})
    assert status == 200
    assert server._command_queue.consume_privilege_password(timeout=0.5) is None


def test_privilege_password_cancel_noop_when_idle(live_server) -> None:
    """Cancel with no pending prompt is a no-op – guards against a
    stray browser click clobbering a future prompt's state."""
    _server, base = live_server
    status, body = _post_form(base, "/system/privilege/password/cancel", {})
    assert status == 200
    # Empty partial body since pending=None.
    assert "privilege-password-input" not in body


def test_general_network_state_route_returns_partial(live_server) -> None:
    """Network sub-section polls /section/general/network_state every 5s, keeping PIN input intact."""
    _server, base = live_server
    status, body = _get(base, "/section/general/network_state")
    assert status == 200
    # The partial renders the unavailable banner when no state
    # provider is wired (the live_server fixture doesn't pass one),
    # so we assert on that – the contract is "always 200, always
    # the partial shape" regardless of provider availability.
    assert "Network state unavailable" in body or "network-state-card" in body


# ---------------------------------------------------------------------------
# CSRF / DNS-rebind: Origin/Host check on state-changing requests
# ---------------------------------------------------------------------------


def _post_status_with_headers(base, path, *, extra_headers, method="POST", data=b"{}"):
    req = urllib.request.Request(
        f"{base}{path}",
        data=data,
        headers={"Content-Type": "application/json", **extra_headers},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_csrf_foreign_origin_on_post_is_refused(pin_protected_server) -> None:
    """A state-changing POST carrying a foreign Origin (cross-site / DNS-
    rebind) is rejected 403 before the cookie check."""
    _, base, _ = pin_protected_server
    status = _post_status_with_headers(base, "/api/restart", extra_headers={"Origin": "http://evil.example.com"})
    assert status == 403


def test_csrf_foreign_referer_on_post_is_refused(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    status = _post_status_with_headers(base, "/api/restart", extra_headers={"Referer": "http://evil.example.com/x"})
    assert status == 403


def test_csrf_absent_origin_falls_through_to_auth(pin_protected_server) -> None:
    """No Origin/Referer (non-browser client) → Host check skipped, request
    reaches the cookie gate (401 without a cookie), NOT 403."""
    _, base, _ = pin_protected_server
    assert _post_status_with_headers(base, "/api/restart", extra_headers={}) == 401


def test_csrf_device_origin_allowed_reaches_auth(pin_protected_server) -> None:
    """An Origin naming the device itself (loopback) passes the Host check
    and reaches the cookie gate (401), not 403."""
    _, base, _ = pin_protected_server
    assert _post_status_with_headers(base, "/api/restart", extra_headers={"Origin": base}) == 401


def test_csrf_origin_null_is_a_foreign_origin(pin_protected_server) -> None:
    """A sandboxed frame or a local file sends it; the station's own pages never do."""
    _, base, _ = pin_protected_server
    assert _post_status_with_headers(base, "/api/restart", extra_headers={"Origin": "null"}) == 403


def test_csrf_unparseable_origin_treated_as_absent(pin_protected_server) -> None:
    """An invalid-IPv6 Origin makes ``urlsplit().hostname`` raise ValueError →
    treated as no Origin (allowed through to the cookie gate)."""
    _, base, _ = pin_protected_server
    assert _post_status_with_headers(base, "/api/restart", extra_headers={"Origin": "http://[::1]bad:80"}) == 401


def test_csrf_safe_method_ignores_foreign_origin(pin_protected_server) -> None:
    """GET (safe method) is never Host-gated; a foreign Origin on a read must
    not 403 – it falls through to normal auth (401)."""
    _, base, _ = pin_protected_server
    status = _post_status_with_headers(
        base, "/api/config", extra_headers={"Origin": "http://evil.example.com"}, method="GET", data=None
    )
    assert status != 403


# ---------------------------------------------------------------------------
# A change made through a name the station does not accept
# ---------------------------------------------------------------------------

_REFUSED_ORIGIN = "http://station.example.com"
_REFUSED_SENTENCE = "This station does not accept changes made through station.example.com."


def _raw_request(base, path, *, headers, method="POST", data=b""):
    req = urllib.request.Request(
        f"{base}{path}", data=None if method == "GET" else data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode(), dict(r.headers.items())
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), dict(e.headers.items())


@pytest.mark.parametrize(
    "headers",
    [
        {"HX-Request": "true", "Sec-Fetch-Mode": "navigate", "Accept": "text/html"},
        {"Sec-Fetch-Mode": "cors", "Accept": "text/html"},
        {"Accept": "*/*"},
    ],
    ids=["htmx", "fetch", "no-fetch-metadata"],
)
def test_a_scripted_change_through_an_unaccepted_name_is_refused_with_the_reason(live_server, headers) -> None:
    server, base = live_server
    status, body, response_headers = _raw_request(base, "/api/restart", headers={"Origin": _REFUSED_ORIGIN, **headers})
    assert status == 403
    assert response_headers["Content-Type"].startswith("application/json")
    # The test server is reached over loopback, which is no address to offer a browser.
    assert json.loads(body) == {"error": _REFUSED_SENTENCE, "action": "Open it by its IP address.", "href": None}
    assert server.check_restart_requested() is False


@pytest.mark.parametrize(
    "headers",
    [{"Sec-Fetch-Mode": "navigate", "Accept": "text/html"}, {"Accept": "text/html,application/xhtml+xml"}],
    ids=["fetch-metadata", "accept-only"],
)
def test_a_plain_form_post_through_an_unaccepted_name_gets_a_page_saying_why(live_server, headers) -> None:
    _, base = live_server
    status, body, response_headers = _raw_request(base, "/logout", headers={"Origin": _REFUSED_ORIGIN, **headers})
    assert status == 403
    assert response_headers["Content-Type"].startswith("text/html")
    assert _REFUSED_SENTENCE in body
    assert "Settings here can be viewed but not saved." in body
    assert "<h2>Not saved</h2>" in body


def test_saves_through_the_configured_fqdn_work_from_the_next_request(live_server) -> None:
    """The name is read from the config on every request, so it takes effect without a
    restart, and it opens exactly that one name, not every name."""
    server, base = live_server
    form = {"HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded"}
    rename = urllib.parse.urlencode({"psn_system_name": "Stage Left"}).encode()
    via_fqdn = {**form, "Origin": "http://of-1.stage.example.com"}

    assert _raw_request(base, "/section/general", headers=via_fqdn, data=rename)[0] == 403

    name_it = urllib.parse.urlencode({"station_fqdn": "Of-1.Stage.Example.COM."}).encode()
    assert _raw_request(base, "/section/general", headers={**form, "Origin": base}, data=name_it)[0] == 200
    assert load_config(server.config_path).station_fqdn == "of-1.stage.example.com"

    assert _raw_request(base, "/section/general", headers=via_fqdn, data=rename)[0] == 200
    assert load_config(server.config_path).psn_system_name == "Stage Left"
    elsewhere = {**form, "Origin": _REFUSED_ORIGIN}
    assert _raw_request(base, "/section/general", headers=elsewhere, data=rename)[0] == 403


def test_the_fqdn_field_is_saved_and_redrawn_with_the_station_settings_form(live_server) -> None:
    """It sits in Advanced Settings, outside the name and PIN form: ``form=`` puts it in
    that form's POST, and the form re-renders the field's group out of band."""
    server, base = live_server
    save_config(AppConfig(station_fqdn="of-1.stage.example.com"), server.config_path)
    status, body = _get(base, "/")
    assert status == 200
    form = re.search(r'<form id="general-network-section"[^>]*>', body)
    assert form is not None
    assert 'hx-select-oob="#general-station-fqdn-row"' in form.group(0)
    group = body[body.index('id="general-station-fqdn-row"') :]
    field = re.search(r'<input id="general-station-fqdn"[^>]*>', group)
    assert field is not None
    assert 'form="general-network-section"' in field.group(0)
    assert 'value="of-1.stage.example.com"' in field.group(0)
    assert body.index('id="general-station-fqdn-row"') > body.index("<summary>Advanced Settings</summary>")
    assert '<button type="submit" form="general-network-section" class="save-btn">Save</button>' in body


@pytest.mark.parametrize(
    ("posted", "reason"),
    [
        ("of-1", "Enter the full name with its domain, such as of-1.stage.example.com."),
        ("of-1.local", "Names under .local are mDNS names, and the station already answers to its own."),
        (".", "Enter the full name with its domain, such as of-1.stage.example.com."),
    ],
    ids=["one-label", "mdns", "root-only"],
)
def test_a_refused_fqdn_fails_the_whole_save_and_says_why(live_server, posted: str, reason: str) -> None:
    """Quietly keeping the stored name re-rendered the field with it and wiped the error, so
    a Save clicked before the blur check answered read as the station rewriting the name."""
    server, base = live_server
    save_config(AppConfig(station_fqdn="of-1.stage.example.com"), server.config_path)
    form = {"HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded", "Origin": base}
    body = urllib.parse.urlencode({"psn_system_name": "Stage Left", "station_fqdn": posted}).encode()
    status, text, headers = _raw_request(base, "/section/general", headers=form, data=body)
    assert status == 422
    assert headers["Content-Type"].startswith("application/json")
    assert json.loads(text) == {"error": f"Custom domain name: {reason}", "action": ""}
    stored = load_config(server.config_path)
    assert (stored.station_fqdn, stored.psn_system_name) == ("of-1.stage.example.com", AppConfig().psn_system_name)


@pytest.mark.parametrize("posted", ["Stage2027", "12 34", "1" * 33, "\u0661\u0662", "   "])
def test_a_refused_pin_fails_the_whole_save_and_says_why(live_server, posted: str) -> None:
    """Answered as saved, the page would stay open to everyone while the operator believes it has a PIN."""
    server, base = live_server
    form = {"HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded", "Origin": base}
    body = urllib.parse.urlencode({"psn_system_name": "Stage Left", "web_pin": posted}).encode()
    status, text, _headers = _raw_request(base, "/section/general", headers=form, data=body)
    assert status == 422
    error = "Web access PIN: use 1 to 32 digits, or leave it empty for no PIN."
    assert json.loads(text) == {"error": error, "action": ""}
    stored = load_config(server.config_path)
    assert (stored.web_pin, stored.psn_system_name) == ("", AppConfig().psn_system_name)


def test_a_pin_written_into_the_config_by_hand_does_not_block_a_save(live_server) -> None:
    """The page sends the stored PIN back with every save."""
    server, base = live_server
    save_config(AppConfig(web_pin="stage2027"), server.config_path)
    form = {
        "HX-Request": "true",
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": base,
        "Cookie": _login_cookie(base, "stage2027"),
    }
    body = urllib.parse.urlencode({"psn_system_name": "Stage Left", "web_pin": "stage2027"}).encode()
    assert _raw_request(base, "/section/general", headers=form, data=body)[0] == 200
    stored = load_config(server.config_path)
    assert (stored.web_pin, stored.psn_system_name) == ("stage2027", "Stage Left")


@pytest.mark.parametrize("posted", ["2468", " 2468 "])
def test_a_valid_pin_is_stored(live_server, posted: str) -> None:
    server, base = live_server
    form = {"HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded", "Origin": base}
    body = urllib.parse.urlencode({"web_pin": posted}).encode()
    assert _raw_request(base, "/section/general", headers=form, data=body)[0] == 200
    assert load_config(server.config_path).web_pin == "2468"


def test_the_station_settings_box_rings_on_save_not_just_its_name_form(live_server) -> None:
    """Save writes the FQDN from Advanced Settings too, so the green or red ring has to go
    around the box that holds it: the name and PIN form must not be a ring box of its own."""
    _, base = live_server
    _, body = _get(base, "/")
    form = re.search(r'<form id="general-network-section"[^>]*>', body)
    assert form is not None
    assert "save-flash" not in form.group(0)
    box_start = body.rindex('<div class="section"', 0, form.start())
    box_end = body.find('<div class="section"', form.end())
    box = body[box_start : box_end if box_end != -1 else len(body)]
    assert 'data-help="general-station"' in box[:300]
    assert 'id="general-station-fqdn"' in box
    assert '<button type="submit" form="general-network-section" class="save-btn">Save</button>' in box


def test_station_settings_never_wait_on_interface_state(live_server, monkeypatch) -> None:
    """Reading every interface's state cost each Save a few hundred milliseconds on a station,
    and the General tab renders nothing from it: the Network block fetches its own."""
    server, base = live_server
    reads: list[str] = []
    monkeypatch.setattr(server, "get_network_state", lambda: reads.append("read"))
    form = {"HX-Request": "true", "Content-Type": "application/x-www-form-urlencoded", "Origin": base}
    rename = urllib.parse.urlencode({"psn_system_name": "Stage Left"}).encode()
    assert _raw_request(base, "/section/general", headers=form, data=rename)[0] == 200
    assert _get(base, "/section/general")[0] == 200
    assert _get(base, "/")[0] == 200
    assert reads == []


@pytest.mark.parametrize(
    ("hostname", "shown"), [("openfollow-noble-bear", 'value="openfollow-noble-bear.local"'), ("localhost", 'value=""')]
)
def test_the_mdns_address_is_shown_beside_the_custom_domain_name(
    live_server, monkeypatch, hostname: str, shown: str
) -> None:
    """Read-only, and the running hostname's: the name avahi answers on, not the slug the config asks for."""
    monkeypatch.setattr("openfollow.privilege.device_repair.current_hostname", lambda: hostname)
    _, base = live_server
    _, body = _get(base, "/")
    row = body[body.index('id="general-station-fqdn-row"') : body.index('id="general-station-fqdn"')]
    field = re.search(r'<input id="general-mdns-address"[^>]*>', row)
    assert field is not None
    assert shown in field.group(0)
    assert "disabled" in field.group(0) and "name=" not in field.group(0)


def test_the_station_settings_box_draws_one_rule_before_the_features(live_server) -> None:
    """A ``.group`` draws a rule under itself unless it is the last in its container: name, PIN
    and display units hold one group, the Surface Lock another, and Advanced Settings two,
    ruled off before the Features table."""
    _, base = live_server
    _, body = _get(base, "/")
    start = body.index('data-fold-key="general-station"')
    box = body[start : body.index('data-fold-key="general-network-interface"', start)]
    assert box.count('class="group"') == 4
    assert box.count('<div id="features-section" class="group"') == 1
    advanced = box[box.index('<details class="inline-advanced">') : box.index("</details>")]
    assert advanced.index('class="group"') < advanced.index('<div id="features-section" class="group"')
    assert "group--divider" not in box


def test_the_save_ring_outlives_its_animation(live_server) -> None:
    """Removing ``saved`` before ``flash-green`` ends makes the ring jump to its end state."""
    _, base = live_server
    _, body = _get(base, "/")
    animation_s = float(re.search(r"\.save-flash\.saved \{ animation: flash-green ([0-9.]+)s; \}", body).group(1))
    settle = body[body.index("htmx:afterSettle', (e) =>") :]
    delay_ms = int(re.search(r"ring\.classList\.remove\('saved'\); \}, (\d+)\);", settle).group(1))
    assert delay_ms > animation_s * 1000


@pytest.mark.parametrize(("fqdn", "shown"), [("of-1.stage.example.com", True), ("", False)])
def test_what_dhcp_could_not_do_is_shown_under_the_custom_domain_name(live_server, fqdn: str, shown: bool) -> None:
    server, base = live_server
    save_config(AppConfig(station_fqdn=fqdn), server.config_path)
    server._station_fqdn_problems_provider = lambda: ("Profile 'Wired connection 1' was not updated.",)
    _, body = _get(base, "/")
    row = body[
        body.index('id="general-station-fqdn-row"') : body.index(
            '<div class="row">', body.index('id="general-station-fqdn-row"')
        )
    ]
    assert ("Not every interface sends this name by DHCP." in row) is shown
    assert ("Profile &#039;Wired connection 1&#039; was not updated." in row) is shown


def test_a_failing_dhcp_problems_provider_costs_nothing(live_server) -> None:
    server, base = live_server

    def _boom() -> tuple[str, ...]:
        raise RuntimeError("services gone")

    server._station_fqdn_problems_provider = _boom
    assert server.get_station_fqdn_problems() == ()
    assert _get(base, "/")[0] == 200


def test_a_refused_unlock_says_why_on_the_login_page(pin_protected_server) -> None:
    _, base, pin = pin_protected_server
    status, body, response_headers = _raw_request(
        base,
        "/login",
        headers={
            "Origin": _REFUSED_ORIGIN,
            "Sec-Fetch-Mode": "navigate",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data=urllib.parse.urlencode({"pin": pin}).encode(),
    )
    assert status == 403
    assert f"Not logged in. {_REFUSED_SENTENCE}" in body
    assert "You can&#039;t log in or save here." in body
    assert "Set-Cookie" not in response_headers


def _refused_login_post(tmp_path, declared_length: int | str, body: bytes) -> str:
    """POST the login form through a refused name straight into the WSGI app."""
    server = ConfigWebServer(config_path=str(tmp_path / "config.toml"))
    stream = io.BytesIO(body)
    environ: dict[str, object] = {}
    wsgiref.util.setup_testing_defaults(environ)
    environ.update(
        {
            "REQUEST_METHOD": "POST",
            "PATH_INFO": "/login",
            "CONTENT_TYPE": "application/x-www-form-urlencoded",
            "CONTENT_LENGTH": str(declared_length),
            "HTTP_ORIGIN": _REFUSED_ORIGIN,
            "HTTP_SEC_FETCH_MODE": "navigate",
            "SERVER_ADDR": "192.0.2.10",
            "wsgi.input": stream,
        }
    )
    status: list[str] = []
    b"".join(server._app(environ, lambda s, _headers, _exc=None: status.append(s)))
    return status[0]


def _post_whole(base: str, *, chunked: bool, body: bytes) -> bytes:
    """Send a whole POST to a settings route, then read the answer to EOF."""
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    if chunked:
        framing = b"Transfer-Encoding: chunked\r\n"
        payload = b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body)
    else:
        framing = b"Content-Length: %d\r\n" % len(body)
        payload = body
    head = b"POST /api/config/camera HTTP/1.1\r\nHost: %s\r\nContent-Type: application/json\r\n%s\r\n" % (
        host.encode(),
        framing,
    )
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(head + payload)
        answer = b""
        while chunk := sock.recv(65536):
            answer += chunk
    return answer


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
def test_a_refusal_before_the_body_is_read_reaches_the_client(pin_protected_server, chunked: bool) -> None:
    # Closing with the body still arriving would reset the connection and drop the answer.
    _, base, _ = pin_protected_server
    body = b"x" * (4 * 1024 * 1024)
    failures: list[str] = []
    for _ in range(50):
        try:
            answer = _post_whole(base, chunked=chunked, body=body)
        except OSError as exc:
            failures.append(repr(exc))
            continue
        if not answer.startswith(b"HTTP/1.0 401 "):
            failures.append(repr(answer[:40]))
    assert failures == []


def _slot_freed_after(base: str, monkeypatch, request: bytes, status: bytes) -> bool:
    """Send ``request`` and hold the connection open once answered: is its handler slot freed?"""
    from openfollow.web import server as server_module

    slot = threading.BoundedSemaphore(1)
    monkeypatch.setattr(server_module, "_request_semaphore", slot)
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=5) as held:
        held.sendall(request)
        assert held.recv(65536).startswith(b"HTTP/1.0 " + status)
        freed = slot.acquire(timeout=5)
    if freed:
        slot.release()
    return freed


def _owed_body(declared: str) -> bytes:
    """A POST the PIN check refuses, declaring a body it never sends."""
    return b"POST /api/config/camera HTTP/1.1\r\nHost: x\r\nContent-Length: %s\r\n\r\n" % declared.encode()


def test_a_body_that_never_arrives_does_not_hold_the_connection(pin_protected_server, monkeypatch) -> None:
    from openfollow.web import server as server_module

    monkeypatch.setattr(server_module, "_UNREAD_BODY_TIMEOUT_S", 0.2)
    _, base, _ = pin_protected_server
    assert _slot_freed_after(base, monkeypatch, _owed_body("1000"), b"401 ")


@pytest.mark.parametrize("declared", ["1025", "abc", "-5"], ids=["past-the-cap", "malformed", "negative"])
def test_a_body_with_no_length_to_wait_for_is_not_waited_for(pin_protected_server, monkeypatch, declared) -> None:
    from openfollow.web import server as server_module

    monkeypatch.setattr(server_module, "_UNREAD_BODY_TIMEOUT_S", 60.0)
    monkeypatch.setattr(server_module, "_UNREAD_BODY_MAX_BYTES", 1024)
    _, base, _ = pin_protected_server
    assert _slot_freed_after(base, monkeypatch, _owed_body(declared), b"401 ")


def test_a_body_the_route_read_is_not_waited_for(live_server, monkeypatch) -> None:
    from openfollow.web import server as server_module

    monkeypatch.setattr(server_module, "_UNREAD_BODY_TIMEOUT_S", 60.0)
    _, base = live_server
    body = json.dumps({"pos_x": 1.0}).encode()
    request = (
        b"POST /api/config/camera HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
        b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
    )
    assert _slot_freed_after(base, monkeypatch, request, b"200 ")


def test_a_malformed_request_line_is_answered_without_a_handler_error(live_server, monkeypatch) -> None:
    from openfollow.web import server as server_module

    errors: list[object] = []
    monkeypatch.setattr(server_module._ThreadingWSGIServer, "handle_error", lambda self, *args: errors.append(args))
    _, base = live_server
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(b"POST / HTTP/1.x\r\nContent-Length: 4\r\n\r\nbody")
        answer = b""
        while chunk := sock.recv(65536):
            answer += chunk
    assert b"Error code: 400" in answer
    assert errors == []


def _quiet_slot(monkeypatch) -> tuple[threading.BoundedSemaphore, list[object]]:
    """One handler slot, and the handler errors the server reports."""
    from openfollow.web import server as server_module

    slot = threading.BoundedSemaphore(1)
    errors: list[object] = []
    monkeypatch.setattr(server_module, "_request_semaphore", slot)
    monkeypatch.setattr(server_module._ThreadingWSGIServer, "handle_error", lambda self, *args: errors.append(args))
    return slot, errors


def test_an_idle_connection_is_closed_quietly_after_the_head_timeout(live_server, monkeypatch) -> None:
    from openfollow.web import server as server_module

    monkeypatch.setattr(server_module, "_REQUEST_HEAD_TIMEOUT_S", 0.2)
    slot, errors = _quiet_slot(monkeypatch)
    _, base = live_server
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=5) as idle:
        assert idle.recv(1) == b""
        assert slot.acquire(timeout=5)
    slot.release()
    assert errors == []


def test_headers_that_trickle_past_the_head_timeout_are_closed(live_server, monkeypatch) -> None:
    from openfollow.web import server as server_module

    monkeypatch.setattr(server_module, "_REQUEST_HEAD_TIMEOUT_S", 0.5)
    _, errors = _quiet_slot(monkeypatch)
    _, base = live_server
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(b"GET /api/info HTTP/1.1\r\n")
        sock.settimeout(0.1)
        closed = False
        for _ in range(50):
            try:
                sock.sendall(b"X-Slow: 1\r\n")
                closed = sock.recv(1) == b""
            except TimeoutError:
                continue
            except ConnectionError:
                closed = True
            break
    assert closed
    assert errors == []


def test_a_slow_but_steady_upload_completes(live_server, monkeypatch) -> None:
    from openfollow.web import server as server_module

    monkeypatch.setattr(server_module, "_REQUEST_HEAD_TIMEOUT_S", 1.0)
    monkeypatch.setattr(server_module, "_REQUEST_BODY_READ_TIMEOUT_S", 1.0)
    server, base = live_server
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    body = json.dumps({"pos_x": 1.0, "pos_y": 2.0}).encode()
    pieces = [body[i : i + 3] for i in range(0, len(body), 3)]
    assert len(pieces) * 0.25 > 2.0  # the body takes longer than both timeouts in total
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(
            b"POST /api/config/camera HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
            b"Content-Length: %d\r\n\r\n" % len(body)
        )
        for piece in pieces:
            time.sleep(0.25)
            sock.sendall(piece)
        answer = b""
        while chunk := sock.recv(65536):
            answer += chunk
    assert answer.startswith(b"HTTP/1.0 200 ")
    assert json.loads(answer.split(b"\r\n\r\n", 1)[1])["success"] is True
    assert load_config(server.config_path).camera.pos_y == pytest.approx(2.0)


def test_a_body_that_stops_arriving_is_answered_and_frees_its_slot(live_server, monkeypatch) -> None:
    from openfollow.web import server as server_module

    monkeypatch.setattr(server_module, "_REQUEST_BODY_READ_TIMEOUT_S", 0.3)
    monkeypatch.setattr(server_module, "_UNREAD_BODY_TIMEOUT_S", 60.0)
    _, base = live_server
    body = json.dumps({"pos_x": 1.0, "pos_y": 2.0}).encode()
    request = (
        b"POST /api/config/camera HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
        b"Content-Length: %d\r\n\r\n%s" % (len(body), body[: len(body) // 2])
    )
    assert _slot_freed_after(base, monkeypatch, request, b"408 ")


def _busy(monkeypatch, drain_places: int = 1) -> tuple[threading.BoundedSemaphore, threading.BoundedSemaphore]:
    """Every handler slot taken: the slot, held, and the busy drain's places."""
    from openfollow.web import server as server_module

    slot, _ = _quiet_slot(monkeypatch)
    assert slot.acquire(blocking=False)
    drains = threading.BoundedSemaphore(drain_places)
    monkeypatch.setattr(server_module, "_busy_drain_semaphore", drains)
    monkeypatch.setattr(server_module, "_busy_log", server_module._BusyLog())
    return slot, drains


def _reset_within(sock: socket.socket, seconds: float, chunk: bytes = b"x") -> bool:
    """Keep sending until the station's close resets the connection."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            sock.sendall(chunk)
        except ConnectionError:
            return True
        time.sleep(0.01)
    return False


def _busy_answer(sock: socket.socket) -> bytes:
    """Send the start of a request and read the answer to the station's half-close."""
    sock.sendall(b"POST /api/config/camera HTTP/1.1\r\nHost: x\r\nContent-Length: 1000000\r\n\r\n")
    answer = b""
    while chunk := sock.recv(65536):
        answer += chunk
    return answer


def test_a_busy_answer_reaches_a_client_still_sending(live_server, monkeypatch, caplog) -> None:
    import logging

    from openfollow.web import server as server_module

    caplog.set_level(logging.INFO, logger="openfollow.web.server")
    _, base = live_server
    slot, drains = _busy(monkeypatch)
    body = b"x" * (server_module._BUSY_DRAIN_MAX_BYTES - 4096)  # the head fits under the cap too
    failures: list[str] = []
    try:
        for _ in range(30):
            # A drain frees its place once the client's close reaches it, which can trail the client.
            assert drains.acquire(timeout=5)
            drains.release()
            try:
                answer = _post_whole(base, chunked=False, body=body)
            except OSError as exc:
                failures.append(repr(exc))
                continue
            if not answer.startswith(b"HTTP/1.1 503 Service Unavailable\r\n") or not answer.endswith(
                b"Server busy; retry"
            ):
                failures.append(repr(answer[:40]))
    finally:
        slot.release()
    assert failures == []
    assert [r.levelno for r in caplog.records if r.name == "openfollow.web.server"] == [logging.WARNING]


def test_a_station_that_accepts_again_after_a_quiet_interval_says_so(live_server, monkeypatch, caplog) -> None:
    import logging

    from openfollow.web import server as server_module

    caplog.set_level(logging.INFO, logger="openfollow.web.server")
    _, base = live_server
    slot, _ = _busy(monkeypatch)
    now = [0.0]
    monkeypatch.setattr(server_module, "_busy_log", server_module._BusyLog(clock=lambda: now[0]))
    try:
        assert _get(base, "/api/info")[0] == 503
    finally:
        slot.release()
    now[0] = server_module._BUSY_LOG_INTERVAL_S
    assert _get(base, "/api/info")[0] == 200
    lines = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "openfollow.web.server"]
    assert [level for level, _ in lines] == [logging.WARNING, logging.INFO]
    assert "accepts requests again; 0 refused" in lines[1][1]


def test_a_busy_drain_ends_at_its_deadline_and_frees_its_place(live_server, monkeypatch) -> None:
    from openfollow.web import server as server_module

    monkeypatch.setattr(server_module, "_BUSY_DRAIN_TIMEOUT_S", 0.4)
    _, base = live_server
    slot, drains = _busy(monkeypatch)
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    try:
        with socket.create_connection((host, int(port)), timeout=5) as sock:
            started = time.monotonic()
            assert _busy_answer(sock).startswith(b"HTTP/1.1 503 ")
            assert _reset_within(sock, 3.0)
            elapsed = time.monotonic() - started
        assert 0.3 < elapsed < 3.0
        assert drains.acquire(timeout=5)
    finally:
        slot.release()


def test_a_busy_drain_stops_at_its_byte_cap(live_server, monkeypatch) -> None:
    from openfollow.web import server as server_module

    monkeypatch.setattr(server_module, "_BUSY_DRAIN_TIMEOUT_S", 60.0)
    monkeypatch.setattr(server_module, "_BUSY_DRAIN_MAX_BYTES", 64 * 1024)
    _, base = live_server
    slot, drains = _busy(monkeypatch)
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    try:
        with socket.create_connection((host, int(port)), timeout=5) as sock:
            assert _busy_answer(sock).startswith(b"HTTP/1.1 503 ")
            assert _reset_within(sock, 3.0, chunk=b"x" * 4096)
        assert drains.acquire(timeout=5)
    finally:
        slot.release()


def test_a_busy_station_with_no_drain_place_closes_at_once(live_server, monkeypatch) -> None:
    from openfollow.web import server as server_module

    monkeypatch.setattr(server_module, "_BUSY_DRAIN_TIMEOUT_S", 60.0)
    _, base = live_server
    slot, drains = _busy(monkeypatch)
    assert drains.acquire(blocking=False)
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    try:
        with socket.create_connection((host, int(port)), timeout=5) as sock:
            assert _reset_within(sock, 2.0)
    finally:
        drains.release()
        slot.release()


class _FixedToken:
    """``secrets`` with a known ``token_hex``, so a test can name the file a route stages."""

    def __init__(self, token: str) -> None:
        self._token = token

    def token_hex(self, _nbytes: int | None = None) -> str:
        return self._token

    def __getattr__(self, name: str) -> Any:
        import secrets

        return getattr(secrets, name)


@pytest.mark.parametrize(
    "path",
    ["/video-input/testpattern/upload", "/section/general/deb-upload?filename=a.ofupdate"],
    ids=["gallery", "ofupdate"],
)
def test_an_upload_that_stops_arriving_is_answered_408_and_leaves_nothing_staged(
    live_server, monkeypatch, caplog, path
) -> None:
    import glob
    import logging

    import openfollow.web.routes as routes_module
    from openfollow.web import server as server_module

    token = f"stall{os.getpid()}{time.monotonic_ns()}"
    monkeypatch.setattr(routes_module, "secrets", _FixedToken(token))
    monkeypatch.setattr(server_module, "_REQUEST_BODY_READ_TIMEOUT_S", 0.3)
    caplog.set_level(logging.INFO)
    _, base = live_server
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(
            b"POST %s HTTP/1.1\r\nHost: x\r\nContent-Type: application/octet-stream\r\n"
            b"Content-Length: 1000\r\n\r\n%s" % (path.encode(), b"x" * 10)
        )
        answer = b""
        while chunk := sock.recv(65536):
            answer += chunk
    assert answer.startswith(b"HTTP/1.0 408 ")
    assert glob.glob(f"/tmp/*{token}*") == []  # nosec B108 - where the routes stage uploads
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


@pytest.mark.parametrize(("orientation", "header"), [("mirror_horizontal", "mirror_horizontal"), (None, None)])
def test_a_snapshot_names_the_orientation_it_was_taken_in(live_server, monkeypatch, orientation, header) -> None:
    server, base = live_server
    monkeypatch.setattr(server, "_oriented_snapshot_provider", lambda: (b"\xff\xd8jpeg", orientation))
    with urllib.request.urlopen(f"{base}/api/video/snapshot/full", timeout=5) as r:
        assert r.headers.get("X-Picture-Orientation") == header
        assert r.read() == b"\xff\xd8jpeg"


def test_a_station_without_an_oriented_snapshot_sends_no_orientation(live_server, monkeypatch) -> None:
    server, base = live_server
    monkeypatch.setattr(server, "_full_snapshot_provider", lambda: b"\xff\xd8jpeg")
    monkeypatch.setattr(server, "_oriented_snapshot_provider", None)
    with urllib.request.urlopen(f"{base}/api/video/snapshot/full", timeout=5) as r:
        assert r.headers.get("X-Picture-Orientation") is None
        assert r.read() == b"\xff\xd8jpeg"


def test_a_large_answer_reaches_a_client_that_reads_late(live_server, monkeypatch) -> None:
    from openfollow.web import server as server_module

    monkeypatch.setattr(server_module, "_REQUEST_HEAD_TIMEOUT_S", 0.3)
    server, base = live_server
    jpeg = b"x" * (12 * 1024 * 1024)
    monkeypatch.setattr(server, "_full_snapshot_provider", lambda: jpeg)
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(b"GET /api/video/snapshot/full HTTP/1.0\r\n\r\n")
        time.sleep(1.0)  # past the head timeout before reading any of the answer
        answer = b""
        while chunk := sock.recv(1 << 20):
            answer += chunk
    head, _, received = answer.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.0 200 ")
    assert len(received) == len(jpeg)


@pytest.mark.parametrize("declared", ["abc", "", "-5"])
def test_a_refusal_with_a_missing_or_malformed_length_still_refuses(tmp_path, declared: str) -> None:
    assert _refused_login_post(tmp_path, declared, b"pin=sekret").startswith("403")


def test_the_refused_name_is_escaped(live_server) -> None:
    _, base = live_server
    status, body, _ = _raw_request(
        base, "/logout", headers={"Origin": "http://a<b>.example", "Sec-Fetch-Mode": "navigate"}
    )
    assert status == 403
    assert "made through a&lt;b&gt;.example." in body
    assert "a<b>.example" not in body


@pytest.mark.parametrize("path", ["/", "/wizard", "/about"])
def test_a_page_opened_through_an_unaccepted_name_warns_before_any_edit(live_server, path: str) -> None:
    _, base = live_server
    port = base.rsplit(":", 1)[1]
    status, body, _ = _raw_request(base, path, method="GET", headers={"Host": f"station.example.com:{port}"})
    assert status == 200
    assert _REFUSED_SENTENCE in body
    assert "Settings here can be viewed but not saved." in body


@pytest.mark.parametrize("path", ["/", "/wizard", "/about"])
def test_a_page_opened_by_its_address_carries_no_warning(live_server, path: str) -> None:
    _, base = live_server
    status, body = _get(base, path)
    assert status == 200
    assert "does not accept changes made through" not in body


def test_the_login_page_warns_before_the_pin_is_typed(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    port = base.rsplit(":", 1)[1]
    status, body, _ = _raw_request(base, "/login", method="GET", headers={"Host": f"station.example.com:{port}"})
    assert status == 200
    assert _REFUSED_SENTENCE in body
    assert "You can&#039;t log in or save here." in body


def test_an_incorrect_pin_still_says_so(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    status, body = _post_form(base, "/login", {"pin": "wrong"})
    assert status == 200
    assert "Incorrect PIN" in body


def test_every_page_loads_the_failed_save_script(live_server) -> None:
    _, base = live_server
    _, page = _get(base, "/")
    assert '<script src="/assets/js/save-feedback.js?v=' in page
    req = urllib.request.Request(f"{base}/assets/js/save-feedback.js")
    with urllib.request.urlopen(req, timeout=5) as r:
        assert "javascript" in r.headers["Content-Type"]
        script = r.read().decode()
    # Every non-GET HTMX request reports a refusal and a request that got no answer.
    for hook in ("htmx:responseError", "htmx:sendError", "window.OpenFollow.saveError"):
        assert hook in script


# ---------------------------------------------------------------------------
# Media Gallery management routes (/video-input/testpattern/*)
# ---------------------------------------------------------------------------

_GP = "/video-input/testpattern"
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
_GIF = b"GIF89a" + b"\x00" * 10
_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 12


def _post_bytes(base: str, path: str, data: bytes) -> tuple[int, str]:
    req = urllib.request.Request(
        f"{base}{path}",
        data=data,
        headers={"Content-Type": "application/octet-stream"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def _get_raw(base: str, path: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(f"{base}{path}", timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


@pytest.fixture()
def gallery_server(live_server, tmp_path, monkeypatch):
    """A live server with the media store pointed at a temp dir and the
    GStreamer decode/probe seams mocked, so uploads need no real pipeline."""
    from openfollow.video import media_store

    server, base = live_server
    media_dir = tmp_path / "gallery-media"
    monkeypatch.setattr(media_store, "resolve_media_storage_path", lambda: media_dir)
    monkeypatch.setattr(media_store, "_render_jpeg", lambda src, *, max_dim: b"\xff\xd8\xff" + str(max_dim).encode())
    monkeypatch.setattr(
        media_store,
        "_probe_video",
        lambda src: media_store.VideoProbe("vp8", 1280, 720, 30.0, 10.0),
    )
    return server, base, media_dir


def _user_files(media_dir) -> list:
    return sorted(p.name for p in media_dir.glob("*.jpg") if ".thumb." not in p.name) if media_dir.is_dir() else []


def test_gallery_list_shows_defaults(gallery_server) -> None:
    _, base, _ = gallery_server
    status, body = _get(base, f"{_GP}/list")
    assert status == 200
    assert 'id="gallery-grid"' in body
    titles = re.findall(r'class="gallery-select" type="button" title="([^"]+)"', body)
    assert titles == ["Stage", "Concert", "Festival", "Grey"]
    assert "gallery-label" not in body  # no visible per-tile labels
    assert 'title="Stage"' in body  # name kept as hover/aria name only


def test_gallery_select_persists(gallery_server) -> None:
    server, base, _ = gallery_server
    status, body = _post_form(base, f"{_GP}/select", {"media_id": "default:grey"})
    assert status == 200
    assert load_config(server.config_path).testpattern_selected_media == "default:grey"


def test_gallery_select_unknown_rejected(gallery_server) -> None:
    server, base, _ = gallery_server
    status, _body = _post_form(base, f"{_GP}/select", {"media_id": "ffffffffffffffff"})
    assert status == 400
    assert load_config(server.config_path).testpattern_selected_media == "default:stage"  # unchanged


def test_gallery_grid_highlights_stage_when_selection_unresolvable(gallery_server) -> None:
    # A stored selection that no longer resolves (deleted item / hand-edited
    # config) plays Stage at runtime, so the grid must mark the Stage tile
    # selected rather than leave nothing highlighted (UI vs active-source drift).
    server, base, _ = gallery_server
    cfg = load_config(server.config_path)
    cfg.testpattern_selected_media = "ffffffffffffffff"  # valid form, no backing file
    save_config(cfg, server.config_path)
    status, body = _get(base, f"{_GP}/list")
    assert status == 200
    assert body.count("gallery-tile selected") == 1
    assert '<div class="gallery-tile selected"><button class="gallery-select" type="button" title="Stage"' in body


def test_gallery_upload_image_stores_file(gallery_server) -> None:
    _, base, media_dir = gallery_server
    status, body = _post_bytes(base, f"{_GP}/upload", _PNG)
    assert status == 200
    assert len(_user_files(media_dir)) == 1  # one normalised image landed


def test_gallery_upload_rejects_unknown_format(gallery_server) -> None:
    _, base, media_dir = gallery_server
    status, body = _post_bytes(base, f"{_GP}/upload", _GIF)
    assert status == 200  # HTMX swap with an inline error banner
    assert "Unsupported file" in body
    assert _user_files(media_dir) == []


def test_gallery_upload_rejects_oversize(gallery_server, monkeypatch) -> None:
    from openfollow.video import media_store

    _, base, media_dir = gallery_server
    monkeypatch.setattr(media_store, "MAX_VIDEO_UPLOAD_BYTES", 4)
    status, body = _post_bytes(base, f"{_GP}/upload", _PNG + b"xxxxxxxx")
    assert status == 200
    assert "too large" in body.lower()
    assert _user_files(media_dir) == []


def test_gallery_capture_503_without_feed(gallery_server) -> None:
    _, base, _ = gallery_server
    status, body = _post_bytes(base, f"{_GP}/capture", b"")
    assert status == 503
    assert json.loads(body)["ok"] is False


def test_gallery_capture_saves_frame(gallery_server, monkeypatch) -> None:
    server, base, media_dir = gallery_server
    monkeypatch.setattr(server, "get_full_snapshot", lambda: _JPEG + b"clean-frame")
    status, body = _post_bytes(base, f"{_GP}/capture", b"")
    assert status == 200
    payload = json.loads(body)
    assert payload["ok"] is True
    assert len(_user_files(media_dir)) == 1


def test_gallery_delete_default_refused(gallery_server) -> None:
    _, base, _ = gallery_server
    status, body = _post_bytes(base, f"{_GP}/delete/default:stage", b"")
    assert status == 400
    assert "cannot be deleted" in body


def test_gallery_delete_user_media(gallery_server) -> None:
    _, base, media_dir = gallery_server
    _post_bytes(base, f"{_GP}/upload", _PNG)
    media_id = _user_files(media_dir)[0].removesuffix(".jpg")
    status, _body = _post_bytes(base, f"{_GP}/delete/{media_id}", b"")
    assert status == 200
    assert _user_files(media_dir) == []


def test_gallery_download_default_404(gallery_server) -> None:
    _, base, _ = gallery_server
    status, _body = _get(base, f"{_GP}/download/default:stage")
    assert status == 404


def test_gallery_thumb_stage_serves_asset(gallery_server) -> None:
    _, base, _ = gallery_server
    status, body = _get_raw(base, f"{_GP}/thumb/default:stage")
    assert status == 200  # the bundled Stage asset
    assert body[:3] == b"\xff\xd8\xff"  # JPEG


@pytest.mark.parametrize(
    ("media_id", "asset"),
    [
        ("default:concert", "CONCERT_ASSET_JPG"),
        ("default:festival", "FESTIVAL_ASSET_JPG"),
    ],
)
def test_gallery_thumb_of_a_bundled_picture_serves_it(gallery_server, media_id: str, asset: str) -> None:
    from openfollow.video import media_store

    _, base, _ = gallery_server
    status, body = _get_raw(base, f"{_GP}/thumb/{media_id}")
    assert status == 200
    assert body == getattr(media_store, asset).read_bytes()


def test_gallery_thumb_grey_has_none(gallery_server) -> None:
    _, base, _ = gallery_server
    status, _body = _get_raw(base, f"{_GP}/thumb/default:grey")
    assert status == 404


@pytest.mark.parametrize(
    ("media_id", "label"),
    [("default:concert", "Concert"), ("default:festival", "Festival")],
)
def test_gallery_select_a_bundled_picture_persists(gallery_server, media_id: str, label: str) -> None:
    server, base, _ = gallery_server
    status, body = _post_form(base, f"{_GP}/select", {"media_id": media_id})
    assert status == 200
    assert load_config(server.config_path).testpattern_selected_media == media_id
    assert f'<div class="gallery-tile selected"><button class="gallery-select" type="button" title="{label}"' in body


def test_video_source_section_hides_capture_for_gallery(live_server) -> None:
    _, base = live_server  # default source is the gallery (testpattern)
    status, body = _get(base, "/section/video_source")
    assert status == 200
    assert 'id="gallery-grid"' in body  # grid container loads via HTMX
    # Capture, healing and preview don't apply to the gallery; a clip can still stall.
    assert 'id="capture-frame-row" style="margin-top:0.5rem;display:none"' in body
    assert '<div class="row" id="recovery-row">' in body and 'name="stall_timeout"' in body
    assert 'id="heal-field" style="display:none"' in body
    assert 'id="preview-row" style="margin-top:0.5rem;display:none"' in body


def test_video_source_section_shows_capture_for_live_source(live_server) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.video_source_type = "rtsp"
    cfg.rtsp_url = "rtsp://example/stream"
    save_config(cfg, server.config_path)
    status, body = _get(base, "/section/video_source")
    assert status == 200
    assert "Capture frame to gallery" in body  # live sources offer capture
    assert 'id="capture-frame-row" style="margin-top:0.5rem;display:"' in body  # shown
    assert 'id="heal-field" style="display:"' in body  # network source -> healing shown
    assert 'id="preview-row" style="margin-top:0.5rem;display:"' in body  # preview shown


def test_video_source_section_camera_hides_healing_keeps_stall_and_preview(live_server) -> None:
    # A non-network, non-gallery source (NDI uses its own reconnect): healing
    # hidden, but the stall timeout, capture and preview still apply.
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.video_source_type = "ndi"
    save_config(cfg, server.config_path)
    status, body = _get(base, "/section/video_source")
    assert status == 200
    assert 'id="heal-field" style="display:none"' in body
    assert '<div class="row" id="recovery-row">' in body
    # The Source Type toggle shows and hides the same field the server rendered.
    assert "vis('heal-field', net);" in body
    assert 'id="preview-row" style="margin-top:0.5rem;display:"' in body
    assert 'id="capture-frame-row" style="margin-top:0.5rem;display:"' in body


def test_gallery_thumb_user_media(gallery_server) -> None:
    _, base, media_dir = gallery_server
    _post_bytes(base, f"{_GP}/upload", _PNG)
    media_id = _user_files(media_dir)[0].removesuffix(".jpg")
    status, body = _get_raw(base, f"{_GP}/thumb/{media_id}")
    assert status == 200 and body[:3] == b"\xff\xd8\xff"


def test_gallery_thumb_invalid_id_404(gallery_server) -> None:
    _, base, _ = gallery_server
    status, _body = _get_raw(base, f"{_GP}/thumb/not-a-valid-id")
    assert status == 404


def test_gallery_upload_empty(gallery_server) -> None:
    _, base, media_dir = gallery_server
    status, body = _post_bytes(base, f"{_GP}/upload", b"")
    assert status == 200
    assert "Empty upload" in body
    assert _user_files(media_dir) == []


_WIZ_SNAPSHOT = "/api/wizard/gallery-snapshot"
# The camera's calibration time as the wizard saved it (``wizard_gallery``).
_WIZ_SAVED_AT = "2026-10-25T11:04:05+01:00"


def _post_snapshot(
    base: str, data: bytes, content_type: str | None = "image/jpeg", saved_at: str | None = _WIZ_SAVED_AT
) -> tuple[int, dict]:
    headers = {} if content_type is None else {"Content-Type": content_type}
    query = "" if saved_at is None else "?" + urllib.parse.urlencode({"calibration_time": saved_at})
    req = urllib.request.Request(f"{base}{_WIZ_SNAPSHOT}{query}", data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


@pytest.fixture()
def wizard_gallery(gallery_server):
    """A gallery station showing a camera, its camera and grid as a finished wizard saved them."""
    server, base, media_dir = gallery_server
    cfg = load_config(server.config_path)
    cfg.video_source_type = "srt"
    cfg.camera = CameraConfig(
        pos_x=0.4, pos_y=-9.0, pos_z=6.5, pitch=-21.0, yaw=1.5, roll=0.2, fov=61.0, lens_k1=-0.21, lens_k2=0.03,
        calibration_mode="simple", calibration_time=_WIZ_SAVED_AT, calibration_source="SRT: stage",
    )  # fmt: skip
    cfg.grid.width, cfg.grid.depth, cfg.grid.y_offset = 12.0, 7.0, 3.5
    save_config(cfg, server.config_path)
    return server, base, media_dir


def _wizard_entries(media_dir) -> list[str]:
    return sorted(p.stem for p in media_dir.glob("*.toml")) if media_dir.is_dir() else []


def test_a_finished_wizard_s_snapshot_is_kept_with_the_camera_and_grid_it_saved(wizard_gallery) -> None:
    server, base, media_dir = wizard_gallery
    status, body = _post_snapshot(base, _JPEG + b"snapshot")
    assert (status, body["saved"]) == (200, True)
    assert _wizard_entries(media_dir) == [body["media_id"]] == [n.removesuffix(".jpg") for n in _user_files(media_dir)]
    # The settings load as ``config.toml`` sections and give back what the station saved.
    kept = tomllib.loads((media_dir / f"{body['media_id']}.toml").read_text(encoding="utf-8"))
    assert set(kept) == {"camera", "grid"}
    saved = load_config(server.config_path)
    restored = AppConfig()
    assert apply_section_data(restored, "camera", kept["camera"]) and apply_section_data(restored, "grid", kept["grid"])
    assert (restored.camera, restored.grid) == (saved.camera, saved.grid)


def test_a_wizard_snapshot_on_the_media_gallery_source_is_not_kept(wizard_gallery) -> None:
    server, base, media_dir = wizard_gallery
    cfg = load_config(server.config_path)
    cfg.video_source_type = "testpattern"
    save_config(cfg, server.config_path)
    assert _post_snapshot(base, _JPEG + b"snapshot") == (200, {"saved": False, "reason": "gallery_source"})
    assert _user_files(media_dir) == []


@pytest.mark.parametrize(
    ("data", "content_type"),
    [
        (b"", "image/jpeg"),
        (_JPEG, "application/octet-stream"),
        (_JPEG, None),
        (_PNG, "image/jpeg"),
        (b"not a picture", "image/jpeg"),
    ],
    ids=["empty", "wrong content type", "no content type", "png", "text"],
)
def test_a_malformed_wizard_snapshot_is_answered_400(wizard_gallery, data: bytes, content_type: str | None) -> None:
    server, base, media_dir = wizard_gallery
    before = Path(server.config_path).read_bytes()
    status, body = _post_snapshot(base, data, content_type)
    assert status == 400 and body["error"]
    assert _user_files(media_dir) == [] and Path(server.config_path).read_bytes() == before


@pytest.mark.parametrize(
    "saved_at", [None, "", "yesterday", "2026-10-25T11:04:05"], ids=["none", "empty", "text", "no offset"]
)
def test_a_wizard_snapshot_without_its_calibration_time_is_answered_400(wizard_gallery, saved_at) -> None:
    _, base, media_dir = wizard_gallery
    status, body = _post_snapshot(base, _JPEG + b"snapshot", saved_at=saved_at)
    assert status == 400 and "calibration_time" in body["error"]
    assert _user_files(media_dir) == []


def test_a_wizard_snapshot_whose_camera_was_saved_again_is_not_kept(wizard_gallery) -> None:
    _, base, media_dir = wizard_gallery
    # Another browser or a peer saved a camera between this wizard's save and its picture.
    status, body = _post_snapshot(base, _JPEG + b"snapshot", saved_at="2026-10-25T11:04:04+01:00")
    assert (status, body) == (200, {"saved": False, "reason": "superseded"})
    assert _user_files(media_dir) == []


def test_a_save_s_time_is_compared_to_the_second_as_the_camera_keeps_it(wizard_gallery) -> None:
    _, base, _ = wizard_gallery
    status, body = _post_snapshot(base, _JPEG + b"snapshot", saved_at=" 2026-10-25T11:04:05.4+01:00")
    assert (status, body["saved"]) == (200, True)


def test_an_unreadable_config_answers_the_wizard_without_a_500(wizard_gallery) -> None:
    server, base, media_dir = wizard_gallery
    Path(server.config_path).write_bytes(b"")
    status, body = _post_snapshot(base, _JPEG + b"snapshot")
    assert (status, body["saved"]) == (200, False)
    assert _user_files(media_dir) == []


@pytest.mark.parametrize("length", ["abc", "-5", ""], ids=["text", "negative", "empty"])
def test_a_wizard_snapshot_with_a_malformed_length_is_answered_400(wizard_gallery, length: str) -> None:
    _, base, media_dir = wizard_gallery
    host, port = urllib.parse.urlsplit(base).netloc.split(":")
    target = f"{_WIZ_SNAPSHOT}?calibration_time={urllib.parse.quote(_WIZ_SAVED_AT)}"
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(
            f"POST {target} HTTP/1.1\r\nHost: {host}\r\nContent-Type: image/jpeg\r\n"
            f"Content-Length: {length}\r\nConnection: close\r\n\r\n".encode()
        )
        sock.shutdown(socket.SHUT_WR)
        answer = b""
        while chunk := sock.recv(4096):
            answer += chunk
    assert answer.startswith(b"HTTP/1.0 400") or answer.startswith(b"HTTP/1.1 400"), answer[:80]
    assert _user_files(media_dir) == []


def test_an_oversized_wizard_snapshot_is_answered_400(wizard_gallery, monkeypatch) -> None:
    from openfollow.video import media_store

    _, base, media_dir = wizard_gallery
    monkeypatch.setattr(media_store, "MAX_IMAGE_UPLOAD_BYTES", 8)
    status, body = _post_snapshot(base, _JPEG + b"snapshot")
    assert status == 400 and "MB" in body["error"]
    assert _user_files(media_dir) == []


def test_a_wizard_snapshot_that_stops_arriving_is_answered_408_and_leaves_nothing_staged(
    wizard_gallery, monkeypatch
) -> None:
    import glob

    import openfollow.web.routes as routes_module
    from openfollow.web import server as server_module

    token = f"stall{os.getpid()}{time.monotonic_ns()}"
    monkeypatch.setattr(routes_module, "secrets", _FixedToken(token))
    monkeypatch.setattr(server_module, "_REQUEST_BODY_READ_TIMEOUT_S", 0.3)
    _, base, media_dir = wizard_gallery
    host, port = urllib.parse.urlsplit(base).netloc.rsplit(":", 1)
    target = f"{_WIZ_SNAPSHOT}?calibration_time={urllib.parse.quote(_WIZ_SAVED_AT)}"
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(
            f"POST {target} HTTP/1.1\r\nHost: x\r\nContent-Type: image/jpeg\r\nContent-Length: 1000\r\n\r\n".encode()
            + _JPEG
        )
        answer = b""
        while chunk := sock.recv(65536):
            answer += chunk
    assert answer.startswith(b"HTTP/1.0 408 ")
    assert glob.glob(f"/tmp/*{token}*") == []  # nosec B108 - where the route stages the snapshot
    assert _user_files(media_dir) == []


def test_a_full_gallery_answers_the_wizard_with_its_reason_and_keeps_the_config(wizard_gallery, monkeypatch) -> None:
    from openfollow.video import media_store

    server, base, media_dir = wizard_gallery
    _post_bytes(base, f"{_GP}/upload", _PNG)
    monkeypatch.setattr(media_store, "MAX_ITEMS", 1)
    before = Path(server.config_path).read_bytes()
    status, body = _post_snapshot(base, _JPEG + b"snapshot")
    assert (status, body["saved"]) == (200, False) and "full" in body["error"]
    assert len(_user_files(media_dir)) == 1 and _wizard_entries(media_dir) == []
    assert Path(server.config_path).read_bytes() == before


def test_a_full_gallery_replaces_its_oldest_wizard_entry_through_the_route(wizard_gallery, monkeypatch) -> None:
    from openfollow.video import media_store

    _, base, media_dir = wizard_gallery
    first = _post_snapshot(base, _JPEG + b"first")[1]["media_id"]
    monkeypatch.setattr(media_store, "MAX_ITEMS", 1)
    status, body = _post_snapshot(base, _JPEG + b"second")
    assert (status, body["saved"]) == (200, True)
    assert _wizard_entries(media_dir) == [body["media_id"]] and body["media_id"] != first


def test_a_full_gallery_keeps_the_wizard_entry_the_gallery_has_selected(wizard_gallery, monkeypatch) -> None:
    from openfollow.video import media_store

    server, base, media_dir = wizard_gallery
    selected = _post_snapshot(base, _JPEG + b"first")[1]["media_id"]
    cfg = load_config(server.config_path)
    cfg.testpattern_selected_media = selected
    save_config(cfg, server.config_path)
    monkeypatch.setattr(media_store, "MAX_ITEMS", 1)
    status, body = _post_snapshot(base, _JPEG + b"second")
    assert (status, body["saved"]) == (200, False) and "full" in body["error"]
    assert _wizard_entries(media_dir) == [selected]


def test_a_snapshot_cut_short_by_the_page_leaving_is_not_kept(wizard_gallery) -> None:
    _, base, media_dir = wizard_gallery
    host, port = urllib.parse.urlsplit(base).netloc.split(":")
    target = f"{_WIZ_SNAPSHOT}?calibration_time={urllib.parse.quote(_WIZ_SAVED_AT)}"
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(
            f"POST {target} HTTP/1.1\r\nHost: {host}\r\nContent-Type: image/jpeg\r\n"
            "Content-Length: 1000\r\nConnection: close\r\n\r\n".encode()
            + _JPEG
        )
        sock.shutdown(socket.SHUT_WR)
        answer = b""
        while chunk := sock.recv(4096):
            answer += chunk
    assert b'"saved": false' in answer
    assert _user_files(media_dir) == []


def test_an_unexpected_failure_answers_the_wizard_without_a_500(wizard_gallery, monkeypatch) -> None:
    from openfollow.video import media_store

    _, base, _ = wizard_gallery

    def boom(staged, settings, **_):
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(media_store, "save_wizard_snapshot", boom)
    status, body = _post_snapshot(base, _JPEG + b"snapshot")
    assert (status, body) == (200, {"saved": False, "error": "The snapshot could not be stored."})


def test_gallery_upload_unexpected_error(gallery_server, monkeypatch) -> None:
    from openfollow.video import media_store

    _, base, _ = gallery_server

    def boom(staged):
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(media_store, "save_upload", boom)
    status, body = _post_bytes(base, f"{_GP}/upload", _PNG)
    assert status == 200
    assert "Upload failed" in body


def test_gallery_capture_store_error(gallery_server, monkeypatch) -> None:
    from openfollow.video import media_store

    server, base, _ = gallery_server
    monkeypatch.setattr(server, "get_full_snapshot", lambda: _JPEG + b"frame")

    def boom(jpeg):
        raise media_store.MediaStoreError("gallery full")

    monkeypatch.setattr(media_store, "save_captured_frame", boom)
    status, body = _post_bytes(base, f"{_GP}/capture", b"")
    assert status == 200
    assert json.loads(body) == {"ok": False, "error": "gallery full"}


def test_gallery_download_user_media(gallery_server) -> None:
    _, base, media_dir = gallery_server
    _post_bytes(base, f"{_GP}/upload", _PNG)
    media_id = _user_files(media_dir)[0].removesuffix(".jpg")
    status, body = _get_raw(base, f"{_GP}/download/{media_id}")
    assert status == 200 and body[:3] == b"\xff\xd8\xff"


# --------------------------------------------------------------------------- #
# Per-marker move speeds: device-local, runtime-authoritative (Web-save reset fix)
# --------------------------------------------------------------------------- #


def _speeds_server(tmp_path, monkeypatch, *, live_speeds, controlled_ids, disk_speeds=None):
    """Live server with a ``marker_move_speeds_provider`` wired and an on-disk
    config seeded with ``controlled_ids`` (and optionally ``disk_speeds``).

    Models production: the disk config never carries the live runtime speeds
    (they're written only by the debounced flush), so the provider is the only
    source of the operator's just-ramped values during a section save.
    """
    monkeypatch.setattr(discovery_module.BeaconSender, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconSender, "stop", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "start", lambda self: None)
    monkeypatch.setattr(discovery_module.BeaconReceiver, "stop", lambda self: None)

    config_path = tmp_path / "config.toml"
    cfg = AppConfig(controlled_marker_ids=list(controlled_ids))
    if disk_speeds:
        cfg.marker_move_speeds = dict(disk_speeds)
    save_config(cfg, str(config_path))

    return start_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(config_path),
            host="127.0.0.1",
            port=port,
            system_name="TestSystem",
            marker_move_speeds_provider=lambda: dict(live_speeds),
        )
    )


def test_section_save_preserves_live_marker_speeds_on_disk(tmp_path, monkeypatch) -> None:
    """Canonical repro: the operator ramps marker 5's speed at runtime (live dict
    holds {5: 2.7}), the disk config has none, then they save an UNRELATED web
    section (Grid). The written file must carry {5: 2.7}, not the empty disk
    value, so the follow-up hot-reload of that file is a no-op for the speeds.

    (The complementary guarantee – the reload itself never clobbers the live
    dict – is covered directly in ``test_configuration.py``.)"""
    server, base = _speeds_server(
        tmp_path,
        monkeypatch,
        live_speeds={5: 2.7},
        controlled_ids=[5],
    )
    try:
        # Sanity: the disk config genuinely has no speeds before the save, so a
        # naive "load disk, apply section, save" would drop {5: 2.7}.
        assert load_config(server.config_path).marker_move_speeds == {}

        status, _ = _post_form(base, "/section/grid", {"width": "25"})
        assert status == 200

        reloaded = load_config(server.config_path)
        assert reloaded.marker_move_speeds == {5: 2.7}
        # The unrelated edit still landed.
        assert reloaded.grid.width == 25.0
    finally:
        server.stop()


def test_section_save_prunes_deselected_live_speed(tmp_path, monkeypatch) -> None:
    """A live speed for a marker no longer in ``controlled_marker_ids`` is pruned
    on save (``config_to_toml_dict`` prunes), even though it was overlaid from the
    provider. Marker 5 stays; marker 9 (not controlled) is dropped."""
    server, base = _speeds_server(
        tmp_path,
        monkeypatch,
        live_speeds={5: 2.7, 9: 4.0},
        controlled_ids=[5],
    )
    try:
        status, _ = _post_form(base, "/section/grid", {"width": "25"})
        assert status == 200
        reloaded = load_config(server.config_path)
        assert reloaded.marker_move_speeds == {5: 2.7}
    finally:
        server.stop()


def test_import_preserves_station_speeds_ignoring_payload(tmp_path, monkeypatch) -> None:
    """Import is device-local for speeds: this station's live {5: 2.7} survives,
    and speeds carried in the imported payload ({7: 3.3}) are ignored."""
    server, base = _speeds_server(
        tmp_path,
        monkeypatch,
        live_speeds={5: 2.7},
        controlled_ids=[5],
    )
    try:
        payload = {
            "controlled_marker_ids": [5, 7],
            "marker_move_speeds": {"7": 3.3},
            "grid": {"width": 30.0},
        }
        status, body = _post_json(base, "/api/config/import", payload)
        assert status == 200
        assert body.get("success") is True

        reloaded = load_config(server.config_path)
        # Station's live speed kept; the imported {7: 3.3} did not land.
        assert reloaded.marker_move_speeds == {5: 2.7}
    finally:
        server.stop()


def test_export_omits_marker_move_speeds(tmp_path, monkeypatch) -> None:
    """Per-marker speeds are device-local and must never leave the box via the
    config export."""
    server, base = _speeds_server(
        tmp_path,
        monkeypatch,
        live_speeds={5: 2.7},
        controlled_ids=[5],
        disk_speeds={5: 2.7},
    )
    try:
        with urllib.request.urlopen(f"{base}/api/config/export", timeout=5) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode())
        assert "marker_move_speeds" not in body
    finally:
        server.stop()


def test_section_broadcast_receive_does_not_carry_or_clobber_speeds(tmp_path, monkeypatch) -> None:
    """A ``marker`` section applied via ``POST /api/config/<section>`` (the peer
    broadcast receive) neither injects the provider's live speeds nor writes any
    ``marker_move_speeds`` – the section apply doesn't touch that top-level field.
    On-disk speeds (whatever they were) are left as-is."""
    server, base = _speeds_server(
        tmp_path,
        monkeypatch,
        live_speeds={5: 2.7},
        controlled_ids=[5],
        disk_speeds={5: 1.0},
    )
    try:
        status, body = _post_json(base, "/api/config/marker", {"ball_size": 0.3})
        assert status == 200
        reloaded = load_config(server.config_path)
        # The receive path does NOT overlay the live provider value; the disk
        # value is preserved untouched by the marker-section apply.
        assert reloaded.marker_move_speeds == {5: 1.0}
    finally:
        server.stop()


def test_vlan_subinterface_is_offered_as_a_plane_pin(live_server, monkeypatch) -> None:
    """A VLAN needs no plumbing beyond creating the link and addressing it.

    Once eth0.10 has an IPv4 it is an ordinary netdev and reaches the interface
    pickers through the same psutil enumeration every other adapter uses - the
    claim the VLAN work rests on. The unaddressed half is asserted too: the
    pickers list interfaces that HAVE an address, so a freshly created VLAN is
    deliberately not selectable until Configure gives it one. Hardware
    validation found that ordering, which an addressed-only test hides.
    """
    import socket as _socket
    from types import SimpleNamespace

    from openfollow import net_utils as net_utils_mod

    def _addrs(vlan_address: str | None):
        rows = {"eth0": [SimpleNamespace(family=_socket.AF_INET, address="192.168.178.59")]}
        # An unaddressed VLAN still exists as a netdev; psutil reports it with
        # no AF_INET entry, which is exactly the state right after Create.
        rows["eth0.10"] = [SimpleNamespace(family=_socket.AF_INET, address=vlan_address)] if vlan_address else []
        return rows

    _, base = live_server

    monkeypatch.setattr(net_utils_mod.psutil, "net_if_addrs", lambda: _addrs(None))
    status, body = _get(base, "/network/interfaces/by_name")
    assert status == 200
    assert 'value="eth0.10"' not in body

    monkeypatch.setattr(net_utils_mod.psutil, "net_if_addrs", lambda: _addrs("10.20.0.5"))
    status, body = _get(base, "/network/interfaces/by_name")
    assert status == 200
    assert 'value="eth0.10"' in body
    assert "eth0.10 – 10.20.0.5" in body


def test_api_config_paths_reads_and_takes_paths_keeping_station_state(live_server) -> None:
    """A peer or API client replaces the paths; Active flags and visibility stay this station's."""
    from openfollow.configuration import PathConfig

    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.paths.show_paths = False
    cfg.paths.paths = [PathConfig(name="cross", active=True)]
    save_config(cfg, server.config_path)

    with urllib.request.urlopen(f"{base}/api/config/paths", timeout=5) as resp:
        got = json.loads(resp.read())
    assert got["paths"][0]["name"] == "cross"
    assert got["show_paths"] is False

    status, data = _post_json(
        base,
        "/api/config/paths",
        {"show_paths": True, "slide_time": 0.8, "paths": [{"name": "cross", "active": False, "closed": True}]},
    )
    assert status == 200 and data["success"] is True
    out = load_config(server.config_path).paths
    assert (out.show_paths, out.slide_time) == (False, 0.8)
    assert [(p.name, p.active, p.closed) for p in out.paths] == [("cross", True, True)]


# ---------------------------------------------------------------------------
# Keyboard Layout: shown where the kiosk session resolved it, applied on restart
# ---------------------------------------------------------------------------


@pytest.fixture()
def keyboard_station(tmp_path, monkeypatch):
    """A station's xkb files, and the session environment that marks the row as usable."""
    from tests._xkb import install_station_keyboard, start_session

    install_station_keyboard(tmp_path, monkeypatch)
    start_session(monkeypatch)


def _save_layout(server, layout: str, variant: str = "") -> None:
    cfg = load_config(server.config_path)
    cfg.controller.keyboard_layout = layout
    cfg.controller.keyboard_variant = variant
    save_config(cfg, server.config_path)


def _keyboard_section(body: str) -> str:
    start = body.index('id="keyboard-section"')
    return body[start : body.index("</form>", start)]


@pytest.mark.parametrize("path", ["/", "/section/keyboard"])
def test_keyboard_layout_is_hidden_outside_the_kiosk_session(live_server, monkeypatch, tmp_path, path: str) -> None:
    from tests._xkb import install_station_keyboard, no_session

    install_station_keyboard(tmp_path, monkeypatch)
    no_session(monkeypatch)
    _, base = live_server
    status, body = _get(base, path)
    assert status == 200
    assert 'id="keyboard-section"' in body
    assert 'name="keyboard_layout"' not in body
    assert "openfollowRestart(" not in _keyboard_section(body)


@pytest.mark.parametrize("path", ["/", "/section/keyboard"])
def test_keyboard_layout_offers_the_stations_layouts(live_server, keyboard_station, path: str) -> None:
    server, base = live_server
    _save_layout(server, "de", "T3")
    _status, body = _get(base, path)
    layout = re.search(r'<select id="keyboard-layout" name="keyboard_layout".*?</select>', body, re.DOTALL)
    assert layout is not None
    options = re.findall(r'<option value="([^"]*)"\s*(selected)?>([^<]*)</option>', layout.group(0))
    assert options[0] == ("", "", "System – English (UK)")
    assert ("de", "selected", "German") in options
    assert {value for value, _, _ in options} == {"", "al", "gb", "us", "de", "jp"}
    variant = re.search(r'<select id="keyboard-variant" name="keyboard_variant".*?</select>', body, re.DOTALL)
    assert variant is not None
    assert '<option value="T3" selected>German (T3)</option>' in variant.group(0)
    assert '<option value="" >Standard</option>' in variant.group(0)


def test_keyboard_layout_carries_the_standard_validation_markup(live_server, keyboard_station) -> None:
    _, base = live_server
    _status, body = _get(base, "/section/keyboard")
    select = re.search(r'<select id="keyboard-layout"[^>]*>', body)
    assert select is not None
    assert 'hx-get="/api/validate/keyboard/keyboard_layout"' in select.group(0)
    assert 'aria-describedby="keyboard-layout-error"' in select.group(0)
    assert '<span id="keyboard-layout-error" class="field-error"></span>' in body


def test_keyboard_variant_carries_the_standard_validation_markup(live_server, keyboard_station) -> None:
    _, base = live_server
    _status, body = _get(base, "/section/keyboard")
    select = re.search(r'<select id="keyboard-variant"[^>]*>', body)
    assert select is not None
    assert 'hx-get="/api/validate/keyboard/keyboard_variant"' in select.group(0)
    assert 'hx-trigger="blur changed delay:200ms"' in select.group(0)
    assert 'hx-target="#keyboard-variant-error"' in select.group(0)
    assert 'hx-include="closest form"' in select.group(0)
    assert 'aria-describedby="keyboard-variant-error" aria-invalid="false"' in select.group(0)
    assert '<span id="keyboard-variant-error" class="field-error"></span>' in body


def _variant_field(body: str) -> str:
    """The element that reloads the Variant options: the field around the select."""
    select_at = body.index('<select id="keyboard-variant"')
    start = body.rindex('<div class="field"', 0, select_at)
    return body[start : body.index(">", start) + 1]


def test_keyboard_variants_reload_with_the_layout(live_server, keyboard_station) -> None:
    _, base = live_server
    _status, body = _get(base, "/section/keyboard")
    field = _variant_field(body)
    assert 'hx-get="/section/keyboard/variants"' in field
    assert 'hx-trigger="change from:#keyboard-layout"' in field
    assert 'hx-include="#keyboard-layout"' in field
    assert 'hx-target="#keyboard-variant" hx-swap="innerHTML"' in field


def test_keyboard_save_waits_out_a_variant_reload(live_server, keyboard_station) -> None:
    """Saved mid-reload, the form would carry the previous layout's variant under the new layout."""
    _, base = live_server
    _status, body = _get(base, "/section/keyboard")
    field = _variant_field(body)
    assert 'hx-disabled-elt="#keyboard-section button[type=submit]"' in field
    # A failed reload leaves the previous layout's variants: fall back to Standard, then gate again.
    assert (
        "hx-on::after-request=\"if(!event.detail.successful) document.getElementById('keyboard-variant').value='';"
        " refreshFormGate(this.closest('form'))\""
    ) in field
    section = body[body.index('<form id="keyboard-section"') :]
    assert re.findall(r"<button[^>]*type=\"submit\"[^>]*>", section) == ['<button type="submit" class="save-btn">']


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("keyboard_layout=jp", ["", "OADG109A"]),
        ("keyboard_layout=de", ["", "nodeadkeys", "T3", "us"]),
        ("keyboard_layout=", [""]),
        ("keyboard_layout=xx", [""]),
        ("", [""]),
    ],
)
def test_keyboard_variants_route_lists_the_layouts_own(live_server, keyboard_station, query: str, expected) -> None:
    _, base = live_server
    status, body = _get(base, f"/section/keyboard/variants?{query}")
    assert status == 200
    assert re.findall(r'<option value="([^"]*)"', body) == expected
    # A new layout starts on Standard: the previous layout's variant means nothing here.
    assert re.findall(r'<option value="([^"]*)" selected>', body) == [""]
    assert body.count("Standard") == 1


def test_keyboard_layout_save_stores_the_choice_and_leaves_the_session_alone(live_server, keyboard_station) -> None:
    """Save only saves: the layout in use changes on restart, which Save never requests."""
    server, base = live_server
    status, body = _post_form(
        base, "/section/keyboard", {"keyboard_enabled": "on", "keyboard_layout": "de", "keyboard_variant": "nodeadkeys"}
    )
    assert status == 200
    saved = load_config(server.config_path).controller
    assert (saved.keyboard_layout, saved.keyboard_variant) == ("de", "nodeadkeys")
    assert server.check_restart_requested() is False
    assert "In use: English (UK) until OpenFollow restarts." in body


def test_keyboard_save_without_the_row_keeps_the_saved_layout(live_server, monkeypatch) -> None:
    """Outside the kiosk session the form has no layout fields; saving the rest must not clear them."""
    from tests._xkb import no_session

    no_session(monkeypatch)
    server, base = live_server
    _save_layout(server, "de", "nodeadkeys")
    status, _ = _post_form(base, "/section/keyboard", {"keyboard_enabled": "on"})
    assert status == 200
    saved = load_config(server.config_path).controller
    assert (saved.keyboard_layout, saved.keyboard_variant) == ("de", "nodeadkeys")


@pytest.mark.parametrize(
    ("form", "expected"),
    [
        ({"keyboard_layout": "de;reboot", "keyboard_variant": "nodeadkeys"}, ("", "")),
        ({"keyboard_layout": "", "keyboard_variant": "nodeadkeys"}, ("", "")),
        ({"keyboard_layout": "de", "keyboard_variant": "$(id)"}, ("de", "")),
    ],
)
def test_keyboard_layout_save_refuses_a_crafted_value(live_server, keyboard_station, form, expected) -> None:
    server, base = live_server
    status, _ = _post_form(base, "/section/keyboard", {"keyboard_enabled": "on", **form})
    assert status == 200
    saved = load_config(server.config_path).controller
    assert (saved.keyboard_layout, saved.keyboard_variant) == expected


def test_keyboard_layout_in_use_offers_no_restart(live_server, keyboard_station) -> None:
    server, base = live_server
    _save_layout(server, "")
    _status, body = _get(base, "/section/keyboard")
    assert "until OpenFollow restarts" not in body
    assert "openfollowRestart(" not in _keyboard_section(body)


def test_keyboard_layout_pending_offers_a_restart(live_server, keyboard_station) -> None:
    server, base = live_server
    _save_layout(server, "de")
    _status, body = _get(base, "/section/keyboard")
    assert '<div class="field-caution-msg" role="status">In use: English (UK) until OpenFollow restarts.</div>' in body
    tag_start = body.rindex("<button", 0, body.index('onclick="openfollowRestart('))
    button = body[tag_start : body.index("</button>", tag_start)]
    assert 'type="button" class="danger"' in button
    assert button.endswith(">Restart OpenFollow")


def test_keyboard_layout_pending_names_only_the_layout(live_server, keyboard_station) -> None:
    server, base = live_server
    _save_layout(server, "de")
    _status, body = _get(base, "/section/keyboard")
    assert "The system keyboard settings change" not in body


def test_keyboard_settings_pending_without_a_new_layout(live_server, keyboard_station, monkeypatch) -> None:
    """The system file changed since the session started: the layout stays, the model changes."""
    from tests._xkb import start_session

    start_session(monkeypatch, model="pc104")
    server, base = live_server
    _save_layout(server, "")
    _status, body = _get(base, "/section/keyboard")
    caution = "The system keyboard settings change when OpenFollow restarts."
    assert f'<div class="field-caution-msg" role="status">{caution}</div>' in body
    assert "until OpenFollow restarts" not in body
    assert 'onclick="openfollowRestart(' in body


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        ("de", None),
        ("xx", "This station has no keyboard layout &#x27;xx&#x27;."),
        ("DE", "A layout name is lower-case letters, digits, &#x27;_&#x27; and &#x27;-&#x27;."),
    ],
)
def test_keyboard_layout_blur_validation(live_server, keyboard_station, raw: str, error: str | None) -> None:
    _, base = live_server
    status, body = _get(base, f"/api/validate/keyboard/keyboard_layout?keyboard_layout={raw}")
    assert status == 200
    if error is None:
        assert "field-error-msg" not in body
    else:
        assert error in body


@pytest.mark.parametrize(
    ("query", "error"),
    [
        ("keyboard_layout=de&keyboard_variant=nodeadkeys", None),
        ("keyboard_layout=gb&keyboard_variant=nodeadkeys", "has no variant &#x27;nodeadkeys&#x27;"),
        ("keyboard_layout=&keyboard_variant=nodeadkeys", "System takes the system&#x27;s own variant"),
    ],
)
def test_keyboard_variant_blur_validation_reads_the_layout_beside_it(
    live_server, keyboard_station, query: str, error: str | None
) -> None:
    _, base = live_server
    status, body = _get(base, f"/api/validate/keyboard/keyboard_variant?{query}")
    assert status == 200
    if error is None:
        assert "field-error-msg" not in body
    else:
        assert error in body


_CONTROLLER_SECTIONS = ["controller", "gamepad", "keyboard", "mouse"]


@pytest.mark.parametrize("section", _CONTROLLER_SECTIONS)
def test_button_names_are_never_broadcast_from_any_controller_section(live_server, monkeypatch, section) -> None:
    """They describe this station's pads: a DualSense station must not name an Xbox station's buttons."""
    from types import SimpleNamespace

    from openfollow.web import routes as routes_mod

    sent: list[dict] = []

    def _fake_send(ip, port, section_name, data, pin="", *, expected_port, sender) -> bool:
        sent.append(dict(data))
        return True

    monkeypatch.setattr(routes_mod, "_send_config_to_peer", _fake_send)
    server, base = live_server
    monkeypatch.setattr(server, "get_peers", lambda: [SimpleNamespace(name="peer", ip="10.0.0.99", web_port=80)])
    status, body = _post_json(
        base, f"/api/config/{section}/broadcast", {"button_name_style": "playstation", "key_reset": "c"}
    )
    assert status == 200 and body.get("success") is True
    # The broadcasting station keeps its own choice; the peers are sent none.
    assert load_config(server.config_path).controller.button_name_style == "playstation"
    assert [("button_name_style" in data, data.get("key_reset")) for data in sent] == [(False, "c")]


@pytest.mark.parametrize("section", _CONTROLLER_SECTIONS)
def test_button_names_from_a_peer_are_ignored_in_any_controller_section(live_server, section) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.controller.button_name_style = "xbox"
    save_config(cfg, server.config_path)
    status, body = _post_json(base, f"/api/config/{section}", {"button_name_style": "playstation", "key_reset": "c"})
    assert status == 200 and body.get("success") is True
    saved = load_config(server.config_path).controller
    assert (saved.button_name_style, saved.key_reset) == ("xbox", "c")


def test_an_export_carries_the_button_names(live_server) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.controller.button_name_style = "nintendo"
    save_config(cfg, server.config_path)
    assert _export(base)["controller"]["button_name_style"] == "nintendo"


def test_the_gamepad_trigger_state_names_the_triggers_in_the_family(live_server) -> None:
    _, base = live_server
    for style, names in (("standard", "LT / RT"), ("playstation", "L2 / R2"), ("nintendo", "ZL / ZR")):
        _post_form(base, "/section/gamepad", {"enabled": "true", "deadzone": "0.15", "button_name_style": style})
        status, body = _get(base, "/section/gamepad")
        assert status == 200
        assert f'<span style="color:var(--muted);">{names} Triggers:</span>' in body


@pytest.mark.parametrize("section", _CONTROLLER_SECTIONS)
def test_keyboard_layout_is_never_broadcast_from_any_controller_section(live_server, monkeypatch, section) -> None:
    """Echoing ``GET /api/config/<section>`` back as a broadcast must not set every peer's layout."""
    from types import SimpleNamespace

    from openfollow.web import routes as routes_mod

    sent: list[dict] = []

    def _fake_send(ip, port, section_name, data, pin="", *, expected_port, sender) -> bool:
        sent.append(dict(data))
        return True

    monkeypatch.setattr(routes_mod, "_send_config_to_peer", _fake_send)
    server, base = live_server
    monkeypatch.setattr(server, "get_peers", lambda: [SimpleNamespace(name="peer", ip="10.0.0.99", web_port=80)])
    _save_layout(server, "de", "nodeadkeys")
    with urllib.request.urlopen(f"{base}/api/config/{section}", timeout=5) as resp:
        echoed = json.loads(resp.read())
    # The station's own view carries them, as it does every device-local field.
    assert (echoed["keyboard_layout"], echoed["keyboard_variant"]) == ("de", "nodeadkeys")
    status, body = _post_json(base, f"/api/config/{section}/broadcast", echoed)
    assert status == 200 and body.get("success") is True
    assert len(sent) == 1
    assert "keyboard_layout" not in sent[0]
    assert "keyboard_variant" not in sent[0]
    assert sent[0]["key_reset"] == echoed["key_reset"]


@pytest.mark.parametrize("section", _CONTROLLER_SECTIONS)
def test_keyboard_layout_from_a_peer_is_ignored_in_any_controller_section(live_server, section) -> None:
    server, base = live_server
    _save_layout(server, "de", "nodeadkeys")
    status, body = _post_json(
        base, f"/api/config/{section}", {"keyboard_layout": "jp", "keyboard_variant": "OADG109A", "key_reset": "c"}
    )
    assert status == 200 and body.get("success") is True
    saved = load_config(server.config_path).controller
    assert (saved.keyboard_layout, saved.keyboard_variant) == ("de", "nodeadkeys")
    assert saved.key_reset == "c"


def test_keyboard_variants_need_the_pin(pin_protected_server) -> None:
    _server, base, _ = pin_protected_server
    _status, body, headers = _raw_request(
        base, "/section/keyboard/variants?keyboard_layout=de", headers={"HX-Request": "true"}, method="GET"
    )
    assert {k.lower(): v for k, v in headers.items()}.get("hx-redirect") == "/login"
    assert "option" not in body


def test_restart_needs_the_pin(pin_protected_server) -> None:
    server, base, _ = pin_protected_server
    assert _post_status_with_headers(base, "/api/restart", extra_headers={}) == 401
    assert server.check_restart_requested() is False


def test_restart_through_a_foreign_origin_is_refused(pin_protected_server) -> None:
    server, base, _ = pin_protected_server
    status = _post_status_with_headers(base, "/api/restart", extra_headers={"Origin": "http://evil.example.com"})
    assert status == 403
    assert server.check_restart_requested() is False


def test_requests_share_one_parse_of_an_unchanged_config(live_server, monkeypatch) -> None:
    """Requests against an unchanged config.toml share one parse."""
    import openfollow.web.config_cache as cache_module
    import openfollow.web.routes as routes_module
    from openfollow.web.config_cache import ParsedConfigCache

    server, base = live_server
    save_config(AppConfig(), server.config_path)
    parses: list[str] = []
    real = cache_module.load_config
    monkeypatch.setattr(cache_module, "load_config", lambda path, **kw: parses.append(path) or real(path, **kw))
    # A clock in the year 2100, long past the file's mtime, so its parse may be kept.
    monkeypatch.setattr(routes_module, "_CONFIG_CACHE", ParsedConfigCache(now=lambda: 4_102_444_800.0))
    for _ in range(3):
        status, _body = _get(base, "/api/info")
        assert status == 200
    assert parses == [server.config_path]


# ---------------------------------------------------------------------------
# Measure latency (Video Source)
# ---------------------------------------------------------------------------

_DECODING = {"video": {"source_type": "rtsp", "connected": True, "phase": "decoding"}, "hud": {"window_s": 2.0}}
_NO_VIDEO = {**_DECODING, "video": {**_DECODING["video"], "connected": False}}


def _latency_stats(monkeypatch, server, stats: dict) -> None:
    monkeypatch.setattr(server, "get_runtime_stats", lambda: stats)


def _get_full(base: str, path: str) -> tuple[int, str, Any]:
    """Status, body and the headers, which read without regard to case."""
    with urllib.request.urlopen(f"{base}{path}", timeout=5) as r:
        return r.status, r.read().decode(), r.headers


def _latency_row(body: str) -> str:
    """The Camera Latency row up to its button."""
    row = body[body.index('id="video-source-latency"') :]
    return row[: row.index("</button>")]


def _footer(body: str) -> str:
    """The dialog's actions, which the page moves into the modal's footer."""
    footer = body[body.index("data-latency-footer") :]
    return footer[: footer.index("</div>")]


def _rtsp(server) -> None:
    save_config(AppConfig(video_source_type="rtsp"), server.config_path)


def test_the_row_shows_the_last_successful_result_and_when(live_server, monkeypatch) -> None:
    server, base = live_server
    _rtsp(server)
    last = {"median_ms": 64.2, "min_ms": 37.0, "max_ms": 79.4, "samples": 10, "finished_at": time.time() - 60.0}
    _latency_stats(monkeypatch, server, {**_DECODING, "latency": last})
    _, body = _get(base, "/section/video_source")
    row = _latency_row(body)
    assert "Round trip 64 ms (37 to 79 ms)<small>Measured " in row
    assert re.search(r'onclick="ofLatencyDialog\(\)"\s*>Measure latency', row)


def test_the_row_without_a_result_says_not_measured_yet(live_server, monkeypatch) -> None:
    server, base = live_server
    _rtsp(server)
    _latency_stats(monkeypatch, server, _DECODING)
    _, body = _get(base, "/section/video_source/latency")
    assert "Not measured yet." in _latency_row(body)


@pytest.mark.parametrize(
    ("stats", "reason"),
    [
        ({**_DECODING, "hud": None}, "No Operator Screen is showing on this station."),
        (_NO_VIDEO, "No video is arriving."),
    ],
    ids=["no-display", "no-video"],
)
def test_the_row_says_why_it_cannot_measure_and_disables_its_button(
    live_server, monkeypatch, stats: dict, reason: str
) -> None:
    server, base = live_server
    _rtsp(server)
    last = {"median_ms": 64.0, "min_ms": 37.0, "max_ms": 79.0, "samples": 10, "finished_at": time.time()}
    _latency_stats(monkeypatch, server, {**stats, "latency": last})
    for path in ("/", "/section/video_source"):
        _, body = _get(base, path)
        row = _latency_row(body)
        assert reason in row
        assert "Round trip" not in row
        assert re.search(r"<button[^>]*\sdisabled\s*>Measure latency", row)


def test_the_row_is_hidden_for_the_media_gallery(live_server, monkeypatch) -> None:
    server, base = live_server
    save_config(AppConfig(video_source_type="testpattern"), server.config_path)
    _latency_stats(monkeypatch, server, _DECODING)
    _, body = _get(base, "/section/video_source")
    row = _latency_row(body)
    assert 'style="display:none"' in row[: row.index(">")]
    # Switching the source type on the page hides and shows it too.
    assert "vis('video-source-latency', value !== 'testpattern');" in body


def _warning_token(body: str) -> str:
    token = re.search(r"ofLatencyDialogShown\(false, '([A-Za-z0-9_-]+)'\)", body)
    assert token, "the warnings carry their token"
    return token.group(1)


def test_the_dialog_opens_on_its_warnings_and_its_renewal_puts_the_card_up(live_server, monkeypatch) -> None:
    server, base = live_server
    _latency_stats(monkeypatch, server, _DECODING)
    status, body = _get(base, "/section/video_source/latency/dialog")
    assert status == 200
    # A GET changes nothing on the station: the card goes up when the dialog's renewal posts.
    assert not server.latency_warning.showing()
    hazard = body.index("WARNING: PHOTOSENSITIVITY / EPILEPSY SEIZURES")
    show = body.index("Never during a show.")
    assert "For about 5 seconds, longer with a slow camera, the Operator Screen shows no video and no markers" in body
    assert hazard < show < body.index("The station flashes its Operator Screen")
    assert body.count('<div class="notice warning">') == 2
    footer = _footer(body)
    assert "hx-swap-oob" not in body
    assert re.search(r'onclick="closeModal\(\)" data-autofocus>Cancel</button>', footer)
    assert re.search(r'class="primary" hx-post="/section/video_source/latency"', footer)
    assert 'data-error-lead="Not started."' in footer
    # Free to close; the card is put up and renewed while the warnings show in an open dialog.
    token = _warning_token(body)
    renew = body[body.index('id="latency-warning-renewal"') :]
    renew = renew[: renew.index("></div>")]
    assert 'hx-post="/section/video_source/latency/warning"' in renew
    assert f"""hx-vals='{{"token": "{token}"}}'""" in renew
    assert "data-error-quiet" in renew
    assert (
        'hx-trigger="load[ofLatencyWarningLive(this)], every 1s [!document.hidden && ofLatencyWarningLive(this)],'
        ' poll-shown[ofLatencyWarningLive(this)] from:body"'
    ) in renew
    assert _post_form(base, "/section/video_source/latency/warning", {"token": token})[0] == 204
    assert server.latency_warning.showing()
    assert 'role="alert"' not in body


@pytest.mark.parametrize(
    "status",
    [
        {
            "state": "done",
            "measured": 10,
            "result": {"median_ms": 64.0, "min_ms": 37.0, "max_ms": 79.0, "level": "success"},
        },
        {"state": "failed", "measured": 0, "failure": {"reason": "no_rise", "text": "No flash seen.", "action": ""}},
    ],
    ids=["after-a-result", "after-a-failure"],
)
def test_the_dialog_opens_on_its_warnings_again_after_a_run(live_server, monkeypatch, status: dict) -> None:
    server, base = live_server
    _latency_stats(monkeypatch, server, _DECODING)
    server._command_queue.set_latency_status(status)
    _, body = _get(base, "/section/video_source/latency/dialog")
    assert "WARNING: PHOTOSENSITIVITY / EPILEPSY SEIZURES" in body
    assert "Round trip" not in body and "No flash seen." not in body
    assert _warning_token(body)


def test_a_run_started_elsewhere_shows_measuring_with_no_way_out(live_server, monkeypatch) -> None:
    server, base = live_server
    _latency_stats(monkeypatch, server, _DECODING)
    server._command_queue.set_latency_status({"state": "running", "measured": 4})
    _, body = _get(base, "/section/video_source/latency/dialog")
    assert "Measuring: 4 of 10 changes seen." in body
    assert "The Operator Screen is flashing." in body
    assert "<button" not in _footer(body)
    assert "ofLatencyDialogShown(true, '')" in body
    assert not server.latency_warning.showing()
    progress = body[body.index('id="latency-progress"') :]
    progress = progress[: progress.index(">")]
    assert 'hx-get="/section/video_source/latency/dialog?poll=1"' in progress
    assert 'hx-trigger="every 1s [!document.hidden], poll-shown from:body"' in progress
    assert 'role="alert"' not in body


def test_a_run_s_progress_answers_alone_while_it_lasts(live_server, monkeypatch) -> None:
    server, base = live_server
    _latency_stats(monkeypatch, server, _DECODING)
    server._command_queue.set_latency_status({"state": "running", "measured": 7})
    status, body, headers = _get_full(base, "/section/video_source/latency/dialog?poll=1")
    assert status == 200
    assert "Measuring: 7 of 10 changes seen." in body
    assert "data-latency-footer" not in body
    assert "HX-Retarget" not in headers


@pytest.mark.parametrize(
    ("median", "level", "notice", "sub"),
    [
        (64.0, "success", "notice success", "Measured over 10 changes."),
        (180.0, "caution", "notice warning", "Lower the buffering of the camera and the stream, then measure again."),
        (420.0, "error", "notice error", "Lower the buffering of the camera and the stream, then measure again."),
    ],
)
def test_the_run_s_end_turns_the_dialog_to_its_result(
    live_server, monkeypatch, median: float, level: str, notice: str, sub: str
) -> None:
    server, base = live_server
    _latency_stats(monkeypatch, server, _DECODING)
    result = {"median_ms": median, "min_ms": median - 10, "max_ms": median + 12.4, "samples": 10, "level": level}
    server._command_queue.set_latency_status({"state": "done", "measured": 10, "result": result})
    _, body, headers = _get_full(base, "/section/video_source/latency/dialog?poll=1")
    assert headers.get("HX-Retarget") == "#latency-dialog" and headers.get("HX-Reswap") == "outerHTML"
    assert f'<div class="{notice}">' in body
    assert f"Round trip {median:.0f} ms ({median - 10:.0f} to {median + 12.4:.0f} ms)." in body
    assert sub in body
    footer = _footer(body)
    assert re.search(r'hx-post="/section/video_source/latency"[^>]*>Measure again</button>', footer)
    # Focus lands on Close, so one Enter never starts another flashing run.
    assert re.search(r'class="primary" onclick="closeModal\(\)" data-autofocus>Close</button>', footer)
    assert footer.count("data-autofocus") == 1
    assert "ofLatencyDialogShown(false, '')" in body
    assert not server.latency_warning.showing()


def test_a_failed_run_turns_the_dialog_to_what_was_seen(live_server, monkeypatch) -> None:
    server, base = live_server
    _latency_stats(monkeypatch, server, _DECODING)
    failure = {"reason": "no_rise", "text": "No flash seen in the video within 3 s.", "action": "Point the camera."}
    server._command_queue.set_latency_status({"state": "failed", "measured": 0, "failure": failure})
    _, body, _headers = _get_full(base, "/section/video_source/latency/dialog?poll=1")
    assert '<div class="notice error">' in body
    assert "No flash seen in the video within 3 s." in body and "Point the camera." in body
    footer = _footer(body)
    assert re.search(r'hx-post="/section/video_source/latency"[^>]*>Try again</button>', footer)
    assert ">Close</button>" in footer


def test_start_runs_the_measurement_and_takes_the_card_down(live_server, monkeypatch) -> None:
    server, base = live_server
    _latency_stats(monkeypatch, server, _DECODING)
    _, intro = _get(base, "/section/video_source/latency/dialog")
    token = _warning_token(intro)
    _post_form(base, "/section/video_source/latency/warning", {"token": token})
    assert server.latency_warning.showing()
    status, body = _post_form(base, "/section/video_source/latency", {"token": token})
    assert status == 200
    assert server._command_queue.consume_latency_requested()
    assert not server.latency_warning.showing()
    assert "Measuring: 0 of 10 changes seen." in body
    assert "<button" not in _footer(body)
    # A renewal still on its way never brings the card back.
    _post_form(base, "/section/video_source/latency/warning", {"token": token})
    assert not server.latency_warning.showing()


def test_measure_again_starts_at_once_without_the_warnings(live_server, monkeypatch) -> None:
    server, base = live_server
    _latency_stats(monkeypatch, server, _DECODING)
    result = {"median_ms": 64.0, "min_ms": 37.0, "max_ms": 79.0, "samples": 10, "level": "success"}
    server._command_queue.set_latency_status({"state": "done", "measured": 10, "result": result})
    status, body = _post_form(base, "/section/video_source/latency", {})
    assert status == 200
    assert server._command_queue.consume_latency_requested()
    assert "Measuring:" in body and "PHOTOSENSITIVITY" not in body
    assert not server.latency_warning.showing()


@pytest.mark.parametrize(
    ("stats", "reason"),
    [
        ({**_DECODING, "hud": None}, "No Operator Screen is showing on this station."),
        (_NO_VIDEO, "No video is arriving."),
        ({**_DECODING, "video": {**_DECODING["video"], "phase": "data_arriving"}}, "No video is arriving."),
        ({**_DECODING, "video": {**_DECODING["video"], "source_type": "testpattern"}}, "The Media Gallery plays"),
        ({}, "No Operator Screen is showing on this station."),
    ],
    ids=["no-display", "not-connected", "not-decoding", "gallery", "no-stats"],
)
def test_start_while_it_cannot_run_answers_409_with_the_reason(
    live_server, monkeypatch, stats: dict, reason: str
) -> None:
    server, base = live_server
    _latency_stats(monkeypatch, server, stats)
    status, body = _post_form(base, "/section/video_source/latency", {})
    assert status == 409
    answer = json.loads(body)
    assert answer["error"].startswith(reason) and answer["action"]
    assert not server._command_queue.consume_latency_requested()


def test_the_warning_card_is_put_up_and_taken_down_by_its_token(live_server) -> None:
    server, base = live_server
    token = "Abc_DEF-123456789"
    assert not server.latency_warning.showing()
    status, _body = _post_form(base, "/section/video_source/latency/warning", {"token": token})
    assert status == 204 and server.latency_warning.showing()
    status, _body = _post_form(base, f"/section/video_source/latency/warning/close?token={token}", {})
    assert status == 204 and not server.latency_warning.showing()


@pytest.mark.parametrize("token", ["", "short", "x" * 65, "bad token!!!!!!!!"])
def test_a_malformed_warning_token_is_refused(live_server, token: str) -> None:
    _, base = live_server
    query = urllib.parse.urlencode({"token": token})
    assert _post_form(base, "/section/video_source/latency/warning", {"token": token})[0] == 400
    assert _post_form(base, f"/section/video_source/latency/warning/close?{query}", {})[0] == 400


def test_a_renewal_from_another_site_is_refused_and_a_get_puts_nothing_up(live_server) -> None:
    server, base = live_server
    status, _body, _headers = _post_form_full(
        base,
        "/section/video_source/latency/warning",
        {"token": "Abc_DEF-123456789"},
        headers={"Origin": "http://203.0.113.9", "Referer": "http://203.0.113.9/"},
    )
    assert status == 403
    assert _get(base, "/section/video_source/latency/warning?token=Abc_DEF-123456789")[0] == 405
    assert not server.latency_warning.showing()


def _latency_key(body: str) -> str:
    match = re.search(r'id="video-source-latency-key" name="latency" value="(\d+)"', body)
    assert match, "the row carries its key"
    return match.group(1)


def test_the_idle_latency_row_turns_on_once_video_is_decoding_without_a_reload(live_server, monkeypatch) -> None:
    server, base = live_server
    _rtsp(server)
    _latency_stats(monkeypatch, server, _NO_VIDEO)
    _, section = _get(base, "/section/video_source")
    shown = _latency_key(section)
    poll = section[section.index('id="video-source-failure"') :]
    assert 'hx-include="#video-source-latency-key"' in poll[: poll.index(">")]
    # Nothing changed: the source-status poll leaves the row alone.
    _, body = _get(base, f"/section/video_source/failure?latency={shown}")
    assert "video-source-latency" not in body
    _latency_stats(monkeypatch, server, _DECODING)
    _, body = _get(base, f"/section/video_source/failure?latency={shown}")
    row = _latency_row(body)
    assert 'hx-swap-oob="true"' in row[: row.index(">")]
    assert re.search(r'onclick="ofLatencyDialog\(\)"\s*>Measure latency', row)
    assert "No video is arriving." not in row
    _, again = _get(base, f"/section/video_source/failure?latency={_latency_key(body)}")
    assert "video-source-latency" not in again


def test_a_new_latency_result_reaches_the_row_through_the_status_poll(live_server, monkeypatch) -> None:
    server, base = live_server
    _rtsp(server)
    _latency_stats(monkeypatch, server, _DECODING)
    _, section = _get(base, "/section/video_source")
    last = {"median_ms": 64.0, "min_ms": 37.0, "max_ms": 79.0, "samples": 10, "finished_at": time.time()}
    _latency_stats(monkeypatch, server, {**_DECODING, "latency": last})
    _, body = _get(base, f"/section/video_source/failure?latency={_latency_key(section)}")
    assert "Round trip 64 ms (37 to 79 ms)" in _latency_row(body)


def test_the_setup_wizard_s_status_poll_gets_no_latency_row(live_server, monkeypatch) -> None:
    server, base = live_server
    _latency_stats(monkeypatch, server, _DECODING)
    _, body = _get(base, "/section/video_source/failure")
    assert "video-source-latency" not in body


def test_the_latency_key_is_never_saved_with_the_video_source_form(live_server, monkeypatch) -> None:
    server, base = live_server
    _latency_stats(monkeypatch, server, _DECODING)
    _, body = _get(base, "/section/video_source")
    key = body[body.rindex("<", 0, body.index('id="video-source-latency-key"')) :]
    # Owned by a form id that does not exist, so the form leaves it out.
    assert 'form="video-source-latency-unsaved"' in key[: key.index(">")]
    assert 'id="video-source-latency-unsaved"' not in body


_PLATFORM_BOX = '<div class="notice error platform-warning">'


@pytest.fixture()
def on_windows(monkeypatch):
    from openfollow import platform_support

    monkeypatch.setattr(platform_support, "current", lambda: platform_support.PlatformSupport(False, "Windows"))


@pytest.mark.parametrize(
    ("path", "navigation", "panels"),
    [
        ("/", '<div class="tab-bar">', 'class="tab-content'),
        ("/about", '<div class="tab-bar">', 'class="tab-content'),
        ("/wizard", '<nav class="wizard-steps"', 'class="wizard-content"'),
    ],
    ids=["index", "about", "wizard"],
)
def test_the_platform_box_sits_between_the_navigation_and_the_panels(
    on_windows, live_server, path: str, navigation: str, panels: str
) -> None:
    _, base = live_server
    status, body = _get(base, path)
    assert status == 200
    assert body.count(_PLATFORM_BOX) == 1
    assert body.index(navigation) < body.index(_PLATFORM_BOX) < body.index(panels)
    assert "<div>Unsupported platform: Windows</div>" in body
    assert "Never use this setup in a show!</div>" in body


def test_a_desktop_box_names_the_display_manager_and_opens_its_help(monkeypatch, live_server) -> None:
    from openfollow import platform_support

    support = platform_support.PlatformSupport(False, "Debian GNU/Linux 13 (trixie) with a desktop", "GDM")
    monkeypatch.setattr(platform_support, "current", lambda: support)
    _, base = live_server
    for path in ("/", "/about", "/wizard"):
        body = _get(base, path)[1]
        box = body[body.index('<div class="notice error platform-warning has-help">') :]
        box = box[: box.index("</button>")]
        assert "<div>Unsupported platform: Debian GNU/Linux 13 (trixie) with a desktop</div>" in box
        assert "GDM starts a desktop at boot, which can keep the Operator Screen off the display." in box
        assert 'data-help-open="desktop"' in box


def test_a_platform_box_without_a_display_manager_has_no_help(on_windows, live_server) -> None:
    _, base = live_server
    body = _get(base, "/")[1]
    box = body[body.index(_PLATFORM_BOX) :]
    assert 'data-help-open="desktop"' not in box[: box.index("</div>\n</div>")]


def test_the_desktop_help_shows_the_command(live_server) -> None:
    _, base = live_server
    status, body = _get(base, "/help/desktop.html")
    assert status == 200
    assert "sudo systemctl set-default multi-user.target &amp;&amp; sudo reboot" in body
    assert "su - -c 'systemctl set-default multi-user.target &amp;&amp; reboot'" in body


@pytest.mark.parametrize("doc", ["desktop", "kiosk-display", "system-permissions"])
def test_the_help_a_login_page_box_opens_needs_no_login(pin_protected_server, doc: str) -> None:
    _, base, _ = pin_protected_server
    status, body = _get(base, f"/help/{doc}.html")
    assert status == 200
    assert "<h2>Login</h2>" not in body


def test_any_other_help_still_needs_a_login(pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    status, body = _get(base, "/help/zone_editor.html")
    assert status != 200 or "<h2>Login</h2>" in body


def test_a_page_without_navigation_shows_the_box_under_the_header(on_windows, pin_protected_server) -> None:
    _, base, _ = pin_protected_server
    status, body = _get(base, "/login")
    assert status == 200
    assert body.count(_PLATFORM_BOX) == 1
    assert body.index("</header>") < body.index(_PLATFORM_BOX) < body.index("<h2>Login</h2>")


def test_the_refused_page_shows_the_box(on_windows, live_server) -> None:
    _, base = live_server
    headers = {"Origin": _REFUSED_ORIGIN, "Sec-Fetch-Mode": "navigate", "Accept": "text/html"}
    status, body, _ = _raw_request(base, "/logout", headers=headers)
    assert status == 403
    assert body.count(_PLATFORM_BOX) == 1


def test_developer_mode_hides_the_box_from_the_next_request(on_windows, live_server) -> None:
    server, base = live_server
    cfg = load_config(server.config_path)
    cfg.ui.developer_mode = True
    save_config(cfg, server.config_path)
    for path in ("/", "/about", "/wizard"):
        assert _PLATFORM_BOX not in _get(base, path)[1]


_PRIVILEGE_BOX = '<div class="notice error privilege-warning">'


@pytest.mark.parametrize(
    ("path", "navigation", "panels"),
    [
        ("/", '<div class="tab-bar">', 'class="tab-content'),
        ("/about", '<div class="tab-bar">', 'class="tab-content'),
        ("/wizard", '<nav class="wizard-steps"', 'class="wizard-content"'),
    ],
    ids=["index", "about", "wizard"],
)
@pytest.mark.parametrize("warning", ["NO_SUDO", "RULES_MISSING"])
def test_the_privilege_box_names_the_problem_and_its_fix(
    live_server, path: str, navigation: str, panels: str, warning: str
) -> None:
    from bottle import html_escape

    from openfollow.privilege import readiness

    server, base = live_server
    shown = getattr(readiness, warning)
    server._privilege_warning_provider = lambda: shown
    status, body = _get(base, path)
    assert status == 200
    assert body.count(_PRIVILEGE_BOX) == 1
    assert body.index(navigation) < body.index(_PRIVILEGE_BOX) < body.index(panels)
    box = body[body.index(_PRIVILEGE_BOX) :]
    assert f"<div>{html_escape(shown.title)}</div>" in box
    assert f'<div class="notice-sub">{html_escape(shown.step)}</div>' in box
    assert 'data-help-open="system-permissions"' in box[: box.index("</button>")]


def test_a_page_without_navigation_shows_the_privilege_box(pin_protected_server) -> None:
    from openfollow.privilege import readiness

    server, base, _ = pin_protected_server
    server._privilege_warning_provider = lambda: readiness.NO_SUDO
    status, body = _get(base, "/login")
    assert status == 200
    assert body.count(_PRIVILEGE_BOX) == 1


def test_working_privileges_show_no_privilege_box(live_server) -> None:
    server, base = live_server
    server._privilege_warning_provider = lambda: None
    for path in ("/", "/about", "/wizard"):
        assert _PRIVILEGE_BOX not in _get(base, path)[1]


def test_a_failing_privilege_check_shows_the_page_without_the_box(live_server) -> None:
    server, base = live_server

    def _boom() -> None:
        raise RuntimeError("probe failed")

    server._privilege_warning_provider = _boom
    status, body = _get(base, "/")
    assert status == 200
    assert _PRIVILEGE_BOX not in body


@pytest.mark.parametrize(("reason", "css"), [("software", "warning"), ("no-device", "error"), ("unusable", "error")])
def test_every_page_names_a_missing_display(monkeypatch, pin_protected_server, reason: str, css: str) -> None:
    from openfollow import kiosk_display

    fallback = kiosk_display.detect({kiosk_display.KIOSK_DISPLAY_ENV: reason})
    monkeypatch.setattr(kiosk_display, "current", lambda: fallback)
    _, base, _ = pin_protected_server
    body = _get(base, "/login")[1]
    box = f'<div class="notice {css} kiosk-warning">'
    assert body.count(box) == 1
    assert fallback is not None and f"<div>{fallback.title}</div>" in body
    assert 'data-help-open="kiosk-display"' in body


@pytest.mark.parametrize("path", ["/", "/about", "/wizard"])
def test_a_page_with_navigation_shows_the_display_box_once(monkeypatch, live_server, path: str) -> None:
    from openfollow import kiosk_display

    _, base = live_server
    assert 'kiosk-warning">' not in _get(base, path)[1]
    fallback = kiosk_display.detect({kiosk_display.KIOSK_DISPLAY_ENV: "no-device"})
    monkeypatch.setattr(kiosk_display, "current", lambda: fallback)
    assert _get(base, path)[1].count('<div class="notice error kiosk-warning">') == 1


def test_the_system_permissions_help_explains_both_fixes(live_server) -> None:
    _, base = live_server
    status, body = _get(base, "/help/system-permissions.html")
    assert status == 200
    assert "apt-get install -y sudo" in body
    assert "--reinstall" in body


def test_a_supported_platform_shows_no_box(live_server) -> None:
    _, base = live_server
    for path in ("/", "/about", "/wizard"):
        assert "Unsupported platform" not in _get(base, path)[1]
