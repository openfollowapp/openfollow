# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The station checks of the test Pi (scripts/hw_validation/test_pi/station_check).

``ssh`` is a stub that runs the command here, so the agent that changes a station's settings runs for real
against a directory and a small web server standing in for OpenFollow.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import importlib
import json
import math
import os
import shlex
import signal
import socket
import struct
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

from openfollow.configuration import DEFAULT_SHOWN_FEATURES, AppConfig, load_config
from openfollow.input.shaping import shape_pair

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_TEST_PI = _SCRIPTS / "hw_validation" / "test_pi"
_PIN = "472913"
_HOME = (0.0, 0.0, 1.6)


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    names = ("registry", "runner", "station", "hand", "report", "capture", "agent", "moves", "checks.base", "__main__")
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
                    "controllers": {"items": self.server.slots()},
                    "keyboard": {"devices": self.server.keyboards()},
                    "surface_lock": {"locked": self.server.locked},
                    "video": self.server.video,
                }
            )
        elif self.path == "/api/recording":
            name, state = self.server.recorded, self.server.recording
            self._answer(
                {"state": state, "name": name, "elapsed_s": 0.0, "can_start": state == "idle", "reason": "busy"}
            )
        elif self.path.startswith("/api/paths/marker/"):
            self._answer(dict(zip("xyz", self.server.places[int(self.path.rpartition("/")[2])], strict=True)))
        elif self.path == "/api/video/snapshot/full":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(self.server.snapshot)
        elif self.path == "/page":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"\n<div>a page</div>")
        else:
            self._answer({}, 404)

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.path == "/login":
            entered = parse_qs(body)["pin"] == [_PIN]
            self._answer({}, 200, "auth=ok" if entered else "")
        elif self.path == "/api/surface-lock":
            self.server.locked = json.loads(body)["locked"]
            self._answer({})
        elif self.path == "/api/recording/start":
            self.server.recording, self.server.recorded = "recording", f"recording {len(self.server.kept) + 1}"
            self.server.kept.append(self.server.recorded)
            self._answer({"name": self.server.recorded})
        elif self.path == "/api/recording/stop":
            self.server.stops += 1
            self._answer({}, 409 if self.server.recording == "idle" else 200)
            self.server.recording, self.server.recorded = "idle", None
        elif self.path == "/section/recording/delete":
            (name,) = parse_qs(body)["name"]
            status = 200 if name in self.server.kept else 404
            if name in self.server.undeletable or name == self.server.recorded:
                status = 409
            if not self.server.may_record():
                status = 403
            if status == 200:
                self.server.kept.remove(name)
            self._answer({}, status)
        else:
            self._answer(parse_qs(body))


class _Web(ThreadingHTTPServer):
    """OpenFollow: its web interface, the devices of ``ports`` in their slots, and markers moved over OSC."""

    daemon_threads = True
    recording = "idle"
    stalled = locked = False
    own_keyboards = 0
    move_speed = 2.0
    recorded: str | None = None
    undeletable: tuple[str, ...] = ()
    stops = 0
    video: dict[str, Any] = {}
    snapshot = b""

    def __init__(self, ports: dict[int, _Port]) -> None:
        super().__init__(("127.0.0.1", 0), _OpenFollow)
        self.ports = ports
        self.places = {1: (0.0, 0.0, 0.0), 2: (0.0, 0.0, 0.0)}
        self.messages: list[tuple[Any, ...]] = []
        self.kept: list[str] = ["one of the station"]
        self.osc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.osc.bind(("127.0.0.1", 0))
        threading.Thread(target=self._listen, daemon=True).start()

    @staticmethod
    def may_record() -> bool:
        return True

    def slots(self) -> list[dict[str, Any]]:
        names = {"mouse3d": "SpaceNavigator", "gamepad": "Logitech Dual Action", "xbox": "Xbox 360 Controller"}
        return [
            {
                "controller_index": number - 1,
                "connected": True,
                "name": names[port.device],
                "port_key": f"usb:host:{number}",
                "marker_id": number,
                "parked": False,
                "effective_speed": self.move_speed,
            }
            for number, port in self.ports.items()
            if port.device in names
        ]

    def keyboards(self) -> int:
        return self.own_keyboards + sum(port.device == "keyboard" for port in self.ports.values())

    def _listen(self) -> None:
        while data := self.osc.recv(1000):
            address = data[: data.index(b"\0")].decode()
            tags_at = len(address) + 4 - len(address) % 4
            tags = data[tags_at : data.index(b"\0", tags_at)].decode()
            values_at = tags_at + len(tags) + 4 - len(tags) % 4
            values = struct.unpack(f">{len(tags) - 1}f", data[values_at:])
            self.messages.append((address, *values))
            if values:
                self.places[int(address.rpartition("/")[2])] = values


class _Port:
    """A Pico's serial port."""

    def __init__(self) -> None:
        self.device, self.open, self.sent = "mouse3d", 1, list[str]()

    def send(self, command: str) -> str:
        self.sent.append(command)
        if command.startswith("plug "):
            self.device, self.open = command.split()[1], 1
        elif command == "unplug":
            self.open = 0
        return f"ok device={self.device} open={self.open}"

    def close(self) -> None:
        pass


_CARD = SimpleNamespace(save=lambda path: bool(path.write_bytes(b"a picture")))


@dataclasses.dataclass
class _Station:
    tool: SimpleNamespace
    home: Path
    data: Path
    web: _Web
    runs: Path
    ports: dict[int, _Port]
    said: list[str] = dataclasses.field(default_factory=list)
    waited_for: list[str] = dataclasses.field(default_factory=list)  # at each step of a run
    now: list[tuple[str, int]] = dataclasses.field(default_factory=list)  # the check, and how often OpenFollow started
    full: bool = False  # the disk, once the checks are over
    may_be_seen: list[bool] = dataclasses.field(default_factory=list)  # whether HDMI may be looked at from then on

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

    def run(
        self,
        *checks: Callable[[Any], None],
        wait_s: float = 0.0,
        picos: dict[int, str] | None = None,
        receivers: Any = None,
        card: Any = _CARD,
        camera_plug: Any = None,
        station_plug: Any = None,
        needs: tuple[str, ...] = (),
        own_video: tuple[int, ...] = (),
        data: str = "",
    ) -> Any:
        """Run the functions as checks called ``test.0``, ``test.1`` and so on."""
        run = self.tool.runner.Run(time.time(), self.runs)
        runner = self.tool.runner.Runner(
            self.link(),
            {number: self.tool.runner.Pico(number, port) for number, port in self.ports.items()},
            run,
            rig=self.tool.runner.Rig(receivers, card, camera_plug, station_plug),
            log=self.said.append,
        )
        picked = [
            (
                self.tool.registry.Check(
                    f"test.{n}", "test", "A check", check, picos or {}, needs=needs, data=data, own_video=n in own_video
                ),
                1,
            )
            for n, check in enumerate(checks)
        ]

        def progress() -> None:
            self.waited_for.append(run.waits_for)
            self.now.append((run.now, self.services().count("start")))
            if self.full and not run.now and run.results:
                raise OSError("no space")

        runner.progress, runner.may_be_seen = progress, self.may_be_seen.append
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
    _script(
        commands / "systemctl",
        '#!/bin/bash\n[ "$1" = is-active ] && exit 3\necho "some.service loaded failed failed"\n',
    )
    monkeypatch.setenv("PATH", f"{commands}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(tool.runner, "RESTORE_PAUSE_S", 0.01)
    monkeypatch.setattr(tool.station, "SETTLE_S", 0.0)
    # A loaded machine may take longer than a Pi to answer.
    patient = tool.station.AGENT.replace("SLOW_ANSWER_S = 0.05", "SLOW_ANSWER_S = 60.0")
    assert patient != tool.station.AGENT
    (home / "boot_id").write_text("one\n", encoding="utf-8")
    patient = patient.replace("/proc/sys/kernel/random/boot_id", str(home / "boot_id"))
    patient = patient.replace("/proc/net/udp", str(home / "udp"))
    monkeypatch.setattr(tool.station, "AGENT", patient)
    monkeypatch.setattr(tool.runner.Pico.press, "__defaults__", (0.0,))

    ports = {1: _Port(), 2: _Port()}
    monkeypatch.setattr(tool.station.Station, "sockets", lambda _self: {f"OFTEST{n}": f"usb:host:{n}" for n in (1, 2)})
    web = _Web(ports)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    (data / "config.toml").write_text(
        f'web_pin = "{_PIN}"\nweb_port = {web.server_port}\npsn_system_name = "Own name"\n'
        "controlled_marker_ids = [7]\n[grid]\nwidth = 31.0\norigin_length = 2.5\n[own]\nkept = true\n"
        f"[osc]\nport = {web.osc.getsockname()[1]}\n",
        encoding="utf-8",
    )
    (data / "config.toml.bak").write_text("# the one before\n", encoding="utf-8")
    (data / "markers.toml").write_text("".join(f"[[marker]]\nid = {n}\n" for n in (1, 2, 7)), encoding="utf-8")
    yield _Station(tool, home, data, web, runs, ports)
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
def test_a_report_says_what_a_value_had_to_be(station: _Station) -> None:
    def check(ctx: Any) -> None:
        ctx.note("rate_hz", 40, "54 to 61")
        ctx.note("packets", 7)

    station.run(check)
    (attempt,) = json.loads((station.runs / "report.json").read_text(encoding="utf-8"))["results"][0]["attempts"]
    assert (attempt["values"], attempt["limits"]) == ({"rate_hz": 40, "packets": 7}, {"rate_hz": "54 to 61"})


@pytest.mark.integration
def test_a_run_uses_the_test_settings_and_puts_the_stations_own_back(station: _Station) -> None:
    before = station.files()

    run = station.run(lambda ctx: ctx.note("marker", ctx.station.position(2)), picos={1: "mouse3d", 2: "mouse3d"})

    assert (run.trouble, run.settings, run.clean()) == ([], "restored", True)
    assert [result.outcome for result in run.results] == ["passed"]
    assert run.results[0].attempts[0].values["marker"] == pytest.approx(_HOME)
    loaded = station.loaded()
    assert (loaded["controlled_marker_ids"], loaded["grid"]["width"]) == ([1, 2], 12.0)
    assert (loaded["web_pin"], loaded["psn_system_name"], loaded["own"]) == (_PIN, "Own name", {"kept": True})
    assert loaded["grid"]["origin_length"] == 2.5
    pins = [(pin["slot"], pin["key"]) for pin in loaded["controller"]["slot_pins"]]
    assert pins == [(1, "usb:host:1"), (2, "usb:host:2")]
    assert station.services() == ["stop", "start", "stop", "start"]
    assert station.files() == before
    assert not station.backup.exists()
    assert (station.home / ".openfollow-busy").read_text(encoding="utf-8") == ""


@pytest.mark.integration
@pytest.mark.parametrize("group", ["236.10.10.10", "236.1.2.3"])
def test_the_outputs_are_sent_to_the_test_pi(station: _Station, monkeypatch: pytest.MonkeyPatch, group: str) -> None:
    monkeypatch.setenv("SSH_CONNECTION", "192.0.2.1 50000 192.0.2.2 22")
    if group != "236.10.10.10":
        station.config.write_text(f'psn_mcast_ip = "{group}"\n' + station.config.read_text(encoding="utf-8"))
    heard: list[tuple[Any, ...]] = []
    receivers = SimpleNamespace(
        listen=lambda *addresses: heard.append(addresses), port={"rttrpm": 41000, "osc": 42000}.__getitem__
    )

    run = station.run(lambda ctx: ctx.note("receivers", ctx.receivers is receivers), receivers=receivers)

    assert run.results[0].attempts[0].values == {"receivers": True}
    assert heard == [("192.0.2.1", "192.0.2.2", group, 200)]
    loaded = station.loaded()
    assert (loaded["rttrpm_output"]["host"], loaded["rttrpm_output"]["port"]) == ("192.0.2.1", 41000)
    (destination,) = loaded["osc_destinations"]["destinations"]
    assert (destination["id"], destination["host"], destination["port"]) == ("station-check", "192.0.2.1", 42000)
    assert loaded["osc"]["allowed_sender_ips"] == ["127.0.0.1", "192.0.2.1"]


@pytest.mark.integration
def test_outputs_that_cannot_be_received_are_no_fault_of_openfollow(
    station: _Station, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SSH_CONNECTION", "192.0.2.1 50000 192.0.2.2 22")

    def taken(*_addresses: Any) -> None:
        raise OSError("address already in use")

    run = station.run(_pass, receivers=SimpleNamespace(listen=taken))
    assert (run.results, run.settings, run.clean()) == ([], "restored", False)
    assert any("cannot be received: address already in use" in trouble for trouble in run.trouble)


@pytest.mark.integration
@pytest.mark.parametrize(("address", "reached"), [("192.0.2.2", True), ("192.0.2.22", False), ("", False)])
def test_a_station_that_sends_on_another_interface_is_not_blamed(
    station: _Station, monkeypatch: pytest.MonkeyPatch, address: str, reached: bool
) -> None:
    monkeypatch.setenv("SSH_CONNECTION", "192.0.2.1 50000 192.0.2.2 22")
    station.config.write_text(
        'psn_source_iface = "show0"\n' + station.config.read_text(encoding="utf-8"), encoding="utf-8"
    )
    shown = f"2: show0    inet {address}/24 brd 192.0.2.255 scope global show0" if address else ""
    _script(station.home.parent / "bin" / "ip", f'#!/bin/bash\n[ "$5" = show0 ] && echo "{shown}"\n')
    receivers = SimpleNamespace(listen=lambda *_addresses: None, port={"rttrpm": 41000, "osc": 42000}.__getitem__)

    run = station.run(_pass, receivers=receivers)

    assert run.settings == "restored" and run.clean() == reached
    assert reached or any("sends on another interface" in trouble for trouble in run.trouble)


@pytest.mark.unit
def test_a_marker_without_a_name_goes_by_its_number(tool: SimpleNamespace) -> None:
    station = tool.station.Station("station", "", "")
    station.get = lambda _path: {"entries": [{"id": 1, "name": "Lead"}, {"id": 2, "name": ""}]}
    assert station.marker_names() == {1: "Lead", 2: "Marker 2"}


@pytest.mark.integration
def test_the_pin_stays_on_the_station(station: _Station) -> None:
    def fail(ctx: Any) -> None:
        ctx.station.get("/api/unknown")

    run = station.run(fail)

    assert run.results[0].outcome == "failed"
    written = [path.read_text(encoding="utf-8") for path in station.runs.iterdir() if path.suffix != ".png"]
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
    assert run.results[0].attempts[0].files == [f"001-test.0-1.{kind}" for kind in ("png", "json", "log")]
    (motion,) = json.loads((station.runs / "001-test.0-1.json").read_text(encoding="utf-8"))
    assert all(sample[1:] == pytest.approx(_HOME) and 0 <= sample[0] < 5 for sample in motion["markers"]["2"])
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
    run = station.run(_pass, picos={1: "mouse3d", 2: "mouse3d"})
    assert run.results[0].outcome == "skipped"
    assert run.results[0].attempts[0].reason == "needs Pico 2"
    assert not run.clean()


@pytest.mark.integration
def test_a_check_without_the_part_of_the_rig_it_needs_is_skipped(station: _Station) -> None:
    run = station.run(_pass, picos={1: "mouse3d"}, card=None, needs=("card",))
    assert [(result.outcome, result.attempts[0].reason) for result in run.results] == [
        ("skipped", "needs the capture card")
    ]
    assert not list(station.runs.glob("*.png"))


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
def test_every_check_begins_with_its_devices_at_rest_and_the_markers_at_home(station: _Station) -> None:
    def leave_a_mess(ctx: Any) -> None:
        ctx.picos[1].do("axis lx 500")
        ctx.station.lock(True)
        station.web.places = {1: (3.0, 1.0, 0.0), 2: (4.0, 1.0, 0.0)}

    seen = []

    def look(ctx: Any) -> None:
        seen.append((station.web.locked, [ctx.station.is_at(marker, _HOME) for marker in (1, 2)]))

    run = station.run(leave_a_mess, look, picos={1: "xbox"})

    assert run.clean()
    assert seen == [(False, [True, True])]
    sent = station.ports[1].sent
    assert sent[sent.index("axis lx 500") + 1 :][:2] == ["status", "release"]
    assert [command for command in station.ports[2].sent if command.startswith("plug")] == ["plug mouse3d OFTEST2"]
    # Parking marker 2 for a moment selects marker 1.
    parks = [message[0] for message in station.web.messages if "park" in message[0]]
    assert parks == ["/marker/2/park", "/marker/2/unpark"] * 2


@pytest.mark.integration
def test_the_stations_own_keyboard_is_not_taken_for_a_pico(station: _Station) -> None:
    station.web.own_keyboards = 1
    seen: list[int] = []
    run = station.run(lambda ctx: seen.append(ctx.station.keyboards()), picos={2: "keyboard"})
    assert run.clean()
    assert seen == [2]


@pytest.mark.integration
def test_an_unplugged_pico_joins_again_for_the_next_check(station: _Station) -> None:
    assert station.run(lambda ctx: ctx.picos[1].unplug(), _pass).clean()
    sent = station.ports[1].sent
    assert sent[sent.index("unplug") + 1 :][:2] == ["status", "plug mouse3d OFTEST1"]


@pytest.mark.integration
def test_the_settings_are_loaded_again_after_a_check_that_failed_or_changed_them(station: _Station) -> None:
    before = station.files()

    def change(ctx: Any) -> None:
        ctx.spend_settings()
        station.config.write_text("changed = true\n" + station.config.read_text(encoding="utf-8"), encoding="utf-8")

    def fail(ctx: Any) -> None:
        ctx.expect(False, "broken")

    run = station.run(change, _pass, fail, _pass)

    assert [result.outcome for result in run.results] == ["passed", "passed", "failed", "passed"]
    # The first load, one after the change, one after each failed attempt, and the restore.
    assert station.services() == ["stop", "start"] * 5
    for number in range(1, 5):
        started = tomllib.loads((station.home / f"started-{number}.toml").read_text(encoding="utf-8"))
        assert started == station.loaded()
    assert station.files() == before


@pytest.mark.integration
def test_a_check_of_the_video_gets_the_stations_own_source(station: _Station) -> None:
    own = {
        "video_source_type": "rtsp", "rtsp_url": "rtsp://192.0.2.7/one", "rtsp_user": "viewer",
        "rtsp_password": "example", "rtsp_orientation": "rotate-180", "video_input_iface": "eth1",
    }  # fmt: skip
    lines = "".join(f'{name} = "{value}"\n' for name, value in own.items())
    station.config.write_text(lines + station.config.read_text(encoding="utf-8"), encoding="utf-8")
    before, said = station.files(), []
    plug = SimpleNamespace(restore=lambda: said.append(len(station.services())))

    station.run(_pass, _pass, _pass, _pass, own_video=(1, 2), camera_plug=plug)

    sources = []
    for number in range(1, 5):
        started = tomllib.loads((station.home / f"started-{number}.toml").read_text(encoding="utf-8"))
        sources.append({name: started[name] for name in own})
        assert (started["controlled_marker_ids"] == [1, 2]) is (number < 4)
    assert sources[1] == sources[3] == own  # the last are the station's own settings again
    assert sources[0] == sources[2] and not set(sources[0].values()) & set(own.values())
    assert said == [0, 6]  # at the start, and before the station gets its own settings back
    assert station.files() == before


@pytest.mark.integration
def test_the_station_says_how_many_packets_it_dropped(station: _Station) -> None:
    head = "   sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode ref"
    socket = "  {}: 00000000:{:04X} 00000000:0000 07 00000000:00000000 00:00000000 00000000  1000 0 5 2 0000 {}"
    lines = [
        f"{head} pointer drops",
        socket.format(1, 8765, 12),
        socket.format(2, 8766, 400),
        socket.format(3, 8765, 3),
    ]
    (station.home / "udp").write_text("\n".join(lines) + "\n", encoding="ascii")
    link = station.link()
    link.connect()
    assert link.call("udp_drops", port=8765) == 15
    assert link.call("udp_drops", port=9) == 0
    link.close()


@pytest.mark.integration
def test_a_station_that_restarted_is_found_again(station: _Station) -> None:
    boot_id = station.home / "boot_id"
    link = station.link()
    link.connect()
    earlier = link.call("boot_id")
    link.drop()
    assert not link.connected
    with pytest.raises(station.tool.station.StationLost):
        link.call("boot_id")
    with pytest.raises(station.tool.station.StationError, match="the station did not start within 1 s"):
        link.wait_boot(earlier, 1)  # it answers, but never went off
    boot_id.write_text("two\n", encoding="utf-8")
    link.wait_boot(earlier, 60)
    assert link.call("boot_id") != earlier
    link.close()


@pytest.mark.integration
def test_the_check_after_a_restart_connects_by_itself(station: _Station) -> None:
    before = station.files()
    assert station.run(lambda ctx: ctx.station.drop(), _pass).clean()
    assert station.files() == before


@pytest.mark.integration
def test_every_attempt_keeps_the_pictures_a_check_takes(station: _Station) -> None:
    card = SimpleNamespace(newest=lambda: SimpleNamespace(png=lambda: b"a picture"), save=lambda _path: False)

    def check(ctx: Any) -> None:
        ctx.keep_picture("start")

    def fail(ctx: Any) -> None:
        ctx.keep_picture("start")
        ctx.expect(False, "broken")

    run = station.run(check, fail, card=card)

    names = ["001-test.0-1-start.png", "002-test.1-1-start.png", "002-test.1-2-start.png"]
    kept = [name for result in run.results for attempt in result.attempts for name in attempt.files if "start" in name]
    assert kept == names
    assert all((run.directory / name).read_bytes() == b"a picture" for name in names)


@pytest.mark.integration
@pytest.mark.parametrize("ends", ["passes", "fails", "is stopped"])
def test_the_recordings_of_a_check_are_deleted_and_no_others(station: _Station, ends: str) -> None:
    def check(ctx: Any) -> None:
        ctx.record()
        station.web.recording = "idle"  # the power went
        station.web.recorded = None
        ctx.record()
        ctx.expect(ends != "fails", "broken")
        if ends == "is stopped":
            raise KeyboardInterrupt

    with contextlib.suppress(KeyboardInterrupt):
        assert station.run(check).trouble == []
    assert station.web.kept == ["one of the station"]
    assert station.web.recording == "idle"


@pytest.mark.integration
@pytest.mark.parametrize("by", ["the restore command", "the next run"])
def test_a_recording_of_a_run_that_died_does_not_keep_the_settings_away(
    station: _Station, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    before = station.files()

    with monkeypatch.context() as patch:
        patch.setattr(station.tool.runner.Runner, "_end", lambda _self: None)  # as if it were killed
        station.run(lambda ctx: ctx.record())
    assert station.web.recording == "recording" and station.files() != before
    if by == "the next run":
        assert station.run(_pass).clean()
    else:
        run = station.tool.runner.Run(time.time(), station.runs)
        assert station.tool.runner.Runner(station.link(), {}, run, log=station.said.append).restore_earlier()
    assert (station.web.recording, station.web.kept) == ("idle", ["one of the station"])
    assert station.files() == before


@pytest.mark.integration
def test_a_recording_of_someone_else_goes_on(station: _Station) -> None:
    def check(ctx: Any) -> None:
        ctx.record()
        station.web.recording, station.web.recorded = "recording", "one of the station"

    station.run(check)
    assert (station.web.kept, station.web.stops, station.web.recording) == (["one of the station"], 0, "recording")


@pytest.mark.integration
def test_a_recording_that_stays_is_reported(station: _Station, monkeypatch: pytest.MonkeyPatch) -> None:
    station.web.undeletable = ("recording 3",)
    monkeypatch.setattr(station.tool.runner, "DELETE_S", 0.1)

    def check(ctx: Any) -> None:
        for _ in range(3):
            ctx.record()
            ctx.station.post("/api/recording/stop", {})
        station.web.kept.remove("recording 4")  # gone already

    run = station.run(check)
    assert not run.clean()
    assert "still on the station: recording 3:" in run.trouble[0]
    assert station.web.kept == ["one of the station", "recording 3"]


@pytest.mark.integration
def test_recordings_are_deleted_while_the_test_settings_allow_it(station: _Station) -> None:
    # The station's own settings, put back at the end, have recording off.
    station.web.may_record = lambda: (
        tomllib.loads(station.config.read_text(encoding="utf-8")).get("web_pin")
        and (tomllib.loads(station.config.read_text(encoding="utf-8"))["controlled_marker_ids"] != [7])
    )
    assert station.run(lambda ctx: ctx.record()).trouble == []
    assert station.web.kept == ["one of the station"]


@pytest.mark.integration
def test_a_long_check_holds_the_station_and_notices_when_it_is_taken(station: _Station) -> None:
    def check(ctx: Any) -> None:
        ctx.renew()
        ctx.station.busy = lambda *_words: (75, "a gate")
        ctx.renew()

    result = station.run(check).results[0]
    assert "the station was taken by" in result.attempts[0].reason


@pytest.mark.integration
def test_a_check_without_its_test_data_is_skipped(
    station: _Station, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(station.tool.runner.testdata, "missing", lambda name: f"the test data {name}")
    result = station.run(_pass, data="a-show").results[0]
    assert (result.outcome, result.attempts[0].reason) == ("skipped", "needs the test data a-show")


@pytest.mark.integration
def test_a_run_begins_with_the_camera_on(station: _Station) -> None:
    done = []
    plug = SimpleNamespace(restore=lambda: done.append("on"))
    station.run(lambda _ctx: done.append("check"), camera_plug=plug)
    assert done == ["on", "check", "on"]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("kind", "media", "wanted"),
    [
        *(("testpattern", "default:concert", "released"), ("testpattern", "a-show.mp4", "internal")),
        *(("rtsp", "default:concert", "room camera"), ("ndi", "", "internal"), ("", "", "internal")),
    ],
)
def test_pictures_have_the_class_of_the_station_s_video(station: _Station, kind: str, media: str, wanted: str) -> None:
    config = station.data / "config.toml"
    own = f'video_source_type = "{kind}"\ntestpattern_selected_media = "{media}"\n'
    config.write_text(own + config.read_text(encoding="utf-8"), encoding="utf-8")
    run = station.run(_pass, own_video=(0,))
    assert run.results[0].attempts[0].pictures == wanted
    assert station.may_be_seen[-2:] == [wanted != "internal", False] and not any(station.may_be_seen[:-2])
    assert station.run(_pass).results[0].attempts[0].pictures == "released"  # with the test settings


@pytest.mark.integration
def test_hdmi_can_be_looked_at_only_with_harmless_settings_and_data(
    station: _Station, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = station.data / "config.toml"
    config.write_text('video_source_type = "srt"\n' + config.read_text(encoding="utf-8"), encoding="utf-8")
    during: list[bool] = []
    station.run(*[lambda _ctx: during.append(station.may_be_seen[-1])] * 3, own_video=(1,))
    assert during == [True, False, True] and station.may_be_seen[-1] is False
    monkeypatch.setattr(station.tool.runner.testdata, "class_of", lambda _name: "internal")
    monkeypatch.setattr(station.tool.runner.testdata, "missing", lambda _name: "")
    station.run(lambda _ctx: during.append(station.may_be_seen[-1]), data="a-show")
    assert during[-1] is False


@pytest.mark.integration
def test_a_check_that_changes_the_video_changes_the_class(station: _Station) -> None:
    def check(_ctx: Any) -> None:
        config = station.data / "config.toml"
        config.write_text(config.read_text(encoding="utf-8").replace('"testpattern"', '"rtsp"'), encoding="utf-8")

    assert station.run(check).results[0].attempts[0].pictures == "room camera"


@pytest.mark.unit
@pytest.mark.parametrize(("name", "wanted"), [("", "released"), ("show-2h", "released"), ("a-show", "internal")])
def test_pictures_have_the_class_of_the_test_data(
    station: _Station, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, wanted: str
) -> None:
    listed = tmp_path / "list.toml"
    listed.write_text('[show-2h]\nclass = "anonymised"\n"a.csv.gz" = ""\n[a-show]\nclass = "internal"\n', "utf-8")
    monkeypatch.setattr(station.tool.runner.testdata.class_of, "__defaults__", (listed,))
    assert station.tool.runner.shown.of_data(name) == wanted


@pytest.mark.unit
@pytest.mark.parametrize("entry", ['class = "public"', "", 'class = "anonymised"\n"show.mp4" = ""'])
def test_a_data_set_without_a_fitting_class(station: _Station, tmp_path: Path, entry: str) -> None:
    listed = tmp_path / "list.toml"
    listed.write_text(f"[a-show]\n{entry}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="a-show"):
        station.tool.runner.testdata.load_list(listed)


@pytest.mark.integration
def test_both_plugs_are_on_at_the_end_even_when_one_does_not_answer(station: _Station) -> None:
    restored = []

    def silent() -> None:
        restored.append("station")
        raise station.tool.station.RigError("no answer from the plug")

    run = station.run(
        _pass,
        station_plug=SimpleNamespace(finish_cut=silent),
        camera_plug=SimpleNamespace(restore=lambda: restored.append("camera")),
    )
    assert run.settings == "restored" and restored == ["camera", "camera", "station"]


@pytest.mark.integration
def test_a_page_comes_back_as_its_text(station: _Station) -> None:
    link = station.link()
    link.connect()
    assert link.get("/page").strip() == "<div>a page</div>"
    assert link.submit("/form", ref="a|b c") == {"ref": ["a|b c"]}
    link.close()


def _jpeg(*parts: tuple[int, bytes]) -> bytes:
    segments = (bytes([0xFF, kind]) + (len(body) + 2).to_bytes(2, "big") + body for kind, body in parts)
    return b"\xff\xd8" + b"".join(segments)


@pytest.mark.integration
@pytest.mark.parametrize("kind", [0xC0, 0xC2])  # all at once, and ever finer
def test_the_size_of_the_snapshot_is_read_from_its_header(station: _Station, kind: int) -> None:
    size = b"\x08" + (480).to_bytes(2, "big") + (640).to_bytes(2, "big") + b"\x03"
    station.web.snapshot = _jpeg((0xE0, b"JFIF\0"), (0xDB, b"\xff\xc0" + bytes(63)), (kind, size), (0xDA, b""))
    link = station.link()
    link.connect()
    assert link.call("snapshot_size") == [640, 480]
    station.web.snapshot = b"<html>something else</html>"
    with pytest.raises(station.tool.station.StationError, match="no JPEG picture"):
        link.call("snapshot_size")
    link.close()


@pytest.mark.integration
@pytest.mark.parametrize(
    ("missing", "outcome"), [(list, "passed"), (lambda: ["gstreamer1.0-x"], "skipped"), (None, "skipped")]
)
def test_checks_with_a_test_video_need_its_packages(
    station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch, missing: Any, outcome: str
) -> None:
    def broken() -> list[str]:
        raise station.tool.station.RigError("the video source does not start")

    main = station.tool.main
    monkeypatch.setattr(main.video, "missing", missing or broken)
    only = {"test.one": station.tool.registry.Check("test.one", "test", "A check", _pass, needs=("test_video",))}
    monkeypatch.setattr(station.tool.registry, "load_checks", lambda: only)
    command("run", "--test", "test.one")
    (report,) = station.runs.glob("*/report.json")
    (result,) = json.loads(report.read_text(encoding="utf-8"))["results"]
    assert result["outcome"] == outcome
    if outcome == "skipped":
        assert result["attempts"][0]["reason"] == "needs the packages for test videos"


@pytest.mark.unit
def test_a_usb_device_is_found_by_its_serial_number(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openfollow.input.controller_identity import resolve_key

    device = tmp_path / "devices/platform/host.0/usb3/3-2"
    for directory, serial in ((device, "OFTEST1"), (device.parent, "host.0")):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "serial").write_text(f"{serial}\n", encoding="utf-8")
    (device / "devpath").write_text("2\n", encoding="utf-8")
    (device / "busnum").write_text("3\n", encoding="utf-8")
    (device / "input5").mkdir()
    (tmp_path / "bus/usb/devices").mkdir(parents=True)
    for target in (device, device.parent):
        (tmp_path / "bus/usb/devices" / target.name).symlink_to(target)
    (tmp_path / "class/input/event5").mkdir(parents=True)
    (tmp_path / "class/input/event5/device").symlink_to(device / "input5")
    monkeypatch.setattr(tool.agent, "SYSFS", tmp_path)

    sockets = tool.agent.Agent(tmp_path).op_sockets()

    assert sockets == {"OFTEST1": resolve_key("/dev/input/event5", sysfs_root=tmp_path)}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("page", "wanted"),
    [
        ('0.50<span class="x">not picked up</span></span>', (0.5, False)),
        ('1.00<span class="x" data-picked-up>not picked up</span></span>', (1.0, True)),
    ],
)
def test_a_fader_is_read_from_its_page(tool: SimpleNamespace, page: str, wanted: tuple[float, bool]) -> None:
    station = tool.station.Station("station", "", "")
    other = '<span id="midi-fader-strip-value-1" class="y">0.25<span class="x" data-picked-up>on</span></span>'
    station.get = lambda _path: f'{other}<span id="midi-fader-strip-value-2" class="y">{page}'
    assert station.fader(2) == wanted
    with pytest.raises(tool.station.StationError, match="no fader 3"):
        station.fader(3)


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
def test_a_run_waits_for_a_station_that_starts(station: _Station, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(station.tool.runner, "REACH_PAUSE_S", 0.0)
    connect, tries = station.tool.station.Station.connect, iter([True, True, False])

    def late(link: Any) -> None:
        if next(tries, False):
            raise station.tool.station.StationLost("the station does not answer")
        connect(link)

    monkeypatch.setattr(station.tool.station.Station, "connect", late)
    assert station.run(lambda _context: None, wait_s=60.0).clean()
    assert station.said[:2] == ["Waiting for the station: the station does not answer"] * 2
    assert station.waited_for[:3] == ["", "the station does not answer", ""]


@pytest.mark.integration
@pytest.mark.parametrize("full", [False, True])
def test_a_run_says_when_its_checks_are_over(station: _Station, full: bool) -> None:
    before, station.full = station.files(), full
    station.run(_pass)
    assert [now for now, _ in station.now] == ["", "test.0", ""]
    assert station.now[-1][1] < station.services().count("start")  # before the station gets its settings back
    assert station.files() == before


@pytest.fixture
def command(station: _Station, monkeypatch: pytest.MonkeyPatch) -> Callable[..., int]:
    """``python3 -m station_check`` on this station, whose only check is ``test.one``."""
    main = station.tool.main
    monkeypatch.setattr(main, "RUNS", station.runs)
    monkeypatch.setattr(main, "PID", station.runs / "running.pid")
    monkeypatch.setattr(main, "LOCK_S", 0.0)
    monkeypatch.setattr(main, "PORTS", {"1": 1, "2": 2})
    monkeypatch.setattr(main, "SerialPort", station.ports.get)
    monkeypatch.setattr(main.capture, "find_device", lambda: None)
    monkeypatch.setattr(main, "load_plugs", dict)
    monkeypatch.setattr(main.video, "missing", list)
    monkeypatch.setenv("SSH_CONNECTION", "192.0.2.1 1 192.0.2.2 2")
    unheard = SimpleNamespace(listen=lambda *_: None, port=lambda _output: 9, close=lambda: None)
    monkeypatch.setattr(main, "Receivers", lambda: unheard)
    return lambda *words: main.main(["--data-dir", str(station.data), "--python", sys.executable, *words])


def _only_check(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, check: Callable[[Any], None]) -> None:
    only = {"test.one": tool.registry.Check("test.one", "test", "A check", check)}
    monkeypatch.setattr(tool.registry, "load_checks", lambda: only)


@pytest.mark.integration
@pytest.mark.parametrize(("data", "seen"), [("free", True), ("anonymised", True), ("internal", False)])
def test_what_hdmi_shows_can_be_looked_at_during_a_run(
    station: _Station,
    command: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    data: str,
    seen: bool,
) -> None:
    main, tool = importlib.import_module("station_check.__main__"), station.tool
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    newest = SimpleNamespace(data=b"picture", at=1e12)
    card = SimpleNamespace(newest=lambda: newest, save=lambda _path: False, close=lambda: None)
    monkeypatch.setattr(main.capture, "find_device", lambda: "card")
    monkeypatch.setattr(main.capture.Capture, "open", lambda _device: card)
    monkeypatch.setattr(main.live, "EVERY_S", 0.005)
    monkeypatch.setattr(tool.runner.testdata, "class_of", lambda _name: data)
    monkeypatch.setattr(tool.runner.testdata, "missing", lambda _name: "")
    (tmp_path / "station-check.asked").touch()
    there: list[bool] = []

    def check(_context: Any) -> None:
        deadline = time.monotonic() + (10 if seen else 0.1)
        while not (written := (tmp_path / "station-check.yuyv").exists()) and time.monotonic() < deadline:
            time.sleep(0.005)
        there.append(written)

    only = {"test.one": tool.registry.Check("test.one", "test", "A check", check, data="show")}
    monkeypatch.setattr(tool.registry, "load_checks", lambda: only)
    assert command("run", "--test=test.one", f"--report={station.runs / '20300101-000000'}") == 0
    assert there == [seen]
    assert not (tmp_path / "station-check.yuyv").exists()


@pytest.mark.integration
def test_a_run_reports_while_it_goes_on(
    station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch
) -> None:
    report = station.runs / "20300101-000000"
    seen: list[dict[str, Any]] = []
    _only_check(
        station.tool, monkeypatch, lambda _context: seen.append(json.loads((report / "report.json").read_text("utf-8")))
    )
    arguments = ("run", "--test=test.one", "--repeat=2", "--by=laptop", f"--report={report}")
    assert command(*arguments) == 0
    assert [(run["now"], len(run["results"]), run["planned"], run["ended"]) for run in seen] == [
        ("test.one", 0, 2, 0.0),
        ("test.one", 1, 2, 0.0),
    ]
    last = json.loads((report / "report.json").read_text("utf-8"))
    assert (last["now"], len(last["results"]), last["by"], last["settings"]) == ("", 2, "laptop", "restored")
    assert last["ended"] > last["started"]
    assert last["wanted"] == {"profile": None, "scopes": [], "tests": ["test.one"], "repeat": 2}
    assert "started by laptop" in (report / "report.md").read_text("utf-8")
    assert "laptop" not in (report / "summary.md").read_text("utf-8")


@pytest.mark.integration
def test_nothing_goes_beside_a_run(
    station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch
) -> None:
    beside: list[int] = []
    _only_check(
        station.tool,
        monkeypatch,
        lambda _context: beside.extend(
            command(*words) for words in (("run", "--test=test.one"), ("restore",), ("testbench",))
        ),
    )
    assert command("run", "--test=test.one") == 0
    assert beside == [4, 4, 4]


@pytest.mark.integration
def test_a_run_that_takes_no_lock_is_seen(
    station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(station.tool.main, "_running", lambda: 1)
    assert command("restore") == 4


@pytest.mark.integration
def test_the_testbench_command(
    station: _Station,
    command: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    silent = SimpleNamespace(is_on=lambda: _raise(station.tool.station.RigError("silent")))
    plugs = {"camera": SimpleNamespace(is_on=lambda: True, watts=lambda: 4.5), "station": silent}
    monkeypatch.setattr(station.tool.main, "load_plugs", lambda: plugs)
    held = {"id": "gate", "who": "a gate", "since": time.time(), "until": time.time() + 600}
    (station.home / ".openfollow-busy").write_text(json.dumps(held), encoding="utf-8")

    assert command("testbench") == 0

    found = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (found["picos"], found["capture_card"]) == ([1, 2], False)
    assert found["plugs"] == {"camera": {"on": True, "watts": 4.5}, "station": {"answers": False}}
    assert (found["station"]["answers"], found["station"]["openfollow"]) == (True, "1.2.3")
    assert found["station"]["in_use_by"].startswith("a gate") and not found["station"]["has_test_settings"]

    monkeypatch.setattr(station.tool.station, "SSH", ("false",))
    assert command("testbench") == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["station"]["answers"] is False


class _Socket:
    """A plug that keeps what it was told."""

    def __init__(self, name: str) -> None:
        self.name, self.cuts, self.on = name, list[int](), True

    def cut(self, seconds: int) -> None:
        self.cuts.append(seconds)

    def restore(self) -> None:
        self.on = True

    def is_on(self) -> bool:
        return self.on


@pytest.fixture
def sockets(station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch) -> dict[str, _Socket]:
    plugs = {name: _Socket(name) for name in ("station", "camera")}
    monkeypatch.setattr(station.tool.main, "load_plugs", lambda: plugs)
    return plugs


@pytest.mark.integration
@pytest.mark.parametrize("name", ["station", "camera"])
def test_a_plug_by_hand(
    station: _Station,
    command: Callable[..., int],
    sockets: dict[str, _Socket],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    used = iter(["a gate", ""])
    call = station.tool.station.Station.call
    monkeypatch.setattr(
        station.tool.station.Station,
        "call",
        lambda link, op, **words: next(used) if op == "in_use" else call(link, op, **words),
    )
    station.web.recording = "recording"
    assert command("plug", name, "off") == 1
    assert "in use" in capsys.readouterr().err and sockets[name].cuts == []
    station.web.recording = "idle"
    assert command("plug", name, "off", "--seconds", "30") == 0
    assert sockets[name].cuts == [30]
    assert json.loads(capsys.readouterr().out)["on_again_in_s"] == 30
    assert command("plug", name, "on") == 0


@pytest.mark.integration
def test_the_station_counts_as_in_use_while_it_is_off(
    station: _Station, command: Callable[..., int], sockets: dict[str, _Socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = station.home / ".openfollow-busy"
    call = station.tool.station.Station.call
    monkeypatch.setattr(
        station.tool.station.Station,
        "call",
        lambda link, op, **words: "" if op == "in_use" else call(link, op, **words),
    )
    held = {"id": "gate", "who": "a gate", "since": time.time(), "until": time.time() + 600}
    entry.write_text(json.dumps(held), encoding="utf-8")
    assert command("plug", "station", "off") == 1 and sockets["station"].cuts == []
    entry.write_text("", encoding="utf-8")
    assert command("plug", "station", "off", "--seconds", "120") == 0
    left = json.loads(entry.read_text(encoding="utf-8"))["until"] - time.time()
    assert 120 < left <= 420


@pytest.mark.integration
def test_a_silent_station_is_cut_only_on_purpose(
    station: _Station, command: Callable[..., int], sockets: dict[str, _Socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(station.tool.station, "SSH", ("false",))
        assert command("plug", "station", "off") == 3 and sockets["station"].cuts == []
        assert command("plug", "station", "off", "--although-silent") == 0 and sockets["station"].cuts == [10]
    # Now it answers, only OpenFollow does not say whether it records.
    call = station.tool.station.Station.call

    def silent(link: Any, op: str, **words: Any) -> Any:
        if op == "in_use":
            raise station.tool.station.StationError("no answer")
        return call(link, op, **words)

    monkeypatch.setattr(station.tool.station.Station, "call", silent)
    assert command("plug", "station", "off") == 3
    entry = station.home / ".openfollow-busy"
    assert entry.read_text(encoding="utf-8") == ""
    held = {"id": "gate", "who": "a gate", "since": time.time(), "until": time.time() + 600}
    entry.write_text(json.dumps(held), encoding="utf-8")
    assert command("plug", "station", "off", "--although-silent") == 1  # a gate is no silence
    assert sockets["station"].cuts == [10]


@pytest.mark.integration
def test_a_station_that_cannot_write_is_cut_on_purpose_unless_it_is_in_use(
    station: _Station, command: Callable[..., int], sockets: dict[str, _Socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    (station.home / ".openfollow-busy").mkdir()  # nothing can be noted there
    used = iter(["", "", "an update"])
    call = station.tool.station.Station.call
    monkeypatch.setattr(
        station.tool.station.Station,
        "call",
        lambda link, op, **words: next(used) if op == "in_use" else call(link, op, **words),
    )
    assert command("plug", "station", "off") == 3 and sockets["station"].cuts == []
    assert command("plug", "station", "off", "--although-silent") == 0 and sockets["station"].cuts == [10]
    assert command("plug", "station", "off", "--although-silent") == 1 and sockets["station"].cuts == [10]


@pytest.mark.integration
@pytest.mark.parametrize("words", [("plug", "camera", "off"), ("pico", "1", "axis x 1000")])
def test_a_busy_entry_whose_answer_was_lost_does_not_stay(
    station: _Station,
    command: Callable[..., int],
    sockets: dict[str, _Socket],
    monkeypatch: pytest.MonkeyPatch,
    words: tuple[str, ...],
) -> None:
    busy = station.tool.station.Station.busy

    def lost(link: Any, *said: str) -> Any:
        done = busy(link, *said)
        return _raise(station.tool.station.StationLost("timed out")) if said[0] == "take" else done

    monkeypatch.setattr(station.tool.station.Station, "busy", lost)
    assert command(*words) == (3 if words[0] == "plug" else 1)
    assert station.ports[1].sent == [] and sockets["camera"].cuts == []
    assert (station.home / ".openfollow-busy").read_text(encoding="utf-8") == ""


@pytest.mark.integration
@pytest.mark.parametrize("words", [("plug", "camera", "off"), ("pico", "1", "axis x 1000")])
def test_a_connection_that_ends_leaves_the_station_free(
    station: _Station,
    command: Callable[..., int],
    sockets: dict[str, _Socket],
    monkeypatch: pytest.MonkeyPatch,
    words: tuple[str, ...],
) -> None:
    def lost(link: Any, _op: str, **_words: Any) -> Any:
        link.close()
        raise station.tool.station.StationLost("gone")

    monkeypatch.setattr(station.tool.station.Station, "call", lost)
    assert command(*words) == (3 if words[0] == "plug" else 1)
    assert station.ports[1].sent == [] and sockets["camera"].cuts == []
    assert (station.home / ".openfollow-busy").read_text(encoding="utf-8") == ""


@pytest.mark.integration
def test_a_cut_that_fails_leaves_the_station_free(
    station: _Station, command: Callable[..., int], sockets: dict[str, _Socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sockets["camera"], "cut", lambda _seconds: _raise(station.tool.station.RigError("no answer")))
    assert command("plug", "camera", "off") == 1
    assert (station.home / ".openfollow-busy").read_text(encoding="utf-8") == ""


@pytest.mark.unit
@pytest.mark.parametrize(("updating", "wanted"), [(True, "an update"), (False, "someone logged in")])
def test_who_uses_a_station_is_known_while_openfollow_does_not_answer(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, updating: bool, wanted: str
) -> None:
    def run(command: list[str], **_options: Any) -> SimpleNamespace:
        said = {"list-sessions": "7 1000 someone\n", "show-session": "Remote=yes\nState=active\n"}
        return SimpleNamespace(returncode=0 if updating else 3, stdout=said.get(command[1], ""))

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tool.agent, "subprocess", SimpleNamespace(run=run))
    agent = tool.agent.Agent(tmp_path)
    monkeypatch.setattr(agent, "op_http", lambda _path: _raise(OSError("not running")))
    assert agent.op_in_use() == wanted
    assert agent.op_restartable() == ("an update" if updating else "")  # whoever is logged in stays that


@pytest.mark.integration
@pytest.mark.parametrize("words", [("station", "off", "--seconds", "4"), ("camera", "off", "--seconds", "601")])
def test_a_plug_is_not_off_for_long(
    command: Callable[..., int], sockets: dict[str, _Socket], words: tuple[str, ...]
) -> None:
    assert command("plug", *words) == 2
    assert sockets[words[0]].cuts == []


@pytest.mark.integration
def test_a_device_by_hand(station: _Station, command: Callable[..., int], capsys: pytest.CaptureFixture[str]) -> None:
    assert command("pico", "2", "plug xbox", "wait 1", "axis lx -500") == 0
    assert station.ports[2].sent == ["plug xbox", "axis lx -500", "release"]
    assert json.loads(capsys.readouterr().out)["held"] is False
    assert command("pico", "--hold", "2", "button a 1") == 0
    assert station.ports[2].sent[-1] == "button a 1"
    assert (station.home / ".openfollow-busy").read_text(encoding="utf-8") == ""


@pytest.fixture
def quick(station: _Station, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Movement runs that take no time; what ``moving.json`` says at each pause."""
    seen: list[dict[str, Any]] = []

    def sleep(_seconds: float) -> None:
        seen.append(json.loads((station.runs / "moving.json").read_text(encoding="utf-8")))

    monkeypatch.setattr(station.tool.main.movement, "time", SimpleNamespace(sleep=sleep, monotonic=time.monotonic))
    return seen


@pytest.mark.integration
def test_a_movement_run_by_hand(
    station: _Station, command: Callable[..., int], quick: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert command("move", "2", "gamepad", "triggers") == 0
    sent = station.ports[2].sent
    assert sent[:3] == ["status", "plug gamepad OFTEST2", "button rt 1"] and sent[-1] == "release"
    begun, over = capsys.readouterr().out.splitlines()
    title = {"pico": 2, "device": "gamepad", "name": "triggers", "title": "Triggers", "seconds": 3.2}
    assert json.loads(begun) == title and over.endswith("The movement run is over.")
    assert quick[0] == title | {"pid": os.getpid(), "begun": None}
    assert quick[-1]["begun"] == pytest.approx(time.time(), abs=60)
    assert not (station.runs / "moving.json").exists()
    assert (station.home / ".openfollow-busy").read_text(encoding="utf-8") == ""


@pytest.mark.integration
def test_a_typical_minute_with_the_settings_of_the_station(
    station: _Station, command: Callable[..., int], quick: list[dict[str, Any]]
) -> None:
    assert quick == []
    speeds = {}
    for speed in (2.0, 8.0):
        station.web.move_speed = speed
        station.ports[1].sent.clear()
        assert command("move", "1", "mouse3d", "typical") == 0
        values = [int(words.split()[2]) for words in station.ports[1].sent if words.startswith("axis")]
        speeds[speed] = max(map(abs, values))
    assert 0 < speeds[8.0] < speeds[2.0] <= 1000  # a faster marker needs less


@pytest.mark.integration
@pytest.mark.parametrize(
    ("words", "status", "said"),
    [
        (("1", "mouse3d", "gone"), 2, "no such movement run: mouse3d gone"),
        (("1", "mouse3d", "circle"), 1, "the station is in use: a recording"),
    ],
)
def test_a_movement_run_that_is_not_played(
    station: _Station,
    command: Callable[..., int],
    capsys: pytest.CaptureFixture[str],
    words: tuple[str, ...],
    status: int,
    said: str,
) -> None:
    station.web.recording = "recording"
    assert command("move", *words) == status
    assert capsys.readouterr().err.strip() == said
    assert station.ports[1].sent == [] and not (station.runs / "moving.json").exists()


@pytest.mark.integration
def test_what_a_dead_movement_run_left_is_gone_with_the_next_command(
    station: _Station, command: Callable[..., int]
) -> None:
    for left, sent in (('{"pico": 2}', ["release", "status"]), ('{"pico": 7}', ["status"]), ("", ["status"])):
        (station.runs / "moving.json").write_text(left, encoding="utf-8")
        station.ports[2].sent.clear()
        assert command("testbench") == 0
        assert station.ports[2].sent == sent  # what was pressed is let go of
        assert not (station.runs / "moving.json").exists()


@pytest.mark.integration
def test_stop_ends_a_movement_run(
    station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    killed: list[tuple[int, int]] = []
    main = station.tool.main
    monkeypatch.setattr(main, "os", SimpleNamespace(**vars(os) | {"kill": lambda *how: killed.append(how)}))
    monkeypatch.setattr(main, "_ours", lambda pid: pid == 41)
    (station.runs / "moving.json").write_text('{"pid": 41}', encoding="utf-8")
    assert command("stop") == 0 and killed == [(41, signal.SIGTERM)]
    (station.runs / "moving.json").write_text('{"pid": 42}', encoding="utf-8")
    assert command("stop") == 0 and len(killed) == 1
    assert "The movement run ends" in (said := capsys.readouterr().out) and "No run is going on." in said


@pytest.mark.integration
def test_nothing_greets_beside_the_answer_of_the_station(tool: SimpleNamespace, tmp_path: Path) -> None:
    """What is said there ends up in the message a person gets."""
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    code = (
        "import pathlib, sys; from station_check import agent\n"
        "print(agent.Agent(pathlib.Path(sys.argv[1])).op_feel('gamepad')['curve'][50])"
    )
    path = os.pathsep.join([str(Path(tool.agent.__file__).parents[1]), *sys.path])
    env = os.environ | {"PYTHONPATH": path}
    env.pop("PYGAME_HIDE_SUPPORT_PROMPT", None)
    done = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)], env=env, capture_output=True, text=True, timeout=60
    )
    assert (done.stdout, done.stderr) == ("0.5\n", "")


@pytest.mark.unit
def test_the_axis_that_steers_is_the_one_of_the_settings(tool: SimpleNamespace, tmp_path: Path) -> None:
    def steer(device: str, settings: str) -> dict[str, tuple[str, int]]:
        (tmp_path / "config.toml").write_text(settings, encoding="utf-8")
        found = tool.agent.Agent(tmp_path).op_feel(device)["steer"]
        return {way: (axis, sign) for way, (axis, sign, _dead, _gain) in found.items()}

    tilted = 'map_pan_x = "none"\nmap_pan_y = "none"\nmap_lift = "none"\nmap_pitch = "y"\nmap_roll = "x"\n'
    assert steer("mouse3d", "") == {"x": ("x", 1), "y": ("y", -1), "z": ("z", -1)}
    assert steer("mouse3d", f"[mouse3d]\n{tilted}") == {"x": ("roll", -1), "y": ("pitch", -1)}
    assert steer("mouse3d", f"[mouse3d]\n{tilted}invert_roll = true\n")["x"] == ("roll", 1)
    assert steer("gamepad", "") == {"x": ("rx", 1), "y": ("ry", 1)}
    assert steer("xbox", '[controller]\nmove_xy_stick = "left"\ninvert_y = true\n') == {"x": ("lx", 1), "y": ("ly", -1)}
    assert steer("keyboard", "") == {}


@pytest.mark.unit
@pytest.mark.parametrize("device", ["mouse3d", "gamepad"])
@pytest.mark.parametrize(
    ("named", "half"),
    [("linear", 0.5), ("square", 0.25), ("quadratic", 0.25), ("log", 0.0306), ("logarithmic", 0.5), (None, 0.5)],
)
def test_the_curve_is_the_one_openfollow_makes_of_the_settings(
    tool: SimpleNamespace, tmp_path: Path, device: str, named: str | None, half: float
) -> None:
    section = {"gamepad": "controller"}.get(device, device)
    curve = f'curve = "{named}"\n' if named else ""
    (tmp_path / "config.toml").write_text(f"[{section}]\n{curve}unknown = 1\n", encoding="utf-8")
    feel = tool.agent.Agent(tmp_path).op_feel(device)
    assert len(feel["curve"]) == 101 and feel["curve"][50] == pytest.approx(half, abs=0.0001)
    assert feel["steer"]["x"][2:] == (0.05, 1.0)  # the defaults of OpenFollow


@pytest.mark.unit
def test_only_axes_that_belong_together_are_shaped_together(tool: SimpleNamespace, tmp_path: Path) -> None:
    def together(device: str, settings: str = "") -> bool:
        (tmp_path / "config.toml").write_text(settings, encoding="utf-8")
        return bool(tool.agent.Agent(tmp_path).op_feel(device)["together"])

    assert together("gamepad") and together("mouse3d")
    assert together("mouse3d", '[mouse3d]\nmap_pan_x = "y"\nmap_pan_y = "x"\n')
    assert not together("mouse3d", '[mouse3d]\nmap_pan_y = "none"\nmap_pitch = "y"\n')
    assert not together("mouse3d", '[mouse3d]\nmap_pan_y = "none"\n')


@pytest.mark.integration
def test_openfollow_is_restarted_by_hand(
    station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    station.web.recording = "recording"
    assert command("restart") == 1 and "in use: a recording" in capsys.readouterr().err
    station.web.recording = "idle"
    done: list[str] = []
    monkeypatch.setattr(station.tool.station.Station, "restart", lambda _link: done.append("restart"))
    call = station.tool.station.Station.call
    asked: list[str] = []

    def answer(link: Any, op: str, **words: Any) -> Any:
        asked.append(op)
        return "an update" if asked.count("restartable") == 1 and op == "restartable" else call(link, op, **words)

    monkeypatch.setattr(station.tool.station.Station, "call", answer)
    assert command("restart") == 1 and done == [] and "restartable" in asked
    assert command("restart") == 0 and done == ["restart"]
    assert json.loads(capsys.readouterr().out)["restarted"] is True
    assert (station.home / ".openfollow-busy").read_text(encoding="utf-8") == ""


@pytest.mark.integration
def test_a_silent_station_is_restarted_only_when_somebody_says_so(
    station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch
) -> None:
    done: list[str] = []
    monkeypatch.setattr(station.tool.station.Station, "restart", lambda _link: done.append("restart"))

    def silent(_link: Any, _path: str) -> Any:
        raise station.tool.station.StationError("OpenFollow does not answer")

    with monkeypatch.context() as only:  # it may record although its web interface hangs
        only.setattr(station.tool.station.Station, "get", silent)
        assert command("restart") == 3 and done == []
    monkeypatch.setattr(station.tool.station, "SSH", ("false",))
    assert command("restart") == 3 and done == []
    assert command("restart", "--although-silent") == 0 and done == ["restart"]


@pytest.mark.integration
@pytest.mark.parametrize("lets_go", [True, False])
def test_a_run_gets_the_capture_card_from_whoever_shows_its_picture(
    station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch, lets_go: bool
) -> None:
    main, closed = station.tool.main, list[bool]()
    card = SimpleNamespace(newest=lambda: None, save=lambda _path: False, close=lambda: closed.append(True))
    opened: list[str] = []
    monkeypatch.setattr(main.capture, "find_device", lambda: "card")
    monkeypatch.setattr(main.capture.Capture, "open", lambda device: opened.append(device) or card)
    monkeypatch.setattr(main, "CARD_S", 0.05)
    _only_check(station.tool, monkeypatch, _pass)
    with (station.runs / "card.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        if lets_go:
            sleep = time.sleep

            def let_go(seconds: float) -> None:
                fcntl.flock(held, fcntl.LOCK_UN)
                sleep(min(seconds, 0.01))

            monkeypatch.setattr(main, "time", SimpleNamespace(**vars(time) | {"sleep": let_go}))
        assert command("run", "--test=test.one", f"--report={station.runs / '20300101-000000'}") == 0
    assert (opened, closed) == ((["card"], [True]) if lets_go else ([], []))


@pytest.mark.integration
def test_a_device_leaves_a_station_in_use_alone(
    station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch
) -> None:
    station.web.recording = "recording"
    assert command("pico", "1", "plug xbox") == 1

    def silent(_link: Any, _path: str) -> Any:
        raise station.tool.station.StationError("OpenFollow does not answer")

    monkeypatch.setattr(station.tool.station.Station, "get", silent)
    assert command("pico", "1", "plug xbox") == 1
    monkeypatch.setattr(station.tool.station, "SSH", ("false",))
    assert command("pico", "1", "plug xbox") == 1
    assert station.ports[1].sent == []


@pytest.mark.integration
def test_commands_that_take_too_long_end_with_nothing_pressed(
    station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter([0.0, 1.0, 101.0])
    monkeypatch.setattr(station.tool.hand, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    assert command("pico", "1", "axis x 1000", "axis y 1000") == 1
    assert station.ports[1].sent == ["axis x 1000", "release"]


@pytest.mark.integration
def test_what_a_device_did_is_told_although_the_connection_ended(
    station: _Station, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch
) -> None:
    busy = station.tool.station.Station.busy

    def ended(link: Any, *words: str) -> Any:
        return _raise(station.tool.station.StationLost("gone")) if words[0] == "release" else busy(link, *words)

    monkeypatch.setattr(station.tool.station.Station, "busy", ended)
    assert command("pico", "1", "axis x 1000") == 0


@pytest.mark.integration
@pytest.mark.parametrize(
    "commands",
    [["restart"], [""], ["plug xbox\nrestart"], ["wait x"], ["wait 60001"], ["status"] * 51, ["at " + "1" * 80]],
)
def test_commands_a_pico_does_not_get(station: _Station, command: Callable[..., int], commands: list[str]) -> None:
    assert command("pico", "1", *commands) == 2
    assert station.ports[1].sent == []


def _raise(exc: Exception) -> None:
    raise exc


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
    run = station.run(_pass, _pass, wait_s=60)
    assert run.clean()
    assert "Waiting for the station: a recording" in station.said
    assert station.waited_for[:3] == ["", "a recording", ""] and "a recording" not in station.waited_for[3:]
    plan = json.loads((station.runs / "report.json").read_text(encoding="utf-8"))["plan"]
    assert [(item["name"], item["runs"]) for item in plan] == [("test.0", 1), ("test.1", 1)]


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
    assert link.position(2) == (0.0, 0.0, 0.0)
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
    path.write_text(tool.runner.PROFILE, encoding="utf-8")
    config = load_config(str(path))
    for name, wanted in _flat(tomllib.loads(path.read_text(encoding="utf-8"))).items():
        value: Any = config
        for part in name.split("."):
            value = value[int(part)] if isinstance(value, dict) else getattr(value, part)
        if isinstance(value, list) and value and dataclasses.is_dataclass(value[0]):
            # A list may be filled up, and an entry holds fields the file leaves out.
            entries = [dataclasses.asdict(entry) for entry in value]
            value = [{key: entry[key] for key in row} for entry, row in zip(entries, wanted, strict=False)]
        assert value == wanted, name


@pytest.mark.unit
def test_no_setting_of_the_station_reaches_the_input_checks(tool: SimpleNamespace) -> None:
    settings = tomllib.loads(tool.runner.PROFILE)
    unused = {
        "controller": {
            *("button_name_style", "marker_fader_max_speed_s"),
            *(f"{menu}_{key}" for menu in ("btn_settings", "src_btn") for key in ("confirm", "cancel")),  # read nowhere
            "slot_pins",  # set by the runner
        },
        "mouse3d": {f"{part}_{axis}" for part in ("sens", "deadzone", "invert") for axis in ("pitch", "yaw", "roll")},
    }
    config = AppConfig()
    for section, left in unused.items():
        fields = {field.name for field in dataclasses.fields(getattr(config, section))}
        assert fields - set(settings[section]) == left
    assert {*DEFAULT_SHOWN_FEATURES, "rttrpm"} == set(settings["ui"]["shown_features"])


@pytest.mark.unit
def test_the_checks_know_the_test_settings(tool: SimpleNamespace) -> None:
    settings = tomllib.loads(tool.runner.PROFILE)
    marker = settings["marker"]
    assert [marker[f"default_pos_{axis}"] for axis in "xyz"] == list(tool.runner.HOME)
    assert set(settings["marker_move_speeds"].values()) == {tool.runner.SPEED}
    assert settings["midi"]["patches"][1]["serial"] == tool.runner.Pico(2, _Port()).serial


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
        full = {"too slow": 1.5, "dead": 0.0, "wrong way": -2.0}.get(self.fault, 2.0)
        if command == "axis x 1000":
            self.speed = full
        elif self.fault != "no stop":
            self.speed = 0.0

    def press(self, _button: str) -> None:
        if self.fault != "no reset":
            self.place = list(_HOME)

    def position(self, _marker: int) -> tuple[float, ...]:
        return tuple(self.place)

    def is_at(self, _marker: int, place: tuple[float, ...]) -> bool:
        return tuple(self.place) == place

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
        ("wrong way", "moved at -2.00 m/s"),
        ("no stop", "kept moving"),
        ("no reset", "the reset of marker 1"),
    ],
)
def test_the_base_test_finds(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str, reason: str) -> None:
    marker = _Marker(tool, monkeypatch, fault)
    with pytest.raises(tool.station.CheckFailed, match=reason):
        tool.base.mouse3d(tool.runner.Context(marker, marker.picos))


@pytest.mark.unit
def test_the_pointer_lands_on_the_stage_position_on_any_screen(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    mouse = importlib.import_module("station_check.checks.mouse")
    monkeypatch.setattr(mouse, "time", SimpleNamespace(sleep=lambda _s: None))
    link = SimpleNamespace(
        stats=lambda: {"system": {"output_resolution": {"width": 1001, "height": 501}}},
        post=lambda _path, body: {"points": [[(body["w"] - 1) / 4, (body["h"] - 1) / 2]]},
    )
    port = _Port()
    mouse._point(tool.runner.Context(link, {}), tool.runner.Pico(2, port), 0.0, 0.0)
    assert port.sent == ["at 8192 16384"]
    link.stats = lambda: {"system": {"output_resolution": None}}
    with pytest.raises(tool.station.CheckFailed, match="draws no picture"):
        mouse._point(tool.runner.Context(link, {}), tool.runner.Pico(2, port), 0.0, 0.0)


def _way(tool: SimpleNamespace, **speeds: tuple[float, float, float]) -> Any:
    """Markers ``m1`` and ``m2`` moving for a second at the speeds given, in m/s."""
    motion = tool.station.Motion()
    for marker in (1, 2):
        speed = speeds.get(f"m{marker}", (0.0, 0.0, 0.0))
        motion.samples[marker] = [(n / 50, *(part * n / 50 for part in speed)) for n in range(51)]
    return motion


@pytest.mark.unit
@pytest.mark.parametrize(
    ("speeds", "reason"),
    [
        ({"m1": (0.0, -2.0, 0.0)}, None),
        ({"m1": (0.0, -1.85, 0.0)}, None),
        ({}, "marker 1 moved at 0.00 m/s along -Y"),
        ({"m1": (0.0, 2.0, 0.0)}, "marker 1 moved at -2.00 m/s along -Y"),
        ({"m1": (0.0, -1.7, 0.0)}, "marker 1 moved at 1.70 m/s"),
        ({"m1": (0.0, -2.3, 0.0)}, "marker 1 moved at 2.30 m/s"),
        ({"m1": (0.0, -2.0, 0.1)}, "marker 1 also moved 0.10 m in Z"),
        ({"m1": (0.0, -2.0, 0.0), "m2": (0.1, 0.0, 0.0)}, "marker 2 moved 0.10 m"),
    ],
)
def test_a_marker_has_to_go_where_it_is_pushed(tool: SimpleNamespace, speeds: Any, reason: str | None) -> None:
    context = tool.runner.Context(None, {})
    motion = _way(tool, **speeds)
    if reason is None:
        tool.moves.expect_move(context, motion, "push", 1, (0, -1, 0))
    else:
        with pytest.raises(tool.station.CheckFailed, match=reason):
            tool.moves.expect_move(context, motion, "push", 1, (0, -1, 0))


@pytest.mark.unit
def test_a_halt_of_a_moving_marker_is_measured(tool: SimpleNamespace) -> None:
    motion = _way(tool, m1=(2.0, 0.0, 0.0))
    assert tool.moves.longest_halt(motion, 1) == pytest.approx(0.02)
    assert tool.moves.longest_halt(motion, 2) == pytest.approx(1.0)
    way = motion.samples[1]
    stuck = [(at, *way[20][1:]) if 20 <= n < 32 else (at, *place) for n, (at, *place) in enumerate(way)]
    motion.samples[1] = stuck
    assert tool.moves.longest_halt(motion, 1) == pytest.approx(0.24)
    motion.samples[1] = way[:20] + way[32:]  # the station did not say where it was
    assert tool.moves.longest_halt(motion, 1) == pytest.approx(0.26)


@pytest.mark.integration
def test_a_check_can_start_openfollow_again_with_the_test_settings(station: _Station) -> None:
    def restart(ctx: Any) -> None:
        ctx.station.restart()

    run = station.run(restart)
    assert run.results[0].outcome == "passed"
    assert station.services() == ["stop", "start", "restart", "stop", "start"]


@pytest.mark.unit
def test_a_marker_that_left_and_came_back_did_not_stand_still(tool: SimpleNamespace) -> None:
    context, motion = tool.runner.Context(None, {}), _way(tool)
    tool.moves.expect_still(context, motion, "while typing", 1, 2)
    motion.samples[2][20] = (0.4, 0.0, -0.4, 0.0)
    with pytest.raises(tool.station.CheckFailed, match="while typing: marker 2 moved 0.40 m"):
        tool.moves.expect_still(context, motion, "while typing", 1, 2)


@pytest.mark.integration
def test_a_pico_the_station_does_not_see_is_no_fault_of_openfollow(
    station: _Station, monkeypatch: pytest.MonkeyPatch
) -> None:
    def vanish(ctx: Any) -> None:
        def gone(*_args: Any) -> None:
            raise station.tool.station.StationError("the Picos did not happen")

        monkeypatch.setattr(station.tool.station.Station, "sockets", gone)
        ctx.spend_settings()

    run = station.run(vanish, _pass)
    assert [result.outcome for result in run.results] == ["passed", "error"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("moved_first", "moves_for", "reason"),
    [(True, 0.1, None), (False, 0.0, "did not move"), (True, 0.9, "still moved after its device was pulled")],
)
def test_a_marker_has_to_stop_when_its_device_is_pulled(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, moved_first: bool, moves_for: float, reason: str | None
) -> None:
    monkeypatch.setattr(tool.moves, "time", SimpleNamespace(sleep=lambda _s: None))
    motion = tool.station.Motion()
    motion.samples[1] = [(n / 50, min(n / 50, moves_for), 0.0, 1.6) for n in range(51)]
    link = SimpleNamespace(track=lambda _m: contextlib.nullcontext(motion), is_at=lambda _m, _p: not moved_first)
    context = tool.runner.Context(link, {})
    pico = tool.runner.Pico(1, _Port())
    if reason is None:
        place = tool.moves.lose_while(context, pico, 1, "axis x 1000")
        assert (place, pico.do("status")["open"]) == ((moves_for, 0.0, 1.6), "0")
        with pytest.raises(tool.station.CheckFailed, match="marker 1 moved while its device came back"):
            tool.moves.expect_left(context, 1, place)
    else:
        with pytest.raises(tool.station.CheckFailed, match=reason):
            tool.moves.lose_while(context, pico, 1, "axis x 1000")


@pytest.mark.unit
@pytest.mark.parametrize("curve", ["linear", "square", "log"])
@pytest.mark.parametrize("deadzone", [0.0, 0.05])
@pytest.mark.parametrize("push", [(0.8, 0.0), (0.75, -0.27), (0.56, 0.56)])
def test_a_diagonal_push_is_expected_at_the_speed_openfollow_gives_it(
    tool: SimpleNamespace, curve: str, deadzone: float, push: tuple[float, float]
) -> None:
    given = math.hypot(*shape_pair(*push, deadzone, deadzone, curve))
    assert tool.moves.pair_share(*push, deadzone, curve) == pytest.approx(given)


# Meters per second a station gave for 80 % of the travel at 0, 20 and 45 degrees, and its directions.
_STICK = {"linear": (1.552, 1.557, 1.499), "square": (1.205, 1.213, 1.186), "log": (0.454, 0.454, 0.403)}
_PUCK = {"linear": (1.641, 1.596, 1.609), "square": (1.282, 1.277, 1.267), "log": (0.489, 0.497, 0.5)}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("check", "slot", "speeds", "ways"),
    [("gamepad.diagonal", 2, _STICK, (0, 19.3, 44.6)), ("mouse3d.diagonal", 1, _PUCK, (0, 19.9, 45.0))],
)
@pytest.mark.parametrize(
    ("slower", "turned", "refused"),
    [
        (1.0, 0.0, ""),
        (0.8, 0.0, "log: a push at 45 degrees moved marker . at 0.[34]. m/s, not 0.[45]."),
        (1.0, 3.0, "log: a push at 45 degrees moved marker . at 4[78]"),
    ],
)
def test_a_diagonal_push_passes_as_a_station_answers_it(
    tool: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    check: str,
    slot: int,
    speeds: dict[str, tuple[float, ...]],
    ways: tuple[float, ...],
    slower: float,
    turned: float,
    refused: str,
) -> None:
    answers = iter([(curve, *answer) for curve, row in speeds.items() for answer in zip(row, ways, strict=True)])
    sent: list[str] = []

    def push(_ctx: Any, _pico: Any, command: str, seconds: float) -> SimpleNamespace:
        sent.append(command)
        curve, speed, way = next(answers)
        if (curve, round(way)) == ("log", 45):
            speed, way = speed * slower, way + turned
        x, y = speed * math.cos(math.radians(way)), speed * math.sin(math.radians(way))
        return SimpleNamespace(moved=lambda _m: (x, y, 0.0), speed=lambda _m, axis: (x, y)[axis])

    def expect(holds: bool, otherwise: str) -> None:
        if not holds:
            raise tool.station.CheckFailed(otherwise)

    run = tool.registry.load_checks()[check].run  # before the patch: a check module keeps the push it imports
    monkeypatch.setattr(tool.moves, "push", push)
    monkeypatch.setattr(tool.moves.time, "sleep", lambda _s: None)
    ctx = SimpleNamespace(
        station=SimpleNamespace(submit=lambda *_a, **_k: None, place=lambda _p: None),
        picos={slot: None},
        spend_settings=lambda: None,
        note=lambda *_a: None,
        expect=expect,
    )
    if refused:
        with pytest.raises(tool.station.CheckFailed, match=refused):
            run(ctx)
    else:
        run(ctx)
    assert len(sent) == 9 and len({*sent}) == 3


@pytest.mark.unit
def test_every_check_belongs_to_an_area_and_needs_devices_a_pico_can_be(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(_TEST_PI / "pico"))
    devices = {role.NAME for role in importlib.import_module("roles").ROLES}
    checks = tool.registry.load_checks()
    assert {check.area for check in checks.values()} <= {
        *("base", "gamepad", "input", "mouse3d"),
        *("hud", "osc", "otp", "psn", "rttrpm", "video"),
        *("power", "long"),
    }
    assert {need for check in checks.values() for need in check.needs} <= set(tool.runner.PARTS)
    assert set(tool.runner.PARTS) == {field.name for field in dataclasses.fields(tool.runner.Rig)}
    for check in checks.values():
        assert set(check.picos) <= {1, 2} and set(check.picos.values()) <= devices, check.name
    # OpenFollow lets a lone controller steer the selected marker instead of the one of its slot.
    lone = [name for name, check in checks.items() if check.area == "gamepad" and set(check.picos) == {2}]
    assert not lone
    assert set(checks["input.keyboard_layout"].picos) == {1, 2}
    full = [check.name for check, _count in tool.registry.select(checks, tool.registry.load_profiles()["full"])]
    assert set(full) == {name for name, check in checks.items() if check.area != "long"}
    # Nothing runs on a station that lost its power but the checks that take it away.
    assert {name.partition(".")[0] for name in full[-6:]} == {"power"}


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
    assert {"short", "full", "long"} <= set(profiles)
    for wanted in profiles.values():
        assert tool.registry.select(checks, wanted)
    picked = [tool.registry.select(checks, profiles[name]) for name in ("full", "long")]
    assert {check.name for each in picked for check, _ in each} == set(checks)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("arguments", "wanted"),
    [
        ([], {"base": 1}),
        (["--scope", "midi", "--repeat", "2"], {"base": 1, "midi": 2}),
        (["--test", "midi.fader"], {"midi.fader": 1}),
        (["--test", "midi.fader", "--profile", "long"], {"base": 1, "long": 1, "midi.fader": 1}),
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


@pytest.mark.integration
def test_what_a_run_that_died_left_does_not_look_like_a_run(station: _Station, command: Callable[..., int]) -> None:
    station.runs.mkdir(exist_ok=True)
    (station.runs / "running.pid").write_text("1", encoding="utf-8")
    command("testbench")
    assert not (station.runs / "running.pid").exists()
