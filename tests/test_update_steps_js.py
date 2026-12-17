# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The steps an in-app update ends in, in node on the fake DOM with base.tpl's own modal:
Welcome, then What's new, and What's new alone from the footer link."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path
from typing import Any

import pytest

from tests._template_source import base_functions

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_TESTS = Path(__file__).parent
_WEB = _TESTS.parent / "openfollow" / "web"
_BASE = _WEB / "templates" / "base.tpl"

_NOTES = {
    "version": "0.6.0",
    "matches": True,
    "html": "<h2>Highlights</h2>",
    "welcome_html": '<div class="welcome"><p>Cards</p></div>',
}


def _modal_markup() -> str:
    text = _BASE.read_text(encoding="utf-8")
    start = text.index('<div id="modal-root"')
    return text[start : text.index("<!-- inline help drawer", start)].replace("&times;", "x")


_HELPERS = """
globalThis.requestAnimationFrame = function (fn) { fn(); };
let _modalCloseHandler = null;
let _modalLastFocus = null;
let _modalDismissable = true;
let _modalInerted = [];
station = function (req) {
    if (req.url === '/api/whats-new') return NOTES === null ? { status: 500 } : { status: 200, body: NOTES };
    return { status: 200, body: { ok: true } };
};
function shown() {
    var root = document.getElementById('modal-root');
    if (root.hidden) return null;
    var step = document.getElementById('modal-step');
    return {
        title: document.getElementById('modal-title').textContent,
        step: step.hidden ? null : step.textContent,
        body: document.getElementById('modal-body').textContent,
        buttons: document.getElementById('modal-footer').children.map(function (b) { return b.textContent; }),
    };
}
async function press(label) {
    document.getElementById('modal-footer').children.find(function (b) { return b.textContent === label; }).click();
    await settle();
}
function urls() { return requests.map(function (r) { return r.method + ' ' + r.url; }); }
"""


def _run(steps: str, notes: dict[str, Any] | None = _NOTES) -> Any:
    source = "\n".join(
        [
            (_TESTS / "_fake_dom.js").read_text(encoding="utf-8"),
            f"parseHTML({json.dumps(_modal_markup())}, document.body);",
            (_WEB / "static" / "js" / "save-feedback.js").read_text(encoding="utf-8"),
            f"var NOTES = {json.dumps(notes)};",
            _HELPERS,
            base_functions("_lockModalBackground", "closeModal", "openModal"),
            base_functions("_fetchWhatsNew", "_dismissWhatsNew", "_openWelcome", "_openWhatsNew").replace(
                "function _fetchWhatsNew(", "async function _fetchWhatsNew("
            ),
            "async " + base_functions("openfollowShowWelcome"),
            "async " + base_functions("openfollowShowWhatsNew"),
            "var out = {};",
            "(async function () {",
            steps,
            "process.stdout.write(JSON.stringify(out));",
            "})();",
        ]
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


_WELCOME = {
    "title": "Welcome to OpenFollow 0.6.0",
    "step": "1 of 2",
    "body": "Cards",
    "buttons": ["Continue to What's new"],
}
_SECOND = {"title": "What's new in v0.6.0", "step": "2 of 2", "body": "Highlights", "buttons": ["Back", "Continue"]}


def test_an_update_opens_welcome_then_whats_new_and_back() -> None:
    out = _run(
        "openfollowShowWelcome(); await settle(); out.first = shown();"
        'await press("Continue to What\'s new"); out.second = shown();'
        "await press('Back'); out.back = shown();"
        "await press(\"Continue to What's new\"); await press('Continue'); out.closed = shown();"
        "out.urls = urls();"
    )
    assert out["first"] == _WELCOME
    assert out["second"] == _SECOND
    assert out["back"] == _WELCOME
    assert out["closed"] is None
    # One fetch serves both steps; leaving them marks the update seen.
    assert out["urls"].count("GET /api/whats-new") == 1
    assert "POST /api/whats-new/dismiss" in out["urls"]


def test_closing_the_welcome_step_marks_the_update_seen() -> None:
    """The close button, Escape and the backdrop all end in ``closeModal``."""
    out = _run(
        "openfollowShowWelcome(); await settle(); closeModal(); await settle();out.shown = shown(); out.urls = urls();"
    )
    assert out == {"shown": None, "urls": ["GET /api/whats-new", "POST /api/whats-new/dismiss"]}


def test_the_footer_link_opens_whats_new_alone() -> None:
    out = _run("openfollowShowWhatsNew(); await settle(); out.shown = shown();")
    assert out["shown"] == {
        "title": "What's new in v0.6.0",
        "step": None,
        "body": "Highlights",
        "buttons": ["Continue"],
    }


def test_a_step_counter_does_not_outlive_its_dialog() -> None:
    """A later dialog without a step must not keep "2 of 2" in its header."""
    out = _run(
        'openfollowShowWelcome(); await settle(); await press("Continue to What\'s new");'
        "openModal({ title: 'Other', bodyHTML: '<p>x</p>' }); out.shown = shown();"
    )
    assert out["shown"]["step"] is None


def test_notes_for_another_release_point_at_the_website_in_the_second_step() -> None:
    out = _run(
        'openfollowShowWelcome(); await settle(); await press("Continue to What\'s new"); out.shown = shown();',
        notes={**_NOTES, "matches": False, "html": ""},
    )
    assert out["shown"] == {
        "title": "Updated to v0.6.0",
        "step": "2 of 2",
        "body": "Find the full release notes and changes on openfollow.app/docs.",
        "buttons": ["Back", "Continue"],
    }


@pytest.mark.parametrize("opener", ["openfollowShowWelcome", "openfollowShowWhatsNew"])
def test_a_station_that_cannot_answer_opens_nothing(opener: str) -> None:
    out = _run(f"{opener}(); await settle(); out.shown = shown(); out.urls = urls();", notes=None)
    assert out == {"shown": None, "urls": ["GET /api/whats-new"]}
