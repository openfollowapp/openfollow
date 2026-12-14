# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The FQDN a station answers to and shows: its config's, or on macOS the Mac's own name."""

from __future__ import annotations

import socket

import pytest

from openfollow import station_fqdn

pytestmark = pytest.mark.unit

# Before the suite's own fixture reads every host as one whose config names the station.
_MACOS_OWNS_FQDN = station_fqdn.macos_owns_fqdn


@pytest.mark.parametrize(
    ("host", "name"),
    [
        ("Studio-Mac.Venue.Example.", "studio-mac.venue.example"),
        ("studio-mac.fritz.box", "studio-mac.fritz.box"),
        ("Studio-Mac.local", ""),
        ("studio-mac", ""),
        ("", ""),
    ],
    ids=["set-name", "network-name", "bonjour-only", "short-name", "none"],
)
def test_the_system_name_counts_only_as_a_full_name(monkeypatch: pytest.MonkeyPatch, host: str, name: str) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: host)
    assert station_fqdn.system_fqdn() == name


@pytest.mark.parametrize(("owns", "used"), [(True, "studio-mac.venue.example"), (False, "of-1.stage.example.com")])
def test_macos_answers_to_its_own_name_and_any_other_host_to_its_config(
    monkeypatch: pytest.MonkeyPatch, owns: bool, used: str
) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: "studio-mac.venue.example")
    monkeypatch.setattr(station_fqdn, "macos_owns_fqdn", lambda: owns)
    assert station_fqdn.fqdn_in_use("of-1.stage.example.com") == used


@pytest.mark.parametrize(("platform", "owns"), [("darwin", True), ("linux", False)])
def test_only_macos_names_the_station_itself(monkeypatch: pytest.MonkeyPatch, platform: str, owns: bool) -> None:
    monkeypatch.setattr(station_fqdn.sys, "platform", platform)
    assert _MACOS_OWNS_FQDN() is owns
