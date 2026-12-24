# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The detection mask editor, run in node: what it holds follows a new picture orientation."""

from __future__ import annotations

import json
import re
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_TESTS = Path(__file__).parent
_TEMPLATE = _TESTS.parent / "openfollow" / "web" / "templates" / "partials" / "detection_mask_editor.tpl"
# ``stored`` and ``shown`` are the station's masks and the orientation its video pipeline runs in.
_HELPERS = """
var stored = [[0.125, 0.25], [0.625, 0.25], [0.625, 0.875]], shown = 'normal', stills = 0;
function none() { return ''; }
window.OpenFollow = { saveError: { show: none, clear: none, fromResponse: none } };
URL.createObjectURL = function() { return 'blob:' + (++stills); };
URL.revokeObjectURL = function() {};
globalThis.Image = function() {};
Object.defineProperty(Image.prototype, 'src', { set: function() { this.onload(); } });
station = function(req) {
    if (req.url !== '/api/video/snapshot/full') return { body: { masks: [{ name: 'Stage', vertices: stored }] } };
    return shown ? { headers: { 'X-Picture-Orientation': shown } } : { status: 503 };
};
function turned() { stored = stored.map(function(v) { return [1 - v[0], 1 - v[1]]; }); }
function saved(orientation) {
    document.body.dispatchEvent(makeEvent('picture-orientation-changed', { detail: { value: orientation } }));
}
function button(name) { return document.querySelector('[data-dme="' + name + '"]'); }
function outline() { var p = document.querySelector('polygon'); return p ? p.getAttribute('points') : null; }
function still() { return button('nofeed').hidden ? stills : null; }
function asked(url) { return requests.filter(function(r) { return r.url === url; }).length; }
async function wait() { timeouts.splice(0).forEach(function(fn) { fn(); }); await settle(); }
"""
_NORMAL = "160,180 800,180 800,630"
_TURNED = "1120,540 480,540 480,90"


def _run(steps: str) -> object:
    text = _TEMPLATE.read_text(encoding="utf-8")
    markup = re.sub(r"<style>.*?</style>|<script>.*?</script>", "", text, flags=re.S)
    script = re.search(r"<script>(.*?)</script>", text, re.S)
    assert script is not None
    source = "\n".join(
        [
            (_TESTS / "_fake_dom.js").read_text(encoding="utf-8"),
            _HELPERS,
            f"var load = function () {{ parseHTML({json.dumps(markup)}, document.body); {script.group(1)} }};",
            "var out = [];",
            f"(async function () {{ load(); await settle(); {steps}",
            "process.stdout.write(JSON.stringify(out)); })();",
        ]
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_turned_picture_brings_the_turned_masks_and_a_still_in_it() -> None:
    steps = (
        "out.push(outline(), still()); turned(); saved('rotate_180'); await settle(); out.push(outline(), still());"
        "await wait(); out.push(still()); shown = 'rotate_180'; await wait(); out.push(outline(), still());"
        "await wait(); out.push(stills);"
    )
    assert _run(steps) == [_NORMAL, 1, _TURNED, None, None, _TURNED, 2, 2]


def test_a_polygon_being_drawn_on_the_old_picture_is_dropped() -> None:
    steps = (
        "button('new').click(); out.push(button('cancel').classList.contains('dme-hidden'));"
        "saved('rotate_180'); await settle(); out.push(button('cancel').classList.contains('dme-hidden'));"
    )
    assert _run(steps) == [False, True]


def test_a_feed_that_does_not_come_back_is_asked_for_a_while_only() -> None:
    steps = (
        "shown = null; saved('rotate_180'); await settle(); for (var i = 0; i < 40; i++) await wait();"
        "out.push(asked('/api/video/snapshot/full'), still());"
        "shown = 'normal'; button('refresh').click(); await settle(); out.push(still());"
    )
    assert _run(steps) == [16, None, 2]


def test_an_editor_that_left_the_page_asks_for_nothing() -> None:
    steps = (
        "document.getElementById('detection-mask-editor').remove(); load(); await settle();"
        "var before = asked('/api/detection/masks'); saved('rotate_180'); await settle();"
        "out.push(asked('/api/detection/masks') - before);"
    )
    assert _run(steps) == [1]
