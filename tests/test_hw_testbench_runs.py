# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Ordering runs and reading reports in the web interface of the OpenFollow Testbench."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests._testbench import ALL_THERE, Browser, Rig, Seen, load, plan, running

_EVIL = "<img src=x onerror=alert(1)>"
_LIST = {
    "checks": [
        {"name": "base.health", "area": "base", "title": "The station is healthy", "seconds": 5},
        {"name": "psn.rate", "area": "psn", "title": "PSN arrives evenly", "seconds": 20},
        {"name": "psn.axes", "area": "psn", "title": "The axes of PSN", "seconds": 30},
    ],
    "profiles": {
        "short": {"checks": {"base.health": 1}, "seconds": 5},
        "full": {"checks": {"base.health": 1, "psn.rate": 1, "psn.axes": 1}, "seconds": 1900},
    },
}
_LOG, _PICTURE = "001-psn.rate-1.log", "001-psn.rate-1.png"


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    return load(monkeypatch)


@pytest.fixture
def rig(tmp_path: Path, tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    with running(tmp_path, tool) as rig:
        rig.how(testbench=ALL_THERE, list=_LIST)
        yield rig


@pytest.fixture
def person(rig: Rig) -> Browser:
    browser = Browser(rig)
    assert browser.sign_in() == 303
    return browser


def _how(rig: Rig, **values: Any) -> None:
    rig.how(testbench=ALL_THERE, list=_LIST, **values)


def _report(rig: Rig, name: str, *results: dict[str, Any], **content: Any) -> str:
    """One that was written earlier."""
    whole = {"started": 1.0, "ended": 1901.0, "about": {"openfollow": "9.8.7"}, "by": "laptop", "source": "main at 1"}
    whole |= {"trouble": [], "settings": "restored", "wanted": {"profile": "full"}, "planned": len(results), "now": ""}
    whole |= {"plan": [], "waits_for": "", "directory": name, "results": results}
    (rig.runs / name).mkdir()
    (rig.runs / name / "report.json").write_text(json.dumps(whole | content), encoding="utf-8")
    return name


def _result(name: str, outcome: str, *attempts: dict[str, Any], **values: Any) -> dict[str, Any]:
    plain = {"outcome": outcome, "reason": "", "seconds": 1.0, "values": values, "files": []}
    result = {"name": name, "area": name.partition(".")[0], "title": f"Title of {name}", "outcome": outcome}
    return result | {"attempts": [plain | attempt for attempt in attempts or ({},)]}


# -- ordering a run --------------------------------------------------------------------


@pytest.mark.integration
def test_what_can_be_run(person: Browser) -> None:
    seen = person.see("/choices")
    assert "Short: 1 checks, about 10 s" in seen.text and "Full: 3 checks, about 32 min" in seen.text
    options = {tag["value"]: "selected" in tag for tag in seen.all("option")}
    assert options == {"short": True, "full": False, "": False}
    ticks = [(tag["name"], tag["value"]) for tag in seen.all("input") if tag["type"] == "checkbox"]
    areas, checks = [("scope", "base"), ("scope", "psn")], ["base.health", "psn.rate", "psn.axes"]
    assert ticks == [*areas, *(("test", name) for name in checks)]
    assert "From the checks installed with the service" in seen.text


@pytest.mark.integration
def test_what_is_chosen_stays_chosen_for_another_branch(rig: Rig, person: Browser) -> None:
    rig.github.offline = False
    rig.github.branches["feat/new"] = "b" * 40
    rig.ask("GET", "/checks?branch=feat/new")  # fetches them
    how = json.dumps({"list": _LIST})
    (rig.state / "checks" / ("b" * 40) / "how").write_text(how, encoding="utf-8")
    seen = person.see("/choices?branch=+feat/new&profile=&scope=psn&test=psn.axes&test=gone&repeat=20")
    assert [tag["value"] for tag in seen.all("input") if tag.get("name") == "repeat"] == ["20"]
    assert "From feat/new at bbbbbbbbbb" in seen.text
    assert [tag["value"] for tag in seen.all("option") if "selected" in tag] == [""]
    assert [tag["value"] for tag in seen.all("input") if "checked" in tag] == ["psn", "psn.axes"]


@pytest.mark.integration
@pytest.mark.parametrize(("profile", "chosen"), [("", "short"), ("&profile=", ""), ("&profile=full", "full")])
def test_no_profile_is_a_choice_too(person: Browser, profile: str, chosen: str) -> None:
    seen = person.see(f"/choices?branch=main&scope=psn{profile}")
    assert [tag["value"] for tag in seen.all("option") if "selected" in tag] == [chosen]


@pytest.mark.integration
def test_a_link_elsewhere_runs_no_checks_of_a_branch(rig: Rig, person: Browser) -> None:
    rig.github.offline = False
    rig.github.branches["feat/new"] = "b" * 40
    assert person.ask("GET", "/choices?branch=feat/new")[0] == 403
    assert not rig.github.asked


@pytest.mark.integration
def test_every_page_can_say_that_the_test_pi_does_not_answer(rig: Rig, person: Browser) -> None:
    rig.until(rig.order(), "finished")
    (head,) = rig.ask("GET", "/reports")[1]["newest"]
    for path in ("/", "/reports", f"/reports/{head['name']}"):
        notes = [tag for tag in person.see(path).all("div") if tag.get("id") == "lost"]
        assert len(notes) == 1 and "hidden" in notes[0], path


@pytest.mark.integration
def test_the_checks_of_a_branch_that_does_not_exist(person: Browser) -> None:
    seen = person.see(f"/choices?branch={_EVIL}".replace(" ", "+"))
    assert f"These checks cannot be run. no such branch: {_EVIL}" in seen.text and not seen.all("img")


@pytest.mark.integration
@pytest.mark.parametrize(
    ("form", "title", "arguments"),
    [
        ({"profile": "short"}, "Short run", ["--profile=short", "--repeat=1"]),
        ({"profile": "full", "repeat": "3"}, "Full run", ["--profile=full", "--repeat=1"]),
        ({"profile": "short", "scope": "psn", "repeat": "3"}, "Short, PSN, 3 times", ["--scope=psn", "--repeat=3"]),
        ({"test": ["psn.rate", "psn.axes"]}, "2 checks", ["--test=psn.rate", "--test=psn.axes", "--repeat=1"]),
    ],
)
def test_a_run_is_ordered(rig: Rig, person: Browser, form: dict[str, Any], title: str, arguments: list[str]) -> None:
    status, text = person.ask("POST", "/runs", {"branch": "main", "at": ""} | form)
    assert status == 200 and f"Order 1: {title}. Waits for its turn, ordered by a person." in Seen(text).text
    (job,) = rig.jobs.all()
    assert job["arguments"][-1].startswith("--source=the checks installed")
    assert job["arguments"][:-1][-len(arguments) :] == arguments
    assert rig.said[-1] == "a person: POST /runs, order 1"


@pytest.mark.integration
def test_what_changes_with_an_order_is_sent_along(rig: Rig, person: Browser) -> None:
    person.until("Capture card")
    at = time.strftime("%Y-%m-%dT%H:%M", time.localtime(time.time() + 86400))
    seen = Seen(person.ask("POST", "/runs", {"profile": "full", "at": at})[1])
    assert re.search(r"Order 1: Full run\. Tomorrow \d\d:\d\d, ordered by a person\.", seen.text)
    renewed = {tag["id"]: tag["hx-swap-oob"] for _, tag in seen.tags if "hx-swap-oob" in tag}
    assert renewed == {"state": "innerHTML", "next": "true", "latest": "true", "openfollow": "true"}
    assert seen.text.count("Full run") == 2 and "Capture card" in seen.text


@pytest.mark.integration
@pytest.mark.parametrize(
    ("form", "said"),
    [
        ({}, "Nothing is chosen."),
        ({"scope": "psn"}, "Areas come on top of a profile"),
        ({"profile": "none"}, "no such profile: none"),
        ({"profile": "short", "scope": "gone"}, "no such area: gone"),
        ({"test": "gone.check"}, "no such check: gone.check"),
        ({"test": "psn.rate", "repeat": "x"}, "a whole number"),
        ({"test": "psn.rate", "repeat": "-1"}, "a whole number"),
        ({"test": "psn.rate", "repeat": "0"}, "repeat is a number from 1 to 1000"),
        ({"profile": "short", "at": "tomorrow"}, "at is a time like"),
        ({"profile": "short", "at": "2020-01-01T10:00"}, "at is a time in the next 30 days"),
        ({"profile": "short", "branch": "a b"}, "no such branch: a b"),
    ],
)
def test_an_order_that_makes_no_sense(rig: Rig, person: Browser, form: dict[str, Any], said: str) -> None:
    status, text = person.ask("POST", "/runs", form)
    assert status == 200 and "Not ordered." in text and said in Seen(text).text
    assert rig.jobs.all() == []


@pytest.mark.integration
def test_a_run_is_stopped_and_an_order_removed(rig: Rig, person: Browser) -> None:
    rig.held.touch()
    going, waiting = rig.order(), rig.order()
    rig.until(going, "running")
    buttons = {tag.get("hx-post") for tag in person.see().all("button")}
    assert buttons == {f"/orders/{going}/stop", f"/orders/{waiting}/stop"}
    assert f"Order {waiting} is removed." in person.ask("POST", f"/orders/{waiting}/stop")[1]
    said = Seen(person.ask("POST", f"/orders/{waiting}/stop")[1]).text
    assert f"Not stopped. order {waiting} is over: cancelled." in said
    assert "The run ends." in person.ask("POST", f"/orders/{going}/stop")[1]
    rig.until(going, "stopped")
    assert "no such order: 99" in person.ask("POST", "/orders/99/stop")[1]


@pytest.mark.integration
def test_a_run_from_the_command_line_has_no_button(rig: Rig, person: Browser) -> None:
    with rig.from_the_command_line():
        seen = person.see()
    assert "ARGS=stop ends it" in seen.text and not seen.all("button")


@pytest.mark.integration
@pytest.mark.parametrize("path", ["/runs", "/orders/1/stop", "/reports/20300101-100000/allow"])
def test_only_a_page_of_the_testbench_changes_something(rig: Rig, person: Browser, path: str) -> None:
    number = rig.order()
    form = {"profile": "short"}
    assert person.ask("POST", path, form, Origin="http://192.0.2.1")[0] == 403
    person.cookie = ""
    assert person.ask("POST", path, form, Authorization=f"Bearer {rig.key}")[0] == 303
    (job,) = rig.jobs.all()
    assert (job["id"], job["state"]) == (number, "waiting")


# -- what HDMI shows -------------------------------------------------------------------


@pytest.mark.integration
def test_the_picture_of_the_station_during_a_run(
    tool: SimpleNamespace, rig: Rig, person: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked, written = rig.path / "station-check.asked", rig.path / "station-check.yuyv"
    assert person.ask("GET", "/screen") == (404, "")
    assert asked.exists()
    written.write_bytes(bytes(1920 * 1080 * 2))
    made: list[int] = []
    small = tool.screen.live.Picture.small_png
    monkeypatch.setattr(tool.screen.live.Picture, "small_png", lambda self: made.append(1) or small(self))
    for _ in range(2):
        status, text = person.ask("GET", "/screen")
        assert status == 200 and "PNG" in text and person.headers["Content-Type"].startswith("image/png")
    assert made == [1]  # only once for each
    os.utime(written, (time.time() - 20, time.time() - 20))
    assert person.ask("GET", "/screen")[0] == 404
    written.write_bytes(b"half of it")
    assert person.ask("GET", "/screen")[0] == 404


@pytest.mark.integration
def test_the_picture_is_for_people_only(rig: Rig, person: Browser) -> None:
    (rig.path / "station-check.yuyv").write_bytes(bytes(1920 * 1080 * 2))
    person.cookie = ""
    assert person.ask("GET", "/screen", Authorization=f"Bearer {rig.key}")[0] == 303
    assert rig.ask("GET", "/screen")[0] == 404


@pytest.mark.integration
def test_without_a_place_for_the_picture(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert tool.screen.Screen(tool.screen.live.directory()).picture() is None


# -- reports ---------------------------------------------------------------------------


@pytest.mark.integration
def test_the_list_of_reports(rig: Rig, person: Browser, tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "There is no report yet." in person.see("/reports").text
    monkeypatch.setattr(tool.service, "SHOWN", 2)
    names = [_report(rig, f"2030010{day}-100000", _result("psn.rate", "passed")) for day in (1, 2, 3)]
    seen = person.see("/reports")
    assert [tag["href"] for tag in seen.all("a") if "/reports/" in str(tag["href"])] == [
        f"/reports/{name}" for name in (names[2], names[1], names[0])
    ]
    assert "Older ones, 1" in seen.text


@pytest.mark.integration
def test_a_report_begins_with_what_did_not_pass(rig: Rig, person: Browser) -> None:
    twice = [{"outcome": "failed", "reason": "too slow", "values": {"rate_hz": 40}}, {"values": {"rate_hz": 60}}]
    twice[0]["limits"] = {"rate_hz": "54 to 61"}
    name = _report(
        rig,
        "20300101-100000",
        _result("base.health", "passed", frames_per_s=59.9, paces=[1, 2]),
        _result("psn.rate", "unstable", *twice),
        _result("hud.picture", "skipped", {"reason": "needs the capture card"}),
        _result("osc.rate", "error", {"reason": "Traceback\n  line"}),
        _result("otp.rate", "failed", {"reason": "nothing arrived"}),
        plan=plan("base.health", "psn.rate", "hud.picture", "osc.rate", "otp.rate", "video.camera"),
        planned=6,
    )
    text = person.see(f"/reports/{name}").text
    assert "Full run, Tue 1 Jan 10:00 1 passed 1 skipped 1 unstable 1 error 1 failed 1 not run" in text
    assert "Took about 32 min. OpenFollow 9.8.7. Checks: main at 1. Started by laptop. The station has its own" in text
    parts = ["failed Title of otp.rate", "error Title of osc.rate", "unstable Title of psn.rate", "Not run, 2"]
    places = [text.index(part) for part in [*parts, "Passed: Base, 1"]]
    assert places == sorted(places)
    assert "Try 1: failed too slow Measured Had to be rate hz 40 54 to 61 Try 2: " in text
    assert "Title of hud.picture needs the capture card Title of video.camera the run ended before" in text
    assert "Title of base.health frames per s 59.9, paces 1, 2" in text


@pytest.mark.integration
def test_an_outcome_that_only_a_branch_knows_is_shown(rig: Rig, person: Browser) -> None:
    results = [_result("psn.rate", "timeout", {"reason": "took too long"}), _result("otp.rate", "failed")]
    text = person.see(f"/reports/{_report(rig, '20300101-100000', *results)}").text
    assert "1 failed 1 timeout" in text
    assert text.index("Title of otp.rate") < text.index("timeout Title of psn.rate psn.rate took too long")


@pytest.mark.integration
@pytest.mark.parametrize(
    ("content", "said"),
    [
        ({"trouble": ["the station was taken by a gate"]}, "not go as planned. the station was taken by a gate"),
        ({"settings": "not restored"}, "did not get its own settings back"),
        ({"settings": "not changed"}, "Its settings were not changed."),
        ({"ended": 0.0}, "1 passed broken off"),
    ],
)
def test_a_run_that_did_not_go_as_planned(rig: Rig, person: Browser, content: dict[str, Any], said: str) -> None:
    name = _report(rig, "20300101-100000", _result("psn.rate", "passed"), **content)
    assert said in person.see(f"/reports/{name}").text


@pytest.mark.integration
def test_the_report_of_a_run_that_goes_on(rig: Rig, person: Browser) -> None:
    with rig.from_the_command_line(results=[_result("psn.rate", "passed")], started=1.0) as name:
        text = person.see(f"/reports/{name}").text
    assert "This run goes on." in text and "broken off" not in text and "not get its own" not in text


def _found(rig: Rig, person: Browser, **how: Any) -> str:
    _how(rig, **how)
    return str(rig.until(rig.order(), "finished")["report"])


@pytest.mark.integration
def test_the_picture_and_the_log_of_what_failed(rig: Rig, person: Browser) -> None:
    name = _found(rig, person, shows="room camera", limits={"rate_hz": "54 to 61"})
    seen = person.see(f"/reports/{name}")
    assert "no answer from [address]" in seen.text and "192.0.2.7" not in seen.text
    (picture,) = seen.all("img")
    assert picture["src"] == f"/reports/{name}/{_PICTURE}"
    status, text = person.ask("GET", str(picture["src"]))
    assert status == 200 and text.endswith("picture") and person.headers["Content-Type"].startswith("image/png")
    status, text = person.ask("GET", f"/reports/{name}/{_LOG}")
    assert status == 200 and "opening rtsp://[address]" in text and "some-host" not in text
    assert person.headers["Content-Type"] == "text/plain; charset=utf-8"
    assert person.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.integration
def test_an_internal_picture_stays_on_the_test_pi(rig: Rig, person: Browser) -> None:
    name = _found(rig, person, shows="internal")
    seen = person.see(f"/reports/{name}")
    assert f"~/station-checks/{name}/{_PICTURE}" in seen.text and not seen.all("img")
    status, text = person.ask("GET", f"/reports/{name}/{_PICTURE}")
    assert status == 409 and "this picture is internal" in text


@pytest.mark.integration
@pytest.mark.parametrize(
    "path",
    ["/reports/20300101-100001", "/reports/20300101-100000/none.png", "/reports/20300101-100000/report.log",
     "/reports/20300101-100000/../access.json", "/reports/20300101-100000?earlier=20300101-100001"],
)  # fmt: skip
def test_a_report_that_does_not_exist(rig: Rig, person: Browser, path: str) -> None:
    _report(rig, "20300101-100000", _result("psn.rate", "passed"))
    status, text = person.ask("GET", path)
    assert status == 404 and "Not found" in text


@pytest.mark.integration
def test_what_a_run_wrote_is_only_text(rig: Rig, person: Browser) -> None:
    bad = {"reason": _EVIL, "values": {_EVIL: _EVIL}, "limits": {_EVIL: _EVIL}, "outcome": _EVIL}
    results = [_result(_EVIL, outcome, bad) | {"title": _EVIL} for outcome in ("failed", "passed", "skipped", _EVIL)]
    content = {"trouble": [_EVIL], "by": _EVIL, "source": _EVIL, "about": {"openfollow": _EVIL}}
    for name in ("20300101-100000", "20300102-100000"):
        _report(rig, name, *results, **content, plan=plan(_EVIL), wanted={"profile": _EVIL, "scopes": [_EVIL]})
    for path in ("/reports", "/reports/20300102-100000", "/reports/20300102-100000?earlier=20300101-100000"):
        seen = person.see(path)
        assert _EVIL in seen.text and not seen.all("img")


@pytest.mark.integration
def test_a_report_is_compared_with_an_earlier_one(rig: Rig, person: Browser) -> None:
    both = _result("base.health", "passed", frames=60)
    old = _report(rig, "20300101-100000", both, _result("psn.rate", "passed", rate=60), _result("psn.axes", "passed"))
    new = _report(rig, "20300102-100000", both, _result("psn.rate", "failed", rate=40), about={"openfollow": "9.9"})
    seen = person.see(f"/reports/{new}")
    assert "Compare with" in seen.text and "Compared with" not in seen.text
    assert [tag["value"] for tag in seen.all("option")] == [old]
    text = person.see(f"/reports/{new}?earlier={old}").text
    assert "Compared with Tue 1 Jan 10:00 OpenFollow 9.8.7 then, 9.9 now." in text
    assert "Checks only in the earlier one: 1 psn.axes" in text
    assert "Ended differently Earlier Now Title of psn.rate passed failed" in text
    assert "Measured differently, 1 Check Value Earlier Now Title of psn.rate rate 60 40" in text
    assert "Compare with" not in person.see(f"/reports/{old}").text
    same = person.see(f"/reports/{old}?earlier={old}").text
    assert "OpenFollow 9.8.7 in both. Every check that ran in both ended the same." in same


@pytest.mark.integration
def test_assistants_are_shown_the_room_camera_and_no_longer(rig: Rig, person: Browser) -> None:
    name = _found(rig, person, shows="room camera")
    picture = f"/reports/{name}/{_PICTURE}"
    assert "Assistants do not see them unless you allow it." in person.see(f"/reports/{name}").text
    assert rig.ask("GET", picture)[0] == 409
    status, text = person.ask("POST", f"/reports/{name}/allow")
    assert status == 200 and "Assistants may see them." in text and f"/reports/{name}/withhold" in text
    assert rig.ask("GET", picture)[0] == 200
    assert "unless you allow it" in person.ask("POST", f"/reports/{name}/withhold")[1]
    assert rig.ask("GET", picture)[0] == 409
    assert person.ask("POST", "/reports/20300101-100000/allow")[0] == 404


@pytest.mark.integration
def test_a_report_without_pictures_of_the_room_camera(rig: Rig, person: Browser) -> None:
    name = _report(rig, "20300101-100000", _result("psn.rate", "passed"))
    assert "Pictures for assistants" not in person.see(f"/reports/{name}").text
