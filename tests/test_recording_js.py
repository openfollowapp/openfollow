# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The browser clock time the Recording section's Start sends, run in node."""

from __future__ import annotations

import os
import re
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from datetime import datetime
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_TEMPLATE = Path(__file__).parents[1] / "openfollow" / "web" / "templates" / "partials" / "recording.tpl"
_NOW_MS = int(datetime.fromisoformat("2026-12-17T20:30:05.250+00:00").timestamp() * 1000)


def _started_at(zone: str) -> str:
    script = re.search(r"<script>(.*?)</script>", _TEMPLATE.read_text(encoding="utf-8"), re.S)
    assert script is not None
    source = "\n".join(
        [
            "var window = {};",
            "const RealDate = Date;",
            f"Date = class extends RealDate {{ constructor(...a) {{ super(...(a.length ? a : [{_NOW_MS}])); }} }};",
            script.group(1),
            "process.stdout.write(window.recordingStartedAt());",
        ]
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run(  # nosec B603
        [node, "-e", source], capture_output=True, text=True, timeout=10, env={**os.environ, "TZ": zone}
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize(
    ("zone", "expected"),
    [
        ("UTC", "2026-12-17T20:30:05.250+00:00"),
        ("Europe/Berlin", "2026-12-17T21:30:05.250+01:00"),
        ("America/Los_Angeles", "2026-12-17T12:30:05.250-08:00"),
        ("America/St_Johns", "2026-12-17T17:00:05.250-03:30"),
        ("Asia/Kolkata", "2026-12-18T02:00:05.250+05:30"),
    ],
)
def test_the_start_carries_the_browsers_clock_time_and_offset(zone: str, expected: str) -> None:
    started_at = _started_at(zone)
    assert started_at == expected
    assert datetime.fromisoformat(started_at).timestamp() * 1000 == _NOW_MS
