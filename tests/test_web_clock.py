# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The clock on the web side: ``/api/clock``, the Clock row and the bundle's section A7."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import openfollow.web.discovery as discovery_module
from openfollow.configuration import AppConfig, save_config
from openfollow.web import diagnostics as diag
from openfollow.web.labels import clock_chip
from openfollow.web.server import ConfigWebServer
from tests._ports import live_on_free_port
from tests._status_boxes import render_boxes

pytestmark = pytest.mark.integration

_NOW_MS = 1_800_000_000_000


class _Clock:
    def __init__(self) -> None:
        self.reports: list[tuple[float, str]] = []

    def report_browser(self, epoch: float, address: str) -> bool:
        self.reports.append((epoch, address))
        return True

    def status(self) -> dict[str, Any]:
        return {"source": "ntp"}

    def beacon_fields(self) -> dict[str, Any]:
        return {"time": 1_800_000_000.0, "time_source": "ntp", "time_sync_age": 3.0, "time_station": "ab"}


@pytest.fixture()
def station(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ConfigWebServer, str, _Clock]]:
    for beacon in (discovery_module.BeaconSender, discovery_module.BeaconReceiver):
        monkeypatch.setattr(beacon, "start", lambda self: None)
        monkeypatch.setattr(beacon, "stop", lambda self: None)
    clock = _Clock()
    with live_on_free_port(
        lambda port: ConfigWebServer(
            config_path=str(tmp_path / "config.toml"),
            host="127.0.0.1",
            port=port,
            clock_sync=clock,  # type: ignore[arg-type]
        )
    ) as (server, base):
        yield server, base, clock


def _ask(base: str, path: str, body: bytes | None = None) -> tuple[int, str]:
    request = urllib.request.Request(f"{base}{path}", data=body)
    try:
        with urllib.request.urlopen(request, timeout=5) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_a_report_reaches_the_clock_with_the_connections_address(station: Any) -> None:
    _server, base, clock = station
    assert _ask(base, "/api/clock", json.dumps({"now_ms": _NOW_MS}).encode()) == (200, '{"taken": true}')
    assert clock.reports == [(_NOW_MS / 1000, "127.0.0.1")]


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"\xff",
        b"not json",
        b"[]",
        b"{}",
        b'{"now_ms": null}',
        b'{"now_ms": "abc"}',
        b'{"now_ms": true}',
        b'{"now_ms": NaN}',
        b'{"now_ms": 12}',
        b'{"now_ms": 9999999999999999}',
        json.dumps({"now_ms": _NOW_MS, "more": "x" * 300}).encode(),
    ],
)
def test_a_malformed_report_is_a_400(station: Any, body: bytes) -> None:
    _server, base, clock = station
    status, answer = _ask(base, "/api/clock", body)
    assert (status, clock.reports) == (400, [])
    assert "now_ms" in json.loads(answer)["error"]


def test_the_status_is_served_and_empty_without_a_clock(station: Any) -> None:
    server, base, _clock = station
    assert _ask(base, "/api/clock") == (200, '{"source": "ntp"}')
    server.clock_sync = None
    assert _ask(base, "/api/clock") == (200, "{}")
    assert _ask(base, "/api/clock", json.dumps({"now_ms": _NOW_MS}).encode()) == (200, '{"taken": false}')


def test_a_station_with_a_pin_takes_no_report_from_outside(station: Any) -> None:
    server, base, clock = station
    save_config(AppConfig(web_pin="1234"), server.config_path)
    assert _ask(base, "/api/clock", json.dumps({"now_ms": _NOW_MS}).encode())[0] == 401
    assert clock.reports == []
    # Nor does the login page try.
    assert "clock-report.js" not in _ask(base, "/login")[1]


@pytest.mark.parametrize("path", ["/", "/wizard"])
def test_the_pages_report_the_browsers_clock(station: Any, path: str) -> None:
    assert "/assets/js/clock-report.js" in _ask(station[1], path)[1]


def test_the_beacon_carries_the_clocks_time(station: Any) -> None:
    packet = discovery_module.BeaconPacket.from_bytes(station[0].beacon_sender._beacon())
    assert packet is not None
    assert (packet.time, packet.time_source, packet.time_sync_age, packet.time_station) == (1.8e9, "ntp", 3.0, "ab")


# -- the Clock row --------------------------------------------------------------

_PEER = {"name": "Stage Left", "ip": "192.0.2.11"}


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        ({}, ("", "Not synced", "")),
        ({"source": "ntp"}, ("ok", "NTP", "")),
        ({"source": "browser"}, ("ok", "Browser", "")),
        ({"source": "browser", "peer": _PEER}, ("ok", "Stage Left", "")),
        ({"source": "ntp", "peer": {"name": "", "ip": "192.0.2.11"}}, ("ok", "192.0.2.11", "")),
        ({"source": "ntp", "peer": {"name": "", "ip": ""}}, ("ok", "Another station", "")),
        ({"not_set_because": "Why.", "difference_s": -42.0}, ("warn", "Not synced", "Off by 42 s. Why.")),
        ({"not_set_because": "Why.", "difference_s": 0.44}, ("warn", "Not synced", "Off by 0.4 s. Why.")),
        ({"not_set_because": "Why.", "difference_s": 600.0}, ("warn", "Not synced", "Off by 10 min. Why.")),
        ({"not_set_because": "Why.", "difference_s": 36000.0}, ("warn", "Not synced", "Off by 10 h. Why.")),
        ({"not_set_because": "Why.", "difference_s": 864000.0}, ("warn", "Not synced", "Off by 10 days. Why.")),
    ],
)
def test_clock_chip(clock: dict[str, Any], expected: tuple[str, str, str]) -> None:
    assert clock_chip(clock) == expected


def _row(clock: dict[str, Any] | None) -> str:
    body = render_boxes({"clock": clock} if clock is not None else {})
    start = body.index('<dt class="metric-label">Clock</dt>')
    return body[start : body.index("</dd>", start)]


def test_the_row_shows_the_chip() -> None:
    assert '<span class="stat-chip">Not synced</span>' in _row(None)
    assert '<span class="stat-chip ok">NTP</span>' in _row({"source": "ntp"})
    refused = _row({"not_set_because": "No permission to set the clock.", "difference_s": 42.0})
    assert '<span class="stat-chip warn">Not synced</span>' in refused
    assert "Off by 42 s. No permission to set the clock." in refused


def test_a_station_name_is_escaped() -> None:
    assert "<b>" not in _row({"source": "ntp", "peer": {"name": "<b>x", "ip": "192.0.2.11"}})


# -- the bundle -----------------------------------------------------------------


def _collect(stats: Any) -> str:
    return "\n".join(diag.collect_clock(diag.DiagnosticsProviders(runtime_stats=lambda: stats)))


def test_the_bundle_names_source_correction_and_disagreement() -> None:
    text = _collect(
        {
            "clock": {
                "source": "ntp",
                "peer": _PEER,
                "age_s": 41.6,
                "difference_s": -0.3,
                "unset_source": None,
                "not_set_because": "",
                "last_correction": {"seconds": 812.0, "source": "browser", "peer": None, "age_s": 90.0},
                "disagreeing": [
                    {"name": "Stage Right", "ip": "192.0.2.12", "source": "ntp", "difference_s": 7.0},
                    {"name": "", "ip": "", "source": "ntp", "difference_s": -4.0},
                ],
            }
        }
    )
    assert "Source:             Stage Left" in text
    assert "Last confirmed:     42 s ago" in text
    assert "Source minus clock: -0.30 s\n" in text
    assert "+812.00 s 90 s ago, by Browser" in text
    assert "Equal sources that disagree: 2\n    Stage Right: +7.00 s\n    NTP of this station: -4.00 s" in text


def test_the_bundle_says_why_the_clock_was_not_set() -> None:
    text = _collect({"clock": {"unset_source": "browser", "difference_s": 100.0, "not_set_because": "Why."}})
    assert "Source:             Not synced" in text
    assert "+100.00 s (source: Browser)" in text
    assert "Clock not set:      Why." in text
    assert "none since the application started" in text


def test_the_bundle_without_a_source_shows_no_difference() -> None:
    assert "Source minus clock" not in _collect({"clock": {"source": None}})


def test_the_bundle_says_when_there_is_nothing_to_read() -> None:
    def _boom() -> dict[str, Any]:
        raise RuntimeError("stats exploded")

    assert "not wired" in diag.collect_clock(diag.DiagnosticsProviders())[0]
    assert "not running" in _collect({})
    assert "stats exploded" in diag.collect_clock(diag.DiagnosticsProviders(runtime_stats=_boom))[0]
    assert "A7. Clock" in diag.format_bundle(diag.collect_bundle(providers=diag.DiagnosticsProviders()))
