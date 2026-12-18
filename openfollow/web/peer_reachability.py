# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Whether each discovered station's web UI answers this one, for the Station Network rows."""

from __future__ import annotations

import contextlib
import functools
import http.client
import socket
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from openfollow.web.discovery import PeerInfo

ANSWERS = "answers"
CHECKING = "checking"
NOT_ANSWERING = "not_answering"
NOT_CHECKED = "not_checked"
NOT_HEARD = "not_heard"

PROBE_EVERY_S = 5.0
# The list's polls arrive one period apart give or take request latency, so a check is due a little early.
DUE_SLACK_S = 0.5
PROBE_TIMEOUT_S = 2.0
# A result older than this is from before the list was last in view, so it is checked again first.
RESULT_STALE_S = 15.0
# Checks running at once; a station past it is checked on a later poll.
MAX_IN_FLIGHT = 16
# A file every station serves without a login and without rendering a page: the check costs it nothing.
PROBE_PATH = "/assets/icon.svg"


@dataclass(frozen=True)
class Probe:
    """One request to a station's web UI: whether it answered, how fast, and what went wrong if not."""

    answered: bool
    ms: float = 0.0
    error: str = ""


@dataclass(frozen=True)
class PeerRow:
    """One other station's row: its last beacon, its state, the text beside it, its version if not ours."""

    peer: PeerInfo
    state: str
    detail: str
    other_version: str = ""


def _short_error(exc: object) -> str:
    """``[Errno 61] Connection refused`` as ``Connection refused``: one line, no errno."""
    text = str(exc) or type(exc).__name__
    if "] " in text:
        text = text.split("] ", 1)[1]
    return text.split("\n", 1)[0][:120]


def _cut(conn: http.client.HTTPConnection, expired: threading.Event) -> None:
    expired.set()
    sock = conn.sock  # read once: the caller's close() may clear it meanwhile
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)


def probe(ip: str, port: int, timeout_s: float = PROBE_TIMEOUT_S) -> Probe:
    """One HEAD of ``PROBE_PATH`` over plain HTTP, so no proxy and no redirect followed, ended after *timeout_s*
    however slowly the station answers; any answer below 500 counts."""
    conn = http.client.HTTPConnection(ip, port, timeout=timeout_s)
    expired = threading.Event()
    deadline = threading.Timer(timeout_s, _cut, (conn, expired))
    deadline.daemon = True
    started = time.monotonic()
    deadline.start()
    no_answer = Probe(False, error=f"No answer in {timeout_s:g} s")
    try:
        conn.connect()
        # Past the deadline before the socket existed, the timer had nothing to cut.
        if expired.is_set():
            return no_answer
        conn.request("HEAD", PROBE_PATH)
        status = conn.getresponse().status
    except (OSError, http.client.HTTPException) as exc:
        if expired.is_set() or isinstance(exc, TimeoutError):
            return no_answer
        return Probe(False, error=_short_error(exc))
    finally:
        deadline.cancel()
        conn.close()
    ms = (time.monotonic() - started) * 1000.0
    if status >= 500:
        return Probe(False, ms, f"HTTP {status}")
    return Probe(True, ms)


def _since(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"for {int(seconds)} s"
    return f"for {int(seconds // 60)} min"


def _spawn(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True, name="PeerProbe").start()


class PeerReachability:
    """Checks each heard station's web UI in the background while its rows are asked for.

    ``refusal(ip, port)`` returns why a station may not be checked (an address or port outside what a
    station may dial), or ``""``. Thread-safe: the web threads read, the probe threads write.
    """

    def __init__(
        self,
        refusal: Callable[[str, int], str],
        *,
        check: Callable[[str, int], Probe] = probe,
        spawn: Callable[[Callable[[], None]], None] = _spawn,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self._refusal = refusal
        self._check = check
        self._spawn = spawn
        self._clock = clock
        self._wall = wall
        self._lock = threading.Lock()
        self._heard: set[str] = set()
        self._results: dict[str, tuple[Probe, float]] = {}
        self._in_flight: set[str] = set()

    def rows(self, peers: Iterable[PeerInfo], departed: Iterable[PeerInfo], local_version: str) -> list[PeerRow]:
        """The rows for the stations heard now, then those no longer heard; starts the checks that are due."""
        now, wall = self._clock(), self._wall()
        heard = {peer.address: peer for peer in peers}
        candidates: list[tuple[float, PeerInfo]] = []
        rows: list[PeerRow] = []
        with self._lock:
            # A station that left loses its answer: heard again, it is checked again first.
            self._heard = set(heard)
            self._results = {key: result for key, result in self._results.items() if key in heard}
            for key, peer in heard.items():
                refusal = self._refusal(peer.ip, peer.web_port)
                if refusal:
                    rows.append(self._row(peer, NOT_CHECKED, refusal, local_version))
                    continue
                result = self._results.get(key)
                age = now - result[1] if result is not None else None
                if key not in self._in_flight and (age is None or age >= PROBE_EVERY_S - DUE_SLACK_S):
                    candidates.append((result[1] if result is not None else float("-inf"), peer))
                if result is None or age is None or age > RESULT_STALE_S:
                    rows.append(self._row(peer, CHECKING, "Checking", local_version))
                elif result[0].answered:
                    rows.append(self._row(peer, ANSWERS, f"Answers in {max(1, round(result[0].ms))} ms", local_version))
                else:
                    rows.append(self._row(peer, NOT_ANSWERING, result[0].error, local_version))
            # The longest unchecked first, so past MAX_IN_FLIGHT every station still gets its turn.
            candidates.sort(key=lambda item: item[0])
            due = [peer for _, peer in candidates[: max(0, MAX_IN_FLIGHT - len(self._in_flight))]]
            self._in_flight.update(peer.address for peer in due)
        rows.extend(
            self._row(peer, NOT_HEARD, _since(wall - peer.last_seen), local_version)
            for peer in departed
            if peer.address not in heard
        )
        for peer in due:
            try:
                self._spawn(functools.partial(self._run, peer, now))
            except RuntimeError:
                # No thread to run it on: the next poll tries again.
                with self._lock:
                    self._in_flight.discard(peer.address)
        return rows

    @staticmethod
    def _row(peer: PeerInfo, state: str, detail: str, local_version: str) -> PeerRow:
        other = peer.version if peer.version and peer.version != local_version else ""
        return PeerRow(peer, state, detail, other)

    def _run(self, peer: PeerInfo, asked: float) -> None:
        """*asked* is the poll that started the check: the next poll one period later finds it due."""
        key = peer.address
        try:
            result = self._check(peer.ip, peer.web_port)
        except Exception as exc:  # noqa: BLE001 - a check that fails reads as no answer, never kills the thread
            result = Probe(False, error=_short_error(exc))
        with self._lock:
            self._in_flight.discard(key)
            if key in self._heard:
                self._results[key] = (result, asked)
