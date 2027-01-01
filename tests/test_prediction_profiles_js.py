# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold
"""Restore suggested values on the Movement form, in node on the fake DOM with base.tpl's own functions."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path
from typing import Any

import pytest
from bottle import template

from openfollow.configuration import AppConfig
from openfollow.web import server as _server_module  # noqa: F401 - registers the template path
from tests._template_source import base_functions

_TESTS = Path(__file__).parent

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")


def _run(steps: str) -> Any:
    cfg = AppConfig()
    cfg.marker.slow_prediction_ms, cfg.marker.fast_smoothing_ms, cfg.marker.fast_reversal = 900, 50, "glide"
    form = template("partials/movement", config=cfg)
    source = "\n".join(
        [
            (_TESTS / "_fake_dom.js").read_text(encoding="utf-8"),
            base_functions("refreshFormGate", "restorePredictionSuggestions"),
            f"document.body.innerHTML = {json.dumps(form)};",
            "var form = document.querySelector('form');",
            "form.elements = form.querySelectorAll('input, select');",
            "function field(name) { return form.querySelector('[name=\"' + name + '\"]'); }",
            "function save() { return form.querySelector('button.save-btn'); }",
            "function restore() { return form.querySelectorAll('button')"
            ".filter(function (b) { return b.textContent === 'Restore suggested values'; })[0]; }",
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


def test_restore_fills_every_profile_value_with_its_suggestion() -> None:
    out = _run(
        "eval(restore().getAttribute('onclick').replace(/this/g, 'restore()'));"
        " out.values = ['slow_prediction_ms', 'medium_return_ms', 'fast_smoothing_ms', 'fast_reversal']"
        ".map(function (n) { return field(n).value; });"
    )
    assert out == {"values": ["200", "150", "0", "ahead"]}


def test_restore_clears_a_refused_entry_and_opens_save_again() -> None:
    """A refused entry had closed Save; the suggestion that replaces it is valid."""
    out = _run(
        "var bad = field('slow_prediction_ms'); bad.value = '5000'; bad.setAttribute('aria-invalid', 'true');"
        " document.getElementById(bad.getAttribute('aria-describedby')).innerHTML ="
        " '<span class=\"field-error-msg\">Slow prediction must be a whole number of ms from 0 to 1000.</span>';"
        " refreshFormGate(form); out.before = save().disabled;"
        " eval(restore().getAttribute('onclick').replace(/this/g, 'restore()'));"
        " out.after = save().disabled; out.invalid = bad.getAttribute('aria-invalid');"
        " out.error = document.getElementById(bad.getAttribute('aria-describedby')).textContent;"
    )
    assert out == {"before": True, "after": False, "invalid": "false", "error": ""}
