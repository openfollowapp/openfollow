# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""row-edits.js, run in node on the fake DOM: an unsaved OSC row outlives another row's save, and every
transmitter lists the destinations as they are now."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_TESTS = Path(__file__).parent
_SCRIPT = _TESTS.parent / "openfollow" / "web" / "static" / "js" / "row-edits.js"

_HELPERS = """
function bindings(rows, dests) {
    return '<div id="osc-bindings-section">' + rows.map(function (r) {
        return '<details class="osc-binding-row" data-row-id="' + r[0] + '"><summary>'
            + '<span class="osc-binding-target" data-destination-id="' + r[2] + '">old</span></summary>'
            + '<form class="osc-binding-form"><input name="name" value="' + r[1] + '">'
            + '<select name="destination_id"><option value="">(none)</option>' + dests.map(function (d) {
                return '<option value="' + d + '">' + d + '</option>';
            }).join('') + '</select></form></details>';
    }).join('') + '</div>';
}
function destinations(ids) {
    return '<div id="osc-destinations-section">' + ids.map(function (d) {
        return '<details class="osc-destination-row" data-row-id="' + d + '" data-option="' + d + ' now"'
            + ' data-target="udp ' + d + '"><form class="osc-destination-form"><input name="name" value="' + d + '">'
            + '</form></details>';
    }).join('') + '</div>';
}
document.body.innerHTML = '<div id="page"></div><span class="osc-binding-target">a path</span>';
var page = document.getElementById('page');
page.innerHTML = bindings([['a', 'A', 'eos'], ['b', 'B', '']], ['eos']) + destinations(['eos']);
function row(id) { return document.querySelector('[data-row-id="' + id + '"]'); }
function field(id, name) { return row(id).querySelector('[name="' + name + '"]'); }
function form(id) { return row(id).querySelector('form'); }
function edit(id, value) { field(id, 'name').value = value; field(id, 'name').dispatchEvent(makeEvent('input')); }
// What htmx does: beforeSwap on the old section, the swap, afterSwap on the new one.
function swap(id, html, elt, shouldSwap) {
    var old = document.getElementById(id), box = document.createElement('div');
    old.dispatchEvent(makeEvent('htmx:beforeSwap', {
        detail: {target: old, shouldSwap: shouldSwap !== false, requestConfig: {elt: elt}},
    }));
    if (shouldSwap === false) return;
    box.innerHTML = html;
    old.replaceWith(box.children[0]);
    var fresh = document.getElementById(id);
    fresh.dispatchEvent(makeEvent('htmx:afterSwap', {detail: {target: old}}));
}
function names() {
    return page.querySelectorAll('.osc-binding-row').map(function (r) { return r.querySelector('input').value; });
}
function options(id) { return field(id, 'destination_id').children.map(function (o) { return o.textContent; }); }
"""


def _run(steps: str) -> Any:
    source = "\n".join(
        [
            (_TESTS / "_fake_dom.js").read_text(encoding="utf-8"),
            _SCRIPT.read_text(encoding="utf-8"),
            _HELPERS,
            "var out = {};",
            steps,
            "process.stdout.write(JSON.stringify(out));",
        ]
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_an_unsaved_row_outlives_the_save_of_another() -> None:
    out = _run(
        "edit('a', 'typed'); edit('b', 'saved');"
        " swap('osc-bindings-section', bindings([['a', 'A', ''], ['b', 'stored', '']], []), form('b'));"
        " out.names = names();"
        " swap('osc-bindings-section', bindings([['a', 'stored too', ''], ['b', 'stored', '']], []), form('a'));"
        " out.after = names();"
    )
    assert out == {"names": ["typed", "stored"], "after": ["stored too", "stored"]}


def test_an_unsaved_row_follows_a_new_order_and_goes_when_deleted() -> None:
    out = _run(
        "edit('a', 'typed');"
        " swap('osc-bindings-section', bindings([['b', 'B', ''], ['a', 'A', '']], []), document.body);"
        " out.moved = names();"
        " swap('osc-bindings-section', bindings([['b', 'B', '']], []), document.body); out.gone = names();"
    )
    assert out == {"moved": ["B", "typed"], "gone": ["B"]}


def test_a_refused_change_leaves_every_row_where_it_is() -> None:
    out = _run("edit('a', 'typed'); swap('osc-bindings-section', '', form('b'), false); out.names = names();")
    assert out == {"names": ["typed", "B"]}


def test_the_field_being_typed_in_keeps_the_focus() -> None:
    out = _run(
        "field('a', 'name').focus(); edit('a', 'typed');"
        " swap('osc-bindings-section', bindings([['a', 'A', ''], ['b', 'B', '']], []), form('b'));"
        " out.focused = document.activeElement === field('a', 'name');"
    )
    assert out == {"focused": True}


@pytest.mark.parametrize(
    ("before", "caret"),
    [
        ("/ab", ["/abc ", 3]),
        ("/abc ", ["/abc ", 5]),
        ("/abc [x", ["editor", 2]),
        ("/abc [x] 1", [" 1", 2]),
        ("/abc [x] 1 and more", ["editor", 3]),
    ],
    ids=["in text", "before a placeholder", "in a placeholder", "at the end", "text gone"],
)
def test_the_caret_stays_where_it_was_in_a_message_being_typed(before: str, caret: list[Any]) -> None:
    """The editor draws its content anew when it leaves the page, so no node of it can carry the caret."""
    out = _run(
        "var editor = document.createElement('div'), pill = document.createElement('span');"
        " function draw() {"
        "     editor.innerHTML = ''; pill = document.createElement('span'); pill.textContent = '[x]';"
        "     [document.createTextNode('/abc '), pill, document.createTextNode(' 1')]"
        "         .forEach(function (n) { editor.appendChild(n); }); }"
        " draw(); editor.isContentEditable = true; form('a').appendChild(editor); editor.focus(); edit('a', 'typed');"
        " editor.focus(); editor.addEventListener('blur', draw);"
        " window.getSelection = function () { return {focusNode: editor, focusOffset: 0, collapse: function (n, i) {"
        "     out.caret = [n === editor ? 'editor' : n.parentNode === editor ? n.textContent : 'gone', i]; }}; };"
        " document.createRange = function () { return {selectNodeContents: function () {}, setEnd: function () {},"
        f"     toString: function () {{ return {json.dumps(before)}; }}}}; }};"
        " swap('osc-bindings-section', bindings([['a', 'A', ''], ['b', 'B', '']], []), form('b'));"
    )
    assert out == {"caret": caret}


def test_a_caret_at_the_start_stays_before_a_placeholder() -> None:
    out = _run(
        "var editor = document.createElement('div'), pill = document.createElement('span'); pill.textContent = '[x]';"
        " editor.appendChild(pill); editor.isContentEditable = true; form('a').appendChild(editor);"
        " edit('a', 'typed'); editor.focus();"
        " window.getSelection = function () { return {focusNode: editor, focusOffset: 0,"
        "     collapse: function (n, i) { out.caret = [n === editor, i]; }}; };"
        " document.createRange = function () { return {selectNodeContents: function () {}, setEnd: function () {},"
        "     toString: function () { return ''; }}; };"
        " swap('osc-bindings-section', bindings([['a', 'A', ''], ['b', 'B', '']], []), form('b'));"
    )
    assert out == {"caret": [True, 0]}


def test_a_row_saved_while_another_answer_is_due_shows_as_saved() -> None:
    """The first answer replaces the list the second request was to swap."""
    out = _run(
        "function ask(elt) {"
        "     var r = {target: document.getElementById('osc-bindings-section'), xhr: {readyState: 1}};"
        "     elt.dispatchEvent(makeEvent('htmx:beforeRequest', {detail: r})); return r; }"
        " edit('a', 'first'); edit('b', 'second'); var formB = form('b'), a = ask(form('a')), b = ask(formB);"
        " a.xhr.readyState = 4;"
        " swap('osc-bindings-section', bindings([['a', 'first', ''], ['b', 'B', '']], []), form('a'));"
        " out.held = names(); out.target = b.target === document.getElementById('osc-bindings-section');"
        " swap('osc-bindings-section', bindings([['a', 'first', ''], ['b', 'stored', '']], []), formB);"
        " out.last = names();"
    )
    assert out == {"held": ["first", "second"], "target": True, "last": ["first", "stored"]}


def test_an_unsaved_row_takes_the_destinations_its_list_came_with() -> None:
    out = _run(
        "edit('a', 'typed'); field('a', 'destination_id').value = 'eos';"
        " swap('osc-bindings-section', bindings([['a', 'A', ''], ['b', 'B', '']], ['eos', 'ma']), form('b'));"
        " out.options = options('a'); out.chosen = field('a', 'destination_id').value;"
    )
    assert out == {"options": ["(none)", "eos", "ma"], "chosen": "eos"}


def test_a_changed_destination_list_shows_in_every_transmitter() -> None:
    out = _run(
        "field('a', 'destination_id').value = 'eos';"
        " swap('osc-destinations-section', destinations(['eos', 'ma']), document.body);"
        " out.options = options('a'); out.chosen = field('a', 'destination_id').value;"
        " out.targets = document.querySelectorAll('.osc-binding-target').map(function (e) { return e.textContent; });"
    )
    assert out == {
        "options": ["(none)", "eos now", "ma now"],
        "chosen": "eos",
        "targets": ["udp eos", "(no destination)", "a path"],
    }


def test_a_deleted_destination_stays_the_choice_and_reads_missing() -> None:
    out = _run(
        "field('a', 'destination_id').value = 'eos';"
        " swap('osc-destinations-section', destinations(['ma']), document.body);"
        " out.options = options('a'); out.chosen = field('a', 'destination_id').value;"
        " out.disabled = field('a', 'destination_id').children[1].disabled;"
    )
    assert out == {"options": ["(none)", "(missing destination)", "ma now"], "chosen": "eos", "disabled": True}


def test_an_unsaved_destination_outlives_the_save_of_another() -> None:
    out = _run(
        "swap('osc-destinations-section', destinations(['eos', 'ma']), document.body);"
        " edit('eos', 'typed'); swap('osc-destinations-section', destinations(['eos', 'ma']), form('ma'));"
        " out.name = field('eos', 'name').value;"
    )
    assert out == {"name": "typed"}
