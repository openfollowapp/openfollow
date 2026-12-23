# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Station Network: every other station's row opens that station's web UI in a new window."""

from __future__ import annotations

import time

import pytest
from bottle import template

from openfollow.web import server as _server_module  # noqa: F401 - registers tpl path
from openfollow.web.discovery import PeerInfo
from openfollow.web.peer_reachability import ANSWERS, CHECKING, NOT_ANSWERING, NOT_CHECKED, NOT_HEARD, PeerRow

pytestmark = pytest.mark.unit

_LOCAL = PeerInfo(name="Stage Left", ip="192.0.2.10", web_port=80, version="0.4.3", last_seen=time.monotonic())


def _render(*peers: PeerInfo, state: str = ANSWERS, detail: str = "Answers in 3 ms", version: str = "") -> str:
    rows = [PeerRow(peer, state, detail, version) for peer in peers]
    return template("partials/overview_peers", local=_LOCAL, rows=rows)


def _peer(name: str = "Stage Right", ip: str = "192.0.2.11", port: int = 80) -> PeerInfo:
    return PeerInfo(name=name, ip=ip, web_port=port, version="0.4.3", last_seen=time.monotonic())


@pytest.mark.parametrize("state", [ANSWERS, CHECKING, NOT_ANSWERING, NOT_CHECKED, NOT_HEARD])
def test_another_station_opens_in_a_new_window(state: str) -> None:
    html = _render(_peer(), state=state)
    assert 'href="http://192.0.2.11:80/" target="_blank" rel="noopener noreferrer">' in html


def test_this_station_is_not_a_link() -> None:
    html = _render(_peer())
    assert '<div class="peer-item local">' in html
    assert "http://192.0.2.10" not in html


def test_the_link_uses_the_port_the_station_advertises() -> None:
    assert 'href="http://192.0.2.11:8080/"' in _render(_peer(port=8080))


def test_an_ipv6_address_is_bracketed_in_the_link() -> None:
    assert 'href="http://[2001:db8::5]:80/"' in _render(_peer(ip="2001:db8::5"))


def test_a_station_name_is_escaped() -> None:
    html = _render(_peer(name='<img src=x onerror="alert(1)">'))
    assert "<img" not in html
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in html


def test_a_screen_reader_hears_that_the_link_opens_a_new_window() -> None:
    html = _render(_peer())
    assert 'Stage Right<span class="visually-hidden"> (opens in a new window)</span>' in html


def _row(html: str) -> str:
    return html[html.index('<a class="peer-item') :].split("</a>", 1)[0]


@pytest.mark.parametrize(
    ("state", "detail", "row_class", "chip"),
    [
        (ANSWERS, "Answers in 3 ms", "online", None),
        (CHECKING, "Checking", "online", None),
        (NOT_ANSWERING, "Connection refused", "caution", '<span class="stat-chip warn">Web UI not answering</span>'),
        (NOT_CHECKED, "Serves on port 22", "caution", '<span class="stat-chip warn">Not checked</span>'),
        (NOT_HEARD, "for 2 min", "offline", '<span class="stat-chip off">Not heard</span>'),
    ],
)
def test_each_row_says_whether_its_web_ui_answers(state: str, detail: str, row_class: str, chip: str | None) -> None:
    row = _row(_render(_peer(), state=state, detail=detail))
    assert row.startswith(f'<a class="peer-item {row_class}"')
    assert f'<span class="peer-detail">{detail}</span>' in row
    assert ("stat-chip" in row) is (chip is not None)
    if chip:
        assert chip in row
    assert '<span class="peer-status">' + ("○" if state == NOT_HEARD else "●") + "</span>" in row


def test_what_the_check_saw_is_escaped() -> None:
    row = _row(_render(_peer(), state=NOT_ANSWERING, detail="<b>refused</b>"))
    assert "<b>" not in row
    assert "&lt;b&gt;refused&lt;/b&gt;" in row


def test_a_station_on_another_version_says_which_beside_its_name() -> None:
    row = _row(_render(_peer(), version="0.5.0"))
    assert (
        'Stage Right<span class="peer-version">Version 0.5.0</span><span class="visually-hidden">'
        " (opens in a new window)</span>" in row
    )
    assert "peer-version" not in _row(_render(_peer()))


def test_a_version_from_a_beacon_is_escaped() -> None:
    row = _row(_render(_peer(), version="<script>"))
    assert "<script>" not in row
    assert "Version &lt;script&gt;" in row


def test_every_row_keeps_the_state_column_so_the_addresses_line_up() -> None:
    html = _render(_peer())
    local = html[html.index('<div class="peer-item local">') :].split("</div>", 1)[0]
    assert '<span class="peer-state"></span>' in local
    assert '<span class="peer-state">' in _row(html)


def test_no_other_station_says_so() -> None:
    assert "No other stations discovered yet." in _render()
