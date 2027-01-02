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


def _run(steps: str, helpers: str = _HELPERS) -> object:
    text = _TEMPLATE.read_text(encoding="utf-8")
    markup = re.sub(r"<style>.*?</style>|<script>.*?</script>", "", text, flags=re.S)
    script = re.search(r"<script>(.*?)</script>", text, re.S)
    assert script is not None
    source = "\n".join(
        [
            (_TESTS / "_fake_dom.js").read_text(encoding="utf-8"),
            helpers,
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


# A station with three masks that names them by id, as ``/api/detection/masks`` does.
_LIST = """
var list = ['a', 'b', 'c'].map(function(id, n) {
    var x = n / 4;
    return { id: id, name: id.toUpperCase(), enabled: true,
             vertices: [[x, 0], [x + 0.125, 0], [x + 0.125, 0.5], [x, 0.5]] };
});
var single = station, toldError = [];
window.OpenFollow.saveError.show = function(box, info) { toldError.push(info); };
window.OpenFollow.saveError.fromResponse = function(r) { return r.json().then(function(b) { return b.error; }); };
station = function(req) {
    var m = /^\\/api\\/detection\\/masks\\/-?\\d+\\?id=(\\w+)$/.exec(req.url);
    if (req.url === '/api/detection/masks') return { body: { masks: JSON.parse(JSON.stringify(list)) } };
    if (!m) return single(req);
    var at = list.findIndex(function(k) { return k.id === m[1]; });
    if (at < 0) return { status: 404, body: { error: 'gone' } };
    if (req.method === 'DELETE') list.splice(at, 1);
    else Object.assign(list[at], JSON.parse(JSON.stringify(req.body)));
    return { body: { success: true } };
};
svgReady = function() {
    var svg = document.querySelector('#dme-svg');
    svg.getScreenCTM = function() { return { inverse: function() { return null; } }; };
    svg.createSVGPoint = function() {
        return { x: 0, y: 0, matrixTransform: function() { return { x: this.x, y: this.y }; } };
    };
};
var winListeners = {};
window.addEventListener = function(t, f) { winListeners[t] = f; };
window.removeEventListener = function(t) { delete winListeners[t]; };
function rows() { return Array.prototype.slice.call(document.querySelectorAll('.dme-row')); }
function nameBox(i) { return rows()[i].querySelectorAll('input')[1]; }
function corner(i) { return document.querySelectorAll('circle')[i]; }
function names() { return list.map(function(k) { return k.name; }); }
"""


def _list_editor(steps: str) -> object:
    return _run("svgReady(); " + steps, helpers=_HELPERS + _LIST)


def test_a_change_lands_on_its_mask_after_one_before_it_was_deleted_elsewhere() -> None:
    steps = (
        "list.shift(); nameBox(1).value = 'Stage'; nameBox(1).dispatchEvent(makeEvent('blur')); await settle();"
        "out.push(names()); rows()[2].querySelector('button').click(); await settle(); out.push(names());"
        "out.push(rows().length);"
    )
    assert _list_editor(steps) == [["Stage", "C"], ["Stage"], 1]


def test_a_mask_deleted_elsewhere_says_so_and_leaves_the_list() -> None:
    steps = (
        "list.shift(); nameBox(0).value = 'Stage'; nameBox(0).dispatchEvent(makeEvent('blur')); await settle();"
        "out.push(names(), toldError, rows().length);"
    )
    assert _list_editor(steps) == [["B", "C"], ["gone"], 2]


@pytest.mark.parametrize(("mouse_button", "moved"), [(0, True), (2, False)])
def test_only_the_main_button_drags_a_corner(mouse_button: int, moved: bool) -> None:
    steps = (
        "nameBox(0).dispatchEvent(makeEvent('focus')); await settle();"
        f"corner(1).dispatchEvent(makeEvent('pointerdown', {{ button: {mouse_button} }}));"
        "if (winListeners.pointermove) {"
        " winListeners.pointermove({ clientX: 320, clientY: 180 }); winListeners.pointerup({}); }"
        "await settle(); out.push(list[0].vertices[1]);"
    )
    assert _list_editor(steps) == [[0.25, 0.25] if moved else [0.125, 0]]


def test_a_right_click_removes_one_corner_and_moves_none() -> None:
    steps = (
        "nameBox(0).dispatchEvent(makeEvent('focus')); await settle(); var c = corner(1);"
        "c.dispatchEvent(makeEvent('pointerdown', { button: 2 })); c.dispatchEvent(makeEvent('contextmenu'));"
        "if (winListeners.pointermove) winListeners.pointermove({ clientX: 320, clientY: 180 });"
        "await settle(); out.push(list[0].vertices);"
    )
    assert _list_editor(steps) == [[[0, 0], [0.125, 0.5], [0, 0.5]]]


def test_a_new_mask_is_chosen_wherever_the_station_lists_it() -> None:
    steps = (
        "var before = station; station = function(req) {"
        " if (req.method !== 'POST') return before(req);"
        " list.shift(); list.push(Object.assign({ id: 'd' }, req.body)); return { body: { index: 2, id: 'd' } }; };"
        "button('new').click();"
        "[[0, 0], [640, 0], [640, 360]].forEach(function(p) {"
        " document.querySelector('#dme-svg').dispatchEvent(makeEvent('click', { clientX: p[0], clientY: p[1] })); });"
        "button('finish').click(); await settle();"
        "out.push(rows().map(function(r) { return r.classList.contains('dme-selected'); }));"
    )
    assert _list_editor(steps) == [[False, False, True]]


_TWO = """
var two = [{ id: 'a', name: 'Stage', vertices: stored }, { id: 'b', name: 'Pit', vertices: stored }];
station = function(req) { return { body: req.url === '/api/detection/masks' ? { masks: two } : {} }; };
function names() { return document.querySelectorAll('.dme-row').map(function(li) { return li.childNodes[1]; }); }
function marked() {
    return document.querySelectorAll('.dme-row').map(function(li) { return li.classList.contains('dme-selected'); });
}
"""


def test_a_mask_s_name_keeps_the_focus_and_is_stored_when_it_is_left() -> None:
    steps = (
        "var name = names()[1]; name.focus();"
        "out.push(document.activeElement === name, names()[1] === name, marked(), button('delete').disabled);"
        "name.value = 'Orchestra'; name.dispatchEvent(makeEvent('input')); names()[0].focus(); await settle();"
        "out.push(marked());"
        "out.push(requests.filter(function(r) { return r.method === 'PUT'; })"
        ".map(function(r) { return [r.url, r.body]; }));"
    )
    assert _run(steps, _HELPERS + _TWO) == [
        True,
        True,
        [False, True],
        False,
        [True, False],
        [["/api/detection/masks/1?id=b", {"name": "Orchestra"}]],
    ]
