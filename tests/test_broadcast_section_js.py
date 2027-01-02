# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""What **Apply to all stations** posts (base.tpl), run in node."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_BASE = Path(__file__).parent.parent / "openfollow" / "web" / "templates" / "base.tpl"


def test_typed_values_are_posted_as_typed_and_checkboxes_as_booleans() -> None:
    template = _BASE.read_text(encoding="utf-8")
    start = template.index("function broadcastSection(")
    source = (
        """
        const window = {OpenFollow: {saveError: {clear() {}}, unchangedFields: () => 'width',
                                     fieldsSent: () => []}};
        class FormData { entries() { return [['width', '40'], ['depth', "5'6"], ['visible', 'on']]; } }
        const form = {querySelectorAll: () => [{name: 'visible'}, {name: 'origin_visible'}]};
        function fetch(url, options) {
            process.stdout.write(JSON.stringify({url, body: JSON.parse(options.body)}));
            return {then: () => ({catch() {}})};
        }
        """
        + template[start : template.index("// Disable Save/Broadcast buttons", start)]
        + "broadcastSection('grid', form);"
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        "url": "/api/config/grid/broadcast",
        "body": {"width": "40", "depth": "5'6", "visible": True, "origin_visible": False, "_unchanged": "width"},
    }


@pytest.mark.parametrize("edit", [True, False])
def test_an_edit_made_while_the_stations_answer_is_not_taken_as_saved(edit: bool) -> None:
    """The form stays open to edits for as long as an unreachable station takes to be given up. Without one it is
    drawn anew: a field changed elsewhere went to every station too."""
    template = _BASE.read_text(encoding="utf-8")
    start = template.index("function broadcastSection(")
    source = (
        """
        let width = '12', answer;
        const saved = [], drawn = [];
        const document = {getElementById: () => null};
        const htmx = {ajax: async (verb, path) => { drawn.push(`${verb} ${path}`); }};
        const window = {OpenFollow: {saveError: {clear() {}}, unchangedFields: () => '',
                                     fieldsSent: () => ({width}), fieldsSaved: (sent) => {
            saved.push(sent);
            return sent.width === width;
        }}};
        class FormData { entries() { return [['width', width]]; } }
        const form = {querySelectorAll: () => []};
        const showToast = () => {};
        const fetch = () => new Promise((done) => { answer = done; });
        """
        + template[start : template.index("// Disable Save/Broadcast buttons", start)]
        + """
        broadcastSection('grid', form);
        """
        + ("width = '15';" if edit else "")
        + """
        answer({ok: true, json: async () => ({peer_results: []})});
        setImmediate(() => process.stdout.write(JSON.stringify({saved, drawn})));
        """
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"saved": [{"width": "12"}], "drawn": [] if edit else ["GET /section/grid"]}
