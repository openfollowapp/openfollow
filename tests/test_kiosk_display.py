# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The kiosk session's display fallback, and every surface that says it."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from openfollow import kiosk_display
from openfollow.kiosk_display import KIOSK_DISPLAY_ENV, KioskFallback, detect
from openfollow.runtime.latency_probe import FailureReason
from openfollow.services import AppRuntimeServices
from openfollow.web import diagnostics_display as dd
from openfollow.web.latency_view import latency_unavailable
from openfollow.web.live_alerts import diagnostics_alerts
from tests.test_web_live_alerts import render_boxes

# Bound before ``conftest`` swaps ``current`` for every test.
_REAL_CURRENT = kiosk_display.current

pytestmark = pytest.mark.unit


def _fallback(reason: str) -> KioskFallback:
    fallback = detect({KIOSK_DISPLAY_ENV: reason})
    assert fallback is not None
    return fallback


def _use(monkeypatch: pytest.MonkeyPatch, reason: str) -> KioskFallback:
    fallback = _fallback(reason)
    monkeypatch.setattr(kiosk_display, "current", lambda: fallback)
    return fallback


@pytest.mark.parametrize(
    ("reason", "level", "screen"),
    [("software", "caution", True), ("no-device", "error", False), ("unusable", "error", False)],
)
def test_each_fallback_has_its_level(reason: str, level: str, screen: bool) -> None:
    fallback = _fallback(reason)
    assert (fallback.level, fallback.screen) == (level, screen)


@pytest.mark.parametrize("environ", [{}, {KIOSK_DISPLAY_ENV: ""}, {KIOSK_DISPLAY_ENV: "None"}])
def test_a_normal_session_has_none(environ: dict[str, str]) -> None:
    assert detect(environ) is None


def test_the_running_session_is_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _REAL_CURRENT.cache_clear()
    monkeypatch.setenv(KIOSK_DISPLAY_ENV, "software")
    try:
        assert _REAL_CURRENT() is _fallback("software")
        monkeypatch.delenv(KIOSK_DISPLAY_ENV)
        assert _REAL_CURRENT() is _fallback("software")
    finally:
        _REAL_CURRENT.cache_clear()


def _services() -> AppRuntimeServices:
    from openfollow.configuration import AppConfig

    canvas = SimpleNamespace(get_canvas_size=lambda: (1280, 720))
    return AppRuntimeServices(SimpleNamespace(_config=AppConfig(), _canvas=canvas))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("reason", "resolution"), [("software", {"width": 1280, "height": 720}), ("no-device", None), ("unusable", None)]
)
def test_a_screen_nobody_sees_has_no_resolution(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    reason: str,
    resolution: dict[str, int] | None,
) -> None:
    fallback = _use(monkeypatch, reason)
    with caplog.at_level(logging.WARNING):
        services = _services()
    assert f"{fallback.title}. {fallback.step}" in caplog.messages
    assert services._canvas_resolution(30.0) == resolution


def test_the_stats_carry_the_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _services()._default_runtime_stats_snapshot()["system"]["kiosk_display"] is None
    fallback = _use(monkeypatch, "no-device")
    assert _services()._default_runtime_stats_snapshot()["system"]["kiosk_display"] == {
        "reason": "no-device",
        "level": "error",
        "title": fallback.title,
        "step": fallback.step,
        "screen": False,
    }


@pytest.mark.parametrize(("reason", "refusal"), [("software", None), ("no-device", FailureReason.NO_DISPLAY)])
def test_latency_needs_a_screen_somebody_sees(
    monkeypatch: pytest.MonkeyPatch, reason: str, refusal: FailureReason | None
) -> None:
    _use(monkeypatch, reason)
    stats = {
        "system": {"kiosk_display": kiosk_display.stats_entry()},
        "hud": {},
        "video": {"source_type": "rtsp", "connected": True, "phase": "decoding"},
    }
    assert latency_unavailable(stats) is refusal


def test_a_latency_run_is_refused_without_a_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, "no-device")
    services = _services()
    services._app._config.video_source_type = "rtsp"
    services._app._video_receiver = None
    services._hud_render = object()  # type: ignore[assignment]
    refused: list[FailureReason] = []
    services._latency_probe = SimpleNamespace(active=False, refuse=refused.append)  # type: ignore[assignment]
    services.start_latency_run()
    assert refused == [FailureReason.NO_DISPLAY]


@pytest.mark.parametrize(("reason", "css"), [("software", "warning"), ("no-device", "error")])
def test_the_station_box_shows_and_speaks_it_first(monkeypatch: pytest.MonkeyPatch, reason: str, css: str) -> None:
    fallback = _use(monkeypatch, reason)
    stats = {"system": {"kiosk_display": kiosk_display.stats_entry()}}
    assert diagnostics_alerts(stats).spoken() == [f"{fallback.title}. {fallback.step}"]
    assert f'<div class="notice {css}">\n            <div>{fallback.title}</div>' in render_boxes(stats)


@pytest.mark.parametrize("system", [{}, {"kiosk_display": None}], ids=["absent", "null"])
def test_a_normal_display_adds_no_station_box(system: dict[str, None]) -> None:
    assert diagnostics_alerts({"system": system}).kiosk is None


def test_the_bundle_names_the_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(dd.diagnostics, "_run", lambda *a, **k: (0, ""))

    def rows(environ: dict[str, str]) -> list[str]:
        return dd.collect_displays(unit=None, budget_s=5.0, drm_root=tmp_path, environ=environ, platform_name="linux")

    row = f"  {'Kiosk session':<29}fell back (no-device): {_fallback('no-device').title}"
    assert row in rows({KIOSK_DISPLAY_ENV: "no-device"})
    assert not any("Kiosk session" in line for line in rows({}))
