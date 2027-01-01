# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""``testbench.js`` of the OpenFollow Testbench in node: what a page asks for, and what it shows when nothing comes."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts/hw_validation/test_pi/station_service/static/testbench.js"
)  # fmt: skip
_BROWSER = """
const heard = {}, pictures = [], asked = [], drawn = [];
const screen = { shown: [], replaceChildren(...all) { this.shown = all; } }, lostNote = { hidden: true };
let every = null, there = { lost: lostNote, screen };
const document = {
  hidden: false,
  addEventListener: (name, act) => { heard[name] = act; },
  getElementById: (id) => there[id] ?? null,
};
class Image { constructor() { pictures.push(this); } }
function setInterval(act) { every = act; }
function held(id) {
  let stopped = false;
  heard["htmx:beforeRequest"]({ target: { id }, preventDefault: () => { stopped = true; } });
  return stopped;
}
"""


def _run(act: str, before: str = "") -> Any:
    source = (
        f"{_BROWSER}\n{before}\n{_SCRIPT.read_text(encoding='utf-8')}\n"
        f"Promise.resolve((() => {act})()).then((seen) => console.log(JSON.stringify(seen)));"
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


_HDMI = """
const pen = { drawImage: (picture) => drawn.push(picture.of) };
there.hdmi = { hidden: true, width: 2, height: 1, getContext: () => pen };
there["hdmi-none"] = { hidden: false, textContent: "" };
const answers = ANSWERS;
globalThis.fetch = async (address) => {
  asked.push(address);
  const next = answers.shift();
  if (!answers.length) document.hidden = true;
  if (next === null) throw new Error("no route");
  return {
    redirected: next.redirected ?? false,
    headers: { get: () => next.number ?? null },
    blob: async () => next.number,
    text: async () => next.said ?? "",
  };
};
globalThis.createImageBitmap = async (of) => ({ of, close() {} });
globalThis.setTimeout = (act) => act();
"""
_SEEN = "[asked, drawn, there.hdmi.hidden, there['hdmi-none'].textContent]"


def _watched(*answers: Any) -> Any:
    return _run(
        f"new Promise((done) => setImmediate(() => done({_SEEN})))", _HDMI.replace("ANSWERS", json.dumps(answers))
    )


def test_one_picture_is_asked_for_after_the_other() -> None:
    asked = [f"/hand/hdmi?after={number}" for number in (0, 7, 9)]
    assert _watched({"number": "7"}, {"number": "9"}, {"number": "12"}) == [asked, ["7", "9", "12"], False, ""]


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        ({"said": "A run uses the capture card."}, "A run uses the capture card."),
        ({}, "There is no picture yet."),
        ({"redirected": True, "said": "<html>"}, "Sign in again to see the picture."),
        (None, "The test Pi does not answer."),
    ],
)
def test_the_page_says_why_there_is_no_picture(answer: Any, said: str) -> None:
    assert _watched({"number": "7"}, answer) == [["/hand/hdmi?after=0", "/hand/hdmi?after=7"], ["7"], True, said]


def test_nobody_looks_so_no_picture_is_asked_for() -> None:
    assert _run("asked", "document.hidden = true; there.hdmi = {};") == []


def test_a_page_nobody_looks_at_is_not_renewed_but_gets_its_form() -> None:
    assert _run("[held('state'), held('hand'), held('choices')]") == [False, False, False]
    assert _run("[held('state'), held('hand'), held('choices')]", "document.hidden = true;") == [True, True, False]


def _swapped(element: str, before: str, error: bool = False) -> list[bool]:
    """Whether an answer is taken, and whether the page says that the test Pi does not answer."""
    detail = json.dumps({"shouldSwap": not error, "isError": error, "requestConfig": {"elt": {"id": element}}})
    steps = f"{{ const detail = {detail}; {before} heard['htmx:beforeSwap']({{ detail }}); "
    seen: list[bool] = _run(steps + "return [detail.shouldSwap, !lostNote.hidden]; }", _TIMERS)
    return seen


_TIMERS = "globalThis.setTimeout = (act) => act();"


@pytest.mark.parametrize("element", ["state", "hand"])
@pytest.mark.parametrize("ends", ["pointerup", "pointercancel", "contextmenu"])
def test_a_button_that_is_being_pressed_is_not_renewed(element: str, ends: str) -> None:
    down, up = "heard.pointerdown();", f"heard.{ends}();"
    assert [_swapped(element, before) for before in ("", down, down + up)] == [
        [True, False],
        [False, False],
        [True, False],
    ]
    assert _swapped("play-1", down) == [True, False]  # the answer to a button


def test_an_error_is_said_also_when_its_button_is_gone() -> None:
    assert _swapped("play-1", "", error=True) == [False, True]


def test_a_new_picture_replaces_the_old_one_once_it_is_there() -> None:
    steps = "{ const seen = [screen.shown.length]; pictures[0].onload(); seen.push(screen.shown[0] === pictures[0]);"
    steps += " every(); seen.push(screen.shown[0] === pictures[0]); return seen; }"
    assert _run(steps) == [0, True, True]


def test_an_answer_that_empties_the_place_of_the_picture_gets_a_new_one() -> None:
    steps = "{ for (const has of [null, screen]) "
    steps += (
        "heard['htmx:oobAfterSwap']({ detail: { target: { querySelector: () => has } } }); return pictures.length; }"
    )
    assert _run(steps) == 2


def test_a_page_without_the_note_goes_on() -> None:
    assert _run("{ heard['htmx:afterSwap'](); return true; }", "delete there.lost;") is True


def test_an_old_picture_goes_when_there_is_no_new_one() -> None:
    assert _run("{ pictures[0].onload(); every(); pictures[1].onerror(); return screen.shown.length; }") == 0


@pytest.mark.parametrize("before", ["document.hidden = true;", "delete there.screen;"])
def test_no_picture_is_asked_for_without_need(before: str) -> None:
    assert _run("{ every(); return pictures.length; }", before) == 0


def test_a_run_that_ended_meanwhile_does_no_harm() -> None:
    assert _run("{ delete there.screen; pictures[0].onload(); pictures[0].onerror(); return true; }") is True


@pytest.mark.parametrize("event", ["htmx:sendError", "htmx:responseError", "htmx:timeout"])
def test_a_test_pi_that_does_not_answer_is_said_until_it_does(event: str) -> None:
    steps = f"{{ heard['{event}'](); const first = lostNote.hidden; heard['htmx:afterSwap'](); "
    assert _run(steps + "return [first, lostNote.hidden]; }") == [False, True]
