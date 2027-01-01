# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The web interface of the OpenFollow Testbench (scripts/hw_validation/test_pi/station_service/web.py)."""

from __future__ import annotations

import html.parser
import http.client
import json
import re
import time
import urllib.parse
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests._testbench import PIN, Rig, load, running

_ALL_THERE = {
    "station": {"answers": True, "openfollow": "9.8.7", "in_use_by": "", "has_test_settings": False},
    "picos": [1, 2],
    "capture_card": True,
    "plugs": {"station": {"on": True, "watts": 8.24}, "camera": {"on": True, "watts": 4.1}},
}


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    return load(monkeypatch)


@pytest.fixture
def rig(tmp_path: Path, tool: SimpleNamespace) -> Iterator[Rig]:
    with running(tmp_path, tool) as rig:
        rig.how(testbench=_ALL_THERE)
        yield rig


class _Seen(html.parser.HTMLParser):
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


class _Browser:
    """Keeps the cookie, and says where a form was sent from."""

    def __init__(self, rig: Rig) -> None:
        self.rig, self.host = rig, f"127.0.0.1:{rig.server.server_port}"
        self.cookie = ""
        self.headers: http.client.HTTPMessage

    def ask(self, method: str, path: str, form: dict[str, str] | None = None, **headers: str) -> tuple[int, str]:
        sent = {"Cookie": self.cookie} if self.cookie else {}
        if method == "POST":
            sent["Origin"] = f"http://{self.host}"
        sent |= {name.replace("_", "-"): value for name, value in headers.items()}
        link = http.client.HTTPConnection(self.host, timeout=10)
        link.request(method, path, urllib.parse.urlencode(form or {}), sent)
        answer = link.getresponse()
        text = answer.read().decode()
        link.close()
        self.headers = answer.headers
        if given := answer.headers.get("Set-Cookie"):
            self.cookie = given.partition(";")[0]
        return answer.status, text

    def sign_in(self, pin: str = PIN) -> int:
        return self.ask("POST", "/sign-in", {"pin": pin})[0]

    def see(self, path: str = "/status") -> _Seen:
        status, text = self.ask("GET", path)
        assert status == 200, self.rig.said
        return _Seen(text)

    def until(self, words: str) -> _Seen:
        deadline = time.monotonic() + 20
        while words not in (seen := self.see()).text:
            assert time.monotonic() < deadline, seen.text
            time.sleep(0.01)
        return seen


@pytest.fixture
def browser(rig: Rig) -> _Browser:
    return _Browser(rig)


@pytest.fixture
def person(browser: _Browser) -> _Browser:
    assert browser.sign_in() == 303
    return browser


# -- who sees it -----------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize("path", ["/", "/none", "/static/none", "/reports", "/static/../web.py"])
def test_without_signing_in_there_is_only_the_way_there(browser: _Browser, path: str) -> None:
    assert browser.ask("GET", path) == (303, "")
    assert browser.headers["Location"] == "/sign-in"


@pytest.mark.integration
def test_a_page_that_is_open_goes_when_the_session_is_over(browser: _Browser) -> None:
    assert browser.ask("GET", "/status", HX_Request="true") == (401, "")
    assert browser.headers["HX-Redirect"] == "/sign-in"


@pytest.mark.integration
def test_signing_in_and_out(rig: Rig, browser: _Browser) -> None:
    assert "PIN" in browser.see("/sign-in").text
    assert browser.sign_in() == 303 and browser.headers["Location"] == "/"
    given = browser.headers["Set-Cookie"]
    assert {"HttpOnly", "SameSite=Lax", "Path=/", "Max-Age=2592000"} <= set(given.split("; "))
    signed_in = browser.cookie
    assert browser.ask("GET", "/none")[0] == 404
    assert browser.ask("GET", "/")[0] == 200
    assert browser.ask("POST", "/sign-out")[0] == 303 and browser.headers["Location"] == "/sign-in"
    browser.cookie = signed_in  # kept by somebody
    assert browser.ask("GET", "/")[0] == 303
    kept = (rig.state / "sessions.json").read_text(encoding="utf-8")
    assert signed_in.partition("=")[2] not in kept and PIN not in kept + " ".join(rig.said)
    assert (rig.state / "sessions.json").stat().st_mode & 0o077 == 0


@pytest.mark.integration
def test_the_wrong_pin(rig: Rig, browser: _Browser) -> None:
    for _ in range(5):
        status, text = browser.ask("POST", "/sign-in", {"pin": "000000"})
        assert status == 403 and "not the PIN" in text and "Set-Cookie" not in browser.headers
    status, text = browser.ask("POST", "/sign-in", {"pin": PIN})
    assert status == 429 and "Wait a minute" in text
    assert rig.ask("GET", "/runs", Authorization=f"PIN {PIN}")[0] == 429  # the tries count together
    rig.later += 61
    assert browser.sign_in() == 303


@pytest.mark.integration
@pytest.mark.parametrize("form", [{}, {"pin": ""}, {"PIN": PIN}])
def test_no_pin_given(browser: _Browser, form: dict[str, str]) -> None:
    assert browser.ask("POST", "/sign-in", form)[0] == 403


@pytest.mark.integration
def test_before_there_is_a_pin(rig: Rig, browser: _Browser) -> None:
    (rig.state / "access.json").unlink()
    assert "python3 -m station_service pin" in browser.see("/sign-in").text
    assert browser.sign_in() == 403


@pytest.mark.integration
def test_a_new_pin_signs_everybody_out(rig: Rig, person: _Browser) -> None:
    rig.access.set_pin("another one")
    assert person.ask("GET", "/")[0] == 303
    assert person.sign_in("another one") == 303 and person.ask("GET", "/")[0] == 200


@pytest.mark.integration
def test_a_pin_that_is_replaced_while_it_is_tried_opens_nothing(
    tool: SimpleNamespace, rig: Rig, browser: _Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    tried = rig.access._try

    def replaced(header: str, address: str) -> Any:
        found = tried(header, address)
        tool.access.Access(rig.state / "access.json").set_pin("another one")
        return found

    monkeypatch.setattr(rig.access, "_try", replaced)
    browser.sign_in()
    assert browser.ask("GET", "/")[0] == 303


@pytest.mark.integration
@pytest.mark.parametrize(("later", "status"), [(29 * 86400, 200), (31 * 86400, 303), (-86400, 303)])
def test_a_session_lasts_thirty_days(
    tool: SimpleNamespace, person: _Browser, monkeypatch: pytest.MonkeyPatch, later: int, status: int
) -> None:
    now = time.time() + later
    monkeypatch.setattr(tool.access, "time", SimpleNamespace(time=lambda: now))
    assert person.ask("GET", "/")[0] == status


@pytest.mark.unit
def test_only_the_newest_sessions_are_kept(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tool.access, "MAX_SESSIONS", 2)
    access = tool.access.Access(tmp_path / "access.json")
    access.set_pin(PIN)
    tokens = [access.sign_in(PIN, "192.0.2.7") for _ in range(3)]
    assert [access.session(token) is not None for token in tokens] == [False, True, True]


@pytest.mark.integration
@pytest.mark.parametrize("damaged", ["", "{", "{}"])
def test_damaged_sessions_only_sign_people_out(rig: Rig, person: _Browser, damaged: str) -> None:
    (rig.state / "sessions.json").write_text(damaged, encoding="utf-8")
    assert person.ask("GET", "/")[0] == 303
    assert person.sign_in() == 303 and person.ask("GET", "/")[0] == 200


@pytest.mark.integration
@pytest.mark.parametrize("cookie", ["", "testbench=", "testbench=x; a=b", "other=x", '"', "testbench=\u00e9"])
def test_a_cookie_that_is_none_of_ours(browser: _Browser, cookie: str) -> None:
    browser.cookie = cookie.encode().decode("latin-1")
    assert browser.ask("GET", "/")[0] == 303


@pytest.mark.integration
@pytest.mark.parametrize("origin", ["http://elsewhere.example", "null", "", "http://127.0.0.1"])
@pytest.mark.parametrize("path", ["/sign-in", "/sign-out"])
def test_a_page_of_another_site_can_send_nothing(person: _Browser, path: str, origin: str) -> None:
    assert person.ask("POST", path, {"pin": PIN}, Origin=origin)[0] == 403
    assert person.ask("GET", "/")[0] == 200


@pytest.mark.integration
def test_the_web_interface_and_the_api_do_not_take_what_is_for_the_other(rig: Rig, person: _Browser) -> None:
    assert person.ask("GET", "/api/v1/runs")[0] == 401
    assert person.ask("POST", "/mcp")[0] == 401
    person.cookie = ""
    for secret in (f"Bearer {rig.key}", f"PIN {PIN}"):
        assert person.ask("GET", "/", Authorization=secret)[0] == 303


@pytest.mark.integration
def test_a_request_from_outside(tool: SimpleNamespace, browser: _Browser, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool.api, "is_local", lambda _address: False)
    for path in ("/", "/sign-in", "/about", "/static/testbench.css"):
        assert browser.ask("GET", path)[0] == 403


@pytest.mark.integration
def test_a_form_that_is_none(rig: Rig, browser: _Browser) -> None:
    assert browser.ask("POST", "/sign-in", {"pin": "x" * 70000})[0] == 400


@pytest.mark.integration
def test_a_failure_is_said_and_logged(rig: Rig, person: _Browser, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> None:
        raise RuntimeError("no space")

    monkeypatch.setattr(rig.jobs, "all", fail)
    status, text = person.ask("GET", "/")
    assert status == 500 and "no space" not in text
    assert any("no space" in line for line in rig.said)


# -- what every page has ----------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize("path", ["/", "/sign-in", "/about"])
def test_a_page_needs_nothing_from_outside(person: _Browser, path: str) -> None:
    seen = person.see(path)
    policy = person.headers["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "unsafe" not in policy and "http" not in policy
    assert person.headers["Cache-Control"] == "no-store"
    loaded = [tag["src"] for tag in seen.all("script")]
    loaded += [tag["href"] for tag in seen.all("link") if tag["rel"] == "stylesheet"]
    assert len(loaded) == 4
    for address in loaded:
        assert address is not None and address.startswith("/static/")
        status, text = person.ask("GET", address)
        assert status == 200 and text and "immutable" in person.headers["Cache-Control"]
        assert not re.search(r"@import|url\((?![\"']?data:)", text)
    for _, attributes in seen.tags:  # the policy would stop them
        assert not any(name == "style" or name.startswith("on") for name in attributes)


@pytest.mark.integration
@pytest.mark.parametrize("path", ["/", "/sign-in", "/about", "/none"])
def test_every_page_says_what_the_license_is(person: _Browser, path: str) -> None:
    seen = _Seen(person.ask("GET", path)[1])
    assert "AGPL-3.0-or-later, without any warranty" in seen.text
    links = [tag["href"] for tag in seen.all("a")]
    assert "/about" in links and "https://github.com/openfollowapp/openfollow" in links


@pytest.mark.integration
def test_about_is_open_to_all(browser: _Browser) -> None:
    seen = browser.see("/about")
    assert "Paul Hermann and Michel Honold" in seen.text and "Sign out" not in seen.text
    texts = [str(tag["href"]) for tag in seen.all("a") if str(tag["href"]).startswith("/static/")]
    licenses = [browser.ask("GET", address)[1] for address in texts]
    for words, text in zip(("GNU AFFERO GENERAL PUBLIC LICENSE", "MIT License", "BSD 2-Clause"), licenses, strict=True):
        assert words in text


@pytest.mark.integration
@pytest.mark.parametrize(
    ("installed", "version", "tree"),
    [
        ("0123456789abcdef\n", "commit 0123456789", "/tree/0123456789abcdef"),
        ("0123456789abcdef changed\n", "commit 0123456789, with changes", "/tree/0123456789abcdef"),
        ("", "a checkout of the repository", ""),
        (None, "a checkout of the repository", ""),
    ],
)
def test_the_source_code_is_that_of_what_runs(
    tool: SimpleNamespace,
    rig: Rig,
    monkeypatch: pytest.MonkeyPatch,
    installed: str | None,
    version: str,
    tree: str,
) -> None:
    file = rig.path / "commit"
    if installed is not None:
        file.write_text(installed, encoding="utf-8")
    monkeypatch.setattr(tool.web, "COMMIT", file)
    rig.stop()
    rig.start()
    seen = _Browser(rig).see("/about")
    links = [tag["href"] for tag in seen.all("a")]
    assert f" {version} " in seen.text
    assert links.count(f"https://github.com/openfollowapp/openfollow{tree}") == 2


@pytest.mark.unit
def test_text_is_shown_as_it_is(tool: SimpleNamespace) -> None:
    tags = tool.markup.tags
    evil = "<script>\"&'"
    shown = tags.p(evil, [evil, None, False, 0], tags.br(), title=evil, hidden=True, lang=None, for_="a", hx_get="/x")
    safe = "&lt;script&gt;&quot;&amp;&#x27;"
    assert shown == f'<p title="{safe}" hidden for="a" hx-get="/x">{safe}{safe}0<br></p>'


# -- status ------------------------------------------------------------------------------


@pytest.mark.integration
def test_the_devices(person: _Browser) -> None:
    person.see("/")
    seen = person.until("Capture card")
    assert "Station on, 8.2 W Camera on, 4.1 W Pico 1 ready Pico 2 ready Capture card ready" in seen.text
    assert seen.text.endswith("OpenFollow 9.8.7 on the station")  # for the head of the page that is open
    assert "OpenFollow 9.8.7 on the station" in person.see("/").text
    assert not [tag for tag in seen.all("div") if "alert" in str(tag.get("class"))]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("missing", "said"),
    [
        ({"station": {"answers": False, "trouble": "no route."}}, "Station: no answer. no route. It takes about a"),
        ({"station": {"answers": False}}, "Station: no answer. It takes about a minute to start."),
        ({"picos": [1]}, "Pico 2: no answer. Checks that need it are skipped."),
        ({"capture_card": False}, "Capture card: not there. Checks that need a picture are skipped."),
        ({"plugs": {"camera": {"on": False, "watts": 0.0}}}, "Camera: no power. Its plug is off."),
        ({"plugs": {"camera": {"on": True, "watts": 0.0}}}, "Camera: takes no power. Its plug is on."),
        ({"plugs": {"camera": {"answers": False}}}, "Camera: plug without answer."),
        ({"station": {"answers": True, "in_use_by": "a gate"}}, "The station is in use: a gate. A run waits"),
        ({"station": {"answers": True, "has_test_settings": True}}, "The station has the test settings."),
    ],
)
def test_what_is_wrong_and_what_to_do(rig: Rig, person: _Browser, missing: dict[str, Any], said: str) -> None:
    rig.how(testbench=_ALL_THERE | missing)
    assert said in person.until("Capture card").text


@pytest.mark.integration
def test_a_station_without_power_is_told_only_once(rig: Rig, person: _Browser) -> None:
    off = {"station": {"answers": False}, "plugs": {"station": {"on": False, "watts": 0.0}}}
    rig.how(testbench=_ALL_THERE | off)
    seen = person.until("Capture card")
    assert "Station: no power." in seen.text and "no answer" not in seen.text


@pytest.mark.integration
def test_the_devices_are_looked_at_now_and_then_only(
    tool: SimpleNamespace, rig: Rig, person: _Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    person.until("Capture card")
    for _ in range(5):
        person.see()
    assert rig.calls() == [["testbench"]]
    monkeypatch.setattr(tool.web, "LOOK_S", 0.0)
    rig.how(testbench=_ALL_THERE | {"picos": []})
    person.until("Pico 1: no answer")


@pytest.mark.integration
def test_the_devices_are_looked_at_after_a_run(rig: Rig, person: _Browser) -> None:
    rig.held.touch()
    number = rig.order()
    rig.until(number, "running")
    assert "looked at after the run" in person.see("/").text
    rig.held.unlink()
    rig.until(number, "finished")
    person.until("Capture card")


@pytest.mark.integration
def test_the_devices_that_cannot_be_looked_at(
    tool: SimpleNamespace, rig: Rig, person: _Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tool.web, "LOOK_S", 0.0)
    (rig.checks / "station_check" / "__main__.py").write_text("raise SystemExit('no such port 192.0.2.7')", "utf-8")
    assert "no such port [address]" in person.until("no such port").text
    file = "import sys\nprint('Unclosed string (at line 3)', file=sys.stderr)\nsys.exit(2)"
    (rig.checks / "station_check" / "__main__.py").write_text(file, encoding="utf-8")
    person.until("Unclosed string (at line 3)")
    assert rig.ask("GET", "/testbench") == (409, {"error": "Unclosed string (at line 3)"})
    monkeypatch.setattr(rig.service, "testbench", lambda: 1 / 0)
    person.until("the service failed")
    assert any("ZeroDivisionError" in line for line in rig.said)


def _plan(*names: str, runs: int = 1) -> list[dict[str, Any]]:
    return [
        {"name": name, "area": name.partition(".")[0], "title": f"Title of {name}", "seconds": 60, "runs": runs}
        for name in names
    ]


@pytest.mark.integration
def test_a_run_that_goes_on(rig: Rig, person: _Browser) -> None:
    person.until("Capture card")
    rig.how(plan=_plan("psn.rate", "base.health", "hud.picture"), planned=3)
    rig.held.touch()
    number = rig.order(scopes=["psn"], tests=["base.health"])
    rig.until(number, "running")
    seen = person.until("PSN, 1 check, 1 of 3")
    assert "about 2 min left" in seen.text and "Title of base.health about 60 s" in seen.text
    assert "Started by laptop." in seen.text and "installed with the service" in seen.text
    cells = {str(tag["title"]): tag["class"] for tag in seen.all("span") if "cell" in str(tag.get("class"))}
    assert cells == {
        "Title of psn.rate: failed": "cell failed",
        "Title of base.health: now": "cell now",
        "Title of hud.picture: not yet": "cell",
    }
    assert f"As it was at {datetime.now():%H:}" in seen.text or datetime.now().minute == 0
    rig.ask("DELETE", f"/runs/{number}")
    person.until("No order waits.")


@pytest.mark.integration
def test_what_is_wrong_is_not_told_during_a_run(rig: Rig, person: _Browser) -> None:
    rig.how(testbench=_ALL_THERE | {"picos": []})
    person.until("Pico 1: no answer")
    rig.held.touch()
    rig.until(rig.order(), "running")
    assert "Pico 1: no answer" not in person.see().text


@pytest.mark.integration
@pytest.mark.parametrize(
    ("report", "said"),
    [
        ({"now": "", "waits_for": "a gate"}, "Waits for the station a gate"),
        ({"now": ""}, "The station gets the test settings"),
        ({"now": "", "planned": 0}, "The station gets its own settings back"),
        ({"now": "", "trouble": ["the station was taken by a gate"]}, "The station gets its own settings back"),
        ({"now": "psn.rate"}, "psn.rate Started by the command line."),
        ({"now": "", "wanted": {"profile": "full", "repeat": 3}, "by": "me"}, "Full run, 3 times, 0 of 3"),
    ],
)
def test_what_a_run_is_doing(rig: Rig, person: _Browser, report: dict[str, Any], said: str) -> None:
    with rig.from_the_command_line(**report):
        assert said in person.see().text


@pytest.mark.integration
def test_the_orders_that_wait(rig: Rig, person: _Browser) -> None:
    rig.held.touch()
    first = rig.order()
    rig.until(first, "running")
    rig.order(profile="full")
    rig.order(at=time.strftime("%Y-%m-%dT%H:%M", time.localtime(time.time() + 86400)))
    seen = person.see()
    assert f"Full run Waits for order {first}, ordered by laptop. Checks: the checks installed" in seen.text
    assert re.search(r"Short run Tomorrow \d\d:\d\d, ordered by laptop\. Checks", seen.text)


@pytest.mark.integration
def test_an_order_that_came_to_nothing(rig: Rig, person: _Browser) -> None:
    rig.how(exit=2)
    rig.until(rig.order(profile="full"), "refused")
    assert "Full run: refused refused for a reason" in person.see().text


@pytest.mark.integration
def test_settings_that_could_not_be_restored(rig: Rig, person: _Browser) -> None:
    rig.how(restore=1)
    rig.jobs.add("restore", "the service", [])
    rig.jobs.tick()
    while not rig.jobs.all()[0]["not_before"]:
        rig.jobs.tick()
    rig.jobs._jobs[0]["why"] = "the station does not answer"
    seen = person.see()
    title, details = "Restoring the station's settings", "Waits for the next try, ordered by the service."
    assert f"{title} {details} the station does not answer" in seen.text


@pytest.mark.integration
def test_a_report_of_a_run_that_was_stopped(rig: Rig, person: _Browser) -> None:
    rig.how(plan=_plan("psn.rate", "psn.axes", "psn.speed"), planned=3, outcome="passed")
    rig.held.touch()
    number = rig.order()
    rig.until(number, "running")
    rig.ask("DELETE", f"/runs/{number}")
    rig.until(number, "stopped")
    assert "1 passed 2 not run" in person.see().text


@pytest.mark.integration
def test_the_latest_reports(rig: Rig, person: _Browser) -> None:
    assert "There is no report yet." in person.see().text
    rig.until(rig.order(), "finished")
    seen = person.see()
    assert re.search(r"Latest reports (Today|Yesterday) \d\d:\d\d Short run 1 failed laptop", seen.text)
    (directory,) = rig.runs.iterdir()
    content = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    other = rig.runs / "20300101-100000"
    other.mkdir()
    (other / "report.json").write_text(json.dumps(content | {"ended": 0.0}), encoding="utf-8")
    assert "Tue 1 Jan 10:00 Short run 1 failed broken off" in person.see().text


@pytest.mark.integration
def test_a_report_from_before_a_run_kept_its_plan(rig: Rig, person: _Browser) -> None:
    old = {"started": 1.0, "ended": 2.0, "directory": "x", "about": {}, "trouble": [], "settings": "restored"}
    result = {"name": "psn.rate", "area": "psn", "title": "Rate", "outcome": "passed", "attempts": []}
    (rig.runs / "20261231-201833").mkdir()
    (rig.runs / "20261231-201833/report.json").write_text(json.dumps(old | {"results": [result]}), encoding="utf-8")
    assert "Run 1 passed" in person.see().text
    report = rig.ask("GET", "/reports/20261231-201833")[1]
    assert (report["planned"], report["missed"], report["by"]) == (1, [], "")


@pytest.mark.integration
def test_what_others_write_is_only_text(rig: Rig, person: _Browser) -> None:
    evil = "<img src=x onerror=alert(1)>"
    rig.how(testbench=_ALL_THERE | {"station": {"answers": True, "openfollow": evil, "in_use_by": evil}})
    person.until(f"{evil}. A run waits")
    wanted = {"profile": evil, "scopes": [evil], "tests": []}
    with rig.from_the_command_line(by=evil, now=evil, source=evil, wanted=wanted, plan=_plan(evil)):
        for path in ("/", "/status"):
            seen = person.see(path)
            assert evil in seen.text and not seen.all("img")
