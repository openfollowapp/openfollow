# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""An update installs offline only when every package it pulls in is already on the station: each ``Depends``
and ``Recommends`` relation, expanded as the release build expands it, must be one a released version shipped."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_DEBIAN = Path(__file__).resolve().parent.parent / "packaging" / "debian"
_BASELINE = _DEBIAN / "depends-baseline"
_ADDED = "# Added since"

# The relations v0.5.0 shipped, Recommends last.
_V0_5_0 = (
    "python3 (>= 3.13)",
    "python3 (<< 3.14)",
    "python3-gi",
    "python3-gi-cairo",
    "gir1.2-gstreamer-1.0",
    "gir1.2-gst-plugins-base-1.0",
    "gir1.2-gtk-3.0",
    "gir1.2-rsvg-2.0",
    "libgstreamer1.0-0",
    "gstreamer1.0-plugins-base",
    "gstreamer1.0-plugins-good",
    "gstreamer1.0-plugins-bad",
    "gstreamer1.0-libav",
    "gstreamer1.0-libcamera",
    "gstreamer1.0-gtk3",
    "gstreamer1.0-tools",
    "libglfw3",
    "libasound2t64",
    "cage",
    "seatd",
    "kanshi",
    "librsvg2-bin",
    "adwaita-icon-theme",
    "adduser",
    "libhidapi-hidraw0",
    "avahi-daemon",
    "xkb-data",
    "libxkbcommon0",
    "libegl1",
    "libgles2",
    "gir1.2-webkit2-4.1",
)


def _release_host() -> dict[str, str]:
    lines = (_DEBIAN / "release-build.env").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def _render(control_in: Path, python: str, alsa: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/sh", str(_DEBIAN / "render-control.sh"), str(control_in), "1.0", "arm64", python, alsa],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def _relations(control: str) -> list[str]:
    """The relations of a rendered control file's ``Depends`` and ``Recommends``, continuation lines joined."""
    fields = re.findall(r"^(?:Depends|Recommends):(.*(?:\n .*)*)", control, re.MULTILINE)
    assert fields
    return [" ".join(rel.split()) for field in fields for rel in field.split(",") if rel.strip()]


def _baseline(text: str) -> tuple[list[str], dict[str, str]]:
    """The relations listed, and each added one's reason ("" when it gives none), in file order."""
    listed: list[str] = []
    reasons: dict[str, str] = {}
    added = False
    for line in text.splitlines():
        if line.startswith(_ADDED):
            added = True
        relation, _, reason = line.partition("#")
        relation = " ".join(relation.split())
        if not relation:
            continue
        listed.append(relation)
        if added:
            reasons[relation] = reason.strip()
    return listed, reasons


def _unlisted(control_in: Path, baseline: str, host: dict[str, str] | None = None) -> list[str]:
    host = host or _release_host()
    rendered = _render(control_in, host["RELEASE_PYTHON"], host["RELEASE_ALSA_DEP"])
    assert rendered.returncode == 0, rendered.stderr
    listed, _ = _baseline(baseline)
    return [rel for rel in _relations(rendered.stdout) if rel not in listed]


def test_every_dependency_is_one_a_station_already_has() -> None:
    unlisted = _unlisted(_DEBIAN / "control.in", _BASELINE.read_text(encoding="utf-8"))
    assert unlisted == [], (
        f"control.in adds {unlisted}, which a station updating without internet may not have. If every station "
        "already has it, or the release notes tell operators to update with an internet connection, add it to "
        "packaging/debian/depends-baseline with the reason."
    )


def test_an_accepted_addition_says_why() -> None:
    _, reasons = _baseline(_BASELINE.read_text(encoding="utf-8"))
    assert [rel for rel, reason in reasons.items() if not reason] == []


def test_the_baseline_opens_with_exactly_what_v0_5_0_shipped() -> None:
    """Anything else is an addition, which has to say why."""
    listed, reasons = _baseline(_BASELINE.read_text(encoding="utf-8"))
    assert listed[: len(listed) - len(reasons)] == list(_V0_5_0)


@pytest.fixture
def control_in(tmp_path: Path) -> Path:
    path = tmp_path / "control.in"
    path.write_text(
        "Package: openfollow\nVersion: @VERSION@\nArchitecture: @ARCH@\n"
        "Depends: @PYTHON_DEP@, cage,\n @ALSA_DEP@, seatd\nRecommends: extra\nDescription: x\n",
        encoding="utf-8",
    )
    return path


_SEED = "python3 (>= 3.13)\npython3 (<< 3.14)\ncage\nlibasound2t64\nseatd\nextra\n"


def test_listed_relations_pass(control_in: Path) -> None:
    assert _unlisted(control_in, _SEED) == []


def test_a_new_package_fails(control_in: Path) -> None:
    control_in.write_text(control_in.read_text(encoding="utf-8").replace("seatd", "seatd, network-manager"))
    assert _unlisted(control_in, _SEED) == ["network-manager"]


def test_a_changed_relation_fails_like_a_new_package(control_in: Path) -> None:
    control_in.write_text(control_in.read_text(encoding="utf-8").replace("cage,", "cage (>= 0.2),"))
    assert _unlisted(control_in, _SEED) == ["cage (>= 0.2)"]


def test_a_new_python_fails(control_in: Path) -> None:
    """The release host decides the Python relation, so moving it is an addition too."""
    host = {"RELEASE_PYTHON": "3.14", "RELEASE_ALSA_DEP": "libasound2t64"}
    assert _unlisted(control_in, _SEED, host) == ["python3 (>= 3.14)", "python3 (<< 3.15)"]


def test_a_new_recommends_fails(control_in: Path) -> None:
    """A station updating with the updater of v0.5.0 or older installs it."""
    control_in.write_text(
        control_in.read_text(encoding="utf-8").replace("Recommends: extra", "Recommends: extra, more")
    )
    assert _unlisted(control_in, _SEED) == ["more"]


@pytest.mark.parametrize(
    ("python", "relation"),
    [("3.13", "python3 (>= 3.13), python3 (<< 3.14)"), ("3.9", "python3 (>= 3.9), python3 (<< 3.10)")],
)
def test_the_python_relation_spans_one_minor_version(control_in: Path, python: str, relation: str) -> None:
    rendered = _render(control_in, python, "a")
    assert rendered.stdout.splitlines()[3] == f"Depends: {relation}, cage,"
    assert rendered.stdout.splitlines()[1:3] == ["Version: 1.0", "Architecture: arm64"]


@pytest.mark.parametrize("python", ["3", "3.", ".13", "3.1x", "3.13.1", "3..1", ""])
def test_a_python_that_is_not_x_y_is_refused(control_in: Path, python: str) -> None:
    rendered = _render(control_in, python, "a")
    assert rendered.returncode == 2
    assert rendered.stdout == ""


def _check_host(python: str, alsa: str, *, release: bool) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS"}
    if release:
        env["GITHUB_ACTIONS"] = "true"
    return subprocess.run(
        ["/bin/sh", str(_DEBIAN / "check-release-host.sh"), python, alsa],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=10,
    )


@pytest.mark.parametrize("release", [True, False])
def test_the_release_host_builds(release: bool) -> None:
    host = _release_host()
    result = _check_host(host["RELEASE_PYTHON"], host["RELEASE_ALSA_DEP"], release=release)
    assert (result.returncode, result.stderr) == (0, "")


@pytest.mark.parametrize(("python", "alsa"), [("3.12", None), (None, "libasound2")])
def test_a_release_on_another_host_is_refused(python: str | None, alsa: str | None) -> None:
    host = _release_host()
    result = _check_host(python or host["RELEASE_PYTHON"], alsa or host["RELEASE_ALSA_DEP"], release=True)
    assert result.returncode == 1
    assert "ERROR" in result.stderr


def test_a_local_build_on_another_host_only_warns() -> None:
    result = _check_host("3.12", "libasound2", release=False)
    assert result.returncode == 0
    assert "WARNING: host has python 3.12 and libasound2" in result.stderr


def test_the_deb_build_uses_both() -> None:
    script = (_DEBIAN.parent / "build-deb.sh").read_text(encoding="utf-8")
    assert 'check-release-host.sh" "$PYVER" "$ALSA_DEP" || exit 1' in script
    assert 'render-control.sh" "$DEBIAN_DIR/control.in" "$deb_version" "$ARCH" "$PYVER" "$ALSA_DEP"' in script
    assert "@PYTHON_DEP@" not in script
