# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""A decimal comma in a number field goes in as a point, run in node."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_WEB = Path(__file__).parents[1] / "openfollow" / "web"

# ``execCommand`` inserts at the end and, like a browser, asks ``beforeinput`` first. What the script
# lets through is filtered as a browser with a decimal point filters it: a comma is dropped.
_HARNESS = """
var listeners = [], field = null;
function beforeinput(data, cancelable) {
    var evt = {target: field, data: data, cancelable: cancelable !== false, stopped: false,
        preventDefault: function () { evt.stopped = true; }};
    listeners.forEach(function (fn) { fn(evt); });
    return !evt.stopped;
}
function insert(data, cancelable) {
    if (beforeinput(data, cancelable)) field.value += field.type === 'number' ? data.replace(/,/g, '') : data;
}
var document = {
    addEventListener: function (name, fn) { if (name === 'beforeinput') listeners.push(fn); },
    execCommand: function (name, ui, text) { if (name === 'insertText') insert(text); return true; },
};
"""


def _typed(inserts: list[str | None], *, tag: str = "INPUT", kind: str = "number", cancelable: bool = True) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node")
    source = _HARNESS + (_WEB / "static" / "js" / "decimal-comma.js").read_text(encoding="utf-8")
    source += f"\nfield = {json.dumps({'tagName': tag, 'type': kind, 'value': ''})};\n"
    for data in inserts:
        call = f"insert({json.dumps(data)}, {json.dumps(cancelable)});" if data is not None else "beforeinput(null);"
        source += call + "\n"
    source += "process.stdout.write(field.value);"
    return subprocess.run([node, "-e", source], capture_output=True, text=True, check=True, timeout=10).stdout  # nosec B603


@pytest.mark.parametrize(
    ("inserts", "value"),
    [
        (["3", ",", "5"], "3.5"),
        (["-", "0", ",", "2", "5"], "-0.25"),
        (["3,5"], "3.5"),
        (["3", ".", "5"], "3.5"),
        (["1,234.5"], "1234.5"),
        (["1,234,567"], "1234567"),
        # A deletion carries no text.
        (["3", None, ",", "5"], "3.5"),
    ],
)
def test_a_comma_goes_into_a_number_field_as_a_point(inserts: list[str | None], value: str) -> None:
    assert _typed(inserts) == value


@pytest.mark.parametrize(("tag", "kind"), [("INPUT", "text"), ("TEXTAREA", "textarea")])
def test_a_text_field_keeps_its_comma(tag: str, kind: str) -> None:
    assert _typed(["a, b"], tag=tag, kind=kind) == "a, b"


def test_an_insertion_that_cannot_be_stopped_is_not_doubled() -> None:
    assert _typed(["3", ",", "5"], cancelable=False) == "35"


def test_every_page_loads_it() -> None:
    assert "/assets/js/decimal-comma.js" in (_WEB / "templates" / "base.tpl").read_text(encoding="utf-8")
