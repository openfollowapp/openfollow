# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The test Pi's serial command tool against a pseudo terminal."""

from __future__ import annotations

import importlib.util
import os
import pty
import threading
import tty
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "hw_validation" / "test_pi" / "pico_command.py"


@pytest.fixture
def tool() -> Any:
    spec = importlib.util.spec_from_file_location("test_pi_pico_command", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def pico_port() -> Iterator[str]:
    """A Pico that knows ``status``, refuses ``bogus``, is late for ``slow`` and ignores everything else."""
    master, slave = pty.openpty()
    tty.setraw(slave)
    held: list[bytes] = []
    answers = {b"status": b"ok device=mouse3d\n", b"bogus": b"error unknown command\n"}

    def serve() -> None:
        line = b""
        while True:
            char = os.read(master, 1)
            if char != b"\n":
                line += char
                continue
            if line == b"stop":
                return
            tag, _, command = line.partition(b" ")
            if command in answers:
                os.write(master, held.pop() if held else b"")
                os.write(master, b"\0" + tag + b" " + answers[command])
            elif command == b"slow":  # answered only once the next command is in
                held.append(tag + b" ok slow\n")
            line = b""

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield os.ttyname(slave)
    os.write(slave, b"\nstop\n")
    thread.join(5)
    os.close(slave)
    os.close(master)


@pytest.mark.parametrize(
    ("commands", "status", "output"),
    [
        (["status"], 0, "status: ok device=mouse3d\n"),
        (["status", "wait 1", "status"], 0, "status: ok device=mouse3d\n" * 2),
        (["bogus", "status"], 1, "bogus: error unknown command\nstatus: ok device=mouse3d\n"),
    ],
)
def test_prints_each_reply(
    tool: Any,
    pico_port: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    commands: list[str],
    status: int,
    output: str,
) -> None:
    monkeypatch.setattr(tool, "PORTS", {"1": pico_port})
    monkeypatch.setattr(tool.sys, "argv", ["pico_command.py", "1", *commands])
    assert tool.main() == status
    assert capsys.readouterr().out == output


def test_a_silent_pico_times_out(tool: Any, pico_port: str) -> None:
    pico = tool.Pico(pico_port)
    with pytest.raises(TimeoutError):
        pico.send("silence", timeout=0.05)
    pico.close()


def test_a_late_reply_is_not_taken_for_the_next_one(tool: Any, pico_port: str) -> None:
    pico = tool.Pico(pico_port)
    with pytest.raises(TimeoutError):
        pico.send("slow", timeout=0.05)
    with pytest.raises(TimeoutError):
        pico.send("silence", timeout=0.05)
    assert pico.send("bogus") == "error unknown command"
    assert pico.send("status") == "ok device=mouse3d"
    pico.close()


@pytest.mark.parametrize("arguments", [[], ["1"], ["3", "status"]])
def test_usage(tool: Any, monkeypatch: pytest.MonkeyPatch, arguments: list[str]) -> None:
    monkeypatch.setattr(tool.sys, "argv", ["pico_command.py", *arguments])
    assert tool.main() == 2
