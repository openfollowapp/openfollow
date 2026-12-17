# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for ``openfollow.web.diagnostics``.

Each section's collector is exercised independently against fakes.
Bundle-assembly test wires everything end-to-end.
"""

from __future__ import annotations

import errno
import importlib.metadata
import json
import logging
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import openfollow
from openfollow import net_utils, platform_support
from openfollow.logging_setup import RingBufferLogHandler
from openfollow.platform_support import PlatformSupport
from openfollow.runtime.removable_media import Media
from openfollow.video.source_limits import OverLimit, SourceReading, limits_snapshot
from openfollow.web import diagnostics as diag
from tests import _netstat_routes

pytestmark = pytest.mark.unit

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fmt_record(text: str) -> logging.LogRecord:
    return logging.LogRecord(
        name="t",
        level=logging.INFO,
        pathname="x",
        lineno=1,
        msg=text,
        args=None,
        exc_info=None,
    )


def _seed_ring(*lines: str) -> RingBufferLogHandler:
    ring = RingBufferLogHandler(capacity=64)
    ring.setFormatter(logging.Formatter("%(message)s"))
    for line in lines:
        ring.emit(_fmt_record(line))
    return ring


# ---------------------------------------------------------------------------
# Subprocess helper
# ---------------------------------------------------------------------------


def test_run_missing_binary_returns_unavailable_sentinel(monkeypatch) -> None:
    monkeypatch.setattr(diag.shutil, "which", lambda _name: None)
    rc, out = diag._run(["fakecmd"])
    assert rc == -1
    assert out.startswith("[unavailable: fakecmd not found]")


def test_run_timeout_returns_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(diag.shutil, "which", lambda _name: "/bin/fake")

    def boom(*_a, **_kw):
        raise subprocess.TimeoutExpired(cmd="fake", timeout=1)

    monkeypatch.setattr(diag.subprocess, "run", boom)
    rc, out = diag._run(["fake"])
    assert rc == -1
    assert "timed out" in out


def test_run_oserror_returns_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(diag.shutil, "which", lambda _n: "/bin/fake")

    def boom(*_a, **_kw):
        raise OSError("ENOENT", "boom")

    monkeypatch.setattr(diag.subprocess, "run", boom)
    rc, out = diag._run(["fake"])
    assert rc == -1
    assert "[unavailable: fake:" in out


def test_run_stdout_on_error_keeps_stdout_despite_nonzero_exit(monkeypatch) -> None:
    # ``du`` totals a tree but exits 1 when one sub-dir is unreadable (apt's
    # root-only, empty ``archives/partial``). With ``stdout_on_error`` the
    # valid stdout total must survive rather than be replaced by the stderr
    # warning.
    monkeypatch.setattr(diag.shutil, "which", lambda _n: "/usr/bin/du")
    monkeypatch.setattr(
        diag.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=1,
            stdout="208\t/var/cache/apt/archives\n",
            stderr="du: cannot read directory '.../partial': Permission denied\n",
        ),
    )
    rc, out = diag._run(["du", "-s", "/x"], stdout_on_error=True)
    assert rc == 1
    assert out == "208\t/var/cache/apt/archives"


def test_run_stdout_on_error_falls_back_to_stderr_when_no_stdout(monkeypatch) -> None:
    # A non-zero exit with no stdout still yields the stderr message even when
    # ``stdout_on_error`` is set.
    monkeypatch.setattr(diag.shutil, "which", lambda _n: "/usr/bin/du")
    monkeypatch.setattr(
        diag.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=1, stdout="", stderr="boom\n"),
    )
    rc, out = diag._run(["du"], stdout_on_error=True)
    assert rc == 1
    assert out == "boom"


# ---------------------------------------------------------------------------
# Section A – service / port
# ---------------------------------------------------------------------------


def test_collect_service_no_providers() -> None:
    rows = diag.collect_service(diag.DiagnosticsProviders())
    assert any("not applicable" in r for r in rows)


def test_collect_service_with_providers() -> None:
    p = diag.DiagnosticsProviders(
        web_port_configured=lambda: 80,
        web_port_display=lambda: 8080,
        process_uptime_s=lambda: "1h 12m",
        process_pid=lambda: 4242,
        restart_count=lambda: 0,
    )
    rows = diag.collect_service(p)
    joined = "\n".join(rows)
    assert "Configured web_port:        80" in joined
    assert "Actual display_port:        8080" in joined
    assert "1h 12m" in joined
    assert "4242" in joined


def test_safely_renders_unavailable_on_exception() -> None:
    def boom() -> int:
        raise RuntimeError("nope")

    out = diag._safely(boom, "x")
    assert out.startswith("[unavailable: x:")


def test_safely_value_returns_default_and_sentinel_on_exception() -> None:
    """Companion to ``_safely`` for providers that return structured
    data – callers iterate the returned value, so we hand back the
    default plus the rendered sentinel string."""

    def boom() -> dict[str, int]:
        raise RuntimeError("nope")

    value, err = diag._safely_value(boom, "x", {"k": 0})
    assert value == {"k": 0}
    assert err is not None
    assert err.startswith("[unavailable: x:")
    # Success path leaves the sentinel as ``None``.
    value2, err2 = diag._safely_value(lambda: {"a": 1}, "x", {})
    assert value2 == {"a": 1}
    assert err2 is None


# ---------------------------------------------------------------------------
# Section A6 – network bind map
# ---------------------------------------------------------------------------

_PANEL_ROWS = [
    {"label": "Station default", "value": "eth0", "address": "192.0.2.10", "editable": True, "blank": "auto"},
    {
        "label": "PSN in / out",
        "value": "",
        "address": "192.0.2.10",
        "editable": False,
        "note": "Follows station default interface",
    },
    {"label": "OTP output", "value": "", "address": "192.0.2.10", "editable": True, "blank": "station"},
    {"label": "RTTrPM output", "value": "eth1", "address": "eth1 is down", "editable": True, "blank": "station"},
    {"label": "Video input (SRT)", "value": "", "address": "192.0.2.10", "editable": True, "blank": "station"},
    {"label": "Web UI", "value": "", "address": "0.0.0.0", "editable": True, "blank": "all"},
    {"label": "Odd row", "value": "", "address": "", "editable": True, "blank": "unknown"},
]

_PLANES = [
    {"label": "PSN", "iface": "eth0", "address": "192.0.2.10", "bound": "192.0.2.10", "state": "ok", "detail": ""},
    {
        "label": "OTP output",
        "iface": "",
        "address": "",
        "bound": None,
        "state": "not followed",
        "detail": "",
        "resolved": False,
    },
    {
        "label": "RTTrPM output",
        "iface": "enx9c69d3af4e98",
        "address": "",
        "bound": None,
        "state": "stopped",
        "detail": "enx9c69d3af4e98 has no address",
    },
    {"label": "OSC output", "iface": "", "address": "192.0.2.10", "bound": "192.0.2.10", "state": "ok", "detail": ""},
]


def _bind_map(**providers: Any) -> list[str]:
    return diag.collect_network_bind_map(diag.DiagnosticsProviders(**providers))


def test_bind_map_lists_the_panel_rows_as_configured() -> None:
    rows = _bind_map(interface_assignment_rows=lambda: _PANEL_ROWS, network_planes=lambda: _PLANES)
    assert rows[0] == "  Configured (as the Network Interface Assignment panel shows it):"
    assert rows[1].split() == ["Function", "Pin", "Address"]
    configured = {row.split("  ")[2].strip(): row for row in rows[2:9]}
    assert "eth0" in configured["Station default"] and "192.0.2.10" in configured["Station default"]
    # One wording for every row following Station default, read-only or blank.
    assert diag.FOLLOWS_STATION_DEFAULT in configured["PSN in / out"]
    assert diag.FOLLOWS_STATION_DEFAULT in configured["OTP output"]
    assert "eth1 is down" in configured["RTTrPM output"]
    assert diag.FOLLOWS_STATION_DEFAULT in configured["Video input (SRT)"]
    assert "All interfaces" in configured["Web UI"]
    # An unknown blank kind still renders, and an empty address reads as "-".
    assert configured["Odd row"].split()[-2:] == ["(blank)", "-"]


@pytest.mark.parametrize(
    ("provider", "line"),
    [
        (lambda: "simple", "  Network mode: Simple"),
        (lambda: "advanced", "  Network mode: Advanced"),
        (lambda: 1 / 0, "  Network mode: [unavailable: network_mode:"),
    ],
    ids=["simple", "advanced", "raising"],
)
def test_bind_map_names_the_network_mode_first(provider: Any, line: str) -> None:
    rows = _bind_map(network_mode=provider, interface_assignment_rows=lambda: _PANEL_ROWS)
    assert rows[0].startswith(line)
    assert rows[1] == "  Configured (as the Network Interface Assignment panel shows it):"


def test_bind_map_lists_every_plane_as_it_runs() -> None:
    rows = _bind_map(interface_assignment_rows=lambda: _PANEL_ROWS, network_planes=lambda: _PLANES)
    start = rows.index("  Runtime (what each network plane holds now):")
    assert rows[start + 1].split() == ["Plane", "Interface", "Resolves", "to", "Bound", "now", "State"]
    psn, otp, rttrpm = rows[start + 2 : start + 5]
    assert psn.split() == ["PSN", "eth0", "192.0.2.10", "192.0.2.10", "ok"]
    # Not followed: never resolved, so no interface or address to show.
    assert otp.split()[2:] == ["-", "-", "-", "not", "followed"]
    # Followed but unpinned: the routing table's choice reads "auto".
    assert rows[start + 5].split() == ["OSC", "output", "auto", "192.0.2.10", "192.0.2.10", "ok"]
    assert rttrpm.endswith("stopped: enx9c69d3af4e98 has no address")


def test_a_plane_failing_before_it_was_ever_resolved_shows_no_interface() -> None:
    """Its blank interface is not auto-detect: nothing was resolved at all."""
    planes = [
        {
            "label": "OTP output",
            "iface": "",
            "address": "",
            "bound": None,
            "state": "failing",
            "detail": "config unreadable",
            "resolved": False,
        }
    ]
    rows = _bind_map(network_planes=lambda: planes)
    start = rows.index("  Runtime (what each network plane holds now):")
    assert rows[start + 2].split()[2:5] == ["-", "-", "-"]


def test_bind_map_tells_a_stopped_plane_from_one_bound_to_no_address() -> None:
    planes = [
        {"label": "OTP output", "iface": "", "address": "", "bound": "", "state": "ok", "detail": ""},
        {"label": "RTTrPM output", "iface": "eth1", "address": "", "bound": None, "state": "down", "detail": ""},
    ]
    rows = _bind_map(network_planes=lambda: planes)
    start = rows.index("  Runtime (what each network plane holds now):")
    assert rows[start + 2].split()[-2] == "(unbound)"
    assert rows[start + 3].split()[-2] == "-"


def test_bind_map_redacts_a_failure_quoting_a_stream_url() -> None:
    planes = [
        {
            "label": "Video input",
            "iface": "eth1",
            "address": "198.51.100.10",
            "bound": None,
            "state": "failing",
            "detail": "could not open rtsp://admin:hunter2@198.51.100.20/stream",
        }
    ]
    rows = _bind_map(network_planes=lambda: planes)
    assert not any("hunter2" in row for row in rows)


@pytest.mark.parametrize(
    ("listener", "address", "state"),
    [
        (lambda: ("192.0.2.10:80", "listening"), "192.0.2.10:80", "listening"),
        (lambda: ("0.0.0.0:2010", "listening on the fallback port, not 80"), "0.0.0.0:2010", "fallback port, not 80"),
        (lambda: ("0.0.0.0:80", "not listening"), "0.0.0.0:80", "not listening"),
        (lambda: 1 / 0, "-", "[unavailable: web_listener:"),
    ],
    ids=["pinned", "fallback", "down", "raising"],
)
def test_bind_map_shows_whether_and_where_the_web_ui_listens(listener: Any, address: str, state: str) -> None:
    """It moves only on a restart, so a pin saved since reads as a difference from Configured."""
    rows = _bind_map(network_planes=lambda: [], web_listener=listener)
    web = next(row for row in rows if row.strip().startswith("Web UI"))
    assert web.split()[4] == address
    assert state in web


def test_bind_map_keeps_the_web_ui_row_when_the_planes_cannot_be_read() -> None:
    rows = _bind_map(network_planes=lambda: 1 / 0, web_listener=lambda: ("0.0.0.0:80", "listening"))
    assert any(row.strip().startswith("Web UI") for row in rows)
    assert "[unavailable: network_planes:" in rows[-1]


def test_bind_map_columns_follow_a_long_interface_name() -> None:
    """USB adapters are named after their MAC; a fixed width ran them into the next column."""
    rows = _bind_map(network_planes=lambda: _PLANES)
    start = rows.index("  Runtime (what each network plane holds now):")
    table = rows[start + 1 : start + 5]
    column = table[0].index("Resolves to")
    assert all(row[column - 2 : column] == "  " for row in table)
    assert "enx9c69d3af4e98  " in table[3]


@pytest.mark.parametrize(
    ("providers", "expected"),
    [
        ({}, "[not applicable: Interface Assignment rows not wired]"),
        ({"interface_assignment_rows": lambda: 1 / 0}, "[unavailable: interface_assignment_rows:"),
    ],
    ids=["missing", "raising"],
)
def test_bind_map_survives_a_missing_or_failing_panel_provider(providers: dict[str, Any], expected: str) -> None:
    rows = _bind_map(**providers)
    assert expected in rows[1]
    assert "Runtime (what each network plane holds now):" in rows[2]


@pytest.mark.parametrize(
    ("providers", "expected"),
    [
        ({}, "[not applicable: network observer not wired]"),
        ({"network_planes": lambda: 1 / 0}, "[unavailable: network_planes:"),
        ({"network_planes": lambda: []}, "[no planes polled yet]"),
    ],
    ids=["missing", "raising", "empty"],
)
def test_bind_map_survives_a_missing_failing_or_empty_observer(providers: dict[str, Any], expected: str) -> None:
    assert expected in _bind_map(**providers)[-1]


def test_the_bind_map_follows_video_reachability_in_the_bundle() -> None:
    labels = [label for label, _attr in diag._BUNDLE_SECTIONS]
    assert labels.index("A6. Network bind map") == labels.index("A5. Video source reachability") + 1


# ---------------------------------------------------------------------------
# Section A2 – OSC multicast group status
# ---------------------------------------------------------------------------


def test_collect_osc_multicast_no_provider() -> None:
    rows = diag.collect_osc_multicast(diag.DiagnosticsProviders())
    assert any("not applicable: OSC service not wired" in r for r in rows)


def test_collect_osc_multicast_provider_raises() -> None:
    def boom() -> dict[str, object]:
        raise RuntimeError("nope")

    rows = diag.collect_osc_multicast(diag.DiagnosticsProviders(osc_multicast_status=boom))
    assert any("[unavailable: osc_multicast_status:" in r for r in rows)


def test_collect_osc_multicast_joined_group_with_allowlist() -> None:
    p = diag.DiagnosticsProviders(
        osc_multicast_status=lambda: {
            "port": 8765,
            "multicast_group": "239.20.20.20",
            "multicast_joined": True,
            "allowed_sender_ips": ["198.51.100.5", "192.168.1.6"],
        }
    )
    joined = "\n".join(diag.collect_osc_multicast(p))
    assert "Listener port:              8765" in joined
    assert "239.20.20.20 (joined)" in joined
    assert "198.51.100.5, 192.168.1.6" in joined


def test_collect_osc_multicast_join_failed_open_allowlist() -> None:
    p = diag.DiagnosticsProviders(
        osc_multicast_status=lambda: {
            "port": 8765,
            "multicast_group": "239.1.2.3",
            "multicast_joined": False,
            "allowed_sender_ips": [],
        }
    )
    joined = "\n".join(diag.collect_osc_multicast(p))
    assert "239.1.2.3 (NOT SUBSCRIBED)" in joined
    assert "[open – any LAN device]" in joined


def test_collect_osc_multicast_names_the_membership_interface() -> None:
    """The one field that explains "OSC arrives on one adapter and not the
    other". It is not derivable from the requested config, because a blank pin
    follows the station interface."""
    p = diag.DiagnosticsProviders(
        osc_multicast_status=lambda: {
            "port": 8765,
            "multicast_group": "239.1.2.3",
            "multicast_iface": "10.0.0.9",
            "multicast_joined": True,
            "allowed_sender_ips": [],
        }
    )
    assert "Multicast interface:        10.0.0.9" in "\n".join(diag.collect_osc_multicast(p))


def test_collect_osc_multicast_distinguishes_unpinned_from_down() -> None:
    """A membership on the routing table's pick and no membership at all are
    different faults, and both show as "no address" if they share a line."""

    def _status(iface: str | None) -> dict[str, object]:
        return {
            "port": 8765,
            "multicast_group": "239.1.2.3",
            "multicast_iface": iface,
            "multicast_joined": iface is not None,
            "allowed_sender_ips": [],
        }

    unpinned = "\n".join(
        diag.collect_osc_multicast(diag.DiagnosticsProviders(osc_multicast_status=lambda: _status("")))
    )
    down = "\n".join(diag.collect_osc_multicast(diag.DiagnosticsProviders(osc_multicast_status=lambda: _status(None))))
    assert "[routing table's choice]" in unpinned
    assert "[pinned interface has no address]" in down


def test_collect_osc_multicast_no_group_unbound_port() -> None:
    rows = diag.collect_osc_multicast(diag.DiagnosticsProviders(osc_multicast_status=lambda: {}))
    joined = "\n".join(rows)
    assert "[not bound]" in joined
    assert "[none – unicast/broadcast only]" in joined


# ---------------------------------------------------------------------------
# Section B – discovery
# ---------------------------------------------------------------------------


def test_collect_discovery_renders_provider_dicts() -> None:
    p = diag.DiagnosticsProviders(
        beacon_sender_health=lambda: {"alive": True, "consecutive_errors": 0, "last_send_age_s": 1.4},
        beacon_receiver_health=lambda: {"alive": True, "packets_received": 12, "last_recv_age_s": 0.4},
        known_peers=lambda: [
            {"name": "pi-stage", "ip": "192.168.80.20", "web_port": 80, "last_seen_age_s": 0.4},
        ],
        iface_ip=lambda: "192.168.80.110",
    )
    rows = diag.collect_discovery(p)
    joined = "\n".join(rows)
    assert "alive" in joined
    assert "pi-stage" in joined
    assert "Multicast iface_ip" in joined
    # The host's own NIC enumeration runs unconditionally.
    assert "Local IPv4 addresses" in joined


def test_collect_discovery_renders_unavailable_when_providers_raise() -> None:
    """Failing providers are wrapped and rendered as unavailable rows."""

    def boom() -> Any:
        raise RuntimeError("boom")

    p = diag.DiagnosticsProviders(
        beacon_sender_health=boom,
        beacon_receiver_health=boom,
        known_peers=boom,
    )
    rows = diag.collect_discovery(p)
    joined = "\n".join(rows)
    assert "[unavailable: beacon_sender_health:" in joined
    assert "[unavailable: beacon_receiver_health:" in joined
    assert "[unavailable: known_peers:" in joined
    assert "Local IPv4 addresses" in joined  # rest of bundle still renders


def test_collect_discovery_no_providers_still_lists_local_ips() -> None:
    rows = diag.collect_discovery(diag.DiagnosticsProviders())
    joined = "\n".join(rows)
    assert "[not applicable: discovery not wired]" in joined
    assert "Local IPv4 addresses" in joined


# ---------------------------------------------------------------------------
# Section C – config + redaction
# ---------------------------------------------------------------------------


def test_redact_config_secrets_replaces_set_value() -> None:
    out = diag.redact_config_secrets('web_pin = "secret"\nsystem = "rig"')
    assert 'web_pin = "***"' in out
    assert "secret" not in out
    assert 'system = "rig"' in out  # other lines untouched


def test_redact_config_secrets_marks_empty_explicitly() -> None:
    assert 'web_pin = "(empty)"' in diag.redact_config_secrets('web_pin = ""')
    assert 'web_pin = "(empty)"' in diag.redact_config_secrets("web_pin = ''")


def test_redact_config_secrets_does_not_match_sibling_keys() -> None:
    """Matching anchors to the whole key so a similar one is left alone."""
    text = 'web_pin = "real-secret"\nweb_pin_hint = "do not redact me"\nweb_pinger = "also untouched"'
    out = diag.redact_config_secrets(text)
    assert 'web_pin = "***"' in out
    assert 'web_pin_hint = "do not redact me"' in out
    assert 'web_pinger = "also untouched"' in out


def test_redact_config_secrets_handles_indented_line() -> None:
    text = '  web_pin = "leaked"'
    out = diag.redact_config_secrets(text)
    assert out == '  web_pin = "***"'


@pytest.mark.parametrize(
    "key, secret",
    [
        ("rtsp_password", "hunter2"),
        ("rtsp_user", "operator"),
        ("srt_passphrase", "0123456789abcdef"),
    ],
)
def test_redact_config_secrets_hides_stream_credentials(key: str, secret: str) -> None:
    """Whether a login is set is the diagnostic; the value never is.

    It separates "the operator never entered a login" from "the login is
    wrong", which is the whole of the useful content.
    """
    out = diag.redact_config_secrets(f'{key} = "{secret}"')
    assert out == f'{key} = "***"'
    assert secret not in out
    assert diag.redact_config_secrets(f'{key} = ""') == f'{key} = "(empty)"'


def test_redact_config_secrets_strips_credentials_fused_into_a_url() -> None:
    """An operator told to put the password in the URL must not then have it
    printed back in a bundle we ask them to attach to a public issue."""
    out = diag.redact_config_secrets(
        'rtsp_url = "rtsp://operator:hunter2@192.168.0.182:554/video/stream1"\n'
        'srt_host = "srt://10.0.0.5:5000?passphrase=topsecret&latency=125"'
    )
    assert "hunter2" not in out
    assert "topsecret" not in out
    # Everything that is not the credential survives, or the dump stops being
    # useful for diagnosing the connection it describes.
    assert "192.168.0.182:554/video/stream1" in out
    assert "latency=125" in out


def test_redact_config_secrets_leaves_a_credential_free_url_intact() -> None:
    text = 'rtsp_url = "rtsp://192.168.0.182:554/stream1"'
    assert diag.redact_config_secrets(text) == text


@pytest.mark.parametrize(
    "line, key",
    [
        ("rtsp_url = rtsp://admin:hunter2@cam:554/s", "rtsp_url"),  # unquoted
        ("srt_host = [", "srt_host"),  # start of a multi-line array
        ('rtsp_url = "unterminated', "rtsp_url"),
    ],
)
def test_redact_config_secrets_fails_closed_on_an_unparsed_uri_value(line: str, key: str) -> None:
    """A URI value in a shape we cannot parse collapses to ``"***"``.

    The dump is what operators attach to public issue reports, so passing an
    unrecognised form through would print whatever it holds - the one outcome
    this redaction exists to prevent. ``"***"`` also keeps the block valid
    TOML, which a raw pass-through of a broken value would not.
    """
    assert diag.redact_config_secrets(line) == f'{key} = "***"'
    assert "hunter2" not in diag.redact_config_secrets(line)


def test_collect_config_streams_provider_text() -> None:
    p = diag.DiagnosticsProviders(
        config_redacted_toml=lambda: 'web_pin = "***"\nsystem = "rig"',
        config_diff_from_defaults=lambda: ["web_port: 80 (default 8080)"],
    )
    rows = diag.collect_config(p)
    joined = "\n".join(rows)
    assert "begin effective config" in joined
    assert 'web_pin = "***"' in joined
    assert "Diff vs defaults:" in joined
    assert "web_port: 80" in joined


def test_collect_config_says_how_the_config_file_and_its_backup_read() -> None:
    p = diag.DiagnosticsProviders(
        config_redacted_toml=lambda: 'system = "rig"',
        config_file_health=lambda: "is empty; backup reads whole",
    )
    rows = diag.collect_config(p)
    assert "  Config file health:  is empty; backup reads whole" in rows


def test_collect_config_reports_a_health_read_that_failed() -> None:
    def boom() -> str:
        raise RuntimeError("nope")

    p = diag.DiagnosticsProviders(config_redacted_toml=lambda: 'system = "rig"', config_file_health=boom)
    joined = "\n".join(diag.collect_config(p))
    assert "Config file health:  [unavailable: config_file_health:" in joined


def test_the_bundle_reads_the_health_of_the_station_s_own_config_file(tmp_path) -> None:
    from openfollow.configuration import AppConfig, save_config
    from openfollow.web.routes import _build_diagnostics_providers

    path = tmp_path / "config.toml"
    save_config(AppConfig(web_pin="4321"), str(path))
    path.write_bytes(b"grid = 5\n")
    providers = _build_diagnostics_providers(_io_server(config_path=str(path)), AppConfig())
    assert providers.config_file_health is not None
    assert providers.config_file_health() == "could not be read; no readable backup"


def test_collect_config_renders_unavailable_when_diff_provider_raises() -> None:

    def boom() -> Any:
        raise RuntimeError("nope")

    p = diag.DiagnosticsProviders(
        config_redacted_toml=lambda: 'system = "rig"',
        config_diff_from_defaults=boom,
    )
    rows = diag.collect_config(p)
    joined = "\n".join(rows)
    assert "[unavailable: config_diff_from_defaults:" in joined
    # Effective-config block is unaffected.
    assert "begin effective config" in joined


# ---------------------------------------------------------------------------
# Section D – log tail + signature redaction
# ---------------------------------------------------------------------------


def test_redact_signatures_strips_hex_payload() -> None:
    line = "INFO peer_auth: outgoing X-Auth-Signature: 0123456789abcdef other text"
    out = diag.redact_signatures(line)
    assert "0123456789abcdef" not in out
    assert "X-Auth-Signature: ***" in out
    assert "other text" in out


def test_redact_signatures_is_case_insensitive_and_multiline() -> None:
    text = "row1 X-AUTH-SIGNATURE: ff\nrow2 untouched\nrow3 x-auth-signature: 11"
    out = diag.redact_signatures(text)
    assert "ff" not in out
    assert " 11" not in out
    assert "untouched" in out


# A real ``rtspsrc`` failure: GStreamer's debug string carries the full
# ``location``, userinfo and all. An auth failure is both the condition that
# puts it in the log and the condition that makes an operator send us a bundle.
_GST_AUTH_ERROR = (
    "2026-09-12 10:04:11 [ERROR] openfollow.runtime.receiver_bus: GStreamer error: "
    "Unauthorized (gstrtspsrc.c(7469): gst_rtspsrc_send (): "
    "/GstPipeline:rtsp-sink/GstRTSPSrc:rtspsrc: Could not open resource for reading "
    "rtsp://operator:hunter2@192.168.0.182:554/video/stream1)"
)


def test_redact_log_line_strips_a_credential_from_a_gstreamer_error() -> None:
    out = diag.redact_log_line(_GST_AUTH_ERROR)
    assert "hunter2" not in out
    assert "operator:" not in out
    # The line has to stay diagnosable: host, path and reason all survive.
    assert "rtsp://192.168.0.182:554/video/stream1" in out
    assert "Unauthorized" in out


def test_redact_log_line_masks_an_srt_passphrase() -> None:
    out = diag.redact_log_line("INFO srt: connecting srt://10.0.0.5:5000?passphrase=topsecret&latency=125")
    assert "topsecret" not in out
    assert "latency=125" in out


def test_redact_log_line_keeps_trailing_punctuation_outside_the_uri() -> None:
    out = diag.redact_log_line("WARNING video: gave up on rtsp://u:p@cam.local:554/s.")
    assert out.endswith("rtsp://cam.local:554/s.")


def test_redact_log_line_still_strips_signatures() -> None:
    out = diag.redact_log_line("INFO X-Auth-Signature: deadbeef ok")
    assert "deadbeef" not in out
    assert "X-Auth-Signature: ***" in out


def test_redact_log_line_leaves_a_credential_free_line_alone() -> None:
    line = "INFO video: RTSP source: rtsp://192.168.0.182:554/stream1 (latency=0)"
    assert diag.redact_log_line(line) == line


def test_collect_log_tail_uses_journalctl_when_available(monkeypatch) -> None:
    def fake_run(cmd, *, timeout_s=5.0):  # noqa: ARG001
        assert cmd[:2] == ["journalctl", "-u"]
        return 0, "line one\nline two"

    monkeypatch.setattr(diag, "_run", fake_run)
    src, lines = diag.collect_log_tail(_seed_ring("ringline"), update_service_name="openfollow")
    assert src == "journalctl"
    assert lines == ["line one", "line two"]


def test_collect_log_tail_falls_back_to_ring_on_journalctl_failure(monkeypatch) -> None:
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (1, "[unavailable: journalctl not found]"))
    src, lines = diag.collect_log_tail(_seed_ring("a", "b"), update_service_name="openfollow")
    assert "in-memory ring buffer" in src
    assert lines == ["a", "b"]


def test_collect_log_tail_no_service_name_skips_journalctl_attempt() -> None:
    src, lines = diag.collect_log_tail(_seed_ring("only-ring"), update_service_name=None)
    assert "no journald service name" in src
    assert lines == ["only-ring"]


def test_collect_log_tail_handles_no_ring() -> None:
    """Unavailable log source renders consistently across diagnostics."""
    src, lines = diag.collect_log_tail(None, update_service_name=None)
    assert lines == ["[unavailable: ring buffer not initialised]"]
    assert "no log source available" in src


# -- The macOS app's log file ---------------------------------------------------

_JOURNAL_MISSING = (-1, "[unavailable: journalctl not found]")


def _log_file(tmp_path: Path, *contents: str) -> Path:
    """A log file and its rotated copies, ``contents`` oldest first: the last is the current file."""
    names = [f"openfollow.log.{i}" for i in range(len(contents) - 1, 0, -1)] + ["openfollow.log"]
    for name, text in zip(names, contents, strict=True):
        (tmp_path / name).write_text(text, encoding="utf-8")
    return tmp_path / "openfollow.log"


def test_collect_log_tail_reads_the_log_file_without_a_journal(monkeypatch, tmp_path) -> None:
    """The macOS app has no journal; its log file reaches back past a restart, the ring cannot."""
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: _JOURNAL_MISSING)
    log_file = _log_file(tmp_path, "older process\n", "this process\n")
    src, lines = diag.collect_log_tail(_seed_ring("ring"), update_service_name="openfollow", log_file=log_file)
    assert src == f"log file {log_file}"
    assert lines == ["older process", "this process"]


def test_collect_log_tail_takes_the_last_lines_of_the_log_file(tmp_path) -> None:
    _src, lines = diag.collect_log_tail(None, log_file=_log_file(tmp_path, "a\nb\n", "c\n"), last_n=2)
    assert lines == ["b", "c"]


def test_collect_log_tail_prefers_the_journal_to_a_log_file(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (0, "journal line"))
    log_file = _log_file(tmp_path, "file line\n")
    assert diag.collect_log_tail(None, update_service_name="openfollow", log_file=log_file) == (
        "journalctl",
        ["journal line"],
    )


def test_collect_log_tail_falls_back_to_the_ring_without_the_log_file(tmp_path) -> None:
    src, lines = diag.collect_log_tail(_seed_ring("ring line"), log_file=tmp_path / "openfollow.log")
    assert src.startswith("in-memory ring buffer (log file unreadable: ")
    assert lines == ["ring line"]


def test_collect_failure_extract_from_the_log_file_keeps_each_failure_whole(monkeypatch, tmp_path) -> None:
    """A traceback stays with its record, and a crash or an uncaught exception
    written straight to stderr counts as a failure: on the macOS app nothing
    else keeps them."""
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: _JOURNAL_MISSING)
    older = [
        "2026-10-26 09:00:00 [INFO] openfollow.app: started",
        "2026-10-26 09:00:01 [ERROR] openfollow.video: decode failed",
        "Traceback (most recent call last):",
        '  File "receiver.py", line 1, in run',
        "RuntimeError: boom",
        "Exception in thread WebUpdateWorker:",
        "Traceback (most recent call last):",
        "ValueError: bad",
    ]
    current = [
        "2026-10-26 09:00:02 [INFO] openfollow.app: still running",
        "(OpenFollow:42): Gtk-WARNING **: native output after an INFO record",
        "Fatal Python error: Segmentation fault",
        "",
        "Current thread 0x00000001 (most recent call first):",
        '  File "receiver.py", line 9 in _on_frame',
        "2026-10-26 09:05:00 [INFO] openfollow.logging_setup: Process 4242 logging to openfollow.log",
    ]
    log_file = _log_file(tmp_path, "\n".join(older) + "\n", "\n".join(current) + "\n")
    src, lines = diag.collect_failure_extract(
        _seed_ring("2026 [ERROR] ring"), update_service_name="openfollow", log_file=log_file
    )
    assert src == f"log file {log_file}"
    assert lines == older[1:] + current[2:6]


@pytest.mark.parametrize(("last_n", "expected"), [(3, ["e7", "e8", "e9"]), (0, [])])
def test_collect_failure_extract_from_the_log_file_keeps_the_last_lines(
    tmp_path, last_n: int, expected: list[str]
) -> None:
    log_file = _log_file(tmp_path, "".join(f"2026-10-26 09:00:{i:02d} [ERROR] x: e{i}\n" for i in range(10)))
    _src, lines = diag.collect_failure_extract(None, log_file=log_file, last_n=last_n)
    assert [line.rpartition(" ")[2] for line in lines] == expected


def test_collect_failure_extract_falls_back_to_the_ring_without_the_log_file(tmp_path) -> None:
    src, lines = diag.collect_failure_extract(_seed_ring("2026 [ERROR] ring"), log_file=tmp_path / "openfollow.log")
    assert src.startswith("in-memory ring buffer (log file unreadable: ")
    assert lines == ["2026 [ERROR] ring"]


def test_collect_recent_failures_says_a_log_file_extract_spans_the_kept_files() -> None:
    rows = diag.collect_recent_failures(
        diag.DiagnosticsProviders(),
        lambda: ("log file /x/openfollow.log", ["[INFO] ok"]),
        lambda: ("log file /x/openfollow.log", ["[ERROR] boom"]),
    )
    label = next(line for line in rows if line.strip().startswith("Failure extract"))
    assert label == "  Failure extract (WARNING+, all kept log files, source: log file /x/openfollow.log):"


def test_collect_bundle_reads_the_log_file_and_redacts_it(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(diag, "_run", lambda cmd, **_kw: (-1, f"[unavailable: {cmd[0]} not found]"))
    log_file = _log_file(tmp_path, _GST_AUTH_ERROR + "\n")
    bundle = diag.collect_bundle(log_ring=_seed_ring("ring line"), update_service_name="openfollow", log_file=log_file)
    joined = "\n".join(bundle.d_failures)
    assert f"  Log source: log file {log_file}" in bundle.d_failures
    assert f"Failure extract (WARNING+, all kept log files, source: log file {log_file}):" in joined
    assert "hunter2" not in joined
    # Once in the tail, once in the extract.
    assert joined.count("rtsp://192.168.0.182:554/video/stream1") == 2


@pytest.mark.parametrize(
    ("service", "journalctl_ok", "ring", "expected"),
    [
        ("openfollow", True, True, "journalctl"),
        ("openfollow", False, True, "in-memory ring buffer (journalctl unavailable)"),
        (None, False, True, "in-memory ring buffer (no journald service name configured)"),
        ("openfollow", False, False, "no log source available (ring not initialised)"),
    ],
    ids=["journalctl", "ring-journalctl-unavailable", "ring-no-service-name", "no-ring"],
)
def test_collect_bundle_names_its_log_source(
    monkeypatch,
    service: str | None,
    journalctl_ok: bool,
    ring: bool,
    expected: str,
) -> None:
    """The bundle's log section opens with where its lines came from, so a
    reader knows whether they span the journal or only this session."""

    def fake_run(cmd, **_kw):
        if journalctl_ok and cmd[:1] == ["journalctl"]:
            return 0, "journal line"
        return -1, f"[unavailable: {cmd[0]} not found]"

    monkeypatch.setattr(diag, "_run", fake_run)
    bundle = diag.collect_bundle(
        log_ring=_seed_ring("ring line") if ring else None,
        update_service_name=service,
    )
    assert f"  Log source: {expected}" in bundle.d_failures


def test_collect_recent_failures_renders_unavailable_when_providers_raise() -> None:

    def boom() -> Any:
        raise RuntimeError("nope")

    p = diag.DiagnosticsProviders(
        worker_thread_tracebacks=boom,
        detection_install_state=boom,
    )
    rows = diag.collect_recent_failures(p, lambda: ("test", []))
    joined = "\n".join(rows)
    assert "[unavailable: worker_thread_tracebacks:" in joined
    assert "[unavailable: detection_install_state:" in joined


def test_collect_recent_failures_renders_empty_traceback_dict() -> None:
    """Empty ``worker_thread_tracebacks`` dict (no recorded events)
    renders the documented sentinel rather than a blank section."""
    p = diag.DiagnosticsProviders(worker_thread_tracebacks=lambda: {})
    rows = diag.collect_recent_failures(p, lambda: ("test", []))
    assert any("[none recorded since process start]" in r for r in rows)


def test_collect_recent_failures_handles_log_collector_exception() -> None:
    """Buggy log_collector surfaces as sentinel row rather than aborting."""

    def boom() -> tuple[str, list[str]]:
        raise RuntimeError("collector exploded")

    rows = diag.collect_recent_failures(diag.DiagnosticsProviders(), boom)
    joined = "\n".join(rows)
    assert "[unavailable: log_collector:" in joined
    # The framing rows still land so the bundle reader's parser
    # (or a human eye) doesn't lose its place.
    assert "begin log tail" in joined
    assert "end log tail" in joined


def test_collect_recent_failures_redacts_signatures_in_log_tail() -> None:
    p = diag.DiagnosticsProviders(
        worker_thread_tracebacks=lambda: {"BeaconSender": "Traceback (most recent...)"},
        request_semaphore_rejections=lambda: 3,
        detection_install_state=lambda: {"phase": "idle"},
    )

    def fake_log_collector():
        return "test", ["INFO X-Auth-Signature: deadbeef ok"]

    rows = diag.collect_recent_failures(p, fake_log_collector)
    joined = "\n".join(rows)
    assert "deadbeef" not in joined
    assert "X-Auth-Signature: ***" in joined
    assert "Last worker-thread tracebacks" in joined
    assert "BeaconSender" in joined
    assert "503s): 3" in joined
    assert "phase             idle" in joined


def test_collect_recent_failures_redacts_credentials_across_every_log_surface() -> None:
    """Log tail, failure extract, and worker tracebacks share one redactor.

    A credential surfacing in only one of the three would still reach a public
    issue report, so the guarantee is pinned across all of them at once.
    """
    p = diag.DiagnosticsProviders(
        worker_thread_tracebacks=lambda: {
            "VideoReceiver": f"File a.py, line 1\n  {_GST_AUTH_ERROR}\n  raise RuntimeError",
        },
    )
    rows = diag.collect_recent_failures(
        p,
        lambda: ("test", [_GST_AUTH_ERROR]),
        lambda: ("test", ["[ERROR] srt://10.0.0.5:5000?passphrase=topsecret failed"]),
    )
    joined = "\n".join(rows)
    assert "hunter2" not in joined
    assert "topsecret" not in joined
    assert joined.count("192.168.0.182:554/video/stream1") == 2


def test_collect_recent_failures_redacts_signatures_in_worker_traceback() -> None:
    """Worker-thread traceback lines go through ``redact_signatures`` too,
    so a signature captured in a frame can't leak past the always-on
    stripping applied to every other log surface."""
    p = diag.DiagnosticsProviders(
        worker_thread_tracebacks=lambda: {
            "BeaconSender": "File a.py, line 1\n  X-Auth-Signature: deadbeef\n  raise RuntimeError",
        },
    )
    rows = diag.collect_recent_failures(p, lambda: ("test", []))
    joined = "\n".join(rows)
    assert "deadbeef" not in joined
    assert "X-Auth-Signature: ***" in joined


# -- Failure-aware diagnostics Section D with 2000-line tail -------------------------


def test_is_failure_line_matches_warning_and_worse() -> None:
    assert diag._is_failure_line("ts [WARNING] x: y")
    assert diag._is_failure_line("ts [ERROR] x: y")
    assert diag._is_failure_line("ts [CRITICAL] x: y")
    assert not diag._is_failure_line("ts [INFO] x: y")
    assert not diag._is_failure_line("ts [DEBUG] x: y")
    assert not diag._is_failure_line("a plain line with no level token")


def test_is_failure_line_excludes_benign_wlroots_egl_probe() -> None:
    """The wlroots EGL device-enumeration probe carries a ``[ERROR]`` token but
    is benign noise on every clean boot – it must not pollute the extract."""
    egl = (
        "openfollow[1132]: 00:00:00.115 [ERROR] [EGL] command: "
        "eglQueryDeviceStringEXT, error: EGL_BAD_PARAMETER (0x300c), "
        'message: "eglQueryDeviceStringEXT"'
    )
    assert not diag._is_failure_line(egl)


def test_is_failure_line_keeps_other_egl_errors() -> None:
    """The benign denylist is tight: a different EGL call / error still surfaces."""
    # Different EGL command.
    assert diag._is_failure_line("0.1 [ERROR] [EGL] command: eglCreateContext, error: EGL_BAD_ALLOC")
    # Same command, different (non-benign) error code.
    assert diag._is_failure_line("0.1 [ERROR] [EGL] command: eglQueryDeviceStringEXT, error: EGL_NOT_INITIALIZED")


def test_collect_failure_extract_journalctl_filters_to_warning_plus(monkeypatch) -> None:
    """Journald path passes server-side --grep + 24h window. Python
    re-filter keeps only WARNING/ERROR/CRITICAL lines."""
    captured: dict[str, Any] = {}

    def fake_run(cmd, *, timeout_s=5.0):  # noqa: ARG001
        captured["cmd"] = cmd
        return 0, "\n".join(
            [
                "2026 [INFO] x: noise",
                "2026 [WARNING] x: a warning",
                "2026 [ERROR] x: an error",
                "2026 [INFO] y: more noise",
                "2026 [CRITICAL] z: boom",
            ]
        )

    monkeypatch.setattr(diag, "_run", fake_run)
    src, lines = diag.collect_failure_extract(_seed_ring("r"), update_service_name="openfollow")
    assert src == "journalctl"
    assert lines == [
        "2026 [WARNING] x: a warning",
        "2026 [ERROR] x: an error",
        "2026 [CRITICAL] z: boom",
    ]
    # Server-side grep + longer window are requested.
    assert "--grep" in captured["cmd"]
    assert "--since" in captured["cmd"]


def test_collect_failure_extract_ring_fallback_filters_levels() -> None:
    ring = _seed_ring(
        "2026 [INFO] a: noise",
        "2026 [WARNING] b: warn",
        "2026 [INFO] c: noise",
        "2026 [ERROR] d: err",
    )
    src, lines = diag.collect_failure_extract(ring, update_service_name=None)
    assert "in-memory ring buffer" in src
    assert lines == ["2026 [WARNING] b: warn", "2026 [ERROR] d: err"]


def test_collect_failure_extract_drops_benign_egl_probe() -> None:
    """End-to-end: the wlroots EGL probe line is dropped from the extract even
    though it carries a ``[ERROR]`` token, while real failures are kept."""
    ring = _seed_ring(
        "00:00:00.115 [ERROR] [EGL] command: eglQueryDeviceStringEXT, error: EGL_BAD_PARAMETER (0x300c)",
        "2026 [ERROR] svc: a real failure",
    )
    src, lines = diag.collect_failure_extract(ring, update_service_name=None)
    assert lines == ["2026 [ERROR] svc: a real failure"]


def test_collect_failure_extract_journalctl_empty_window_is_not_a_fallback(monkeypatch) -> None:
    """A clean run with no failures in the window is a valid journalctl
    result (empty), NOT a reason to fall back to the ring."""
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (0, ""))
    src, lines = diag.collect_failure_extract(_seed_ring("[ERROR] ring-only"), update_service_name="openfollow")
    assert src == "journalctl"
    assert lines == []


def test_collect_failure_extract_no_ring_no_journalctl(monkeypatch) -> None:
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (1, "[unavailable: journalctl not found]"))
    src, lines = diag.collect_failure_extract(None, update_service_name="openfollow")
    assert "no log source available" in src
    assert lines == []


def test_collect_failure_extract_uses_larger_timeout_and_truncated_label(monkeypatch) -> None:
    """The 24h scan requests the larger explicit timeout, and a timeout
    falls back to the ring with a label that says the window was truncated
    (distinct from the generic 'journalctl unavailable')."""
    captured: dict[str, Any] = {}

    def fake_run(cmd, *, timeout_s=5.0):  # noqa: ARG001
        captured["timeout_s"] = timeout_s
        return -1, f"[unavailable: journalctl timed out after {timeout_s}s]"

    monkeypatch.setattr(diag, "_run", fake_run)
    src, lines = diag.collect_failure_extract(
        _seed_ring("2026 [ERROR] ring: e"),
        update_service_name="openfollow",
    )
    assert captured["timeout_s"] == diag._FAILURE_EXTRACT_TIMEOUT_S
    assert "timed out" in src and "truncated" in src
    assert lines == ["2026 [ERROR] ring: e"]


def test_collect_failure_extract_caps_to_last_n() -> None:
    ring = _seed_ring(*[f"2026 [ERROR] x: e{i}" for i in range(10)])
    src, lines = diag.collect_failure_extract(ring, update_service_name=None, last_n=3)
    assert "in-memory ring buffer" in src
    assert lines == ["2026 [ERROR] x: e7", "2026 [ERROR] x: e8", "2026 [ERROR] x: e9"]


def test_collect_recent_failures_renders_failure_extract_with_redaction() -> None:
    def log_collector():
        return "journalctl", ["[INFO] boot ok"]

    def failure_collector():
        return "journalctl", ["[ERROR] boom X-Auth-Signature: deadbeef end"]

    rows = diag.collect_recent_failures(diag.DiagnosticsProviders(), log_collector, failure_collector)
    joined = "\n".join(rows)
    assert "Failure extract (WARNING+, last 24h, source: journalctl)" in joined
    assert "begin failure extract" in joined
    assert "end failure extract" in joined
    assert "[ERROR] boom" in joined
    # Redaction applies to the extract block too.
    assert "deadbeef" not in joined
    assert "X-Auth-Signature: ***" in joined


def test_collect_recent_failures_extract_window_label_is_source_aware() -> None:
    rows = diag.collect_recent_failures(
        diag.DiagnosticsProviders(),
        lambda: ("journalctl", ["[INFO] ok"]),
        lambda: ("in-memory ring buffer (journalctl unavailable)", ["[ERROR] boom"]),
    )
    # Anchored to the extract's own header line: the section carries other
    # windows (the kernel extract has its own), and matching the phrase
    # anywhere made this fail on an unrelated addition.
    label = next(line for line in rows if line.strip().startswith("Failure extract"))
    assert "last 24h" not in label
    assert "this process (ring buffer)" in label
    assert "source: in-memory ring buffer (journalctl unavailable)" in label


def test_collect_recent_failures_failure_extract_empty_window() -> None:
    rows = diag.collect_recent_failures(
        diag.DiagnosticsProviders(),
        lambda: ("journalctl", []),
        lambda: ("journalctl", []),
    )
    assert any("[no WARNING/ERROR/CRITICAL lines in window]" in r for r in rows)


def test_collect_recent_failures_handles_failure_collector_exception() -> None:
    def boom() -> tuple[str, list[str]]:
        raise RuntimeError("extract exploded")

    rows = diag.collect_recent_failures(
        diag.DiagnosticsProviders(),
        lambda: ("journalctl", ["[INFO] ok"]),
        boom,
    )
    joined = "\n".join(rows)
    assert "[unavailable: failure_collector:" in joined
    # The raw-tail framing still lands so the section stays parseable.
    assert "begin log tail" in joined


def test_collect_bundle_requests_2000_line_tail_and_wires_failure_extract(monkeypatch) -> None:
    """Bundle requests 2000 lines (matching ring capacity) and wires
    failure extract into Section D."""
    seen: dict[str, Any] = {}

    def fake_log_tail(ring, *, update_service_name=None, log_file=None, last_n=500, timeout_s=0.0):  # noqa: ARG001
        seen["last_n"] = last_n
        return "journalctl", ["[INFO] x"]

    def fake_failure(ring, *, update_service_name=None, log_file=None, since="-24h", last_n=1000, timeout_s=0.0):  # noqa: ARG001
        seen["failure_called"] = True
        return "journalctl", ["[ERROR] boom"]

    monkeypatch.setattr(diag, "collect_log_tail", fake_log_tail)
    monkeypatch.setattr(diag, "collect_failure_extract", fake_failure)
    bundle = diag.collect_bundle(
        diag.DiagnosticsProviders(),
        log_ring=_seed_ring("r"),
        update_service_name="openfollow",
    )
    assert seen["last_n"] == 2000
    assert seen.get("failure_called") is True
    joined = "\n".join(bundle.d_failures)
    assert "begin failure extract" in joined
    assert "[ERROR] boom" in joined


# ---------------------------------------------------------------------------
# Section E – environment
# ---------------------------------------------------------------------------


def test_collect_runtime_versions_returns_strings(tmp_path) -> None:
    rows = diag.collect_runtime_versions(repo_root=tmp_path)
    joined = "\n".join(rows)
    assert "Python" in joined
    # ``tmp_path`` is not a git repo; the collector must degrade
    # gracefully rather than raise.
    assert "[unavailable]" in joined or "Branch" in joined
    assert any("bottle" in r for r in rows)


def test_collect_runtime_versions_reports_gtk3_row() -> None:
    rows = diag.collect_runtime_versions()
    gtk_rows = [r for r in rows if "GTK 3" in r]
    assert len(gtk_rows) == 1
    # The value after the label is never empty.
    assert gtk_rows[0].split("GTK 3", 1)[1].strip()


def test_collect_runtime_versions_names_the_loaded_pygame_build() -> None:
    import pygame

    rows = diag.collect_runtime_versions()
    pygame_rows = [r for r in rows if r.strip().startswith("pygame ")]
    sdl = ".".join(str(part) for part in pygame.get_sdl_version())
    assert pygame_rows == [f"  {'pygame':<29}pygame-ce {pygame.version.ver}, SDL {sdl}"]


def test_pygame_build_flags_a_classic_pygame(monkeypatch) -> None:
    import pygame

    monkeypatch.setattr(pygame, "IS_CE", False, raising=False)
    assert diag._pygame_build().startswith("classic pygame (pygame-ce expected) ")


def test_pygame_build_survives_an_unimportable_pygame(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "pygame", None)
    assert diag._pygame_build() == "[unavailable: ModuleNotFoundError]"


def test_gtk3_version_never_raises() -> None:
    val = diag._gtk3_version()
    assert isinstance(val, str) and val


def test_gtk3_version_falls_back_to_pkgconfig_when_runtime_probe_fails(monkeypatch) -> None:
    """When the runtime ``gi`` probe can't resolve GTK 3 (PyGObject
    absent or typelib missing), fall back to pkg-config metadata – and
    finally to ``[unavailable]`` if that's missing too."""
    import gi

    def _raise(*_a, **_k) -> None:
        raise ValueError("no GTK 3 typelib")

    monkeypatch.setattr(gi, "require_version", _raise)
    # pkg-config present → its version is reported.
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, "3.24.99"))
    assert diag._gtk3_version() == "3.24.99"
    # pkg-config also absent → graceful sentinel, never a raise.
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (1, ""))
    assert diag._gtk3_version() == "[unavailable]"


def test_render_usb_table_generic_token_does_not_steal_name() -> None:
    """A device whose product string is only the generic word
    ``"Controller"`` must not be attributed the *first* gamepad's name
    just because ``controller`` is a substring of it. The distinctively
    named pad matches by its model token; the generic device falls to an
    honest unmatched row instead of borrowing a wrong name."""
    devices = [
        diag.UsbDevice(
            vid="3537",
            pid="1024",
            name="GameSir-G7 SE",
            manufacturer="GameSir",
        ),
        diag.UsbDevice(
            vid="045e",
            pid="0b12",
            name="Controller",
            manufacturer="Microsoft",
        ),
    ]
    out = diag.render_usb_table(
        devices,
        midi_ports=[],
        gamepads=[
            {"name": "GameSir-G7 SE Controller for Xbox"},
            {"name": "Xbox Series X Controller"},
        ],
        cameras=[],
    )
    joined = "\n".join(out)
    # The GameSir device matches its own entry via the distinctive
    # "gamesir" token – exactly once.
    assert joined.count("gamepad: GameSir-G7 SE Controller for Xbox") == 1
    # Bare "Controller" must not claim GameSir name without distinctive overlap.
    assert "?  endpoint device, no MIDI, gamepad, camera, 3D mouse or storage match" in joined


_PRO2_GUID = "03008665c82d00001e20000014010000"  # SDL GUID of an 8BitDo Pro 2 on xpad: 2dc8:201e
_PRO2_USB = diag.UsbDevice(vid="2dc8", pid="201e", name="8BitDo Pro 2 Wired Controller for Xbox", manufacturer="8BitDo")


def test_render_usb_table_matches_a_gamepad_by_the_usb_ids_in_its_sdl_guid() -> None:
    # SDL names an xpad pad from its mapping, sharing no token with the USB product string.
    out = diag.render_usb_table(
        [_PRO2_USB],
        midi_ports=[],
        gamepads=[{"name": "Generic X-Box pad", "guid": _PRO2_GUID}],
        cameras=[],
    )
    joined = "\n".join(out)
    assert "gamepad: Generic X-Box pad" in joined
    assert "1 gamepad" in joined
    assert "0 other endpoint" in joined


def test_render_usb_table_prefers_the_guid_match_over_a_name_match() -> None:
    out = diag.render_usb_table(
        [_PRO2_USB],
        midi_ports=[],
        gamepads=[
            # A name-derived GUID, and a name that matches the device verbatim.
            {"name": "8BitDo Pro 2 Wired Controller for Xbox", "guid": "0000000058626f782033363020436f00"},
            {"name": "Generic X-Box pad", "guid": _PRO2_GUID},
        ],
        cameras=[],
    )
    assert any("gamepad: Generic X-Box pad" in row for row in out)


def test_render_usb_table_falls_back_to_the_name_when_no_device_carries_the_guid_ids() -> None:
    # SDL's macOS backend reports a USB Xbox pad with the product id of its Bluetooth model.
    out = diag.render_usb_table(
        [diag.UsbDevice(vid="045e", pid="0b12", name="Controller", manufacturer="Microsoft")],
        midi_ports=[],
        gamepads=[{"name": "Controller", "guid": "050000695e040000130b00003f066d04"}],
        cameras=[],
    )
    joined = "\n".join(out)
    assert "gamepad: Controller" in joined
    assert "1 gamepad" in joined


def test_render_usb_table_falls_back_to_the_name_when_the_guid_carries_no_ids() -> None:
    # A name-derived GUID: words 3 and 5 hold name bytes, not zero.
    out = diag.render_usb_table(
        [diag.UsbDevice(vid="045e", pid="028e", name="Xbox 360 Controller", manufacturer="Microsoft")],
        midi_ports=[],
        gamepads=[{"name": "Xbox 360 Controller", "guid": "0000000058626f782033363020436f00"}],
        cameras=[],
    )
    assert any("gamepad: Xbox 360 Controller" in row for row in out)


def test_render_usb_table_does_not_match_a_pad_found_by_its_ids_again_by_name() -> None:
    # The webcam shares only the brand with the pad, whose GUID names a different device.
    out = diag.render_usb_table(
        [
            diag.UsbDevice(vid="046d", pid="c21d", name="Gamepad F310", manufacturer="Logitech"),
            diag.UsbDevice(vid="046d", pid="082d", name="HD Pro Webcam C920", manufacturer="Logitech"),
        ],
        midi_ports=[],
        gamepads=[{"name": "Logitech Gamepad F310", "guid": "030000006d0400001dc2000014010000"}],
        cameras=["HD Pro Webcam C920"],
    )
    webcam = next(row for row in out if "046d:082d" in row)
    assert webcam.endswith("camera: HD Pro Webcam C920")
    assert "1 gamepad, 1 camera" in "\n".join(out)


def test_render_usb_table_labels_an_unnamed_pad_matched_by_guid_with_its_ids() -> None:
    out = diag.render_usb_table([_PRO2_USB], midi_ports=[], gamepads=[{"name": "  ", "guid": _PRO2_GUID}], cameras=[])
    assert any("gamepad: 2dc8:201e" in row for row in out)


@pytest.mark.parametrize(
    ("guid", "vid"),
    [
        (None, "045e"),
        ("", "045e"),
        ("0300", "045e"),
        ("z" * 32, "045e"),
        ("030000005e0400008e0200001401000000", "045e"),  # 34 chars
        ("030000005e0401008e02000014010000", "045e"),  # word 3 set: name-derived
        ("030000005e0400008e02010014010000", "045e"),  # word 5 set: name-derived
        ("03000000000000008e02000014010000", "0000"),  # no vendor
    ],
)
def test_render_usb_table_ignores_a_guid_without_usable_ids(guid: object, vid: str) -> None:
    out = diag.render_usb_table(
        [diag.UsbDevice(vid=vid, pid="028e", name="Some  Device")],
        midi_ports=[],
        # A blank name must not match on whitespace either.
        gamepads=[{"name": "  ", "guid": guid}],
        cameras=[],
    )
    joined = "\n".join(out)
    assert "gamepad:" not in joined
    assert "?  endpoint device, no MIDI, gamepad, camera, 3D mouse or storage match" in joined


def test_usb_match_score_does_not_double_count_repeated_tokens() -> None:
    once = diag._usb_match_score("gamesir-g7 se", "gamesir mat")
    twice = diag._usb_match_score("gamesir-g7 se | gamesir", "gamesir mat")
    # 'gamesir' (len 7) scores the same whether or not it is duplicated
    # across the name|manufacturer fields.
    assert once == twice == 7


def test_git_failure_detail_renders_first_line_of_stderr() -> None:
    """_git_failure_detail forwards detailed sentinel or first stderr line."""
    assert diag._git_failure_detail("") == "[unavailable]"
    assert diag._git_failure_detail("[unavailable: git not found]") == ("[unavailable: git not found]")
    # Multi-line stderr – only the first line lands so the bundle
    # row stays single-line.
    assert diag._git_failure_detail("fatal: not a git repo\nstray text") == ("fatal: not a git repo")


def test_collect_detection_stack_lists_known_extras() -> None:
    rows = diag.collect_detection_stack()
    joined = "\n".join(rows)
    # We don't assert on which extras are installed (host-dependent),
    # but every distribution name from the catalogue must appear.
    for dist, _mod in diag._DETECTION_DISTRIBUTIONS:
        assert dist in joined


def test_collect_os_renders_platform_basics() -> None:
    rows = diag.collect_os()
    joined = "\n".join(rows)
    assert platform.system() in joined
    assert platform.release() in joined


def test_collect_cpu_returns_lines() -> None:
    rows = diag.collect_cpu()
    joined = "\n".join(rows)
    assert "logical cores" in joined
    assert "frequency" in joined or "[unavailable]" in joined


def test_collect_memory_disk_includes_root() -> None:
    rows = diag.collect_memory_disk(extra_paths=[Path("/")])
    joined = "\n".join(rows)
    assert "virtual mem total" in joined
    assert "disk /" in joined


def test_collect_system_health_renders_all_subsections() -> None:
    rows = diag.collect_system_health()
    joined = "\n".join(rows)
    # Sensor sections render either an "[unavailable]" header line
    # (macOS / no sensors) or one or more ``temp[...]`` / ``fans[...]``
    # data rows when psutil exposes readings (typical on Linux). The
    # test must accept both shapes so the unit suite stays green on
    # every CI runner.
    assert "boot time" in joined
    assert "uptime" in joined
    assert "temperatures" in joined or "temp[" in joined
    assert "fans" in joined
    assert "battery" in joined


def test_collect_network_interfaces_returns_per_nic_lines() -> None:
    rows = diag.collect_network_interfaces()
    # At least the loopback interface exists on every host.
    assert any("lo" in r for r in rows)


# ---------------------------------------------------------------------------
# Section E8 – USB
# ---------------------------------------------------------------------------


def test_hex4_normalises_vid_pid() -> None:
    assert diag._hex4("0x0BDA") == "0bda"
    assert diag._hex4("0bda") == "0bda"
    assert diag._hex4("") == ""


def test_hex4_reads_apple_vendor_id_as_apples_number() -> None:
    assert diag._hex4("apple_vendor_id") == "05ac"


def test_walk_macos_collects_nested_devices() -> None:
    """The system_profiler tree nests endpoints under hubs under
    buses; the walker has to descend recursively."""
    sample = {
        "_name": "USB 3.1 Bus",
        "_items": [
            {
                "_name": "MIDI Mix",
                "vendor_id": "0x09e8",
                "product_id": "0x0031",
                "manufacturer": "AKAI Pro",
                "device_speed": "full_speed",
                "_items": [],
            },
            {
                "_name": "USB Hub",
                "vendor_id": "0x8087",
                "product_id": "0x0b40",
                "device_speed": "super_speed_plus",
                "_items": [
                    {
                        "_name": "Webcam",
                        "vendor_id": "0x046d",
                        "product_id": "0x0892",
                        "manufacturer": "Logitech",
                        "device_speed": "high_speed",
                    },
                ],
            },
        ],
    }
    out: list[diag.UsbDevice] = []
    diag._walk_macos(sample, out)
    names = [d.name for d in out]
    assert "MIDI Mix" in names
    assert "USB Hub" in names
    assert "Webcam" in names
    speeds = [d.speed for d in out]
    # Speed enum is mapped to human strings.
    assert "12 Mb/s" in speeds
    assert "10 Gb/s" in speeds
    assert "480 Mb/s" in speeds
    # Hub detection by name substring.
    hub = next(d for d in out if d.name == "USB Hub")
    assert hub.is_hub is True


def test_collect_usb_macos_handles_missing_binary(monkeypatch) -> None:
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (-1, "[unavailable: system_profiler not found]"))
    assert diag.collect_usb_devices_macos() is None


def test_collect_usb_macos_handles_garbage_json(monkeypatch) -> None:
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (0, "<not json>"))
    assert diag.collect_usb_devices_macos() is None


def test_collect_usb_linux_reads_sysfs(tmp_path) -> None:
    bus = tmp_path / "1-1"
    bus.mkdir()
    (bus / "idVendor").write_text("09e8")
    (bus / "idProduct").write_text("0031")
    (bus / "product").write_text("MIDI Mix")
    (bus / "manufacturer").write_text("AKAI Pro")
    (bus / "speed").write_text("12")
    (bus / "bDeviceClass").write_text("00")

    iface = tmp_path / "1-1:1.0"  # interface entry, must be skipped
    iface.mkdir()

    hub = tmp_path / "1-2"
    hub.mkdir()
    (hub / "idVendor").write_text("8087")
    (hub / "idProduct").write_text("0b40")
    (hub / "bDeviceClass").write_text("09")

    devices = diag.collect_usb_devices_linux(sysfs_root=tmp_path, block_root=tmp_path / "no-block")
    names_by_pid = {d.pid: d for d in devices}
    assert names_by_pid["0031"].name == "MIDI Mix"
    assert names_by_pid["0031"].speed == "12 Mb/s"
    assert names_by_pid["0031"].is_hub is False
    assert names_by_pid["0b40"].is_hub is True


def _usb_sysfs(tmp_path: Path) -> tuple[Path, Path]:
    """A stick on 3-2 and the SD card, shaped like a Pi 5's sysfs: bus and block entries link into devices/."""
    usb = tmp_path / "devices" / "xhci-hcd.1" / "usb3"
    stick = usb / "3-2"
    (stick / "3-2:1.0" / "host0" / "target0:0:0" / "0:0:0:0" / "block" / "sda").mkdir(parents=True)
    (stick / "idVendor").write_text("0781")
    (stick / "idProduct").write_text("5581")
    (stick / "product").write_text("Ultra")
    (usb / "idVendor").write_text("1d6b")
    (usb / "idProduct").write_text("0002")
    (usb / "bDeviceClass").write_text("09")
    card = tmp_path / "devices" / "mmc" / "mmc0:0001" / "block" / "mmcblk0"
    card.mkdir(parents=True)
    bus, block = tmp_path / "bus", tmp_path / "block"
    bus.mkdir()
    block.mkdir()
    (bus / "usb3").symlink_to(usb)
    (bus / "3-2").symlink_to(stick)
    (block / "sda").symlink_to(stick / "3-2:1.0" / "host0" / "target0:0:0" / "0:0:0:0" / "block" / "sda")
    (block / "mmcblk0").symlink_to(card)
    return bus, block


@pytest.mark.parametrize(
    ("raw", "shown"),
    [("1.5", "1.5 Mb/s"), ("12", "12 Mb/s"), ("480", "480 Mb/s"), ("5000", "5000 Mb/s"), ("", "?"), ("fast", "fast")],
    ids=["low-speed", "full-speed", "high-speed", "super-speed", "missing", "not-a-number"],
)
def test_collect_usb_linux_reads_the_speed_in_mbps(tmp_path, raw: str, shown: str) -> None:
    device = tmp_path / "1-1"
    device.mkdir()
    (device / "idVendor").write_text("046d")
    (device / "idProduct").write_text("c626")
    (device / "speed").write_text(raw)
    (device_speed,) = [d.speed for d in diag.collect_usb_devices_linux(sysfs_root=tmp_path, block_root=tmp_path / "x")]
    assert device_speed == shown


def test_collect_usb_linux_names_the_disks_each_device_carries(tmp_path) -> None:
    bus, block = _usb_sysfs(tmp_path)
    devices = {d.pid: d for d in diag.collect_usb_devices_linux(sysfs_root=bus, block_root=block)}
    assert devices["5581"].disks == ("sda",)
    # The root hub above it carries none, and the SD card belongs to no USB device.
    assert devices["0002"].disks == ()


def test_collect_usb_linux_reads_the_hosts_disks_only_with_the_hosts_sysfs(tmp_path, monkeypatch) -> None:
    bus, block = _usb_sysfs(tmp_path)
    monkeypatch.setattr(diag, "_USB_SYSFS", bus)
    monkeypatch.setattr(diag, "_BLOCK_SYSFS", block)
    monkeypatch.setattr(diag, "_V4L_SYSFS", tmp_path / "no-video4linux")
    by_default = {d.pid: d.disks for d in diag.collect_usb_devices_linux()}
    # A caller's own tree (a test's) reads no disks unless it names them, so the host's never leak in.
    own_tree = {d.pid: d.disks for d in diag.collect_usb_devices_linux(sysfs_root=bus)}
    assert (by_default["5581"], own_tree["5581"]) == (("sda",), ())


def test_collect_usb_linux_lists_devices_without_disks_when_block_is_unreadable(tmp_path) -> None:
    bus, _ = _usb_sysfs(tmp_path)
    devices = diag.collect_usb_devices_linux(sysfs_root=bus, block_root=tmp_path / "missing")
    assert [(d.pid, d.disks) for d in devices] == [("5581", ()), ("0002", ())]


def _usb_camera_sysfs(tmp_path: Path) -> tuple[Path, Path]:
    """A virtual machine's USB camera, mouse and keyboard on one hub, and a camera on no USB device at all."""
    usb = tmp_path / "devices" / "pci0000:00" / "usb1"
    usb.mkdir(parents=True)
    (usb / "idVendor").write_text("1d6b")
    (usb / "idProduct").write_text("0009")
    (usb / "bDeviceClass").write_text("09")
    bus, v4l = tmp_path / "bus", tmp_path / "video4linux"
    bus.mkdir()
    v4l.mkdir()
    (bus / "usb1").symlink_to(usb)
    for port, pid, product in [
        ("1-1", "0001", "Virtual Camera"),
        ("1-2", "0002", "Virtual Mouse"),
        ("1-3", "0003", "Virtual Keyboard"),
    ]:
        device = usb / port
        device.mkdir()
        (device / "idVendor").write_text("80ee")
        (device / "idProduct").write_text(pid)
        (device / "product").write_text(product)
        (bus / port).symlink_to(device)
    # A UVC camera has a capture node and a metadata node, both named after it.
    for node in ("video0", "video1"):
        target = usb / "1-1" / "1-1:1.0" / "video4linux" / node
        target.mkdir(parents=True)
        (target / "name").write_text("Virtual Camera\n")
        (v4l / node).symlink_to(target)
    csi = tmp_path / "devices" / "platform" / "unicam" / "video4linux" / "video2"
    csi.mkdir(parents=True)
    (csi / "name").write_text("unicam-image")
    (v4l / "video2").symlink_to(csi)
    return bus, v4l


def test_collect_usb_linux_names_the_cameras_each_device_carries(tmp_path) -> None:
    bus, v4l = _usb_camera_sysfs(tmp_path)
    devices = {d.pid: d.cameras for d in diag.collect_usb_devices_linux(sysfs_root=bus, v4l_root=v4l)}
    # The root hub above the camera carries none, and the platform camera belongs to no USB device.
    assert devices == {"0009": (), "0001": ("Virtual Camera",), "0002": (), "0003": ()}


def test_a_camera_with_an_empty_name_is_named_by_its_node_as_the_input_names_it(tmp_path) -> None:
    bus, v4l = _usb_camera_sysfs(tmp_path)
    for node in ("video0", "video1"):
        (v4l / node / "name").write_text("")
    devices = {d.pid: d.cameras for d in diag.collect_usb_devices_linux(sysfs_root=bus, v4l_root=v4l)}
    assert devices["0001"] == ("video0", "video1")


def test_collect_usb_linux_reads_the_hosts_cameras_only_with_the_hosts_sysfs(tmp_path, monkeypatch) -> None:
    bus, v4l = _usb_camera_sysfs(tmp_path)
    monkeypatch.setattr(diag, "_USB_SYSFS", bus)
    monkeypatch.setattr(diag, "_BLOCK_SYSFS", tmp_path / "no-block")
    monkeypatch.setattr(diag, "_V4L_SYSFS", v4l)
    by_default = {d.pid: d.cameras for d in diag.collect_usb_devices_linux()}
    own_tree = {d.pid: d.cameras for d in diag.collect_usb_devices_linux(sysfs_root=bus)}
    assert (by_default["0001"], own_tree["0001"]) == (("Virtual Camera",), ())


def test_collect_usb_linux_lists_devices_without_cameras_when_video4linux_is_unreadable(tmp_path) -> None:
    bus, _ = _usb_camera_sysfs(tmp_path)
    devices = diag.collect_usb_devices_linux(sysfs_root=bus, v4l_root=tmp_path / "missing")
    assert {d.pid: d.cameras for d in devices} == {"0009": (), "0001": (), "0002": (), "0003": ()}


def test_a_camera_claims_only_its_own_usb_device(tmp_path) -> None:
    """Every device here shares the word "Virtual" with the camera's name; only the camera's own row is a camera."""
    bus, v4l = _usb_camera_sysfs(tmp_path)
    devices = diag.collect_usb_devices_linux(sysfs_root=bus, v4l_root=v4l)
    rows = diag.render_usb_table(devices, midi_ports=[], gamepads=[], cameras=["Virtual Camera"])
    by_name = {
        name: row for row in rows for name in ("Virtual Camera", "Virtual Mouse", "Virtual Keyboard") if name in row
    }
    assert by_name["Virtual Camera"].endswith("camera: Virtual Camera")
    assert "camera:" not in by_name["Virtual Mouse"]
    assert "camera:" not in by_name["Virtual Keyboard"]
    total = next(r for r in rows if r.startswith("  Total:"))
    assert "1 camera," in total


def test_a_camera_on_no_usb_device_is_still_matched_by_name() -> None:
    devices = [
        diag.UsbDevice(vid="80ee", pid="0001", name="Virtual Camera", cameras=("Virtual Camera",)),
        diag.UsbDevice(vid="046d", pid="0892", name="HD Pro Webcam C920", manufacturer="Logitech"),
    ]
    rows = diag.render_usb_table(devices, midi_ports=[], gamepads=[], cameras=["Virtual Camera", "Logitech C920"])
    assert [r.split("  ")[-1] for r in rows[2:4]] == ["camera: Virtual Camera", "camera: Logitech C920"]


def test_a_video_device_openfollow_does_not_list_is_not_a_camera() -> None:
    """The column says what OpenFollow picks up: sysfs only says which USB device a listed camera is."""
    devices = [diag.UsbDevice(vid="80ee", pid="0001", name="Virtual Camera", cameras=("Virtual Camera",))]
    for cameras in ([], None, ["Another Camera"]):
        rows = diag.render_usb_table(devices, midi_ports=[], gamepads=[], cameras=cameras)
        assert "camera:" not in rows[2]


def test_walk_macos_names_the_disks_under_a_storage_device() -> None:
    # The shape system_profiler -json gives a Mac-formatted stick.
    stick = {
        "_name": "Ultra",
        "vendor_id": "0x0781  (SanDisk Corporation)",
        "product_id": "0x5581",
        "Media": [
            {"_name": "Ultra", "bsd_name": "disk4", "volumes": [{"bsd_name": "disk4s1"}, {"bsd_name": "disk4s2"}]}
        ],
    }
    out: list[diag.UsbDevice] = []
    diag._walk_macos({"_name": "USB 3.1 Bus", "_items": [stick, {"_name": "Mouse", "vendor_id": "0x046d"}]}, out)
    assert [(d.name, d.disks) for d in out] == [("Ultra", ("disk4",)), ("Mouse", ())]


def test_collect_usb_linux_handles_unreadable_sysfs(tmp_path, monkeypatch) -> None:
    """Sysfs permission errors return empty list; caller surfaces sentinel."""

    def boom(self):  # noqa: ARG001
        raise PermissionError("sysfs read denied")

    monkeypatch.setattr(diag.Path, "iterdir", boom)
    devices = diag.collect_usb_devices_linux(sysfs_root=tmp_path)
    assert devices == []


def test_collect_usb_linux_handles_missing_sysfs() -> None:
    assert diag.collect_usb_devices_linux(sysfs_root=Path("/nope/does-not-exist")) == []


def test_render_usb_table_visibility_matches_midi() -> None:
    devices = [
        diag.UsbDevice(vid="8087", pid="0b40", name="USB Hub", is_hub=True),
        diag.UsbDevice(
            vid="09e8",
            pid="0031",
            speed="12 Mb/s",
            name="MIDI Mix",
            manufacturer="AKAI Pro",
        ),
        diag.UsbDevice(
            vid="045e",
            pid="028e",
            speed="12 Mb/s",
            name="Xbox 360 Controller",
            manufacturer="Microsoft",
        ),
        diag.UsbDevice(
            vid="2bd9",
            pid="0011",
            speed="480 Mb/s",
            name="Mystery Device",
            manufacturer="Unknown Co",
        ),
    ]
    out = diag.render_usb_table(
        devices,
        midi_ports=["MIDI Mix"],
        gamepads=[{"name": "Xbox 360 Controller"}],
        cameras=[],
    )
    joined = "\n".join(out)
    assert "MIDI: MIDI Mix" in joined
    assert "gamepad: Xbox 360 Controller" in joined
    assert "(hub)" in joined
    # The unclaimed endpoint is the row a maintainer skips to.
    assert "?  endpoint device" in joined
    # Footer counts.
    assert "1 hubs" in joined
    assert "1 MIDI" in joined
    assert "1 gamepad" in joined


_PUCK_USB = diag.UsbDevice(vid="046d", pid="c626", name="SpaceNavigator", manufacturer="3Dconnexion")
_STICK_USB = diag.UsbDevice(vid="0781", pid="5581", name="Ultra", manufacturer="SanDisk", disks=("sda",))


def _part(ident: str, disk: str, writable: bool = True, reason: str = "") -> Media:
    return Media(ident, f"/dev/{ident}", "SanDisk Ultra", "SanDisk Ultra · FAT32 · 31 GB", None, writable, reason, disk)


def _cell(out: list[str], vidpid: str) -> str:
    """The OpenFollow column of the device's row: everything after the fixed-width Serial column."""
    row = next(r for r in out if vidpid in r)
    return row[2 + 5 + 2 + 9 + 2 + 10 + 2 + 34 + 2 + 18 + 2 + 17 + 2 :]


def _usb_table(devices: list[diag.UsbDevice], **kw: Any) -> list[str]:
    return diag.render_usb_table(devices, midi_ports=[], gamepads=[], cameras=[], **kw)


@pytest.mark.parametrize(
    ("state", "cell"),
    [
        ("open", "3D mouse: SpaceNavigator"),
        ("no_profile", "3D mouse: SpaceNavigator (no_profile)"),
        ("not_permitted", "3D mouse: SpaceNavigator (not_permitted)"),
    ],
)
def test_render_usb_table_matches_a_3d_mouse_by_its_usb_ids(state: str, cell: str) -> None:
    mice = [{"usb_id": "046d:c626", "product_name": "SpaceNavigator", "state": state}]
    out = _usb_table([_PUCK_USB], mice=mice, media=[])
    assert _cell(out, "046d:c626") == cell


@pytest.mark.parametrize(
    ("states", "cell"),
    [
        (["open", "open"], "3D mouse: SpaceNavigator"),
        (["open", "not_permitted"], "3D mouse: SpaceNavigator (open, not_permitted)"),
        (["no_profile", "no_profile"], "3D mouse: SpaceNavigator (no_profile)"),
    ],
    ids=["both-open", "one-refused", "both-unprofiled"],
)
def test_render_usb_table_gives_identical_3d_mice_every_state_they_share(states: list[str], cell: str) -> None:
    # Two pucks of one model share their USB ids, so neither row can be tied to one status.
    mice = [{"usb_id": "046d:c626", "product_name": "SpaceNavigator", "state": state} for state in states]
    out = _usb_table([_PUCK_USB, _PUCK_USB], mice=mice, media=[])
    assert [_cell([row], "046d:c626") for row in out if "046d:c626" in row] == [cell, cell]


def test_render_usb_table_names_an_unnamed_3d_mouse_by_its_ids() -> None:
    out = _usb_table([_PUCK_USB], mice=[{"usb_id": "046d:c626", "product_name": "", "state": "open"}], media=[])
    assert _cell(out, "046d:c626") == "3D mouse: 046d:c626"


def test_render_usb_table_leaves_a_3d_mouse_the_status_does_not_report_unmatched() -> None:
    # macOS: the 3D Mouse subsystem never scans, so a puck there has no status to match.
    out = _usb_table([_PUCK_USB], mice=[], media=[])
    assert _cell(out, "046d:c626") == "?  endpoint device, no MIDI, gamepad, camera, 3D mouse or storage match"


@pytest.mark.parametrize(
    ("media", "cell"),
    [
        ([_part("sda2", "sda")], "storage: writable"),
        ([_part("sda1", "sda", False, "APFS can't be written"), _part("sda2", "sda")], "storage: writable"),
        ([_part("sda1", "sda", False, "missing a system permission")], "storage: missing a system permission"),
        (
            [
                _part("sda1", "sda", False, "APFS can't be written"),
                _part("sda2", "sda", False, "mounted read-only"),
                _part("sda3", "sda", False, "APFS can't be written"),
            ],
            "storage: APFS can't be written, mounted read-only",
        ),
        ([_part("sdb1", "sdb")], "storage: not offered"),
        ([], "storage: not offered"),
    ],
    ids=["writable", "one-of-two-writable", "why-not", "every-reason-once", "other-disk-only", "nothing-listed"],
)
def test_render_usb_table_says_whether_a_usb_storage_device_can_be_written(media: list[Media], cell: str) -> None:
    out = _usb_table([_STICK_USB], mice=[], media=media)
    assert _cell(out, "0781:5581") == cell


@pytest.mark.parametrize(
    ("device", "names", "cell"),
    [
        (
            diag.UsbDevice(vid="0781", pid="5581", name="Ultra Capture", manufacturer="SanDisk", disks=("sda",)),
            {"cameras": ["Ultra Capture HDMI"]},
            "storage: writable",
        ),
        (
            diag.UsbDevice(vid="046d", pid="c626", name="SpaceNavigator", manufacturer="3Dconnexion"),
            {"midi_ports": ["SpaceNavigator MIDI 1"]},
            "3D mouse: SpaceNavigator",
        ),
    ],
    ids=["storage-over-a-camera-name", "3d-mouse-over-a-midi-name"],
)
def test_render_usb_table_ranks_exact_matches_above_name_matches(device, names: dict, cell: str) -> None:  # noqa: ANN001
    lists = {"midi_ports": [], "gamepads": [], "cameras": [], **names}
    mice = [{"usb_id": "046d:c626", "product_name": "SpaceNavigator", "state": "open"}]
    out = diag.render_usb_table([device], mice=mice, media=[_part("sda1", "sda")], **lists)
    assert _cell(out, f"{device.vid}:{device.pid}") == cell


def test_render_usb_table_counts_3d_mice_and_storage_apart_from_other_endpoints() -> None:
    other = diag.UsbDevice(vid="2bd9", pid="0011", name="Mystery Device")
    mice = [{"usb_id": "046d:c626", "product_name": "SpaceNavigator", "state": "open"}]
    out = _usb_table([_PUCK_USB, _STICK_USB, other], mice=mice, media=[_part("sda1", "sda")])
    assert "  Total: 3 devices (0 hubs, 0 MIDI, 0 gamepad, 0 camera, 1 3D mouse, 1 storage, 1 other endpoint)" in out


def test_render_usb_table_notes_what_it_could_not_check() -> None:
    out = _usb_table([_PUCK_USB, _STICK_USB], mice=None, media=None)
    assert _cell(out, "0781:5581") == "storage: not checked"
    assert _cell(out, "046d:c626") == "?  endpoint device, no MIDI, gamepad, camera, 3D mouse or storage match"
    assert (
        out[-1] == "  [note: visibility column degraded – 3D mouse status not available, storage listing not available]"
    )


def test_render_usb_table_degrades_when_subsystems_missing() -> None:
    devices = [diag.UsbDevice(vid="045e", pid="028e", name="Xbox", is_hub=False)]
    out = diag.render_usb_table(
        devices,
        midi_ports=None,
        gamepads=None,
        cameras=None,
    )
    joined = "\n".join(out)
    # Every visibility cell falls back to "–" because no index
    # exists, and a footer note records why.
    assert "–" in joined
    assert "MIDI subsystem not available" in joined
    assert "gamepad subsystem not available" in joined
    assert "camera subsystem not available" in joined


# ---------------------------------------------------------------------------
# Section F – recent I/O activity
# ---------------------------------------------------------------------------


def test_collect_recent_io_renders_not_wired_when_no_providers() -> None:
    rows = diag.collect_recent_io(diag.DiagnosticsProviders())
    joined = "\n".join(rows)
    assert "[not wired]" in joined  # OSC + MIDI providers both unwired
    assert "OSC receives:     [not recorded: listener status is in section A2]" in joined
    assert "no MIDI output path" in joined


def test_collect_recent_io_lists_provider_entries() -> None:
    p = diag.DiagnosticsProviders(
        recent_osc_sends=lambda: [
            {"age_s": 0.12, "status": "sent", "address": "/track/1/x", "args": (1.0, 2.0)},
        ],
        recent_midi_events=lambda: [
            {"age_s": 0.04, "patch_id": 3, "type": "control_change", "channel": 1, "number": 7, "value": 64},
        ],
    )
    rows = diag.collect_recent_io(p)
    joined = "\n".join(rows)
    assert "/track/1/x" in joined
    assert "patch=3" in joined
    assert "ch=1" in joined


# ---------------------------------------------------------------------------
# Bundle assembly + format
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("machine", "expected_arch", "expected_label"),
    [
        ("aarch64", "arm64", "arm64 (aarch64)"),
        ("x86_64", "amd64", "amd64 (x86_64)"),
        ("armv7l", "armhf", "armhf (armv7l)"),
        # macOS already reports the Debian label – no redundant parenthetical.
        ("arm64", "arm64", "arm64"),
        # Unmapped machine passes through verbatim, not "riscv64 (riscv64)".
        ("riscv64", "riscv64", "riscv64"),
    ],
)
def test_platform_label_maps_machine(monkeypatch, machine, expected_arch, expected_label) -> None:
    monkeypatch.setattr(platform, "machine", lambda: machine)
    assert diag._platform_arch() == expected_arch
    assert diag._platform_label() == expected_label


def test_collect_bundle_runs_with_no_providers() -> None:
    bundle = diag.collect_bundle()
    assert bundle.generated_at  # ISO timestamp
    assert bundle.host_label
    assert bundle.app_version == openfollow.__version__
    assert bundle.platform_label
    # All section lists are populated (each section's collector ran
    # to completion even without any provider wired).
    for _label, attr in diag._BUNDLE_SECTIONS:
        assert getattr(bundle, attr), f"section {attr} unexpectedly empty"


def test_collect_bundle_host_label_follows_a_hostname_change(monkeypatch, no_host_probes) -> None:
    """The station renames the host after startup. ``platform.node()`` is cached
    for the life of the process, so the bundle must read the name live."""
    monkeypatch.setattr(platform, "node", lambda: "before-rename")
    monkeypatch.setattr(diag, "full_hostname", lambda: "after-rename")
    bundle = diag.collect_bundle(budget_s=0.0)
    assert bundle.host_label.startswith("after-rename (")
    assert "before-rename" not in bundle.host_label

    monkeypatch.setattr(diag, "full_hostname", lambda: "renamed-again")
    bundle = diag.collect_bundle(budget_s=0.0)
    assert bundle.host_label.startswith("renamed-again (")
    assert "host: renamed-again (" in diag.format_bundle(bundle)


def test_format_bundle_emits_section_headers() -> None:
    bundle = diag.collect_bundle()
    text = diag.format_bundle(bundle)
    for label, _attr in diag._BUNDLE_SECTIONS:
        assert f"=== {label} ===" in text
    # UTF-8 round-trips cleanly.
    text.encode("utf-8")


def test_format_bundle_header_identifies_version_and_platform(monkeypatch) -> None:
    """A bundle must name the release it came from and the architecture it
    ran on, from the package metadata – not from a git checkout, which a
    ``.deb`` / image install doesn't have."""
    monkeypatch.setattr(openfollow, "__version__", "9.9.9")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    text = diag.format_bundle(diag.collect_bundle())
    header = text.splitlines()[:3]
    assert header[0] == "openfollow diagnostics bundle"
    assert header[1] == "version: 9.9.9"
    assert header[2] == "platform: arm64 (aarch64)"


_UNSUPPORTED = (
    "support: Unsupported platform: macOS on x86_64. OpenFollow is not developed to work on this platform and errors "
    "are expected. No support is provided. Never use this setup in a show!"
)


@pytest.mark.parametrize(
    ("support", "runtime_stats", "line"),
    [
        (PlatformSupport(True, "Raspberry Pi 5 Model B"), None, "support: supported (Raspberry Pi 5 Model B)"),
        (PlatformSupport(False, "macOS on x86_64"), None, _UNSUPPORTED),
        (PlatformSupport(False, "macOS on x86_64"), {"system": {"platform": {"warning": True}}}, _UNSUPPORTED),
        (
            PlatformSupport(False, "macOS on x86_64"),
            {"system": {"platform": {"warning": False}}},
            _UNSUPPORTED + " (warning hidden: developer mode)",
        ),
        (PlatformSupport(False, "macOS on x86_64"), {}, _UNSUPPORTED),
    ],
    ids=["supported", "no-stats", "shown", "developer-mode", "stats-without-platform"],
)
def test_format_bundle_header_says_whether_the_platform_is_supported(
    monkeypatch, support: PlatformSupport, runtime_stats: dict | None, line: str
) -> None:
    """Said even while developer mode hides the warning, so a bundle never hides what the station runs on."""
    monkeypatch.setattr(platform_support, "current", lambda: support)
    providers = diag.DiagnosticsProviders(runtime_stats=(lambda: runtime_stats) if runtime_stats is not None else None)
    header = diag.format_bundle(diag.collect_bundle(providers, budget_s=0.0)).splitlines()
    assert header[3] == line


def test_the_bundle_names_a_desktop_and_its_step(monkeypatch) -> None:
    support = PlatformSupport(False, "Debian GNU/Linux 13 (trixie) with a desktop", "LightDM")
    monkeypatch.setattr(platform_support, "current", lambda: support)
    assert diag.support_label(diag.DiagnosticsProviders()) == (
        "Unsupported platform: Debian GNU/Linux 13 (trixie) with a desktop. LightDM starts a desktop at boot, which "
        "can keep the Operator Screen off the display. Set the station to boot to the console over SSH and restart "
        "the station."
    )


def test_a_failing_stats_provider_still_names_the_platform(monkeypatch) -> None:
    monkeypatch.setattr(platform_support, "current", lambda: PlatformSupport(False, "macOS on x86_64"))

    def broken() -> dict:
        raise RuntimeError("stats down")

    assert diag.support_label(diag.DiagnosticsProviders(runtime_stats=broken)) == _UNSUPPORTED.removeprefix("support: ")


class _Unnamed(tzinfo):
    """An offset with no abbreviation, which ``timezone`` cannot express."""

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1)

    def tzname(self, dt: datetime | None) -> None:
        return None

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(0)


def _local(hours: float, abbrev: str | None) -> datetime:
    zone = timezone(timedelta(hours=hours), abbrev) if abbrev else _Unnamed()
    return datetime(2026, 9, 28, 17, 53, 2, tzinfo=zone)


def _link(tmp_path: Path, target: str) -> Path:
    link = tmp_path / "localtime"
    link.symlink_to(target)
    return link


@pytest.mark.parametrize(
    ("environ", "target", "local", "zone"),
    [
        ({}, "/usr/share/zoneinfo/Europe/London", _local(1, "BST"), "UTC+01:00 (Europe/London)"),
        ({}, "/var/db/timezone/zoneinfo/Europe/Berlin", _local(2, "CEST"), "UTC+02:00 (Europe/Berlin)"),
        ({}, "../usr/share/zoneinfo/Etc/UTC", _local(0, "UTC"), "UTC+00:00 (Etc/UTC)"),
        ({}, "/usr/share/zoneinfo/America/New_York", _local(-4, "EDT"), "UTC-04:00 (America/New_York)"),
        ({}, "/usr/share/zoneinfo/Asia/Kolkata", _local(5.5, "IST"), "UTC+05:30 (Asia/Kolkata)"),
        ({"TZ": "Europe/Berlin"}, "/usr/share/zoneinfo/Europe/London", _local(2, "CEST"), "UTC+02:00 (Europe/Berlin)"),
        ({"TZ": ":Europe/Berlin"}, None, _local(2, "CEST"), "UTC+02:00 (Europe/Berlin)"),
        ({"TZ": ""}, None, _local(1, "BST"), "UTC+01:00 (BST)"),
        ({}, None, _local(1, "BST"), "UTC+01:00 (BST)"),
        ({}, None, _local(1, None), "UTC+01:00"),
        ({}, "/somewhere/else", _local(1, "BST"), "UTC+01:00 (BST)"),
    ],
    ids=[
        "debian-link",
        "macos-link",
        "relative-link",
        "negative-offset",
        "half-hour-offset",
        "tz-outranks-the-link",
        "tz-with-colon",
        "empty-tz",
        "no-link-abbreviation",
        "nothing-but-the-offset",
        "link-outside-zoneinfo",
    ],
)
def test_station_zone_names_the_offset_and_the_zone(tmp_path, environ, target, local, zone) -> None:  # noqa: ANN001
    localtime = _link(tmp_path, target) if target else tmp_path / "missing"
    assert diag.station_zone(local, environ=environ, localtime=localtime) == zone


def test_station_zone_reads_a_copied_localtime_as_no_name(tmp_path) -> None:
    copied = tmp_path / "localtime"
    copied.write_bytes(b"TZif2")
    assert diag.station_zone(_local(1, "BST"), environ={}, localtime=copied) == "UTC+01:00 (BST)"


def test_format_bundle_header_says_which_zone_the_log_times_are_in(monkeypatch) -> None:
    seen: list[datetime] = []

    def zone(local: datetime, **_kw: object) -> str:
        seen.append(local)
        return "UTC+01:00 (Europe/London)"

    class _Ticking(datetime):
        """A second passes on every read, so a zone read apart from the stamp lands on another second."""

        calls = 0

        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            cls.calls += 1
            return datetime(2026, 9, 28, 16, 53, cls.calls, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(diag, "station_zone", zone)
    monkeypatch.setattr(diag, "datetime", _Ticking)
    bundle = diag.collect_bundle()
    header = diag.format_bundle(bundle).splitlines()[:6]
    assert header[4:] == [f"generated: {bundle.generated_at}", "log times: station time, UTC+01:00 (Europe/London)"]
    # Read at the moment the bundle is stamped, so the two lines describe one clock reading.
    (local,) = seen
    assert local.utcoffset() is not None
    assert local.astimezone(UTC).isoformat(timespec="seconds") == bundle.generated_at


# ---------------------------------------------------------------------------
# Bundle assembly – outer wall-clock budget
# ---------------------------------------------------------------------------


class _FrozenClock:
    """Stand-in for the module's ``time`` whose monotonic only moves when a
    test moves it, so a budget assertion measures the budget and not how long
    the real collectors happened to take on the runner.

    Patched onto ``diag.time``, which rebinds only this module's reference –
    patching ``time.monotonic`` itself would reach every other module in the
    process."""

    def __init__(self) -> None:
        self.now = 1000.0

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


@pytest.fixture()
def no_host_probes(monkeypatch):
    """Keep the real host probes out of the budget tests.

    They assert deadline arithmetic, so a collector's actual output buys
    nothing - while a bundle that shells out for real adds wall-clock and, on a
    probe that hits its cap, seconds of it. ``_run`` is the module's single
    subprocess boundary, the same seam ``tests/test_web_diagnostics_routes.py``
    stubs for the same reason."""
    monkeypatch.setattr(
        diag,
        "_run",
        lambda cmd, **_kw: (-1, f"[unavailable: {cmd[0] if cmd else '(empty)'} not found]"),
    )


def test_collect_bundle_skips_sections_reached_after_the_budget(monkeypatch, no_host_probes) -> None:
    """One section eating the budget truncates the bundle rather than
    stalling the download: the sections behind it are named as skipped."""
    clock = _FrozenClock()
    monkeypatch.setattr(diag, "time", clock)

    def slow_service(_providers):
        clock.advance(60.0)
        return ["  ran"]

    monkeypatch.setattr(diag, "collect_service", slow_service)
    bundle = diag.collect_bundle(budget_s=20.0)
    assert bundle.a_service == ["  ran"]
    for header, attr in diag._BUNDLE_SECTIONS[1:]:
        assert getattr(bundle, attr) == [f"  [skipped: {header} – bundle time budget (20s) exhausted]"]


def test_collect_bundle_spent_budget_still_renders_a_whole_bundle(no_host_probes) -> None:
    """A budget already gone when assembly starts yields a complete,
    readable bundle – header, every section heading, all skipped."""
    bundle = diag.collect_bundle(budget_s=0.0)
    text = diag.format_bundle(bundle)
    for header, attr in diag._BUNDLE_SECTIONS:
        assert getattr(bundle, attr) == [f"  [skipped: {header} – bundle time budget (0s) exhausted]"]
        assert f"=== {header} ===" in text
    assert f"version: {openfollow.__version__}" in text


def test_collect_bundle_reads_the_module_budget_at_call_time(monkeypatch, no_host_probes) -> None:
    """``budget_s=None`` resolves ``_BUNDLE_BUDGET_S`` in the body. Bound as a
    default argument it would freeze at import and ignore this patch."""
    monkeypatch.setattr(diag, "_BUNDLE_BUDGET_S", 0.0)
    bundle = diag.collect_bundle()
    assert bundle.a_service == ["  [skipped: A. Service / port – bundle time budget (0s) exhausted]"]


def test_collect_bundle_within_budget_skips_nothing(monkeypatch, no_host_probes) -> None:
    """A budget the assembly never spends leaves every section intact. The
    clock is frozen, so this asserts the deadline arithmetic rather than how
    fast the host's collectors ran."""
    monkeypatch.setattr(diag, "time", _FrozenClock())
    bundle = diag.collect_bundle()
    for _header, attr in diag._BUNDLE_SECTIONS:
        assert not any("bundle time budget" in line for line in getattr(bundle, attr))


def test_collect_bundle_clamps_the_log_tail_to_the_remaining_budget(monkeypatch, no_host_probes) -> None:
    """Section D's tail runs before its extract, so leaving it on the 5 s
    default would spend budget the deadline had already promised away."""
    clock = _FrozenClock()
    monkeypatch.setattr(diag, "time", clock)
    seen: dict[str, float] = {}

    def eat_budget(_providers):
        clock.advance(17.0)
        return ["  ran"]

    def fake_tail(ring, *, update_service_name=None, log_file=None, last_n=500, timeout_s=0.0):  # noqa: ARG001
        seen["timeout_s"] = timeout_s
        return "journalctl", []

    monkeypatch.setattr(diag, "collect_service", eat_budget)
    monkeypatch.setattr(diag, "collect_log_tail", fake_tail)
    diag.collect_bundle(log_ring=_seed_ring("r"), update_service_name="openfollow", budget_s=20.0)
    assert seen["timeout_s"] == 3.0


def test_collect_bundle_clamps_the_failure_extract_to_the_remaining_budget(monkeypatch, no_host_probes) -> None:
    """Section D's 24h journalctl scan has a 12 s cap of its own, long
    enough to overshoot a deadline with less than that left."""
    clock = _FrozenClock()
    monkeypatch.setattr(diag, "time", clock)
    seen: dict[str, float] = {}

    def eat_budget(_providers):
        clock.advance(10.0)
        return ["  ran"]

    def fake_failure(ring, *, update_service_name=None, log_file=None, since="-24h", last_n=1000, timeout_s=0.0):  # noqa: ARG001
        seen["timeout_s"] = timeout_s
        return "journalctl", []

    monkeypatch.setattr(diag, "collect_service", eat_budget)
    monkeypatch.setattr(diag, "collect_failure_extract", fake_failure)
    diag.collect_bundle(log_ring=_seed_ring("r"), update_service_name="openfollow", budget_s=20.0)
    assert seen["timeout_s"] == 10.0 < diag._FAILURE_EXTRACT_TIMEOUT_S


def test_collect_bundle_never_hands_a_section_a_negative_cap(monkeypatch, no_host_probes) -> None:
    """Section D's log tail runs before its failure extract, so the deadline
    can lapse between the check that admitted the section and the clamp. A
    negative cap would reach the operator as ``timed out after -2.1s``."""
    clock = _FrozenClock()
    monkeypatch.setattr(diag, "time", clock)
    seen: dict[str, float] = {}

    def slow_tail(ring, *, update_service_name=None, log_file=None, last_n=500, timeout_s=0.0):  # noqa: ARG001
        clock.advance(60.0)
        return "journalctl", []

    def fake_failure(ring, *, update_service_name=None, log_file=None, since="-24h", last_n=1000, timeout_s=-1.0):  # noqa: ARG001
        seen["timeout_s"] = timeout_s
        return "journalctl", []

    monkeypatch.setattr(diag, "collect_log_tail", slow_tail)
    monkeypatch.setattr(diag, "collect_failure_extract", fake_failure)
    diag.collect_bundle(log_ring=_seed_ring("r"), update_service_name="openfollow", budget_s=20.0)
    assert seen["timeout_s"] == 0.0


def test_collect_bundle_clamps_the_runtime_section_to_the_remaining_budget(monkeypatch, no_host_probes) -> None:
    """E1 issues up to five probes, so without a section budget its overshoot
    past the deadline would be five caps rather than one."""
    clock = _FrozenClock()
    monkeypatch.setattr(diag, "time", clock)
    seen: dict[str, float] = {}

    def eat_budget(_providers):
        clock.advance(14.0)
        return ["  ran"]

    def fake_runtime(repo_root=None, *, budget_s=0.0):  # noqa: ARG001
        seen["budget_s"] = budget_s
        return ["  x"]

    monkeypatch.setattr(diag, "collect_service", eat_budget)
    monkeypatch.setattr(diag, "collect_runtime_versions", fake_runtime)
    diag.collect_bundle(budget_s=20.0)
    assert seen["budget_s"] == 6.0 < diag._RUNTIME_SECTION_BUDGET_S


def test_collect_bundle_clamps_the_address_sources_to_the_remaining_budget(monkeypatch, no_host_probes) -> None:
    """E7 waits on the network backend; past the bundle's deadline it must not wait its full cap."""
    clock = _FrozenClock()
    monkeypatch.setattr(diag, "time", clock)
    seen: dict[str, float | None] = {}

    def eat_budget(_providers):
        clock.advance(18.0)
        return ["  ran"]

    def fake_interfaces(route_path=None, *, address_sources=None, timeout_s=None, labels=None):  # noqa: ARG001
        seen["timeout_s"] = timeout_s
        return ["  x"]

    monkeypatch.setattr(diag, "collect_service", eat_budget)
    monkeypatch.setattr(diag, "collect_network_interfaces", fake_interfaces)
    diag.collect_bundle(budget_s=20.0)
    assert seen["timeout_s"] == 2.0 < diag._ADDRESS_SOURCE_TIMEOUT_S


def test_collect_bundle_clamps_the_storage_section_to_the_remaining_budget(monkeypatch, no_host_probes) -> None:
    clock = _FrozenClock()
    monkeypatch.setattr(diag, "time", clock)
    seen: dict[str, float] = {}

    def eat_budget(_providers):
        clock.advance(12.0)
        return ["  ran"]

    def fake_storage(*, repo_root=None, extra_paths=None, budget_s=0.0):  # noqa: ARG001
        seen["budget_s"] = budget_s
        return ["  x"]

    monkeypatch.setattr(diag, "collect_service", eat_budget)
    monkeypatch.setattr(diag, "collect_storage_breakdown", fake_storage)
    diag.collect_bundle(budget_s=20.0)
    assert seen["budget_s"] == 8.0 < diag._STORAGE_SECTION_BUDGET_S


def test_collect_storage_breakdown_reports_the_budget_it_ran_under(monkeypatch) -> None:
    """The skipped-candidate line names the caller's budget, not the
    module default – otherwise a clamped run misreports its own limit."""
    monkeypatch.setattr(diag, "_storage_candidate_paths", lambda *_a: [("repo", Path("/tmp"))])
    rows = diag.collect_storage_breakdown(budget_s=0.0)
    assert any("storage-section time budget (0s) exhausted" in row for row in rows)


def test_collect_storage_breakdown_budgets_the_mount_table_too(monkeypatch) -> None:
    """A stale mount in the partition table is what this budget exists to
    survive, and its stat probe blocks for the full cap – so the mount walk
    has to sit inside the section deadline, not ahead of it."""
    import psutil

    monkeypatch.setattr(
        psutil,
        "disk_partitions",
        lambda all=False: [SimpleNamespace(mountpoint="/stale", fstype="nfs", device="srv:/x")],  # noqa: A002
    )
    called: list[str] = []
    monkeypatch.setattr(diag, "_partition_usage", lambda mp: called.append(mp) or "used")
    rows = diag.collect_storage_breakdown(budget_s=0.0)
    assert any("/stale" in row and "storage-section time budget (0s) exhausted" in row for row in rows)
    assert called == []


def test_collect_runtime_versions_stops_probing_when_its_budget_is_gone(monkeypatch) -> None:
    """E1 fires up to five probes; a spent budget caps each at zero rather
    than letting the section overshoot by five times the default."""
    seen: list[float] = []

    def fake_run(cmd, *, timeout_s=5.0, **_kw):  # noqa: ARG001
        seen.append(timeout_s)
        return -1, "[unavailable: x not found]"

    monkeypatch.setattr(diag, "_run", fake_run)
    diag.collect_runtime_versions(Path("/repo"), budget_s=0.0)
    assert seen and all(cap == 0.0 for cap in seen)


def test_collect_runtime_versions_default_budget_allows_the_full_cap(monkeypatch) -> None:
    seen: list[float] = []

    def fake_run(cmd, *, timeout_s=5.0, **_kw):  # noqa: ARG001
        seen.append(timeout_s)
        return 0, "ok"

    monkeypatch.setattr(diag, "_run", fake_run)
    diag.collect_runtime_versions(Path("/repo"))
    assert seen and all(cap == diag._DEFAULT_SUBPROCESS_TIMEOUT_S for cap in seen)


def test_collect_failure_extract_honours_a_timeout_override(monkeypatch) -> None:
    seen: dict[str, float] = {}

    def fake_run(cmd, *, timeout_s=5.0, **_kw):  # noqa: ARG001
        seen["timeout_s"] = timeout_s
        return 0, ""

    monkeypatch.setattr(diag, "_run", fake_run)
    diag.collect_failure_extract(None, update_service_name="openfollow", timeout_s=1.5)
    assert seen["timeout_s"] == 1.5


# ---------------------------------------------------------------------------
# On-disk writer + retention
# ---------------------------------------------------------------------------


def test_write_bundle_to_disk_round_trip(tmp_path) -> None:
    path = diag.write_bundle_to_disk(
        "hello",
        system_name="Rig One",
        root=tmp_path,
        retention=10,
    )
    assert path is not None
    assert path.exists()
    assert path.read_text() == "hello"
    assert re.fullmatch(r"ofdiag-Rig_One-\d{8}T\d{6}Z\.txt", path.name)


def test_write_bundle_to_disk_uses_the_timestamp_it_is_given(tmp_path) -> None:
    ts = datetime(2026, 9, 28, 10, 15, 0, tzinfo=UTC)
    path = diag.write_bundle_to_disk("x", system_name="rig", root=tmp_path, ts=ts)
    assert path is not None and path.name == diag.bundle_filename("rig", ts)


def test_write_bundle_to_disk_retention_prunes(tmp_path) -> None:
    base_ts = datetime(2026, 1, 1, tzinfo=UTC)
    # Pre-populate the dir with five "old" bundles for one system.
    for i in range(5):
        f = tmp_path / diag.bundle_filename(
            "rig",
            base_ts.replace(hour=i),
        )
        f.write_text(f"old{i}")
    # Write a new one at the latest timestamp; retention=3 should
    # leave the three most recent (2 old + 1 new) and unlink the rest.
    new = diag.write_bundle_to_disk(
        "new",
        system_name="rig",
        root=tmp_path,
        retention=3,
    )
    assert new is not None and new.exists()
    remaining = sorted(p.name for p in tmp_path.iterdir())
    assert len(remaining) == 3
    assert new.name in remaining


def test_retention_counts_every_station_name_newest_by_timestamp(tmp_path) -> None:
    """A renamed station's bundles are pruned too, oldest first by the time in
    the name: its old name sorts after the new one, so a sort by name would
    delete the bundle just written."""
    base_ts = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(4):
        (tmp_path / diag.bundle_filename("Zulu-Rig", base_ts.replace(hour=i))).write_text("old")
    new = diag.write_bundle_to_disk("new", system_name="Alpha", root=tmp_path, retention=2, ts=base_ts.replace(day=2))
    assert new is not None
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [new.name, diag.bundle_filename("Zulu-Rig", base_ts.replace(hour=3))]
    )


def test_retention_leaves_every_other_file_alone(tmp_path) -> None:
    """Bundles in the earlier ``openfollow-diagnostics-…`` shape, or anything else
    in the directory, are neither counted nor pruned, so a new bundle survives
    its own prune."""
    others = [f"openfollow-diagnostics-rig-2026010{i}T000000Z-0.4.3-arm64.txt" for i in range(1, 10)]
    others += ["openfollow-diagnostics-rig-20251231T000000Z-0.4.3-arm64.txt", "notes.txt", "ofdiag-rig-latest.txt"]
    for name in others:
        (tmp_path / name).write_text("keep")
    new = diag.write_bundle_to_disk("new", system_name="rig", root=tmp_path, retention=1)
    assert new is not None and new.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([*others, new.name])


def test_write_bundle_to_disk_failure_returns_none(monkeypatch, tmp_path) -> None:
    def boom(*_a, **_kw):
        raise OSError("readonly")

    monkeypatch.setattr(Path, "write_text", boom)
    out = diag.write_bundle_to_disk("x", system_name="rig", root=tmp_path)
    assert out is None


def test_sanitise_name_replaces_unsafe_chars() -> None:
    assert diag._sanitise_name("rig 1/2") == "rig_1_2"
    # Empty / all-stripped → fallback.
    assert diag._sanitise_name("///") == "openfollow"


def test_default_disk_root_falls_back_to_home(monkeypatch, tmp_path) -> None:
    # /var/log/openfollow doesn't exist or isn't writable on dev hosts;
    # default_disk_root should pick the per-user fallback.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("pathlib.Path.home", lambda: Path(str(tmp_path)))
    monkeypatch.setattr(diag.os, "access", lambda *a, **kw: False)
    root = diag.default_disk_root()
    assert root == Path(str(tmp_path)) / ".openfollow" / "diagnostics"


def test_bundle_filename_shape() -> None:
    ts = datetime(2026, 5, 7, 12, 34, 56, tzinfo=UTC)
    assert diag.bundle_filename("Rig One", ts) == "ofdiag-Rig_One-20260507T123456Z.txt"


# ---------------------------------------------------------------------------
# Branch coverage – fallback / edge paths the happy-path tests above don't
# exercise. Each test below targets one specific code branch.
# ---------------------------------------------------------------------------


def test_collect_discovery_renders_empty_ip_list_when_no_non_loopback(monkeypatch) -> None:
    """The local-IP enumeration fallback path: every interface is
    127.x. The bundle still renders rather than emitting nothing."""
    import psutil

    class _Loop:
        family = diag.socket.AF_INET
        address = "127.0.0.1"

    monkeypatch.setattr(psutil, "net_if_addrs", lambda: {"lo0": [_Loop()]})
    rows = diag.collect_discovery(diag.DiagnosticsProviders())
    joined = "\n".join(rows)
    assert "[unavailable: no non-loopback IPv4 found]" in joined


def test_collect_discovery_recovers_from_psutil_exception(monkeypatch) -> None:
    import psutil

    def boom():
        raise OSError("no nics")

    monkeypatch.setattr(psutil, "net_if_addrs", boom)
    rows = diag.collect_discovery(diag.DiagnosticsProviders())
    joined = "\n".join(rows)
    assert "[unavailable:" in joined


def test_collect_config_handles_provider_exception() -> None:
    def boom() -> str:
        raise RuntimeError("config gone")

    p = diag.DiagnosticsProviders(config_redacted_toml=boom)
    rows = diag.collect_config(p)
    assert any("[unavailable:" in r for r in rows)


def test_collect_recent_failures_empty_tracebacks_dict() -> None:
    p = diag.DiagnosticsProviders(worker_thread_tracebacks=lambda: {})
    rows = diag.collect_recent_failures(p, lambda: ("test", []))
    assert any("none recorded since process start" in r for r in rows)


def test_safe_version_renders_not_installed_for_missing_distribution() -> None:
    # ``not-a-real-distribution-name-xyz`` is reliably absent.
    assert diag._safe_version("not-a-real-distribution-name-xyz") == "[not installed]"


def test_collect_runtime_versions_marks_dirty_working_tree(tmp_path, monkeypatch) -> None:
    # First call returns HEAD sha, second returns branch, third returns
    # non-empty status (= dirty). Sequencing the responses by command.
    seen: list[list[str]] = []

    def fake_run(cmd, *, timeout_s=5.0):  # noqa: ARG001
        seen.append(cmd)
        if "rev-parse" in cmd and "HEAD" in cmd:
            return 0, "abcdef0"
        if "abbrev-ref" in cmd:
            return 0, "feat/x"
        if "status" in cmd:
            return 0, " M openfollow/foo.py"
        if "gst-launch-1.0" in cmd[0]:
            return 0, "gst-launch-1.0 version 1.28.0"
        if "pkg-config" in cmd[0]:
            return 0, "3.24.50"
        return -1, "[unavailable]"

    monkeypatch.setattr(diag, "_run", fake_run)
    rows = diag.collect_runtime_versions(repo_root=tmp_path)
    joined = "\n".join(rows)
    assert "Working tree                 dirty" in joined


def test_collect_runtime_versions_marks_clean_working_tree(tmp_path, monkeypatch) -> None:
    def fake_run(cmd, *, timeout_s=5.0):  # noqa: ARG001
        if "status" in cmd:
            return 0, ""
        return 0, "ok"

    monkeypatch.setattr(diag, "_run", fake_run)
    rows = diag.collect_runtime_versions(repo_root=tmp_path)
    assert any("Working tree                 clean" in r for r in rows)


def test_collect_detection_stack_handles_onnx_provider_failure(monkeypatch) -> None:
    """If onnxruntime imports but ``get_available_providers`` raises
    (older release / broken install), the section reports the failure
    without dragging the rest of the bundle down."""
    if not diag.importlib.util.find_spec("onnxruntime"):
        pytest.skip("onnxruntime not installed in this environment")

    real_import = diag.importlib.import_module

    def fake_import(name):
        mod = real_import(name)
        if name == "onnxruntime":

            class _Stub:
                @staticmethod
                def get_available_providers():
                    raise RuntimeError("ort broken")

            return _Stub
        return mod

    monkeypatch.setattr(diag.importlib, "import_module", fake_import)
    rows = diag.collect_detection_stack()
    joined = "\n".join(rows)
    assert "onnxruntime providers        [unavailable:" in joined


def test_collect_os_renders_linux_branch(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    fake_release = tmp_path / "os-release"
    fake_release.write_text(
        '# distro file\nNAME="Test Linux"\nVERSION="1.0"\n',
    )

    real_read = Path.read_text

    def patched_read(self, *a, **kw):
        if str(self) == "/etc/os-release":
            return fake_release.read_text(*a, **kw)
        return real_read(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", patched_read)
    rows = diag.collect_os()
    joined = "\n".join(rows)
    assert 'NAME="Test Linux"' in joined


def test_collect_os_handles_linux_missing_os_release(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")

    def boom(*a, **kw):
        raise FileNotFoundError(2, "no such file")

    monkeypatch.setattr(Path, "read_text", boom)
    rows = diag.collect_os()
    assert any("/etc/os-release" in r for r in rows)


def _lacking(monkeypatch: pytest.MonkeyPatch, *, nmcli: bool, webkit: bool) -> None:
    from openfollow import optional_packages

    monkeypatch.setattr(optional_packages, "_has_command", lambda name: nmcli or name != "nmcli")
    monkeypatch.setattr(optional_packages, "_webkit_available", lambda: webkit)


@pytest.mark.parametrize(
    ("nmcli", "webkit", "writable", "rows"),
    [
        (
            False,
            False,
            False,
            [
                "  optional packages            NetworkManager missing (network page read only)",
                "                               WebKit missing (Open Web UI unavailable)",
            ],
        ),
        (False, True, True, ["  optional packages            none missing"]),
        (True, False, False, ["  optional packages            WebKit missing (Open Web UI unavailable)"]),
        (False, True, None, ["  optional packages            none missing"]),
    ],
    ids=["both", "dhcpcd-writes", "webkit", "no-backend"],
)
def test_e3_names_the_optional_packages_a_station_lacks(
    monkeypatch: pytest.MonkeyPatch, nmcli: bool, webkit: bool, writable: bool | None, rows: list[str]
) -> None:
    _lacking(monkeypatch, nmcli=nmcli, webkit=webkit)
    p = diag.DiagnosticsProviders(network_writable=lambda: writable)
    assert diag.collect_optional_packages(p, platform_name="linux") == rows


def test_e3_says_when_the_network_backend_could_not_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _lacking(monkeypatch, nmcli=False, webkit=True)

    def boom() -> bool:
        raise RuntimeError("backend gone")

    rows = diag.collect_optional_packages(diag.DiagnosticsProviders(network_writable=boom), platform_name="linux")
    assert rows == [
        "  optional packages            none missing",
        "                               [unavailable: network_writable: RuntimeError('backend gone')]",
    ]


def test_e3_without_a_backend_provider_names_no_networkmanager_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    _lacking(monkeypatch, nmcli=False, webkit=True)
    assert diag.collect_optional_packages(diag.DiagnosticsProviders(), platform_name="linux") == [
        "  optional packages            none missing"
    ]


def test_e3_lists_no_optional_packages_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    _lacking(monkeypatch, nmcli=False, webkit=False)
    p = diag.DiagnosticsProviders(network_writable=lambda: False)
    assert diag.collect_optional_packages(p, platform_name="darwin") == []


def test_the_bundle_appends_the_optional_packages_to_e3(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "collect_optional_packages", lambda p: ["  optional packages            marker"])
    bundle = diag.collect_bundle()
    assert bundle.e3_os[-1] == "  optional packages            marker"


@pytest.mark.parametrize(
    ("reading", "writable"), [({"writable": True}, True), ({"writable": False}, False), (None, None)]
)
def test_the_bundle_reads_network_writability_from_the_backend(reading: dict | None, writable: bool | None) -> None:
    from openfollow.web.routes import _build_diagnostics_providers

    server = _io_server(get_network_config=lambda: reading)
    providers = _build_diagnostics_providers(server, SimpleNamespace(web_port=8080))
    assert providers.network_writable is not None
    assert providers.network_writable() is writable


def test_collect_os_handles_macos_sw_vers_failure(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (1, "[unavailable]"))
    rows = diag.collect_os()
    assert any("sw_vers" in r and "[unavailable]" in r for r in rows)


def test_collect_os_renders_macos_sw_vers_success(monkeypatch) -> None:
    """``sw_vers`` succeeds – the per-line indented-append branch
    runs (covers the for/append loop above the failure fallthrough).
    Linux CI hits the ``elif sysname == "Darwin"`` arm via this
    monkeypatch even though the host itself isn't Darwin."""
    monkeypatch.setattr(diag.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        diag,
        "_run",
        lambda *a, **kw: (0, "ProductName:\tmacOS\nProductVersion:\t15.7.4"),
    )
    rows = diag.collect_os()
    joined = "\n".join(rows)
    assert "ProductName:\tmacOS" in joined
    assert "ProductVersion:\t15.7.4" in joined


def test_collect_usb_devices_macos_parses_json(monkeypatch) -> None:
    """``system_profiler -json`` succeeds with a real-shaped tree –
    the recursive walker collects each leaf into a ``UsbDevice``."""
    fake_json = (
        '{"SPUSBDataType": [{"_name": "USB 3.1 Bus", "_items": ['
        '{"_name": "MIDI Mix", "vendor_id": "0x09e8", "product_id": "0x0031",'
        ' "manufacturer": "AKAI Pro", "device_speed": "full_speed"}]}]}'
    )
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (0, fake_json))
    devices = diag.collect_usb_devices_macos()
    assert len(devices) == 1
    assert devices[0].name == "MIDI Mix"
    assert devices[0].vid == "09e8"
    assert devices[0].pid == "0031"
    assert devices[0].speed == "12 Mb/s"


def test_collect_usb_dispatches_to_macos_branch(monkeypatch) -> None:
    """The dispatch line ``devices = collect_usb_devices_macos()``
    runs only when ``platform.system() == "Darwin"``. CI hosts may
    be Linux; force Darwin and stub the macOS collector to confirm
    the branch resolves."""
    monkeypatch.setattr(diag.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        diag,
        "collect_usb_devices_macos",
        lambda: [diag.UsbDevice(vid="abcd", pid="1234", name="MIDI Mix")],
    )
    p = diag.DiagnosticsProviders(
        midi_port_names=lambda: ["MIDI Mix"],
        gamepad_runtime=lambda: [],
        camera_names=lambda: [],
    )
    rows = diag.collect_usb(p)
    joined = "\n".join(rows)
    assert "MIDI: MIDI Mix" in joined


def _linux_usb(monkeypatch, devices: list[diag.UsbDevice]) -> None:  # noqa: ANN001
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    monkeypatch.setattr(diag, "collect_usb_devices_linux", lambda: devices)


def _mouse3d_stats(**block: Any) -> dict[str, Any]:
    return {"mouse3d": block}


def test_collect_usb_matches_3d_mice_from_runtime_stats_and_storage_from_the_listing(monkeypatch) -> None:
    _linux_usb(monkeypatch, [_PUCK_USB, _STICK_USB])
    p = diag.DiagnosticsProviders(
        runtime_stats=lambda: _mouse3d_stats(
            enabled=True, devices=[{"usb_id": "046d:c626", "product_name": "SpaceNavigator", "state": "open"}]
        ),
        removable_media=lambda: [_part("sda2", "sda")],
    )
    out = diag.collect_usb(p)
    assert _cell(out, "046d:c626") == "3D mouse: SpaceNavigator"
    assert _cell(out, "0781:5581") == "storage: writable"
    assert not any("3D mouse status" in r or "storage listing" in r for r in out)


def test_collect_usb_takes_a_disabled_3d_mouse_as_nothing_to_match(monkeypatch) -> None:
    _linux_usb(monkeypatch, [_PUCK_USB])
    p = diag.DiagnosticsProviders(runtime_stats=lambda: _mouse3d_stats(enabled=False), removable_media=list)
    out = diag.collect_usb(p)
    assert _cell(out, "046d:c626").startswith("?  endpoint device")
    assert not any("3D mouse status" in r for r in out)


def _raise() -> Any:
    raise RuntimeError("boom")


@pytest.mark.parametrize(
    ("providers", "notes", "sentinels"),
    [
        ({}, "3D mouse status not available, storage listing not available", 0),
        ({"runtime_stats": dict, "removable_media": list}, "3D mouse status not available", 0),
        (
            {"runtime_stats": _raise, "removable_media": _raise},
            "3D mouse status not available, storage listing not available",
            2,
        ),
    ],
    ids=["not-wired", "no-3d-mouse-block", "providers-raise"],
)
def test_collect_usb_notes_what_it_could_not_check(monkeypatch, providers: dict, notes: str, sentinels: int) -> None:
    _linux_usb(monkeypatch, [_PUCK_USB, _STICK_USB])
    out = diag.collect_usb(diag.DiagnosticsProviders(**providers))
    unwired = "MIDI subsystem not available, gamepad subsystem not available, camera subsystem not available"
    assert f"  [note: visibility column degraded – {unwired}, {notes}]" in out
    assert sum("[unavailable:" in r for r in out) == sentinels


def test_cpu_brand_linux_proc_cpuinfo(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda self, *a, **kw: (
            "processor\t: 0\nmodel name\t: Test CPU @ 1 GHz\n" if str(self) == "/proc/cpuinfo" else ""
        ),
    )
    assert diag._cpu_brand() == "Test CPU @ 1 GHz"


def test_cpu_brand_linux_no_model_name_field(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda self, *a, **kw: "processor\t: 0\n" if str(self) == "/proc/cpuinfo" else "",
    )
    assert diag._cpu_brand() == "[unavailable]"


def test_cpu_brand_linux_oserror(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")

    def boom(self, *a, **kw):
        raise PermissionError("cpuinfo")

    monkeypatch.setattr(Path, "read_text", boom)
    assert diag._cpu_brand() == "[unavailable]"


def test_cpu_brand_unsupported_platform(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "OS/2")
    assert diag._cpu_brand() == "[unavailable: unsupported platform]"


def test_cpu_brand_macos_sysctl_failure(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (1, "boom"))
    assert diag._cpu_brand() == "[unavailable]"


def test_collect_cpu_handles_no_freq(monkeypatch) -> None:
    import psutil

    monkeypatch.setattr(psutil, "cpu_freq", lambda: None)
    rows = diag.collect_cpu()
    assert any("frequency                    [unavailable]" in r for r in rows)


def test_collect_cpu_handles_freq_raises(monkeypatch) -> None:
    import psutil

    def boom():
        raise NotImplementedError("no cpu_freq on this kernel")

    monkeypatch.setattr(psutil, "cpu_freq", boom)
    rows = diag.collect_cpu()
    assert any("frequency                    [unavailable]" in r for r in rows)


def test_collect_cpu_handles_percpu_raises(monkeypatch) -> None:
    import psutil

    def boom(*a, **kw):
        raise OSError("perf counter")

    monkeypatch.setattr(psutil, "cpu_percent", boom)
    rows = diag.collect_cpu()
    assert "  per-core %                   [unavailable: OSError('perf counter')]" in rows


def test_collect_cpu_per_core_row_is_a_single_percent_in_the_value_column(monkeypatch) -> None:
    import psutil

    monkeypatch.setattr(psutil, "cpu_percent", lambda *a, **kw: [33.3, 50.0])
    rows = diag.collect_cpu()
    assert "  per-core % (200 ms)           33.3  50.0" in rows
    # Values start where every other row's value does.
    assert rows[-1].index("33.3") - 1 == rows[0].index(str(psutil.cpu_count()))


def test_collect_memory_disk_handles_disk_oserror(monkeypatch) -> None:
    import psutil

    real = psutil.disk_usage

    def selective(path):
        if path == "/nope":
            raise OSError(2, "no such fs")
        return real(path)

    monkeypatch.setattr(psutil, "disk_usage", selective)
    rows = diag.collect_memory_disk(extra_paths=[Path("/nope")])
    assert any("/nope" in r and "[unavailable" in r for r in rows)


def test_collect_memory_disk_appends_inode_row(monkeypatch) -> None:
    # Stub the inode helper so this integration test is deterministic and
    # doesn't depend on the host root filesystem reporting inodes – the
    # helper's own behaviour is covered by the dedicated unit tests below.
    monkeypatch.setattr(diag, "_inode_usage_row", lambda p: f"  inodes {p} STUB")
    rows = diag.collect_memory_disk(extra_paths=[Path("/")])
    joined = "\n".join(rows)
    assert "inodes / STUB" in joined


def test_inode_usage_row_formats_from_statvfs(monkeypatch) -> None:
    # Stub statvfs to a small fake struct so the formatting is fully
    # deterministic (and the test runs even where ``os.statvfs`` is absent).
    import os

    class _Stat:
        f_files = 1000
        f_ffree = 400  # 600 allocated
        f_favail = 300  # available to a non-root process

    monkeypatch.setattr(os, "statvfs", lambda _p: _Stat(), raising=False)
    row = diag._inode_usage_row("/data")
    assert row is not None
    # used = f_files - f_ffree = 600; avail = f_favail = 300;
    # pct = (f_files - f_favail) / f_files = 70%
    assert "inodes /data" in row
    assert "used=600" in row
    assert "avail=300" in row
    assert "(70%)" in row


def test_inode_usage_row_none_when_statvfs_missing(monkeypatch) -> None:
    # On a platform without ``os.statvfs`` (Windows) the helper returns
    # ``None`` rather than raising. Patched on the helper in isolation so
    # psutil.disk_usage (which shares os.statvfs) isn't disturbed.
    import os

    monkeypatch.delattr(os, "statvfs", raising=False)
    assert diag._inode_usage_row("/") is None


def test_inode_usage_row_none_when_statvfs_raises(monkeypatch) -> None:
    import os

    def _boom(_p):
        raise OSError("statvfs failed")

    monkeypatch.setattr(os, "statvfs", _boom, raising=False)
    assert diag._inode_usage_row("/") is None


def test_inode_usage_row_none_when_no_inodes(monkeypatch) -> None:
    # Some virtual / network filesystems report ``f_files == 0``; the
    # helper suppresses the row rather than dividing by zero.
    import os

    class _FakeStat:
        f_files = 0
        f_ffree = 0

    monkeypatch.setattr(os, "statvfs", lambda _p: _FakeStat(), raising=False)
    assert diag._inode_usage_row("/") is None


def test_collect_memory_disk_omits_inode_row_when_none(monkeypatch) -> None:
    # When the inode helper yields ``None``, the disk line still renders
    # and no inode line is appended.
    monkeypatch.setattr(diag, "_inode_usage_row", lambda _p: None)
    rows = diag.collect_memory_disk(extra_paths=[Path("/")])
    joined = "\n".join(rows)
    assert "disk /" in joined
    assert "inodes /" not in joined


# ---------------------------------------------------------------------------
# E5b. Storage breakdown
# ---------------------------------------------------------------------------


def test_collect_storage_breakdown_lists_mounts(monkeypatch) -> None:
    # Stub du so the mount-table + header rendering is exercised without
    # sizing the host's caches (slow / non-deterministic). The real du path
    # is covered by ``test_du_kib_sizes_real_directory``.
    monkeypatch.setattr(diag, "_du_kib", lambda *a, **kw: 4096)
    rows = diag.collect_storage_breakdown()
    joined = "\n".join(rows)
    assert "Mounted filesystems:" in joined
    assert "Largest known directories" in joined
    # The root filesystem is mounted on every host the bundle runs on.
    assert any("/" in r for r in rows)


def test_collect_storage_breakdown_sizes_extra_path(monkeypatch, tmp_path) -> None:
    # An existing candidate path is rendered with a GB figure + its path,
    # sorted into the "largest known directories" view. ``_du_kib`` is
    # stubbed so the test is deterministic and doesn't size host caches.
    monkeypatch.setattr(diag, "_du_kib", lambda *a, **kw: 1_500_000)
    rows = diag.collect_storage_breakdown(extra_paths=[tmp_path])
    joined = "\n".join(rows)
    assert str(tmp_path) in joined
    assert "GB" in joined


def test_collect_storage_breakdown_includes_repo_root(monkeypatch, tmp_path) -> None:
    # ``repo_root`` adds the checkout to the sized candidates.
    monkeypatch.setattr(diag, "_du_kib", lambda *a, **kw: 4096)
    rows = diag.collect_storage_breakdown(repo_root=tmp_path)
    joined = "\n".join(rows)
    assert "OpenFollow checkout" in joined


def test_collect_storage_breakdown_skips_when_du_missing(monkeypatch, tmp_path) -> None:
    # When ``du`` can't run, the present-but-unsizable path degrades to a
    # "[skipped: …]" line rather than crashing or being silently dropped.
    monkeypatch.setattr(diag.shutil, "which", lambda _name: None)
    rows = diag.collect_storage_breakdown(extra_paths=[tmp_path])
    joined = "\n".join(rows)
    assert str(tmp_path) in joined
    assert "[skipped:" in joined


def test_collect_storage_breakdown_caps_total_du_time(monkeypatch, tmp_path) -> None:
    """A shared deadline bounds the *total* du time: once one candidate has
    spent it, the remaining ones are listed as budget-exhausted rather than
    each adding another bounded du to the synchronous bundle."""
    import psutil

    clock = _FrozenClock()
    monkeypatch.setattr(diag, "time", clock)
    monkeypatch.setattr(psutil, "disk_partitions", lambda all=False: [])  # noqa: A002
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    monkeypatch.setattr(diag, "_storage_candidate_paths", lambda *_a: [("first", first), ("second", second)])
    sized: list[Path] = []

    def slow_du(path, *, timeout_s):  # noqa: ARG001
        sized.append(path)
        clock.advance(diag._STORAGE_SECTION_BUDGET_S + 1.0)
        return 4096

    monkeypatch.setattr(diag, "_du_kib", slow_du)
    joined = "\n".join(diag.collect_storage_breakdown())
    assert sized == [first]
    assert "second" in joined
    assert "storage-section time budget" in joined
    assert "exhausted" in joined


def test_collect_storage_breakdown_handles_partitions_error(monkeypatch) -> None:
    import psutil

    def _boom(all=False):
        raise RuntimeError("boom")

    monkeypatch.setattr(psutil, "disk_partitions", _boom)
    monkeypatch.setattr(diag, "_du_kib", lambda *a, **kw: 4096)
    rows = diag.collect_storage_breakdown()
    joined = "\n".join(rows)
    # Never raises – partition failure renders as an unavailable line and
    # the directory-sizing half of the section still runs.
    assert "[unavailable: disk_partitions" in joined
    assert "Largest known directories" in joined


def test_collect_storage_breakdown_partition_usage_error(monkeypatch) -> None:
    # A partition whose usage probe fails renders an "[unavailable]" cell
    # in the mount table rather than taking the section down.
    import collections

    import psutil

    Part = collections.namedtuple("Part", "device mountpoint fstype opts")
    fake = Part("/dev/fake", "/fakemnt", "ext4", "")
    monkeypatch.setattr(psutil, "disk_partitions", lambda all=False: [fake])
    real_usage = psutil.disk_usage

    def _usage(path):
        if path == "/fakemnt":
            raise OSError(2, "gone")
        return real_usage(path)

    monkeypatch.setattr(psutil, "disk_usage", _usage)
    monkeypatch.setattr(diag, "_du_kib", lambda *a, **kw: 4096)
    rows = diag.collect_storage_breakdown()
    joined = "\n".join(rows)
    assert "/fakemnt" in joined
    assert "[unavailable:" in joined


def test_du_kib_sizes_real_directory(tmp_path) -> None:
    # The one test that exercises the real ``du`` subprocess + KiB parse,
    # scoped to a single tiny directory so it stays fast/deterministic –
    # the collect_storage_breakdown tests stub ``_du_kib`` to avoid sizing
    # the host's caches.
    (tmp_path / "blob.bin").write_bytes(b"\0" * 8192)
    kib = diag._du_kib(tmp_path, timeout_s=10.0)
    assert kib is not None
    assert kib > 0


def test_du_kib_returns_none_on_unparseable_output(monkeypatch) -> None:
    # ``du`` succeeding but emitting a non-numeric first token (locale /
    # busybox quirk) yields ``None`` rather than crashing the section.
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (0, "notanumber\t/x"))
    assert diag._du_kib(Path("/x"), timeout_s=1.0) is None


def test_du_kib_parses_total_despite_nonzero_exit(monkeypatch) -> None:
    # ``du`` exits non-zero because an empty sub-dir was unreadable (apt's
    # ``archives/partial``) but still printed a valid total to stdout – the
    # section must report the size, not ``[skipped]``.
    monkeypatch.setattr(
        diag,
        "_run",
        lambda *a, **kw: (1, "208\t/var/cache/apt/archives"),
    )
    assert diag._du_kib(Path("/var/cache/apt/archives"), timeout_s=1.0) == 208


def test_collect_storage_breakdown_handles_exists_oserror(monkeypatch) -> None:
    # A candidate whose ``.exists()`` raises a *fast* OSError (e.g. permission
    # denied on a parent) is treated as absent and skipped – distinct from a
    # true hang. The section still renders and does NOT mislabel it as a timeout.
    def _boom(self) -> bool:
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "exists", _boom)
    rows = diag.collect_storage_breakdown(extra_paths=[Path("/x")])
    joined = "\n".join(rows)
    assert "Largest known directories" in joined
    assert "stat timed out" not in joined


def test_collect_storage_breakdown_exists_timeout_is_surfaced(monkeypatch) -> None:
    # #614 review: a true exists() hang (None from the bounded probe) IS surfaced
    # as a stat-timeout – distinct from the fast-OSError "absent" case above.
    monkeypatch.setattr(diag, "_bounded_probe", lambda fn, t, default: default)
    rows = diag.collect_storage_breakdown(extra_paths=[Path("/hung")])
    assert "stat timed out (stale mount?)" in "\n".join(rows)


def test_bounded_probe_fails_fast_when_inflight_cap_reached(monkeypatch) -> None:
    # #614 review: once the in-flight cap is hit (probes orphaned on a hung
    # mount), a new probe fails fast without spawning another thread.
    monkeypatch.setattr(diag, "_stat_probe_sem", threading.BoundedSemaphore(1))
    diag._stat_probe_sem.acquire()  # simulate one orphaned probe holding the cap
    ran: list[int] = []
    assert diag._bounded_probe(lambda: ran.append(1) or "x", 1.0, "default") == "default"
    assert ran == []  # fn never ran – no thread spawned


def test_bounded_probe_releases_permit_on_thread_start_failure(monkeypatch) -> None:
    # #614 review: a thread that can't start must release its permit so the cap
    # isn't permanently reduced.
    sem = threading.BoundedSemaphore(1)
    monkeypatch.setattr(diag, "_stat_probe_sem", sem)

    class _BadThread:
        def __init__(self, *a, **kw) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("cannot start thread")

    monkeypatch.setattr(diag.threading, "Thread", _BadThread)
    assert diag._bounded_probe(lambda: "x", 1.0, "default") == "default"
    # Permit was released, not leaked: it's available again.
    assert sem.acquire(blocking=False) is True


def test_bounded_probe_returns_fn_result() -> None:
    assert diag._bounded_probe(lambda: "ok", 1.0, "default") == "ok"


def test_bounded_probe_swallows_exception_returns_default() -> None:
    def _raise() -> str:
        raise RuntimeError("boom")

    assert diag._bounded_probe(_raise, 1.0, "default") == "default"


def test_bounded_probe_returns_timeout_value_on_hang() -> None:
    # #559: a probe that blocks (like os.stat on a stale mount) is abandoned and
    # the timeout value returned – the request thread doesn't wedge.
    ev = threading.Event()
    try:
        assert diag._bounded_probe(ev.wait, 0.05, "TIMED_OUT") == "TIMED_OUT"
    finally:
        ev.set()  # release the abandoned daemon thread


def test_collect_memory_disk_skips_inode_when_disk_probe_times_out(monkeypatch) -> None:
    # #559: a hung disk_usage degrades to the timeout sentinel, and the inode
    # statvfs on the same stale mount is skipped (not re-hung).
    monkeypatch.setattr(diag, "_bounded_probe", lambda fn, t, default: default)
    rows = diag.collect_memory_disk(extra_paths=[Path("/stale")])
    joined = "\n".join(rows)
    assert "stat timed out (stale mount?)" in joined
    assert "inodes" not in joined


def test_collect_storage_breakdown_budget_exhausted_after_exists(monkeypatch) -> None:
    """exists() succeeds but a stale mount ate the budget during that very
    probe – the candidate is reported as budget-exhausted and du never runs."""
    import psutil

    clock = _FrozenClock()
    monkeypatch.setattr(diag, "time", clock)
    monkeypatch.setattr(psutil, "disk_partitions", lambda all=False: [])  # noqa: A002

    def exists_but_spends_the_budget(fn, timeout_s, default):  # noqa: ARG001
        clock.advance(diag._STORAGE_SECTION_BUDGET_S + 1.0)
        return True

    monkeypatch.setattr(diag, "_bounded_probe", exists_but_spends_the_budget)
    monkeypatch.setattr(diag, "_du_kib", lambda *a, **kw: pytest.fail("du must not run when budget is gone"))
    rows = diag.collect_storage_breakdown(extra_paths=[Path("/exists")])
    assert "exhausted" in "\n".join(rows)


def test_collect_system_health_with_temperatures(monkeypatch) -> None:
    """When ``sensors_temperatures`` actually returns values (Linux
    Pi case), the rows render per-zone."""
    from collections import namedtuple

    import psutil

    Temp = namedtuple("Temp", ["label", "current", "high", "critical"])
    monkeypatch.setattr(
        psutil,
        "sensors_temperatures",
        lambda: {"cpu_thermal": [Temp(label="cpu", current=42.5, high=80, critical=90)]},
        raising=False,
    )
    rows = diag.collect_system_health()
    joined = "\n".join(rows)
    assert "cpu=42.5°C" in joined


def test_system_health_unlabelled_sensors_read_as_readings(monkeypatch) -> None:
    """A Pi reports one unlabelled entry per chip, so the chip name in the
    brackets is the only name there is. Standing an "n/a" where the label
    would go reads as a failed lookup beside a perfectly good temperature."""
    from collections import namedtuple

    import psutil

    Temp = namedtuple("Temp", ["label", "current", "high", "critical"])
    Fan = namedtuple("Fan", ["label", "current"])
    monkeypatch.setattr(
        psutil,
        "sensors_temperatures",
        lambda: {"cpu_thermal": [Temp(label="", current=63.4, high=110, critical=110)]},
        raising=False,
    )
    monkeypatch.setattr(psutil, "sensors_fans", lambda: {"pwmfan": [Fan(label="", current=5711)]}, raising=False)
    rows = diag.collect_system_health()
    joined = "\n".join(rows)

    assert "n/a" not in joined
    assert any(r.startswith("  temp[cpu_thermal]") and r.rstrip().endswith("63.4\u00b0C") for r in rows)
    assert any(r.startswith("  fans[pwmfan]") and r.rstrip().endswith("5711 rpm") for r in rows)


def test_system_health_keeps_a_label_where_the_chip_reports_one(monkeypatch) -> None:
    """Multi-core x86 chips label each reading, and those names distinguish
    entries the chip name cannot - dropping them unconditionally would merge
    several readings into one indistinguishable list."""
    from collections import namedtuple

    import psutil

    Temp = namedtuple("Temp", ["label", "current", "high", "critical"])
    monkeypatch.setattr(
        psutil,
        "sensors_temperatures",
        lambda: {
            "coretemp": [
                Temp(label="Core 0", current=42.5, high=80, critical=90),
                Temp(label="Core 1", current=44.0, high=80, critical=90),
            ]
        },
        raising=False,
    )
    rows = diag.collect_system_health()
    line = next(r for r in rows if r.startswith("  temp[coretemp]"))

    assert "Core 0=42.5\u00b0C" in line
    assert "Core 1=44.0\u00b0C" in line


def test_collect_system_health_temperatures_empty(monkeypatch) -> None:
    """``sensors_temperatures()`` returning an empty dict (Linux
    container / VM with no sensor exposure) and the macOS no-attr
    path both funnel through the same ``[unavailable: not exposed
    by this OS]`` row. Force the empty arm explicitly so CI on both
    platforms covers it (without the mock, Linux runners with real
    sensors hit the populated branch and leave the empty arm cold)."""
    import psutil

    monkeypatch.setattr(psutil, "sensors_temperatures", lambda: {}, raising=False)
    rows = diag.collect_system_health()
    assert any("temperatures" in r and "not exposed by this OS" in r for r in rows)


def test_collect_system_health_temperatures_raises(monkeypatch) -> None:
    import psutil

    def boom():
        raise OSError("perm denied")

    monkeypatch.setattr(psutil, "sensors_temperatures", boom, raising=False)
    rows = diag.collect_system_health()
    assert any("temperatures" in r and "[unavailable:" in r for r in rows)


def test_collect_system_health_with_fans(monkeypatch) -> None:
    from collections import namedtuple

    import psutil

    Fan = namedtuple("Fan", ["label", "current"])
    monkeypatch.setattr(
        psutil,
        "sensors_fans",
        lambda: {"acpi": [Fan(label="cpu_fan", current=2400)]},
        raising=False,
    )
    rows = diag.collect_system_health()
    assert any("cpu_fan=2400 rpm" in r for r in rows)


def test_collect_system_health_fans_empty(monkeypatch) -> None:
    """``sensors_fans()`` returning an empty dict (host with no fan
    sensors exposed) funnels through the ``[unavailable: not exposed]``
    row. Force the empty arm explicitly so a host *with* real fans
    (e.g. a Pi) still covers it – without the mock those runners hit the
    populated branch and leave the empty arm cold."""
    import psutil

    monkeypatch.setattr(psutil, "sensors_fans", lambda: {}, raising=False)
    rows = diag.collect_system_health()
    assert any(r.startswith("  fans") and "not exposed" in r for r in rows)


def test_collect_system_health_fans_raises(monkeypatch) -> None:
    import psutil

    def boom():
        raise OSError()

    monkeypatch.setattr(psutil, "sensors_fans", boom, raising=False)
    rows = diag.collect_system_health()
    assert any(r.startswith("  fans") and "[unavailable:" in r for r in rows)


def test_collect_system_health_with_battery(monkeypatch) -> None:
    from collections import namedtuple

    import psutil

    Bat = namedtuple("Bat", ["percent", "secsleft", "power_plugged"])
    monkeypatch.setattr(
        psutil,
        "sensors_battery",
        lambda: Bat(percent=42, secsleft=3600, power_plugged=False),
        raising=False,
    )
    rows = diag.collect_system_health()
    assert any("42% on battery" in r for r in rows)


def test_collect_system_health_battery_raises(monkeypatch) -> None:
    import psutil

    def boom():
        raise OSError()

    monkeypatch.setattr(psutil, "sensors_battery", boom, raising=False)
    rows = diag.collect_system_health()
    assert any(r.startswith("  battery") and "[unavailable:" in r for r in rows)


def test_collect_network_interfaces_handles_stats_exception(monkeypatch) -> None:
    import psutil

    def boom():
        raise OSError("no nic stats")

    monkeypatch.setattr(psutil, "net_if_stats", boom)
    rows = diag.collect_network_interfaces()
    assert any("[unavailable: net_if_stats" in r for r in rows)


def test_collect_usb_unsupported_platform(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "OS/2")
    rows = diag.collect_usb(diag.DiagnosticsProviders())
    assert any("USB enumeration not implemented for OS/2" in r for r in rows)


def test_collect_usb_no_devices_returns_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        diag,
        "collect_usb_devices_linux",
        lambda **kw: [],
    )
    rows = diag.collect_usb(diag.DiagnosticsProviders())
    joined = "\n".join(rows)
    assert "no USB devices enumerated" in joined
    # Linux-specific hint mentions sysfs.
    assert "/sys/bus/usb/devices" in joined


def test_collect_usb_failed_listing_macos_mentions_system_profiler(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(diag, "collect_usb_devices_macos", lambda: None)
    rows = diag.collect_usb(diag.DiagnosticsProviders())
    assert rows == ["  [unavailable: system_profiler failed, or listed USB in a form this bundle cannot read]"]


def test_collect_usb_empty_listing_macos_says_none_attached(monkeypatch) -> None:
    """A Mac with nothing plugged in lists no device: that is an answer, not a failure."""
    monkeypatch.setattr(diag.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (0, '{"SPUSBDataType": [], "SPUSBHostDataType": []}'))
    assert diag.collect_usb(diag.DiagnosticsProviders()) == ["  none attached"]


def test_collect_usb_with_subsystem_providers(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        diag,
        "collect_usb_devices_linux",
        lambda **kw: [diag.UsbDevice(vid="abcd", pid="1234", name="MIDI Mix")],
    )
    p = diag.DiagnosticsProviders(
        midi_port_names=lambda: ["MIDI Mix"],
        gamepad_runtime=lambda: [],
        camera_names=lambda: [],
    )
    rows = diag.collect_usb(p)
    joined = "\n".join(rows)
    assert "MIDI: MIDI Mix" in joined


def test_collect_usb_matches_a_pad_from_the_gamepad_runtime_snapshot(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    monkeypatch.setattr(diag, "collect_usb_devices_linux", lambda **kw: [_PRO2_USB])
    p = diag.DiagnosticsProviders(gamepad_runtime=lambda: [{"name": "Generic X-Box pad", "guid": _PRO2_GUID}])
    joined = "\n".join(diag.collect_usb(p))
    assert "gamepad: Generic X-Box pad" in joined
    assert "gamepad subsystem not available" not in joined


def test_collect_usb_provider_failures_degrade_visibility(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        diag,
        "collect_usb_devices_linux",
        lambda **kw: [diag.UsbDevice(vid="abcd", pid="1234", name="MIDI Mix")],
    )

    def boom() -> Any:
        raise RuntimeError("backend gone")

    p = diag.DiagnosticsProviders(
        midi_port_names=boom,
        gamepad_runtime=boom,
        camera_names=boom,
    )
    rows = diag.collect_usb(p)
    joined = "\n".join(rows)
    # Visibility column degrades to ``–`` and the footer notes the
    # missing subsystems (the existing render_usb_table behaviour).
    assert "MIDI subsystem not available" in joined
    assert "gamepad subsystem not available" in joined
    # Provider-error sentinel is preserved alongside the footer so
    # the operator can tell a crashing backend apart from "feature
    # not configured" – the previous version discarded ``err``.
    assert "[unavailable: midi_port_names:" in joined
    assert "[unavailable: gamepad_runtime:" in joined
    assert "[unavailable: camera_names:" in joined


def test_collect_usb_with_partial_subsystem_providers(monkeypatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        diag,
        "collect_usb_devices_linux",
        lambda **kw: [diag.UsbDevice(vid="abcd", pid="1234", name="(unknown)")],
    )
    # Each provider's own ``is not None`` branch needs coverage on
    # both True and False sides; iterate so the False side fires
    # for each provider in turn (single set / others unset).
    for kwargs in (
        {"midi_port_names": lambda: []},
        {"gamepad_runtime": lambda: []},
        {"camera_names": lambda: []},
    ):
        p = diag.DiagnosticsProviders(**kwargs)
        rows = diag.collect_usb(p)
        joined = "\n".join(rows)
        # render_usb_table footer mentions the unwired subsystems –
        # exact list depends on which one is set, so just check the
        # general "visibility column degraded" marker is present.
        assert "visibility column degraded" in joined


def test_render_usb_table_camera_match() -> None:
    devices = [
        diag.UsbDevice(
            vid="046d",
            pid="0892",
            name="Logitech HD Pro Webcam C920",
            manufacturer="Logitech",
        ),
    ]
    out = diag.render_usb_table(
        devices,
        midi_ports=[],
        gamepads=[],
        cameras=["Logitech HD Pro Webcam C920"],
    )
    assert any("camera: Logitech" in r for r in out)


def test_collect_usb_devices_linux_skips_interface_entries(tmp_path) -> None:
    iface = tmp_path / "1-1:1.0"  # interface, must skip
    iface.mkdir()
    (iface / "idVendor").write_text("dead")
    (iface / "idProduct").write_text("beef")
    devices = diag.collect_usb_devices_linux(sysfs_root=tmp_path)
    assert devices == []


def test_collect_usb_devices_linux_skips_devices_with_no_id(tmp_path) -> None:
    bus = tmp_path / "1-1"
    bus.mkdir()
    # No idVendor, no idProduct files
    devices = diag.collect_usb_devices_linux(sysfs_root=tmp_path)
    assert devices == []


def test_collect_usb_devices_linux_handles_non_numeric_speed(tmp_path) -> None:
    bus = tmp_path / "1-1"
    bus.mkdir()
    (bus / "idVendor").write_text("dead")
    (bus / "idProduct").write_text("beef")
    (bus / "speed").write_text("super-speed")  # not a number
    devices = diag.collect_usb_devices_linux(sysfs_root=tmp_path)
    assert devices[0].speed == "super-speed"


def test_collect_usb_devices_linux_speed_missing(tmp_path) -> None:
    bus = tmp_path / "1-1"
    bus.mkdir()
    (bus / "idVendor").write_text("dead")
    (bus / "idProduct").write_text("beef")
    devices = diag.collect_usb_devices_linux(sysfs_root=tmp_path)
    assert devices[0].speed == "?"


def test_read_sysfs_oserror_returns_empty(tmp_path) -> None:
    # The directory exists but the attribute file doesn't.
    assert diag._read_sysfs(tmp_path, "no_such_attr") == ""


def test_collect_recent_io_provider_raises_osc(monkeypatch) -> None:
    def boom():
        raise RuntimeError("ring corrupt")

    p = diag.DiagnosticsProviders(recent_osc_sends=boom)
    rows = diag.collect_recent_io(p)
    joined = "\n".join(rows)
    assert "[unavailable" in joined


def test_collect_recent_io_provider_raises_midi(monkeypatch) -> None:
    def boom():
        raise RuntimeError("ring corrupt")

    p = diag.DiagnosticsProviders(recent_midi_events=boom)
    rows = diag.collect_recent_io(p)
    joined = "\n".join(rows)
    assert "[unavailable" in joined


def test_collect_recent_io_empty_records_branch() -> None:
    p = diag.DiagnosticsProviders(
        recent_osc_sends=lambda: [],
        recent_midi_events=lambda: [],
    )
    rows = diag.collect_recent_io(p)
    joined = "\n".join(rows)
    assert "no events recorded" in joined


def test_collect_log_tail_journalctl_returns_empty(monkeypatch) -> None:
    monkeypatch.setattr(diag, "_run", lambda *a, **kw: (0, ""))
    src, lines = diag.collect_log_tail(
        _seed_ring("ringline"),
        update_service_name="openfollow",
    )
    assert "in-memory ring buffer (journalctl unavailable)" in src
    assert lines == ["ringline"]


def test_default_disk_root_uses_var_log_when_writable(monkeypatch) -> None:
    monkeypatch.setattr(Path, "exists", lambda self: str(self) == "/var/log/openfollow")
    monkeypatch.setattr(diag.os, "access", lambda path, mode: True)
    assert diag.default_disk_root() == Path("/var/log/openfollow")


def test_write_bundle_to_disk_handles_mkdir_failure(monkeypatch, tmp_path) -> None:
    def boom(self, *a, **kw):
        raise PermissionError("readonly")

    monkeypatch.setattr(Path, "mkdir", boom)
    out = diag.write_bundle_to_disk(
        "x",
        system_name="rig",
        root=tmp_path / "nope",
    )
    assert out is None


def test_prune_old_bundles_handles_iterdir_oserror(monkeypatch, tmp_path) -> None:
    def boom(self):
        raise OSError("denied")

    monkeypatch.setattr(Path, "iterdir", boom)
    diag._prune_old_bundles(tmp_path, 3)  # must not raise


def test_prune_old_bundles_handles_unlink_oserror(monkeypatch, tmp_path) -> None:
    base_ts = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(3):
        (tmp_path / diag.bundle_filename("rig", base_ts.replace(hour=i))).write_text("x")

    def boom(self, *a, **kw):
        raise PermissionError("readonly")

    monkeypatch.setattr(Path, "unlink", boom)
    # Must not raise even though every unlink fails.
    diag._prune_old_bundles(tmp_path, 0)
    assert len(list(tmp_path.iterdir())) == 3  # unlinks all swallowed


def test_prune_old_bundles_negative_retention_clamped_to_zero(tmp_path) -> None:
    base_ts = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(2):
        (tmp_path / diag.bundle_filename("rig", base_ts.replace(hour=i))).write_text("x")
    diag._prune_old_bundles(tmp_path, -5)
    assert list(tmp_path.iterdir()) == []  # retention < 0 clamped to 0


# --- Branch-coverage filler tests --------------------------------------------


def test_collect_service_minimal_providers_skips_optional_rows() -> None:
    p = diag.DiagnosticsProviders(
        web_port_configured=lambda: 80,
        web_port_display=lambda: 80,
    )
    rows = diag.collect_service(p)
    joined = "\n".join(rows)
    assert "Process uptime" not in joined
    assert "Process PID" not in joined
    assert "Restarts" not in joined


def test_collect_service_no_display_provider_skips_display_row() -> None:
    p = diag.DiagnosticsProviders(web_port_configured=lambda: 80)
    rows = diag.collect_service(p)
    joined = "\n".join(rows)
    assert "Configured web_port:        80" in joined
    assert "Actual display_port" not in joined


def test_collect_discovery_only_sender_provider() -> None:
    p = diag.DiagnosticsProviders(
        beacon_sender_health=lambda: {"alive": True},
    )
    rows = diag.collect_discovery(p)
    joined = "\n".join(rows)
    assert "Beacon sender" in joined
    assert "Beacon receiver" not in joined


def test_collect_discovery_only_receiver_provider() -> None:
    p = diag.DiagnosticsProviders(
        beacon_receiver_health=lambda: {"alive": True},
    )
    rows = diag.collect_discovery(p)
    joined = "\n".join(rows)
    assert "Beacon receiver" in joined
    assert "Beacon sender" not in joined


def test_collect_discovery_no_peer_or_iface_providers() -> None:
    p = diag.DiagnosticsProviders(
        beacon_sender_health=lambda: {"alive": True},
        beacon_receiver_health=lambda: {"alive": True},
    )
    rows = diag.collect_discovery(p)
    joined = "\n".join(rows)
    assert "Known peers" not in joined
    assert "Multicast iface_ip" not in joined


def test_collect_config_no_diff_provider_skips_diff_section() -> None:
    p = diag.DiagnosticsProviders(
        config_redacted_toml=lambda: 'web_pin = "***"',
    )
    rows = diag.collect_config(p)
    joined = "\n".join(rows)
    assert "Diff vs defaults" not in joined


def test_collect_detection_stack_no_onnxruntime(monkeypatch) -> None:
    """When onnxruntime isn't importable the providers list block
    must not run."""
    real_find_spec = diag.importlib.util.find_spec

    def selective(name):
        if name == "onnxruntime":
            return None
        return real_find_spec(name)

    monkeypatch.setattr(diag.importlib.util, "find_spec", selective)
    rows = diag.collect_detection_stack()
    joined = "\n".join(rows)
    assert "onnxruntime providers" not in joined


def test_collect_detection_stack_missing_distribution_reports_not_installed(monkeypatch) -> None:
    """PackageNotFoundError reports [not installed] even if import resolves via sibling."""
    monkeypatch.setattr(
        diag.importlib.metadata,
        "version",
        lambda _name: (_ for _ in ()).throw(diag.importlib.metadata.PackageNotFoundError()),
    )
    monkeypatch.setattr(diag.importlib.util, "find_spec", lambda _n: None)
    for module in ("onnxruntime", "mediapipe", "cv2"):
        monkeypatch.setitem(sys.modules, module, None)
    rows = diag.collect_detection_stack()
    assert rows[:4] == [f"  {dist:<29}[not installed]" for dist, _m in diag._DETECTION_DISTRIBUTIONS]
    assert not any("importable (" in r or "no package metadata" in r for r in rows)


def test_collect_detection_stack_names_the_modules_a_frozen_app_loaded(monkeypatch) -> None:
    """The bundle has no dist metadata, and cannot say which opencv build ``cv2`` is: one row per module."""
    _no_dist(monkeypatch)
    monkeypatch.setattr(diag.importlib.util, "find_spec", lambda _n: None)
    _fake_module(monkeypatch, "cv2", __version__="4.10.0")
    _fake_module(monkeypatch, "onnxruntime", __version__="1.20.1")
    monkeypatch.setitem(sys.modules, "mediapipe", None)
    monkeypatch.setattr(diag, "_collect_detection_models", lambda _p: [])
    assert diag.collect_detection_stack() == [
        f"  {'onnxruntime':<29}[no package metadata]",
        f"  {'mediapipe':<29}[not installed]",
        f"  {'opencv-python':<29}[no package metadata]",
        f"  {'opencv-python-headless':<29}[no package metadata]",
        f"  {'onnxruntime':<29}importable (1.20.1)",
        f"  {'cv2':<29}importable (4.10.0)",
    ]


def test_collect_detection_stack_names_no_module_its_distribution_already_reports(monkeypatch) -> None:
    versions = {"opencv-python": "4.9.0"}

    def _version(name: str) -> str:
        if name in versions:
            return versions[name]
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(diag.importlib.metadata, "version", _version)
    monkeypatch.setattr(diag.importlib.util, "find_spec", lambda _n: None)
    _fake_module(monkeypatch, "cv2", __version__="4.9.0")
    for module in ("onnxruntime", "mediapipe"):
        monkeypatch.setitem(sys.modules, module, None)
    rows = diag.collect_detection_stack()
    assert f"  {'opencv-python':<29}installed (4.9.0)" in rows
    assert not any("importable (" in r or "no package metadata" in r for r in rows)


def test_collect_os_unsupported_platform(monkeypatch) -> None:
    """Neither Linux nor Darwin – the function still returns the
    base platform.* rows without crashing."""
    monkeypatch.setattr(diag.platform, "system", lambda: "OS/2")
    rows = diag.collect_os()
    joined = "\n".join(rows)
    assert "system                       OS/2" in joined
    # No distro-specific rows added on the unsupported branch.
    assert "/etc/os-release" not in joined
    assert "sw_vers" not in joined


def test_collect_system_health_battery_none(monkeypatch) -> None:
    """Hosts without a battery (Pi, desktop) report
    ``[not applicable: no battery]`` – covers the
    ``bat is None`` arm."""
    import psutil

    monkeypatch.setattr(psutil, "sensors_battery", lambda: None, raising=False)
    rows = diag.collect_system_health()
    assert any("[not applicable: no battery]" in r for r in rows)


def test_render_usb_table_endpoint_with_no_subsystems_at_all() -> None:
    """When *every* subsystem index is missing (None), endpoint
    devices should not be flagged as "?  endpoint device" – that
    indicator is only meaningful when at least one subsystem
    actually claimed something. Covers the ``any_index`` False
    branch."""
    devices = [
        diag.UsbDevice(vid="1234", pid="5678", name="Some Device", is_hub=False),
    ]
    out = diag.render_usb_table(
        devices,
        midi_ports=None,
        gamepads=None,
        cameras=None,
    )
    joined = "\n".join(out)
    assert "?  endpoint device" not in joined
    assert "–" in joined


def test_render_usb_table_handles_partial_subsystems() -> None:
    devices = [
        diag.UsbDevice(
            vid="1234",
            pid="5678",
            name="Mystery Device",
            is_hub=False,
        ),
    ]
    out = diag.render_usb_table(
        devices,
        midi_ports=["MIDI Mix"],
        gamepads=None,
        cameras=None,
    )
    joined = "\n".join(out)
    assert "?  endpoint device" in joined


def test_render_usb_table_camera_loop_skips_non_matching_first(monkeypatch) -> None:
    """The visibility cross-reference iterates ``cameras`` until it
    finds a match. Covers the "non-matching first entry, matching
    second" branch that the simpler camera test never exercises."""
    devices = [
        diag.UsbDevice(
            vid="046d",
            pid="0892",
            name="Logitech HD Pro Webcam C920",
            manufacturer="Logitech",
        ),
    ]
    out = diag.render_usb_table(
        devices,
        midi_ports=[],
        gamepads=[],
        cameras=["NotThisCamera", "Logitech HD Pro Webcam C920"],
    )
    assert any("camera: Logitech HD Pro Webcam C920" in r for r in out)


# ---------------------------------------------------------------------------
# Device permissions
# ---------------------------------------------------------------------------


@pytest.fixture()
def linux_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")


@pytest.mark.usefixtures("linux_host")
def test_collect_device_permissions_no_provider_says_not_applicable() -> None:
    rows = diag.collect_device_permissions(diag.DiagnosticsProviders())
    assert rows == ["  [not applicable: privilege broker not wired]"]


@pytest.mark.usefixtures("linux_host")
def test_collect_device_permissions_empty_states_branch() -> None:
    """Provider returns an empty dict – no capabilities reported.
    Surfaces a clear sentinel so the bundle reader doesn't see a
    blank section."""
    p = diag.DiagnosticsProviders(privilege_states=lambda: {})
    rows = diag.collect_device_permissions(p)
    assert rows == ["  [no capabilities reported]"]


@pytest.mark.usefixtures("linux_host")
def test_collect_device_permissions_renders_summary_and_sorted_rows() -> None:
    """Happy path: mixed states render the summary line + one row per
    capability sorted alphabetically (deterministic diff in the
    bundle), with the longest name driving column alignment."""
    p = diag.DiagnosticsProviders(
        privilege_states=lambda: {
            "z.last": "needs_password",
            "a.first": "passwordless",
            "m.middle": "unavailable",
        },
    )
    rows = diag.collect_device_permissions(p)
    joined = "\n".join(rows)
    # Summary line counts: 1 passwordless, 1 needs_password, 1 unavailable.
    assert "  summary:           1 passwordless, 1 needs password, 1 unavailable" in joined
    # Sorted order: a.first first, m.middle second, z.last last.
    a_idx = next(i for i, r in enumerate(rows) if "a.first" in r)
    m_idx = next(i for i, r in enumerate(rows) if "m.middle" in r)
    z_idx = next(i for i, r in enumerate(rows) if "z.last" in r)
    assert a_idx < m_idx < z_idx


@pytest.mark.usefixtures("linux_host")
def test_collect_device_permissions_provider_exception_surfaces_sentinel() -> None:
    """Misbehaving provider folds into the same ``[unavailable: …]``
    sentinel format every other diagnostics collector uses, so the
    bundle stays readable even with a partially-broken runtime."""

    def boom() -> dict[str, str]:
        raise RuntimeError("broker offline")

    p = diag.DiagnosticsProviders(privilege_states=boom)
    rows = diag.collect_device_permissions(p)
    assert len(rows) == 1
    assert "[unavailable:" in rows[0]
    assert "privilege_states" in rows[0]


@pytest.mark.usefixtures("linux_host")
def test_collect_device_permissions_ignores_unknown_state_strings() -> None:
    p = diag.DiagnosticsProviders(
        privilege_states=lambda: {
            "service.restart": "passwordless",
            "future.cap": "experimental",  # unknown to the counts dict
        },
    )
    rows = diag.collect_device_permissions(p)
    joined = "\n".join(rows)
    # The "experimental" value is reported as-is on its row.
    assert "future.cap" in joined
    assert "experimental" in joined
    # Counts ignored the unknown value (only the passwordless one
    # counted toward the summary line).
    assert "1 passwordless" in joined
    assert "0 needs password" in joined
    assert "0 unavailable" in joined


def test_diagnostics_bundle_includes_g_permissions_section(monkeypatch) -> None:
    """End-to-end: ``collect_bundle`` packs the new ``g_permissions``
    field, and ``format_bundle`` renders it with the new section
    heading so support-ticket consumers can search for the
    capability state without knowing the field name."""
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    p = diag.DiagnosticsProviders(
        privilege_states=lambda: {"service.restart": "passwordless"},
    )
    bundle = diag.collect_bundle(providers=p)
    assert bundle.g_permissions
    text = diag.format_bundle(bundle)
    assert "G. Device permissions" in text
    assert "service.restart" in text


# --------------------------------------------------------------------------- #
# Section E9 – gamepad controllers (live SDL view)
# --------------------------------------------------------------------------- #


def _pad(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "index": 0,
        "name": "GameSir-G7 SE",
        "guid": "g7se-guid",
        "backend": "sdl2_controller",
        "num_axes": 6,
        "num_buttons": 15,
        "num_hats": 1,
        "is_game_controller": True,
        "matches_calibration": True,
        "calibration_stored": True,
    }
    base.update(overrides)
    return base


def test_collect_gamepad_runtime_not_wired() -> None:
    rows = diag.collect_gamepad_runtime(diag.DiagnosticsProviders())
    assert rows == ["  [not applicable: gamepad provider not wired]"]


def test_collect_gamepad_runtime_no_controllers() -> None:
    p = diag.DiagnosticsProviders(gamepad_runtime=lambda: [])
    assert diag.collect_gamepad_runtime(p) == ["  [no controllers connected]"]


def test_collect_gamepad_runtime_provider_raises() -> None:
    def boom() -> list[dict[str, Any]]:
        raise RuntimeError("kaboom")

    rows = diag.collect_gamepad_runtime(diag.DiagnosticsProviders(gamepad_runtime=boom))
    assert len(rows) == 1
    assert "unavailable: gamepad_runtime" in rows[0]
    assert "kaboom" in rows[0]


def test_collect_gamepad_runtime_xinput_match() -> None:
    p = diag.DiagnosticsProviders(gamepad_runtime=lambda: [_pad()])
    joined = "\n".join(diag.collect_gamepad_runtime(p))
    assert "[instance 0] GameSir-G7 SE" in joined
    assert "guid:    g7se-guid" in joined
    assert "X-input (SDL game controller – preferred)" in joined
    assert "axes=6 buttons=15 hats=1" in joined
    assert "calibration: matches saved mapping" in joined


@pytest.mark.parametrize(
    ("key", "shown"), [("usb:platform/xhci-hcd.1:1", "usb:platform/xhci-hcd.1:1"), (None, "(none)")]
)
def test_collect_gamepad_runtime_names_the_socket(key: str | None, shown: str) -> None:
    p = diag.DiagnosticsProviders(gamepad_runtime=lambda: [dict(_pad(), port_key=key)])
    assert f"      port:    {shown}" in diag.collect_gamepad_runtime(p)


def test_collect_gamepad_runtime_labels_the_key_as_an_instance_not_a_slot() -> None:
    # A reconnected pad keeps a growing SDL instance id; the bundle must not
    # present it as though it were the pad's slot.
    p = diag.DiagnosticsProviders(gamepad_runtime=lambda: [_pad(index=3)])
    first_row = diag.collect_gamepad_runtime(p)[0]
    assert first_row == "  [instance 3] GameSir-G7 SE"


def test_collect_gamepad_runtime_raw_backend_and_mismatch() -> None:
    pad = _pad(
        backend="joystick",
        is_game_controller=False,
        matches_calibration=False,
    )
    joined = "\n".join(
        diag.collect_gamepad_runtime(
            diag.DiagnosticsProviders(
                gamepad_runtime=lambda: [pad],
            )
        )
    )
    assert "raw-joystick fallback – NOT recognised as X-input" in joined
    assert "*** MISMATCH" in joined
    assert "re-run the" in joined


def test_collect_gamepad_runtime_no_calibration_and_unnamed() -> None:
    pad = _pad(name="", guid="", calibration_stored=False, matches_calibration=True)
    joined = "\n".join(
        diag.collect_gamepad_runtime(
            diag.DiagnosticsProviders(
                gamepad_runtime=lambda: [pad],
            )
        )
    )
    assert "(unnamed)" in joined
    assert "guid:    (none)" in joined
    assert "calibration: none saved (using SDL defaults)" in joined


def test_diagnostics_bundle_includes_e9_gamepad_section() -> None:
    """End-to-end: ``collect_bundle`` packs ``e9_gamepad`` and
    ``format_bundle`` renders the new heading."""
    p = diag.DiagnosticsProviders(gamepad_runtime=lambda: [_pad()])
    bundle = diag.collect_bundle(providers=p)
    assert bundle.e9_gamepad
    text = diag.format_bundle(bundle)
    assert "E9. Gamepad controllers" in text
    assert "GameSir-G7 SE" in text


# ---------------------------------------------------------------------------
# Route-layer wiring: _build_diagnostics_providers
# ---------------------------------------------------------------------------


def _io_server(**overrides: Any) -> Any:
    """Minimal fake ``ConfigWebServer`` exposing only what
    ``_build_diagnostics_providers`` reads at construction time."""
    base = {
        "gamepad_runtime_provider": lambda: [{"name": "8BitDo Pro 2"}, {"name": "nanoKONTROL2"}],
        "recent_osc_sends_provider": lambda: [{"address": "/x"}],
        "osc_listener_status_provider": lambda: {
            "port": 8765,
            "multicast_group": "",
            "multicast_joined": False,
            "allowed_sender_ips": [],
        },
        "recent_midi_events_provider": lambda: [{"type": "note_on"}],
        "midi_port_names_provider": lambda: ["nanoKONTROL2"],
        "camera_names_provider": lambda: ["USB Capture HDMI"],
        "media_scan_provider": lambda: [],
        "get_privilege_capability_states": lambda: {},
        "crash_restarts_provider": lambda: 0,
        "online_sync_status_provider": lambda: {},
        "get_runtime_stats": lambda: {},
        "get_detection_install_status": lambda: {},
        "network_planes_provider": lambda: [],
        "read_address_sources": lambda: [],
    }
    base.update(overrides)
    return SimpleNamespace(**base)


# ``worker_thread_tracebacks`` has no recorder behind it: nothing in the
# runtime captures a thread's last traceback, so the builder leaves it unwired
# and the collector renders its "[not applicable]" sentinel. Every other
# declared provider must be passed.
_PROVIDERS_UNWIRED_BY_DESIGN = {"worker_thread_tracebacks"}


def test_build_diagnostics_providers_passes_every_declared_provider() -> None:
    """A provider the builder forgets is dark code: the collector for it ships,
    renders nothing, and no test notices. Four shipped that way (restart count,
    config diff, detection install job, runtime stats), so the wiring is pinned
    as a set rather than one assertion per field, which only covers the ones
    somebody remembered to assert."""
    import dataclasses

    from openfollow.web.routes import _build_diagnostics_providers

    providers = _build_diagnostics_providers(_io_server(), SimpleNamespace(web_port=8080))
    unwired = {f.name for f in dataclasses.fields(providers) if getattr(providers, f.name) is None}
    assert unwired == _PROVIDERS_UNWIRED_BY_DESIGN


@pytest.mark.parametrize(
    ("down", "expected"),
    [(True, "192.0.2.10 (Station default interface down)"), (False, "192.0.2.10")],
    ids=["outage", "healthy"],
)
def test_the_bundle_names_station_default_when_its_interface_is_down(down: bool, expected: str) -> None:
    """The address keeps its last good value through an outage; the bundle says whose interface is down."""
    from openfollow.web.routes import _build_diagnostics_providers

    server = _io_server(local_ip="192.0.2.10", station_interface_down=down)
    providers = _build_diagnostics_providers(server, SimpleNamespace(web_port=8080))
    assert providers.iface_ip is not None
    assert providers.iface_ip() == expected


def test_the_bundle_lists_each_peer_with_the_psn_axes_and_group_its_beacon_named() -> None:
    from openfollow.web.discovery import PeerInfo
    from openfollow.web.routes import _build_diagnostics_providers

    peer = PeerInfo(
        name="Truss",
        ip="192.0.2.9",
        web_port=80,
        version="0.0.0",
        last_seen=0.0,
        psn_axes="X,Z,-Y",
        psn_group="236.10.10.20",
    )
    providers = _build_diagnostics_providers(_io_server(get_peers=lambda: [peer]), SimpleNamespace(web_port=8080))
    assert providers.known_peers is not None
    [listed] = providers.known_peers()
    assert (listed["name"], listed["psn_axes"], listed["psn_group"]) == ("Truss", "X,Z,-Y", "236.10.10.20")


def test_the_bundle_carries_the_calibration_marks_with_where_they_were_solved() -> None:
    import tomllib

    from openfollow.configuration import AppConfig, CalibrationMarkConfig
    from openfollow.web.routes import _build_diagnostics_providers

    cfg = AppConfig()
    cfg.camera.calibration_mode = "advanced"
    cfg.camera.calibration_marks = [
        CalibrationMarkConfig(id=1, name="USR", kind="known", x=-5.0, y=6.0, z=0.0, pin=[0.81, 0.94]),
        CalibrationMarkConfig(id=2, name="USL", kind="known", x=5.0, y=6.0, z=0.0),
        CalibrationMarkConfig(
            id=3,
            kind="triangulated",
            from_a=1,
            from_b=2,
            distance_a=8.078,
            distance_b=3.905,
            z=0.0,
            pin=[0.6, 0.35],
            position=[2.5, 9.0, 0.0],
        ),
    ]
    providers = _build_diagnostics_providers(_io_server(), cfg)
    assert providers.config_redacted_toml is not None
    dumped = tomllib.loads(providers.config_redacted_toml())
    assert dumped["camera"]["calibration_mode"] == "advanced"
    assert [
        (m["id"], m["name"], m["kind"], m["pin"], m["position"]) for m in dumped["camera"]["calibration_marks"]
    ] == [
        (1, "USR", "known", [0.81, 0.94], []),
        (2, "USL", "known", [], []),
        (3, "P3", "triangulated", [0.6, 0.35], [2.5, 9.0, 0.0]),
    ]
    assert (
        dumped["camera"]["calibration_marks"][2]["distance_a"],
        dumped["camera"]["calibration_marks"][2]["from_b"],
    ) == (
        8.078,
        2,
    )


def test_build_diagnostics_providers_wires_io_fields() -> None:
    from openfollow.web.routes import _build_diagnostics_providers

    server = _io_server(gamepad_runtime_provider=lambda: [{"name": "8BitDo Pro 2"}])
    providers = _build_diagnostics_providers(server, SimpleNamespace(web_port=8080))
    # The direct hooks pass straight through.
    assert providers.recent_osc_sends is server.recent_osc_sends_provider
    assert providers.osc_multicast_status is server.osc_listener_status_provider
    assert providers.recent_midi_events is server.recent_midi_events_provider
    assert providers.midi_port_names is server.midi_port_names_provider
    assert providers.camera_names is server.camera_names_provider
    assert providers.removable_media is server.media_scan_provider
    assert providers.gamepad_runtime is server.gamepad_runtime_provider
    assert providers.network_planes is server.network_planes_provider
    assert providers.address_sources is server.read_address_sources


# ---------------------------------------------------------------------------
# E7 – interface addressing and the default route
# ---------------------------------------------------------------------------


_ROUTE_HEADER = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"


def _route_file(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "route"
    path.write_text(_ROUTE_HEADER + body)
    return path


@pytest.mark.parametrize(
    ("netmask", "expected"),
    [
        ("255.255.255.0", 24),
        ("255.255.0.0", 16),
        ("255.255.255.255", 32),
        ("0.0.0.0", 0),
        # IPv6, which ``ip_network`` refuses in this form at all.
        ("ffff:ffff:ffff:ffff::", 64),
        ("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", 128),
    ],
)
def test_netmask_prefix_len_handles_both_families(netmask: str, expected: int) -> None:
    assert diag.netmask_prefix_len(netmask) == expected


@pytest.mark.parametrize("netmask", ["nonsense", "", "255.255.255", "256.0.0.0", "255.0.255.0"])
def test_netmask_prefix_len_rejects_an_unusable_mask(netmask: str) -> None:
    """A mask we cannot read must not fabricate a prefix, and a
    non-contiguous one is not a prefix at all - the caller prints the raw
    netmask instead, which is still true."""
    assert diag.netmask_prefix_len(netmask) is None


def test_read_default_routes_returns_gateway_and_interface(tmp_path: Path) -> None:
    """Little-endian hex, as the kernel writes it: 010200C0 is 192.168.1.1."""
    path = _route_file(
        tmp_path,
        "eth0\t00000000\t010200C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
        "eth0\t006433C6\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n",
    )
    assert diag.read_default_routes(path) == [("eth0", "192.0.2.1", 100)]


def test_read_default_routes_distinguishes_absent_table_from_no_route(tmp_path: Path) -> None:
    """``None`` (can't read the table, e.g. macOS) must not read as ``[]``
    (host genuinely has no way off its subnet) – the bundle says different
    things about a camera on another network in those two cases."""
    assert diag.read_default_routes(tmp_path / "missing") is None
    assert diag.read_default_routes(_route_file(tmp_path, "")) == []


def test_read_default_routes_skips_rows_that_are_not_usable_defaults(tmp_path: Path) -> None:
    path = _route_file(
        tmp_path,
        "short\tline\n"  # fewer than 4 fields
        "eth0\t006433C6\t010200C0\t0003\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"  # not the default route
        "eth0\t00000000\t00000000\t0001\t0\t0\t0\t00000000\t0\t0\t0\n"  # on-link, no gateway
        "eth0\t00000000\tZZZZ\t0003\t0\t0\t0\t0\t0\t0\t0\n"  # unparseable gateway
        "eth0\t00000000\tFFFFFFFFFF\t0003\t0\t0\t0\t0\t0\t0\t0\n",  # wider than four octets
    )
    assert diag.read_default_routes(path) == []


def test_collect_network_interfaces_reports_prefix_and_default_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A bundle reporting ``eth0 <address>`` and nothing else makes a camera on
    another subnet read as a normal address on a healthy interface. The prefix
    plus the default route is what shows it is off-subnet."""
    import psutil

    monkeypatch.setattr(
        psutil,
        "net_if_stats",
        lambda: {"eth0": SimpleNamespace(isup=True, speed=1000, mtu=1500, duplex=2)},
    )
    monkeypatch.setattr(
        psutil,
        "net_if_addrs",
        lambda: {
            "eth0": [
                SimpleNamespace(family=socket.AF_INET, address="192.0.2.5", netmask="255.255.255.0"),
                SimpleNamespace(family=socket.AF_INET6, address="fe80::1", netmask=None),
            ]
        },
    )
    rows = diag.collect_network_interfaces(_route_file(tmp_path, ""))
    joined = "\n".join(rows)
    assert "ipv4 192.0.2.5/24" in joined
    assert "fe80::1" not in joined
    assert "Default route:  none" in joined


def _one_nic(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> None:
    import psutil

    monkeypatch.setattr(
        psutil, "net_if_stats", lambda: {"eth0": SimpleNamespace(isup=True, speed=1000, mtu=1500, duplex=2)}
    )
    monkeypatch.setattr(
        psutil,
        "net_if_addrs",
        lambda: {
            "eth0": [SimpleNamespace(family=socket.AF_INET, address=a, netmask="255.255.255.0") for a in addresses]
        },
    )


def test_collect_network_interfaces_names_where_the_address_came_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The backend describes one address; a second one beside it (a link-local
    fallback next to a static) is labelled only by what the address itself says."""
    _one_nic(monkeypatch, "192.0.2.5", "169.254.7.7", "10.0.0.5")
    rows = diag.collect_network_interfaces(
        _route_file(tmp_path, ""),
        address_sources=lambda: [{"name": "eth0", "address": "192.0.2.5", "source": "static", "reason": ""}],
    )
    assert any(row.strip() == "ipv4 192.0.2.5/24 (static)" for row in rows)
    assert any(row.strip() == "ipv4 169.254.7.7/24 (link-local)" for row in rows)
    assert any(row.strip() == "ipv4 10.0.0.5/24" for row in rows)
    assert not any("Address source:" in row for row in rows)


@pytest.mark.parametrize(
    ("reading", "marks"),
    [
        (
            {"address": "192.0.2.5", "source": "unreadable", "reason": "nmcli failed (rc=10)"},
            ["192.0.2.5/24 [source unavailable: nmcli failed (rc=10)]", "10.0.0.5/24", "169.254.7.7/24 (link-local)"],
        ),
        (
            {"address": "192.0.2.5", "source": "unknown", "reason": "no active NetworkManager profile"},
            ["192.0.2.5/24 (source unknown: no active NetworkManager profile)", "10.0.0.5/24"],
        ),
        (
            {"address": "", "source": "unreadable", "reason": "could not read /etc/dhcpcd.conf"},
            [
                "192.0.2.5/24 [source unavailable: could not read /etc/dhcpcd.conf]",
                "10.0.0.5/24 [source unavailable: could not read /etc/dhcpcd.conf]",
                "169.254.7.7/24 (link-local)",
            ],
        ),
        (
            {"address": "", "source": "unknown", "reason": "not managed by NetworkManager"},
            [
                "192.0.2.5/24 (source unknown: not managed by NetworkManager)",
                "10.0.0.5/24 (source unknown: not managed by NetworkManager)",
            ],
        ),
        ({"address": "", "source": "none", "reason": ""}, ["192.0.2.5/24", "10.0.0.5/24"]),
    ],
    ids=["unreadable", "unknown", "unreadable-interface", "unknown-interface", "none"],
)
def test_collect_network_interfaces_says_why_the_backend_cannot_name_a_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reading: dict[str, str], marks: list[str]
) -> None:
    """A reading with no address speaks for every address on the interface; one with an address for that one."""
    _one_nic(monkeypatch, "192.0.2.5", "10.0.0.5", "169.254.7.7")
    rows = diag.collect_network_interfaces(
        _route_file(tmp_path, ""), address_sources=lambda: [{"name": "eth0", **reading}]
    )
    printed = [row.strip().removeprefix("ipv4 ") for row in rows if row.strip().startswith("ipv4 ")]
    assert all(mark in printed for mark in marks)
    assert not any("Address source:" in row for row in rows)


def test_collect_network_interfaces_on_a_failing_networkmanager_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The station's backend fails outright; E7 must say that, not that it reports nothing."""
    from dataclasses import asdict

    from openfollow.network.nm_adapter import NetworkManagerAdapter

    def _run(argv, *, check=True):  # noqa: ARG001
        raise RuntimeError(f"{' '.join(argv)} failed (rc=8): Error: NetworkManager is not running.")

    adapter = NetworkManagerAdapter()
    monkeypatch.setattr(adapter, "_run", _run)
    _one_nic(monkeypatch, "192.0.2.5")
    rows = diag.collect_network_interfaces(
        _route_file(tmp_path, ""),
        address_sources=lambda: [asdict(r) for r in adapter.read_address_sources()],
    )
    assert any(row.strip() == "ipv4 192.0.2.5/24" for row in rows)
    assert rows[-1].startswith("  Address source: [unavailable: network backend: BackendReadError(")
    assert rows[-1].endswith("Error: NetworkManager is not running.')]")


def test_collect_network_interfaces_marks_link_local_without_a_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A read-only backend cannot tell DHCP from static, but an address in
    169.254/16 says what it is by itself."""
    _one_nic(monkeypatch, "169.254.7.7", "not-an-address")
    rows = diag.collect_network_interfaces(_route_file(tmp_path, ""), address_sources=None)
    assert any(row.strip() == "ipv4 169.254.7.7/24 (link-local)" for row in rows)
    assert any(row.strip() == "ipv4 not-an-address/24" for row in rows)


def test_collect_network_interfaces_does_not_wait_forever_on_the_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One backend call per interface; a hung one must not hold the bundle."""
    release = threading.Event()
    monkeypatch.setattr(diag, "_ADDRESS_SOURCE_TIMEOUT_S", 0.05)
    # The orphaned query holds this pool until it wakes; no later test may share it.
    monkeypatch.setattr(diag, "_address_source_pool", threading.BoundedSemaphore(1))
    _one_nic(monkeypatch, "192.0.2.5")
    try:
        rows = diag.collect_network_interfaces(
            _route_file(tmp_path, ""), address_sources=lambda: [] if release.wait(5) else []
        )
    finally:
        release.set()
    assert rows[-1] == "  Address source: [unavailable: network backend did not answer within 0.05s]"


def test_collect_network_interfaces_does_not_blame_a_backend_it_never_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An earlier bundle's query still running holds the one slot; the backend was not asked this time."""
    held = threading.BoundedSemaphore(1)
    held.acquire()
    monkeypatch.setattr(diag, "_address_source_pool", held)
    asked: list[int] = []
    _one_nic(monkeypatch, "192.0.2.5")
    rows = diag.collect_network_interfaces(_route_file(tmp_path, ""), address_sources=lambda: asked.append(1) or [])
    assert asked == []
    assert rows[-1] == "  Address source: [unavailable: an earlier bundle's network backend query has not finished]"


def test_collect_network_interfaces_does_not_ask_the_backend_without_an_interface_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import psutil

    monkeypatch.setattr(psutil, "net_if_stats", lambda: 1 / 0)
    asked: list[int] = []
    rows = diag.collect_network_interfaces(_route_file(tmp_path, ""), address_sources=lambda: asked.append(1) or [])
    assert asked == []
    assert rows[0].startswith("  [unavailable: net_if_stats:")


@pytest.mark.parametrize(
    ("provider", "note"),
    [
        (None, "[not applicable: network backend not wired]"),
        (lambda: 1 / 0, "[unavailable: network backend: ZeroDivisionError("),
        (lambda: None, "[not reported by this network backend]"),
        (lambda: [], "[the network backend listed no interfaces]"),
    ],
    ids=["missing", "raising", "read-only-backend", "no-interfaces"],
)
def test_collect_network_interfaces_says_when_the_source_is_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider: Any, note: str
) -> None:
    _one_nic(monkeypatch, "192.0.2.5")
    rows = diag.collect_network_interfaces(_route_file(tmp_path, ""), address_sources=provider)
    assert any(row.strip() == "ipv4 192.0.2.5/24" for row in rows)
    assert rows[-1].startswith(f"  Address source: {note}")


def test_collect_network_interfaces_falls_back_to_raw_netmask(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import psutil

    monkeypatch.setattr(
        psutil, "net_if_stats", lambda: {"eth0": SimpleNamespace(isup=True, speed=0, mtu=1500, duplex=0)}
    )
    monkeypatch.setattr(
        psutil,
        "net_if_addrs",
        lambda: {"eth0": [SimpleNamespace(family=socket.AF_INET, address="10.0.0.2", netmask="not-a-mask")]},
    )
    rows = diag.collect_network_interfaces(_route_file(tmp_path, ""))
    assert "ipv4 10.0.0.2 netmask=not-a-mask" in "\n".join(rows)


def test_collect_network_interfaces_renders_each_default_route(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import psutil

    monkeypatch.setattr(
        psutil, "net_if_stats", lambda: {"eth0": SimpleNamespace(isup=True, speed=0, mtu=1500, duplex=1)}
    )
    monkeypatch.setattr(psutil, "net_if_addrs", lambda: {})
    path = _route_file(tmp_path, "eth0\t00000000\t010200C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n")
    assert "  Default route:  via 192.0.2.1 on eth0 (metric 100)" in diag.collect_network_interfaces(path)


def test_collect_network_interfaces_on_macos_renders_the_netstat_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    monkeypatch.setattr(psutil, "net_if_stats", lambda: {})
    monkeypatch.setattr(psutil, "net_if_addrs", lambda: {})
    _netstat_routes.install(monkeypatch, _netstat_routes.netstat_run())
    rows = [row for row in diag.collect_network_interfaces() if row.startswith("  Default route:")]
    assert rows == [
        "  Default route:  via 192.0.2.1 on en0 (primary)",
        "  Default route:  via 198.51.100.1 on en7 (scoped)",
        "  Default route:  on utun3 (no gateway, scoped)",
    ]


def test_collect_network_interfaces_survives_unreadable_addresses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Losing addresses must not lose the link table with it."""
    import psutil

    monkeypatch.setattr(
        psutil, "net_if_stats", lambda: {"eth0": SimpleNamespace(isup=True, speed=0, mtu=1500, duplex=2)}
    )

    def _boom() -> dict[str, Any]:
        raise OSError("no permission")

    monkeypatch.setattr(psutil, "net_if_addrs", _boom)
    joined = "\n".join(diag.collect_network_interfaces(_route_file(tmp_path, "")))
    assert "addresses unavailable" in joined
    assert "eth0" in joined


def test_collect_network_interfaces_reports_unreadable_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    def _boom() -> dict[str, Any]:
        raise OSError("nope")

    monkeypatch.setattr(psutil, "net_if_stats", _boom)
    assert "unavailable" in diag.collect_network_interfaces()[0]


def test_collect_network_interfaces_marks_route_table_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import psutil

    monkeypatch.setattr(psutil, "net_if_stats", lambda: {})
    monkeypatch.setattr(psutil, "net_if_addrs", lambda: {})
    rows = diag.collect_network_interfaces(tmp_path / "absent")
    assert "[unavailable: kernel route table not readable]" in rows[0]


# ---------------------------------------------------------------------------
# A3 – runtime state
# ---------------------------------------------------------------------------


def _stats(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "video": {
            "source_type": "rtsp",
            "source_label": "rtsp://cam.local:554/s",
            "pipeline_state": "connected",
            "connected": True,
            "reconnect_attempt": 0,
            "error_message": "",
            "resolution": {"width": 1920, "height": 1080},
            "source_fps": 25.0,
        },
        "playback": {
            "frame_count_total": 100,
            "avg_frame_ms": 1.5,
            "recent_avg_frame_ms": 1.4,
            "slow_frame_threshold_ms": 20.0,
            "recent_slow_frame_percent": 0.1,
            "seconds_since_last_frame": 0.01,
            "stale_after_s": 1.0,
            "stalled": False,
        },
        "tracking": {
            "enabled": False,
            "available": False,
            "running": False,
            "model": "yolo26n.onnx",
            "inference_count": 0,
            "inference_hz": 0.0,
            "inference_avg_ms": 0.0,
            "inference_errors": 0,
            "missing_deps": [],
        },
        "controllers": {"connected_count": 1, "mapped_count": 1},
        "system": {"output_resolution": {"width": 1920, "height": 1080}},
    }
    base.update(overrides)
    return base


def test_runtime_state_reports_frame_work_not_a_throughput_rate() -> None:
    """``effective_fps`` divides the frame count by summed frame *work* time, so a
    loop that idles between ticks publishes a figure far above the rate it runs
    at (a 1.5 ms frame reads as ~667 fps on a 60 Hz tick). Printing it beside the
    frame count invites the reader to take it as the frame rate."""
    stats = _stats()
    stats["playback"] = dict(stats["playback"], avg_frame_ms=1.5, recent_avg_frame_ms=1.4)
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    line = next(row for row in rows if "frame work" in row)

    assert "1.5 ms avg" in line
    assert "recent 1.4 ms" in line
    assert "over 20.0 ms" in line  # the published slow threshold, never a literal
    assert "fps" not in "\n".join(row for row in rows if "Frame loop" not in row and "source framerate" not in row)


def test_collect_runtime_state_lists_every_controller_slot() -> None:
    stats = _stats()
    stats["controllers"] = {
        "connected_count": 1,
        "missing_count": 1,
        "mapped_count": 1,
        "items": [
            {
                "controller_index": 0,
                "state": "missing",
                "marker_id": 10,
                "name": "GameSir",
                "port_label": "USB 2, port 1",
                "port_key": "usb:platform/xhci-hcd.1:1",
            },
            {"controller_index": 1, "state": "connected", "marker_id": 11, "name": "", "port_label": ""},
        ],
    }
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    joined = "\n".join(rows)
    assert "1 connected, 1 missing, 1 mapped to a marker" in joined
    assert "    C1   missing   marker 10   GameSir (USB 2, port 1)" in rows
    assert "    C2   connected marker 11   (unnamed) (no stable port)" in rows
    # The raw key follows a slot that has one, for support to match against sysfs.
    first = rows.index("    C1   missing   marker 10   GameSir (USB 2, port 1)")
    assert rows[first + 1] == "         key usb:platform/xhci-hcd.1:1"
    second = rows.index("    C2   connected marker 11   (unnamed) (no stable port)")
    assert "key" not in rows[second + 1]


def test_collect_runtime_state_names_what_each_controller_cannot_do() -> None:
    stats = _stats()
    stats["controllers"] = {
        "items": [
            {"controller_index": 0, "state": "connected", "name": "GameSir", "notes": ["cannot_identify"]},
            {"controller_index": 1, "state": "connected", "name": "Xbox", "notes": []},
        ],
    }
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    first = next(i for i, row in enumerate(rows) if "GameSir" in row)
    assert rows[first + 1] == "         notes cannot_identify"
    second = next(i for i, row in enumerate(rows) if "Xbox" in row)
    assert "notes" not in rows[second + 1]


def test_collect_runtime_state_lists_every_marker_conflict() -> None:
    stats = _stats()
    stats["marker_conflicts"] = [
        {"marker_id": 3, "stations": ["Stage Left"], "this_station": True},
        {"marker_id": 12, "stations": ["Booth", "FOH"], "this_station": False},
    ]
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    first = rows.index("  Marker conflicts:       2")
    assert rows[first + 1 : first + 3] == [
        "    marker 3    controlled by this station, Stage Left",
        "    marker 12   controlled by Booth, FOH",
    ]


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        ({"poller": "evdev", "devices": 2}, "  Keyboard poller:        evdev, 2 keyboard(s)"),
        ({"poller": "evdev", "devices": 0}, "  Keyboard poller:        evdev, 0 keyboard(s)"),
        ({"poller": "fallback", "devices": None}, "  Keyboard poller:        fallback"),
        ({"poller": None, "devices": None}, "  Keyboard poller:        [not running]"),
        (None, "  Keyboard poller:        [not running]"),
    ],
)
def test_collect_runtime_state_names_the_keyboard_poller(block: dict[str, Any] | None, expected: str) -> None:
    stats = _stats()
    stats["keyboard"] = block
    assert expected in diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))


def test_collect_runtime_state_says_when_no_marker_conflicts() -> None:
    assert "  Marker conflicts:       (none)" in diag.collect_runtime_state(
        diag.DiagnosticsProviders(runtime_stats=_stats)
    )


def test_collect_runtime_state_says_whether_each_sender_is_getting_out() -> None:
    stats = _stats()
    stats["network"] = {
        "alerts": [{"text": "macOS refuses this station's network sends", "action": "Turn it on."}],
        "senders": [
            {
                "label": "PSN",
                "state": "failing",
                "failing_for_s": 42.4,
                "failed": 21,
                "error": "No route to host",
                "errno": 65,
                "local_network": True,
                "sent_total": 7,
                "failed_total": 21,
            },
            {
                "label": "Marker sync",
                "state": "retrying",
                "failing_for_s": 0.4,
                "failed": 1,
                "error": "Network is unreachable",
                "errno": 51,
                "local_network": False,
                "sent_total": 0,
                "failed_total": 1,
            },
            {
                "label": "OTP output",
                "state": "ok",
                "failing_for_s": None,
                "failed": 0,
                "error": "",
                "errno": None,
                "local_network": False,
                "sent_total": 900,
                "failed_total": 0,
            },
        ],
    }
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    start = rows.index("  Senders:")
    assert rows[start + 1 :] == [
        "    PSN           failing   7 sent, 21 failed",
        "      21 failed for 42 s: No route to host [errno 65]",
        "      reads as macOS Local Network access being off for this app",
        "    Marker sync   retrying  0 sent, 1 failed",
        "      1 failed for 0 s: Network is unreachable [errno 51]",
        "    OTP output    ok        900 sent, 0 failed",
        "    on screen: macOS refuses this station's network sends",
    ]


def test_a_sender_named_past_the_column_keeps_its_state_apart() -> None:
    stats = _stats()
    stats["network"] = {
        "senders": [
            {"label": "OSC to Lighting desk", "state": "ok", "sent_total": 12, "failed_total": 0},
        ]
    }
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    assert "    OSC to Lighting desk ok        12 sent, 0 failed" in rows


def test_collect_runtime_state_with_no_sender_says_so() -> None:
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=_stats))
    start = rows.index("  Senders:")
    assert rows[start + 1 :] == ["    (none running)"]


def test_collect_runtime_state_reports_not_wired() -> None:
    assert "not wired" in diag.collect_runtime_state(diag.DiagnosticsProviders())[0]


def test_collect_runtime_state_survives_a_raising_provider() -> None:
    """The snapshot is a live dict from a running provider. A bundle that
    aborts because telemetry hiccuped is worse than one without telemetry."""

    def _boom() -> dict[str, Any]:
        raise RuntimeError("stats exploded")

    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=_boom))
    assert "stats exploded" in "\n".join(rows)


def test_collect_runtime_state_renders_an_empty_snapshot() -> None:
    """Every field read through ``.get`` with a default: a snapshot missing a
    key renders a blank field, it does not raise."""
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=dict))
    joined = "\n".join(rows)
    assert "Video:" in joined
    assert "- (no canvas)" in joined


def test_collect_runtime_state_reports_a_healthy_feed() -> None:
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=_stats))
    joined = "\n".join(rows)
    assert "1920x1080" in joined
    assert "25.0 fps" in joined
    assert "last error            (none)" in joined
    assert "running (last frame 0.01s ago)" in joined
    assert "1 connected, 0 missing, 1 mapped to a marker" in joined


def test_collect_runtime_state_reports_the_reconnect_loop() -> None:
    """The ticket's signature: no frames, an error, a retry count."""
    stats = _stats(
        video={
            "source_type": "rtsp",
            "source_label": "rtsp://cam.local:554/s",
            "pipeline_state": "reconnecting",
            "connected": False,
            "reconnect_attempt": 2,
            "error_message": "No video received (connection timeout)",
            "resolution": {"width": 0, "height": 0},
            "source_fps": 0.0,
        }
    )
    joined = "\n".join(diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats)))
    assert "reconnect attempt 2" in joined
    assert "No video received (connection timeout)" in joined
    assert "- (no source frames yet)" in joined


def _limits_line(limits: object) -> str:
    stats = _stats(video=dict(_stats()["video"], limits=limits))
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    (line,) = [row for row in rows if row.startswith("    source limits")]
    return line.removeprefix("    source limits").strip()


@pytest.mark.parametrize(
    ("reading", "expected"),
    [
        (
            SourceReading(3840, 2160, 59.94, (OverLimit.RESOLUTION, OverLimit.FRAME_RATE)),
            "resolution_over_limit, frame_rate_over_limit "
            "(measured 3840x2160, 59.9 fps; limit 1920x1080 either orientation, 30 fps)",
        ),
        (
            SourceReading(1920, 1080, None, ()),
            "within (measured 1920x1080, rate not measured yet; limit 1920x1080 either orientation, 30 fps)",
        ),
        (None, "not measured (no source frames yet)"),
    ],
    ids=["over", "within", "unmeasured"],
)
def test_collect_runtime_state_names_the_source_limits_verdict(reading: SourceReading | None, expected: str) -> None:
    """Support reads the stable ids without reading the numbers."""
    assert _limits_line(limits_snapshot(reading)) == expected


@pytest.mark.parametrize("limits", [None, "over", ["resolution_over_limit"]])
def test_collect_runtime_state_survives_a_malformed_limits_entry(limits: object) -> None:
    assert _limits_line(limits) == "-"


def test_collect_runtime_state_redacts_a_credential_in_the_source_label() -> None:
    """Plugins are expected to redact their own labels, but this is the file
    operators attach to public issues – a plugin that forgets must not be the
    leak."""
    stats = _stats(video=dict(_stats()["video"], source_label="rtsp://admin:hunter2@cam/s"))
    joined = "\n".join(diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats)))
    assert "hunter2" not in joined
    assert "rtsp://cam/s" in joined


def test_collect_runtime_state_redacts_a_credential_in_the_error_message() -> None:
    stats = _stats(video=dict(_stats()["video"], error_message="failed: rtsp://admin:hunter2@cam/s"))
    joined = "\n".join(diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats)))
    assert "hunter2" not in joined


@pytest.mark.parametrize(
    ("playback", "expected"),
    [
        ({"stalled": True, "seconds_since_last_frame": 12.4, "stale_after_s": 1.0}, "STALLED for 12.4s"),
        ({"stalled": True, "seconds_since_last_frame": None, "stale_after_s": 1.0}, "STALLED"),
        ({"stalled": False, "seconds_since_last_frame": 4.0, "stale_after_s": 1.0}, "STALLED for 4.0s"),
        ({"stalled": False, "seconds_since_last_frame": None, "stale_after_s": 1.0}, "starting"),
    ],
)
def test_collect_runtime_state_describes_the_frame_clock(playback: dict[str, Any], expected: str) -> None:
    """A headless station's outputs keep transmitting a frozen position, and
    nothing else in the bundle distinguishes that from a healthy one. The age
    decides, not the flag: the watchdog shares the loop it watches, so a block
    inside one callback stops both and leaves the flag False."""
    stats = _stats(playback=playback)
    joined = "\n".join(diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats)))
    assert expected in joined


def test_collect_runtime_state_lists_missing_detection_dependencies() -> None:
    stats = _stats(tracking=dict(_stats()["tracking"], missing_deps=["onnxruntime"]))
    joined = "\n".join(diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats)))
    assert "missing deps          onnxruntime" in joined


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "-"),
        ({"width": 0, "height": 0}, "- (no source frames yet)"),
        ({"width": 1280, "height": 720}, "1280x720"),
    ],
)
def test_fmt_resolution(value: Any, expected: str) -> None:
    assert diag._fmt_resolution(value) == expected


# ---------------------------------------------------------------------------
# A4 – uplink status
# ---------------------------------------------------------------------------


def _uplink(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "online": False,
        "cadence_s": 300.0,
        "last_reason": "retry",
        "last_cycle_age_s": 42.0,
        "cycles": 17,
        "time_sync": {
            "enabled": True,
            "target": "ptbtime1.ptb.de",
            "outcome": "unreachable",
            "detail": "TimeoutError: timed out",
            "age_s": 42.0,
        },
        "update_check": {
            "enabled": True,
            "target": "openfollowapp/openfollow",
            "outcome": "unreachable",
            "detail": "URLError: Network is unreachable",
            "age_s": 42.0,
        },
    }
    base.update(overrides)
    return base


def test_collect_uplink_reports_not_wired() -> None:
    assert "not wired" in diag.collect_uplink(diag.DiagnosticsProviders())[0]


def test_collect_uplink_reports_worker_not_running() -> None:
    """``{}`` is what the lazy provider returns before the worker exists."""
    assert "not running" in diag.collect_uplink(diag.DiagnosticsProviders(online_sync_status=dict))[0]


def test_collect_uplink_survives_a_raising_provider() -> None:
    def _boom() -> dict[str, Any]:
        raise RuntimeError("worker exploded")

    assert "worker exploded" in "\n".join(diag.collect_uplink(diag.DiagnosticsProviders(online_sync_status=_boom)))


def test_collect_uplink_reports_no_uplink_with_the_retry_cadence() -> None:
    """``retry`` cadence is the single most diagnostic field: it means no cycle
    has ever reached the network this session, so the reading is fresh."""
    joined = "\n".join(diag.collect_uplink(diag.DiagnosticsProviders(online_sync_status=_uplink)))
    assert "Verdict:            no uplink observed" in joined
    assert "every 300 s (retry - no cycle has reached the network)" in joined
    assert "unreachable 42 s ago - TimeoutError: timed out" in joined


def test_collect_uplink_separates_not_run_yet_from_not_reached() -> None:
    """During the startup delay no cycle has run, and reporting that as a
    failure to reach anything is an accusation the record cannot support."""
    status = _uplink(cycles=0, last_cycle_age_s=None, last_reason="")
    joined = "\n".join(diag.collect_uplink(diag.DiagnosticsProviders(online_sync_status=lambda: status)))
    assert "no cycle has run yet" in joined


def test_collect_uplink_reports_a_reachable_uplink() -> None:
    status = _uplink(
        online=True,
        cadence_s=86400.0,
        last_reason="periodic",
        time_sync={
            "enabled": True,
            "target": "ptbtime1.ptb.de",
            "outcome": "reached",
            "detail": "clock set (drift was 1339228.0s)",
            "age_s": 3.0,
        },
        update_check={
            "enabled": True,
            "target": "openfollowapp/openfollow",
            "outcome": "reached",
            "detail": "up to date (running 0.4.2)",
            "age_s": 3.0,
        },
    )
    joined = "\n".join(diag.collect_uplink(diag.DiagnosticsProviders(online_sync_status=lambda: status)))
    assert "Verdict:            internet reachable" in joined
    assert "periodic backstop" in joined


def test_collect_uplink_separates_no_observation_from_no_uplink() -> None:
    """With both checks off nothing was ever asked, and reporting that as
    offline would be a guess about a network nobody queried."""
    status = _uplink(
        time_sync={
            "enabled": False,
            "target": "ptbtime1.ptb.de",
            "outcome": "not attempted",
            "detail": "",
            "age_s": None,
        },
        update_check={"enabled": False, "target": "o/r", "outcome": "not attempted", "detail": "", "age_s": None},
        last_cycle_age_s=None,
    )
    joined = "\n".join(diag.collect_uplink(diag.DiagnosticsProviders(online_sync_status=lambda: status)))
    assert "not observed (both checks disabled)" in joined
    assert "never" in joined


def test_collect_uplink_reports_enabled_but_not_yet_attempted() -> None:
    """Enabled and skipped is still no observation: a host that cannot set its
    clock never sends an NTP packet, so it has learned nothing about the LAN."""
    status = _uplink(
        time_sync={
            "enabled": True,
            "target": "ptbtime1.ptb.de",
            "outcome": "not attempted",
            "detail": "clock-set unavailable on this host",
            "age_s": None,
        },
        update_check={
            "enabled": False,
            "target": "o/r",
            "outcome": "not attempted",
            "detail": "auto_update_check is off",
            "age_s": None,
        },
    )
    joined = "\n".join(diag.collect_uplink(diag.DiagnosticsProviders(online_sync_status=lambda: status)))
    assert "not observed yet" in joined


@pytest.mark.parametrize(("age", "expected"), [(None, "never"), ("x", "never"), (41.6, "42 s ago")])
def test_fmt_age(age: Any, expected: str) -> None:
    assert diag._fmt_age(age) == expected


# ---------------------------------------------------------------------------
# Section D – folding repeated log blocks, marking clock discontinuities
# ---------------------------------------------------------------------------


def _journal(stamp: str, text: str) -> str:
    return f"Sep 14 {stamp} host openfollow[2052]: {stamp[-8:]} {text}"


def test_normalise_log_line_ignores_timestamp_and_pid() -> None:
    a = "Sep 14 21:20:09 host openfollow[2052]: 21:20:09 [WARNING] x: no video"
    b = "Sep 14 21:28:24 host openfollow[9999]: 21:28:24 [WARNING] x: no video"
    assert diag.normalise_log_line(a) == diag.normalise_log_line(b)


def test_normalise_log_line_keeps_numbers_that_distinguish_messages() -> None:
    """Only the journal's own noise is stripped. An attempt counter is the
    message, and folding attempt 1 into attempt 2 would erase the loop's shape."""
    a = "Sep 14 21:20:09 host of[1]: Reconnecting pipeline (attempt 1)"
    b = "Sep 14 21:20:19 host of[1]: Reconnecting pipeline (attempt 2)"
    assert diag.normalise_log_line(a) != diag.normalise_log_line(b)


def test_collapse_repeated_blocks_folds_a_reconnect_cycle() -> None:
    """A failing source repeats a *cycle*, not a line: the bundle that prompted
    such a bundle is almost entirely the same three-line loop. Collapsing only adjacent
    identical lines would have left it untouched."""
    lines: list[str] = []
    for minute in range(20, 26):
        lines += [
            _journal(f"21:{minute}:00", "Reconnecting pipeline (attempt 0)..."),
            _journal(f"21:{minute}:01", "RTSP pipeline started"),
            _journal(f"21:{minute}:09", "no video received after 8s"),
        ]
    tail = _journal("21:30:00", "Placeholder pipeline started")
    lines.append(tail)

    folded = diag.collapse_repeated_blocks(lines)

    assert len(folded) == 5
    assert folded[:3] == lines[:3]  # first pass kept verbatim, timestamps intact
    assert "3-line block above repeated 5 more time(s)" in folded[3]
    assert folded[4] == tail


def test_collapse_repeated_blocks_folds_a_single_repeating_line() -> None:
    lines = [_journal(f"21:00:0{i}", "no video received after 8s") for i in range(5)]
    folded = diag.collapse_repeated_blocks(lines)
    assert len(folded) == 2
    assert "the line above repeated 4 more time(s)" in folded[1]


def test_collapse_repeated_blocks_leaves_a_varied_tail_alone() -> None:
    lines = [_journal(f"21:00:0{i}", f"event {i}") for i in range(6)]
    assert diag.collapse_repeated_blocks(lines) == lines


def test_collapse_repeated_blocks_prefers_the_shortest_period() -> None:
    """A 1-line cycle also matches as a 2-line one at half the count; the
    shorter period is the honest description of what repeated."""
    lines = [_journal(f"21:00:0{i}", "same") for i in range(4)]
    folded = diag.collapse_repeated_blocks(lines)
    assert "the line above repeated 3 more time(s)" in folded[1]


def test_collapse_repeated_blocks_respects_the_period_cap() -> None:
    """Past the cap a long stretch is left intact rather than folded against a
    period we never searched for."""
    block = [_journal(f"21:00:0{i}", f"step {i}") for i in range(4)]
    lines = block + block
    assert diag.collapse_repeated_blocks(lines, max_period=3) == lines
    assert len(diag.collapse_repeated_blocks(lines, max_period=4)) == 5


def test_collapse_repeated_blocks_handles_no_lines() -> None:
    assert diag.collapse_repeated_blocks([]) == []


def test_annotate_log_discontinuities_marks_a_forward_clock_jump() -> None:
    """A station with no RTC boots at whatever was last recorded and is
    corrected minutes later, so one boot's journal can jump weeks mid-file."""
    lines = [
        "Aug 29 22:58:13 host of[1]: starting",
        "Aug 29 22:58:26 host of[1]: sudo date -s",
        "Sep 14 21:18:42 host of[1]: System clock set from trusted time source",
    ]
    annotated = diag.annotate_log_discontinuities(lines)
    assert len(annotated) == 4
    assert "timestamps jump ~15 day(s) forward here" in annotated[2]


def test_annotate_log_discontinuities_marks_a_backwards_step() -> None:
    lines = [
        "Sep 14 21:18:42 host of[1]: after sync",
        "Aug 29 22:58:13 host of[1]: an older boot's tail",
    ]
    annotated = diag.annotate_log_discontinuities(lines)
    assert "timestamps step backwards here" in annotated[1]


@pytest.mark.parametrize(
    ("earlier", "later", "what"),
    [
        ("Sep 14 23:59:59", "Sep 15 00:00:01", "an ordinary midnight"),
        ("Feb 28 23:00:00", "Mar 01 01:00:00", "an ordinary month boundary"),
        ("Dec 31 23:59:00", "Jan 01 00:01:00", "the year wrapping"),
        ("Sep 14 01:00:00", "Sep 14 03:00:00", "a two-hour quiet spell"),
    ],
)
def test_annotate_log_discontinuities_stays_quiet_on_ordinary_time(earlier: str, later: str, what: str) -> None:
    """A marker that fired on every midnight would destroy the trust it exists
    to create - the reader learns to skip it, and then skips the real one.
    Naive month*31 arithmetic marked every midnight, called Feb 28 -> Mar 1 a
    four-day jump, and read the new year as time running backwards."""
    lines = [f"{earlier} host of[1]: one", f"{later} host of[1]: two"]
    assert diag.annotate_log_discontinuities(lines) == lines, what


def test_annotate_log_discontinuities_skips_a_reboot() -> None:
    """The journal marks a boot, and a station powered off overnight resumes
    hours later with nothing having gone wrong."""
    lines = [
        "Sep 14 21:00:00 host of[1]: before shutdown",
        "-- Boot 9b9ec0760a244035813f842a6a988798 --",
        "Sep 20 08:00:00 host of[1]: after power-on",
    ]
    assert diag.annotate_log_discontinuities(lines) == lines


def test_annotate_log_discontinuities_reports_a_sub_day_jump_in_hours() -> None:
    lines = ["Sep 14 01:00:00 host of[1]: one", "Sep 14 10:00:00 host of[1]: two"]
    annotated = diag.annotate_log_discontinuities(lines)
    assert "timestamps jump ~9 hour(s) forward here" in annotated[1]


def test_annotate_log_discontinuities_leaves_a_monotonic_log_alone() -> None:
    lines = [
        "Sep 14 21:18:42 host of[1]: one",
        "Sep 14 21:18:43 host of[1]: two",
        "Sep 14 21:19:00 host of[1]: three",
    ]
    assert diag.annotate_log_discontinuities(lines) == lines


def test_annotate_log_discontinuities_ignores_lines_without_a_stamp() -> None:
    """The ring-buffer fallback has no journal prefix, and journalctl's own
    ``-- Boot ... --`` markers have none either."""
    lines = [
        "Sep 14 21:18:42 host of[1]: one",
        "-- Boot 9b9ec0760a244035813f842a6a988798 --",
        "Sep 14 21:18:43 host of[1]: two",
    ]
    assert diag.annotate_log_discontinuities(lines) == lines


@pytest.mark.parametrize(
    "line",
    [
        "no prefix at all",
        "Xxx 14 21:18:42 host of[1]: bad month",
        "Sep 14 21:18:6a host of[1]: bad seconds",  # not a digit group, so no prefix matches
    ],
)
def test_log_line_stamp_rejects_unparseable_prefixes(line: str) -> None:
    assert diag._log_line_stamp(line) is None


# ---------------------------------------------------------------------------
# A5 – video source reachability
# ---------------------------------------------------------------------------


def test_resolve_host_bounded_passes_an_ip_literal_straight_through() -> None:
    """No lookup for something already an address - the fast path is also the
    only one guaranteed to work on a LAN with no resolver."""
    assert diag.resolve_host_bounded("198.51.100.10") == ("198.51.100.10", "")


def test_resolve_host_bounded_reports_a_failed_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*_a: Any, **_k: Any) -> Any:
        raise OSError("no such host")

    monkeypatch.setattr(diag.socket, "getaddrinfo", _fail)
    address, note = diag.resolve_host_bounded("cam.invalid")
    assert address is None
    assert "does not resolve" in note


def test_resolve_host_bounded_gives_up_on_a_hanging_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """``getaddrinfo`` takes no timeout argument, so a show LAN with no
    resolver would hang the whole bundle download on this one call."""
    release = threading.Event()

    def _hang(*_a: Any, **_k: Any) -> Any:
        release.wait(10)
        return []

    monkeypatch.setattr(diag.socket, "getaddrinfo", _hang)
    try:
        address, note = diag.resolve_host_bounded("cam.local", timeout_s=0.05)
        assert address is None
        assert "has not answered within" in note
    finally:
        release.set()
        _join_dns_workers()


def test_resolve_host_bounded_answers_from_the_lookup_the_pin_already_made(monkeypatch: pytest.MonkeyPatch) -> None:
    """One resolver for the camera's name, so A5 and A6 cannot disagree about it."""
    from openfollow.net_utils import HOST_RESOLVER

    calls: list[str] = []

    def _answer(host: str, *_a: Any, **_k: Any) -> Any:
        calls.append(host)
        return [(socket.AF_INET, None, None, "", ("10.1.2.3", 0))]

    monkeypatch.setattr(diag.socket, "getaddrinfo", _answer)
    HOST_RESOLVER.lookup("cam.local", 1.0)
    assert diag.resolve_host_bounded("cam.local") == ("10.1.2.3", "resolves to 10.1.2.3")
    assert calls == ["cam.local"]


def test_resolve_host_bounded_says_when_a_lookup_could_not_start(monkeypatch: pytest.MonkeyPatch) -> None:
    from openfollow.net_utils import BoundedResolver

    class _NoThread:
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(diag, "HOST_RESOLVER", BoundedResolver(thread_factory=lambda **_k: _NoThread()))
    assert diag.resolve_host_bounded("cam.local") == (None, "DNS lookup could not start (can't start new thread)")


def test_resolve_host_bounded_returns_the_resolved_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        diag.socket,
        "getaddrinfo",
        lambda *_a, **_k: [(socket.AF_INET, None, None, "", ("10.1.2.3", 0))],
    )
    assert diag.resolve_host_bounded("cam.local") == ("10.1.2.3", "resolves to 10.1.2.3")


def _addrs(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, list[Any]]) -> None:
    import psutil

    monkeypatch.setattr(psutil, "net_if_addrs", lambda: mapping)


def test_describe_address_reachability_reports_on_link(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _addrs(
        monkeypatch,
        {"eth0": [SimpleNamespace(family=socket.AF_INET, address="198.51.100.5", netmask="255.255.255.0")]},
    )
    rows = diag.describe_address_reachability("198.51.100.10", _route_file(tmp_path, ""))
    assert "on-link via eth0 198.51.100.5/24" in rows[0]


def test_describe_address_reachability_names_the_ticket_case(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A station addressed on one subnet, the camera on another, nothing to
    carry the packet. One line says so."""
    _addrs(
        monkeypatch,
        {"eth0": [SimpleNamespace(family=socket.AF_INET, address="192.0.2.5", netmask="255.255.255.0")]},
    )
    rows = diag.describe_address_reachability("198.51.100.10", _route_file(tmp_path, ""))
    assert "NOT on any local subnet, and no route covers it" in rows[0]


def test_describe_address_reachability_names_the_gateway_when_there_is_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _addrs(
        monkeypatch,
        {"eth0": [SimpleNamespace(family=socket.AF_INET, address="192.0.2.5", netmask="255.255.255.0")]},
    )
    path = _route_file(tmp_path, "eth0\t00000000\t010200C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n")
    rows = diag.describe_address_reachability("198.51.100.10", path)
    assert "routed via 192.0.2.1 on eth0 (route 0.0.0.0/0, metric 100)" in rows[0]


@pytest.mark.parametrize(
    ("address", "verdict"),
    [
        ("203.0.113.130", "routed via 192.0.2.254 on en0 (route 203.0.113.128/25, primary)"),
        ("203.0.113.20", "routed via 192.0.2.1 on en0 (route 0.0.0.0/0, primary)"),
        ("203.0.113.9", "203.0.113.9/32 is directly connected on utun3"),
        ("198.51.100.20", "198.51.100.0/24 is directly connected on en7"),
    ],
)
def test_describe_address_reachability_on_macos_reads_netstat(
    monkeypatch: pytest.MonkeyPatch, address: str, verdict: str
) -> None:
    _addrs(
        monkeypatch,
        {"en0": [SimpleNamespace(family=socket.AF_INET, address="192.0.2.10", netmask="255.255.255.0")]},
    )
    _netstat_routes.install(monkeypatch, _netstat_routes.netstat_run())
    assert verdict in diag.describe_address_reachability(address)[0]


def test_describe_address_reachability_handles_an_unreadable_route_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _addrs(monkeypatch, {})
    rows = diag.describe_address_reachability("198.51.100.10", tmp_path / "absent")
    assert "routing unknown (kernel route table unreadable)" in rows[0]


def test_describe_address_reachability_skips_entries_it_cannot_parse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _addrs(
        monkeypatch,
        {
            "lo": [SimpleNamespace(family=socket.AF_INET6, address="::1", netmask=None)],
            "eth0": [
                SimpleNamespace(family=socket.AF_INET, address="10.0.0.2", netmask=None),
                SimpleNamespace(family=socket.AF_INET, address="10.0.0.2", netmask="bogus"),
            ],
        },
    )
    rows = diag.describe_address_reachability("198.51.100.10", _route_file(tmp_path, ""))
    assert "no route covers it" in rows[0]


def test_describe_address_reachability_rejects_a_non_address(tmp_path: Path) -> None:
    rows = diag.describe_address_reachability("not-an-ip", _route_file(tmp_path, ""))
    assert "is not an IPv4/IPv6 address" in rows[0]


def test_describe_address_reachability_survives_unreadable_interfaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import psutil

    def _boom() -> dict[str, Any]:
        raise OSError("nope")

    monkeypatch.setattr(psutil, "net_if_addrs", _boom)
    rows = diag.describe_address_reachability("10.0.0.1", _route_file(tmp_path, ""))
    assert "interface addresses could not be read" in rows[0]


def test_probe_tcp_connect_reports_a_refusal() -> None:
    """A closed port on a reachable host is a different answer from silence,
    and the difference is the whole point of the probe."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    outcome = diag.probe_tcp_connect("127.0.0.1", port, timeout_s=1.0)
    assert "connected" not in outcome
    assert "Error" in outcome or "refused" in outcome.lower()


def test_probe_tcp_connect_reports_a_listening_port() -> None:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        assert "connected" in diag.probe_tcp_connect("127.0.0.1", port, timeout_s=1.0)


def test_probe_tcp_connect_reports_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def _timeout(*_a: Any, **_k: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(diag.socket, "create_connection", _timeout)
    assert "no response within" in diag.probe_tcp_connect("10.255.255.1", 554, timeout_s=1.5)


def test_collect_source_reachability_reports_not_wired() -> None:
    assert "not wired" in diag.collect_source_reachability(diag.DiagnosticsProviders())[0]


def test_collect_source_reachability_skips_an_input_that_dials_nothing() -> None:
    """A USB camera, a listener and discovery-by-name have no address whose
    reachability could be the problem."""
    rows = diag.collect_source_reachability(diag.DiagnosticsProviders(source_endpoint=lambda: None))
    assert "dials no remote host" in rows[0]


def test_collect_source_reachability_survives_a_raising_provider() -> None:
    def _boom() -> dict[str, Any]:
        raise RuntimeError("registry exploded")

    rows = diag.collect_source_reachability(diag.DiagnosticsProviders(source_endpoint=_boom))
    assert "registry exploded" in "\n".join(rows)


def test_collect_source_reachability_answers_the_ticket(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """End to end on that configuration: the one section that answers it on
    first read."""
    _addrs(
        monkeypatch,
        {"eth0": [SimpleNamespace(family=socket.AF_INET, address="192.0.2.5", netmask="255.255.255.0")]},
    )
    monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", _route_file(tmp_path, ""))
    monkeypatch.setattr(diag, "probe_tcp_connect", lambda *_a, **_k: "no response within 1.5 s")
    endpoint = {"host": "198.51.100.10", "port": 554, "connection_oriented": True, "source_type": "rtsp"}
    joined = "\n".join(diag.collect_source_reachability(diag.DiagnosticsProviders(source_endpoint=lambda: endpoint)))
    assert "rtsp -> 198.51.100.10:554" in joined
    assert "NOT on any local subnet" in joined
    assert "no response within 1.5 s" in joined


def test_collect_source_reachability_does_not_probe_a_udp_transport(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SRT dials out, but over UDP - connect() puts no packet on the wire, so
    a "connected" result there would be a lie."""
    _addrs(monkeypatch, {})
    monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", _route_file(tmp_path, ""))

    def _must_not_run(*_a: Any, **_k: Any) -> str:
        raise AssertionError("a UDP endpoint must not be probed")

    monkeypatch.setattr(diag, "probe_tcp_connect", _must_not_run)
    endpoint = {"host": "10.0.0.5", "port": 1600, "connection_oriented": False, "source_type": "srt"}
    joined = "\n".join(diag.collect_source_reachability(diag.DiagnosticsProviders(source_endpoint=lambda: endpoint)))
    assert "rides UDP, where a connect proves nothing" in joined


def test_collect_source_reachability_warns_before_leaving_the_lan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The probe is allowed to reach a public host, and the bundle has to say
    when it did - that is the condition on the offline contract's fourth
    documented exception."""
    _addrs(monkeypatch, {})
    monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", _route_file(tmp_path, ""))
    monkeypatch.setattr(diag, "probe_tcp_connect", lambda *_a, **_k: "connected in under 1.5 s")
    # Not a documentation range: Python classifies 203.0.113.0/24 (TEST-NET-3)
    # as private, so it would never trip the warning.
    endpoint = {"host": "8.8.8.8", "port": 554, "connection_oriented": True, "source_type": "rtsp"}
    joined = "\n".join(diag.collect_source_reachability(diag.DiagnosticsProviders(source_endpoint=lambda: endpoint)))
    assert "public internet address" in joined
    assert "No stream data is sent or received" in joined


def test_collect_source_reachability_stays_quiet_for_a_lan_address(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _addrs(monkeypatch, {})
    monkeypatch.setattr(net_utils, "_PROC_NET_ROUTE", _route_file(tmp_path, ""))
    monkeypatch.setattr(diag, "probe_tcp_connect", lambda *_a, **_k: "connected in under 1.5 s")
    endpoint = {"host": "198.51.100.10", "port": 554, "connection_oriented": True, "source_type": "rtsp"}
    joined = "\n".join(diag.collect_source_reachability(diag.DiagnosticsProviders(source_endpoint=lambda: endpoint)))
    assert "public internet" not in joined


def test_collect_source_reachability_stops_at_an_unresolvable_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing downstream is meaningful without an address, and probing a name
    we could not resolve would just spend the budget twice."""
    monkeypatch.setattr(diag, "resolve_host_bounded", lambda *_a, **_k: (None, "DNS lookup failed"))

    def _must_not_run(*_a: Any, **_k: Any) -> str:
        raise AssertionError("must not probe without an address")

    monkeypatch.setattr(diag, "probe_tcp_connect", _must_not_run)
    endpoint = {"host": "cam.invalid", "port": 554, "connection_oriented": True, "source_type": "rtsp"}
    rows = diag.collect_source_reachability(diag.DiagnosticsProviders(source_endpoint=lambda: endpoint))
    assert "DNS lookup failed" in rows[-1]


# ---------------------------------------------------------------------------
# A5 – bounded resolvers, address families, and real route matching
# ---------------------------------------------------------------------------


def _join_dns_workers() -> None:
    for worker in [t for t in threading.enumerate() if t.name == "host-dns"]:
        worker.join(5)


def test_resolve_host_bounded_never_starts_a_second_lookup_for_one_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Giving up on a lookup does not stop it. On the resolver-less LAN this
    bounding exists for, repeated bundle downloads would otherwise pile up a
    thread apiece; a repeat waits on the lookup already running instead."""
    release = threading.Event()
    calls: list[str] = []

    def _hang(host: str, *_a: Any, **_k: Any) -> Any:
        calls.append(host)
        release.wait(10)
        return []

    monkeypatch.setattr(diag.socket, "getaddrinfo", _hang)
    try:
        for _ in range(3):
            address, note = diag.resolve_host_bounded("cam.local", timeout_s=0.05)
            assert address is None
            assert "has not answered within" in note
        assert calls == ["cam.local"]
    finally:
        release.set()
        _join_dns_workers()


def test_describe_address_reachability_matches_an_ipv6_target_on_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An IPv6 literal passes the resolver's fast path, so the analysis has to
    answer for it. Matching only AF_INET interfaces reported an on-link camera
    as off-subnet - a confident false statement, worse than none."""
    _addrs(
        monkeypatch,
        {
            "eth0": [
                SimpleNamespace(family=socket.AF_INET, address="192.0.2.5", netmask="255.255.255.0"),
                SimpleNamespace(family=socket.AF_INET6, address="2001:db8::5%eth0", netmask="ffff:ffff:ffff:ffff::"),
            ]
        },
    )
    rows = diag.describe_address_reachability("2001:db8::1", _route_file(tmp_path, ""))
    assert "on-link via eth0 2001:db8::5/64" in rows[0]


def test_describe_address_reachability_declines_to_guess_at_ipv6_routing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The kernel's v6 table is elsewhere and in another format. Running the
    v4 analysis over a v6 target would print a verdict about an unrelated
    table."""
    _addrs(
        monkeypatch,
        {"eth0": [SimpleNamespace(family=socket.AF_INET, address="192.0.2.5", netmask="255.255.255.0")]},
    )
    path = _route_file(tmp_path, "eth0\t00000000\t010200C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n")
    rows = diag.describe_address_reachability("2001:db8::1", path)
    assert "IPv6 routing is not analysed" in rows[0]
    assert "192.0.2.1" not in rows[0]


def test_describe_address_reachability_follows_a_destination_specific_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A station can hold a route to the camera's network and no default route
    at all. Reading only default routes called that unreachable."""
    _addrs(
        monkeypatch,
        {"eth0": [SimpleNamespace(family=socket.AF_INET, address="192.0.2.5", netmask="255.255.255.0")]},
    )
    path = _route_file(tmp_path, "eth0\t006433C6\t010200C0\t0003\t0\t0\t100\t00FFFFFF\t0\t0\t0\n")
    rows = diag.describe_address_reachability("198.51.100.10", path)
    assert "routed via 192.0.2.1 on eth0 (route 198.51.100.0/24, metric 100)" in rows[0]


def test_describe_address_reachability_prefers_the_longest_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Same rule the kernel applies when it picks one."""
    _addrs(monkeypatch, {})
    path = _route_file(
        tmp_path,
        "eth0\t00000000\t010200C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"  # default via .3.1
        "eth1\t006433C6\t020200C0\t0003\t0\t0\t100\t00FFFFFF\t0\t0\t0\n",  # /24 via .3.2
    )
    rows = diag.describe_address_reachability("198.51.100.10", path)
    assert "192.0.2.2 on eth1" in rows[0]


def test_describe_address_reachability_names_a_directly_connected_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A gateway of 0.0.0.0 is the kernel saying "no hop needed"."""
    _addrs(monkeypatch, {})
    path = _route_file(tmp_path, "eth0\t006433C6\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n")
    rows = diag.describe_address_reachability("198.51.100.10", path)
    assert "198.51.100.0/24 is directly connected on eth0" in rows[0]


def test_describe_address_reachability_skips_an_entry_whose_mask_is_the_wrong_family(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defensive: the prefix comes from the same entry's netmask, so a v4
    address carrying a v6 mask is platform data we cannot make sense of. It is
    skipped rather than allowed to abort the section."""
    _addrs(
        monkeypatch,
        {
            "eth0": [
                SimpleNamespace(family=socket.AF_INET, address="198.51.100.5", netmask="ffff:ffff:ffff:ffff::"),
            ]
        },
    )
    rows = diag.describe_address_reachability("198.51.100.10", _route_file(tmp_path, ""))
    assert "no route covers it" in rows[0]


def test_collect_source_reachability_reports_an_unusable_source_without_probing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source that cannot be dialled as written gets said so and nothing
    else: every figure derived from a repaired URL would describe an endpoint
    the pipeline never opens."""

    def _must_not_run(*_a: Any, **_k: Any) -> str:
        raise AssertionError("an unusable endpoint must not be probed")

    monkeypatch.setattr(diag, "probe_tcp_connect", _must_not_run)
    monkeypatch.setattr(diag, "resolve_host_bounded", _must_not_run)
    endpoint = {
        "host": "cam.local",
        "port": 0,
        "connection_oriented": True,
        "source_type": "rtsp",
        "problem": "the URL's port is not a usable number",
    }
    rows = diag.collect_source_reachability(diag.DiagnosticsProviders(source_endpoint=lambda: endpoint))
    assert rows == [
        "  Configured source:  rtsp -> cam.local",
        f"  {'':<20}UNUSABLE: the URL's port is not a usable number",
    ]


def test_collect_source_reachability_names_an_unregistered_source_type() -> None:
    endpoint = {
        "host": "",
        "port": 0,
        "connection_oriented": False,
        "source_type": "no-such-plugin",
        "problem": "'no-such-plugin' is not a registered video input on this station",
    }
    rows = diag.collect_source_reachability(diag.DiagnosticsProviders(source_endpoint=lambda: endpoint))
    assert "no-such-plugin -> (none)" in rows[0]
    assert "not a registered video input" in rows[1]


# ---------------------------------------------------------------------------
# Local probes: capability, models, provenance, throttling, kernel log
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("throttled=0x0", "none (no under-voltage or throttling, now or since boot)"),
        ("throttled=0x1", "0x1 - under-voltage NOW"),
        ("throttled=0x80000", "0x80000 - soft temperature limit has occurred since boot"),
    ],
)
def test_decode_throttled_names_the_flags(raw: str, expected: str) -> None:
    """``throttled=0x50005`` is not something an operator reads, and it is the
    answer to the freezes and dropped USB devices an inadequate supply causes."""
    assert diag.decode_throttled(raw) == expected


def test_decode_throttled_separates_live_flags_from_latched_ones() -> None:
    """The high bits latch since boot, which is what an intermittent fault
    leaves behind once the symptom has passed."""
    decoded = diag.decode_throttled("throttled=0x50005")
    assert "under-voltage NOW" in decoded
    assert "under-voltage has occurred since boot" in decoded


@pytest.mark.parametrize("raw", ["garbage", "throttled=", "throttled=0xzz"])
def test_decode_throttled_rejects_an_unreadable_value(raw: str) -> None:
    assert "unavailable" in diag.decode_throttled(raw)


def test_decode_throttled_reports_an_unknown_bit_without_inventing_a_meaning() -> None:
    assert diag.decode_throttled("throttled=0x100") == "0x100 - no known flag set"


def test_collect_throttle_state_is_unavailable_without_vcgencmd(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every probe has to degrade off-platform; there is no vcgencmd on macOS."""
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (-1, "[unavailable: vcgencmd not found]"))
    assert "unavailable" in diag._collect_throttle_state()


def test_collect_throttle_state_wraps_a_bare_failure_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (1, "VCHI initialization failed"))
    assert diag._collect_throttle_state() == "[unavailable: VCHI initialization failed]"


def test_describe_file_reports_size_and_mtime(tmp_path: Path) -> None:
    target = tmp_path / "config.toml"
    target.write_text("x" * 42)
    described = diag.describe_file(target)
    assert described.startswith("42 B, modified ")


def test_describe_file_reports_why_it_cannot_be_read(tmp_path: Path) -> None:
    assert "unavailable" in diag.describe_file(tmp_path / "absent.toml")


def _capability_verdicts(rows: list[str]) -> dict[str, str]:
    """Parse the input table out of the section, the way a reader reads it."""
    verdicts: dict[str, str] = {}
    for row in rows[rows.index("  Video inputs:") + 1 :]:
        if not row.startswith("    "):
            break
        input_id, _, state = row.strip().partition(" ")
        verdicts[input_id] = state.strip()
    return verdicts


def test_collect_video_capability_gives_every_input_a_definite_verdict() -> None:
    """ "NDI is not in the picker" and "NDI is broken" look identical from a
    screenshot, because the picker hides an unavailable backend.

    Asserted by parsing the table, not by substring: "available" is a
    substring of "unavailable", so the obvious phrasing of this check passes
    whatever the collector produced.
    """
    from openfollow.video.inputs import get_registry

    verdicts = _capability_verdicts(diag.collect_video_capability())
    assert set(verdicts) == set(get_registry())
    for input_id, state in verdicts.items():
        assert state == "available" or state.startswith("unavailable - "), (input_id, state)


def test_collect_video_capability_carries_the_plugins_own_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unavailable backend with no reason sends the reader back to the
    source they could not read in the first place."""
    from openfollow.video.inputs import get_registry

    monkeypatch.setattr(
        get_registry()["rtsp"],
        "is_available",
        classmethod(lambda cls: (False, "gst-plugin-rtsp is not installed")),
    )
    verdicts = _capability_verdicts(diag.collect_video_capability())
    assert verdicts["rtsp"] == "unavailable - gst-plugin-rtsp is not installed"


def test_collect_video_capability_survives_a_plugin_that_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from openfollow.video.inputs import get_registry

    plugin = get_registry()["rtsp"]
    monkeypatch.setattr(plugin, "is_available", classmethod(lambda cls: (_ for _ in ()).throw(RuntimeError("boom"))))
    joined = "\n".join(diag.collect_video_capability())
    assert "is_available raised" in joined


def test_collect_video_capability_reports_an_unreadable_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    import openfollow.video.inputs as inputs_module

    monkeypatch.setattr(inputs_module, "get_registry", lambda: (_ for _ in ()).throw(RuntimeError("registry gone")))
    assert "input registry" in diag.collect_video_capability()[0]


def test_collect_video_capability_marks_a_ranked_out_decoder(monkeypatch: pytest.MonkeyPatch) -> None:
    """A decoder the station ranked out is present but never picked, which is the answer to "why software"."""
    from types import SimpleNamespace

    import gi.repository

    ranks = {"v4l2slh265dec": 0, "avdec_h265": 256}
    fake = SimpleNamespace(
        init=lambda _args: None,
        Rank=SimpleNamespace(NONE=0),
        ElementFactory=SimpleNamespace(
            find=lambda name: SimpleNamespace(get_rank=lambda: ranks[name]) if name in ranks else None
        ),
    )
    monkeypatch.setattr(gi.repository, "Gst", fake, raising=False)

    rows = diag.collect_video_capability()

    assert rows[-1] == "  Video decoders:       v4l2slh265dec (ranked out), avdec_h265"


def test_collect_detection_models_lists_what_is_on_disk(tmp_path: Path) -> None:
    """The storage breakdown reports the directory's size; "detection will not
    start" is a question about which model is in it."""
    (tmp_path / "yolo26n.onnx").write_bytes(b"x" * 10)
    (tmp_path / "notes.txt").write_text("ignored")
    rows = diag._collect_detection_models(
        diag.DiagnosticsProviders(detection_models_dir=lambda: {"dir": str(tmp_path), "configured": ""})
    )
    joined = "\n".join(rows)
    assert "yolo26n.onnx" in joined
    assert "notes.txt" not in joined


def test_collect_detection_models_reports_an_empty_store(tmp_path: Path) -> None:
    rows = diag._collect_detection_models(
        diag.DiagnosticsProviders(detection_models_dir=lambda: {"dir": str(tmp_path), "configured": ""})
    )
    assert any("[none present]" in row for row in rows)


def test_collect_detection_models_reports_an_unwired_provider() -> None:
    assert "not applicable" in diag._collect_detection_models(diag.DiagnosticsProviders())[0]
    assert "not applicable" in diag._collect_detection_models(None)[0]


def test_collect_detection_models_survives_a_raising_provider() -> None:
    def _boom() -> str:
        raise RuntimeError("storage exploded")

    rows = diag._collect_detection_models(diag.DiagnosticsProviders(detection_models_dir=_boom))
    assert "storage exploded" in rows[0]


def test_config_provenance_reports_each_file(tmp_path: Path) -> None:
    """Answers whether a save landed, and whether the station is still on the
    image defaults - neither of which the dump itself can show."""
    config = tmp_path / "config.toml"
    config.write_text("x = 1")
    rows = diag._collect_config_provenance(
        diag.DiagnosticsProviders(config_file_paths=lambda: [str(config), str(tmp_path / "markers.toml")])
    )
    joined = "\n".join(rows)
    assert str(config) in joined
    assert "5 B, modified " in joined
    assert "unavailable" in joined  # the absent catalog


def test_config_provenance_is_absent_when_unwired() -> None:
    assert diag._collect_config_provenance(diag.DiagnosticsProviders()) == []


def test_config_provenance_survives_a_raising_provider() -> None:
    def _boom() -> list[str]:
        raise RuntimeError("paths exploded")

    rows = diag._collect_config_provenance(diag.DiagnosticsProviders(config_file_paths=_boom))
    assert "paths exploded" in rows[1]


def test_kernel_extract_keeps_only_hardware_events(monkeypatch: pytest.MonkeyPatch) -> None:
    """The unit's own journal cannot show these, so a failing supply or a USB
    device dropping off the bus reads as an unexplained application fault."""
    monkeypatch.setattr(
        diag,
        "_run",
        lambda *_a, **_k: (
            0,
            "kernel: Under-voltage detected! (0x50005)\n"
            "kernel: usb 1-1: USB disconnect, device number 4\n"
            "kernel: random: crng init done\n",
        ),
    )
    rows = diag.collect_kernel_extract()
    joined = "\n".join(rows)
    assert "Under-voltage detected" in joined
    assert "USB disconnect" in joined
    assert "crng init done" not in joined


def test_kernel_extract_catches_the_pi5_undervoltage_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verbatim from a Pi 5 on a failing PSU. hwmon writes "Undervoltage" with
    no hyphen where the Pi 4 firmware path writes "Under-voltage", so a filter
    carrying one spelling reports a browning-out board as a quiet log."""
    monkeypatch.setattr(
        diag,
        "_run",
        lambda *_a, **_k: (
            0,
            "kernel: hwmon hwmon3: Undervoltage detected!\n"
            "kernel: hwmon hwmon3: Voltage normalised\n"
            "kernel: random: crng init done\n",
        ),
    )
    rows = diag.collect_kernel_extract()
    joined = "\n".join(rows)

    assert "Undervoltage detected!" in joined
    assert "Voltage normalised" in joined  # one dip vs a board browning out
    assert "crng init done" not in joined
    assert "[none]" not in joined


def test_kernel_grep_pattern_is_case_insensitive_on_its_own() -> None:
    """journalctl only infers case-insensitivity for an all-lowercase pattern,
    and ours is not - so the flag has to travel inside the pattern or the
    journal-side filter silently disagrees with the Python-side one."""
    assert diag._KERNEL_GREP.startswith("(?i)")
    assert diag._KERNEL_LINE_RE.search("HWMON: UNDERVOLTAGE DETECTED!") is not None


def test_kernel_extract_reports_a_quiet_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, "kernel: nothing interesting\n"))
    assert any("[none]" in row for row in diag.collect_kernel_extract())


def test_kernel_extract_keeps_the_newest_lines_and_reads_forwards(monkeypatch: pytest.MonkeyPatch) -> None:
    """journalctl hands back newest-first, so capping with the tail of that
    list keeps the OLDEST matches and hides what is happening now - on a board
    browning out continuously the extract froze 45 minutes in the past."""
    newest_first = [f"kernel: hwmon hwmon3: Undervoltage detected! (minute {n})" for n in range(120, 0, -1)]
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, "\n".join(newest_first) + "\n"))
    rows = diag.collect_kernel_extract()
    shown = [r for r in rows if "Undervoltage" in r]

    assert len(shown) == diag._KERNEL_EXTRACT_MAX_LINES
    assert "(minute 120)" in shown[-1]  # the newest survives the cap
    assert f"(minute {120 - diag._KERNEL_EXTRACT_MAX_LINES + 1})" in shown[0]
    assert "(minute 1)" not in "\n".join(shown)  # the oldest is what gets dropped
    assert any(f"{120 - diag._KERNEL_EXTRACT_MAX_LINES} earlier matching line(s)" in r for r in rows)


def test_kernel_extract_asks_journalctl_for_newest_first() -> None:
    """The cap above is only correct against a known order, and ``-n`` alone
    does not pin one."""
    seen: list[list[str]] = []

    def _capture(argv: list[str], **_k: object) -> tuple[int, str]:
        seen.append(argv)
        return 0, ""

    import unittest.mock

    with unittest.mock.patch.object(diag, "_run", _capture):
        diag.collect_kernel_extract()
    assert "-r" in seen[0]


def test_kernel_extract_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """A station that has been browning out for a day would otherwise paste
    thousands of identical lines into the bundle."""
    noisy = "\n".join(f"kernel: Under-voltage detected! ({n})" for n in range(200))
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, noisy))
    rows = diag.collect_kernel_extract()
    assert len(rows) == diag._KERNEL_EXTRACT_MAX_LINES + 3  # blank, header, lines, "N earlier"
    assert "160 earlier matching line(s) not shown" in rows[-1]


def test_kernel_extract_is_unavailable_without_journalctl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (-1, "[unavailable: journalctl not found]"))
    assert "unavailable" in "\n".join(diag.collect_kernel_extract())


def test_kernel_extract_redacts_a_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        diag,
        "_run",
        lambda *_a, **_k: (0, "kernel: USB disconnect while rtsp://u:pw@cam/s was open"),
    )
    assert "pw" not in "\n".join(diag.collect_kernel_extract()).replace("no-pw", "")


def test_installed_package_version_reports_a_match(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag.shutil, "which", lambda _name: "/usr/bin/dpkg-query")
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, openfollow.__version__))
    assert diag._installed_package_version(1.0) == f"{openfollow.__version__} installed, and running"


def test_installed_package_version_flags_an_unrestarted_update(monkeypatch: pytest.MonkeyPatch) -> None:
    """The two part company the moment an update installs and the service is
    not restarted, and every other line then describes the old build."""
    monkeypatch.setattr(diag.shutil, "which", lambda _name: "/usr/bin/dpkg-query")
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, "9.9.9"))
    reported = diag._installed_package_version(1.0)
    assert "MISMATCH" in reported
    # Phrased as the likely cause rather than asserted as the only one: a
    # half-finished install or a hand-placed wheel looks the same from here.
    assert "without a service restart" in reported


def test_installed_package_version_handles_a_source_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag.shutil, "which", lambda _name: None)
    assert "not a .deb install" in diag._installed_package_version(1.0)


def test_collect_throttle_state_decodes_a_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, "throttled=0x50005"))
    assert "under-voltage NOW" in diag._collect_throttle_state()


def test_collect_video_capability_reports_gstreamer_being_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The input table still renders; only the element probe is lost."""
    import gi

    monkeypatch.setattr(gi, "require_version", lambda *_a, **_k: (_ for _ in ()).throw(ValueError("no Gst")))
    rows = diag.collect_video_capability()
    joined = "\n".join(rows)
    assert "Video inputs:" in joined
    assert "GStreamer elements: [unavailable" in joined


def test_collect_detection_models_reports_an_unreadable_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _boom(self: Path, _pattern: str) -> Any:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(Path, "glob", _boom)
    rows = diag._collect_detection_models(
        diag.DiagnosticsProviders(detection_models_dir=lambda: {"dir": str(tmp_path), "configured": ""})
    )
    assert "Permission denied" in rows[-1]


@pytest.mark.parametrize(
    ("installed", "running"),
    [
        ("0.4.2~rc3", "0.4.2rc3"),  # build-deb.sh rewrites rc for Debian's sort order
        ("0.4.2~b1", "0.4.2b1"),
        ("1:0.4.2", "0.4.2"),  # an epoch is Debian's alone
        ("0.4.2", "0.4.2"),
    ],
)
def test_installed_package_version_accepts_the_debian_spelling(
    monkeypatch: pytest.MonkeyPatch, installed: str, running: str
) -> None:
    """Every pre-release install reported a false MISMATCH: the wheel says
    ``0.4.2rc3`` and the package it was built into says ``0.4.2~rc3``."""
    monkeypatch.setattr(diag.shutil, "which", lambda _name: "/usr/bin/dpkg-query")
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, installed))
    monkeypatch.setattr(diag.openfollow, "__version__", running)
    assert "MISMATCH" not in diag._installed_package_version(1.0)


def test_installed_package_version_separates_a_probe_failure_from_a_source_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_run`` folds a missing binary, a timeout and a launch error into one
    sentinel, so a budget-exhausted probe on a real .deb station reported
    itself as a source checkout."""
    monkeypatch.setattr(diag.shutil, "which", lambda _name: "/usr/bin/dpkg-query")
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (-1, "[unavailable: timed out after 0.0s]"))
    reported = diag._installed_package_version(0.0)
    assert "not a .deb install" not in reported
    assert "installed version unavailable" in reported


def test_installed_package_version_reports_an_unpackaged_station(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag.shutil, "which", lambda _name: "/usr/bin/dpkg-query")
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (1, "dpkg-query: no packages found matching openfollow"))
    assert "not installed as a .deb" in diag._installed_package_version(1.0)


def test_installed_package_version_skips_the_probe_without_dpkg(monkeypatch: pytest.MonkeyPatch) -> None:
    def _must_not_run(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("dpkg-query must not be invoked when it is absent")

    monkeypatch.setattr(diag.shutil, "which", lambda _name: None)
    monkeypatch.setattr(diag, "_run", _must_not_run)
    assert "not a .deb install" in diag._installed_package_version(1.0)


def test_collect_detection_models_does_not_hang_on_a_stale_mount(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The storage section bounds this same operator-configured path: a glob
    on a stale mount blocks the WSGI worker in D-state, and repeated downloads
    take the web UI down with it."""
    monkeypatch.setattr(diag, "_bounded_probe", lambda _fn, _timeout, timeout_value: timeout_value)
    rows = diag._collect_detection_models(
        diag.DiagnosticsProviders(detection_models_dir=lambda: {"dir": str(tmp_path), "configured": ""})
    )
    assert "listing timed out (stale mount?)" in rows[-1]


def test_kernel_extract_filters_in_the_journal_not_in_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """A browning-out Pi logs continuously; reading a day of kernel messages
    to filter them here timed out having produced nothing, and spent the
    section's whole budget doing it."""
    seen: dict[str, Any] = {}

    def _capture(cmd: list[str], **kwargs: Any) -> tuple[int, str]:
        seen["cmd"] = cmd
        seen["timeout"] = kwargs.get("timeout_s")
        return 0, ""

    monkeypatch.setattr(diag, "_run", _capture)
    diag.collect_kernel_extract(timeout_s=3.0)
    assert "--grep" in seen["cmd"]
    assert seen["cmd"][seen["cmd"].index("--grep") + 1] == diag._KERNEL_GREP
    assert "-n" in seen["cmd"]
    assert seen["timeout"] == 3.0


def test_recent_failures_uses_the_injected_kernel_collector() -> None:
    """Injected so the bundle can clamp it to what is left of the budget - a
    fixed timeout here pushes the later sections into "[skipped]" on exactly
    the struggling station whose kernel log is worth reading."""
    rows = diag.collect_recent_failures(
        diag.DiagnosticsProviders(),
        lambda: ("journalctl", ["[INFO] ok"]),
        None,
        lambda: ["  KERNEL SECTION"],
    )
    assert "  KERNEL SECTION" in rows


def test_describe_address_reachability_prefers_the_lowest_metric(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The kernel picks the longest prefix, then the lowest metric. A
    multi-homed station really does carry several default routes - the test Pi
    has three - and ignoring the metric names whichever the table happened to
    list first. The fixture is deliberately worst-first so list order cannot
    be what produces the right answer.
    """
    _addrs(monkeypatch, {})
    path = _route_file(
        tmp_path,
        "eth0\t00000000\t01B2A8C0\t0003\t0\t0\t102\t00000000\t0\t0\t0\n"
        "enxB\t00000000\t01B2A8C0\t0003\t0\t0\t101\t00000000\t0\t0\t0\n"
        "enxA\t00000000\t01B2A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n",
    )
    rows = diag.describe_address_reachability("198.51.100.10", path)
    assert "on enxA" in rows[0]
    assert "metric 100" in rows[0]


def test_describe_address_reachability_still_prefers_prefix_over_metric(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Metric only breaks ties: a specific route wins over a default even when
    the default has the better metric."""
    _addrs(monkeypatch, {})
    path = _route_file(
        tmp_path,
        "eth0\t00000000\t01B2A8C0\t0003\t0\t0\t1\t00000000\t0\t0\t0\n"
        "enxB\t006433C6\t02B2A8C0\t0003\t0\t0\t900\t00FFFFFF\t0\t0\t0\n",
    )
    rows = diag.describe_address_reachability("198.51.100.10", path)
    assert "on enxB" in rows[0]
    assert "198.51.100.0/24" in rows[0]


def test_read_default_routes_orders_by_metric(tmp_path: Path) -> None:
    path = _route_file(
        tmp_path,
        "eth0\t00000000\t01B2A8C0\t0003\t0\t0\t102\t00000000\t0\t0\t0\n"
        "enxA\t00000000\t01B2A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n",
    )
    assert [iface for iface, _gw, _metric in diag.read_default_routes(path) or []] == ["enxA", "eth0"]


def test_collect_detection_models_flags_a_configured_model_that_is_absent(tmp_path: Path) -> None:
    """Found on a real station: the config named a model no longer on disk.
    Listing the directory leaves the reader to cross-reference section C, and
    this is the "why will detection not start" answer, so it is stated."""
    (tmp_path / "yolo26n.onnx").write_bytes(b"x")
    rows = diag._collect_detection_models(
        diag.DiagnosticsProviders(detection_models_dir=lambda: {"dir": str(tmp_path), "configured": "yolov8n.onnx"})
    )
    assert any("yolov8n.onnx is NOT in this directory" in row for row in rows)


def test_collect_detection_models_marks_the_configured_model(tmp_path: Path) -> None:
    (tmp_path / "yolo26n.onnx").write_bytes(b"x")
    rows = diag._collect_detection_models(
        diag.DiagnosticsProviders(detection_models_dir=lambda: {"dir": str(tmp_path), "configured": "yolo26n.onnx"})
    )
    assert any(row.strip().startswith("yolo26n.onnx") and "<- configured" in row for row in rows)
    assert not any("NOT in this directory" in row for row in rows)


def test_kernel_extract_reads_no_matches_as_quiet_not_broken(monkeypatch: pytest.MonkeyPatch) -> None:
    """``journalctl --grep`` exits non-zero with no output when nothing
    matched - the healthy station. Reporting that as a failed probe, with an
    empty reason, said the opposite of the truth on every clean box."""
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (1, ""))
    rows = diag.collect_kernel_extract()
    assert any("[none]" in row for row in rows)
    assert not any("unavailable" in row for row in rows)


def test_kernel_extract_still_reports_a_real_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (1, "Failed to open journal: Permission denied"))
    assert "Permission denied" in "\n".join(diag.collect_kernel_extract())


def test_collect_network_interfaces_separates_a_long_name_from_its_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A USB adapter's name is longer than the column, and a bare width ran it
    into the next field: ``enx9c69d3af4e98isup=True``."""
    import psutil

    monkeypatch.setattr(
        psutil,
        "net_if_stats",
        lambda: {"enx9c69d3af4e98": SimpleNamespace(isup=True, speed=1000, mtu=1500, duplex=2)},
    )
    monkeypatch.setattr(psutil, "net_if_addrs", lambda: {})
    rows = diag.collect_network_interfaces(_route_file(tmp_path, ""))
    assert "enx9c69d3af4e98 isup=True" in rows[0]


def test_collect_runtime_state_carries_the_failure_diagnosis() -> None:
    """The bundle is what an operator attaches to a report. Recording only the
    element's wording discards the part that says which piece of equipment to
    go and look at, and the phase it was judged from."""
    stats = {
        "video": {
            "source_type": "rtsp",
            "source_label": "rtsp://192.0.2.10:554/main",
            "connected": False,
            "pipeline_state": "reconnecting",
            "failure": "unauthorized",
            "phase": "stream_described",
            "failure_text": "rtsp://192.0.2.10:554/main rejected the login.",
            "failure_action": "Check the username and password under Video Source.",
            "error_message": "Unauthorized (401)",
        }
    }
    joined = "\n".join(diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats)))

    assert "failure               unauthorized (phase: stream_described)" in joined
    assert "rejected the login." in joined
    assert "Check the username and password under Video Source." in joined
    # The element's own wording stays too: the bundle is where it belongs.
    assert "Unauthorized (401)" in joined


def test_collect_runtime_state_omits_the_diagnosis_for_a_healthy_feed() -> None:
    joined = "\n".join(diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=_stats)))
    assert "failure  " not in joined
    assert "suggested" not in joined


def test_collect_runtime_state_redacts_a_credential_in_the_reading() -> None:
    """``failure_text`` embeds the source label, and this file is public."""
    stats = {
        "video": {
            "failure": "unreachable",
            "failure_text": "Nothing answered at rtsp://operator:hunter2@192.0.2.10:554/main.",
        }
    }
    joined = "\n".join(diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats)))
    assert "hunter2" not in joined


def test_collect_runtime_state_records_an_unreadable_failure_without_inventing_one() -> None:
    """``unknown`` carries no sentence and no useful advice, but the token and
    the phase are still worth recording - they say the station classified
    nothing, which is itself the finding."""
    stats = {
        "video": {
            "failure": "unknown",
            "phase": "starting",
            "failure_text": "",
            "failure_action": "",
            "error_message": "v4l2src is Linux-only",
        }
    }
    joined = "\n".join(diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats)))

    assert "failure               unknown (phase: starting)" in joined
    assert "reading  " not in joined
    assert "suggested" not in joined
    assert "v4l2src is Linux-only" in joined


# ---------------------------------------------------------------------------
# Section E10 – 3D Mouse
# ---------------------------------------------------------------------------


def _m3d(**overrides: Any) -> diag.DiagnosticsProviders:
    block: dict[str, Any] = {
        "enabled": True,
        "scanned": True,
        "backend": "ok",
        "backend_error": "",
        "backend_version": "2.1.0",
        "devices": [],
    }
    block.update(overrides)
    return diag.DiagnosticsProviders(runtime_stats=lambda: {"mouse3d": block})


def test_collect_mouse3d_lists_every_puck_with_its_raw_error() -> None:
    rows = diag.collect_mouse3d(
        _m3d(
            devices=[
                {
                    "path": "/dev/hidraw3",
                    "product_name": "SpaceNavigator",
                    "usb_id": "046d:c626",
                    "port_key": "usb:platform/xhci-hcd.1:1",
                    "state": "open",
                    "error": "",
                },
                {
                    "path": "/dev/hidraw4",
                    "product_name": "",
                    "usb_id": "256f:c635",
                    "port_key": None,
                    "state": "not_permitted",
                    "error": "/dev/hidraw4 is not readable and writable by this process",
                },
            ]
        )
    )
    assert rows == [
        "  enabled: yes · backend: ok (pyspacemouse 2.1.0)",
        "  SpaceNavigator",
        "      usb:     046d:c626",
        "      path:    /dev/hidraw3",
        "      port:    usb:platform/xhci-hcd.1:1",
        "      state:   open",
        "  (unnamed)",
        "      usb:     256f:c635",
        "      path:    /dev/hidraw4",
        "      port:    (none)",
        "      state:   not_permitted",
        "      error:   /dev/hidraw4 is not readable and writable by this process",
    ]


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, ["  enabled: yes · backend: ok (pyspacemouse 2.1.0)", "  [no 3D Mouse connected]"]),
        (
            {"scanned": False, "backend_version": ""},
            ["  enabled: yes · backend: ok (pyspacemouse version unknown)", "  [first scan not finished]"],
        ),
        ({"enabled": False}, ["  enabled: no", "  [not scanned: 3D Mouse is disabled]"]),
        (
            {"backend": "could_not_start", "backend_error": "pyspacemouse requires the `hidapi` package"},
            [
                "  enabled: yes · backend: could_not_start (pyspacemouse 2.1.0)",
                "      error:   pyspacemouse requires the `hidapi` package",
                "  [no devices listed: the backend could not look]",
            ],
        ),
        (
            {"backend": "not_installed", "backend_error": ""},
            [
                "  enabled: yes · backend: not_installed (pyspacemouse 2.1.0)",
                "      error:   (none)",
                "  [no devices listed: the backend could not look]",
            ],
        ),
    ],
    ids=[
        "none",
        "first-scan-pending",
        "disabled",
        "could-not-start",
        "not-installed",
    ],
)
def test_collect_mouse3d_states_every_case_that_lists_no_puck(overrides: dict[str, Any], expected: list[str]) -> None:
    assert diag.collect_mouse3d(_m3d(**overrides)) == expected


def test_collect_mouse3d_without_stats() -> None:
    assert diag.collect_mouse3d(diag.DiagnosticsProviders()) == ["  [not applicable: runtime stats provider not wired]"]
    assert diag.collect_mouse3d(diag.DiagnosticsProviders(runtime_stats=lambda: {})) == [
        "  [no 3D Mouse status published]"
    ]
    assert diag.collect_mouse3d(diag.DiagnosticsProviders(runtime_stats=lambda: None)) == [
        "  [no 3D Mouse status published]"
    ]


def test_collect_mouse3d_provider_raises() -> None:
    def boom() -> dict[str, Any]:
        raise RuntimeError("kaboom")

    (row,) = diag.collect_mouse3d(diag.DiagnosticsProviders(runtime_stats=boom))
    assert "kaboom" in row


def test_bundle_places_the_3d_mouse_after_the_gamepads() -> None:
    text = diag.format_bundle(diag.collect_bundle(providers=_m3d()))
    assert text.index("=== E9. Gamepad controllers ===") < text.index("=== E10. 3D Mouse ===")
    assert text.index("=== E10. 3D Mouse ===") < text.index("=== F. Recent I/O activity ===")
    assert "  [no 3D Mouse connected]" in text


@pytest.mark.parametrize(("source_format", "shown"), [("I420", "I420"), ("image/jpeg", "image/jpeg"), ("", "-")])
def test_runtime_state_names_the_format_the_source_delivered(source_format: str, shown: str) -> None:
    stats = _stats()
    stats["video"] = dict(stats.get("video") or {}, source_format=source_format)
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    assert f"    source format         {shown}" in rows
    assert rows.index(f"    source format         {shown}") == 1 + next(
        i for i, row in enumerate(rows) if "source framerate" in row
    )


def test_runtime_state_shows_the_last_camera_latency_under_the_video_block() -> None:
    stats = _stats()
    stats["latency"] = {
        "median_ms": 84.4,
        "min_ms": 70.2,
        "max_ms": 101.6,
        "samples": 10,
        "age_s": 125.0,
        "source_type": "rtsp",
        "level": "success",
        "finished_at": 1_700_000_000.0,
    }
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    row = "    camera latency        84 ms median (70 to 102 ms), 10 samples, 125 s ago, source rtsp"
    assert row in rows
    assert rows.index(row) == 1 + next(i for i, r in enumerate(rows) if "source limits" in r)


@pytest.mark.parametrize("latency", [None, "garbage"], ids=["none", "not-a-result"])
def test_runtime_state_without_a_camera_latency_says_not_measured(latency: Any) -> None:
    stats = _stats()
    stats["latency"] = latency
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    assert "    camera latency        not measured" in rows


def test_a_failed_latency_run_leaves_the_last_success_in_the_bundle() -> None:
    from openfollow.runtime import latency_probe as lp

    probe = lp.LatencyProbe(wall_clock=lambda: 1_700_000_000.0)
    probe.last_success = lp.LatencyResult(84.0, 70.0, 99.0, 10, 1_700_000_000.0, 0, "rtsp")
    probe.start(1_000_000, ("rtsp", 1), "rtsp")
    probe.step(1_000_000 + lp.SETTLE_US, ("rtsp", 1))
    probe.step(1_000_000 + lp.SETTLE_US + lp.TIMEOUT_US, ("rtsp", 1))
    assert probe.failure is not None
    stats = _stats()
    stats["latency"] = probe.last_success.to_dict(60_000_000)
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    assert "    camera latency        84 ms median (70 to 99 ms), 10 samples, 60 s ago, source rtsp" in rows


# --- E5c. Settings backups ----------------------------------------------------


def _backups(state: Path) -> Path:
    backup_dir = state / "backups"
    backup_dir.mkdir()
    (backup_dir / "old-v0.4.2-20260101T000000Z.ofbackup").write_bytes(b"psn_pin = secret-a")
    (backup_dir / "brave-otter-v0.4.3-20260929T180000Z.ofbackup").write_bytes(b"web_pin = secret-b!")
    (backup_dir / "notes.txt").write_text("not an archive")
    return backup_dir


def test_collect_settings_backups_lists_names_and_sizes_newest_first(tmp_path: Path) -> None:
    _backups(tmp_path)
    rows = diag.collect_settings_backups(tmp_path)
    text = "\n".join(rows)
    assert text.index("brave-otter-v0.4.3-20260929T180000Z.ofbackup  19 B") < text.index(
        "old-v0.4.2-20260101T000000Z.ofbackup  18 B"
    )
    assert "notes.txt" not in text
    assert "secret" not in text
    assert "Last attempt: not recorded" in text


def test_collect_settings_backups_reports_the_last_failure(tmp_path: Path) -> None:
    backup_dir = _backups(tmp_path)
    (backup_dir / "last-backup.json").write_text(
        '{"from": "0.4.3", "to": "0.4.4", "archive": "", "error": "No space left on device", "ts": "T"}'
    )
    assert "  Last attempt: T, v0.4.3 -> v0.4.4, failed: No space left on device" in diag.collect_settings_backups(
        tmp_path
    )


def test_collect_settings_backups_reports_the_last_archive(tmp_path: Path) -> None:
    backup_dir = _backups(tmp_path)
    (backup_dir / "last-backup.json").write_text(
        '{"from": "0.4.3", "to": "0.4.4", "archive": "a.ofbackup", "error": "", "ts": "T"}'
    )
    assert "  Last attempt: T, v0.4.3 -> v0.4.4, saved a.ofbackup" in diag.collect_settings_backups(tmp_path)


def test_collect_settings_backups_without_archives(tmp_path: Path) -> None:
    (tmp_path / "backups").mkdir()
    assert "  Archives: none" in diag.collect_settings_backups(tmp_path)


def test_collect_settings_backups_without_the_folder(tmp_path: Path, monkeypatch) -> None:
    from openfollow.privilege import settings_backup

    monkeypatch.setattr(settings_backup, "STATE_DIR", tmp_path)
    assert diag.collect_settings_backups() == [f"  [not applicable: no {tmp_path / 'backups'}]"]


def test_collect_settings_backups_an_archive_that_vanishes(tmp_path: Path, monkeypatch) -> None:
    from openfollow.privilege import settings_backup

    (tmp_path / "backups").mkdir()
    gone = tmp_path / "backups" / "gone-v0.4.2-20260101T000000Z.ofbackup"
    monkeypatch.setattr(settings_backup, "list_archives", lambda _dir: [gone])
    assert f"    {gone.name}  [unavailable: No such file or directory]" in diag.collect_settings_backups(tmp_path)


def test_the_bundle_carries_the_settings_backups_section() -> None:
    assert ("E5c. Settings backups", "e5c_backups") in diag._BUNDLE_SECTIONS


def test_collect_settings_backups_lists_the_web_ui_backups_newest_first(tmp_path: Path) -> None:
    web = tmp_path / "config" / "backups" / "web"
    web.mkdir(parents=True)
    (web / "x-v0.5.0-import-20261001T000000Z.ofbackup").write_bytes(b"web_pin = a")
    (web / "x-v0.5.0-defaults-20261002T000000Z.ofbackup").write_bytes(b"web_pin = bb")
    rows = diag.collect_settings_backups(tmp_path, web_dir=web)
    start = rows.index(f"  Web UI folder: {web}")
    assert rows[start + 1 :] == [
        "    x-v0.5.0-defaults-20261002T000000Z.ofbackup  12 B",
        "    x-v0.5.0-import-20261001T000000Z.ofbackup  11 B",
    ]


def test_collect_settings_backups_before_any_web_ui_backup(tmp_path: Path) -> None:
    web = tmp_path / "backups" / "web"
    assert diag.collect_settings_backups(tmp_path, web_dir=web)[-1] == f"  Web UI folder: {web} (none yet)"


def _refuse(monkeypatch, method: str, target: Path) -> None:
    """``Path.<method>`` raises for *target*, as inside a folder that can't be searched."""
    real = getattr(Path, method)

    def refused(self: Path, *args, **kwargs):
        if self == target:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, refused)


def test_collect_settings_backups_an_unsearchable_web_ui_folder(tmp_path: Path, monkeypatch) -> None:
    _backups(tmp_path)
    web = tmp_path / "backups" / "web"
    _refuse(monkeypatch, "is_dir", web)
    rows = diag.collect_settings_backups(tmp_path, web_dir=web)
    assert rows[-1] == f"  Web UI folder: {web} [unavailable: Permission denied]"
    assert "    brave-otter-v0.4.3-20260929T180000Z.ofbackup  19 B" in rows


def test_collect_settings_backups_an_unsearchable_update_folder(tmp_path: Path, monkeypatch) -> None:
    _refuse(monkeypatch, "is_dir", tmp_path / "backups")
    assert diag.collect_settings_backups(tmp_path) == [
        f"  Folder: {tmp_path / 'backups'} [unavailable: Permission denied]"
    ]


def test_collect_settings_backups_an_unreadable_folder_is_not_reported_empty(tmp_path: Path, monkeypatch) -> None:
    backup_dir = _backups(tmp_path)
    real = os.scandir

    def scandir(path=".", *args, **kwargs):
        if Path(path) == backup_dir:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(diag.os, "scandir", scandir)
    rows = diag.collect_settings_backups(tmp_path)
    assert "  Archives: [unavailable: Permission denied]" in rows
    assert "  Archives: none" not in rows


def test_collect_settings_backups_an_empty_web_ui_folder(tmp_path: Path) -> None:
    web = tmp_path / "backups" / "web"
    web.mkdir(parents=True)
    assert diag.collect_settings_backups(tmp_path, web_dir=web)[-2:] == [f"  Web UI folder: {web}", "  Archives: none"]


def test_the_bundle_lists_the_web_ui_backups_beside_its_config(tmp_path: Path) -> None:
    bundle = diag.collect_bundle(config_path=tmp_path / "config.toml")
    assert f"  Web UI folder: {tmp_path / 'backups' / 'web'} (none yet)" in bundle.e5c_backups


# ---------------------------------------------------------------------------
# Which physical adapter each interface is, and its label
# ---------------------------------------------------------------------------


def _usb_lighting(sysfs: Path) -> None:
    """eth0 on the board, enx9c69d3ac16ab an ASIX adapter in USB 2, port 2."""
    from openfollow import net_adapters

    first_host = "platform/axi/1000120000.pcie/1f00200000.usb/xhci-hcd.0"
    host = "platform/axi/1000120000.pcie/1f00300000.usb/xhci-hcd.1"
    bus = sysfs / "bus" / "usb" / "devices"
    bus.mkdir(parents=True)
    for controller, hub in ((first_host, "usb1"), (host, "usb3")):
        (sysfs / "devices" / controller / hub).mkdir(parents=True)
        (bus / hub).symlink_to(sysfs / "devices" / controller / hub)
    usb = sysfs / "devices" / host / "usb3" / "3-2"
    (usb / "3-2:2.0").mkdir(parents=True)
    for attr, value in (("devpath", "2"), ("busnum", "3"), ("idVendor", "0b95"), ("manufacturer", "ASIX")):
        (usb / attr).write_text(value)
    (usb / "product").write_text("AX88179B")
    for index, (name, mac, device) in enumerate(
        (
            ("eth0", "88:a2:9e:df:04:e3", sysfs / "devices" / "platform" / "1f00100000.ethernet"),
            ("enx9c69d3ac16ab", "9c:69:d3:ac:16:ab", usb / "3-2:2.0"),
        ),
        start=2,
    ):
        base = sysfs / "class" / "net" / name
        base.mkdir(parents=True)
        (base / "ifindex").write_text(str(index))
        (base / "address").write_text(mac)
        device.mkdir(parents=True, exist_ok=True)
        (base / "device").symlink_to(device)
    net_adapters.set_reader(net_adapters.AdapterReader(sysfs_root=sysfs, platform="linux"))


def test_e7_says_which_adapter_each_interface_is(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import psutil

    _usb_lighting(tmp_path / "sysfs")
    nic = SimpleNamespace(isup=True, speed=1000, mtu=1500, duplex=2)
    monkeypatch.setattr(psutil, "net_if_stats", lambda: {"eth0": nic, "enx9c69d3ac16ab": nic, "lo": nic})
    monkeypatch.setattr(psutil, "net_if_addrs", dict)
    rows = diag.collect_network_interfaces(
        _route_file(tmp_path, ""), labels={"enx9c69d3ac16ab": "Lighting", "enx00e04c68a1f2": "Lighting backup"}
    )
    assert rows[1] == f"  {'':<14}Built-in Ethernet · mac 88:a2:9e:df:04:e3"
    assert rows[3] == f'  {"":<14}label "Lighting" · USB 2, port 2 · ASIX AX88179B · mac 9c:69:d3:ac:16:ab'
    # Nothing is known about loopback, so it gets no line of its own.
    assert rows[4].startswith("  lo ")
    assert '  Labelled, not connected: "Lighting backup" (enx00e04c68a1f2)' in rows


def test_e7_without_labels_lists_no_missing_adapters(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _one_nic(monkeypatch, "192.0.2.5")
    rows = diag.collect_network_interfaces(_route_file(tmp_path, ""))
    assert not any("Labelled" in row for row in rows)


def test_the_bundle_hands_e7_the_stations_labels(monkeypatch: pytest.MonkeyPatch, no_host_probes) -> None:
    seen: list[object] = []

    def fake_interfaces(route_path=None, *, address_sources=None, timeout_s=None, labels=None):  # noqa: ARG001
        seen.append(labels)
        return []

    monkeypatch.setattr(diag, "collect_network_interfaces", fake_interfaces)
    diag.collect_bundle(diag.DiagnosticsProviders(interface_labels=lambda: {"eth0": "Production"}))
    diag.collect_bundle(diag.DiagnosticsProviders(interface_labels=lambda: 1 / 0))
    diag.collect_bundle(diag.DiagnosticsProviders())
    assert seen == [{"eth0": "Production"}, {}, None]


def test_the_bind_map_shows_a_pin_by_label() -> None:
    row = {"label": "PSN", "value": "eth0", "value_display": "Production (eth0)", "address": "192.0.2.10"}
    rows = _bind_map(interface_assignment_rows=lambda: [{**row, "editable": True, "blank": "auto"}])
    assert "Production (eth0)" in rows[2]


# --- E3: the keyboard layout --------------------------------------------------


@pytest.fixture
def xkb_station(tmp_path, monkeypatch) -> Path:
    from tests._xkb import install_station_keyboard

    install_station_keyboard(tmp_path, monkeypatch)
    config = tmp_path / "config.toml"
    config.write_text('[controller]\nkeyboard_layout = "de"\nkeyboard_variant = "nodeadkeys"\n')
    return config


def test_keyboard_layout_row_sets_configured_beside_file_and_session(xkb_station: Path) -> None:
    session = {"OPENFOLLOW_KEYBOARD_SOURCE": "system", "XKB_DEFAULT_LAYOUT": "gb"}
    assert diag.collect_keyboard_layout(xkb_station, session) == (
        "  keyboard layout              configured de (nodeadkeys) | system file gb | in use gb (system)"
    )


def test_keyboard_layout_row_names_a_session_variant(xkb_station: Path) -> None:
    session = {"OPENFOLLOW_KEYBOARD_SOURCE": "config", "XKB_DEFAULT_LAYOUT": "de", "XKB_DEFAULT_VARIANT": "T3"}
    assert diag.collect_keyboard_layout(xkb_station, session).endswith("| in use de (T3) (config)")


def test_keyboard_layout_row_names_the_session_keyboards_model_and_options(xkb_station: Path) -> None:
    session = {
        "OPENFOLLOW_KEYBOARD_SOURCE": "config",
        "XKB_DEFAULT_LAYOUT": "de",
        "XKB_DEFAULT_MODEL": "pc105",
        "XKB_DEFAULT_OPTIONS": "ctrl:nocaps,grp:alt_shift_toggle",
    }
    assert diag.collect_keyboard_layout(xkb_station, session).endswith(
        "| in use de (config), model pc105, options ctrl:nocaps,grp:alt_shift_toggle"
    )


def test_keyboard_layout_row_without_any_setting(xkb_station: Path) -> None:
    from openfollow import keyboard_layout

    xkb_station.write_text("")
    keyboard_layout.SYSTEM_KEYBOARD.unlink()
    assert diag.collect_keyboard_layout(xkb_station, {}) == (
        "  keyboard layout              configured system | system file [not set]"
        " | in use [not set by the kiosk session]"
    )


def test_keyboard_layout_row_without_a_config_path(xkb_station: Path, monkeypatch) -> None:
    monkeypatch.delenv("OPENFOLLOW_KEYBOARD_SOURCE", raising=False)
    assert "configured [unknown] |" in diag.collect_keyboard_layout(None)


def test_keyboard_layout_row_names_no_variant_without_a_layout(xkb_station: Path) -> None:
    """A variant alone describes nothing: the session would not use it either."""
    from openfollow import keyboard_layout

    xkb_station.write_text('[controller]\nkeyboard_variant = "nodeadkeys"\n')
    keyboard_layout.SYSTEM_KEYBOARD.write_text('XKBVARIANT="nodeadkeys"\n')
    session = {"OPENFOLLOW_KEYBOARD_SOURCE": "default", "XKB_DEFAULT_VARIANT": "nodeadkeys"}
    assert diag.collect_keyboard_layout(xkb_station, session) == (
        "  keyboard layout              configured system | system file [not set] | in use [none] (default)"
    )


@pytest.mark.parametrize(
    ("config", "system", "session", "expected"),
    [
        (
            '[controller]\nkeyboard_layout = "de\\nevil"\nkeyboard_variant = "x\\u001b[31m"\n',
            'XKBLAYOUT="gb"\n',
            {},
            "configured 'de\\nevil' ('x\\x1b[31m') | system file gb |",
        ),
        ("", 'XKBLAYOUT="gb\tx"\nXKBVARIANT="\u202eevil"\n', {}, "| system file 'gb\\tx' ('\\u202eevil') |"),
        (
            "",
            'XKBLAYOUT="gb"\n',
            {"OPENFOLLOW_KEYBOARD_SOURCE": "sys\ntem", "XKB_DEFAULT_LAYOUT": "gb\r", "XKB_DEFAULT_VARIANT": "\x00"},
            "| in use 'gb\\r' ('\\x00') ('sys\\ntem')",
        ),
        (
            "",
            'XKBLAYOUT="gb"\n',
            {"OPENFOLLOW_KEYBOARD_SOURCE": "system", "XKB_DEFAULT_MODEL": "pc\n105", "XKB_DEFAULT_OPTIONS": "a b"},
            "(system), model 'pc\\n105', options 'a b'",
        ),
    ],
)
def test_keyboard_layout_row_stays_one_row_whatever_the_values_hold(
    xkb_station: Path, config: str, system: str, session: dict[str, str], expected: str
) -> None:
    from openfollow import keyboard_layout

    xkb_station.write_text(config)
    keyboard_layout.SYSTEM_KEYBOARD.write_text(system)
    row = diag.collect_keyboard_layout(xkb_station, session)
    assert expected in row
    assert row.isprintable()


def test_collect_os_carries_the_keyboard_layout_of_the_bundles_config(xkb_station: Path) -> None:
    bundle = diag.collect_bundle(config_path=xkb_station)
    assert any("configured de (nodeadkeys)" in row for row in bundle.e3_os)


# ---------------------------------------------------------------------------
# A frozen macOS app: what is loaded, not what a Linux probe finds
# ---------------------------------------------------------------------------


def _no_dist(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dist metadata as a PyInstaller bundle has it: none."""

    def _missing(name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(diag.importlib.metadata, "version", _missing)


def _fake_module(monkeypatch: pytest.MonkeyPatch, name: str, **attrs: Any) -> None:
    import types

    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)


def _bottle_row() -> str:
    return next(r for r in diag.collect_runtime_versions() if r.startswith("  bottle "))


def test_runtime_versions_read_bottle_from_the_dist_metadata_where_there_is_some() -> None:
    assert _bottle_row() == f"  {'bottle':<29}{importlib.metadata.version('bottle')}"


def test_runtime_versions_read_the_loaded_module_without_dist_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_dist(monkeypatch)
    _fake_module(monkeypatch, "bottle", __version__="1.2.3")
    assert _bottle_row() == f"  {'bottle':<29}1.2.3"


@pytest.mark.parametrize("version", [None, "", 123, True])
def test_runtime_versions_ignore_an_unusable_module_version(monkeypatch: pytest.MonkeyPatch, version: Any) -> None:
    _no_dist(monkeypatch)
    _fake_module(monkeypatch, "bottle", __version__=version)
    assert _bottle_row() == f"  {'bottle':<29}[not installed]"


def test_runtime_versions_report_a_module_that_is_not_there(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_dist(monkeypatch)
    monkeypatch.setitem(sys.modules, "bottle", None)
    assert _bottle_row() == f"  {'bottle':<29}[not installed]"


def test_runtime_versions_name_bottle_and_psutil_in_a_frozen_app(monkeypatch: pytest.MonkeyPatch) -> None:
    import bottle
    import psutil

    _no_dist(monkeypatch)
    rows = diag.collect_runtime_versions()
    assert f"  {'bottle':<29}{bottle.__version__}" in rows
    assert f"  {'psutil':<29}{psutil.__version__}" in rows


def _gstreamer_row(rows: list[str]) -> str:
    return next(r for r in rows if r.startswith("  GStreamer "))


def _fake_gst(monkeypatch: pytest.MonkeyPatch, **attrs: Any) -> None:
    from types import SimpleNamespace

    import gi.repository

    monkeypatch.setattr(gi.repository, "Gst", SimpleNamespace(**attrs), raising=False)


def test_runtime_versions_read_gstreamer_from_the_cli_where_there_is_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "gi.repository.Gst", raising=False)
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, "gst-launch-1.0 version 1.22.0\nGStreamer 1.22.0"))
    row = _gstreamer_row(diag.collect_runtime_versions())
    assert row == "  GStreamer                    gst-launch-1.0 version 1.22.0"


def test_runtime_versions_read_gstreamer_from_the_loaded_library_without_the_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "gi.repository.Gst", raising=False)
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (-1, "[unavailable: gst-launch-1.0 not found]"))
    _fake_gst(monkeypatch, version_string=lambda: "GStreamer 1.24.9")
    row = _gstreamer_row(diag.collect_runtime_versions())
    assert row == "  GStreamer                    1.24.9 (loaded library)"


def test_runtime_versions_prefer_the_gstreamer_library_already_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    ran: list[list[str]] = []
    monkeypatch.setitem(sys.modules, "gi.repository.Gst", SimpleNamespace(version_string=lambda: "GStreamer 1.26.0"))
    monkeypatch.setattr(diag, "_run", lambda cmd, **_k: ran.append(cmd) or (0, "gst-launch-1.0 version 1.22.0"))
    row = _gstreamer_row(diag.collect_runtime_versions())
    assert row == "  GStreamer                    1.26.0 (loaded library)"
    assert ["gst-launch-1.0", "--version"] not in ran


def test_runtime_versions_fall_back_to_the_cli_when_the_loaded_gstreamer_cannot_say(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    def _broken() -> str:
        raise RuntimeError("no version")

    monkeypatch.setitem(sys.modules, "gi.repository.Gst", SimpleNamespace(version_string=_broken))
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, "gst-launch-1.0 version 1.22.0"))
    assert (
        _gstreamer_row(diag.collect_runtime_versions())
        == "  GStreamer                    gst-launch-1.0 version 1.22.0"
    )


def test_runtime_versions_report_a_failing_ndi_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    from openfollow.video.inputs import ndi

    def _broken() -> str:
        raise OSError("lookup failed")

    monkeypatch.setattr(diag, "_loaded_images", lambda: [])
    monkeypatch.setattr(ndi, "_find_ndi_library", _broken)
    assert _libndi_row() == "  libndi                       [unavailable: OSError]"


def test_runtime_versions_report_gstreamer_unavailable_with_neither(monkeypatch: pytest.MonkeyPatch) -> None:
    import gi

    monkeypatch.delitem(sys.modules, "gi.repository.Gst", raising=False)
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (-1, "[unavailable: gst-launch-1.0 not found]"))
    monkeypatch.setattr(gi, "require_version", lambda *_a, **_k: (_ for _ in ()).throw(ValueError("no Gst")))
    assert _gstreamer_row(diag.collect_runtime_versions()) == "  GStreamer                    [unavailable]"


def _libndi_row() -> str:
    return next(r for r in diag.collect_runtime_versions() if r.startswith("  libndi "))


@pytest.mark.parametrize(
    ("images", "found", "expected"),
    [
        (["/usr/lib/libc.so.6", "/usr/lib/libndi.so.6"], None, "loaded (/usr/lib/libndi.so.6)"),
        (["/usr/lib/libndi_advanced.so.6"], None, "loaded (/usr/lib/libndi_advanced.so.6)"),
        (["/usr/lib/libc.so.6"], "/usr/local/lib/libndi.so", "present (/usr/local/lib/libndi.so), not loaded"),
        (["/usr/lib/libc.so.6", "/opt/libndifoo.so"], None, "[not present]"),
    ],
)
def test_runtime_versions_prefer_the_loaded_libndi(
    monkeypatch: pytest.MonkeyPatch, images: list[str], found: str | None, expected: str
) -> None:
    from openfollow.video.inputs import ndi

    monkeypatch.setattr(diag, "_loaded_images", lambda: images)
    monkeypatch.setattr(ndi, "_find_ndi_library", lambda: found)
    assert _libndi_row() == f"  libndi                       {expected}"


def test_runtime_versions_fall_back_to_the_ndi_lookup_when_the_image_list_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openfollow.video.inputs import ndi

    monkeypatch.setattr(diag, "_loaded_images", lambda: (_ for _ in ()).throw(OSError("no maps")))
    monkeypatch.setattr(ndi, "_find_ndi_library", lambda: None)
    assert _libndi_row() == "  libndi                       [not present]"


def test_runtime_versions_find_libndi_in_the_dyld_images_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes

    images = [b"/usr/lib/libSystem.B.dylib", None, b"/Applications/OpenFollow.app/Contents/Frameworks/libndi.dylib"]

    class _Fn:
        def __init__(self, fn: Any) -> None:
            self._fn = fn

        def __call__(self, *args: Any) -> Any:
            return self._fn(*args)

    class _Libc:
        _dyld_image_count = _Fn(lambda: len(images))
        _dyld_get_image_name = _Fn(lambda i: images[i])

    monkeypatch.setattr(diag.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(ctypes, "CDLL", lambda _name: _Libc())
    assert (
        _libndi_row()
        == "  libndi                       loaded (/Applications/OpenFollow.app/Contents/Frameworks/libndi.dylib)"
    )


def test_runtime_versions_find_libndi_in_the_process_maps_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    maps = (
        "7f00-7f01 r--p 00000000 08:01 1 /usr/lib/libndi.so.6\n"
        "7f01-7f02 r-xp 00001000 08:01 1 /usr/lib/libndi.so.6\n"
        "7f02-7f03 rw-p 00000000 00:00 0\n"
        "7f03-7f04 r--p 00000000 08:01 2 /usr/lib/libc.so.6\n"
    )
    real_read_text = Path.read_text

    def _read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        return maps if str(self) == "/proc/self/maps" else real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    monkeypatch.setattr(Path, "read_text", _read_text)
    assert _libndi_row() == "  libndi                       loaded (/usr/lib/libndi.so.6)"


def test_runtime_versions_without_a_readable_maps_file_ask_the_ndi_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    real_read_text = Path.read_text

    def _unreadable(self: Path, *args: Any, **kwargs: Any) -> str:
        if str(self) == "/proc/self/maps":
            raise OSError(2, "No such file")
        return real_read_text(self, *args, **kwargs)

    from openfollow.video.inputs import ndi

    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    monkeypatch.setattr(Path, "read_text", _unreadable)
    monkeypatch.setattr(ndi, "_find_ndi_library", lambda: None)
    assert _libndi_row() == "  libndi                       [not present]"


def test_collect_video_capability_names_the_videotoolbox_decoders(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a Mac decodebin picks VideoToolbox; the list must show it beside the software decoder."""
    from types import SimpleNamespace

    present = {"vtdec_hw": 264, "vtdec": 256, "avdec_h264": 256}
    _fake_gst(
        monkeypatch,
        init=lambda _args: None,
        Rank=SimpleNamespace(NONE=0),
        ElementFactory=SimpleNamespace(
            find=lambda name: SimpleNamespace(get_rank=lambda: present[name]) if name in present else None
        ),
    )
    assert diag.collect_video_capability()[-1] == "  Video decoders:       vtdec_hw, vtdec, avdec_h264"


def test_system_health_leaves_the_pi_throttling_probe_out_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []
    monkeypatch.setattr(diag.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(diag, "_run", lambda cmd, **_k: ran.append(cmd) or (-1, "[unavailable: x not found]"))
    rows = diag.collect_system_health()
    assert not any(r.lstrip().startswith("throttling") for r in rows)
    assert ["vcgencmd", "get_throttled"] not in ran


def test_system_health_keeps_the_throttling_row_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Linux")
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, "throttled=0x0"))
    rows = diag.collect_system_health()
    assert f"  throttling                   {diag.decode_throttled('throttled=0x0')}" in rows


@pytest.mark.parametrize("sysname", ["Darwin", "Windows"])
def test_device_permissions_are_not_applicable_off_linux(monkeypatch: pytest.MonkeyPatch, sysname: str) -> None:
    asked: list[bool] = []

    def _states() -> dict[str, str]:
        asked.append(True)
        return {"system.set_clock": "needs_password"}

    monkeypatch.setattr(diag.platform, "system", lambda: sysname)
    rows = diag.collect_device_permissions(diag.DiagnosticsProviders(privilege_states=_states))
    assert rows == ["  [not applicable: the privilege grants are sudo rules on Linux]"]
    assert asked == []


_HOST_USB_JSON = """{
  "SPUSBDataType": [],
  "SPUSBHostDataType": [
    {"_name": "USB31Bus", "_items": [
      {"_name": "USB3.1 Hub", "USBDeviceKeyVendorID": "0x05E3", "USBDeviceKeyProductID": "0x0612",
       "USBDeviceKeyLinkSpeed": "5 Gb/s", "USBDeviceKeyVendorName": "GenesysLogic", "_items": [
        {"_name": "MIDI Mix", "USBDeviceKeyVendorID": "0x09E8", "USBDeviceKeyPID": "0x0031",
         "USBDeviceKeyLinkSpeed": "12 Mb/s", "USBDeviceKeyVendorName": "AKAI Pro",
         "USBDeviceKeySerialNumber": "A1"}
      ]}
    ]}
  ]
}"""


def test_collect_usb_devices_macos_reads_the_host_data_type(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []
    monkeypatch.setattr(diag, "_run", lambda cmd, **_k: asked.append(cmd) or (0, _HOST_USB_JSON))
    devices = diag.collect_usb_devices_macos()
    assert asked == [["system_profiler", "SPUSBDataType", "SPUSBHostDataType", "-json"]]
    assert devices == [
        diag.UsbDevice(
            vid="05e3", pid="0612", speed="5 Gb/s", name="USB3.1 Hub", manufacturer="GenesysLogic", is_hub=True
        ),
        diag.UsbDevice(vid="09e8", pid="0031", speed="12 Mb/s", name="MIDI Mix", manufacturer="AKAI Pro", serial="A1"),
    ]


def test_collect_usb_devices_macos_prefers_the_classic_listing_where_it_has_devices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both data types can list the same devices; one listing, never both."""
    import json as json_module

    data = json_module.loads(_HOST_USB_JSON)
    data["SPUSBDataType"] = [
        {"_name": "USB 3.1 Bus", "_items": [{"_name": "Webcam", "vendor_id": "0x046d", "product_id": "0x0892"}]}
    ]
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, json_module.dumps(data)))
    assert [d.name for d in diag.collect_usb_devices_macos() or []] == ["Webcam"]


@pytest.mark.parametrize("payload", ["[]", '"text"', "{}", '{"SPUSBThunderboltDataType": []}'])
def test_collect_usb_devices_macos_reads_a_listing_without_usb_as_a_failure(
    monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, payload))
    assert diag.collect_usb_devices_macos() is None


def test_collect_usb_devices_macos_skips_an_unread_entry_beside_a_device(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = (
        '{"SPUSBDataType": ["not a bus", {"_name": "Bus", "_items": [{"_name": "Webcam", "vendor_id": "0x046d"}]}]}'
    )
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, listing))
    assert [d.name for d in diag.collect_usb_devices_macos() or []] == ["Webcam"]


def test_collect_usb_devices_macos_reads_buses_with_nothing_below_as_none_attached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing = (
        '{"SPUSBDataType": [{"_name": "USB31Bus", "host_controller": "AppleT6000USBXHCI"}], "SPUSBHostDataType": []}'
    )
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, listing))
    assert diag.collect_usb_devices_macos() == []


@pytest.mark.parametrize(
    "host",
    [
        '[{"_name": "Bus", "_items": [{"_name": "Webcam", "SomeOtherVendorKey": "0x046d"}]}]',
        '[{"_name": "Bus", "_items": ["not a device", 7]}]',
        '[{"_name": "Bus", "host_controller": "XHCI", "_items": [{"_name": "Cam", "Vid": "0x046d"}]}]',
        '[{"_name": "MIDI Mix", "SomeOtherVendorKey": "0x09e8"}]',
        '["not a bus"]',
        "null",
    ],
    ids=["unknown-keys", "not-objects", "bus-of-unknown-keys", "flat-device", "not-a-bus", "null"],
)
def test_collect_usb_devices_macos_reads_entries_it_cannot_parse_as_unavailable(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    """A listing with entries but no readable device is not "none attached"."""
    listing = f'{{"SPUSBDataType": [], "SPUSBHostDataType": {host}}}'
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, listing))
    assert diag.collect_usb_devices_macos() is None


def test_collect_usb_devices_macos_skips_media_entries_that_are_not_volumes(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = (
        '{"SPUSBDataType": [{"_name": "Bus", "_items": [{"_name": "Stick", "vendor_id": "0x0781",'
        ' "Media": ["not a volume", {"bsd_name": "disk4"}, {"_name": "no bsd name"}]}]}]}'
    )
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, listing))
    assert [d.disks for d in diag.collect_usb_devices_macos() or []] == [("disk4",)]


@pytest.mark.parametrize(
    "result",
    [(1, "system_profiler failed"), (-1, "[unavailable: system_profiler timed out]"), (0, ""), (0, "not json")],
)
def test_collect_usb_devices_macos_reads_a_failed_call_as_unavailable_and_asks_once(
    monkeypatch: pytest.MonkeyPatch, result: tuple[int, str]
) -> None:
    asked: list[list[str]] = []
    monkeypatch.setattr(diag, "_run", lambda cmd, **_k: asked.append(cmd) or result)
    assert diag.collect_usb_devices_macos() is None
    assert asked == [["system_profiler", "SPUSBDataType", "SPUSBHostDataType", "-json"]]


# Recorded on macOS 15.7.4 (Apple silicon), serial numbers left out: devices sit under
# SPUSBDataType, names are padded, and SPUSBHostDataType answers empty.
_MACOS_15_USB_JSON = """{
  "SPUSBDataType": [
    {"_name": "USB31Bus", "host_controller": "AppleT6000USBXHCI", "_items": [
      {"_name": "USB3.0 Hub", "device_speed": "super_speed_plus", "location_id": "0x01200000 / 2",
       "manufacturer": "Intel Corporation.", "product_id": "0x0b40", "vendor_id": "0x8087  (Intel Corporation)",
       "_items": [
        {"_name": "USB3.1 Hub              ", "device_speed": "super_speed", "manufacturer": "VIA Labs, Inc.         ",
         "product_id": "0x0817", "vendor_id": "0x2109  (VIA Labs, Inc.)", "_items": [
          {"_name": "USB 10/100/1G/2.5G LAN", "device_speed": "super_speed", "manufacturer": "Realtek",
           "product_id": "0x8156", "vendor_id": "0x0bda  (Realtek Semiconductor Corp.)"}
        ]}
      ]},
      {"_name": "Magic Keyboard with Touch ID and Numeric Keypad", "device_speed": "full_speed",
       "manufacturer": "Apple Inc.", "product_id": "0x0322", "vendor_id": "apple_vendor_id"}
    ]}
  ],
  "SPUSBHostDataType": [

  ]
}"""


@pytest.mark.skipif(sys.platform != "darwin", reason="reads this Mac's own dyld image list")
def test_loaded_images_names_the_libraries_this_mac_process_has_loaded() -> None:
    images = diag._loaded_images()
    assert any(Path(image).name.startswith("libSystem") for image in images)
    assert all(image.startswith("/") for image in images)


def test_collect_usb_devices_macos_reads_a_real_macos_15_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, _MACOS_15_USB_JSON))
    devices = diag.collect_usb_devices_macos() or []
    assert [(d.vid, d.pid, d.name, d.manufacturer, d.speed, d.is_hub) for d in devices] == [
        ("8087", "0b40", "USB3.0 Hub", "Intel Corporation.", "10 Gb/s", True),
        ("2109", "0817", "USB3.1 Hub", "VIA Labs, Inc.", "5 Gb/s", True),
        ("0bda", "8156", "USB 10/100/1G/2.5G LAN", "Realtek", "5 Gb/s", False),
        ("05ac", "0322", "Magic Keyboard with Touch ID and Numeric Keypad", "Apple Inc.", "12 Mb/s", False),
    ]


def test_an_apple_device_keeps_its_row_in_line_with_the_usb_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, _MACOS_15_USB_JSON))
    rows = diag.collect_usb(diag.DiagnosticsProviders())
    speed_at = next(r for r in rows if "VID:PID" in r).index("Speed")
    apple = next(r for r in rows if "Magic Keyboard" in r)
    assert "05ac:0322" in apple
    assert apple[speed_at:].startswith("12 Mb/s")


@pytest.mark.parametrize(
    ("word", "shown"),
    [
        ("super_speed_plus_by_2", "20 Gb/s"),
        ("super_speed_limited", "5 Gb/s"),
        ("40 Gb/s", "40 Gb/s"),
        ("Up to 480 Mb/s", "480 Mb/s"),
        ("Limited to 5 Gb/s", "5 Gb/s"),
        ("Up to 123456 Mb/s", "?"),
        ("x" * 10, "x" * 10),
        ("x" * 11, "?"),
        ("warp_speed_of_tomorrow", "?"),
        ("", "?"),
    ],
)
def test_every_speed_word_keeps_its_row_in_line_with_the_usb_table(
    monkeypatch: pytest.MonkeyPatch, word: str, shown: str
) -> None:
    listing = {
        "SPUSBDataType": [{"_name": "Dock", "vendor_id": "0x2109", "product_id": "0x0817", "device_speed": word}]
    }
    monkeypatch.setattr(diag.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, json.dumps(listing)))
    rows = diag.collect_usb(diag.DiagnosticsProviders())
    heading = next(r for r in rows if "VID:PID" in r)
    dock = next(r for r in rows if "2109:0817" in r)
    assert dock[heading.index("Speed") :].startswith(shown)
    assert dock[heading.index("Name") :].startswith("Dock")


def test_collect_usb_lists_host_data_type_devices_in_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(diag, "_run", lambda *_a, **_k: (0, _HOST_USB_JSON))
    joined = "\n".join(diag.collect_usb(diag.DiagnosticsProviders(midi_port_names=lambda: ["MIDI Mix"])))
    assert "09e8:0031" in joined
    assert "MIDI: MIDI Mix" in joined


def test_collect_runtime_state_names_the_psn_axes_and_each_station_on_others() -> None:
    stats = _stats()
    stats["psn_axes"] = {
        "code": "X,Z,-Y",
        "group": "236.10.10.10",
        "differing_peers": [
            {"name": "Truss", "ip": "192.0.2.9", "code": "X,Y,Z", "group": "236.10.10.10"},
            {"name": "Old", "ip": "192.0.2.8", "code": "X,Y,Z", "group": ""},
        ],
    }
    rows = diag.collect_runtime_state(diag.DiagnosticsProviders(runtime_stats=lambda: stats))
    first = rows.index("  PSN axes:               X,Z,-Y on 236.10.10.10")
    assert rows[first + 1] == "    differs at Truss (192.0.2.9): X,Y,Z on 236.10.10.10"
    assert rows[first + 2] == "    differs at Old (192.0.2.8): X,Y,Z on ?"


def test_collect_discovery_names_each_peers_psn_axes() -> None:
    p = diag.DiagnosticsProviders(
        beacon_receiver_health=dict,
        known_peers=lambda: [
            {
                "name": "Truss",
                "ip": "192.0.2.9",
                "web_port": 80,
                "last_seen_age_s": "0.4",
                "psn_axes": "X,Z,Y",
                "psn_group": "236.10.10.10",
            },
            {"name": "Old", "ip": "192.0.2.8", "web_port": 80, "last_seen_age_s": "0.4", "psn_axes": ""},
        ],
    )
    rows = diag.collect_discovery(p)
    assert any(row.startswith("    Truss") and row.endswith("psn_axes=X,Z,Y  psn_group=236.10.10.10") for row in rows)
    assert any(row.startswith("    Old") and row.endswith("psn_axes=?  psn_group=?") for row in rows)
