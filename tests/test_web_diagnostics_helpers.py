# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Unit tests for the small diagnostics helper functions in
``openfollow.web.routes``. The integration tests
(``tests/test_web_diagnostics_routes.py``) exercise the routes
end-to-end; this file covers the pure helpers – uptime / age
formatters, the alive-chip mapping, and the peer-probe wrappers
– directly so each branch is named in a failure rather than
hidden behind an HTTP probe."""

from __future__ import annotations

import time

import pytest

from openfollow.web import routes as routes_module

pytestmark = pytest.mark.unit

# ---------------------------------------------------------------------------
# _monotonic_age
# ---------------------------------------------------------------------------


def test_monotonic_age_renders_never_for_unused_sentinel() -> None:
    """The beacon-health properties seed ``last_send_ts`` to 0.0
    until the first event lands; the renderer maps that to
    ``"never"`` so the bundle reader doesn't see a confusing
    "infinitely long ago" age."""
    assert routes_module._monotonic_age(0.0) == "never"
    # Negative is unreachable in practice, but treated the same.
    assert routes_module._monotonic_age(-1.0) == "never"


def test_monotonic_age_renders_seconds_for_recent_event() -> None:
    """A real (recent) monotonic timestamp formats as ``N.Ns``.
    Asserts the suffix shape rather than the numeric value because
    ``time.monotonic`` advances during test execution."""
    out = routes_module._monotonic_age(time.monotonic() - 0.05)
    assert out.endswith("s")
    assert out != "never"


# ---------------------------------------------------------------------------
# _format_uptime
# ---------------------------------------------------------------------------


def test_format_uptime_under_a_minute() -> None:
    """Sub-minute uptime renders as integer seconds – covers boot
    + the first minute of operation."""
    assert routes_module._format_uptime(0.0) == "0s"
    assert routes_module._format_uptime(45.7) == "46s"
    assert routes_module._format_uptime(59.4) == "59s"


def test_format_uptime_minutes_only() -> None:
    """Sub-hour uptime: ``Mm`` form, no padding to ``0h``."""
    assert routes_module._format_uptime(60) == "1m"
    assert routes_module._format_uptime(125) == "2m"
    assert routes_module._format_uptime(3599) == "59m"


def test_format_uptime_hours_and_minutes() -> None:
    """Hours-plus uptime: ``Hh Mm`` form. Picked so a multi-day
    rig still reads naturally on the diagnostics card."""
    assert routes_module._format_uptime(3600) == "1h 0m"
    assert routes_module._format_uptime(3660) == "1h 1m"
    assert routes_module._format_uptime(86_460) == "24h 1m"  # 1 day + 1m
