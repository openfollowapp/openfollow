# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Invariant: a Cage kiosk launcher that backgrounds kanshi must not `exec` the
app, and must tear kanshi down when the app exits.

The web-UI restart calls ``sys.exit`` and relies on Cage exiting so systemd
(``Restart=always``) respawns a fresh session. A backgrounded ``kanshi`` keeps
the Cage Wayland session non-empty, so with ``exec python`` Cage stayed alive
after the app process died – zombie app, black screen, no respawn. Running the
app in the foreground and killing kanshi on exit empties the session so Cage
exits cleanly. This guards every Cage launcher against reintroducing the
``kanshi & exec <app>`` shape.
"""

from __future__ import annotations

import inspect
import os
import re
import signal
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def _repo_root() -> Path:
    here = Path(inspect.getsourcefile(_repo_root) or "")
    return here.resolve().parents[1]


# Every file that launches the app under Cage – the shell / template launchers
# plus the self-install systemd unit rendered by the privilege broker.
_LAUNCHERS = (
    "packaging/debian/session.sh",
    "scripts/ansible/templates/openfollow.service.j2",
    "config/openfollow.service",
    "scripts/run-on-display.sh",
    "openfollow/privilege/systemd_unit.py",
)


def _launcher_text(rel: str) -> str:
    """The privilege broker's self-install unit builds its command in Python, so
    render it rather than grepping the source."""
    if rel == "openfollow/privilege/systemd_unit.py":
        from openfollow.privilege.systemd_unit import render_service_unit

        return render_service_unit(
            user="openfollow",
            uid=1000,
            repo_dir=Path("/opt/openfollow"),
            poetry_bin=Path("/usr/bin/poetry"),
        )
    return (_repo_root() / rel).read_text()


def _cage_commands(rel: str) -> list[str]:
    """Return each Cage invocation in a launcher, with shell line continuations
    collapsed so a wrapped command is one string."""
    joined = _launcher_text(rel).replace("\\\n", " ")
    return [ln.strip() for ln in joined.splitlines() if "/usr/bin/cage" in ln or re.search(r"\bcage\b --", ln)]


def test_launchers_exist_and_are_found() -> None:
    for rel in _LAUNCHERS:
        assert (_repo_root() / rel).is_file(), rel
    # At least the two kanshi-backgrounding launchers must be present.
    assert _cage_commands("packaging/debian/session.sh")
    assert _cage_commands("scripts/ansible/templates/openfollow.service.j2")


@pytest.mark.parametrize("rel", _LAUNCHERS)
def test_no_kanshi_background_then_exec_app(rel: str) -> None:
    """The regression shape: backgrounding kanshi and then ``exec``-ing the app
    leaves Cage alive after the app dies. Forbid it in every launcher."""
    for cmd in _cage_commands(rel):
        assert not re.search(r"kanshi\b.*&.*\bexec\b", cmd), (
            f"{rel}: backgrounded kanshi followed by `exec` – Cage will not exit when the app dies:\n  {cmd}"
        )


@pytest.mark.parametrize(
    "rel",
    (
        "packaging/debian/session.sh",
        "scripts/ansible/templates/openfollow.service.j2",
        "openfollow/privilege/systemd_unit.py",
    ),
)
def test_kanshi_launcher_tears_down_on_app_exit(rel: str) -> None:
    """A launcher that backgrounds kanshi must (a) run the app in the foreground,
    (b) kill the backgrounded job on exit so the Cage session empties, and
    (c) preserve the app's exit code so the kill doesn't mask a crash."""
    cmds = [c for c in _cage_commands(rel) if "kanshi" in c]
    assert cmds, f"{rel}: expected a kanshi-backgrounding Cage command"
    for cmd in cmds:
        assert "&" in cmd, f"{rel}: kanshi should be backgrounded:\n  {cmd}"
        assert 'kill "$!"' in cmd, (
            f"{rel}: must kill the backgrounded kanshi when the app exits so Cage exits and systemd respawns:\n  {cmd}"
        )
        # The kill must be non-fatal: capture the app's exit status before it
        # and re-emit it, so a crashing app isn't masked by the kill succeeding
        # (and a clean exit isn't reported as failure when kanshi already died).
        assert "rc=$?" in cmd, f"{rel}: capture the app exit status before kill:\n  {cmd}"
        assert "exit $rc" in cmd, f"{rel}: re-emit the app exit code after killing kanshi:\n  {cmd}"


def _kiosk_env_source(rel: str) -> str:
    """Return the text that sets a launcher's environment. ``session.sh``
    inherits the .deb unit's, so its unit is read in its place."""
    if rel == "packaging/debian/session.sh":
        return _launcher_text("packaging/debian/openfollow.service")
    return _launcher_text(rel)


@pytest.mark.parametrize("rel", _LAUNCHERS)
def test_launcher_marks_the_kiosk_session(rel: str) -> None:
    """Every Cage launcher hands the app the kiosk flag, so the window is
    fullscreen on any host, not only on a Pi."""
    from openfollow.services import KIOSK_ENV

    lines = [ln.strip() for ln in _kiosk_env_source(rel).splitlines()]
    assert f"Environment={KIOSK_ENV}=1" in lines or f"export {KIOSK_ENV}=1" in lines, rel


# --- the keyboard layout the packaged session starts Cage with ----------------

_SESSION = "packaging/debian/session.sh"
_HELPER = "/usr/share/openfollow/keyboard-layout"
_RUNTIME_DIR = '"/run/user/$(id -u)"'
_LAYOUT_ENV = (
    "XKB_DEFAULT_LAYOUT",
    "XKB_DEFAULT_VARIANT",
    "XKB_DEFAULT_MODEL",
    "XKB_DEFAULT_OPTIONS",
    "OPENFOLLOW_KEYBOARD_SOURCE",
)


def _run_session(tmp_path: Path, helper: str | None) -> dict[str, str]:
    """Run the packaged launcher with a stub Cage and a stub layout helper.

    ``helper`` is the stub's shell body; ``None`` leaves no helper at all.
    Returns the layout variables Cage was started with.
    """
    text = (_repo_root() / _SESSION).read_text()
    for literal in ("/usr/bin/cage", _HELPER, _RUNTIME_DIR):
        assert literal in text, f"session.sh no longer names {literal}"
    seen = tmp_path / "cage-env"
    cage = tmp_path / "cage"
    cage.write_text(f'#!/bin/sh\nenv > "{seen}"\n')
    cage.chmod(0o755)
    helper_path = tmp_path / "keyboard-layout"
    if helper is not None:
        helper_path.write_text("#!/bin/sh\n" + helper)
        helper_path.chmod(0o755)
    script = tmp_path / "session.sh"
    script.write_text(
        text.replace("/usr/bin/cage", str(cage))
        .replace(_HELPER, str(helper_path))
        .replace(_RUNTIME_DIR, f'"{tmp_path}"')
    )
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    subprocess.run(["sh", str(script)], cwd=tmp_path, env=env, check=True, timeout=10)
    lines = seen.read_text().splitlines()
    return {k: v for k, _, v in (line.partition("=") for line in lines) if k in _LAYOUT_ENV}


def _helper_printing(*lines: str) -> str:
    return "".join(f"printf '%s\\n' '{line}'\n" for line in lines)


def test_the_session_starts_cage_in_the_stations_layout(tmp_path: Path) -> None:
    helper = _helper_printing("layout=de", "variant=nodeadkeys", "source=config", "model=", "options=")
    assert _run_session(tmp_path, helper) == {
        "XKB_DEFAULT_LAYOUT": "de",
        "XKB_DEFAULT_VARIANT": "nodeadkeys",
        "OPENFOLLOW_KEYBOARD_SOURCE": "config",
    }


@pytest.mark.parametrize(("layout", "source"), [("gb", "system"), ("de", "config"), ("us", "default")])
def test_the_session_passes_the_system_keyboard_through(tmp_path: Path, layout: str, source: str) -> None:
    helper = _helper_printing(
        f"layout={layout}", "variant=", f"source={source}", "model=pc105", "options=grp:alt_shift_toggle,ctrl:nocaps"
    )
    assert _run_session(tmp_path, helper) == {
        "XKB_DEFAULT_LAYOUT": layout,
        "XKB_DEFAULT_MODEL": "pc105",
        "XKB_DEFAULT_OPTIONS": "grp:alt_shift_toggle,ctrl:nocaps",
        "OPENFOLLOW_KEYBOARD_SOURCE": source,
    }


def test_the_session_asks_the_helper_about_the_apps_own_config(tmp_path: Path) -> None:
    """The app reads ``config.toml`` from the working directory; the helper must read the same file."""
    helper = 'printf "layout=us\\nsource=default\\n"; [ "$1 $2" = "env config.toml" ] || exit 1\n'
    assert _run_session(tmp_path, helper)["XKB_DEFAULT_LAYOUT"] == "us"


@pytest.mark.parametrize(
    "helper",
    [
        None,  # not installed
        "exit 1\n",  # failed
        _helper_printing("variant=nodeadkeys", "source=config"),  # no layout
        _helper_printing("layout=de"),  # no source
    ],
)
def test_without_an_answer_the_session_exports_nothing_about_the_layout(tmp_path: Path, helper: str | None) -> None:
    """Cage then starts in its own default, and the web UI hides a setting that could not take effect."""
    assert _run_session(tmp_path, helper) == {}


def test_the_session_never_evaluates_what_the_helper_prints(tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    helper = _helper_printing(
        f"layout=de$(touch {marker})",
        f"variant=`touch {marker}`",
        "source=config;id",
        "model=pc105 x",
        f"options=a;touch {marker}",
        f"XKB_DEFAULT_LAYOUT=$(touch {marker})",
    )
    assert _run_session(tmp_path, helper) == {}
    assert not marker.exists()


def test_the_session_ignores_a_bad_value_but_keeps_the_good_ones(tmp_path: Path) -> None:
    helper = _helper_printing("layout=de", "variant=no dead", "source=config", "options=a b")
    assert _run_session(tmp_path, helper) == {"XKB_DEFAULT_LAYOUT": "de", "OPENFOLLOW_KEYBOARD_SOURCE": "config"}


# --- the display the packaged session gives Cage ------------------------------

_CARDS = "/dev/dri/card*"
_ATTEMPTS = "openfollow-kiosk-attempts"
_NORMAL = ("drm,libinput", "gles2", None)
_SOFTWARE = ("drm,libinput", "pixman", "software")


def _try_display(tmp_path: Path, *, card: bool = True, works: bool = False) -> tuple[tuple[str | None, ...], str]:
    """One start of the unit: the backends, renderer and fallback Cage got, and what the session logged.

    ``works`` runs the session's own command, as Cage does once it has a display.
    """
    text = (_repo_root() / _SESSION).read_text()
    for literal in (_CARDS, "/opt/openfollow/venv/bin/python -m openfollow.main"):
        assert literal in text, f"session.sh no longer names {literal}"
    dri = tmp_path / "dri"
    dri.mkdir(exist_ok=True)
    (dri / "card0").unlink(missing_ok=True)
    if card:
        (dri / "card0").touch()
    seen = tmp_path / "cage-env"
    cage = tmp_path / "cage"
    run_command = 'shift; exec "$@"' if works else "exit 1"
    cage.write_text(f'#!/bin/sh\nenv > "{seen}"\n{run_command}\n')
    cage.chmod(0o755)
    script = tmp_path / "session.sh"
    script.write_text(
        text.replace("/usr/bin/cage", str(cage))
        .replace(_HELPER, str(tmp_path / "no-helper"))
        .replace(_RUNTIME_DIR, f'"{tmp_path}"')
        .replace(_CARDS, f"{dri}/card*")
        .replace("/opt/openfollow/venv/bin/python -m openfollow.main", "true")
    )
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "WLR_BACKENDS": "drm,libinput",
        "WLR_RENDERER": "gles2",
        "OPENFOLLOW_KIOSK_DISPLAY": "stale",
    }
    run = subprocess.run(["sh", str(script)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    got = dict(line.partition("=")[::2] for line in seen.read_text().splitlines())
    return tuple(got.get(k) for k in ("WLR_BACKENDS", "WLR_RENDERER", "OPENFOLLOW_KIOSK_DISPLAY")), run.stderr


def test_a_device_cage_cannot_use_ends_in_software_then_no_screen_then_starts_over(tmp_path: Path) -> None:
    tries = [_try_display(tmp_path) for _ in range(5)]
    assert [got for got, _ in tries] == [_NORMAL, _NORMAL, _SOFTWARE, ("headless", "pixman", "unusable"), _NORMAL]
    assert "software rendering" in tries[2][1]
    assert "no display the kiosk can use: Cage could not start" in tries[3][1]


def test_without_a_graphics_device_the_second_try_has_no_screen(tmp_path: Path) -> None:
    assert _try_display(tmp_path, card=False)[0] == _NORMAL
    got, log = _try_display(tmp_path, card=False)
    assert got == ("headless", "pixman", "no-device")
    assert "no display the kiosk can use: this station has no graphics device" in log


def test_a_device_that_appears_after_the_first_try_is_used(tmp_path: Path) -> None:
    _try_display(tmp_path, card=False)
    assert _try_display(tmp_path)[0] == _NORMAL


@pytest.mark.parametrize("failures", [0, 1, 2, 3])
def test_once_the_app_started_the_next_start_is_a_normal_try(tmp_path: Path, failures: int) -> None:
    for _ in range(failures):
        _try_display(tmp_path)
    _try_display(tmp_path, works=True)
    assert not (tmp_path / _ATTEMPTS).exists()
    assert _try_display(tmp_path)[0] == _NORMAL


@pytest.mark.parametrize("content", ["", "x\n", "-1\n", "4\n", "2; id\n", "99999999999999999999\n"])
def test_an_unreadable_count_is_a_normal_try(tmp_path: Path, content: str) -> None:
    (tmp_path / _ATTEMPTS).write_text(content)
    assert _try_display(tmp_path)[0] == _NORMAL


@pytest.mark.parametrize(
    ("job", "kept"),
    [("echo 2553", False), ("echo", True), ("echo 0", True), ("exit 1", True)],
    ids=["stop-or-restart", "ended-by-itself", "no-job", "systemctl-failed"],
)
def test_a_try_systemd_ended_is_not_counted(tmp_path: Path, job: str, kept: bool) -> None:
    _try_display(tmp_path)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    systemctl = stubs / "systemctl"
    systemctl.write_text(f'#!/bin/sh\n[ "$*" = "show -P Job openfollow.service" ] || exit 2\n{job}\n')
    systemctl.chmod(0o755)
    env = {"PATH": f"{stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    subprocess.run(["sh", str(tmp_path / "session.sh"), "stopped"], env=env, check=True, timeout=10)
    assert (tmp_path / _ATTEMPTS).exists() is kept


def test_the_unit_reports_every_stop_to_the_session() -> None:
    unit = _launcher_text("packaging/debian/openfollow.service").splitlines()
    assert "ExecStopPost=-/usr/share/openfollow/session.sh stopped" in unit


class _Unit:
    """A running unit as ``session.sh stopping`` finds it, with real processes under faked ``/proc`` names."""

    def __init__(self, tmp_path: Path) -> None:
        self.proc, self.cgroups = tmp_path / "proc", tmp_path / "cgroup"
        (self.proc / "self").mkdir(parents=True)
        (self.proc / "self/cgroup").write_text("0::/system.slice/openfollow.service\n")
        self.group = self.cgroups / "system.slice/openfollow.service"
        self.group.mkdir(parents=True)
        (self.group / "cgroup.procs").touch()
        self.script = tmp_path / "session.sh"
        text = (_repo_root() / _SESSION).read_text()
        for literal in ("proc=/proc cgroups=/sys/fs/cgroup", "left=170", "left=75"):
            assert literal in text, f"session.sh no longer names {literal}"
        self.script.write_text(
            text.replace("proc=/proc cgroups=/sys/fs/cgroup", f"proc='{self.proc}' cgroups='{self.cgroups}'")
            .replace("left=170", "left=4")
            .replace("left=75", "left=2")
        )
        self.running: list[subprocess.Popen[bytes]] = []

    def add(self, comm: str, cmdline: str, *, ignores_term: bool = False) -> subprocess.Popen[bytes]:
        trap = "trap '' TERM; " if ignores_term else ""
        child = subprocess.Popen(["sh", "-c", f"{trap}echo up; exec sleep 30"], stdout=subprocess.PIPE)
        assert child.stdout is not None
        assert child.stdout.readline() == b"up\n"
        self.running.append(child)
        entry = self.proc / str(child.pid)
        entry.mkdir()
        (entry / "comm").write_text(f"{comm}\n")
        (entry / "cmdline").write_text(cmdline.replace(" ", "\0"))
        with (self.group / "cgroup.procs").open("a") as procs:
            procs.write(f"{child.pid}\n")
        return child

    def stop(self, main: subprocess.Popen[bytes] | None) -> None:
        """Run it; a thread reaps, as the session's shell does, so an ended process is gone."""
        reapers = [threading.Thread(target=child.wait, daemon=True) for child in self.running]
        for reaper in reapers:
            reaper.start()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if main is not None:
            env["MAINPID"] = str(main.pid)
        subprocess.run(["sh", str(self.script), "stopping"], env=env, check=True, timeout=20)


@pytest.fixture
def unit(tmp_path: Path) -> Iterator[_Unit]:
    unit = _Unit(tmp_path)
    yield unit
    for child in unit.running:
        child.kill()
        child.wait()
        assert child.stdout is not None
        child.stdout.close()


_APP = "/opt/openfollow/venv/bin/python -m openfollow.main"


def test_a_stop_ends_the_app_and_leaves_its_display_to_systemd(unit: _Unit) -> None:
    cage = unit.add("cage", f"/usr/bin/cage -- /bin/sh -c {_APP}")
    shell = unit.add("sh", f"/bin/sh -c {_APP}")
    other = unit.add("python3", "/usr/bin/python3 helper.py")
    app = unit.add("python", _APP)
    unit.stop(cage)
    assert app.wait(5) == -signal.SIGTERM
    assert [child.poll() for child in (cage, shell, other)] == [None, None, None]


@pytest.mark.parametrize("display", [True, False], ids=["display", "cage-has-died"])
def test_an_app_that_hangs_in_its_stop_is_killed(unit: _Unit, display: bool) -> None:
    cage = unit.add("cage", "/usr/bin/cage")
    app = unit.add("python", _APP, ignores_term=True)
    unit.stop(cage if display else None)
    assert app.wait(5) == -signal.SIGKILL
    assert cage.poll() is None


def test_a_stop_before_the_app_runs_ends_cage(unit: _Unit) -> None:
    cage = unit.add("cage", f"/usr/bin/cage -- /bin/sh -c {_APP}")
    unit.stop(cage)
    assert cage.wait(5) == -signal.SIGKILL


def test_a_stop_after_everything_ended_does_nothing(unit: _Unit) -> None:
    kanshi = unit.add("kanshi", "kanshi")
    unit.stop(None)
    assert kanshi.poll() is None


@pytest.mark.parametrize(
    ("rel", "command"),
    [
        ("packaging/debian/openfollow.service", "/usr/share/openfollow/session.sh"),
        (
            "scripts/ansible/templates/openfollow.service.j2",
            "/bin/sh {{ openfollow_repo_dir }}/packaging/debian/session.sh",
        ),
        ("config/openfollow.service", "/bin/sh /home/pi/openfollow/packaging/debian/session.sh"),
        ("openfollow/privilege/systemd_unit.py", "/bin/sh /opt/openfollow/packaging/debian/session.sh"),
    ],
)
def test_every_unit_stops_the_app_before_its_display(rel: str, command: str) -> None:
    unit = _launcher_text(rel).splitlines()
    assert f"ExecStop=-{command} stopping" in unit
    assert "TimeoutStopSec=40" in unit


def test_only_a_fallback_leaves_the_mode_to_the_card(tmp_path: Path) -> None:
    """kanshi gets the pinned 1080p layout in a normal session, and every layout named is in the package."""
    used = []
    for _ in range(4):
        _try_display(tmp_path)
        env = (tmp_path / "cage-env").read_text().splitlines()
        used += [line.partition("=")[2] for line in env if line.startswith("OPENFOLLOW_KANSHI_CONFIG=")]
    normal, fallback = "/usr/share/openfollow/kanshi.config", "/usr/share/openfollow/kanshi-fallback.config"
    assert used == [normal, normal, fallback, fallback]
    build = (_repo_root() / "packaging/build-deb.sh").read_text()
    for path in (normal, fallback):
        assert f'"$SHARE/{Path(path).name}"' in build


def test_the_session_names_only_fallbacks_the_app_knows() -> None:
    from openfollow.kiosk_display import KIOSK_DISPLAY_ENV, detect

    named = re.findall(rf"{KIOSK_DISPLAY_ENV}=(\S+)", (_repo_root() / _SESSION).read_text())
    assert sorted(named) == ["no-device", "software", "unusable"]
    assert all(detect({KIOSK_DISPLAY_ENV: name}) is not None for name in named)
