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
const heard = {}, pictures = [];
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
        f"{_BROWSER}\n{before}\n{_SCRIPT.read_text(encoding='utf-8')}\nconsole.log(JSON.stringify((() => {act})()));"
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_page_nobody_looks_at_is_not_renewed_but_gets_its_form() -> None:
    assert _run("[held('state'), held('choices')]") == [False, False]
    assert _run("[held('state'), held('choices')]", "document.hidden = true;") == [True, False]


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
