# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for the TCP OSC transport.

Mix of unit and integration: hermetic backoff / state-machine checks
that don't touch the network, and real-localhost TCP integration that
proves the wire format and the auto-reconnect contract.
"""

from __future__ import annotations

import errno
import select
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

import openfollow.osc.transport as transport_module
from openfollow.net_egress import Egress
from openfollow.net_utils import InterfaceUnavailable
from openfollow.osc.transport import TcpOscSender

pytestmark = pytest.mark.unit

# ---------------------------------------------------------------------------
# Test fixtures: a localhost TCP server that records every framed message
# ---------------------------------------------------------------------------


def _free_port() -> int:
    # TCP-bind so the returned port is actually free in the TCP
    # namespace. A UDP bind to port 0 can hand back a port that's
    # already bound by another TCP listener, which then fails when
    # ``_LocalTcpServer`` tries to bind it (or, for the
    # "connect-to-nobody" tests, can collide with a real TCP listener
    # and produce a flaky connect-success instead of ECONNREFUSED).
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _until(done: Callable[[], object]) -> None:
    deadline = time.monotonic() + 5.0
    while not done():
        assert time.monotonic() < deadline
        time.sleep(0.005)


class _LocalTcpServer:
    """Background TCP listener that decodes 4-byte length-prefixed
    OSC frames and records the message bytes per connection."""

    def __init__(self) -> None:
        self.port = _free_port()
        self.frames: list[bytes] = []
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", self.port))
        self._listener.listen(2)
        self._listener.settimeout(0.1)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._active: socket.socket | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            conn.settimeout(0.5)
            with self._lock:
                self._active = conn
            try:
                self._read_frames(conn)
            except (OSError, ValueError):
                pass
            with self._lock:
                if self._active is conn:
                    self._active = None
            try:
                conn.close()
            except OSError:
                pass

    def _read_frames(self, conn: socket.socket) -> None:
        buf = b""
        while not self._stop.is_set():
            try:
                ready, _, _ = select.select([conn], [], [], 0.1)
            except (OSError, ValueError):
                return
            if not ready:
                continue
            try:
                chunk = conn.recv(4096)
            except (BlockingIOError, OSError):
                return
            if not chunk:
                return
            buf += chunk
            while len(buf) >= 4:
                length = int.from_bytes(buf[:4], "big")
                if len(buf) < 4 + length:
                    break
                self.frames.append(buf[4 : 4 + length])
                buf = buf[4 + length :]

    def drop_connection(self, *, reset: bool = False) -> None:
        """End the active connection, as a restarted receiver does; ``reset`` with an RST."""
        with self._lock:
            sock = self._active
            self._active = None
        if sock is not None:
            if reset:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                sock.close()
                return
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


@pytest.fixture
def server() -> Any:
    s = _LocalTcpServer()
    try:
        yield s
    finally:
        s.stop()


# ---------------------------------------------------------------------------
# Wire format
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestWireFormat:
    def test_send_emits_length_prefixed_osc_message(
        self,
        server: _LocalTcpServer,
    ) -> None:
        sender = TcpOscSender("127.0.0.1", server.port)
        try:
            sender.send_message("/cue/1/go", [])
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and not server.frames:
                time.sleep(0.01)
            assert server.frames, "no framed message arrived"
            assert server.frames[0].startswith(b"/cue/1/go")
        finally:
            sender.close()

    def test_send_with_args_round_trips(
        self,
        server: _LocalTcpServer,
    ) -> None:
        sender = TcpOscSender("127.0.0.1", server.port)
        try:
            sender.send_message("/track/0", [1.5, -2.0, 0.25])
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and not server.frames:
                time.sleep(0.01)
            # Address still appears at the start; full OSC body is
            # encoded after the typetag string.
            assert server.frames[0].startswith(b"/track/0")
        finally:
            sender.close()

    def test_multiple_sends_share_one_connection(
        self,
        server: _LocalTcpServer,
    ) -> None:
        sender = TcpOscSender("127.0.0.1", server.port)
        try:
            for i in range(5):
                sender.send_message(f"/cue/{i}", [])
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and len(server.frames) < 5:
                time.sleep(0.01)
            assert len(server.frames) == 5
        finally:
            sender.close()


# ---------------------------------------------------------------------------
# Reconnect / backoff / drop-on-down
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestReconnect:
    @pytest.mark.parametrize("reset", [False, True])
    def test_every_message_arrives_though_the_receiver_ends_each_connection(
        self,
        server: _LocalTcpServer,
        reset: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(transport_module, "_RECONNECT_MIN_AGE_S", 0.0)
        sender = TcpOscSender("127.0.0.1", server.port)
        try:
            for n in range(1, 5):
                sender.send_message(f"/cue/{n}", [])
                _until(lambda n=n: len(server.frames) == n)
                server.drop_connection(reset=reset)
                _until(lambda: transport_module._peer_closed(sender._sock))
        finally:
            sender.close()
        assert [frame.split(b"\0")[0] for frame in server.frames] == [b"/cue/1", b"/cue/2", b"/cue/3", b"/cue/4"]

    def test_a_receiver_that_answers_keeps_its_connection(self, server: _LocalTcpServer) -> None:
        sender = TcpOscSender("127.0.0.1", server.port)
        try:
            sender.send_message("/one", [])
            _until(lambda: server._active is not None)
            first = sender._sock
            server._active.sendall(b"answer")
            sender.send_message("/two", [])
            _until(lambda: len(server.frames) == 2)
            assert sender._sock is first
        finally:
            sender.close()

    def test_a_receiver_gone_for_good_backs_off(self, server: _LocalTcpServer, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(transport_module, "_RECONNECT_MIN_AGE_S", 0.0)
        sender = TcpOscSender("127.0.0.1", server.port)
        try:
            sender.send_message("/one", [])
            _until(lambda: len(server.frames) == 1)
            server.stop()
            server.drop_connection()
            _until(lambda: transport_module._peer_closed(sender._sock))
            with pytest.raises(OSError):
                sender.send_message("/two", [])
            with pytest.raises(transport_module.TcpBackoffError):
                sender.send_message("/three", [])
        finally:
            sender.close()


# ---------------------------------------------------------------------------
# Hermetic state-machine coverage (no real network)
# ---------------------------------------------------------------------------


class TestBackoffStateMachine:
    def test_send_during_backoff_window_raises_without_io(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A send inside the post-failure backoff window raises OSError
        immediately without attempting to connect or call into the OS
        socket layer."""
        sender = TcpOscSender("127.0.0.1", _free_port())
        # Pretend a previous failure scheduled the next attempt 5s out.
        sender._next_attempt_at = 1e18
        with pytest.raises(transport_module.TcpBackoffError, match="backoff window") as raised:
            sender.send_message("/x", [])
        # Still an OSError for every caller that only knows the documented contract.
        assert isinstance(raised.value, OSError)

    def test_connect_failure_advances_backoff(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Pick a port nothing's bound to. Use a high port to avoid
        # accidentally hitting a real service.
        sender = TcpOscSender("127.0.0.1", 1)  # port 1: connect refused
        # Skip backoff window for the first attempt.
        sender._next_attempt_at = 0.0
        for _ in range(6):
            sender._next_attempt_at = 0.0  # bypass for each attempt
            with pytest.raises(OSError):
                sender.send_message("/x", [])
        # After repeated failures, the index should be capped at the
        # last entry of the schedule.
        assert sender._backoff_idx == len(transport_module._BACKOFF_SCHEDULE_MS) - 1

    def test_close_is_idempotent(self) -> None:
        sender = TcpOscSender("127.0.0.1", _free_port())
        sender.close()
        sender.close()  # No raise.

    def test_close_with_no_active_connection_is_noop(self) -> None:
        sender = TcpOscSender("127.0.0.1", _free_port())
        # Never sent → never connected. Close should not raise.
        sender.close()
        assert sender._sock is None
        assert sender._reader_thread is None


# ---------------------------------------------------------------------------
# Reader thread shutdown
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestReaderThread:
    def test_reader_exits_when_close_is_called(
        self,
        server: _LocalTcpServer,
    ) -> None:
        sender = TcpOscSender("127.0.0.1", server.port)
        sender.send_message("/x", [])  # forces connect + reader thread start
        thread = sender._reader_thread
        assert thread is not None
        sender.close()
        thread.join(timeout=2.0)
        assert not thread.is_alive()

    def test_reader_exits_when_mark_failed_runs(
        self,
        server: _LocalTcpServer,
    ) -> None:
        """When a send detects transport failure, ``_mark_failed`` sets
        the reader's stop event AND closes the socket – both deterministic
        signals for the reader to exit. The natural peer-EOF path also
        exits the reader, but the timing depends on the TCP stack's
        readability semantics; this test pins the path the production
        scheduler actually triggers."""
        sender = TcpOscSender("127.0.0.1", server.port)
        try:
            sender.send_message("/x", [])
            thread = sender._reader_thread
            assert thread is not None
            sender._mark_failed()
            thread.join(timeout=2.0)
            assert not thread.is_alive(), "reader thread did not exit after _mark_failed"
        finally:
            sender.close()


# ---------------------------------------------------------------------------
# Reader thread start failure (OS thread exhaustion)
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestReaderThreadStartFailure:
    def test_thread_start_failure_closes_socket_and_schedules_backoff(
        self,
        server: _LocalTcpServer,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If the reader thread can't start (OS thread exhaustion), the
        just-opened socket must be closed rather than left installed with
        no reader draining its RX, and the backoff schedule must advance –
        surfaced as the documented OSError, not a raw RuntimeError."""
        sender = TcpOscSender("127.0.0.1", server.port)
        try:
            real_start = threading.Thread.start

            def _boom(self: threading.Thread) -> None:
                raise RuntimeError("can't start new thread")

            monkeypatch.setattr(threading.Thread, "start", _boom)
            with pytest.raises(OSError, match="reader thread start failed"):
                sender.send_message("/x", [])
            # Socket was not leaked – the failed open dropped it.
            assert sender._sock is None
            # Backoff was scheduled so the next send is throttled.
            assert sender._next_attempt_at > 0
            # The reader thread reference was cleared too.
            assert sender._reader_thread is None
            # Restore so close()/any later real threads work.
            monkeypatch.setattr(threading.Thread, "start", real_start)
        finally:
            sender.close()


# ---------------------------------------------------------------------------
# Successful send resets backoff
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestBackoffReset:
    def test_successful_send_clears_backoff_index(
        self,
        server: _LocalTcpServer,
    ) -> None:
        sender = TcpOscSender("127.0.0.1", server.port)
        try:
            # Manually bump the index to simulate a prior failure.
            sender._backoff_idx = 3
            sender.send_message("/ok", [])
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and not server.frames:
                time.sleep(0.01)
            # Successful send → reset to 0.
            assert sender._backoff_idx == 0
        finally:
            sender.close()


# ---------------------------------------------------------------------------
# Write deadline (head-of-line block guard)
# ---------------------------------------------------------------------------


class TestWriteDeadline:
    def test_select_returning_no_writers_eventually_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Force ``select.select`` to never report write-readiness so
        the deadline expires; the sender raises OSError. This pinches
        the head-of-line guard without needing a real slow receiver."""
        sender = TcpOscSender("127.0.0.1", _free_port())
        # Plant a fake socket so ``_write`` doesn't try to open one.
        sender._sock = object()  # type: ignore[assignment]
        # Make select return empty write-ready lists.
        monkeypatch.setattr(
            transport_module.select,
            "select",
            lambda r, w, x, t: ([], [], []),
        )
        # Drive _now forward past the deadline on the second call.
        timestamps = iter([0.0, 0.05, 0.20])
        monkeypatch.setattr(
            transport_module,
            "_now",
            lambda: next(timestamps),
        )
        with pytest.raises(OSError, match="write deadline"):
            sender._write(b"\x00\x00\x00\x04test")
        # _mark_failed runs in the public path; here we called _write
        # directly so manually clean up.
        sender._sock = None

    def test_select_oserror_translates_to_oserror(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sender = TcpOscSender("127.0.0.1", _free_port())
        sender._sock = object()  # type: ignore[assignment]

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("select interrupted")

        monkeypatch.setattr(transport_module.select, "select", _boom)
        with pytest.raises(OSError, match="select failed"):
            sender._write(b"\x00\x00\x00\x04test")
        sender._sock = None


# ---------------------------------------------------------------------------
# Send paths: BlockingIOError mid-send and zero-byte send
# ---------------------------------------------------------------------------


class TestSendPathInternals:
    def test_zero_byte_send_raises_socket_closed(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If ``socket.send`` returns 0 the kernel reports the peer has
        closed; treat as a transport error so backoff kicks in."""
        sender = TcpOscSender("127.0.0.1", _free_port())

        class _ZeroSendSock:
            def send(self, _data: bytes) -> int:
                return 0

        sender._sock = _ZeroSendSock()  # type: ignore[assignment]
        monkeypatch.setattr(
            transport_module.select,
            "select",
            lambda r, w, x, t: ([], [sender._sock], []),
        )
        timestamps = iter([0.0] * 10)
        monkeypatch.setattr(
            transport_module,
            "_now",
            lambda: next(timestamps, 0.0),
        )
        with pytest.raises(OSError, match="closed by peer"):
            sender._write(b"\x00\x00\x00\x04test")
        sender._sock = None

    def test_blocking_io_error_in_send_loops_until_deadline(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sender = TcpOscSender("127.0.0.1", _free_port())
        attempts = {"count": 0}

        class _AlwaysBlocksSock:
            def send(self, _data: bytes) -> int:
                attempts["count"] += 1
                raise BlockingIOError("would block")

        sender._sock = _AlwaysBlocksSock()  # type: ignore[assignment]
        monkeypatch.setattr(
            transport_module.select,
            "select",
            lambda r, w, x, t: ([], [sender._sock], []),
        )
        # Two timestamps: start and "after deadline".
        timestamps = iter([0.0, 0.05, 0.05, 0.20, 0.20])
        monkeypatch.setattr(
            transport_module,
            "_now",
            lambda: next(timestamps, 0.20),
        )
        with pytest.raises(OSError, match="write deadline"):
            sender._write(b"\x00\x00\x00\x04test")
        assert attempts["count"] >= 1
        sender._sock = None


# ---------------------------------------------------------------------------
# Defensive: pythonosc missing
# ---------------------------------------------------------------------------


def test_build_packet_uses_osc_message_builder() -> None:
    """Sanity that ``_build_packet`` produces a well-formed packet –
    starts with the address, has the right length prefix."""
    sender = TcpOscSender("127.0.0.1", 1)
    packet = sender._build_packet("/foo", [1, 2.5, "bar"])
    assert len(packet) >= 4
    length = int.from_bytes(packet[:4], "big")
    assert length == len(packet) - 4
    assert packet[4:].startswith(b"/foo")


# ---------------------------------------------------------------------------
# Defensive close paths – sock.close() raising
# ---------------------------------------------------------------------------


class _ClosingExplodes:
    """Stand-in socket whose ``close()`` raises OSError. Used to verify
    the close paths in ``close()`` and ``_mark_failed`` swallow it."""

    def setsockopt(self, *_args: Any) -> None:
        raise OSError("simulated option failure")

    def close(self) -> None:
        raise OSError("simulated close failure")


class _FakeConnection:
    """A connection whose next read and write end as told."""

    def __init__(self, recv: bytes | OSError, send: OSError | None = None) -> None:
        self._recv = recv
        self._send = send
        self.closed = False

    def recv(self, _size: int, _flags: int = 0) -> bytes:
        if isinstance(self._recv, OSError):
            raise self._recv
        return self._recv

    def send(self, _data: bytes) -> int:
        assert self._send is not None
        raise self._send

    def setsockopt(self, *_args: Any) -> None:
        pass

    def shutdown(self, _how: int) -> None:
        pass

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("recv", "closed"),
    [
        (b"", True),
        (ConnectionResetError("reset"), True),
        (BlockingIOError("nothing to read"), False),
        (b"x", False),
    ],
    ids=["ended", "reset", "quiet", "answering"],
)
def test_what_a_read_says_about_the_receiver(recv: bytes | OSError, closed: bool) -> None:
    assert transport_module._peer_closed(_FakeConnection(recv)) is closed  # type: ignore[arg-type]


@pytest.mark.parametrize(("age_s", "replaced"), [(0.1, False), (0.3, True)])
def test_a_connection_ended_at_once_is_not_replaced_for_every_message(
    monkeypatch: pytest.MonkeyPatch, age_s: float, replaced: bool
) -> None:
    """A receiver that takes one client only ends the others right away: their sender backs off."""
    monkeypatch.setattr(transport_module, "_now", lambda: 100.0)
    monkeypatch.setattr(transport_module.select, "select", lambda r, w, x, t: ([], w, []))
    sender = TcpOscSender("127.0.0.1", 1)
    sender._sock = _FakeConnection(b"", send=ConnectionResetError("reset"))  # type: ignore[assignment]
    sender._opened_at = 100.0 - age_s
    connects: list[int] = []

    def refuse() -> socket.socket:
        connects.append(1)
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(sender, "_connect", refuse)
    with pytest.raises(ConnectionRefusedError if replaced else ConnectionResetError):
        sender.send_message("/one", [])
    assert len(connects) == replaced
    with pytest.raises(transport_module.TcpBackoffError):
        sender.send_message("/two", [])


def test_a_write_that_fails_closes_the_connection_and_backs_off(monkeypatch: pytest.MonkeyPatch) -> None:
    sender = TcpOscSender("127.0.0.1", 1)
    connection = _FakeConnection(BlockingIOError("nothing to read"), send=ConnectionResetError("reset"))
    sender._sock = connection  # type: ignore[assignment]
    monkeypatch.setattr(transport_module.select, "select", lambda r, w, x, t: ([], w, []))
    with pytest.raises(ConnectionResetError):
        sender.send_message("/one", [])
    assert connection.closed
    with pytest.raises(transport_module.TcpBackoffError):
        sender.send_message("/two", [])


class TestUnansweredConnection:
    """What a receiver that fell silent still owes is dropped, never delivered late."""

    @pytest.mark.parametrize(
        ("platform", "option", "value"),
        [("linux", 18, 3000), ("darwin", 0x80, 3)],
    )
    def test_the_kernel_gets_the_limit_in_its_own_unit(
        self, monkeypatch: pytest.MonkeyPatch, platform: str, option: int, value: int
    ) -> None:
        monkeypatch.setattr(transport_module.sys, "platform", platform)
        options: list[tuple[int, int, int]] = []

        class _Recorder:
            def setsockopt(self, *args: int) -> None:
                options.append(args)  # type: ignore[arg-type]

        transport_module._limit_unanswered(_Recorder())  # type: ignore[arg-type]
        assert options == [(socket.IPPROTO_TCP, option, value)]

    def test_every_connection_carries_the_limit(self, server: _LocalTcpServer) -> None:
        sender = TcpOscSender("127.0.0.1", server.port)
        try:
            sender.send_message("/x", [])
            assert sender._sock is not None
            option, value = (0x80, 3) if sys.platform == "darwin" else (18, 3000)
            assert sender._sock.getsockopt(socket.IPPROTO_TCP, option) == value
        finally:
            sender.close()

    def test_a_connection_that_refuses_the_limit_is_closed_and_backs_off(
        self, server: _LocalTcpServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """macOS refuses every option on a connection the receiver has already reset."""
        refused: list[socket.socket] = []

        def _refuse(sock: socket.socket) -> None:
            refused.append(sock)
            raise OSError("Invalid argument")

        monkeypatch.setattr(transport_module, "_limit_unanswered", _refuse)
        sender = TcpOscSender("127.0.0.1", server.port)
        with pytest.raises(OSError, match="Invalid argument"):
            sender.send_message("/x", [])
        assert [sock.fileno() for sock in refused] == [-1]
        with pytest.raises(transport_module.TcpBackoffError):
            sender.send_message("/x", [])

    def test_a_connection_given_up_delivers_nothing_more(self) -> None:
        """A receiver that stops reading until the sender gives up gets a reset, not the backlog."""
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5.0)
        sender = TcpOscSender("127.0.0.1", listener.getsockname()[1])
        try:
            sender.send_message("/x", [])
            conn, _ = listener.accept()
            conn.settimeout(5.0)
            with pytest.raises(OSError, match="write deadline"):
                for _ in range(4000):
                    sender.send_message("/backlog", ["x" * 8192])
            with conn, pytest.raises(ConnectionResetError):
                while conn.recv(65536):
                    pass
        finally:
            sender.close()
            listener.close()

    def test_giving_a_connection_up_wakes_its_reader(self, server: _LocalTcpServer) -> None:
        """On Linux a reader still waiting keeps the closed connection, and its backlog, alive."""
        sender = TcpOscSender("127.0.0.1", server.port)
        sender.send_message("/x", [])
        sock, woken = sender._sock, threading.Event()
        assert sock is not None

        def _wait() -> None:
            select.select([sock], [], [], 5.0)
            woken.set()

        threading.Thread(target=_wait, daemon=True).start()
        transport_module._discard_queue(sock)
        assert woken.wait(2.0)
        sender.close()

    @pytest.mark.parametrize("ended_by", ["close", "replacement"])
    def test_an_orderly_end_still_delivers_what_was_sent(self, ended_by: str) -> None:
        """Only a connection given up loses its queue, not one a settings change or a reconnect ends."""
        listener = socket.create_server(("127.0.0.1", 0))
        listener.settimeout(5.0)
        sender = TcpOscSender("127.0.0.1", listener.getsockname()[1])
        try:
            sender.send_message("/last", ["x" * 20000])
            conn, _ = listener.accept()
            conn.settimeout(5.0)
            if ended_by == "close":
                sender.close()
            else:
                sender._drop_socket()
            received = b""
            with conn:
                while data := conn.recv(65536):
                    received += data
            assert received.count(b"x") == 20000
        finally:
            sender.close()
            listener.close()

    @pytest.mark.parametrize(
        ("error", "reported"),
        [
            (TimeoutError(errno.ETIMEDOUT, "Operation timed out"), True),
            (OSError(errno.EHOSTUNREACH, "No route to host"), True),
            # A receiver that restarts is replaced without a report.
            (ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"), False),
            (BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"), False),
        ],
        ids=["timed-out", "unreachable", "reset", "nothing-to-read"],
    )
    def test_what_ends_a_connection_is_reported(
        self, monkeypatch: pytest.MonkeyPatch, error: OSError, reported: bool
    ) -> None:
        monkeypatch.setattr(transport_module.select, "select", lambda r, w, x, t: (r, [], []))
        lost: list[OSError] = []
        sender = TcpOscSender("127.0.0.1", 1, on_lost=lost.append)
        sender._read_loop(_FakeConnection(error), threading.Event())  # type: ignore[arg-type]
        assert lost == ([error] if reported else [])

    def test_a_connection_closed_here_is_not_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stop = threading.Event()

        def _closed_meanwhile(r: Any, _w: Any, _x: Any, _t: Any) -> tuple[Any, list[Any], list[Any]]:
            stop.set()
            return r, [], []

        monkeypatch.setattr(transport_module.select, "select", _closed_meanwhile)
        lost: list[OSError] = []
        sender = TcpOscSender("127.0.0.1", 1, on_lost=lost.append)
        sender._read_loop(_FakeConnection(OSError(errno.EBADF, "Bad file descriptor")), stop)  # type: ignore[arg-type]
        assert lost == []


class TestCloseTolerance:
    def test_close_swallows_socket_close_oserror(self) -> None:
        sender = TcpOscSender("127.0.0.1", 1)
        sender._sock = _ClosingExplodes()  # type: ignore[assignment]
        # No reader thread → the close path skips the join. Only the
        # ``sock.close()`` arm runs; it must not propagate.
        sender.close()

    def test_mark_failed_swallows_socket_close_oserror(self) -> None:
        sender = TcpOscSender("127.0.0.1", 1)
        sender._sock = _ClosingExplodes()  # type: ignore[assignment]
        sender._mark_failed()
        # Backoff was still scheduled despite the close error.
        assert sender._next_attempt_at > 0


class TestReadLoop:
    def test_read_loop_exits_immediately_if_stop_already_set(self) -> None:
        sender = TcpOscSender("127.0.0.1", 1)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            stop = threading.Event()
            stop.set()
            sender._read_loop(sock, stop)
        finally:
            sock.close()

    def test_read_loop_returns_on_recv_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A ``BlockingIOError`` / ``OSError`` from ``recv`` exits the
        loop cleanly so the thread doesn't spin on a broken socket."""
        sender = TcpOscSender("127.0.0.1", 1)

        class _ReadErrorSock:
            def recv(self, _n: int) -> bytes:
                raise OSError("recv failed")

        sock = _ReadErrorSock()
        # Patch select to return the socket as ready once, then we'd
        # never get there because recv raises and the loop exits.
        monkeypatch.setattr(
            transport_module.select,
            "select",
            lambda r, w, x, t: ([sock], [], []),
        )
        sender._read_loop(sock, threading.Event())  # type: ignore[arg-type]

    def test_read_loop_returns_when_select_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sender = TcpOscSender("127.0.0.1", 1)

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("Bad file descriptor")

        monkeypatch.setattr(transport_module.select, "select", _boom)
        # Should return promptly without raising.
        sender._read_loop(object(), threading.Event())  # type: ignore[arg-type]

    def test_read_loop_continues_when_select_times_out(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Idle path: select returns no readers (poll timeout); the
        loop continues until stop fires. Without this, a quiet peer
        would force the reader to busy-spin."""
        sender = TcpOscSender("127.0.0.1", 1)
        stop = threading.Event()
        select_calls = {"count": 0}

        def _fake_select(
            r: Any,
            w: Any,
            x: Any,
            t: Any,
        ) -> tuple[list[Any], list[Any], list[Any]]:
            select_calls["count"] += 1
            if select_calls["count"] >= 2:
                stop.set()
            return ([], [], [])

        monkeypatch.setattr(transport_module.select, "select", _fake_select)
        sender._read_loop(object(), stop)  # type: ignore[arg-type]
        # Two select calls: first idle continue, second stops the loop.
        assert select_calls["count"] >= 2

    def test_read_loop_continues_after_data_then_exits_on_stop(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Reader loops back to the top after a successful ``recv``;
        the next iteration exits because ``stop`` was set in between."""
        sender = TcpOscSender("127.0.0.1", 1)
        stop = threading.Event()
        recv_calls = {"count": 0}

        class _DataSock:
            def recv(self, _n: int) -> bytes:
                recv_calls["count"] += 1
                # Set stop after the first successful recv so the loop
                # exits on the next iteration's ``while not stop.is_set()``
                # check.
                stop.set()
                return b"some-bytes"

        sock = _DataSock()
        monkeypatch.setattr(
            transport_module.select,
            "select",
            lambda r, w, x, t: ([sock], [], []),
        )
        sender._read_loop(sock, stop)  # type: ignore[arg-type]
        assert recv_calls["count"] == 1


# ---------------------------------------------------------------------------
# SLIP framing (RFC 1055)
# ---------------------------------------------------------------------------


class TestSlipEncoder:
    """Unit tests for ``_slip_encode`` – pure bytes-in/bytes-out, no
    network. Covers the four corners of RFC 1055: clean payload, the
    two escape sequences, and the empty case."""

    def test_clean_payload_is_bracketed_with_end(self) -> None:
        """Payload with no special bytes is wrapped END..END verbatim."""
        encoded = transport_module._slip_encode(b"hello")
        assert encoded == b"\xc0hello\xc0"

    def test_end_byte_in_payload_is_escaped(self) -> None:
        """``0xC0`` inside the payload becomes the two-byte escape
        ``0xDB 0xDC`` so receivers don't see it as a frame boundary."""
        encoded = transport_module._slip_encode(b"\xc0")
        assert encoded == b"\xc0\xdb\xdc\xc0"

    def test_esc_byte_in_payload_is_escaped(self) -> None:
        """``0xDB`` inside the payload becomes ``0xDB 0xDD`` so the
        receiver can disambiguate from the escape introducer."""
        encoded = transport_module._slip_encode(b"\xdb")
        assert encoded == b"\xc0\xdb\xdd\xc0"

    def test_mixed_escape_bytes_round_trip(self) -> None:
        """A payload with both special bytes interleaved with normal
        bytes encodes both escapes in-place and preserves the others."""
        encoded = transport_module._slip_encode(b"a\xc0b\xdbc")
        assert encoded == b"\xc0a\xdb\xdcb\xdb\xddc\xc0"

    def test_empty_payload_is_two_end_bytes(self) -> None:
        """Empty payload still emits a complete frame: ``[END, END]``.
        A receiver sees an empty packet and ignores it, but the framing
        is well-formed."""
        encoded = transport_module._slip_encode(b"")
        assert encoded == b"\xc0\xc0"


class TestLengthPrefixEncoder:
    """Unit test for ``_length_prefix_encode`` – pairs with the SLIP
    encoder tests so both wire formats have a hermetic baseline."""

    def test_emits_4_byte_big_endian_length_then_payload(self) -> None:
        encoded = transport_module._length_prefix_encode(b"hello")
        assert encoded == b"\x00\x00\x00\x05hello"

    def test_empty_payload(self) -> None:
        encoded = transport_module._length_prefix_encode(b"")
        assert encoded == b"\x00\x00\x00\x00"


class TestTcpSenderFramingDispatch:
    """``TcpOscSender._build_packet`` must dispatch on the constructor's
    framing – same OSC payload, different wire bytes."""

    def test_default_constructor_uses_length_prefix(self) -> None:
        """Backwards-compatible default for direct construction. The
        runtime path always passes ``framing`` explicitly through
        ``_make_client`` – this default only affects test / ad-hoc code."""
        sender = TcpOscSender("127.0.0.1", 1)
        packet = sender._build_packet("/foo", [])
        # 4-byte big-endian length header followed by the OSC body.
        length = int.from_bytes(packet[:4], "big")
        assert length == len(packet) - 4
        assert packet[4:].startswith(b"/foo")

    def test_slip_framing_brackets_with_end_byte(self) -> None:
        sender = TcpOscSender("127.0.0.1", 1, framing="slip")
        packet = sender._build_packet("/foo", [])
        # SLIP frames start AND end with END=0xC0.
        assert packet[0] == 0xC0
        assert packet[-1] == 0xC0
        # Inner bytes contain the OSC address.
        assert b"/foo" in packet[1:-1]

    def test_invalid_framing_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="framing must be one of"):
            TcpOscSender("127.0.0.1", 1, framing="bogus")


class _LocalSlipTcpServer:
    """Minimal localhost TCP listener that decodes SLIP-framed OSC
    messages and records the inner payloads.

    Mirrors ``_LocalTcpServer`` but for the SLIP framing variant –
    needed because introduces a second wire format and the
    integration test for SLIP must verify the actual bytes the sender
    emits land at the receiver as expected.
    """

    def __init__(self) -> None:
        self.port = _free_port()
        self.frames: list[bytes] = []
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", self.port))
        self._listener.listen(2)
        self._listener.settimeout(0.1)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            conn.settimeout(0.5)
            try:
                self._read_slip_frames(conn)
            except (OSError, ValueError):
                pass
            try:
                conn.close()
            except OSError:
                pass

    def _read_slip_frames(self, conn: socket.socket) -> None:
        buf = bytearray()
        while not self._stop.is_set():
            try:
                ready, _, _ = select.select([conn], [], [], 0.1)
            except (OSError, ValueError):
                return
            if not ready:
                continue
            try:
                chunk = conn.recv(4096)
            except (BlockingIOError, OSError):
                return
            if not chunk:
                return
            buf.extend(chunk)
            # Decode complete SLIP frames out of the buffer.
            while True:
                try:
                    end_idx = buf.index(0xC0)
                except ValueError:
                    break
                frame_bytes = bytes(buf[:end_idx])
                del buf[: end_idx + 1]
                if not frame_bytes:
                    # Leading END: either start-of-frame marker or an
                    # empty frame (a stand-alone END pair). Skip and
                    # let the next iteration capture the payload.
                    continue
                self.frames.append(_slip_decode(frame_bytes))

    def stop(self) -> None:
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


def _slip_decode(payload: bytes) -> bytes:
    """Reverse the RFC 1055 escape sequences. Used only by the test
    server – the production transport never decodes."""
    out = bytearray()
    i = 0
    while i < len(payload):
        b = payload[i]
        if b == 0xDB and i + 1 < len(payload):
            nxt = payload[i + 1]
            if nxt == 0xDC:
                out.append(0xC0)
                i += 2
                continue
            if nxt == 0xDD:
                out.append(0xDB)
                i += 2
                continue
        out.append(b)
        i += 1
    return bytes(out)


@pytest.mark.integration
class TestSlipWireFormat:
    """Round-trip test: the sender encodes SLIP, the listener decodes,
    and the inner OSC payload starts with the address."""

    def test_slip_framed_send_round_trips(self) -> None:
        server = _LocalSlipTcpServer()
        try:
            sender = TcpOscSender(
                "127.0.0.1",
                server.port,
                framing="slip",
            )
            try:
                sender.send_message("/cue/1/go", [])
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and not server.frames:
                    time.sleep(0.01)
                assert server.frames, "no SLIP-framed message arrived"
                assert server.frames[0].startswith(b"/cue/1/go")
            finally:
                sender.close()
        finally:
            server.stop()


# ---------------------------------------------------------------------------
# Egress pinning
# ---------------------------------------------------------------------------

_LOOPBACK_IFACE = {"linux": "lo", "darwin": "lo0"}.get("linux" if sys.platform.startswith("linux") else sys.platform)


@pytest.mark.integration
@pytest.mark.skipif(_LOOPBACK_IFACE is None, reason="egress pinning is implemented for Linux and macOS")
def test_a_pinned_sender_is_pinned_before_it_connects(server: _LocalTcpServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """The route is chosen at connect(), so a pin applied afterwards would
    leave the connection on whatever interface the routing table picked."""
    assert _LOOPBACK_IFACE is not None
    states: list[str] = []
    real_pin = transport_module.pin_socket_egress

    def _pin(sock: socket.socket, egress: Egress, **kwargs: Any) -> None:
        try:
            sock.getpeername()
            states.append("connected")
        except OSError:
            states.append("not connected")
        real_pin(sock, egress, **kwargs)

    monkeypatch.setattr(transport_module, "pin_socket_egress", _pin)
    sender = TcpOscSender("127.0.0.1", server.port, egress=Egress(_LOOPBACK_IFACE, "127.0.0.1"))
    try:
        sender.send_message("/cue/1", [])
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and not server.frames:
            time.sleep(0.01)
    finally:
        sender.close()
    assert states == ["not connected"]
    assert len(server.frames) == 1


def test_a_pinned_sender_tries_each_address_of_its_host(
    server: _LocalTcpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One unreachable address is not an unreachable host, pinned or not."""
    pinned: list[socket.socket] = []

    def _pin(sock: socket.socket, egress: Egress, **kwargs: Any) -> None:
        pinned.append(sock)
        if len(pinned) == 1:
            raise OSError("no route to the first address")

    monkeypatch.setattr(transport_module, "pin_socket_egress", _pin)
    sender = TcpOscSender(
        "stage.example",
        server.port,
        egress=Egress("eth1", "198.51.100.10"),
        resolve=lambda _host: ["127.0.0.1", "127.0.0.1"],
    )
    try:
        sender.send_message("/cue/1", [])
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and not server.frames:
            time.sleep(0.01)
    finally:
        sender.close()
    assert len(server.frames) == 1
    assert len(pinned) == 2
    assert pinned[0].fileno() == -1


def test_a_pinned_sender_that_reaches_no_address_closes_every_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    pinned: list[socket.socket] = []
    monkeypatch.setattr(transport_module, "pin_socket_egress", lambda sock, egress, **kwargs: pinned.append(sock))
    sender = TcpOscSender(
        "stage.example",
        _free_port(),
        egress=Egress("eth1", "198.51.100.10"),
        resolve=lambda _host: ["127.0.0.1", "127.0.0.1"],
    )
    with pytest.raises(ConnectionRefusedError):
        sender.send_message("/x", [])
    assert [sock.fileno() for sock in pinned] == [-1, -1]


def test_a_refused_pin_closes_the_socket_and_backs_off(monkeypatch: pytest.MonkeyPatch) -> None:
    sockets: list[socket.socket] = []

    def _refuse(sock: socket.socket, egress: Egress, **kwargs: Any) -> None:
        sockets.append(sock)
        raise InterfaceUnavailable(f"cannot send via {egress.iface}")

    monkeypatch.setattr(transport_module, "pin_socket_egress", _refuse)
    sender = TcpOscSender("127.0.0.1", _free_port(), egress=Egress("eth1", "198.51.100.10"))
    with pytest.raises(OSError, match="cannot send via eth1"):
        sender.send_message("/x", [])
    assert sockets[0].fileno() == -1
    with pytest.raises(OSError, match="backoff window"):
        sender.send_message("/x", [])
    assert len(sockets) == 1


def test_each_connection_looks_its_host_up_again(server: _LocalTcpServer) -> None:
    looked_up: list[str] = []

    def _resolve(host: str) -> list[str]:
        looked_up.append(host)
        return ["127.0.0.1"]

    sender = TcpOscSender("stage.example", server.port, resolve=_resolve)
    try:
        sender.send_message("/a", [])
        sender.send_message("/b", [])
        sender._mark_failed()
        sender._next_attempt_at = 0.0
        sender.send_message("/c", [])
    finally:
        sender.close()
    assert looked_up == ["stage.example", "stage.example"]


def test_a_host_without_an_address_fails_the_send_and_backs_off() -> None:
    sender = TcpOscSender("stage.example", 9000, resolve=lambda _host: [])
    with pytest.raises(OSError, match="'stage.example' has no address"):
        sender.send_message("/x", [])
    with pytest.raises(transport_module.TcpBackoffError):
        sender.send_message("/x", [])


def test_a_pinned_sender_leaves_ipv6_addresses_out() -> None:
    sender = TcpOscSender(
        "stage.example", 9000, egress=Egress("eth1", "198.51.100.10"), resolve=lambda _host: ["2001:db8::1"]
    )
    with pytest.raises(OSError, match="'stage.example' has no address"):
        sender.send_message("/x", [])
