# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The station checks of the test Pi (scripts/hw_validation/test_pi/station_check).

``ssh`` is a stub that runs the command here, so the agent that changes a station's settings runs for real
against a directory and a small web server standing in for OpenFollow.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import pytest

from openfollow.configuration import load_config

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_TEST_PI = _SCRIPTS / "hw_validation" / "test_pi"
_PIN = "472913"
_HOME = (0.0, 0.0, 1.6)


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    names = ("registry", "runner", "station", "report", "capture", "agent", "checks.base", "__main__")
    modules = {name.rpartition(".")[2].strip("_"): importlib.import_module(f"station_check.{name}") for name in names}
    return SimpleNamespace(**modules)


# --------------------------------------------------------------------------- #
# A station
# --------------------------------------------------------------------------- #


class _OpenFollow(BaseHTTPRequestHandler):
    server: _Web

    def log_message(self, *_args: Any) -> None:
        pass

    def _answer(self, body: Any, status: int = 200, cookie: str = "") -> None:
        self.send_response(status)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self) -> None:
        if "auth=ok" not in self.headers.get("Cookie", ""):
            self._answer({}, 401)
        elif self.path == "/api/stats":
            self._answer(
                {
                    "playback": {"frame_count_total": 5, "stalled": self.server.stalled},
                    "controllers": {"connected_count": 2},
                }
            )
        elif self.path == "/api/recording":
            self._answer({"state": self.server.recording})
        elif self.path.startswith("/api/paths/marker/"):
            self._answer({"x": float(self.path.rpartition("/")[2]), "y": 0.0, "z": 1.6})
        else:
            self._answer({}, 404)

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.path == "/login":
            entered = parse_qs(body)["pin"] == [_PIN]
            self._answer({}, 200, "auth=ok" if entered else "")
        else:
            self._answer(json.loads(body))


class _Web(ThreadingHTTPServer):
    daemon_threads = True
    recording = "idle"
    stalled = False


class _Port:
    """A Pico's serial port."""

    def __init__(self) -> None:
        self.device, self.sent = "mouse3d", list[str]()

    def send(self, command: str) -> str:
        self.sent.append(command)
        if command.startswith("plug "):
            self.device = command.split()[1]
        return f"ok device={self.device} open=1"

    def close(self) -> None:
        pass


@dataclasses.dataclass
class _Station:
    tool: SimpleNamespace
    home: Path
    data: Path
    web: _Web
    runs: Path
    ports: dict[int, _Port] = dataclasses.field(default_factory=lambda: {1: _Port(), 2: _Port()})
    said: list[str] = dataclasses.field(default_factory=list)

    @property
    def config(self) -> Path:
        return self.data / "config.toml"

    @property
    def backup(self) -> Path:
        return self.data / "station-check-backup"

    def services(self) -> list[str]:
        log = self.home / "service.log"
        return log.read_text(encoding="utf-8").split() if log.exists() else []

    def files(self) -> dict[str, bytes]:
        return {name: (self.data / name).read_bytes() for name in ("config.toml", "config.toml.bak")}

    def loaded(self) -> dict[str, Any]:
        """The settings OpenFollow was started with first."""
        return tomllib.loads((self.home / "started-1.toml").read_text(encoding="utf-8"))

    def link(self) -> Any:
        return self.tool.station.Station("station", str(self.data), sys.executable)

    def run(self, *checks: Callable[[Any], None], wait_s: float = 0.0, picos: tuple[int, ...] = ()) -> Any:
        """Run the functions as checks called ``test.0``, ``test.1`` and so on."""
        run = self.tool.runner.Run(time.time(), self.runs)
        runner = self.tool.runner.Runner(
            self.link(),
            {number: self.tool.runner.Pico(number, port) for number, port in self.ports.items()},
            run,
            picture=lambda path: bool(path.write_bytes(b"jpeg")),
            log=self.said.append,
        )
        picked = [
            (self.tool.registry.Check(f"test.{n}", "test", "A check", check, picos), 1)
            for n, check in enumerate(checks)
        ]
        runner.execute(picked, wait_s=wait_s)
        self.tool.report.write(run)
        return run


def _script(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def station(tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Station]:
    home, data, commands, runs = (tmp_path / name for name in ("home", "data", "bin", "runs"))
    for directory in (home, data, commands, runs):
        directory.mkdir()
    # Drops the options and the destination, as ssh does, and runs the rest in a shell.
    _script(
        commands / "ssh",
        '#!/bin/bash\nwhile [ "${1#-}" != "$1" ]; do shift 2; done\nshift\n'
        f'HOME={shlex.quote(str(home))} exec bash -c "$*"\n',
    )
    _script(
        commands / "sudo",
        f"#!/bin/bash\ncd {shlex.quote(str(home))}\n"
        "[ -e refuse-$3 ] && { echo refused >&2; exit 1; }\n"
        'echo "$3" >> service.log\n'
        f'[ "$3" = start ] && cp {shlex.quote(str(data))}/config.toml started-$(grep -c start service.log).toml\n'
        "true\n",
    )
    _script(commands / "journalctl", '#!/bin/bash\necho "the log"\n')
    _script(commands / "dpkg-query", "#!/bin/bash\nprintf 1.2.3\n")
    _script(commands / "systemctl", '#!/bin/bash\necho "some.service loaded failed failed"\n')
    monkeypatch.setenv("PATH", f"{commands}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(tool.runner, "RESTORE_PAUSE_S", 0.01)
    monkeypatch.setattr(tool.station, "SETTLE_S", 0.0)
    # A loaded machine may take longer than a Pi to answer.
    patient = tool.station.AGENT.replace("SLOW_ANSWER_S = 0.05", "SLOW_ANSWER_S = 60.0")
    assert patient != tool.station.AGENT
    monkeypatch.setattr(tool.station, "AGENT", patient)
    monkeypatch.setattr(tool.runner.Pico.press, "__defaults__", (0.0,))

    web = _Web(("127.0.0.1", 0), _OpenFollow)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    (data / "config.toml").write_text(
        f'web_pin = "{_PIN}"\nweb_port = {web.server_port}\npsn_system_name = "Own name"\n'
        'controlled_marker_ids = [7]\n[grid]\nwidth = 31.0\ncolor = "#123456"\n[own]\nkept = true\n',
        encoding="utf-8",
    )
    (data / "config.toml.bak").write_text("# the one before\n", encoding="utf-8")
    (data / "markers.toml").write_text("".join(f"[[marker]]\nid = {n}\n" for n in (1, 2, 7)), encoding="utf-8")
    yield _Station(tool, home, data, web, runs)
    web.shutdown()
    web.server_close()


def _pass(_ctx: Any) -> None:
    pass


@pytest.mark.integration
def test_no_failing_cleanup_step_keeps_the_settings_from_being_restored(station: _Station) -> None:
    before = station.files()

    def break_everything(ctx: Any) -> None:
        for port in station.ports.values():
            port.send = lambda _command: "ok"  # type: ignore[method-assign]
        station.runs.rename(station.runs.with_name("gone"))
        ctx.expect(False, "no place for its picture")

    with pytest.raises(FileNotFoundError):
        station.run(break_everything)

    assert station.files() == before
    assert (station.home / ".openfollow-busy").read_text(encoding="utf-8") == ""


@pytest.mark.integration
def test_a_run_ends_when_stopped_while_the_station_does_not_answer(station: _Station) -> None:
    before = station.files()

    def stop(ctx: Any) -> None:
        with ctx.station.track(1):
            ctx.station._agent.kill()
            ctx.station._agent.wait()
            signal.raise_signal(signal.SIGTERM)

    run = station.run(stop, _pass)

    assert (run.trouble, run.results) == (["stopped by SIGTERM"], [])
    assert station.files() == before


@pytest.mark.integration
def test_an_openfollow_that_stays_down_after_the_restore_is_reported(
    station: _Station, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stall(_ctx: Any) -> None:
        station.web.stalled = True
        monkeypatch.setattr(station.tool.station, "READY_S", 0.0)

    run = station.run(stall)

    assert "the start of OpenFollow did not happen" in run.trouble[0]
    assert not run.clean()


@pytest.mark.integration
@pytest.mark.parametrize("op", ["load", "restore"])
def test_a_stop_that_fails_leaves_openfollow_running(station: _Station, op: str) -> None:
    link = station.link()
    link.connect()
    if op == "restore":
        link.load({})
    (station.home / "refuse-stop").touch()
    with pytest.raises(station.tool.station.StationError, match="systemctl stop"):
        link.call(op, **({"profile": {}} if op == "load" else {}))
    link.close()
    assert station.services()[-1] == "start"


@pytest.mark.integration
def test_a_run_keeps_to_the_files_it_began_with(station: _Station, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_reading(path: Path, **_kwargs: Any) -> str:
        raise AssertionError(f"{path} was read")

    link = station.link()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", no_reading)
        link.connect()
        assert link.busy("show") == (0, "")
        link.close()


@pytest.mark.integration
def test_a_run_uses_the_test_settings_and_puts_the_stations_own_back(station: _Station) -> None:
    before = station.files()

    run = station.run(lambda ctx: ctx.note("marker", ctx.station.position(2)), picos=(1, 2))

    assert (run.trouble, run.settings, run.clean()) == ([], "restored", True)
    assert [result.outcome for result in run.results] == ["passed"]
    assert run.results[0].attempts[0].values == {"marker": (2.0, 0.0, 1.6)}
    loaded = station.loaded()
    assert (loaded["controlled_marker_ids"], loaded["grid"]["width"]) == ([1, 2], 12.0)
    assert (loaded["web_pin"], loaded["psn_system_name"], loaded["own"]) == (_PIN, "Own name", {"kept": True})
    assert loaded["grid"]["color"] == "#123456"
    assert station.services() == ["stop", "start", "stop", "start"]
    assert station.files() == before
    assert not station.backup.exists()
    assert (station.home / ".openfollow-busy").read_text(encoding="utf-8") == ""


@pytest.mark.integration
def test_the_pin_stays_on_the_station(station: _Station) -> None:
    def fail(ctx: Any) -> None:
        ctx.station.get("/api/unknown")

    run = station.run(fail)

    assert run.results[0].outcome == "failed"
    written = [path.read_text(encoding="utf-8") for path in station.runs.iterdir() if path.suffix != ".jpg"]
    assert len(written) >= 4
    assert not [text for text in [*written, *station.said] if _PIN in text]


@pytest.mark.integration
def test_a_failed_check_runs_again_and_leaves_its_evidence(station: _Station) -> None:
    seen: list[int] = []

    def fail_once(ctx: Any) -> None:
        seen.append(1)
        with ctx.station.track(2):
            ctx.picos[1].do("axis x 1000")
            time.sleep(0.1)
        ctx.expect(len(seen) > 1, "it did not move")

    def fail(ctx: Any) -> None:
        ctx.expect(False, "never moves")

    def broken(ctx: Any) -> None:
        raise KeyError("a bug in the check")

    run = station.run(fail_once, fail, broken, _pass)

    assert [result.outcome for result in run.results] == ["unstable", "failed", "error", "passed"]
    assert [len(result.attempts) for result in run.results] == [2, 2, 2, 1]
    assert run.results[0].attempts[0].files == [f"001-test.0-1.{kind}" for kind in ("jpg", "json", "log")]
    (motion,) = json.loads((station.runs / "001-test.0-1.json").read_text(encoding="utf-8"))
    assert all(sample[1:] == [2.0, 0.0, 1.6] and 0 <= sample[0] < 5 for sample in motion["markers"]["2"])
    at, command = motion["picos"]["1"][-1]
    assert command == "axis x 1000" and 0 <= at < 5
    assert (station.runs / "001-test.0-1.log").read_text(encoding="utf-8") == "the log\n"
    assert not run.clean()
    report = (station.runs / "report.md").read_text(encoding="utf-8")
    assert "> it did not move" in report and "a bug in the check" in report
    summary = (station.runs / "summary.md").read_text(encoding="utf-8")
    assert "| test.1 | A check | failed |" in summary and "never moves" not in summary
    assert json.loads((station.runs / "report.json").read_text(encoding="utf-8"))["about"]["openfollow"] == "1.2.3"


@pytest.mark.unit
def test_repeats_of_a_check_share_a_line_of_the_summary(tool: SimpleNamespace, tmp_path: Path) -> None:
    run = tool.runner.Run(0.0, tmp_path, ended=60.0)
    for outcome in ("passed", "failed", "passed"):
        attempt = tool.runner.Attempt(outcome, "", 2.0, {})
        run.results.append(tool.runner.Result("midi.fader", "midi", "A fader", outcome, [attempt]))
    assert "| midi.fader | A fader | 2 passed, 1 failed | 6 s |" in tool.report.summary(run).splitlines()


@pytest.mark.integration
def test_a_check_without_its_pico_is_skipped(station: _Station) -> None:
    del station.ports[2]
    run = station.run(_pass, picos=(1, 2))
    assert run.results[0].outcome == "skipped"
    assert run.results[0].attempts[0].reason == "needs Pico 2"
    assert not run.clean()


@pytest.mark.integration
@pytest.mark.parametrize(
    ("catalog", "missing"),
    [
        (None, "1 and 2"),
        ("[[marker]]\nid = 2\n", "1"),
        ("[[marker]]\nid = 1\n[[marker]]\nid = 2\ntombstone = true\n", "2"),
    ],
)
def test_a_station_without_the_markers_of_the_checks_is_left_alone(
    station: _Station, catalog: str | None, missing: str
) -> None:
    before = station.files()
    place = station.data / "markers.toml"
    if catalog is None:
        place.unlink()
    else:
        place.rename(station.data / "elsewhere.toml")
        (station.data / "elsewhere.toml").write_text(catalog, encoding="utf-8")
        station.config.write_text('markers_catalog_path = "elsewhere.toml"\n' + station.config.read_text())
        before = station.files()

    run = station.run(_pass)

    assert len(run.trouble) == 1 and f"lacks marker {missing}:" in run.trouble[0]
    assert (run.results, run.settings, station.services()) == ([], "not changed", [])
    assert station.files() == before


@pytest.mark.integration
def test_every_check_begins_with_two_idle_3d_mice(station: _Station) -> None:
    run = station.run(lambda ctx: ctx.picos[1].do("plug xbox", "axis lx 500"), _pass)
    assert run.clean()
    sent = station.ports[1].sent
    assert sent[sent.index("axis lx 500") + 1 :][:4] == ["status", "plug mouse3d", "button left 1", "button left 0"]
    assert station.ports[1].device == "mouse3d"


@pytest.mark.integration
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_stopped_run_restores_the_settings(station: _Station, number: signal.Signals) -> None:
    before, handlers = station.files(), [signal.getsignal(n) for n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)]

    def stop(ctx: Any) -> None:
        with ctx.station.track(1):
            ctx.picos[1].do("axis x 1000")
            signal.raise_signal(number)

    releases: list[int] = []
    send = station.ports[1].send

    def note(command: str) -> str:
        if command.startswith("axis"):
            releases.clear()
        if command == "release":
            releases.append(len(station.services()))
        return send(command)

    station.ports[1].send = note  # type: ignore[method-assign]

    run = station.run(stop, _pass)

    assert run.trouble == [f"stopped by {number.name}"]
    assert releases[0] == 2  # after the two of loading the test settings, before the two of restoring
    assert (run.results, run.settings) == ([], "restored")
    assert station.files() == before
    assert (station.home / ".openfollow-busy").read_text(encoding="utf-8") == ""
    assert [signal.getsignal(n) for n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)] == handlers


@pytest.mark.integration
def test_a_run_stopped_while_the_settings_load_restores_them(station: _Station) -> None:
    before = station.files()

    def when_stopped() -> None:
        while "stop" not in station.services():
            time.sleep(0.005)
        os.kill(os.getpid(), signal.SIGTERM)

    stopper = threading.Thread(target=when_stopped, daemon=True)
    stopper.start()
    run = station.run(_pass, _pass, _pass)
    stopper.join()

    assert run.trouble == ["stopped by SIGTERM"]
    assert station.files() == before
    assert not station.backup.exists()
    assert station.services()[-1] == "start"


@pytest.mark.integration
def test_a_lost_connection_is_no_fault_of_openfollow_and_the_run_goes_on(station: _Station) -> None:
    before = station.files()

    def cut(ctx: Any) -> None:
        ctx.station._agent.kill()
        ctx.station.stats()

    run = station.run(cut, _pass)

    assert [result.outcome for result in run.results] == ["error", "passed"]
    assert run.settings == "restored"
    assert station.files() == before


@pytest.mark.integration
def test_the_settings_of_a_run_that_died_are_restored_first(station: _Station) -> None:
    before = station.files()
    link = station.link()
    link.connect()
    link.load({"grid": {"width": 3.0}})
    link.close()
    died = {"id": f"check-{socket.gethostname()}", "who": "a station check", "since": 0, "until": time.time() + 600}
    (station.home / ".openfollow-busy").write_text(json.dumps(died), encoding="utf-8")

    run = station.run(_pass)

    assert run.clean()
    assert station.loaded()["grid"]["width"] == 3.0
    assert tomllib.loads((station.home / "started-2.toml").read_text(encoding="utf-8"))["grid"]["width"] == 31.0
    assert station.files() == before


@pytest.mark.integration
def test_restoring_keeps_what_was_set_since(station: _Station) -> None:
    link = station.link()
    link.connect()
    link.load({})
    station.config.write_text(station.config.read_text(encoding="utf-8") + "# set since\n", encoding="utf-8")
    assert link.restore() is True
    assert link.restore() is False
    link.close()
    kept = (station.data / "config.toml.station-check-replaced").read_text(encoding="utf-8")
    assert kept.endswith("# set since\n")


@pytest.mark.integration
def test_a_station_whose_openfollow_does_not_answer_is_left_alone(
    station: _Station, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(station.tool.runner, "ANSWER_S", 0.0)
    station.config.write_text(
        station.config.read_text(encoding="utf-8").replace(f"web_port = {station.web.server_port}", "web_port = 1")
    )
    before = station.files()
    run = station.run(_pass)
    assert len(run.trouble) == 1 and run.trouble[0].startswith("OpenFollow does not answer on 127.0.0.1")
    assert (run.results, run.settings, station.services()) == ([], "not changed", [])
    assert station.files() == before


@pytest.mark.integration
def test_a_station_that_starts_late_is_waited_for_and_asked_again(
    station: _Station, monkeypatch: pytest.MonkeyPatch
) -> None:
    own, port = station.config.read_text(encoding="utf-8"), f"web_port = {station.web.server_port}"
    station.config.write_text(own.replace(port, "web_port = 1"), encoding="utf-8")
    station.web.recording = "recording"
    link = station.tool.station.Station
    ask, asked = link.stats, []

    def stats(self: Any) -> Any:
        asked.append(1)
        if len(asked) == 2:
            station.config.write_text(own, encoding="utf-8")
        return ask(self)

    monkeypatch.setattr(link, "stats", stats)
    run = station.run(_pass)
    assert run.trouble == ["the station is busy: a recording"]
    assert (len(asked), run.results, station.services()) == (2, [], [])


@pytest.mark.integration
def test_what_was_set_after_a_run_that_died_survives_the_next_run(station: _Station) -> None:
    before = station.files()
    link = station.link()
    link.connect()
    link.load({})
    link.close()
    station.config.write_text(station.config.read_text(encoding="utf-8") + "# set since\n", encoding="utf-8")

    assert station.run(_pass).clean()

    assert station.files() == before
    (kept,) = station.data.glob("config.toml.station-check-replaced-*")
    assert kept.read_text(encoding="utf-8").endswith("# set since\n")
    assert kept.stat().st_mode & 0o777 == 0o600


@pytest.mark.integration
def test_a_start_that_failed_is_made_up_for(station: _Station) -> None:
    link = station.link()
    link.connect()
    link.load({})
    (station.home / "refuse-start").touch()
    with pytest.raises(station.tool.station.StationError, match="systemctl start"):
        link.call("restore")
    (station.home / "refuse-start").unlink()
    link.restore()
    link.close()
    assert station.services()[-2:] == ["stop", "start"]


@pytest.mark.integration
@pytest.mark.parametrize("busy", [False, True])
def test_the_restore_command(station: _Station, monkeypatch: pytest.MonkeyPatch, busy: bool) -> None:
    before, main, entry = station.files(), station.tool.main, station.home / ".openfollow-busy"
    link = station.link()
    link.connect()
    link.load({})
    link.close()
    released: list[list[str]] = []
    for port in station.ports.values():
        monkeypatch.setattr(port, "close", lambda port=port: released.append(port.sent))
    monkeypatch.setattr(main, "RUNS", station.runs)
    monkeypatch.setattr(main, "PID", station.runs / "running.pid")
    monkeypatch.setattr(main, "PORTS", {"1": 1, "2": 2})
    monkeypatch.setattr(main, "SerialPort", station.ports.get)
    held = json.dumps({"id": "gate", "who": "a gate", "since": time.time(), "until": time.time() + 600})
    entry.write_text(held if busy else "", encoding="utf-8")

    status = main.main(["--data-dir", str(station.data), "--python", sys.executable, "restore"])

    assert status == int(busy)
    assert (station.files() == before) is not busy
    assert entry.read_text(encoding="utf-8") == (held if busy else "")
    assert released == [["status"] if busy else ["status", "release"]] * 2


@pytest.mark.integration
def test_a_backup_file_the_station_did_not_have_is_removed(station: _Station) -> None:
    (station.data / "config.toml.bak").unlink()
    link = station.link()
    link.connect()
    link.load({})
    (station.data / "config.toml.bak").write_text("# the test settings\n", encoding="utf-8")
    link.restore()
    link.close()
    assert not (station.data / "config.toml.bak").exists()


@pytest.mark.integration
def test_damaged_saved_settings_are_not_restored(station: _Station) -> None:
    link = station.link()
    link.connect()
    link.load({})
    current = station.config.read_bytes()
    with (station.backup / "config.toml").open("ab") as file:
        file.write(b"x")
    with pytest.raises(station.tool.station.StationError, match="config.toml is damaged"):
        link.restore()
    link.close()
    assert station.config.read_bytes() == current
    assert station.backup.is_dir()
    assert station.services() == ["stop", "start"]


@pytest.mark.integration
def test_settings_that_cannot_be_restored_are_reported(station: _Station) -> None:
    run = station.run(lambda ctx: (station.home / "refuse-stop").touch())
    assert run.settings == "not restored"
    assert "run the restore command" in run.trouble[0]
    assert not run.clean()
    assert station.backup.is_dir()


@pytest.mark.integration
def test_unreadable_settings_leave_openfollow_running(station: _Station) -> None:
    station.config.write_text("not = [toml\n", encoding="utf-8")
    before = station.files()
    link = station.link()
    link.connect()
    with pytest.raises(station.tool.station.StationError, match="load"):
        link.load({})
    assert station.services() == ["stop", "start"]
    assert link.call("restore") is True
    link.close()
    assert station.files() == before


@pytest.mark.integration
@pytest.mark.parametrize("by", ["another check", "a recording", "a gate"])
def test_a_station_in_use_is_left_alone(station: _Station, by: str) -> None:
    before = station.files()
    busy = station.home / ".openfollow-busy"
    if by == "another check":
        entry = {"id": "x", "who": by, "since": time.time(), "until": time.time() + 600}
        busy.write_text(json.dumps(entry), encoding="utf-8")
    elif by == "a recording":
        station.web.recording = "recording"
    else:
        (station.home / "openfollow/.git").mkdir(parents=True)
        (station.home / "openfollow/.git/ci-remote.pid").write_text(f"{os.getpgrp()}\n", encoding="utf-8")

    run = station.run(_pass)

    assert len(run.trouble) == 1 and run.trouble[0].startswith(f"the station is busy: {by}")
    assert (run.results, run.settings, station.services()) == ([], "not changed", [])
    assert station.files() == before
    assert (
        (json.loads(busy.read_text(encoding="utf-8"))["id"] == "x") if by == "another check" else not busy.read_text()
    )


@pytest.mark.integration
def test_a_run_waits_for_the_station(station: _Station, monkeypatch: pytest.MonkeyPatch) -> None:
    station.web.recording = "recording"

    def sleep(_seconds: float) -> None:
        station.web.recording = "idle"

    monkeypatch.setattr(station.tool.runner, "time", SimpleNamespace(**{**vars(time), "sleep": sleep}))
    assert station.run(_pass, wait_s=60).clean()
    assert "Waiting for the station: a recording" in station.said


@pytest.mark.integration
def test_an_openfollow_that_does_not_come_up_ends_the_run(station: _Station, monkeypatch: pytest.MonkeyPatch) -> None:
    before = station.files()
    monkeypatch.setattr(station.tool.station, "READY_S", 0.0)
    station.web.stalled = True
    run = station.run(_pass)
    assert run.results == []
    assert "the start of OpenFollow did not happen" in run.trouble[0]
    assert station.files() == before


@pytest.mark.integration
def test_a_place_that_came_late_is_left_out(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock, asked, enough = [0.0], [0], threading.Event()

    def answer(_path: str) -> dict[str, float]:
        asked[0] += 1
        clock[0] += 0.1 if asked[0] == 3 else 0.01
        if asked[0] == 6:
            enough.set()
        return {"x": float(asked[0]), "y": 0.0, "z": 1.6}

    monkeypatch.setattr(tool.agent, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    agent = tool.agent.Agent(tmp_path)
    monkeypatch.setattr(agent, "op_http", answer)
    agent.op_track([1], every=0.0)
    assert enough.wait(10)
    samples = agent.op_track_stop()
    assert [sample[2] for sample in samples[:5]] == [1.0, 2.0, 4.0, 5.0, 6.0]
    assert [round(sample[1], 3) for sample in samples[:3]] == [0.005, 0.015, 0.125]


@pytest.mark.integration
def test_a_late_answer_is_not_taken_for_the_next(station: _Station) -> None:
    link = station.link()
    link.connect()
    link._agent.stdin.write('{"id": -1, "op": "pending"}\n')
    assert link.position(2) == (2.0, 0.0, 1.6)
    assert link.call("failed_services") == ["some.service"]
    link.close()


# --------------------------------------------------------------------------- #
# The settings the checks expect
# --------------------------------------------------------------------------- #


def _flat(table: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in table.items():
        flat |= _flat(value, f"{prefix}{key}.") if isinstance(value, dict) and value else {f"{prefix}{key}": value}
    return flat


@pytest.mark.unit
def test_openfollow_takes_every_test_setting_as_written(tool: SimpleNamespace, tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(tool.runner.PROFILE.read_text(encoding="utf-8"), encoding="utf-8")
    config = load_config(str(path))
    for name, wanted in _flat(tomllib.loads(path.read_text(encoding="utf-8"))).items():
        value: Any = config
        for part in name.split("."):
            value = value[int(part)] if isinstance(value, dict) else getattr(value, part)
        if isinstance(value, list) and value and dataclasses.is_dataclass(value[0]):
            value = [dataclasses.asdict(entry) for entry in value]
        assert value == wanted, name


@pytest.mark.unit
def test_the_checks_know_the_test_settings(tool: SimpleNamespace) -> None:
    settings = tomllib.loads(tool.runner.PROFILE.read_text(encoding="utf-8"))
    marker = settings["marker"]
    assert [marker[f"default_pos_{axis}"] for axis in "xyz"] == list(tool.base.HOME)
    assert set(settings["marker_move_speeds"].values()) == {tool.base.SPEED}
    assert settings["mouse3d"]["btn_reset"] == 0  # what the runner presses before every check


# --------------------------------------------------------------------------- #
# The base test against a simulated marker, in simulated time
# --------------------------------------------------------------------------- #


class _Marker:
    """The station and Pico 1 at once: the marker moves while the axis is held."""

    def __init__(self, tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str = "") -> None:
        self.tool, self.fault, self.now = tool, fault, 0.0
        self.place, self.speed = list(_HOME), 0.0
        self.motion: Any = None
        self.picos = {1: self}
        self.station = self
        monkeypatch.setattr(tool.base, "time", SimpleNamespace(sleep=self.sleep))

    def sleep(self, seconds: float) -> None:
        for _ in range(round(seconds / 0.02)):
            self.now += 0.02
            self.place[1 if self.fault == "wrong axis" else 0] += self.speed * 0.02
            if self.motion is not None:
                self.motion.samples.setdefault(1, []).append((self.now, *self.place))

    def track(self, _marker: int) -> Any:
        self.motion = self.tool.station.Motion()
        return self

    def __enter__(self) -> Any:
        self.sleep(0.02)
        return self.motion

    def __exit__(self, *_error: Any) -> None:
        self.motion = None

    def do(self, command: str) -> None:
        full = {"too slow": 1.5, "dead": 0.0}.get(self.fault, 2.0)
        if command == "axis x 1000":
            self.speed = full
        elif self.fault != "no stop":
            self.speed = 0.0

    def press(self, _button: str) -> None:
        if self.fault != "no reset":
            self.place = list(_HOME)

    def position(self, _marker: int) -> tuple[float, ...]:
        return tuple(self.place)

    def wait_until(self, what: str, true: Callable[[], bool], _seconds: float) -> None:
        if not true():
            raise self.tool.station.StationError(what)


@pytest.mark.unit
def test_the_base_test_passes_a_marker_that_follows_its_3d_mouse(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = _Marker(tool, monkeypatch)
    context = tool.runner.Context(marker, marker.picos)
    tool.base.mouse3d(context)
    assert context.values == {"moved_m": 2.0, "speed_m_s": 2.0}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("dead", "moved at 0.00 m/s"),
        ("too slow", "moved at 1.50 m/s"),
        ("wrong axis", "moved at 0.00 m/s"),
        ("no stop", "kept moving"),
        ("no reset", "the reset of marker 1"),
    ],
)
def test_the_base_test_finds(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str, reason: str) -> None:
    marker = _Marker(tool, monkeypatch, fault)
    with pytest.raises(tool.station.CheckFailed, match=reason):
        tool.base.mouse3d(tool.runner.Context(marker, marker.picos))


def _stats(frames: int = 5, **changed: Any) -> dict[str, Any]:
    stats = {
        "timestamp": frames / 60,
        "playback": {"frame_count_total": frames},
        "system": {"temperature_c": 50.0, "power": {"under_voltage": False, "throttled": False}},
        "video": {"connected": True, "phase": "decoding", "failure_text": ""},
        "network": {"senders": [{"label": "PSN", "state": "ok"}]},
    }
    return stats | changed


@pytest.mark.unit
@pytest.mark.parametrize(
    ("after", "services", "reason"),
    [
        (_stats(125), [], None),
        (_stats(125), ["some.service"], "failed services: some.service"),
        (_stats(30), [], "25 steps"),
        (
            _stats(125, system={"temperature_c": 85.0, "power": {"under_voltage": True, "throttled": False}}),
            [],
            "under",
        ),
        (
            _stats(125, video={"connected": False, "phase": "connecting", "failure_text": ""}),
            [],
            "no video: connecting",
        ),
        (_stats(125, network={"senders": [{"label": "PSN", "state": "failing"}]}), [], "not sending: PSN"),
    ],
)
def test_the_health_check(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, after: Any, services: list[str], reason: str | None
) -> None:
    monkeypatch.setattr(tool.base, "time", SimpleNamespace(sleep=lambda _s: None))
    answers = iter([_stats(5), after])
    station = SimpleNamespace(stats=lambda: next(answers), call=lambda _op: services)
    context = tool.runner.Context(station, {})
    if reason is None:
        tool.base.health(context)
        assert context.values["frames_per_s"] == 60.0
    else:
        with pytest.raises(tool.station.CheckFailed, match=reason):
            tool.base.health(context)


# --------------------------------------------------------------------------- #
# Which checks run
# --------------------------------------------------------------------------- #


def _checks(tool: SimpleNamespace) -> dict[str, Any]:
    names = ("base.a", "midi.fader", "midi.two")
    return {name: tool.registry.Check(name, name.partition(".")[0], name, _pass, seconds=10) for name in names}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("wanted", "picked"),
    [
        ({"*": 1}, {"base.a": 1, "midi.fader": 1, "midi.two": 1}),
        ({"base": 1, "midi": 5}, {"base.a": 1, "midi.fader": 5, "midi.two": 5}),
        ({"midi.two": 3, "midi": 1, "*": 2}, {"base.a": 2, "midi.fader": 1, "midi.two": 3}),
        ({"*": 1, "midi": 0}, {"base.a": 1}),
        ({}, {}),
    ],
)
def test_a_name_outranks_its_area(tool: SimpleNamespace, wanted: dict[str, int], picked: dict[str, int]) -> None:
    selected = tool.registry.select(_checks(tool), wanted)
    assert {check.name: count for check, count in selected} == picked
    assert tool.registry.duration(selected) == 10 * sum(picked.values())


@pytest.mark.unit
def test_an_unknown_check_is_refused(tool: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="no such check or area: mdi, midi.x"):
        tool.registry.select(_checks(tool), {"mdi": 1, "midi.x": 1})


@pytest.mark.unit
@pytest.mark.parametrize("text", ["short = 1", "[short]\nbase = true", '[short]\nbase = "1"', "[short]\nbase = -1"])
def test_a_profile_with_a_wrong_count_is_refused(tool: SimpleNamespace, tmp_path: Path, text: str) -> None:
    path = tmp_path / "profiles.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="profile short"):
        tool.registry.load_profiles(path)


@pytest.mark.unit
def test_the_profiles_name_existing_checks(tool: SimpleNamespace) -> None:
    checks = tool.registry.load_checks()
    profiles = tool.registry.load_profiles()
    assert {"short", "full"} <= set(profiles)
    for wanted in profiles.values():
        assert tool.registry.select(checks, wanted)
    assert {check.name for check, _ in tool.registry.select(checks, profiles["full"])} == set(checks)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("arguments", "wanted"),
    [
        ([], {"base": 1}),
        (["--scope", "midi", "--repeat", "2"], {"base": 1, "midi": 2}),
        (["--test", "midi.fader"], {"midi.fader": 1}),
        (["--test", "midi.fader", "--profile", "full"], {"*": 1, "midi.fader": 1}),
    ],
)
def test_the_command_line_picks_checks(tool: SimpleNamespace, arguments: list[str], wanted: dict[str, int]) -> None:
    assert tool.main._wanted(tool.main._parser().parse_args(["run", *arguments])) == wanted


@pytest.mark.unit
@pytest.mark.parametrize("arguments", [["--profile", "none"], ["--test", "none"], ["--repeat", "0"]])
def test_a_wrong_command_line_starts_nothing(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: list[str]
) -> None:
    monkeypatch.setattr(tool.main, "RUNS", tmp_path / "runs")
    assert tool.main.main(["run", *arguments]) == 2
    assert not (tmp_path / "runs").exists()


# --------------------------------------------------------------------------- #
# Pictures
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_the_newest_whole_picture_is_saved(tool: SimpleNamespace, tmp_path: Path) -> None:
    old, new = b"\xff\xd8\xff\xe0old\xff\xd9", b"\xff\xd8\xff\xe0" + b"new" * 100_000 + b"\xff\xd9"
    (tmp_path / "stream").write_bytes(b"\0\0" + old + b"\0" * 7 + new + b"\0" + new[:5000])
    script = (
        "import sys,time; sys.stdout.buffer.write(open(sys.argv[1],'rb').read()); sys.stdout.flush(); time.sleep(60)"
    )
    card = tool.capture.Capture([sys.executable, "-c", script, str(tmp_path / "stream")])
    target = tmp_path / "picture.jpg"
    try:
        deadline = time.monotonic() + 20
        while not (card.save(target) and target.read_bytes() == new) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert target.read_bytes() == new
    finally:
        card.close()


@pytest.mark.unit
def test_without_a_fresh_picture_nothing_is_saved(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = tool.capture.Capture([sys.executable, "-c", r"import os; os.write(1, b'\xff\xd8\xffx\xff\xd9')"])
    card._thread.join()
    later = time.monotonic() + 60
    monkeypatch.setattr(tool.capture, "time", SimpleNamespace(monotonic=lambda: later))
    assert not card.save(tmp_path / "picture.jpg")
    card.close()
    assert not (tmp_path / "picture.jpg").exists()


@pytest.mark.unit
def test_the_first_picture_device_is_used(tool: SimpleNamespace, tmp_path: Path) -> None:
    assert tool.capture.find_device(tmp_path) is None
    for name in ("usb-card-video-index1", "usb-card-video-index0"):
        (tmp_path / name).touch()
    assert tool.capture.find_device(tmp_path) == str(tmp_path / "usb-card-video-index0")


# --------------------------------------------------------------------------- #
# Started from a workstation (scripts/station-check.sh)
# --------------------------------------------------------------------------- #


def _start(tmp_path: Path, *arguments: str, status: int = 0) -> tuple[subprocess.CompletedProcess[str], Path]:
    home, commands = tmp_path / "test-pi", tmp_path / "bin"
    for directory in (home / "test_pi", commands):
        directory.mkdir(parents=True)
    (home / "test_pi" / "stale.py").touch()
    _script(
        commands / "ssh",
        '#!/bin/bash\nwhile [ "${1#-}" != "$1" ]; do shift 2; done\nshift\n'
        f'HOME={shlex.quote(str(home))} exec bash -c "$*"\n',
    )
    _script(commands / "setsid", '#!/bin/bash\nshift\n"$@" &\n')
    _script(commands / "python3", f'#!/bin/bash\npwd\nprintf "<%s>" "$@"\necho\nexit {status}\n')
    if sys.platform == "darwin":  # bsdtar here stands in for the Pi's GNU tar
        _script(commands / "tar", '#!/bin/bash\nexec /usr/bin/tar "${@/--warning=no-unknown-keyword/--no-xattrs}"\n')
    done = subprocess.run(
        ["bash", str(_SCRIPTS / "station-check.sh"), *arguments],
        env={**os.environ, "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done, home


@pytest.mark.integration
@pytest.mark.parametrize("status", [0, 1])
def test_a_run_from_a_workstation(tmp_path: Path, status: int) -> None:
    done, home = _start(tmp_path, "run", "--test", "a b", status=status)
    assert done.returncode == status, done.stderr
    assert "<-u><-m><station_check><run><--test><a b>" in done.stderr
    assert {"station_busy.py", "pico_command.py", "station_check"} <= {p.name for p in (home / "test_pi").iterdir()}
    assert not (home / "test_pi" / "stale.py").exists()


@pytest.mark.integration
def test_the_other_commands_answer_directly(tmp_path: Path) -> None:
    done, _ = _start(tmp_path, "list", status=2)
    assert done.returncode == 2
    assert done.stdout.endswith("<-m><station_check><list>\n")
