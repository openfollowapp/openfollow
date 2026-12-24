# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""What the .deb's prerm and postinst leave of the units when dpkg aborts, upgrades or removes."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import openfollow

pytestmark = pytest.mark.unit

_DEBIAN = Path(openfollow.__file__).resolve().parent.parent / "packaging" / "debian"
_BOTH = "openfollow.service openfollow-splash.service"
_STOP = f"stop {_BOTH}"
_DISABLE = f"disable {_BOTH}"
_ENABLE = f"enable {_BOTH}"
_START = ["daemon-reload", "start openfollow.service"]


def _systemctl_calls(
    tmp_path: Path, script: str, action: str, *, booted: bool = True, env: dict[str, str] | None = None
) -> list[str]:
    source = _DEBIAN / script
    if not source.is_file():
        pytest.skip(f"no packaging/debian/{script} in this tree")
    systemd = tmp_path / "systemd"
    if booted:
        systemd.mkdir()
    text = source.read_text(encoding="utf-8")
    assert "/run/systemd/system" in text
    rendered = tmp_path / script
    rendered.write_text(text.replace("/run/systemd/system", str(systemd)), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls"
    log.touch()
    stub = bin_dir / "systemctl"
    # Fails, as it may on a half-installed package: the script must not.
    stub.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\nexit 1\n', encoding="utf-8")
    stub.chmod(0o755)
    done = subprocess.run(
        ["/bin/sh", str(rendered), action, "0.7.0"],
        env={"PATH": str(bin_dir), **(env or {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    return log.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("action", "expected"),
    [("upgrade", [_STOP]), ("deconfigure", [_STOP]), ("remove", [_STOP, _DISABLE])],
)
def test_only_a_removal_disables_the_units(tmp_path: Path, action: str, expected: list[str]) -> None:
    assert _systemctl_calls(tmp_path, "prerm", action) == expected


@pytest.mark.parametrize(
    ("action", "expected"),
    [("abort-upgrade", _START), ("abort-deconfigure", _START), ("abort-remove", [_ENABLE, *_START])],
)
def test_an_abort_starts_the_version_that_stays(tmp_path: Path, action: str, expected: list[str]) -> None:
    assert _systemctl_calls(tmp_path, "postinst", action) == expected


def test_an_abort_without_a_running_systemd_starts_nothing(tmp_path: Path) -> None:
    assert _systemctl_calls(tmp_path, "postinst", "abort-upgrade", booted=False) == []


def test_an_abort_in_an_app_update_leaves_the_start_to_the_updater(tmp_path: Path) -> None:
    """An app started before the failure is recorded takes the update for a finished one."""
    updater = (_DEBIAN / "apply-update.sh").read_text(encoding="utf-8")
    assert updater.index("export OPENFOLLOW_APPLY_UPDATE=1") < updater.index("if ! out=$($APT_INSTALL")
    env = {"OPENFOLLOW_APPLY_UPDATE": "1"}
    assert _systemctl_calls(tmp_path, "postinst", "abort-upgrade", env=env) == []
