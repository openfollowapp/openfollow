# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""``packaging/debian/apply-update.sh`` run for real against stub ``apt-get`` /
``systemctl`` commands, so what it asks apt to do is checked, not just how it
is launched."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

import openfollow

pytestmark = pytest.mark.unit

_SCRIPT = Path(openfollow.__file__).resolve().parent.parent / "packaging" / "debian" / "apply-update.sh"
_STATE_LINE = "STATE_FILE=/var/lib/openfollow/update-state.json"


def _run(
    tmp_path: Path,
    *,
    apt_exit: int = 0,
    apt_output: str = "",
    systemctl_exit: int = 0,
    systemctl_exits: dict[str, int] | None = None,
    dpkg_exit: int = 0,
    fetch_exit: int = 0,
    fetch_output: str = "",
    locale_aware: bool = False,
    unit_state: str = "active",
) -> tuple[list[str], dict]:
    """Run the script against stubs; ``systemctl_exits`` overrides ``systemctl_exit`` per subcommand, and the
    ``fetch_*`` values answer apt's ``--download-only`` run. A ``locale_aware`` apt answers in German unless
    ``LC_ALL=C``. ``unit_state`` is what systemd says about openfollow.service after the install."""
    if not _SCRIPT.is_file():
        pytest.skip("no packaging/debian/apply-update.sh in this tree")
    source = _SCRIPT.read_text(encoding="utf-8")
    assert source.count(_STATE_LINE) == 1
    state = tmp_path / "update-state.json"
    # The real path is the live station's state dir, which the gate host has.
    script = tmp_path / "apply-update.sh"
    script.write_text(source.replace(_STATE_LINE, f"STATE_FILE={state}"), encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    # ``systemctl start`` also logs the recorded state, so the order of the two can be checked.
    seen_at_start = f'[ "$1" = start ] && echo "state at start: $(cat "{state}")" >> "{calls}"\n'
    state_after = f'[ "$1" = show ] && {{ echo "{unit_state}"; exit 0; }}\n'
    per_verb = "".join(f'[ "$1" = {verb} ] && exit {code}\n' for verb, code in (systemctl_exits or {}).items())
    fetch = tmp_path / "fetch-output"
    fetch.write_text(fetch_output, encoding="utf-8")
    german = '[ "$LC_ALL" = C ] || { echo "E: Fehlschlag beim Holen von http://x/pool/a_1_all.deb"; exit 100; }; '
    fetching = (
        f'case "$*" in *--download-only*) {german if locale_aware else ""}cat "{fetch}"; exit {fetch_exit} ;; esac\n'
    )
    stubs = (("apt-get", apt_exit, apt_output), ("systemctl", systemctl_exit, ""), ("dpkg", dpkg_exit, ""))
    for name, code, output in stubs:
        stub = bin_dir / name
        stub.write_text(
            f'#!/bin/sh\necho "{name} $*" >> "{calls}"\n'
            + (state_after + seen_at_start + per_verb if name == "systemctl" else "")
            + (fetching if name == "apt-get" else "")
            + f'printf "%s\\n" "{output}"\nexit {code}\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)

    # The script refuses any package outside this prefix.
    fd, spec = tempfile.mkstemp(prefix="openfollow-update-", suffix=".deb", dir="/tmp")
    os.close(fd)
    try:
        result = subprocess.run(
            ["/bin/sh", str(script), spec],
            env={**os.environ, "LC_ALL": "de_DE.UTF-8", "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
            check=False,
            timeout=30,
        )
    finally:
        spec_left = Path(spec).exists()
        Path(spec).unlink(missing_ok=True)
    assert not spec_left, "the staged package must be removed whatever the outcome"
    recorded = json.loads(state.read_text(encoding="utf-8"))
    # The transient unit's exit status is what the journal shows support.
    assert (result.returncode != 0) == (recorded["state"] == "failed")
    return calls.read_text(encoding="utf-8").splitlines(), recorded


def _install(calls: list[str]) -> str:
    (install,) = [line for line in calls if line.startswith("apt-get ") and "--download-only" not in line]
    return install


def test_installs_even_when_that_version_is_already_installed(tmp_path: Path) -> None:
    # Without --reinstall apt skips a package at the installed version and still
    # exits 0, so a same-version offline install reported success and changed nothing.
    calls, state = _run(tmp_path)
    apt = _install(calls)
    assert "--reinstall" in apt.split()
    assert "--allow-downgrades" in apt.split()
    assert state["state"] == "restarting"


def test_a_conffile_the_operator_changed_never_stops_the_install(tmp_path: Path) -> None:
    """dpkg asks about a conffile changed on both sides, and nothing answers that
    prompt here: the install would end at it. The operator's version is kept and
    an unchanged one takes the update."""
    calls, _state = _run(tmp_path)
    apt = _install(calls).split()
    assert "Dpkg::Options::=--force-confdef" in apt
    assert "Dpkg::Options::=--force-confold" in apt
    assert "Dpkg::Options::=--force-confnew" not in apt


def _orders(calls: list[str]) -> list[str]:
    """The ``systemctl`` calls that change something."""
    return [line for line in calls if line.startswith("systemctl ") and " show " not in line]


@pytest.mark.parametrize("unit_state", ["active", "activating", "reloading"])
def test_a_service_postinst_started_is_left_alone(tmp_path: Path, unit_state: str) -> None:
    """A restart would stop the new version while it is still starting, and a start brings back the boot splash the
    unit wants, which then runs beside the session."""
    calls, state = _run(tmp_path, unit_state=unit_state)
    assert _orders(calls) == []
    assert state["state"] == "restarting"


@pytest.mark.parametrize("unit_state", ["inactive", "failed", "deactivating", ""])
def test_a_service_that_does_not_run_after_the_install_is_started(tmp_path: Path, unit_state: str) -> None:
    calls, state = _run(tmp_path, unit_state=unit_state)
    assert _orders(calls) == ["systemctl start openfollow.service"]
    assert state["state"] == "restarting"


def test_a_failed_start_is_reported(tmp_path: Path) -> None:
    _calls, state = _run(tmp_path, systemctl_exit=1, unit_state="inactive")
    assert state["state"] == "failed"
    assert state["message"] == "Start failed. Service may need manual attention."


_DPKG_ERROR = "E: Sub-process /usr/bin/dpkg returned an error code (1)"


def test_a_failed_install_brings_the_station_back(tmp_path: Path) -> None:
    """prerm stopped the units and postinst never ran, so nothing else would start them."""
    calls, state = _run(tmp_path, apt_exit=100, apt_output=_DPKG_ERROR)
    assert state["state"] == "failed"
    assert state["message"] == "Update failed."
    assert _DPKG_ERROR in state["error"]
    recovery = [line for line in calls if not line.startswith(("apt-get ", "state at start"))]
    assert recovery == [
        "dpkg --force-confdef --force-confold --configure -a",
        "systemctl daemon-reload",
        "systemctl enable openfollow.service openfollow-splash.service",
        "systemctl start openfollow.service",
    ]


@pytest.mark.parametrize(
    ("failing", "kwargs"),
    [
        ("dpkg --force-confdef --force-confold --configure -a", {"dpkg_exit": 1}),
        ("systemctl daemon-reload", {"systemctl_exits": {"daemon-reload": 1}}),
        ("systemctl enable openfollow.service openfollow-splash.service", {"systemctl_exits": {"enable": 1}}),
    ],
    ids=["configure", "daemon-reload", "enable"],
)
def test_a_failed_recovery_step_still_starts_the_station(tmp_path: Path, failing: str, kwargs: dict) -> None:
    """A package that cannot be configured is the likeliest reason the install failed at all."""
    calls, state = _run(tmp_path, apt_exit=100, apt_output=_DPKG_ERROR, **kwargs)
    assert failing in calls
    assert calls[-2:] == ["systemctl start openfollow.service", calls[-1]]
    assert calls[-1].startswith("state at start: ")
    assert (state["state"], state["message"]) == ("failed", "Update failed.")
    assert _DPKG_ERROR in state["error"]


def test_the_failure_is_recorded_before_the_station_starts(tmp_path: Path) -> None:
    """A starting app that read ``running`` would take itself for the update and open What's new."""
    calls, _state = _run(tmp_path, apt_exit=100, apt_output=_DPKG_ERROR)
    (seen,) = [line for line in calls if line.startswith("state at start: ")]
    assert json.loads(seen.removeprefix("state at start: "))["state"] == "failed"


def test_a_station_that_cannot_start_again_says_so(tmp_path: Path) -> None:
    _calls, state = _run(tmp_path, apt_exit=100, apt_output=_DPKG_ERROR, systemctl_exit=1)
    assert state["state"] == "failed"
    assert state["message"] == "Update failed, and OpenFollow could not be started again."
    assert _DPKG_ERROR in state["error"]


# What apt printed on Debian 13 for a package needing two that are not installed, with no network.
_FETCH_FAILED = """\
Err:2 http://deb.debian.org/debian trixie/main arm64 cowsay all 3.03+dfsg2-8
  Could not connect to 192.0.2.1:80 (192.0.2.1). - connect (111: Connection refused)
E: Failed to fetch http://deb.debian.org/debian/pool/main/c/cowsay/cowsay_3.03%2bdfsg2-8_all.deb  Could not connect
E: Failed to fetch http://deb.debian.org/debian/pool/main/s/sl/sl_5.02-1%2bb1_arm64.deb  Unable to connect
E: Some files failed to download
"""
# ...and for one apt does not know at all.
_NOT_INSTALLABLE = """\
The following packages have unmet dependencies:
 openfollow : Depends: no-such-pkg but it is not installable
E: Unable to correct problems, you have held broken packages.
   2. openfollow:arm64=9.9.9 Depends no-such-pkg
"""
# ...and for a version of one it does not know.
_VERSIONED_NOT_INSTALLABLE = """\
 satisfy:command-line : Depends: no-such-pkg (>= 2.0) but it is not installable
E: Unable to correct problems, you have held broken packages.
"""
_OFFLINE = ": connect the station to the internet and update again."


def test_the_update_is_fetched_before_anything_is_installed(tmp_path: Path) -> None:
    calls, _state = _run(tmp_path)
    apt = [line for line in calls if line.startswith("apt-get ")]
    assert len(apt) == 2
    assert "--download-only" in apt[0].split()
    assert apt[1] == _install(calls)
    assert apt[0].split()[-1] == apt[1].split()[-1]


def test_no_recommends_is_installed(tmp_path: Path) -> None:
    """An offline station could not download one."""
    calls, _state = _run(tmp_path)
    apt = [line.split() for line in calls if line.startswith("apt-get ")]
    assert len(apt) == 2
    assert all("--no-install-recommends" in line for line in apt)


@pytest.mark.parametrize(
    ("output", "needs"),
    [
        (_FETCH_FAILED, "cowsay, sl"),
        (_NOT_INSTALLABLE, "no-such-pkg"),
        (_VERSIONED_NOT_INSTALLABLE, "no-such-pkg"),
    ],
    ids=["fetch", "unknown", "versioned"],
)
def test_a_package_the_station_lacks_stops_the_update_before_it_starts(tmp_path: Path, output: str, needs: str) -> None:
    """Nothing is installed, stopped or restarted: the station keeps running the version it has."""
    calls, state = _run(tmp_path, fetch_exit=100, fetch_output=output)
    assert state["state"] == "failed"
    assert state["message"] == f"This update needs {needs}{_OFFLINE}"
    assert state["error"].startswith("E: ")
    assert [line for line in calls if not line.startswith("apt-get ")] == []
    assert len(calls) == 1


def test_apt_is_read_untranslated(tmp_path: Path) -> None:
    """A station with a German locale still names what it lacks."""
    _calls, state = _run(tmp_path, fetch_exit=100, fetch_output=_FETCH_FAILED, locale_aware=True)
    assert state["message"] == f"This update needs cowsay, sl{_OFFLINE}"


def test_a_plus_in_a_package_name_is_read_back(tmp_path: Path) -> None:
    output = "E: Failed to fetch http://deb.example/pool/libs/libsigc%2b%2b-2.0-0v5_2.12_arm64.deb  x\n"
    _calls, state = _run(tmp_path, fetch_exit=100, fetch_output=output)
    assert state["message"] == f"This update needs libsigc++-2.0-0v5{_OFFLINE}"


def test_a_conflict_is_not_a_missing_package(tmp_path: Path) -> None:
    """No internet connection mends a version conflict or a held package."""
    output = (
        " openfollow : Depends: python3 (< 3.14) but 3.14.1-1 is to be installed\n"
        "              Depends: seatd but it is not going to be installed\n"
        "E: Unable to correct problems, you have held broken packages.\n"
    )
    calls, state = _run(tmp_path, fetch_exit=100, fetch_output=output)
    assert "This update needs" not in state["message"]
    assert any(line.startswith("apt-get ") and "--download-only" not in line for line in calls)


def test_a_fetch_failure_naming_no_package_is_left_to_the_install(tmp_path: Path) -> None:
    """A full cache disk is not a missing package; the install reports its own failure."""
    calls, state = _run(
        tmp_path, fetch_exit=100, fetch_output="E: You don't have enough free space in /var/cache/apt/archives/."
    )
    assert any(line.startswith("apt-get ") and "--download-only" not in line for line in calls)
    assert state["state"] == "restarting"


def test_the_package_itself_is_never_named_as_missing(tmp_path: Path) -> None:
    output = "E: Failed to fetch http://deb.example/pool/o/openfollow/openfollow_9.9.9_arm64.deb  Unable to connect\n"
    _calls, state = _run(tmp_path, fetch_exit=100, fetch_output=output)
    assert state["state"] == "restarting"
