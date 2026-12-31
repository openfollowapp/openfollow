# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The service of the test Pi (scripts/hw_validation/test_pi/station_service), asked over HTTP.

A small program stands in for the checks, so a run is a real process that writes a real report.
"""

from __future__ import annotations

import base64
import http.client
import importlib
import io
import json
import re
import tarfile
import threading
import time
import urllib.error
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_TEST_PI = Path(__file__).resolve().parents[1] / "scripts" / "hw_validation" / "test_pi"
_PIN = "472913"

# Behaves as the file ``how`` beside it says.
_CHECKS = """
import json, pathlib, signal, sys, time
how = json.loads(pathlib.Path("how").read_text()) if pathlib.Path("how").exists() else {}
command, *arguments = sys.argv[1:]
with open("calls", "a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
if command == "list":
    checks = [{"name": "base.health", "area": "base"}, {"name": "psn.rate", "area": "psn"}]
    print(json.dumps({"checks": checks, "profiles": {"short": {}, "full": {}}}))
elif command == "rig":
    print("12:00:00 Pico 2 is not used: no answer")
    print(json.dumps({"picos": [1], "station": {"answers": True}}))
elif command in ("plug", "pico"):
    if how.get("dead") and "--although-silent" in arguments:
        print("the plug does not answer", file=sys.stderr)
        sys.exit(1)
    if how.get("silent") and "--although-silent" not in arguments:
        print("the station does not say what it is doing", file=sys.stderr)
        sys.exit(3)
    if how.get("exit"):
        print("the station is in use: a gate", file=sys.stderr)
        sys.exit(how["exit"])
    print(json.dumps({command: arguments}))
elif command == "restore":
    while pathlib.Path("hold").exists():
        time.sleep(0.01)
    sys.exit(how.get("restore", 0))
elif how.get("exit"):
    print("refused for a reason")
    sys.exit(how["exit"])
else:
    values = dict(argument[2:].split("=", 1) for argument in arguments)
    directory = pathlib.Path(values["report"])
    directory.mkdir()
    attempt = {"outcome": "failed", "reason": "no answer from 192.0.2.7", "seconds": 1.0,
               "values": {"rate_hz": how.get("rate", 60)}, "files": ["001-psn.rate-1.log", "001-psn.rate-1.png"]}
    if "shows" in how:
        attempt["pictures"] = how["shows"]
    (directory / "001-psn.rate-1.log").write_text(
        "2030-01-01T10:00:00+00:00 some-host openfollow[7]: opening rtsp://user:secret@192.0.2.7/live\\n")
    (directory / "001-psn.rate-1.png").write_bytes(b"\\x89PNG\\r\\n\\x1a\\npicture")
    def report(ended):
        whole = directory / "new"
        whole.write_text(json.dumps({
            "started": 1.0, "ended": ended, "directory": str(directory), "about": {"openfollow": "9.8.7"},
            "by": values["by"], "source": values["source"],
            "planned": how.get("planned", 1 if ended else 2), "now": "" if ended else "base.health",
            "trouble": how.get("trouble", []), "settings": how.get("settings", "restored"),
            "results": [{"name": "psn.rate", "area": "psn", "title": "Rate",
            "outcome": how.get("outcome", "failed"), "attempts": [attempt]}]}))
        whole.replace(directory / "report.json")
    def stop(*_):
        report(time.time())
        sys.exit(1)
    signal.signal(signal.SIGTERM, stop)
    report(0.0)
    while pathlib.Path("hold").exists():
        time.sleep(0.01)
    if how.get("dies"):
        sys.exit(9)
    report(time.time())
    sys.exit(1)
"""


class _GitHub:
    """Branches with their checks; ``None`` as the commit is one that does not exist, and offline nothing answers."""

    def __init__(self, checks: Path) -> None:
        self.branches = {"main": "a" * 40}
        self.checks, self.offline, self.asked = checks, False, list[str]()
        self.extra: dict[str, bytes] = {}
        self.empty = False

    def __call__(self, url: str) -> io.BytesIO:
        self.asked.append(url)
        if self.offline:
            raise urllib.error.URLError("no route")
        repository = "openfollowapp/openfollow/"
        kind, _, rest = url.partition(repository)
        if kind == "https://api.github.com/repos/":
            branch = rest.removeprefix("branches/").replace("%2F", "/")
            if branch not in self.branches:
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)  # type: ignore[arg-type]
            return io.BytesIO(json.dumps({"commit": {"sha": self.branches[branch]}}).encode())
        assert kind == "https://codeload.github.com/" and rest.removeprefix("tar.gz/") in self.branches.values()
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w:gz") as archive:
            tree = "repo-1/scripts/"
            files = {
                f"{tree}station_busy.py": b"",
                f"{tree}hw_validation/README.md": b"not needed",
                f"{tree}hw_validation/test_pi/pico_command.py": b"",
                f"{tree}hw_validation/test_pi/station_check/__main__.py": (
                    self.checks / "station_check" / "__main__.py"
                ).read_bytes(),
            }
            for name, content in ({} if self.empty else files | self.extra).items():
                member = tarfile.TarInfo(name)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
            link = tarfile.TarInfo(f"{tree}hw_validation/test_pi/link.py")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
            archive.addfile(link)
        return io.BytesIO(packed.getvalue())


class _Rig:
    """A service, with a clock that is moved by hand."""

    def __init__(self, tmp_path: Path, tool: SimpleNamespace) -> None:
        self.tool, self.path = tool, tmp_path
        self.checks, self.runs, self.state = tmp_path / "checks", tmp_path / "runs", tmp_path / "state"
        (self.checks / "station_check").mkdir(parents=True)
        (self.checks / "station_check" / "__main__.py").write_text(_CHECKS, encoding="utf-8")
        self.runs.mkdir()
        self.how()
        self.later = 0.0
        self.said: list[str] = []
        self.access = tool.access.Access(self.state / "access.json", clock=lambda: self.later)
        self.access.set_pin(_PIN)
        self.key = self.access.add_key("laptop")
        self.server: Any = None
        self.github = _GitHub(self.checks)
        self.github.offline = True  # the runs then use the checks that are installed
        self.start()

    def how(self, **values: Any) -> None:
        (self.checks / "how").write_text(json.dumps(values), encoding="utf-8")

    @property
    def held(self) -> Path:
        """While this file exists a run goes on."""
        return self.checks / "hold"

    def calls(self) -> list[list[str]]:
        lines = (self.checks / "calls").read_text(encoding="utf-8").splitlines()
        return [call for call in map(json.loads, lines) if call[0] != "list"]

    def start(self) -> None:
        """The service, or after ``stop`` the next one."""
        self.jobs = self.tool.jobs.Jobs(
            self.state, self.checks, self.runs, log=self.said.append, clock=lambda: time.time() + self.later
        )
        versions = self.tool.versions.Versions(
            self.state, self.checks, fetch=self.github, clock=lambda: time.time() + self.later
        )
        service = self.tool.service.Service(self.jobs, self.tool.reports.Reports(self.runs), versions, self.access)
        self.server = self.tool.api.Server(("127.0.0.1", 0), service, self.access, self.said.append)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def ask(self, method: str, path: str, body: Any = None, **headers: str) -> tuple[int, dict[str, Any]]:
        link = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        text = body if isinstance(body, str | None) else json.dumps(body)
        link.request(method, f"/api/v1{path}", text, {"Authorization": f"Bearer {self.key}"} | headers)
        answer = link.getresponse()
        data = answer.read()
        content = json.loads(data) if "json" in answer.headers["Content-Type"] else {"data": data}
        link.close()
        return answer.status, content

    def order(self, **order: Any) -> int:
        status, job = self.ask("POST", "/runs", order)
        assert status == 202, job
        number: int = job["id"]
        return number

    def until(self, number: int, *states: str) -> dict[str, Any]:
        deadline = time.monotonic() + 20
        while True:
            self.jobs.tick()
            job = self.ask("GET", f"/runs/{number}")[1]
            if job["state"] in states and (job["state"] != "running" or "report" in job):
                return job
            assert time.monotonic() < deadline, job
            time.sleep(0.01)


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    names = ("access", "api", "jobs", "mcp", "redact", "reports", "service", "versions", "__main__")
    return SimpleNamespace(**{name.strip("_"): importlib.import_module(f"station_service.{name}") for name in names})


@pytest.fixture
def rig(tmp_path: Path, tool: SimpleNamespace) -> Iterator[_Rig]:
    rig = _Rig(tmp_path, tool)
    yield rig
    rig.held.unlink(missing_ok=True)
    rig.stop()
    if rig.jobs._child is not None:
        rig.jobs._child.wait(20)


# -- who may ask -------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize(
    ("header", "status"),
    [
        *(("", 401), ("Bearer wrong", 401), ("Bearer", 401), ("PIN 000000", 401)),
        *((f"Bearer {_PIN}", 401), (f"PIN {_PIN}", 200)),
    ],
)
def test_nobody_gets_in_without_the_pin_or_a_key(rig: _Rig, header: str, status: int) -> None:
    assert rig.ask("GET", "/runs", Authorization=header)[0] == status


@pytest.mark.integration
def test_a_key_works_until_it_is_taken_away(rig: _Rig) -> None:
    assert rig.ask("GET", "/runs")[0] == 200
    rig.tool.access.Access(rig.state / "access.json").remove_key("laptop")  # as the command does, in another process
    assert rig.ask("GET", "/runs")[0] == 401


@pytest.mark.integration
def test_neither_keys_nor_the_pin_are_kept(rig: _Rig) -> None:
    kept = rig.state / "access.json"
    assert rig.key not in kept.read_text(encoding="utf-8") and _PIN not in kept.read_text(encoding="utf-8")
    assert kept.stat().st_mode & 0o077 == 0


@pytest.mark.integration
def test_wrong_tries_lock_for_a_minute(rig: _Rig) -> None:
    for _ in range(5):
        assert rig.ask("GET", "/runs", Authorization="PIN 000000")[0] == 401
    assert rig.ask("GET", "/runs", Authorization=f"PIN {_PIN}")[0] == 429
    rig.later = 61.0
    assert rig.ask("GET", "/runs", Authorization=f"PIN {_PIN}")[0] == 200


@pytest.mark.integration
def test_a_key_gives_no_more_tries_at_the_pin(rig: _Rig) -> None:
    given = [rig.ask("GET", "/runs", Authorization="PIN 000000")[0] for _ in range(4)]
    assert rig.ask("GET", "/runs")[0] == 200
    given += [rig.ask("GET", "/runs", Authorization="PIN 000000")[0] for _ in range(2)]
    assert given == [401] * 5 + [429]


@pytest.mark.integration
def test_tries_at_the_same_time_all_count(rig: _Rig) -> None:
    given: list[int] = []
    tries = [
        threading.Thread(target=lambda: given.append(rig.ask("GET", "/runs", Authorization="PIN 000000")[0]))
        for _ in range(12)
    ]
    for each in tries:
        each.start()
    for each in tries:
        each.join()
    assert sorted(given) == [401] * 5 + [429] * 7


@pytest.mark.unit
@pytest.mark.parametrize(
    ("address", "local"),
    [
        *(("192.168.7.7", True), ("10.1.2.3", True), ("172.31.0.1", True), ("169.254.9.9", True), ("127.0.0.1", True)),
        *(("172.32.0.1", False), ("203.0.113.9", False), ("8.8.8.8", False)),
    ],
)
def test_only_the_local_network(tool: SimpleNamespace, address: str, local: bool) -> None:
    assert tool.access.is_local(address) is local


@pytest.mark.integration
def test_a_request_from_elsewhere_is_refused(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rig.tool.api, "is_local", lambda _address: False)
    assert rig.ask("GET", "/runs")[0] == 403


@pytest.mark.integration
def test_a_page_of_another_site_is_refused(rig: _Rig) -> None:
    assert rig.ask("GET", "/runs", Origin="http://example.com")[0] == 403
    assert rig.ask("GET", "/runs", Origin=f"http://127.0.0.1:{rig.server.server_port}")[0] == 200


@pytest.mark.unit
@pytest.mark.parametrize("name", ["", "-x", "a" * 41, "a/b", "laptop"])
def test_a_key_needs_a_name_of_its_own(tool: SimpleNamespace, tmp_path: Path, name: str) -> None:
    access = tool.access.Access(tmp_path / "access.json")
    access.add_key("laptop")
    with pytest.raises(ValueError):
        access.add_key(name)


@pytest.mark.unit
def test_the_commands_for_pin_and_keys(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(tool.main, "STATE", tmp_path)
    typed = iter([_PIN, _PIN, "123", "123", _PIN, "other1"])
    monkeypatch.setattr(tool.main.getpass, "getpass", lambda _prompt: next(typed))
    assert [tool.main.main(["pin"]) for _ in range(3)] == [0, 2, 2]
    assert tool.main.main(["key", "add", "laptop"]) == 0
    key = capsys.readouterr().out.splitlines()[-1]
    access = tool.access.Access(tmp_path / "access.json")
    assert access.caller(f"Bearer {key}", "127.0.0.1").name == "laptop"
    assert access.caller(f"PIN {_PIN}", "127.0.0.1").person
    assert tool.main.main(["key", "list"]) == 0
    assert capsys.readouterr().out.startswith("laptop, since ")
    assert [tool.main.main(["key", "remove", "laptop"]) for _ in range(2)] == [0, 2]


# -- runs --------------------------------------------------------------------------


@pytest.mark.integration
def test_a_run_from_the_order_to_the_report(rig: _Rig) -> None:
    rig.held.touch()
    number = rig.order(profile="full", scopes=["psn"], repeat=3)
    job = rig.until(number, "running")
    assert (job["planned"], job["done"], job["now"], job["by"]) == (2, 1, "base.health", "laptop")
    assert rig.ask("GET", "/rig") == (200, {"in_use": rig.ask("GET", "/runs")[1]["running"][0]})
    rig.held.unlink()

    job = rig.until(number, "finished")

    assert job["results"] == {"psn.rate": ["failed"]}
    (call,) = rig.calls()
    assert call[:4] == ["run", "--profile=full", "--scope=psn", "--repeat=3"] and call[5] == "--by=laptop"
    status, report = rig.ask("GET", f"/reports/{job['report']}")
    assert (status, report["by"], report["about"]["openfollow"]) == (200, "laptop", "9.8.7")
    assert rig.ask("GET", "/reports")[1]["newest"][0]["outcomes"] == {"failed": 1}


@pytest.mark.integration
def test_one_run_at_a_time_and_the_others_wait(rig: _Rig) -> None:
    rig.held.touch()
    first, second, third = rig.order(), rig.order(), rig.order()
    rig.until(first, "running")
    assert [job["id"] for job in rig.ask("GET", "/runs")[1]["waiting"]] == [second, third]
    assert rig.ask("DELETE", f"/runs/{second}")[1]["state"] == "cancelled"
    rig.held.unlink()
    rig.until(first, "finished")
    rig.later = 2.0  # the next report has the name of another second
    rig.until(third, "finished")
    assert len(rig.calls()) == 2


@pytest.mark.integration
def test_a_run_is_stopped_once(rig: _Rig) -> None:
    rig.held.touch()
    number = rig.order()
    rig.until(number, "running")
    assert [rig.ask("DELETE", f"/runs/{number}")[1]["state"] for _ in range(2)] == ["stopping"] * 2
    job = rig.until(number, "stopped")
    assert job["why"] == "by laptop"
    assert rig.ask("DELETE", f"/runs/{number}")[0] == 409
    assert len(rig.jobs.all()) == 1  # it restored the settings itself


@pytest.mark.integration
def test_a_run_goes_on_when_the_service_restarts(rig: _Rig) -> None:
    rig.held.touch()
    number = rig.order()
    rig.until(number, "running")
    rig.stop()
    rig.start()
    rig.jobs.tick()
    assert rig.ask("GET", f"/runs/{number}")[1]["state"] == "running"
    rig.held.unlink()
    rig.until(number, "finished")
    assert len(rig.calls()) == 1


@pytest.mark.integration
def test_after_a_run_that_died_the_station_gets_its_settings_back_first(rig: _Rig) -> None:
    rig.how(dies=True)
    died, following = rig.order(), rig.order()
    rig.until(died, "broken off")
    rig.how()
    rig.later = 2.0
    rig.until(following, "finished")
    assert [call[0] for call in rig.calls()] == ["run", "restore", "run"]


@pytest.mark.integration
def test_a_run_from_the_command_line_is_waited_for(rig: _Rig) -> None:
    rig.how(exit=4)
    number = rig.order()
    rig.jobs.tick()
    rig.until(number, "waiting")
    rig.how()
    rig.jobs.tick()
    assert rig.ask("GET", f"/runs/{number}")[1]["state"] == "waiting"  # not again at once
    rig.later = 16.0
    rig.until(number, "finished")


@pytest.mark.integration
def test_a_refused_run_says_why(rig: _Rig) -> None:
    rig.how(exit=2)
    assert rig.until(rig.order(), "refused")["why"] == "refused for a reason"


@pytest.mark.integration
@pytest.mark.parametrize(("status", "state"), [(0, "finished"), (1, "broken off")])
def test_the_settings_are_put_back_on_request(rig: _Rig, status: int, state: str) -> None:
    rig.how(restore=status)
    first = rig.ask("POST", "/restore")[1]["id"]
    assert rig.ask("POST", "/restore")[1]["id"] == first  # one is enough
    rig.until(first, state)


def _raise(exc: Exception) -> None:
    raise exc


@pytest.mark.integration
def test_a_restore_after_a_dead_run_is_tried_until_it_works(rig: _Rig) -> None:
    rig.how(dies=True, restore=1)
    rig.until(rig.order(), "broken off")
    (restore,) = (job["id"] for job in rig.jobs.all() if job["kind"] == "restore")
    deadline = time.monotonic() + 20
    while not (rig.jobs.get(restore)["why"] or rig.jobs.get(restore)["not_before"]):
        rig.jobs.tick()
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert rig.ask("GET", f"/runs/{restore}")[1]["state"] == "waiting"
    rig.how()
    rig.later = 61.0
    rig.until(restore, "finished")


@pytest.mark.integration
def test_a_run_that_could_not_put_the_settings_back(rig: _Rig) -> None:
    rig.how(settings="not restored", trouble=["the station is gone"])
    assert rig.until(rig.order(), "broken off")["why"] == "the station is gone"
    assert [job["kind"] for job in rig.jobs.all()] == ["run", "restore"]


@pytest.mark.integration
@pytest.mark.parametrize(("planned", "state"), [(1, "finished"), (2, "broken off")])
def test_trouble_after_the_last_check_leaves_the_run_whole(rig: _Rig, planned: int, state: str) -> None:
    rig.how(planned=planned, trouble=["a recording is still there"])
    assert rig.until(rig.order(), "finished", "broken off")["state"] == state
    job = rig.ask("GET", "/runs/1")[1]
    assert job["why"] == "a recording is still there"
    assert len(rig.jobs.all()) == 1


@pytest.mark.integration
def test_a_restore_somebody_ordered_does_not_replace_that_of_the_service(rig: _Rig) -> None:
    rig.how(dies=True, restore=1)
    rig.held.touch()
    number = rig.order()
    rig.until(number, "running")
    assert rig.ask("POST", "/restore")[0] == 202
    rig.held.unlink()
    rig.until(number, "broken off")
    assert [job["by"] for job in rig.jobs.all() if job["kind"] == "restore"] == ["laptop", "the service"]


@pytest.mark.integration
def test_a_full_disk_does_not_lose_the_restore(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.how(dies=True)
    number = rig.order()
    rig.jobs.tick()
    rig.jobs._child.wait(20)
    with monkeypatch.context() as patch:
        patch.setattr(rig.tool.jobs, "write_json", lambda *_: _raise(OSError("disk full")))
        with pytest.raises(OSError):
            rig.jobs.tick()
    rig.until(number, "broken off")
    assert [job["kind"] for job in rig.jobs.all()] == ["run", "restore"]


@pytest.mark.integration
def test_a_restore_the_service_lost_sight_of_is_done_again(rig: _Rig) -> None:
    rig.held.touch()
    number = rig.ask("POST", "/restore")[1]["id"]
    rig.jobs.tick()
    rig.stop()
    rig.start()
    rig.held.unlink()
    rig.until(number, "finished")
    assert [call[0] for call in rig.calls()] == ["restore"] * 2


@pytest.mark.integration
def test_the_settings_come_back_however_many_orders_wait(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.how(dies=True)
    died = rig.order()
    rig.until(died, "running", "broken off")
    monkeypatch.setattr(rig.tool.jobs, "MAX_WAITING", 0)
    rig.until(died, "broken off")
    assert [job["kind"] for job in rig.jobs.all()] == ["run", "restore"]


@pytest.mark.unit
def test_the_orders_go_on_after_a_fault(tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    said: list[str] = []
    jobs = tool.jobs.Jobs(tmp_path, tmp_path, tmp_path, log=said.append)
    stop = threading.Event()
    faults = iter([OSError("disk full"), KeyError("x")])

    def tick() -> None:
        if (fault := next(faults, None)) is not None:
            raise fault
        stop.set()

    monkeypatch.setattr(tool.jobs, "TICK_S", 0.0)
    monkeypatch.setattr(jobs, "tick", tick)
    jobs.work(stop)
    assert len(said) == 2


def _local_time(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(at))


@pytest.mark.integration
@pytest.mark.parametrize(("late", "state"), [(60.0, "finished"), (2 * 3600.0, "lapsed")])
def test_a_run_at_a_time_while_the_test_pi_was_off(rig: _Rig, late: float, state: str) -> None:
    number = rig.order(at=_local_time(time.time() + 3600))
    rig.jobs.tick()
    assert rig.ask("GET", f"/runs/{number}")[1]["state"] == "waiting"
    rig.stop()
    rig.later = 3600 + late
    rig.start()
    rig.until(number, state)


@pytest.mark.integration
def test_a_run_whose_time_came_waits_for_a_long_one(rig: _Rig) -> None:
    rig.held.touch()
    long = rig.order()
    rig.until(long, "running")
    number = rig.order(at=_local_time(time.time() + 60))
    rig.later = 61.0
    rig.jobs.tick()
    rig.later = 3 * 3600.0
    rig.stop()
    rig.start()
    rig.jobs.tick()
    rig.held.unlink()
    rig.until(number, "finished")


@pytest.mark.integration
def test_a_damaged_list_of_orders_does_not_stop_the_service(rig: _Rig) -> None:
    rig.stop()
    (rig.state / "jobs.json").write_text('{"next": 3', encoding="utf-8")
    rig.start()
    assert rig.ask("GET", "/runs")[1] == {"running": [], "waiting": [], "over": []}
    assert (rig.state / "jobs.json.damaged").exists()


@pytest.mark.integration
def test_checks_that_are_gone_refuse_the_run(rig: _Rig) -> None:
    number = rig.order()
    rig.checks.rename(rig.path / "elsewhere")
    assert "cannot be started" in rig.until(number, "refused")["why"]
    assert rig.ask("GET", "/checks")[0] == 409


@pytest.mark.integration
@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("{", "not JSON"),
        ("[]", "not a JSON object"),
        ({"profil": "full"}, "no such field: profil"),
        ({"profile": "none"}, "no such profile: none"),
        ({"profile": ["full"]}, "no such profile"),
        ({"scopes": ["none"]}, "no such area: none"),
        ({"scopes": "psn"}, "scopes is a list"),
        ({"tests": [7]}, "tests is a list"),
        ({"tests": ["--by=me"]}, "no such check"),
        ({"repeat": 0}, "repeat is a number"),
        ({"repeat": 1001}, "repeat is a number"),
        ({"repeat": True}, "repeat is a number"),
        ({"repeat": "2"}, "repeat is a number"),
        ({"at": "soon"}, "at is a time like"),
        ({"at": 7}, "at is a time like"),
        ({"at": "2001-01-01T02:00"}, "in the next 30 days"),
        ({"at": "9999-01-01T02:00"}, "in the next 30 days"),
        ({"branch": 7}, "branch is a name"),
    ],
)
def test_an_order_that_makes_no_sense(rig: _Rig, body: Any, reason: str) -> None:
    status, answer = rig.ask("POST", "/runs", body)
    assert status == 400 and reason in answer["error"]
    assert rig.jobs.all() == []


@pytest.mark.integration
def test_too_many_orders(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rig.tool.jobs, "MAX_WAITING", 1)
    rig.order()
    assert rig.ask("POST", "/runs", {})[0] == 409


@pytest.mark.integration
@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        *(("GET", "/none", 404), ("GET", "/runs/7", 404), ("DELETE", "/runs/7", 404), ("DELETE", "/runs", 405)),
        *(("GET", "/reports/20300101-000000", 404), ("GET", "/reports/20300101-000000/x.log", 404)),
        ("GET", "/reports/..", 404),
    ],
)
def test_what_is_not_there(rig: _Rig, method: str, path: str, status: int) -> None:
    assert rig.ask(method, path)[0] == status


@pytest.mark.integration
def test_a_long_body_is_refused(rig: _Rig) -> None:
    assert rig.ask("POST", "/runs", "x" * 65_537)[0] == 400


@pytest.mark.integration
def test_a_fault_of_the_service_is_an_answer(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rig.jobs, "all", lambda: 1 / 0)
    assert rig.ask("GET", "/runs")[0] == 500
    assert "ZeroDivisionError" in rig.said[-1]


# -- pictures --------------------------------------------------------------------------

_PICTURE = "001-psn.rate-1.png"


def _report_with_a_picture(rig: _Rig, shows: Any, branch: str = "main") -> str:
    rig.github.offline = False
    rig.github.branches["feat/new"] = "b" * 40
    how = {} if shows is None else {"shows": shows}
    rig.ask("GET", f"/checks?branch={branch}")  # fetches them
    (rig.state / "checks" / rig.github.branches[branch] / "how").write_text(json.dumps(how), encoding="utf-8")
    report: str = rig.until(rig.order(branch=branch), "finished")["report"]
    return report


@pytest.mark.integration
@pytest.mark.parametrize(
    ("shows", "branch", "with_key", "with_pin", "allowed"),
    [
        ("released", "main", 200, 200, 200),
        ("released", "feat/new", 409, 200, 200),  # a branch could call anything released
        ("room camera", "main", 409, 200, 200),
        *((shows, "main", 409, 409, 409) for shows in ("internal", None, "public", 1)),
    ],
)
def test_who_sees_a_picture(rig: _Rig, shows: Any, branch: str, with_key: int, with_pin: int, allowed: int) -> None:
    name = _report_with_a_picture(rig, shows, branch)
    path, pin = f"/reports/{name}/{_PICTURE}", {"Authorization": f"PIN {_PIN}"}
    assert [rig.ask("GET", path)[0], rig.ask("GET", path, **pin)[0]] == [with_key, with_pin]
    assert rig.ask("POST", f"/reports/{name}/pictures", {"allow": True})[0] == 409  # not with a key
    assert rig.ask("GET", path)[0] == with_key
    assert rig.ask("POST", f"/reports/{name}/pictures", {"allow": True}, **pin)[0] == 200
    assert rig.ask("GET", path)[0] == allowed
    rig.ask("POST", f"/reports/{name}/pictures", {"allow": False}, **pin)
    assert rig.ask("GET", path)[0] == with_key


@pytest.mark.integration
def test_a_run_from_the_command_line_releases_no_picture(rig: _Rig) -> None:
    name = _report_with_a_picture(rig, "released")
    (rig.runs / name).rename(rig.runs / "20300101-000000")
    assert rig.ask("GET", f"/reports/20300101-000000/{_PICTURE}")[0] == 409


@pytest.mark.integration
def test_an_assistant_looks_at_a_picture(rig: _Rig) -> None:
    name = _report_with_a_picture(rig, "released")
    _, report = _use(rig, "get_report", report=name)
    assert report["others"][0]["attempts"][0]["pictures"] == {_PICTURE: "released"}
    _, answer = _mcp(rig, _request("tools/call", name="get_picture", arguments={"report": name, "file": _PICTURE}))
    (content,) = answer["result"]["content"]
    assert (content["type"], content["mimeType"]) == ("image", "image/png")
    assert base64.b64decode(content["data"]).endswith(b"picture")
    assert rig.said[-1] == f"laptop: saw {name}/{_PICTURE}"


@pytest.mark.integration
def test_only_pictures_are_handed_out_as_such(rig: _Rig) -> None:
    name = _report_with_a_picture(rig, "released")
    (rig.runs / name / _PICTURE).write_bytes(b"something else")
    assert rig.ask("GET", f"/reports/{name}/{_PICTURE}")[0] == 404
    assert not _use(rig, "get_picture", report=name, file="../../state/access.json")[0]


@pytest.mark.integration
@pytest.mark.parametrize("order", [{}, {"allow": 1}, {"allow": None}, {"allow": True, "all": True}])
def test_consent_to_pictures_that_makes_no_sense(rig: _Rig, order: dict[str, Any]) -> None:
    name = _report_with_a_picture(rig, "room camera")
    pin = {"Authorization": f"PIN {_PIN}"}
    assert rig.ask("POST", f"/reports/{name}/pictures", order, **pin)[0] == 400
    assert rig.ask("POST", "/reports/20300101-000000/pictures", {"allow": True}, **pin)[0] == 404


@pytest.mark.unit
def test_consent_to_pictures_on_the_test_pi(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tool.main, "STATE", tmp_path)
    monkeypatch.setattr(tool.main, "RUNS", tmp_path)
    access, name = tool.access.Access(tmp_path / "access.json"), "20300101-000000"
    access.set_pin(_PIN)
    typed = iter(["000000", _PIN, _PIN])
    monkeypatch.setattr(tool.main.getpass, "getpass", lambda _prompt: next(typed))
    assert tool.main.main(["allow-pictures", name]) == 2  # no such report, nothing is asked
    (tmp_path / name).mkdir()
    (tmp_path / name / "report.json").write_text("{}", encoding="utf-8")
    assert tool.main.main(["allow-pictures", name]) == 2 and not access.pictures_allowed(name)
    assert tool.main.main(["allow-pictures", name]) == 0 and access.pictures_allowed(name)
    assert tool.main.main(["allow-pictures", name, "--no-longer"]) == 0 and not access.pictures_allowed(name)


# -- by hand ---------------------------------------------------------------------------


@pytest.mark.integration
def test_a_plug_is_switched(rig: _Rig) -> None:
    assert rig.ask("POST", "/plugs/station", {"on": False}) == (200, {"plug": ["station", "off", "--seconds=10"]})
    assert rig.ask("POST", "/plugs/camera", {"on": True}) == (200, {"plug": ["camera", "on"]})
    assert _use(rig, "switch_plug", plug="camera", on=False, seconds=30)[1] == {
        "plug": ["camera", "off", "--seconds=30"]
    }
    assert sum("laptop: " in line for line in rig.said) == 3


@pytest.mark.integration
def test_a_device_is_used(rig: _Rig) -> None:
    order = {"commands": ["plug xbox", "axis lx -500"], "hold": True}
    assert rig.ask("POST", "/picos/2", order)[1] == {"pico": ["--hold", "--", "2", "plug xbox", "axis lx -500"]}
    assert _use(rig, "use_device", pico=1, commands=["status"])[1] == {"pico": ["--", "1", "status"]}


@pytest.mark.integration
@pytest.mark.parametrize("status", [1, 4])
def test_nothing_is_done_by_hand_while_the_station_is_in_use(rig: _Rig, status: int) -> None:
    rig.how(exit=status)
    for path, order in (("/plugs/station", {"on": False}), ("/picos/1", {"commands": ["status"]})):
        answer, said = rig.ask("POST", path, order)
        assert answer == 409 and "a gate" in said["error"]
    assert len(rig.calls()) == 2


@pytest.mark.integration
def test_a_silent_station_keeps_its_power_until_a_person_agrees(rig: _Rig) -> None:
    rig.how(silent=True)
    order = {"on": False, "although_silent": True}
    assert "allow-cut" in rig.ask("POST", "/plugs/station", {"on": False})[1]["error"]
    status, said = rig.ask("POST", "/plugs/station", order)
    assert status == 409 and "nobody has agreed" in said["error"]
    assert not any("--although-silent" in call for call in rig.calls())
    rig.access.permit_cut()
    assert [rig.ask("POST", "/plugs/station", order)[0] for _ in range(2)] == [200, 409]  # once
    assert rig.ask("POST", "/plugs/station", order, Authorization=f"PIN {_PIN}")[0] == 200


@pytest.mark.integration
def test_consent_is_good_for_one_attempt(rig: _Rig) -> None:
    order = {"on": False, "although_silent": True}
    rig.how(silent=True, dead=True)
    rig.access.permit_cut()
    assert "the plug does not answer" in rig.ask("POST", "/plugs/station", order)[1]["error"]
    rig.how(silent=True)
    status, said = rig.ask("POST", "/plugs/station", order)
    assert status == 409 and "nobody has agreed" in said["error"]


@pytest.mark.unit
def test_an_assistant_is_told_the_names_the_devices_know(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(_TEST_PI / "pico"))
    roles = {role.NAME: role for role in importlib.import_module("roles").ROLES}
    text = tool.mcp.TOOLS["use_device"].description.replace("also ", "")
    assert set(re.search("plug (.*?);", text)[1].split(" | ")) == set(roles)
    axes, buttons = (re.search(f"{kind}: (.*?)\\.", text)[1].split("; ") for kind in ("Axes", "Buttons"))
    for kind, listed in (("AXES", axes), ("BUTTONS", buttons)):
        told: dict[str, set[str]] = {}
        for part in listed:
            if part.startswith("of keyboard"):
                continue
            for names, devices in re.findall(r"([a-z ]+?) of ([a-z0-9 ]+)", part.replace(", ", " ; ")):
                for device in devices.split(" and "):
                    told.setdefault(device.strip(), set()).update(names.split())
        for device, names in told.items():
            assert names <= set(getattr(roles[device], kind)), device
            assert set(getattr(roles[device], kind)) - names <= {"guide"}, device


@pytest.mark.unit
@pytest.mark.parametrize(("later", "valid"), [(0.0, True), (601.0, False), (-3600.0, False)])
def test_a_consent_lasts_ten_minutes(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, later: float, valid: bool
) -> None:
    access = tool.access.Access(tmp_path / "access.json")
    access.permit_cut()
    now = time.time() + later
    monkeypatch.setattr(tool.access, "time", SimpleNamespace(time=lambda: now))
    assert [access.use_permit(), access.use_permit()] == [valid, False]


@pytest.mark.unit
def test_consent_needs_the_pin(tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool.main, "STATE", tmp_path)
    access = tool.access.Access(tmp_path / "access.json")
    access.set_pin(_PIN)
    typed = iter(["000000", _PIN])
    monkeypatch.setattr(tool.main.getpass, "getpass", lambda _prompt: next(typed))
    assert tool.main.main(["allow-cut"]) == 2 and not access.use_permit()
    assert tool.main.main(["allow-cut"]) == 0 and access.use_permit()


@pytest.mark.integration
@pytest.mark.parametrize(
    ("path", "order", "status"),
    [
        *(("/plugs/none", {"on": True}, 404), ("/plugs/camera", {}, 400), ("/plugs/camera", {"on": 0}, 400)),
        *(("/plugs/camera", {"on": False, "seconds": value}, 400) for value in (4, 601, True, "10", None)),
        ("/plugs/camera", {"on": False, "although_silent": "yes"}, 400),
        ("/plugs/camera", {"on": False, "force": True}, 400),
        *(("/picos/3", {"commands": ["status"]}, 404), ("/picos/1", {}, 400), ("/picos/1", {"commands": []}, 400)),
        *(("/picos/1", {"commands": "status"}, 400), ("/picos/1", {"commands": [1]}, 400)),
        ("/picos/1", {"commands": ["status"], "hold": 1}, 400),
        ("/picos/1", {"commands": ["status"], "keep": True}, 400),
    ],
)
def test_an_order_by_hand_that_makes_no_sense(rig: _Rig, path: str, order: Any, status: int) -> None:
    assert rig.ask("POST", path, order)[0] == status
    assert not (rig.checks / "calls").exists()


# -- which checks --------------------------------------------------------------------------


@pytest.mark.integration
def test_a_run_uses_the_checks_of_main_or_of_a_branch(rig: _Rig) -> None:
    rig.github.offline = False
    rig.github.branches["feat/new"] = "b" * 40
    for branch, commit in (("main", "a" * 40), ("feat/new", "b" * 40)):
        fetched = rig.state / "checks" / commit
        rig.later += 2.0
        listed = rig.ask("GET", f"/checks?branch={branch}")[1]
        assert listed["source"] == f"{branch} at {commit[:10]}"
        assert {path.name for path in fetched.iterdir()} - {"calls"} == {
            "pico_command.py",
            "station_busy.py",
            "station_check",
        }
        job = rig.until(rig.order(**({} if branch == "main" else {"branch": branch})), "finished")
        assert job["source"] == listed["source"] == rig.ask("GET", f"/reports/{job['report']}")[1]["source"]
        assert (fetched / "calls").exists()
    assert not (rig.checks / "calls").exists()
    assert sum("codeload" in url for url in rig.github.asked) == 2  # each commit once


@pytest.fixture
def versions(tool: SimpleNamespace, tmp_path: Path) -> SimpleNamespace:
    installed = tmp_path / "installed"
    (installed / "station_check").mkdir(parents=True)
    (installed / "station_check" / "__main__.py").write_text(_CHECKS, encoding="utf-8")
    github, clock = _GitHub(installed), SimpleNamespace(now=1e9)
    kept = tool.versions.Versions(tmp_path / "state", installed, fetch=github, clock=lambda: clock.now)
    return SimpleNamespace(
        get=kept.get, github=github, clock=clock, installed=installed, checks=tmp_path / "state/checks"
    )


@pytest.mark.integration
def test_without_an_uplink_the_last_checks_are_used(tool: SimpleNamespace, versions: SimpleNamespace) -> None:
    versions.github.offline = True
    installed = versions.get()
    assert installed.path == versions.installed and "installed with the service" in installed.source
    with pytest.raises(tool.jobs.Refused, match="cannot be had"):
        versions.get("feat/new")
    versions.github.offline = False
    versions.clock.now += 61
    fetched = versions.get()
    versions.github.offline = True
    last = versions.get()
    assert last.path == fetched.path
    assert last.source.startswith("main at aaaaaaaaaa, fetched 2001-09-09") and "GitHub was not reached" in last.source


@pytest.mark.integration
@pytest.mark.parametrize("branch", ["none", "", "../x", "-x", "a b", "a?b", "someone:main", "a" * 201])
def test_a_branch_that_is_not_there(tool: SimpleNamespace, versions: SimpleNamespace, branch: str) -> None:
    with pytest.raises(tool.jobs.Refused, match="no such branch"):
        versions.get(branch)


@pytest.mark.integration
def test_a_branch_without_station_checks(tool: SimpleNamespace, versions: SimpleNamespace) -> None:
    versions.github.empty = True
    with pytest.raises(tool.jobs.Refused, match="no station checks"):
        versions.get()
    assert list(versions.checks.iterdir()) == []


@pytest.mark.integration
def test_an_archive_cannot_leave_its_directory(versions: SimpleNamespace) -> None:
    versions.github.extra = {"repo-1/scripts/hw_validation/test_pi/../../../../../escaped": b"x"}
    path = versions.get().path
    assert not list(versions.checks.parent.rglob("escaped")) and not (path / "link.py").exists()


@pytest.mark.integration
def test_github_is_left_alone_for_a_minute_after_it_failed(versions: SimpleNamespace) -> None:
    versions.github.offline = True
    for _ in range(3):
        versions.get()
    assert len(versions.github.asked) == 1
    versions.github.offline = False
    versions.clock.now += 61
    assert versions.get().path != versions.installed


class _Slow(io.BytesIO):
    """Trickles in, or breaks off."""

    def __init__(self, data: bytes, clock: SimpleNamespace, fault: Exception | None) -> None:
        super().__init__(data)
        self.clock, self.fault = clock, fault

    def read1(self, _size: int | None = -1, /) -> bytes:
        if self.fault is not None:
            raise self.fault
        self.clock.now += 10
        return super().read1(1)


@pytest.mark.integration
@pytest.mark.parametrize("fault", [None, http.client.IncompleteRead(b"")])
def test_an_answer_that_never_ends_or_breaks_off(
    tool: SimpleNamespace, versions: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: Exception | None
) -> None:
    now = SimpleNamespace(now=0.0)
    slow = tool.versions.Versions(
        versions.checks.parent,
        versions.installed,
        fetch=lambda url: _Slow(versions.github(url).getvalue(), now, fault),
    )
    monkeypatch.setattr(
        tool.versions,
        "time",
        SimpleNamespace(monotonic=lambda: now.now, strftime=time.strftime, localtime=time.localtime),
    )
    assert slow.get().path == versions.installed


@pytest.mark.integration
def test_checks_stay_until_the_order_for_them_is_made(tool: SimpleNamespace, versions: SimpleNamespace) -> None:
    first = versions.get().path
    versions.github.branches["main"] = "b" * 40  # pushed between that and the order
    versions.get()
    assert first.is_dir()


@pytest.mark.integration
def test_checks_that_say_nothing(rig: _Rig) -> None:
    (rig.checks / "station_check" / "__main__.py").write_text("", encoding="utf-8")
    assert rig.ask("GET", "/checks") == (409, {"error": "the checks did not answer"})


@pytest.mark.integration
def test_an_order_from_before_the_checks_could_be_chosen(rig: _Rig) -> None:
    number = rig.order()
    rig.stop()
    file = rig.state / "jobs.json"
    kept = json.loads(file.read_text(encoding="utf-8"))
    del kept["jobs"][0]["checks"]
    file.write_text(json.dumps(kept), encoding="utf-8")
    rig.start()
    assert rig.ask("GET", "/checks")[0] == 200
    rig.until(number, "finished")


@pytest.mark.integration
def test_an_archive_that_is_too_large(
    tool: SimpleNamespace, versions: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tool.versions, "MAX_SIZE", 10)
    assert versions.get().path == versions.installed


@pytest.mark.integration
def test_only_the_newest_checks_and_those_in_use_are_kept(
    tool: SimpleNamespace, versions: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tool.versions, "KEPT", 1)
    paths = []
    for commit in "bcd":
        versions.clock.now += 601
        versions.github.branches["main"] = commit * 40
        paths.append(versions.get(in_use=[str(path) for path in paths[:1]]).path)
    assert [path.is_dir() for path in paths] == [True, False, True]


# -- what is handed out --------------------------------------------------------------


@pytest.mark.integration
def test_a_report_carries_neither_addresses_nor_pictures(rig: _Rig) -> None:
    job = rig.until(rig.order(), "finished")
    path = f"/reports/{job['report']}"
    (attempt,) = rig.ask("GET", path)[1]["results"][0]["attempts"]
    assert attempt["reason"] == "no answer from [address]"
    assert attempt["files"] == ["001-psn.rate-1.log"]
    log = rig.ask("GET", f"{path}/001-psn.rate-1.log")[1]["log"]
    assert log == "2030-01-01T10:00:00+00:00 station openfollow[7]: opening rtsp://[address]\n"
    for file in ("001-psn.rate-2.png", "report.json", ".."):
        assert rig.ask("GET", f"{path}/{file}")[0] == 404


@pytest.mark.integration
def test_a_long_log_begins_with_a_whole_line(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    job = rig.until(rig.order(), "finished")
    (rig.runs / job["report"] / "001-psn.rate-1.log").write_text("rtsp://user:secret@cam/live\nnext\n", "utf-8")
    monkeypatch.setattr(rig.tool.reports, "MAX_LOG", 20)
    assert rig.ask("GET", f"/reports/{job['report']}/001-psn.rate-1.log")[1]["log"] == "next\n"


@pytest.mark.integration
def test_two_reports_compared(rig: _Rig) -> None:
    earlier = rig.until(rig.order(), "finished")["report"]
    rig.how(outcome="passed", rate=50)
    rig.later = 2.0
    now = rig.until(rig.order(), "finished")["report"]
    compared = rig.ask("GET", f"/reports/{now}?than={earlier}")[1]["compared"]
    assert compared["different_outcome"] == {"psn.rate": [["failed"], ["passed"]]}
    assert compared["different_values"] == {"psn.rate": {"rate_hz": [60, 50]}}
    assert compared["only_now"] == compared["only_earlier"] == []
    assert rig.ask("GET", f"/reports/{now}?than=20300101-000000")[0] == 404


@pytest.mark.integration
def test_the_rig(rig: _Rig) -> None:
    assert rig.ask("GET", "/rig") == (200, {"picos": [1], "station": {"answers": True}})


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "cleaned"),
    [
        ("from 192.0.2.7:554.", "from [address]:554."),
        ("at 2001:db8::7, gone", "at [address], gone"),
        ("mac 02:00:5e:00:53:01", "mac [address]"),
        ("srt://203.0.113.5:9000?passphrase=secret now", "srt://[address] now"),
        ("some-station.local answers", "[name] answers"),
        ("peer:2001:db8::7", "peer:[address]"),
        ("IP 192.0.2.7.554 >", "IP [address].554 >"),
        (r"'one\n192.0.2.7'", r"'one\n[address]'"),
        ("rtsp://user:pa'ss@cam/live", "rtsp://[address]"),
        ("password=hunter2 passphrase: 'x'", "password=[secret] passphrase: [secret]"),
        ('"token": "abc d", "a": 1', '"token": [secret], "a": 1'),
        ("rtsp_password=hunter2, web_pin = '1234'", "rtsp_password=[secret], web_pin = [secret]"),
        ("needs its pin: two distances", "needs its pin: two distances"),
        ("token: end of stream", "token: end of stream"),
        ("Discovered peer: Stage Left at 192.0.2.7", "Discovered peer: [name] at [address]"),
        ("ssh: connect to host of-1 port 22", "ssh: connect to host [name] port 22"),
        ("20:15:01 passed psn.rate at 0.6.1~dev1", "20:15:01 passed psn.rate at 0.6.1~dev1"),
        ("2030-01-31T02:00:00+01:00", "2030-01-31T02:00:00+01:00"),
        ("std::vector in x::y", "std::vector in x::y"),
    ],
)
def test_cleaned_text(tool: SimpleNamespace, text: str, cleaned: str) -> None:
    assert tool.redact.clean({"a": [text, 7, None]}) == {"a": [cleaned, 7, None]}


# -- MCP ------------------------------------------------------------------------------


_META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}


def _mcp(rig: _Rig, body: Any, **headers: str) -> tuple[int, Any]:
    link = http.client.HTTPConnection("127.0.0.1", rig.server.server_port, timeout=10)
    sent = {"Authorization": f"Bearer {rig.key}"} | {name.replace("_", "-"): value for name, value in headers.items()}
    link.request("POST", "/mcp", body if isinstance(body, str) else json.dumps(body), sent)
    answer = link.getresponse()
    text = answer.read()
    link.close()
    return answer.status, json.loads(text) if text else None


def _request(method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 7, "method": method, "params": params}


def _use(rig: _Rig, tool: str, **arguments: Any) -> tuple[bool, Any]:
    """Whether the tool worked, and what it said."""
    status, answer = _mcp(rig, _request("tools/call", name=tool, arguments=arguments))
    assert (status, answer["id"]) == (200, 7), answer
    (content,) = answer["result"]["content"]
    failed = answer["result"]["isError"]
    return not failed, content["text"] if failed else json.loads(content["text"])


@pytest.mark.integration
def test_a_run_by_an_assistant(rig: _Rig) -> None:
    worked, job = _use(rig, "start_run", scopes=["psn"])
    assert worked and job["state"] == "waiting" and job["by"] == "laptop"
    rig.until(job["id"], "finished")
    _, job = _use(rig, "get_run", id=job["id"])
    _, report = _use(rig, "get_report", report=job["report"])
    assert report["passed"] == [] and report["others"][0]["attempts"][0]["reason"] == "no answer from [address]"
    file = report["others"][0]["attempts"][0]["files"][0]
    assert "rtsp://[address]" in _use(rig, "get_log", report=job["report"], file=file)[1]["log"]
    assert _use(rig, "get_log", report=job["report"], file=file, contains="secret")[1]["log"] == ""  # nor guessed
    assert "rtsp" in _use(rig, "get_log", report=job["report"], file=file, contains="[ADDRESS]")[1]["log"]
    _, result = _use(rig, "get_result", report=job["report"], check="psn.rate")
    assert result["results"][0]["attempts"][0]["values"] == {"rate_hz": 60}
    assert _use(rig, "list_reports")[1]["newest"][0]["name"] == job["report"]
    assert "laptop: start_run, order 1" in rig.said


@pytest.mark.integration
def test_what_passed_is_only_named(rig: _Rig) -> None:
    rig.how(outcome="passed")
    report = rig.until(rig.order(), "finished")["report"]
    _, shown = _use(rig, "get_report", report=report, earlier=report)
    assert (shown["passed"], shown["others"]) == (["psn.rate"], [])
    assert shown["compared"]["different_outcome"] == {}


@pytest.mark.integration
def test_the_other_tools(rig: _Rig) -> None:
    rig.held.touch()
    assert _use(rig, "list_checks")[1]["checks"][0]["name"] == "base.health"
    assert _use(rig, "get_rig")[1]["picos"] == [1]
    first, second = (_use(rig, "start_run")[1]["id"] for _ in range(2))
    assert _use(rig, "stop_run", id=second)[1]["state"] == "cancelled"
    assert [job["id"] for job in _use(rig, "list_runs")[1]["waiting"]] == [first]
    assert _use(rig, "restore_settings")[1]["kind"] == "restore"


@pytest.mark.integration
@pytest.mark.parametrize(
    ("called", "arguments", "reason"),
    [
        ("start_run", {"profile": "none"}, "no such profile"),
        ("start_run", {"by": "me"}, "no such argument: by"),
        ("start_run", {"repeat": True}, "repeat does not fit"),
        ("start_run", {"tests": "psn.rate"}, "tests does not fit"),
        ("get_run", {}, "needs id"),
        ("get_run", {"id": 0}, "id does not fit"),
        ("get_run", {"id": 9}, "no such order"),
        ("switch_plug", {"plug": "oven", "on": True}, "plug does not fit"),
        ("switch_plug", {"plug": "camera", "on": 1}, "on does not fit"),
        ("get_run", [], "not an object"),
        ("get_log", {"report": "20300101-000000", "file": "x.log", "last_lines": 9999}, "last_lines does not fit"),
        ("get_report", {"report": "../state"}, "no such report"),
    ],
)
def test_a_tool_says_what_was_wrong(rig: _Rig, called: str, arguments: Any, reason: str) -> None:
    status, answer = _mcp(rig, _request("tools/call", name=called, arguments=arguments))
    assert status == 200 and answer["result"]["isError"]
    assert reason in answer["result"]["content"][0]["text"]


@pytest.mark.integration
def test_a_result_of_a_check_that_did_not_run(rig: _Rig) -> None:
    report = rig.until(rig.order(), "finished")["report"]
    assert _use(rig, "get_result", report=report, check="osc.rate") == (False, "osc.rate was not in this run")


@pytest.mark.unit
def test_the_tools_describe_themselves(tool: SimpleNamespace) -> None:
    for name, entry in tool.mcp.TOOLS.items():
        shown = entry.shown(name)
        assert shown["inputSchema"]["type"] == "object" and set(entry.required) <= set(entry.properties)
        assert all(form["type"] in tool.mcp.TYPES for form in entry.properties.values())
        assert shown["annotations"]["readOnlyHint"] is name.startswith(("get_", "list_"))


@pytest.mark.integration
@pytest.mark.parametrize(
    ("wanted", "given"),
    [("2025-06-18", "2025-06-18"), ("2025-03-26", "2025-03-26"), ("1900-01-01", "2025-11-25"), (None, "2025-11-25")],
)
def test_a_client_that_begins_with_initialize(rig: _Rig, wanted: Any, given: str) -> None:
    status, answer = _mcp(rig, _request("initialize", protocolVersion=wanted, capabilities={}))
    assert (status, answer["result"]["protocolVersion"]) == (200, given)
    assert "tools" in answer["result"]["capabilities"] and "resultType" not in answer["result"]
    assert _mcp(rig, {"jsonrpc": "2.0", "method": "notifications/initialized"}) == (202, None)
    status, answer = _mcp(rig, _request("tools/list"), MCP_Protocol_Version=given)
    assert status == 200 and len(answer["result"]["tools"]) == len(rig.tool.mcp.TOOLS)
    assert _mcp(rig, _request("ping"), MCP_Protocol_Version=given)[1]["result"] == {}


@pytest.mark.integration
def test_a_client_that_sends_its_version_with_each_request(rig: _Rig) -> None:
    def ask(method: str, called: str = "", **params: Any) -> Any:
        headers = {"MCP_Protocol_Version": "2026-07-28", "Mcp_Method": method} | (
            {"Mcp_Name": called} if called else {}
        )
        status, answer = _mcp(rig, _request(method, _meta=_META, **params), **headers)
        assert status == 200 and answer["result"]["resultType"] == "complete"
        assert answer["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["name"]
        return answer["result"]

    found = ask("server/discover")
    assert found["supportedVersions"][0] == "2026-07-28" and found["cacheScope"] == "private" and found["ttlMs"]
    assert ask("tools/list")["ttlMs"]
    assert not ask("tools/call", "get_rig", name="get_rig")["isError"]
    assert not ask("tools/call", "=?base64?Z2V0X3JpZw==?=", name="get_rig")["isError"]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("body", "headers", "status", "code"),
    [
        ("{", {}, 400, -32700),
        ([], {}, 400, -32600),
        ({"jsonrpc": "2.0", "id": 1}, {}, 400, -32600),
        (_request("tools/list") | {"id": None}, {}, 400, -32600),
        (_request("tools/list") | {"params": []}, {}, 400, -32600),
        (_request("resources/list"), {}, 404, -32601),
        (_request("tools/call", name="none"), {}, 400, -32602),
        (_request("tools/call", name=["get_rig"]), {}, 400, -32602),
        (_request("tools/list"), {"MCP_Protocol_Version": "1900-01-01"}, 400, -32022),
        (_request("tools/list"), {"MCP_Protocol_Version": "2026-07-28"}, 400, -32602),
        (_request("tools/list", _meta=_META), {}, 400, -32020),
        (_request("tools/list", _meta=_META), {"MCP_Protocol_Version": "2025-11-25"}, 400, -32020),
        (
            _request("tools/list", _meta=_META),
            {"MCP_Protocol_Version": "2026-07-28", "Mcp_Method": "tools/call"},
            400,
            -32020,
        ),
        (
            _request("tools/call", name="get_rig", _meta=_META),
            {"MCP_Protocol_Version": "2026-07-28", "Mcp_Method": "tools/call", "Mcp_Name": "=?base64?x?="},
            400,
            -32020,
        ),
    ],
)
def test_a_message_that_is_refused(rig: _Rig, body: Any, headers: dict[str, str], status: int, code: int) -> None:
    given, answer = _mcp(rig, body, **headers)
    assert (given, answer["error"]["code"]) == (status, code)


@pytest.mark.integration
def test_mcp_needs_a_key_and_a_post(rig: _Rig) -> None:
    assert _mcp(rig, _request("tools/list"), Authorization="Bearer wrong")[0] == 401
    link = http.client.HTTPConnection("127.0.0.1", rig.server.server_port, timeout=10)
    link.request("GET", "/mcp", headers={"Authorization": f"Bearer {rig.key}"})
    assert link.getresponse().status == 405
    link.close()


@pytest.mark.integration
def test_a_fault_of_the_service_reaches_the_assistant(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rig.jobs, "all", lambda: 1 / 0)
    status, answer = _mcp(rig, _request("tools/call", name="list_runs"))
    assert (status, answer["error"]["code"]) == (500, -32603)


# -- the program ------------------------------------------------------------------------


@pytest.mark.integration
def test_the_real_checks_are_listed(tmp_path: Path, tool: SimpleNamespace) -> None:
    jobs = tool.jobs.Jobs(tmp_path, _TEST_PI, tmp_path, log=lambda _text: None)
    offline = _GitHub(tmp_path)
    offline.offline = True
    versions = tool.versions.Versions(tmp_path, _TEST_PI, fetch=offline)
    listed = tool.service.Service(jobs, tool.reports.Reports(tmp_path), versions, None).checks()
    assert {"name", "area", "title", "seconds", "picos", "needs"} <= set(listed["checks"][0])
    assert set(listed["profiles"]) == {"short", "full", "long"}
    assert listed["profiles"]["short"]["checks"]["base.health"] == 1


@pytest.mark.integration
def test_the_service_ends_on_request(tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    handlers: dict[int, Callable[..., None]] = {}
    said: list[str] = []

    def log(text: str) -> None:
        said.append(text)
        if len(said) == 1:
            handlers[15]()

    monkeypatch.setattr(tool.main.signal, "signal", handlers.__setitem__)
    monkeypatch.setattr(tool.main, "STATE", tmp_path / "state")
    monkeypatch.setattr(tool.main, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(tool.main, "Server", lambda _address, *rest: tool.api.Server(("127.0.0.1", 0), *rest))
    monkeypatch.setattr(tool.main, "log", log)
    assert tool.main.main(["serve"]) == 0
    assert said[0].startswith("Waiting for orders") and said[-1].startswith("The service ends")
