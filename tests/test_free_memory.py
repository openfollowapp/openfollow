# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Memory the process freed goes back to the system."""

from __future__ import annotations

import contextlib
import ctypes
import logging
import queue
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from openfollow.runtime import free_memory
from openfollow.runtime.free_memory import FreeMemory, give_back_soon

pytestmark = pytest.mark.unit

_WAIT_S = 10.0


class _Steps:
    """The settling pause and the pass of a ``FreeMemory``, one step at a time."""

    def __init__(self) -> None:
        self.events: queue.Queue[str] = queue.Queue()
        self._go: queue.Queue[None] = queue.Queue()

    def sleep(self, seconds: float) -> None:
        self.events.put(f"settle {seconds}")
        with contextlib.suppress(queue.Empty):
            self._go.get(timeout=_WAIT_S)

    def trim(self, pad: int) -> int:
        self.events.put(f"trim {pad}")
        return 1

    def next(self) -> str:
        return self.events.get(timeout=_WAIT_S)

    def settled(self) -> None:
        self._go.put(None)


@pytest.fixture
def steps() -> _Steps:
    return _Steps()


def test_free_memory_is_returned_after_it_settled(steps: _Steps) -> None:
    memory = FreeMemory(steps.trim, settle_s=5.0, sleep=steps.sleep)
    memory.give_back_soon()
    assert steps.next() == "settle 5.0"
    assert steps.events.empty()
    steps.settled()
    assert steps.next() == "trim 0"


def test_calls_while_it_settles_share_one_more_pass(steps: _Steps) -> None:
    """What is freed during the pause may miss that pass, so one more follows, not one per call."""
    memory = FreeMemory(steps.trim, settle_s=5.0, sleep=steps.sleep)
    memory.give_back_soon()
    assert steps.next() == "settle 5.0"
    for _ in range(3):
        memory.give_back_soon()
    steps.settled()
    assert [steps.next(), steps.next()] == ["trim 0", "settle 5.0"]
    steps.settled()
    assert steps.next() == "trim 0"
    memory.give_back_soon()
    assert steps.next() == "settle 5.0"
    assert steps.events.empty()
    steps.settled()


def test_one_thread_serves_every_call(steps: _Steps) -> None:
    before = {t for t in threading.enumerate() if t.name == "FreeMemory"}
    memory = FreeMemory(steps.trim, sleep=steps.sleep)
    for _ in range(3):
        memory.give_back_soon()
    assert steps.next().startswith("settle")
    assert len({t for t in threading.enumerate() if t.name == "FreeMemory"} - before) == 1
    steps.settled()


def test_another_c_library_starts_no_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(free_memory.threading, "Thread", lambda **_kw: pytest.fail("a thread was started"))
    FreeMemory(None).give_back_soon()


def test_a_refused_thread_is_reported_and_tried_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, steps: _Steps
) -> None:
    memory = FreeMemory(steps.trim, sleep=steps.sleep)

    def _refused(_thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patched, caplog.at_level(logging.WARNING):
        patched.setattr(threading.Thread, "start", _refused)
        memory.give_back_soon()
    assert "Free memory is not returned" in caplog.text
    memory.give_back_soon()
    assert steps.next().startswith("settle")
    steps.settled()


@pytest.mark.parametrize("error", [OSError("no library"), TypeError("no name given")], ids=["refused", "no-name"])
def test_a_c_library_that_does_not_load_is_no_error(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def _cdll(_name: Any) -> Any:
        raise error

    monkeypatch.setattr(free_memory.ctypes, "CDLL", _cdll)
    assert free_memory._load_trim() is None


def test_malloc_trim_is_used_where_the_c_library_has_it(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Glibc:
        def malloc_trim(self, _pad: int) -> int:
            return 1

    class _Other:
        pass

    def _function(_pad: int) -> int:
        return 1

    glibc = _Glibc()
    glibc.malloc_trim = _function  # type: ignore[method-assign]
    monkeypatch.setattr(free_memory.ctypes, "CDLL", lambda _name: glibc)
    assert free_memory._load_trim() is _function
    monkeypatch.setattr(free_memory.ctypes, "CDLL", lambda _name: _Other())
    assert free_memory._load_trim() is None


def test_the_shared_one_is_asked(monkeypatch: pytest.MonkeyPatch, steps: _Steps) -> None:
    monkeypatch.setattr(free_memory, "_free_memory", FreeMemory(steps.trim, sleep=steps.sleep))
    give_back_soon()
    assert steps.next() == f"settle {free_memory.SETTLE_S}"
    steps.settled()


def _private_mb() -> float:
    for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
        if line.startswith("RssAnon"):
            return int(line.split()[1]) / 1024
    raise AssertionError("no RssAnon")


def test_glibc_returns_what_lies_below_a_piece_still_in_use() -> None:
    if sys.platform != "linux":
        pytest.skip("glibc's malloc_trim is the point")
    trim = free_memory._load_trim()
    if trim is None:
        pytest.skip("this C library has no malloc_trim")
    libc = ctypes.CDLL(None)
    libc.malloc.restype = ctypes.c_void_p
    libc.malloc.argtypes = [ctypes.c_size_t]
    libc.free.argtypes = [ctypes.c_void_p]
    size = 64 * 1024
    blocks = [libc.malloc(size) for _ in range(800)]
    for block in blocks:
        ctypes.memset(block, 1, size)
    for block in blocks[:-1]:
        libc.free(block)
    kept = _private_mb()
    trim(0)
    assert kept - _private_mb() > 30
    libc.free(blocks[-1])
