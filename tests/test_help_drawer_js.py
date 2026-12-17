# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The help drawer's script, run in node on the fake DOM: a doc with text per platform opens on the
station's, the Linux / macOS switch shows only when the fragment offers it, and a switch made in one
open never carries over to the next."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path
from typing import Any

import pytest

from openfollow.web import _md
from openfollow.web._md import render_help_doc
from tests._template_source import help_drawer_markup, help_drawer_script

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_TESTS = Path(__file__).parent
_DOC = "# Station\n\nShared.\n\n::: linux\nOn a Pi.\n:::\n\n::: macos\nOn a Mac.\n:::\n"

_PAGE = """
globalThis.requestAnimationFrame = function (fn) { fn(); };
parseHTML(MARKUP, document.body);
var drawer = document.getElementById('help-drawer');
var group = drawer.querySelector('.help-platform');
function radio(value) { return group.querySelector('input[value="' + value + '"]'); }
async function open(doc) {
    drawer.querySelector('[data-help-close]').click();
    document.body.appendChild(document.createElement('button')).setAttribute('data-help-open', doc);
    document.body.querySelectorAll('[data-help-open]').slice(-1)[0].click();
    await settle();
}
function pick(value) {
    var input = radio(value);
    group.querySelectorAll('input').forEach(function (i) { i.checked = i === input; });
    input.dispatchEvent(makeEvent('change'));
}
function seen() {
    var body = document.getElementById('help-drawer-body');
    return {
        switch: !group.hidden,
        checked: group.querySelectorAll('input').filter(function (i) { return i.checked; })
            .map(function (i) { return i.value; }),
        shown: body.querySelectorAll('.help-variant').filter(function (v) { return !v.hidden; })
            .map(function (v) { return v.dataset.platform; }),
        text: body.textContent,
    };
}
"""


def _fragment(monkeypatch: pytest.MonkeyPatch, *, switch: bool, platform: str, text: str = _DOC) -> str:
    monkeypatch.setattr(_md, "PLATFORM_SWITCH", switch)
    return render_help_doc(text, platform)


def _run(docs: dict[str, str], steps: str) -> Any:
    station = "station = function (req) { return { body: DOCS[req.url.split('/').pop().replace('.html', '')] }; };"
    source = "\n".join(
        [
            (_TESTS / "_fake_dom.js").read_text(encoding="utf-8"),
            f"var MARKUP = {json.dumps(help_drawer_markup())};",
            f"var DOCS = {json.dumps(docs)};",
            station,
            _PAGE,
            help_drawer_script(),
            "(async function () { var out = {};",
            steps,
            "process.stdout.write(JSON.stringify(out)); })()"
            ".catch(function (e) { console.error(e && e.stack || e); process.exit(1); });",
        ]
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("platform", ["linux", "macos"])
def test_the_drawer_opens_on_the_station_platform(monkeypatch, platform) -> None:
    docs = {"station": _fragment(monkeypatch, switch=True, platform=platform)}
    out = _run(docs, "await open('station'); out.seen = seen();")
    assert out["seen"]["switch"] is True
    assert out["seen"]["checked"] == [platform]
    assert out["seen"]["shown"] == [platform]


def test_the_switch_shows_the_other_platform(monkeypatch) -> None:
    docs = {"station": _fragment(monkeypatch, switch=True, platform="linux")}
    out = _run(docs, "await open('station'); pick('macos'); out.seen = seen();")
    assert out["seen"]["shown"] == ["macos"]
    assert "On a Mac." in out["seen"]["text"]
    assert "Shared." in out["seen"]["text"]


def test_a_switch_does_not_carry_over_to_the_next_open(monkeypatch) -> None:
    fragment = _fragment(monkeypatch, switch=True, platform="linux")
    docs = {"station": fragment, "other": fragment}
    out = _run(
        docs,
        "await open('station'); pick('macos');"
        "await open('station'); out.again = seen();"
        "pick('macos'); await open('other'); out.other = seen();",
    )
    for key in ("again", "other"):
        assert out[key]["checked"] == ["linux"]
        assert out[key]["shown"] == ["linux"]


def test_without_the_switch_only_the_station_text_shows(monkeypatch) -> None:
    docs = {"station": _fragment(monkeypatch, switch=False, platform="macos")}
    out = _run(docs, "await open('station'); out.seen = seen();")
    assert out["seen"]["switch"] is False
    assert out["seen"]["shown"] == ["macos"]


def test_a_doc_without_platform_text_has_no_switch(monkeypatch) -> None:
    docs = {
        "station": _fragment(monkeypatch, switch=True, platform="linux"),
        "grid": _fragment(monkeypatch, switch=True, platform="linux", text="# Grid\n\nOne text."),
    }
    out = _run(docs, "await open('station'); await open('grid'); out.seen = seen();")
    assert out["seen"]["switch"] is False
    assert out["seen"]["shown"] == []
