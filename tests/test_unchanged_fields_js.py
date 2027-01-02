# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""unchanged-fields.js, run in node on the fake DOM: a section save names the fields that still show what
the page was loaded with, and nothing it cannot be sure of."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_TESTS = Path(__file__).parent
_SCRIPT = _TESTS.parent / "openfollow" / "web" / "static" / "js" / "unchanged-fields.js"

_FORM = (
    '<form id="form">'
    '<input type="hidden" name="_units" value="metric">'
    '<input type="number" name="width" value="10">'
    '<input type="checkbox" name="visible" checked>'
    '<input type="checkbox" name="origin_visible">'
    '<select name="kind"><option value="a">A</option><option value="b" selected>B</option></select>'
    '<select name="late" data-was="eth0"><option value="eth0">eth0</option><option value="eth1">eth1</option></select>'
    '<input type="radio" name="state" value="off" checked><input type="radio" name="state" value="on">'
    '<input type="hidden" name="color" value="#ffffff" data-was="#ffffff">'
    '<input type="hidden" name="marker" value="1">'
    '<div data-save-together="source"><input name="channel" value="1"></div>'
    '<div data-save-together="source"><input name="number" value="7"></div>'
    "</form>"
)
_ALL = ["width", "visible", "origin_visible", "kind", "late", "state", "color", "channel", "number"]


def _run(steps: str, form: str = _FORM) -> Any:
    source = "\n".join(
        [
            (_TESTS / "_fake_dom.js").read_text(encoding="utf-8"),
            f"parseHTML({json.dumps(form)}, document.body);",
            """
            var form = document.getElementById('form'), out = {};
            function field(name) { return form.querySelector('[name="' + name + '"]'); }
            function named() { return window.OpenFollow.unchangedFields(form).split(',').filter(Boolean); }
            function request(elt, verb, path) {
                var config = { elt: elt, verb: verb, path: path, parameters: {} };
                elt.dispatchEvent(makeEvent('htmx:configRequest', { detail: config }));
                return config;
            }
            """,
            _SCRIPT.read_text(encoding="utf-8"),
            steps,
            "process.stdout.write(JSON.stringify(out));",
        ]
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_an_untouched_form_names_every_field_it_can_speak_for() -> None:
    """A hidden input without a mark is sent: its value is its own attribute, so nobody can tell."""
    assert _run("out = named();") == _ALL


@pytest.mark.parametrize(
    ("edit", "changed"),
    [
        ("field('width').value = '12';", {"width"}),
        ("field('visible').checked = false;", {"visible"}),
        ("field('origin_visible').checked = true;", {"origin_visible"}),
        ("field('kind').value = 'a';", {"kind"}),
        ("field('late').value = 'eth1';", {"late"}),
        ("field('color').value = '#000000';", {"color"}),
        (
            "form.querySelectorAll('[name=\"state\"]').forEach(function (r, i) { r.checked = i === 1; });",
            {"state"},
        ),
        ("field('number').value = '8';", {"channel", "number"}),
        ("field('width').setAttribute('data-changed', '');", {"width"}),
    ],
    ids=["text", "unticked", "ticked", "select", "select loaded later", "hidden", "radio", "together", "filled in"],
)
def test_a_changed_field_is_not_named(edit: str, changed: set[str]) -> None:
    assert _run(edit + "out = named();") == [name for name in _ALL if name not in changed]


def test_a_value_typed_back_is_unchanged() -> None:
    assert "width" in _run("field('width').value = '12'; field('width').value = '10'; out = named();")


def test_a_select_whose_stored_value_has_no_option_is_sent() -> None:
    form = '<form id="form"><select name="kind"><option value="a">A</option></select></form>'
    assert _run("out = named();", form) == []


@pytest.mark.parametrize(
    ("verb", "path", "named"),
    [("post", "/section/grid", True), ("get", "/section/grid", False), ("post", "/login", False)],
)
def test_only_a_section_save_carries_the_names(verb: str, path: str, named: bool) -> None:
    out = _run(f"out = request(form, '{verb}', '{path}').parameters;")
    assert ("_unchanged" in out) is named


def test_a_request_of_a_button_in_the_form_carries_no_names() -> None:
    out = _run(
        "out = request(document.getElementById('b'), 'post', '/section/grid').parameters;",
        '<form id="form"><button id="b">Test</button></form>',
    )
    assert out == {}


@pytest.mark.parametrize("error", [False, True])
def test_after_a_save_the_fields_are_compared_with_what_was_saved(error: bool) -> None:
    """A control that belongs to the form from elsewhere on the page outlives the answer: ticked, saved and
    ticked back is a change again."""
    out = _run(
        f"""
        field('origin_visible').checked = true;
        field('kind').value = 'a';
        field('width').value = '12';
        field('color').value = '#000000';
        var config = request(form, 'post', '/section/grid');
        form.dispatchEvent(makeEvent('htmx:beforeSwap', {{
            detail: {{ isError: {json.dumps(error)}, requestConfig: config }},
        }}));
        out.saved = named();
        field('origin_visible').checked = false;
        field('kind').value = 'b';
        field('width').value = '10';
        field('color').value = '#ffffff';
        out.back = named();
        """
    )
    touched = {"origin_visible", "kind", "width", "color"}
    assert touched.isdisjoint(out["saved"]) is error
    assert touched.isdisjoint(out["back"]) is not error


def test_an_edit_made_while_the_save_is_under_way_stays_an_edit() -> None:
    """The answer stores what was sent, not what the form shows by then."""
    out = _run(
        """
        field('width').value = '12';
        field('kind').value = 'a';
        field('color').value = '#000000';
        field('visible').checked = false;
        var sent = window.OpenFollow.fieldsSent(form);
        field('width').value = '15';
        field('kind').value = 'b';
        field('color').value = '#ffffff';
        field('visible').checked = true;
        out.asSent = window.OpenFollow.fieldsSaved(sent);
        out.named = named();
        out.shown = [field('width').value, field('kind').value, field('color').value, field('visible').checked];
        """
    )
    assert {"width", "kind", "color", "visible"}.isdisjoint(out["named"])
    assert out["asSent"] is False
    assert out["shown"] == ["15", "b", "#ffffff", True]


@pytest.mark.parametrize("picked", [True, False])
def test_a_pick_from_options_loaded_again_is_a_change_whatever_the_page_was_loaded_with(picked: bool) -> None:
    """Scan showed what another browser stored since; the operator picks the earlier one back."""
    out = _run(
        "field('late').value = 'eth1'; field('late').value = 'eth0';"
        + ("field('late').dispatchEvent(makeEvent('change', { bubbles: true }));" if picked else "")
        + "out.before = named(); var sent = window.OpenFollow.fieldsSent(form);"
        + "out.asSent = window.OpenFollow.fieldsSaved(sent); out.saved = named();"
    )
    assert ("late" in out["before"]) is not picked
    assert "late" in out["saved"]
    assert out["asSent"] is True
