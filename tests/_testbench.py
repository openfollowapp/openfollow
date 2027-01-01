# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""A service of the test Pi (scripts/hw_validation/test_pi/station_service) for tests, asked over HTTP.

A small program stands in for the checks, so a run is a real process that writes a real report.
"""

from __future__ import annotations

import contextlib
import fcntl
import html.parser
import http.client
import importlib
import io
import json
import os
import re
import tarfile
import threading
import time
import urllib.error
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

TEST_PI = Path(__file__).resolve().parents[1] / "scripts" / "hw_validation" / "test_pi"
PIN = "472913"

# Behaves as the file ``how`` beside it says.
CHECKS = """
import fcntl, json, os, pathlib, signal, sys, time
how = json.loads(pathlib.Path("how").read_text()) if pathlib.Path("how").exists() else {}
command, *arguments = sys.argv[1:]
with open("calls", "a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
if command == "list":
    checks = [{"name": "base.health", "area": "base"}, {"name": "psn.rate", "area": "psn"}]
    print(json.dumps(how.get("list", {"checks": checks, "profiles": {"short": {}, "full": {}}})))
elif command == "testbench":
    print("12:00:00 Pico 2 is not used: no answer")
    print(json.dumps(how.get("testbench", {"picos": [1], "station": {"answers": True}})))
elif command == "move" and not how.get("exit"):
    runs = pathlib.Path("../runs")
    lock = open(runs / "running.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    state = {"pico": int(arguments[0]), "device": arguments[1], "name": arguments[2], "title": "Circle", "seconds": 8}
    def tell(begun):
        whole = runs / "moving.new"
        whole.write_text(json.dumps(state | {"pid": os.getpid(), "begun": begun}))
        whole.replace(runs / "moving.json")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        tell(None)
        while pathlib.Path("plugging").exists():
            time.sleep(0.01)
        tell(time.time())
        print(json.dumps(state), flush=True)
        while pathlib.Path("hold").exists():
            time.sleep(0.01)
    finally:
        (runs / "moving.json").unlink()
    if how.get("breaks"):
        print("Pico 1: no answer", file=sys.stderr)
        sys.exit(1)
elif command == "video" and arguments[0] == "missing":
    print(json.dumps({"missing": how.get("missing", [])}))
elif command == "video":
    if how.get("exit"):
        print(how["says"], file=sys.stderr)
        sys.exit(how["exit"])
    runs, asked = pathlib.Path("../runs"), dict(argument[2:].split("=", 1) for argument in arguments[1:])
    alone = open(runs / "video.lock", "a")
    fcntl.flock(alone, fcntl.LOCK_EX)
    state = asked | {"fps": int(asked["fps"]), "title": "Clock over " + asked["protocol"].upper(), "pid": os.getpid(),
                     "phase": "preparing", "done": 0.5, "until": None, "cut_until": None, "says": None, "loaded": False}
    def tell(**words):
        state.update(words)
        whole = runs / "video.new"
        whole.write_text(json.dumps(state))
        whole.replace(runs / "video.json")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGUSR1, lambda *_: tell(cut_until=time.time() + 5))
    tell()
    print(json.dumps({"title": state["title"], "prepared": False}), flush=True)
    try:
        while pathlib.Path("encoding").exists():
            time.sleep(0.01)
        if how.get("breaks"):
            print("the station is in use: a gate", file=sys.stderr)
            sys.exit(1)
        lock = open(runs / "running.lock", "a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        tell(loaded=True, phase="shown", until=time.time() + 1800, says=how.get("station"))
        while pathlib.Path("hold").exists():
            time.sleep(0.01)
        tell(loaded=False)
    finally:
        if not state["loaded"] or not how.get("dies"):
            (runs / "video.json").unlink()
elif command in ("plug", "pico", "restart", "move"):
    if how.get("dead") and "--although-silent" in arguments:
        print("the plug does not answer", file=sys.stderr)
        sys.exit(1)
    if how.get("silent") and "--although-silent" not in arguments:
        print("the station does not say what it is doing", file=sys.stderr)
        sys.exit(3)
    if how.get("exit"):
        print(how.get("says", "the station is in use: a gate"), file=sys.stderr)
        sys.exit(how["exit"])
    print(json.dumps(how.get("answer", {command: arguments})))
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
    if "limits" in how:
        attempt["limits"] = how["limits"]
    (directory / "001-psn.rate-1.log").write_text(
        "2030-01-01T10:00:00+00:00 some-host openfollow[7]: opening rtsp://user:secret@192.0.2.7/live\\n")
    (directory / "001-psn.rate-1.png").write_bytes(b"\\x89PNG\\r\\n\\x1a\\npicture")
    def report(ended):
        whole = directory / "new"
        whole.write_text(json.dumps({
            "started": 1.0, "ended": ended, "directory": str(directory), "about": {"openfollow": "9.8.7"},
            "by": values["by"], "source": values["source"], "wanted": how.get("wanted", {"profile": "short"}),
            "planned": how.get("planned", 1 if ended else 2), "now": "" if ended else "base.health",
            "plan": how.get("plan", []), "waits_for": how.get("waits_for", ""),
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


class GitHub:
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


class Rig:
    """A service, with a clock that is moved by hand."""

    def __init__(self, tmp_path: Path, tool: SimpleNamespace) -> None:
        self.tool, self.path = tool, tmp_path
        self.checks, self.runs, self.state = tmp_path / "checks", tmp_path / "runs", tmp_path / "state"
        (self.checks / "station_check").mkdir(parents=True)
        (self.checks / "station_check" / "__main__.py").write_text(CHECKS, encoding="utf-8")
        self.runs.mkdir()
        self.how()
        self.later = 0.0
        self.said: list[str] = []
        self.access = tool.access.Access(self.state / "access.json", clock=lambda: self.later)
        self.access.set_pin(PIN)
        self.key = self.access.add_key("laptop")
        self.server: Any = None
        self.github = GitHub(self.checks)
        self.github.offline = True  # the runs then use the checks that are installed
        self.start()

    def how(self, **values: Any) -> None:
        (self.checks / "how").write_text(json.dumps(values), encoding="utf-8")

    @property
    def plugging(self) -> Path:
        """While this file exists a movement run has not begun yet."""
        return self.checks / "plugging"

    @property
    def encoding(self) -> Path:
        """While this file exists a test video is prepared."""
        return self.checks / "encoding"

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
        self.service = self.tool.service.Service(self.jobs, self.tool.reports.Reports(self.runs), versions, self.access)
        self.server = self.tool.api.Server(("127.0.0.1", 0), self.service, self.access, self.said.append)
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

    @contextlib.contextmanager
    def from_the_command_line(self, **report: Any) -> Iterator[str]:
        """A run nobody ordered from the service."""
        name = "20300101-100000"
        (self.runs / name).mkdir()
        content = {"about": {}, "by": "", "ended": 0.0, "now": "psn.rate", "planned": 3, "results": [], "source": ""}
        content |= {"directory": str(self.runs / name), "trouble": [], "settings": "not restored"}
        (self.runs / name / "report.json").write_text(json.dumps(content | report), encoding="utf-8")
        (self.runs / "running.pid").write_text(str(os.getpid()), encoding="utf-8")
        began = self.tool.reports.time_of(name).timestamp()
        os.utime(self.runs / "running.pid", (began, began))
        with (self.runs / "running.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield name
        (self.runs / "running.pid").unlink()

    def until(self, number: int, *states: str) -> dict[str, Any]:
        deadline = time.monotonic() + 20
        while True:
            self.jobs.tick()
            job = self.ask("GET", f"/runs/{number}")[1]
            if job["state"] in states and (job["state"] != "running" or "report" in job):
                return job
            assert time.monotonic() < deadline, job
            time.sleep(0.01)


ALL_THERE = {
    "station": {"answers": True, "openfollow": "9.8.7", "in_use_by": "", "has_test_settings": False},
    "picos": [1, 2],
    "capture_card": True,
    "plugs": {"station": {"on": True, "watts": 8.24}, "camera": {"on": True, "watts": 4.1}},
}


class Seen(html.parser.HTMLParser):
    """What a person reads on a page, and what it loads and links to."""

    def __init__(self, page: str) -> None:
        super().__init__()
        self.words: list[str] = []
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self._title = False
        self.feed(page)
        self.text = re.sub(r"\s+", " ", " ".join(self.words))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data: str) -> None:
        self.words.append(data)

    def all(self, tag: str) -> list[dict[str, str | None]]:
        return [attributes for name, attributes in self.tags if name == tag]


class Browser:
    """Keeps the cookie, and says where a form was sent from."""

    def __init__(self, rig: Rig) -> None:
        self.rig, self.host = rig, f"127.0.0.1:{rig.server.server_port}"
        self.cookie = ""
        self.headers: http.client.HTTPMessage

    def ask(self, method: str, path: str, form: dict[str, Any] | None = None, **headers: str) -> tuple[int, str]:
        sent = {"Cookie": self.cookie} if self.cookie else {}
        if method == "POST":
            sent["Origin"] = f"http://{self.host}"
        sent |= {name.replace("_", "-"): value for name, value in headers.items()}
        link = http.client.HTTPConnection(self.host, timeout=10)
        link.request(method, path, urllib.parse.urlencode(form or {}, doseq=True), sent)
        answer = link.getresponse()
        text = answer.read().decode(errors="replace")
        link.close()
        self.headers = answer.headers
        if given := answer.headers.get("Set-Cookie"):
            self.cookie = given.partition(";")[0]
        return answer.status, text

    def sign_in(self, pin: str = PIN) -> int:
        return self.ask("POST", "/sign-in", {"pin": pin})[0]

    def see(self, path: str = "/status") -> Seen:
        """As the page itself asks for a part of it."""
        status, text = self.ask("GET", path, HX_Request="true")
        assert status == 200, self.rig.said
        return Seen(text)

    def until(self, words: str) -> Seen:
        deadline = time.monotonic() + 20
        while words not in (seen := self.see()).text:
            assert time.monotonic() < deadline, seen.text
            time.sleep(0.01)
        return seen


def plan(*names: str, runs: int = 1) -> list[dict[str, Any]]:
    return [
        {"name": name, "area": name.partition(".")[0], "title": f"Title of {name}", "seconds": 60, "runs": runs}
        for name in names
    ]


def load(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The modules of the service."""
    monkeypatch.syspath_prepend(str(TEST_PI))
    names = (
        "access",
        "api",
        "jobs",
        "markup",
        "mcp",
        "redact",
        "reports",
        "screen",
        "service",
        "video_card",
        "versions",
        "web",
        "film",
    )
    modules = {name: importlib.import_module(f"station_service.{name}") for name in names}
    return SimpleNamespace(main=importlib.import_module("station_service.__main__"), **modules)


@contextlib.contextmanager
def running(tmp_path: Path, tool: SimpleNamespace) -> Iterator[Rig]:
    rig = Rig(tmp_path, tool)
    try:
        yield rig
    finally:
        rig.held.unlink(missing_ok=True)
        rig.stop()
        if rig.jobs._child is not None:
            rig.jobs._child.wait(20)
