# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""``clock-report.js`` in node: when a page reports the browser's clock, and by how much it corrects it."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_SCRIPT = Path(__file__).parent.parent / "openfollow" / "web" / "static" / "js" / "clock-report.js"

_BROWSER = """
var clock = 0, roundTrip = 80, ok = true, down = false, posts = [], gets = 0, every = null, onShown = null;
var window = {
    document: { hidden: false, addEventListener: function (type, fn) { onShown = fn; } },
    performance: { now: function () { return clock; } },
    Date: { now: function () { return 1800000000000 + clock; } },
    setInterval: function (fn, ms) { every = { fn: fn, ms: ms }; },
    fetch: async function (url, opts) {
        if (url !== '/api/clock') throw new Error(url);
        if (down) throw new TypeError('Failed to fetch');
        if (opts.method === 'POST') { posts.push(JSON.parse(opts.body).now_ms); return { ok: true }; }
        gets += 1; clock += roundTrip; return { ok: ok };
    }
};
"""


def _run(before: str, after: str) -> Any:
    source = "\n".join(
        [
            _BROWSER,
            before,
            _SCRIPT.read_text(encoding="utf-8"),
            "function settle() { return new Promise(function (r) { setTimeout(r, 0); }); }",
            "(async function () { await settle();",
            after,
            "process.stdout.write(JSON.stringify({ posts: posts, gets: gets, every: every.ms })); })();",
        ]
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_page_reports_at_once_with_half_the_round_trip_added() -> None:
    assert _run("", "") == {"posts": [1_800_000_000_000 + 80 + 40], "gets": 1, "every": 60000}


@pytest.mark.parametrize("before", ["roundTrip = 2500;", "ok = false;", "down = true;"])
def test_a_slow_refused_or_unanswered_first_request_reports_nothing(before: str) -> None:
    assert _run(before, "")["posts"] == []


def test_a_hidden_page_asks_nothing_and_reports_once_shown() -> None:
    out = _run("window.document.hidden = true;", "every.fn(); await settle();")
    assert (out["gets"], out["posts"]) == (0, [])
    out = _run("window.document.hidden = true;", "window.document.hidden = false; onShown(); await settle();")
    assert len(out["posts"]) == 1


def test_an_open_page_keeps_reporting() -> None:
    assert len(_run("", "every.fn(); await settle();")["posts"]) == 2
