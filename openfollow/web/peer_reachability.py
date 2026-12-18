# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Whether each discovered station's web UI answers this one, for the Station Network rows."""

from __future__ import annotations

import functools
import http.client
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from openfollow.web.discovery import MAX_PEERS, PeerInfo

ANSWERS = "answers"
CHECKING = "checking"
NOT_ANSWERING = "not_answering"
NOT_CHECKED = "not_checked"
NOT_HEARD = "not_heard"

PROBE_EVERY_S = 5.0
PROBE_TIMEOUT_S = 2.0
# A result older than this is from before the list was last in view, so it is checked again first.
RESULT_STALE_S = 15.0
FORGET_AFTER_S = 30 * 60.0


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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


def _opener() -> urllib.request.OpenerDirector:
    """Never through a proxy from the environment: the request stays on the show LAN."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _short_error(exc: object) -> str:
    """``[Errno 61] Connection refused`` as ``Connection refused``: one line, no errno."""
    text = str(exc) or type(exc).__name__
    if "] " in text:
        text = text.split("] ", 1)[1]
    return text.split("\n", 1)[0][:120]


def probe(ip: str, port: int, timeout_s: float = PROBE_TIMEOUT_S) -> Probe:
    """One HEAD of ``/``, redirects not followed, so the time is one request; any answer below 500 counts."""
    host = f"[{ip}]" if ":" in ip else ip
    request = urllib.request.Request(f"http://{host}:{port}/", method="HEAD")
    started = time.monotonic()
    try:
        with _opener().open(request, timeout=timeout_s) as response:
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        status = exc.code
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            return Probe(False, error=f"No answer in {timeout_s:g} s")
        return Probe(False, error=_short_error(exc.reason))
    except TimeoutError:
        return Probe(False, error=f"No answer in {timeout_s:g} s")
    except (OSError, http.client.HTTPException) as exc:
        return Probe(False, error=_short_error(exc))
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
    """Checks each heard station's web UI in the background while its rows are asked for, and remembers
    the stations no longer heard for ``FORGET_AFTER_S``.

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
        self._heard: dict[str, PeerInfo] = {}
        self._gone: dict[str, PeerInfo] = {}
        self._results: dict[str, tuple[Probe, float]] = {}
        self._in_flight: set[str] = set()

    def rows(self, peers: Iterable[PeerInfo], local_version: str) -> list[PeerRow]:
        """The rows for the stations heard now, then those no longer heard; starts the checks that are due."""
        now, wall = self._clock(), self._wall()
        heard = {peer.address: peer for peer in peers}
        due: list[PeerInfo] = []
        rows: list[PeerRow] = []
        with self._lock:
            self._remember(heard, wall)
            for key, peer in heard.items():
                refusal = self._refusal(peer.ip, peer.web_port)
                if refusal:
                    rows.append(self._row(peer, NOT_CHECKED, refusal, local_version))
                    continue
                result = self._results.get(key)
                age = now - result[1] if result is not None else None
                if key not in self._in_flight and (age is None or age >= PROBE_EVERY_S):
                    self._in_flight.add(key)
                    due.append(peer)
                if result is None or age is None or age > RESULT_STALE_S:
                    rows.append(self._row(peer, CHECKING, "Checking", local_version))
                elif result[0].answered:
                    rows.append(self._row(peer, ANSWERS, f"Answers in {max(1, round(result[0].ms))} ms", local_version))
                else:
                    rows.append(self._row(peer, NOT_ANSWERING, result[0].error, local_version))
            gone = sorted(self._gone.values(), key=lambda peer: peer.last_seen, reverse=True)
            rows.extend(self._row(peer, NOT_HEARD, _since(wall - peer.last_seen), local_version) for peer in gone)
        for peer in due:
            self._spawn(functools.partial(self._run, peer))
        return rows

    def _remember(self, heard: dict[str, PeerInfo], wall: float) -> None:
        """Caller holds the lock. A station that left joins ``_gone``; one heard again, by address or by
        name (it moved), or gone too long, leaves it."""
        for key, peer in self._heard.items():
            if key not in heard:
                self._gone[key] = peer
                self._results.pop(key, None)
        self._heard = heard
        names = {peer.name for peer in heard.values()}
        for key, peer in list(self._gone.items()):
            if key in heard or peer.name in names or wall - peer.last_seen > FORGET_AFTER_S:
                del self._gone[key]
        if len(self._gone) > MAX_PEERS:
            keep = sorted(self._gone.items(), key=lambda item: item[1].last_seen, reverse=True)[:MAX_PEERS]
            self._gone = dict(keep)

    @staticmethod
    def _row(peer: PeerInfo, state: str, detail: str, local_version: str) -> PeerRow:
        other = peer.version if peer.version and peer.version != local_version else ""
        return PeerRow(peer, state, detail, other)

    def _run(self, peer: PeerInfo) -> None:
        key = peer.address
        try:
            result = self._check(peer.ip, peer.web_port)
        except Exception as exc:  # noqa: BLE001 - a check that fails reads as no answer, never kills the thread
            result = Probe(False, error=_short_error(exc))
        with self._lock:
            self._in_flight.discard(key)
            if key in self._heard:
                self._results[key] = (result, self._clock())
