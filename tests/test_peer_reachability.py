# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Station Network: whether each heard station's web UI answers, and the stations no longer heard."""

from __future__ import annotations

import contextlib
import http.server
import itertools
import socket
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from openfollow.web import peer_reachability as reach
from openfollow.web.discovery import PeerInfo
from openfollow.web.peer_reachability import (
    ANSWERS,
    CHECKING,
    DUE_SLACK_S,
    NOT_ANSWERING,
    NOT_CHECKED,
    NOT_HEARD,
    PROBE_EVERY_S,
    PROBE_PATH,
    RESULT_STALE_S,
    PeerReachability,
    Probe,
    probe,
)

_VERSION = "0.6.0"


class _Station:
    """A PeerReachability on fake clocks, whose checks run only when the test says so."""

    def __init__(self, answers: dict[str, Probe | Exception] | None = None, refused: dict[str, str] | None = None):
        self.now = 1000.0
        self.wall = 50_000.0
        self.answers = answers if answers is not None else {}
        self.refused = refused or {}
        self.checked: list[str] = []
        self.check_s = 0.0
        self.pending: list[Callable[[], None]] = []
        self.reach = PeerReachability(
            lambda ip, _port: self.refused.get(ip, ""),
            check=self._check,
            spawn=self.pending.append,
            clock=lambda: self.now,
            wall=lambda: self.wall,
        )

    def _check(self, ip: str, _port: int) -> Probe:
        self.checked.append(ip)
        self.now += self.check_s
        answer = self.answers.get(ip, Probe(True, 3.2))
        if isinstance(answer, Exception):
            raise answer
        return answer

    def run(self) -> None:
        pending, self.pending[:] = list(self.pending), []
        for work in pending:
            work()

    def rows(self, *peers: PeerInfo, departed: tuple[PeerInfo, ...] = ()) -> list[tuple[str, str, str]]:
        return [(row.peer.name, row.state, row.detail) for row in self.reach.rows(peers, departed, _VERSION)]

    def heard(
        self, name: str = "Stage Right", ip: str = "192.0.2.11", version: str = _VERSION, age_s: float = 0.0
    ) -> PeerInfo:
        return PeerInfo(name=name, ip=ip, web_port=80, version=version, last_seen=self.wall - age_s)


pytestmark = pytest.mark.unit


class TestRows:
    def test_a_station_just_heard_is_being_checked(self) -> None:
        station = _Station()
        assert station.rows(station.heard()) == [("Stage Right", CHECKING, "Checking")]
        assert len(station.pending) == 1

    def test_a_station_that_answered_shows_how_fast(self) -> None:
        station = _Station()
        peer = station.heard()
        station.rows(peer)
        station.run()
        assert station.rows(peer) == [("Stage Right", ANSWERS, "Answers in 3 ms")]

    def test_an_answer_under_a_millisecond_reads_as_one(self) -> None:
        station = _Station({"192.0.2.11": Probe(True, 0.2)})
        peer = station.heard()
        station.rows(peer)
        station.run()
        assert station.rows(peer)[0][2] == "Answers in 1 ms"

    @pytest.mark.parametrize(
        ("answer", "detail"),
        [
            (Probe(False, error="Connection refused"), "Connection refused"),
            (Probe(False, 12.0, "HTTP 503"), "HTTP 503"),
            (OSError("[Errno 65] No route to host"), "No route to host"),
            (OSError("Remote end closed connection\nwithout response"), "Remote end closed connection"),
        ],
    )
    def test_a_station_whose_web_ui_does_not_answer_says_what_was_seen(
        self, answer: Probe | Exception, detail: str
    ) -> None:
        station = _Station({"192.0.2.11": answer})
        peer = station.heard()
        station.rows(peer)
        station.run()
        assert station.rows(peer) == [("Stage Right", NOT_ANSWERING, detail)]

    def test_a_station_a_broadcast_may_not_reach_is_never_checked(self) -> None:
        station = _Station(refused={"203.0.113.5": "Not a private address"})
        peer = station.heard(ip="203.0.113.5")
        assert station.rows(peer) == [("Stage Right", NOT_CHECKED, "Not a private address")]
        station.run()
        assert station.checked == []

    def test_a_station_is_checked_again_only_once_the_last_check_is_due(self) -> None:
        station = _Station()
        peer = station.heard()
        station.rows(peer)
        station.rows(peer)
        assert len(station.pending) == 1  # one in flight is not doubled
        station.run()
        station.now += PROBE_EVERY_S - DUE_SLACK_S - 0.1
        station.rows(peer)
        assert station.pending == []
        station.now += 0.1
        station.rows(peer)
        assert len(station.pending) == 1

    def test_a_list_polled_every_period_checks_on_every_poll(self) -> None:
        station = _Station()
        station.check_s = 0.05  # a check takes time; the next poll comes one period after the last
        peer = station.heard()
        station.rows(peer)
        station.now += 0.02  # and its thread starts a little after the poll
        station.run()
        station.now = 1000.0 + PROBE_EVERY_S
        station.rows(peer)
        assert len(station.pending) == 1

    def test_an_answer_from_before_the_list_was_last_shown_is_checked_again_first(self) -> None:
        station = _Station()
        peer = station.heard()
        station.rows(peer)
        station.run()
        station.now += RESULT_STALE_S
        assert station.rows(peer)[0][1] == ANSWERS
        station.now += 0.1
        assert station.rows(peer)[0][1] == CHECKING

    def test_a_check_that_ends_after_the_station_left_is_dropped(self) -> None:
        station = _Station()
        peer = station.heard()
        station.rows(peer)
        station.rows()
        station.run()
        assert station.rows(peer) == [("Stage Right", CHECKING, "Checking")]

    def test_a_check_that_could_not_start_is_tried_again_on_the_next_poll(self) -> None:
        station = _Station()
        peer = station.heard()

        def no_thread(_work: Callable[[], None]) -> None:
            raise RuntimeError("can't start new thread")

        station.reach._spawn = no_thread
        assert station.rows(peer) == [("Stage Right", CHECKING, "Checking")]
        station.reach._spawn = station.pending.append
        station.rows(peer)
        assert len(station.pending) == 1

    def test_only_so_many_checks_run_at_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(reach, "MAX_IN_FLIGHT", 2)
        station = _Station()
        peers = [station.heard(f"S{index}", f"192.0.2.{20 + index}") for index in range(3)]
        station.rows(*peers)
        assert len(station.pending) == 2
        station.run()
        station.rows(*peers)
        assert len(station.pending) == 1
        station.run()
        assert station.checked == ["192.0.2.20", "192.0.2.21", "192.0.2.22"]

    def test_past_the_limit_every_station_takes_its_turn(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(reach, "MAX_IN_FLIGHT", 2)
        station = _Station()
        peers = [station.heard(f"S{index}", f"192.0.2.{20 + index}") for index in range(3)]
        polls: list[set[str]] = []
        for _ in range(6):
            before = len(station.checked)
            station.rows(*peers)
            station.run()
            polls.append(set(station.checked[before:]))
            station.now += PROBE_EVERY_S
        # Three stations, two at a time: each is checked at least every other poll.
        assert all(first | second == {peer.ip for peer in peers} for first, second in itertools.pairwise(polls))

    def test_a_station_on_another_version_says_which(self) -> None:
        station = _Station()
        rows = station.reach.rows(
            [
                station.heard("A", "192.0.2.11", "0.5.0"),
                station.heard("B", "192.0.2.12"),
                station.heard("C", "192.0.2.13", ""),
            ],
            [station.heard("D", "192.0.2.14", "0.4.0", age_s=60)],
            _VERSION,
        )
        assert [row.other_version for row in rows] == ["0.5.0", "", "", "0.4.0"]


class TestNotHeard:
    @pytest.mark.parametrize(
        ("age_s", "detail"),
        [(10.4, "for 10 s"), (59.9, "for 59 s"), (60.0, "for 1 min"), (130.0, "for 2 min"), (-3.0, "for 0 s")],
    )
    def test_a_station_that_left_says_since_when_it_was_last_heard(self, age_s: float, detail: str) -> None:
        station = _Station()
        assert station.rows(departed=(station.heard(age_s=age_s),)) == [("Stage Right", NOT_HEARD, detail)]

    def test_a_station_that_left_is_never_checked(self) -> None:
        station = _Station()
        station.rows(departed=(station.heard(age_s=60),))
        assert station.pending == []

    def test_the_stations_heard_come_first_then_those_that_left_in_their_order(self) -> None:
        station = _Station()
        rows = station.rows(
            station.heard("Now", "192.0.2.13"),
            departed=(station.heard("Second", "192.0.2.12", age_s=10), station.heard("First", "192.0.2.11", age_s=20)),
        )
        assert [name for name, _, _ in rows] == ["Now", "Second", "First"]

    def test_a_station_heard_again_at_the_same_address_has_one_row(self) -> None:
        station = _Station()
        rows = station.rows(station.heard(), departed=(station.heard(age_s=60),))
        assert rows == [("Stage Right", CHECKING, "Checking")]

    def test_a_station_heard_again_is_checked_again(self) -> None:
        station = _Station()
        peer = station.heard()
        station.rows(peer)
        station.run()
        station.rows(departed=(peer,))
        assert station.rows(peer) == [("Stage Right", CHECKING, "Checking")]


# -- One request to a real web server on this host ------------------------------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    status = 200
    seen: list[str] = []

    def do_HEAD(self) -> None:  # noqa: N802 - the stdlib's name
        type(self).seen.append(self.path)
        self.send_response(self.status)
        if self.status in (301, 302, 303):
            self.send_header("Location", "/login")
        self.end_headers()

    def log_message(self, *_args: Any) -> None:
        return None


@pytest.fixture
def web() -> Iterator[Callable[[int], tuple[int, list[str]]]]:
    servers: list[http.server.ThreadingHTTPServer] = []

    def serve(status: int) -> tuple[int, list[str]]:
        handler = type("Handler", (_Handler,), {"status": status, "seen": []})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1], handler.seen

    yield serve
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.integration
class TestProbe:
    @pytest.mark.parametrize("status", [200, 401, 404])
    def test_any_answer_below_500_counts(self, web: Any, status: int) -> None:
        port, _ = web(status)
        result = probe("127.0.0.1", port)
        assert result.answered and result.error == ""
        assert result.ms > 0

    def test_a_redirect_is_an_answer_and_is_not_followed(self, web: Any) -> None:
        port, seen = web(303)
        assert probe("127.0.0.1", port).answered
        assert seen == [PROBE_PATH]

    def test_a_server_error_is_no_answer(self, web: Any) -> None:
        port, _ = web(503)
        result = probe("127.0.0.1", port)
        assert not result.answered and result.error == "HTTP 503"

    def test_a_proxy_from_the_environment_is_never_used(self, web: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        port, seen = web(200)
        proxy_port, through_proxy = web(200)
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setenv("no_proxy", "")
        assert probe("127.0.0.1", port, timeout_s=1.0).answered
        assert seen == [PROBE_PATH]
        assert through_proxy == []

    def test_a_connection_that_runs_out_of_time_says_so(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def time_out(*_args: Any, **_kwargs: Any) -> None:
            raise TimeoutError("timed out")

        monkeypatch.setattr(socket, "create_connection", time_out)
        assert probe("192.0.2.11", 80) == Probe(False, error="No answer in 2 s")

    @pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
    def test_a_connection_made_only_after_the_deadline_is_no_answer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        connect = socket.create_connection
        accepted: list[socket.socket] = []
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)

            def late_connect(*_args: Any, **_kwargs: Any) -> socket.socket:
                time.sleep(0.4)
                sock = connect(listener.getsockname(), timeout=1.0)
                far, _ = listener.accept()
                accepted.append(far)
                return sock

            monkeypatch.setattr(socket, "create_connection", late_connect)
            result = probe("192.0.2.11", 80, timeout_s=0.1)
        with accepted[0] as far:
            far.settimeout(1.0)
            assert far.recv(1024) == b""  # nothing asked once the deadline had passed
        assert result == Probe(False, error="No answer in 0.1 s")

    def test_a_closed_port_is_refused(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        result = probe("127.0.0.1", port)
        assert result == Probe(False, error="Connection refused")

    def test_an_answer_that_trickles_in_is_cut_off_at_the_timeout(self) -> None:
        stop = threading.Event()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)

            def trickle() -> None:
                conn, _ = listener.accept()
                with conn:
                    conn.recv(1024)
                    # One byte at a time, each well inside the per-read timeout, for longer than the test allows.
                    for _ in range(40):
                        if stop.wait(0.1):
                            return
                        with contextlib.suppress(OSError):
                            conn.sendall(b"H")

            thread = threading.Thread(target=trickle, daemon=True)
            thread.start()
            started = time.monotonic()
            result = probe("127.0.0.1", listener.getsockname()[1], timeout_s=0.5)
            elapsed = time.monotonic() - started
            stop.set()
            thread.join(5)
        assert result == Probe(False, error="No answer in 0.5 s")
        assert elapsed < 2.0

    def test_a_server_that_never_answers_runs_out_of_time(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            result = probe("127.0.0.1", sock.getsockname()[1], timeout_s=0.3)
        assert result == Probe(False, error="No answer in 0.3 s")
