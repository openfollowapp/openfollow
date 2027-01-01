# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
"""One sender thread per OSC endpoint."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

import pytest

import openfollow.osc.lanes as lanes_module
from openfollow.osc.lanes import Endpoint, SendLanes

pytestmark = pytest.mark.unit

_A = ("192.0.2.10", 9000, "tcp", "slip", None)
_B = ("192.0.2.11", 9000, "tcp", "slip", None)


def _submit(lanes: SendLanes, endpoint: Endpoint, run: Callable[[], object], key: str | None = None) -> list[str]:
    """Hand over *run*; the reason lands in the returned list if it is dropped."""
    dropped: list[str] = []
    lanes.submit(endpoint, run, on_drop=dropped.append, key=key)
    return dropped


class _Busy:
    """A job that holds its lane until released."""

    def __init__(self, lanes: SendLanes, endpoint: Endpoint = _A) -> None:
        self._entered = threading.Event()
        self._release = threading.Event()
        _submit(lanes, endpoint, self._run)
        assert self._entered.wait(5.0)

    def _run(self) -> None:
        self._entered.set()
        self._release.wait(5.0)

    def release(self) -> None:
        self._release.set()


def test_an_endpoint_does_not_wait_for_a_busy_one() -> None:
    lanes = SendLanes("Test")
    busy = _Busy(lanes)
    done = threading.Event()
    _submit(lanes, _B, done.set)
    assert done.wait(5.0)
    busy.release()
    assert lanes.stop(5.0)


def test_messages_for_one_endpoint_keep_their_order() -> None:
    lanes = SendLanes("Test")
    busy = _Busy(lanes)
    sent: list[int] = []
    for n in range(20):
        _submit(lanes, _A, lambda n=n: sent.append(n))
    busy.release()
    assert lanes.stop(5.0, drain=True)
    assert sent == list(range(20))


def test_a_waiting_job_is_replaced_by_a_newer_one_with_its_key() -> None:
    lanes = SendLanes("Test")
    busy = _Busy(lanes)
    sent: list[str] = []
    _submit(lanes, _A, lambda: sent.append("old position"), key="row")
    _submit(lanes, _A, lambda: sent.append("cue"))
    _submit(lanes, _A, lambda: sent.append("new position"), key="row")
    _submit(lanes, _A, lambda: sent.append("other row"), key="other")
    busy.release()
    assert lanes.stop(5.0, drain=True)
    assert sent == ["new position", "cue", "other row"]


def test_a_key_is_free_again_once_its_job_was_sent() -> None:
    lanes = SendLanes("Test")
    sent: list[int] = []
    for n in range(3):
        done = threading.Event()
        _submit(lanes, _A, lambda n=n, done=done: (sent.append(n), done.set()), key="row")
        assert done.wait(5.0)
    assert lanes.stop(5.0)
    assert sent == [0, 1, 2]


def test_a_full_lane_drops_its_oldest_so_the_last_state_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lanes_module, "LANE_LIMIT", 2)
    lanes = SendLanes("Test")
    busy = _Busy(lanes)
    sent: list[str] = []
    first = _submit(lanes, _A, lambda: sent.append("on"))
    _submit(lanes, _A, lambda: sent.append("position"), key="row")
    assert first == []
    kept = _submit(lanes, _A, lambda: sent.append("off"))
    assert first == ["2 newer ones are waiting to be sent"]
    _submit(lanes, _A, lambda: sent.append("newer position"), key="row")
    busy.release()
    assert lanes.stop(5.0, drain=True)
    assert sent == ["newer position", "off"]
    assert kept == []


def test_a_dropped_job_frees_its_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lanes_module, "LANE_LIMIT", 1)
    lanes = SendLanes("Test")
    busy = _Busy(lanes)
    sent: list[str] = []
    position = _submit(lanes, _A, lambda: sent.append("position"), key="row")
    _submit(lanes, _A, lambda: sent.append("cue"))
    assert len(position) == 1
    _submit(lanes, _A, lambda: sent.append("newer position"), key="row")
    busy.release()
    assert lanes.stop(5.0, drain=True)
    assert sent == ["newer position"]


def test_a_replacement_that_is_dropped_reports_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lanes_module, "LANE_LIMIT", 1)
    lanes = SendLanes("Test")
    busy = _Busy(lanes)
    old = _submit(lanes, _A, lambda: None, key="row")
    new = _submit(lanes, _A, lambda: None, key="row")
    _submit(lanes, _A, lambda: None)
    busy.release()
    assert lanes.stop(5.0)
    assert (len(old), len(new)) == (0, 1)


def test_a_replaced_job_is_not_reported_as_dropped() -> None:
    lanes = SendLanes("Test")
    busy = _Busy(lanes)
    old = _submit(lanes, _A, lambda: None, key="row")
    _submit(lanes, _A, lambda: None, key="row")
    busy.release()
    assert lanes.stop(5.0, drain=True)
    assert old == []


def test_a_job_that_raises_does_not_end_the_lane(caplog: pytest.LogCaptureFixture) -> None:
    def _broken() -> None:
        raise ValueError("broken")

    lanes = SendLanes("Test")
    done = threading.Event()
    with caplog.at_level(logging.ERROR):
        _submit(lanes, _A, _broken)
        _submit(lanes, _A, done.set)
        assert done.wait(5.0)
    assert "OSC message to 192.0.2.10:9000 failed" in caplog.messages
    assert lanes.stop(5.0)


def test_an_idle_thread_ends_and_the_next_message_starts_another() -> None:
    lanes = SendLanes("Test", idle_s=0.01)
    threads: list[threading.Thread] = []
    for _ in range(2):
        done = threading.Event()
        _submit(lanes, _A, lambda done=done: (threads.append(threading.current_thread()), done.set()))
        assert done.wait(5.0)
        threads[-1].join(5.0)
        assert not threads[-1].is_alive()
    assert threads[0] is not threads[1]
    assert lanes.stop(0.0)


def test_a_stop_drops_what_waits_unless_told_to_drain() -> None:
    lanes = SendLanes("Test")
    busy = _Busy(lanes)
    sent: list[int] = []
    _submit(lanes, _A, lambda: sent.append(1))
    _submit(lanes, _A, lambda: sent.append(2), key="row")
    assert lanes.stop(0.0) is False
    busy.release()
    assert lanes.stop(5.0)
    assert sent == []
    assert _submit(lanes, _A, lambda: sent.append(3)) == []
    assert sent == []


def test_a_stop_waits_no_longer_than_told_for_a_send_under_way() -> None:
    lanes = SendLanes("Test")
    busy_a, busy_b = _Busy(lanes, _A), _Busy(lanes, _B)
    sent: list[int] = []
    _submit(lanes, _A, lambda: sent.append(1))
    assert lanes.stop(0.05, drain=True) is False
    busy_a.release()
    busy_b.release()
    assert lanes.stop(5.0)
    # Its time was up: a message sent this late would reach a service that is shut down.
    assert sent == []


def test_a_thread_that_cannot_start_leaves_no_lane_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    def _refuse(_thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    lanes = SendLanes("Test")
    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", _refuse)
        assert _submit(lanes, _A, lambda: None) == ["the sender thread could not start"]
    done = threading.Event()
    _submit(lanes, _A, done.set)
    assert done.wait(5.0)
    assert lanes.stop(5.0)
