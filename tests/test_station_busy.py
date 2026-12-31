# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The busy entry of a testing Pi (scripts/station_busy.py)."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import threading
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "station_busy.py"


class _Pi:
    def __init__(self, module: Any, home: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.module, self.file, self.capsys = module, home / ".openfollow-busy", capsys
        self.now = 1_000_000.0

    def run(self, *args: str) -> tuple[int, str]:
        status = self.module.main(list(args))
        return status, self.capsys.readouterr().out.strip()


@pytest.fixture
def pi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> _Pi:
    spec = importlib.util.spec_from_file_location("station_busy", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    pi = _Pi(module, tmp_path, capsys)
    monkeypatch.setattr(module, "BUSY_FILE", pi.file)
    monkeypatch.setattr(module, "time", type("Clock", (), {"time": staticmethod(lambda: pi.now)}))
    return pi


def test_a_pi_is_held_until_its_holder_lets_go(pi: _Pi) -> None:
    assert pi.run("show") == (0, "")
    assert pi.run("take", "a", "30", "a gate of main") == (0, "")
    pi.now += 125
    held = (3, "a gate of main, since 2 min, for 28 min at most")
    assert pi.run("take", "b", "30", "a station check") == held
    assert pi.run("show") == held
    assert pi.run("release", "b") == (0, "")
    assert pi.run("show") == held
    assert pi.run("release", "a") == (0, "")
    assert pi.run("take", "b", "30", "a station check") == (0, "")


def test_two_at_once_take_turns(pi: _Pi) -> None:
    with pi.file.open("a+", encoding="utf-8") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        second = threading.Thread(target=pi.module.main, args=(["take", "b", "30", "a station check"],), daemon=True)
        second.start()
        second.join(0.2)
        assert second.is_alive()
        assert pi.file.read_text(encoding="utf-8") == ""
    second.join(10)
    assert json.loads(pi.file.read_text(encoding="utf-8"))["id"] == "b"


def test_the_holder_extends_its_entry(pi: _Pi) -> None:
    pi.run("take", "a", "5", "a station check")
    pi.now += 240
    assert pi.run("take", "a", "5", "a station check") == (0, "")
    pi.now += 240
    assert pi.run("show") == (3, "a station check, since 8 min, for 1 min at most")


def test_an_entry_that_ran_out_is_taken_over(pi: _Pi) -> None:
    pi.run("take", "a", "5", "a station check")
    pi.now += 300
    assert pi.run("show") == (0, "")
    assert pi.run("take", "b", "5", "a gate of main") == (0, "")
    assert pi.run("release", "a") == (0, "")
    assert pi.run("show") == (3, "a gate of main, since 0 min, for 5 min at most")


def test_an_entry_survives_a_clock_set_back(pi: _Pi) -> None:
    pi.run("take", "a", "10", "a station check")
    pi.now -= 3600
    assert pi.run("take", "a", "10", "a station check") == (0, "")
    assert pi.run("take", "b", "10", "a gate of main") == (3, "a station check, since 0 min, for 10 min at most")


def test_an_entry_from_a_clock_far_ahead_blocks_nothing(pi: _Pi) -> None:
    pi.now += 365 * 86400
    pi.run("take", "a", "10", "a station check")
    pi.now -= 365 * 86400
    assert pi.run("take", "b", "10", "a gate of main") == (0, "")


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{",
        "null",
        "[]",
        "3",
        "{}",
        json.dumps({"id": "a", "who": "x", "since": 0}),
        json.dumps({"id": "a", "who": "x", "since": 0, "until": "abc"}),
        json.dumps({"id": None, "who": "x", "since": 0, "until": 2_000_000}),
        json.dumps({"id": "a", "who": None, "since": 0, "until": 2_000_000}),
    ],
)
def test_an_unreadable_entry_blocks_nothing(pi: _Pi, content: str) -> None:
    pi.file.write_text(content, encoding="utf-8")
    assert pi.run("show") == (0, "")
    assert pi.run("take", "b", "5", "a gate of main") == (0, "")
    assert json.loads(pi.file.read_text(encoding="utf-8"))["id"] == "b"


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["take"],
        ["take", "a", "5"],
        ["take", "a", "0", "x"],
        ["take", "a", "-5", "x"],
        ["take", "a", "1441", "x"],
        ["take", "a", "abc", "x"],
        ["release"],
        ["show", "a"],
        ["steal", "a"],
    ],
)
def test_usage(pi: _Pi, args: list[str]) -> None:
    assert pi.run(*args) == (2, "")
    assert not pi.file.exists()
