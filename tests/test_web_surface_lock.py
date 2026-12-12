# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The Surface Lock on the web: the switch, the banner, the station list and the API."""

from __future__ import annotations

import urllib.error
import urllib.request

import pytest

from openfollow.surface_lock import SOURCE_API, SOURCE_WEB, SurfaceLock
from tests.test_web_server import (
    _get,
    _get_json,
    _post_form,
    _post_form_full,
    _post_json_status,
    _post_raw_json,
    live_server,
    pin_protected_server,
)

pytestmark = pytest.mark.integration

_LOCKED_CHECKED = 'name="surface_locked" value="true" checked'
_UNLOCKED_CHECKED = 'name="surface_locked" value="false" checked'

__all__ = ["live_server", "pin_protected_server"]


@pytest.fixture
def station(live_server):  # noqa: ANN001, ANN201
    server, base = live_server
    server.surface_lock = SurfaceLock()
    return server, base


def _swap_ids(body: str) -> list[str]:
    import re

    return re.findall(r'id="([^"]+)"[^>]*hx-swap-oob="true"', body)


# -- The switch and the banner -------------------------------------------------


def test_locked_asks_for_a_lock_and_the_page_follows(station) -> None:  # noqa: ANN001
    server, base = station
    status, body, headers = _post_form_full(base, "/section/surface-lock", {"surface_locked": "true"})
    assert status == 200
    assert server.surface_lock.take_request() == (True, SOURCE_WEB)
    # Only the banner, which every page has; the switch, on one page only, fetches itself on the event.
    assert _swap_ids(body) == ["surface-lock-banner"]
    assert "Surface locked" in body
    assert {k.lower(): v for k, v in headers.items()}.get("hx-trigger") == "surface-lock-changed"


@pytest.mark.parametrize("form", [{"surface_locked": "false"}, {}], ids=["unlocked", "banner-unlock"])
def test_unlocked_or_the_banners_unlock_asks_for_an_unlock(station, form: dict[str, str]) -> None:  # noqa: ANN001
    server, base = station
    server.surface_lock.apply(True)
    status, body = _post_form(base, "/section/surface-lock", form)
    assert status == 200
    assert server.surface_lock.take_request() == (False, SOURCE_WEB)
    assert "Surface locked" not in body


def test_the_switch_follows_a_lock_made_elsewhere(station) -> None:  # noqa: ANN001
    server, base = station
    _status, body = _get(base, "/section/surface-lock/switch")
    assert _LOCKED_CHECKED not in body
    assert _UNLOCKED_CHECKED in body
    server.surface_lock.request(True, SOURCE_API)
    _status, body = _get(base, "/section/surface-lock/switch")
    assert _LOCKED_CHECKED in body
    assert _UNLOCKED_CHECKED not in body
    assert (
        'hx-trigger="every 5s [pollShown(this)], poll-shown[pollShown(this)] from:body, surface-lock-changed from:body"'
        in body
    )


def test_the_banner_shows_on_every_page_while_locked(station) -> None:  # noqa: ANN001
    server, base = station
    for path in ("/", "/wizard"):
        _status, body = _get(base, path)
        assert 'id="surface-lock-banner"' in body
        assert "Surface locked" not in body
    server.surface_lock.apply(True)
    for path in ("/", "/wizard"):
        _status, body = _get(base, path)
        assert "Surface locked" in body
        assert 'hx-post="/section/surface-lock"' in body


def test_a_pending_lock_already_shows(station) -> None:  # noqa: ANN001
    """A page rendered right after the switch shows the lock the loop has not applied yet."""
    server, base = station
    server.surface_lock.request(True, SOURCE_WEB)
    _status, body = _get(base, "/section/surface-lock/banner")
    assert "Surface locked" in body


def test_the_banner_poll_follows_a_lock_made_elsewhere(station) -> None:  # noqa: ANN001
    server, base = station
    _status, body = _get(base, "/section/surface-lock/banner")
    assert "Surface locked" not in body
    server.surface_lock.apply(True)
    _status, body = _get(base, "/section/surface-lock/banner")
    assert "Surface locked" in body


def test_the_switch_sits_in_station_settings_outside_advanced(station) -> None:  # noqa: ANN001
    server, base = station
    server.surface_lock.apply(True)
    _status, body = _get(base, "/")
    start = body.index('data-fold-key="general-station"')
    box = body[start : body.index('data-fold-key="general-network-interface"', start)]
    switch = box.index('id="general-surface-lock"')
    assert switch < box.index('<details class="inline-advanced">')
    assert _LOCKED_CHECKED in box


def test_the_general_section_draws_the_switch_as_it_is(station) -> None:  # noqa: ANN001
    server, base = station
    server.surface_lock.apply(True)
    _status, body = _get(base, "/section/general")
    assert _LOCKED_CHECKED in body


def test_the_switch_poll_lets_the_newest_answer_win(station) -> None:  # noqa: ANN001
    _server, base = station
    _status, body = _get(base, "/section/surface-lock/switch")
    assert '<div id="general-surface-lock-section" hx-get' in body
    assert body.index('hx-sync="this:replace"') < body.index("<form")


def test_the_post_is_not_aborted_by_the_refetch_it_starts(station) -> None:  # noqa: ANN001
    """htmx inherits hx-sync: the form needs its own, or the wrapper's refetch aborts it before the banner swap."""
    _server, base = station
    _status, body = _get(base, "/section/surface-lock/switch")
    form = body[body.index("<form") : body.index(">", body.index("<form"))]
    assert 'hx-sync="this:replace"' in form


def test_the_station_list_marks_only_this_station(station) -> None:  # noqa: ANN001
    server, base = station
    _status, body = _get(base, "/section/overview")
    assert "peer-lock" not in body
    server.surface_lock.apply(True)
    _status, body = _get(base, "/section/overview")
    assert body.count('class="peer-lock"') == 1
    local = body[body.index('class="peer-item local') : body.index("</div>")]
    assert 'aria-label="Surface locked"' in local


def test_without_a_lock_the_routes_say_so(live_server) -> None:  # noqa: ANN001
    _server, base = live_server
    assert _post_form(base, "/section/surface-lock", {"surface_locked": "on"})[0] == 503
    assert _get(base, "/api/surface-lock")[0] == 503


# -- The API -------------------------------------------------------------------


def test_the_api_reports_the_state(station) -> None:  # noqa: ANN001
    server, base = station
    assert _get_json(base, "/api/surface-lock") == (200, {"locked": False})
    server.surface_lock.apply(True)
    assert _get_json(base, "/api/surface-lock") == (200, {"locked": True})


@pytest.mark.parametrize("locked", [True, False])
def test_the_api_locks_and_unlocks(station, locked: bool) -> None:  # noqa: ANN001
    server, base = station
    server.surface_lock.apply(not locked)
    assert _post_raw_json(base, "/api/surface-lock", {"locked": locked}) == (200, {"locked": locked})
    assert server.surface_lock.take_request() == (locked, SOURCE_API)


@pytest.mark.parametrize(
    "payload",
    [{}, {"locked": "true"}, {"locked": 1}, {"locked": None}, {"lock": True}, [True], True, "locked"],
)
def test_the_api_refuses_anything_but_a_boolean(station, payload: object) -> None:  # noqa: ANN001
    server, base = station
    status, body = _post_raw_json(base, "/api/surface-lock", payload)
    assert status == 400
    assert "locked" in body["error"]
    assert server.surface_lock.take_request() is None


def test_the_api_refuses_a_body_that_is_not_json(station) -> None:  # noqa: ANN001
    server, base = station
    req = urllib.request.Request(
        f"{base}/api/surface-lock", data=b"lock", headers={"Content-Type": "application/json"}, method="POST"
    )
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 400
    assert server.surface_lock.take_request() is None


def test_the_api_needs_the_station_login(pin_protected_server) -> None:  # noqa: ANN001
    server, base, _pin = pin_protected_server
    server.surface_lock = SurfaceLock()
    assert _post_json_status(base, "/api/surface-lock", {"locked": True}) == 401
    assert server.surface_lock.take_request() is None
    try:
        urllib.request.urlopen(f"{base}/api/surface-lock", timeout=5)
        status = 200
    except urllib.error.HTTPError as e:
        status = e.code
    assert status == 401
