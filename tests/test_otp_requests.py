# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""What the OTP output answers a receiver that asks for its systems or the names of its points (E1.59, 7.2 and 7.3)."""

from __future__ import annotations

import contextlib
import errno
import logging
import socket
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from openfollow.otp import requests
from openfollow.otp import server as otp_server
from openfollow.otp.requests import Request, RequestListener, open_sockets, read_request
from openfollow.otp.server import OtpServer
from openfollow.psn.marker import Marker
from tests import _blind_otp
from tests._outside_packets import PACKETS

pytestmark = pytest.mark.unit

_BOUND_S = 5.0
_QUIET_S = 0.2
ASKS = {wanted: PACKETS[f"otp asks for {wanted.name.lower()}"].data for wanted in Request}


def _with(data: bytes, at: int, value: bytes) -> bytes:
    return data[:at] + value + data[at + len(value) :]


# -- what counts as a request ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("wanted", list(Request))
def test_a_request_of_outside_software_is_understood(wanted: Request) -> None:
    assert read_request(ASKS[wanted]) is wanted


@pytest.mark.parametrize("wanted", list(Request))
def test_what_a_sender_has_to_ignore_does_not_hide_a_request(wanted: Request) -> None:
    reserved_bits = _with(ASKS[wanted], 91, b"\x7f")
    assert read_request(reserved_bits) is wanted
    assert read_request(_with(ASKS[wanted], 92, b"\x01\x02\x03\x04")) is wanted
    assert read_request(_with(ASKS[wanted], 83, b"\x01\x02\x03\x04")) is wanted
    assert read_request(ASKS[wanted] + b"\x07") is wanted, "a list in a request"


@pytest.mark.parametrize("wanted", list(Request))
@pytest.mark.parametrize(
    ("at", "value"),
    [
        pytest.param(91, b"\x80", id="an answer"),
        pytest.param(0, b"PTO", id="not OTP"),
        pytest.param(12, b"\x00\x01", id="a transform message"),
        pytest.param(79, b"\x00\x01", id="the modules of a receiver"),
        pytest.param(79, b"\x00\x04", id="an unknown advertisement"),
        pytest.param(87, b"\x00\x02", id="an unknown list"),
    ],
)
def test_what_is_no_request_is_left_alone(wanted: Request, at: int, value: bytes) -> None:
    assert read_request(_with(ASKS[wanted], at, value)) is None


@pytest.mark.parametrize("length", [0, 1, 12, 79, 91, 95])
def test_a_request_cut_short_is_left_alone(length: int) -> None:
    assert read_request(ASKS[Request.NAMES][:length]) is None


@pytest.mark.parametrize("label", sorted(label for label in PACKETS if "otp" in label and "asks" not in label))
def test_nothing_a_sender_sends_is_taken_for_a_request(label: str) -> None:
    assert read_request(PACKETS[label].data) is None


# -- hearing and answering ---------------------------------------------------------------------------------------------


def _udp() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(_BOUND_S)
    return sock


class _Wire:
    """The sockets of a listener on loopback, and a receiver that asks."""

    def __init__(self) -> None:
        self.opened: list[tuple[socket.socket, socket.socket]] = []
        self.address: tuple[str, int] = ("", 0)
        self.fails = 0
        self.ready = threading.Event()
        self.receiver = _udp()

    def open(self, *_args: object) -> tuple[socket.socket, socket.socket]:
        if self.fails:
            self.fails -= 1
            raise OSError("Address already in use")
        hears, answers = _udp(), _udp()
        self.opened.append((hears, answers))
        self.address = hears.getsockname()
        self.ready.set()
        return hears, answers

    def ask(self, data: bytes, receiver: socket.socket | None = None) -> None:
        assert self.ready.wait(_BOUND_S)
        (receiver or self.receiver).sendto(data, self.address)

    def answer(self, receiver: socket.socket | None = None) -> bytes:
        return (receiver or self.receiver).recvfrom(65535)[0]

    def expect_silence(self) -> None:
        self.receiver.settimeout(_QUIET_S)
        with pytest.raises(TimeoutError):
            self.receiver.recvfrom(65535)
        self.receiver.settimeout(_BOUND_S)


@pytest.fixture
def wire() -> Iterator[_Wire]:
    wire = _Wire()
    with wire.receiver:
        yield wire


@contextlib.contextmanager
def _listening(
    wire: _Wire, answer: Callable[[Request], list[bytes]], delay: Callable[[], float] = lambda: 0.0
) -> Iterator[RequestListener]:
    listener = RequestListener(answer, wire.open, delay=delay)
    listener.start()
    try:
        yield listener
    finally:
        listener.stop()


def _echo(wanted: Request) -> list[bytes]:
    return [wanted.name.encode(), b"and page 2"]


def test_each_request_is_answered_to_the_address_and_port_it_came_from(wire: _Wire) -> None:
    with _udp() as other, _listening(wire, _echo):
        wire.ask(ASKS[Request.NAMES])
        wire.ask(ASKS[Request.SYSTEMS], other)
        assert [wire.answer(), wire.answer()] == [b"NAMES", b"and page 2"]
        assert [wire.answer(other), wire.answer(other)] == [b"SYSTEMS", b"and page 2"]


def test_an_answer_of_another_sender_is_not_answered(wire: _Wire) -> None:
    with _listening(wire, _echo):
        wire.ask(_with(ASKS[Request.NAMES], 91, b"\x80"))
        wire.ask(b"")
        wire.ask(ASKS[Request.SYSTEMS])
        assert wire.answer() == b"SYSTEMS"


def test_an_answer_waits_for_its_delay_and_a_later_request_does_not_reset_it(wire: _Wire) -> None:
    delays = iter([0.3, 0.0])
    with _listening(wire, lambda wanted: [wanted.name.encode()], lambda: next(delays)):
        asked = time.monotonic()
        wire.ask(ASKS[Request.NAMES])
        wire.ask(ASKS[Request.SYSTEMS])
        assert wire.answer() == b"SYSTEMS"
        assert wire.answer() == b"NAMES"
        assert time.monotonic() - asked >= 0.3


def test_a_receiver_that_repeats_its_request_gets_one_answer(wire: _Wire) -> None:
    with _listening(wire, lambda _wanted: [b"once"], lambda: 0.1):
        for _ in range(5):
            wire.ask(ASKS[Request.NAMES])
        assert wire.answer() == b"once"
        wire.expect_silence()
        wire.ask(ASKS[Request.NAMES])
        assert wire.answer() == b"once", "asking again later is answered again"


def test_a_repeated_request_does_not_put_its_answer_off(wire: _Wire) -> None:
    delays = iter([0.1, 60.0])
    with _listening(wire, lambda _wanted: [b"once"], lambda: next(delays, 60.0)):
        wire.ask(ASKS[Request.NAMES])
        wire.ask(ASKS[Request.NAMES])
        assert wire.answer() == b"once"


def test_a_flood_of_askers_keeps_a_bounded_number_waiting(wire: _Wire, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(requests, "MAX_WAITING", 1)
    with _udp() as other, _listening(wire, _echo, lambda: 0.2):
        wire.ask(ASKS[Request.NAMES], other)
        wire.ask(ASKS[Request.NAMES])
        assert wire.answer(other) == b"NAMES"
        wire.expect_silence()
        wire.ask(ASKS[Request.NAMES])
        assert wire.answer() == b"NAMES", "there is room again"


def test_an_answer_that_cannot_be_sent_does_not_end_the_listener(wire: _Wire, caplog: pytest.LogCaptureFixture) -> None:
    failed: list[Request] = []

    def answer(wanted: Request) -> list[bytes]:
        if not failed:
            failed.append(wanted)
            raise ValueError("no such page")
        return [b"fine"]

    with caplog.at_level(logging.DEBUG, "openfollow"), _listening(wire, answer):
        wire.ask(ASKS[Request.NAMES])
        while not failed:
            time.sleep(0.001)
        wire.ask(ASKS[Request.NAMES])
        assert wire.answer() == b"fine"
    assert not [record for record in caplog.records if record.levelno > logging.DEBUG]


def test_the_delay_spreads_over_the_five_seconds_of_the_standard(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[float, float]] = []
    monkeypatch.setattr(requests.random, "uniform", lambda low, high: asked.append((low, high)) or 1.5)
    assert RequestListener(_echo, MagicMock())._delay() == 1.5
    assert asked == [(0, 5.0)]


# -- starting and stopping ---------------------------------------------------------------------------------------------


def test_stop_ends_the_thread_closes_the_sockets_and_drops_what_waits(wire: _Wire) -> None:
    with _listening(wire, _echo, lambda: 60.0) as listener:
        wire.ask(ASKS[Request.NAMES])
        begun = time.monotonic()
        listener.stop()
        assert time.monotonic() - begun < 0.9, "the stop waited for the answer"
    assert not listener._thread.is_alive()
    assert [sock.fileno() for pair in wire.opened for sock in pair] == [-1, -1]
    wire.expect_silence()


def test_stop_before_start_is_safe() -> None:
    RequestListener(_echo, MagicMock()).stop()


def test_a_stop_while_the_sockets_open_answers_nothing(wire: _Wire) -> None:
    opening, go_on = threading.Event(), threading.Event()

    def slow() -> tuple[socket.socket, socket.socket]:
        pair = wire.open()
        opening.set()
        assert go_on.wait(_BOUND_S)
        return pair

    listener = RequestListener(_echo, slow, delay=lambda: 0.0)
    listener.start()
    assert opening.wait(_BOUND_S)
    wire.ask(ASKS[Request.NAMES])
    stopper = threading.Thread(target=listener.stop)
    stopper.start()
    assert listener._stopped.wait(_BOUND_S)
    go_on.set()
    stopper.join(_BOUND_S)
    assert not listener._thread.is_alive()
    wire.expect_silence()


def test_an_answer_never_waits_for_the_network(wire: _Wire) -> None:
    with _listening(wire, _echo):
        wire.ask(ASKS[Request.NAMES])
        wire.answer()
        assert wire.opened[0][1].gettimeout() == 0.0


def test_reopening_takes_new_sockets_and_closes_the_old(wire: _Wire) -> None:
    with _listening(wire, _echo) as listener:
        assert wire.ready.wait(_BOUND_S)
        wire.ask(ASKS[Request.NAMES])
        assert wire.answer() == b"NAMES", "it listens"
        wire.answer()
        wire.ready.clear()
        listener.reopen()
        wire.ask(ASKS[Request.SYSTEMS])
        assert wire.answer() == b"SYSTEMS"
        assert len(wire.opened) == 2
        assert [sock.fileno() for sock in wire.opened[0]] == [-1, -1]


def test_an_answer_that_waits_outlives_a_reopening(wire: _Wire) -> None:
    drawn = threading.Event()

    def delay() -> float:
        drawn.set()
        return 0.2

    with _listening(wire, _echo, delay) as listener:
        wire.ask(ASKS[Request.NAMES])
        assert drawn.wait(_BOUND_S)
        wire.ready.clear()
        listener.reopen()
        assert wire.ready.wait(_BOUND_S)
        assert wire.answer() == b"NAMES"


def test_reopening_before_a_start_or_after_a_stop_opens_nothing(wire: _Wire) -> None:
    listener = RequestListener(_echo, wire.open)
    listener.reopen()
    listener.start()
    assert wire.ready.wait(_BOUND_S)
    listener.stop()
    listener.reopen()
    assert not listener._thread.is_alive()
    assert len(wire.opened) == 1


def test_a_thread_that_does_not_end_is_logged(
    wire: _Wire, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(requests, "_JOIN_TIMEOUT_S", 0.01)
    hangs, go_on = threading.Event(), threading.Event()

    def answer(_wanted: Request) -> list[bytes]:
        hangs.set()
        go_on.wait(_BOUND_S)
        return []

    with _listening(wire, answer) as listener:
        wire.ask(ASKS[Request.NAMES])
        assert hangs.wait(_BOUND_S)
        listener.stop()
        assert "did not stop within timeout" in caplog.text
        go_on.set()
        listener._thread.join(_BOUND_S)
        assert not listener._thread.is_alive()


def test_a_port_in_use_is_tried_again_and_said_once(
    wire: _Wire, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("openfollow.retry_backoff.RETRY_BACKOFF_S", 0.001)
    wire.fails = 3
    with caplog.at_level(logging.INFO, "openfollow"), _listening(wire, _echo):
        wire.ask(ASKS[Request.NAMES])
        assert wire.answer() == b"NAMES"
    assert [record.getMessage() for record in caplog.records] == [
        "OTP requests of receivers stay unanswered (attempt 1): Address already in use",
        "OTP requests of receivers are answered since attempt 4.",
    ]


def test_a_failed_gate_closes_the_sockets(wire: _Wire, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(requests, "ReceiveGate", MagicMock(side_effect=OSError("too many open files")))
    assert RequestListener(_echo, wire.open)._serve(1) is False
    assert [sock.fileno() for pair in wire.opened for sock in pair] == [-1, -1]


# -- the sockets -------------------------------------------------------------------------------------------------------


class _Socket:
    """Records what is done to it; *broken* names a call that fails."""

    def __init__(self, broken: str) -> None:
        self.broken, self.done, self.closed = broken, [], False

    def __enter__(self) -> _Socket:
        return self

    def __exit__(self, *_: object) -> None:
        self.closed = True

    def setsockopt(self, *option: Any) -> None:
        self._do("option", option)

    def bind(self, address: tuple[str, int]) -> None:
        self._do("bind", address)

    def _do(self, what: str, value: Any) -> None:
        if what == self.broken:
            raise OSError("refused")
        self.done.append((what, value))


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A host whose interface en0 has the address 192.0.2.10, and every socket opened there."""
    host = SimpleNamespace(sockets=[], broken="", joined=[], pinned=[], asked=[])

    def new(*_args: object) -> _Socket:
        host.sockets.append(_Socket(host.broken))
        return host.sockets[-1]

    def info(iface: str, address: str) -> SimpleNamespace:
        host.asked.append((iface, address))
        return SimpleNamespace(machine_name="en0", ip4_addrs=(SimpleNamespace(ip="192.0.2.10"),))

    def pin(sock: _Socket, egress: Any) -> None:
        if host.broken == "pin":
            raise OSError("refused")
        host.pinned.append((sock, egress.iface, egress.address))

    monkeypatch.setattr(requests.socket, "socket", new)
    monkeypatch.setattr(requests, "multicast_iface_info", info)
    monkeypatch.setattr(requests, "resolve_iface_ip", lambda configured: configured or "192.0.2.1")
    monkeypatch.setattr(
        requests, "join_multicast_group_on_iface", lambda sock, *where: host.joined.append((sock, *where))
    )
    monkeypatch.setattr(requests, "pin_socket_egress", pin)
    return host


@pytest.mark.parametrize(
    ("iface", "source_ip", "asked"),
    [
        pytest.param("en0", "192.0.2.10", ("en0", "192.0.2.10"), id="by name"),
        pytest.param("", "192.0.2.10", ("", "192.0.2.10"), id="by address"),
        pytest.param("", "", ("", "192.0.2.1"), id="automatic"),
    ],
)
def test_requests_are_heard_and_answered_on_the_interface_of_the_sender(
    host: SimpleNamespace, iface: str, source_ip: str, asked: tuple[str, str]
) -> None:
    hears, answers = open_sockets("239.159.2.1", 5568, iface, source_ip)
    assert host.asked == [asked]
    assert ("bind", ("239.159.2.1", 5568)) in hears.done
    assert host.joined == [(hears, "239.159.2.1", "192.0.2.10", "en0")]
    assert host.pinned == [(answers, "en0", "192.0.2.10")]
    assert not hears.closed and not answers.closed


def test_the_port_is_shared_with_other_otp_software(host: SimpleNamespace) -> None:
    hears, _ = open_sockets("239.159.2.1", 5568, "en0", "192.0.2.10")
    shared = [("option", (socket.SOL_SOCKET, option, 1)) for option in (socket.SO_REUSEADDR, socket.SO_REUSEPORT)]
    assert hears.done[:2] == shared, "before the bind"


@pytest.mark.parametrize("broken", ["bind", "pin"])
def test_sockets_that_do_not_open_are_closed(host: SimpleNamespace, broken: str) -> None:
    host.broken = broken
    with pytest.raises(OSError, match="refused"):
        open_sockets("239.159.2.1", 5568, "en0", "192.0.2.10")
    assert host.sockets and all(sock.closed for sock in host.sockets)


# -- the OTP output ----------------------------------------------------------------------------------------------------


@pytest.fixture
def output(wire: _Wire, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., OtpServer]]:
    """Starts a sender whose multicast goes nowhere and whose requests come from *wire*, answered at once."""
    started: list[OtpServer] = []
    monkeypatch.setattr("openfollow.net_utils.multicast_tx_socket", lambda *_: contextlib.nullcontext(MagicMock()))
    monkeypatch.setattr(requests, "MAX_BACKOFF_S", 0.0)
    wire.where = []  # type: ignore[attr-defined]

    def opened(*where: object) -> tuple[socket.socket, socket.socket]:
        wire.where.append(where)  # type: ignore[attr-defined]
        return wire.open()

    monkeypatch.setattr(otp_server, "open_sockets", opened)

    def start(names: dict[int, str], **settings: Any) -> OtpServer:
        server = OtpServer(**{"system_name": "A station", "system_number": 7, **settings})
        for number, name in names.items():
            marker = Marker(number, name)
            marker.set_pos(1.0, 2.0, 3.0)
            server.register_marker(marker)
        started.append(server)
        server.start()
        return server

    yield start
    for server in started:
        server.stop()


def _names(packet: dict[str, Any]) -> list[tuple[int, int, int, str]]:
    layer = packet["name_advertisement_layer"]
    keys = ("system_number", "group_number", "point_number", "point_name")
    return [tuple(point[key] for key in keys) for point in layer["list_of_address_point_descriptions"]]  # type: ignore[misc]


def test_a_receiver_gets_the_names_of_the_markers(wire: _Wire, output: Callable[..., OtpServer]) -> None:
    output({9: "Hamlet", 2: "Ophelia"})
    wire.ask(ASKS[Request.NAMES])
    packet = _blind_otp.read_otp(wire.answer())
    assert packet["message_type"] == "name_advertisement"
    assert packet["otp_layer"]["component_name"] == "A station"
    assert _names(packet) == [(7, 1, 2, "Ophelia"), (7, 1, 9, "Hamlet")]


def test_a_receiver_gets_the_number_of_the_system(wire: _Wire, output: Callable[..., OtpServer]) -> None:
    output({1: "Hamlet"})
    wire.ask(ASKS[Request.SYSTEMS])
    packet = _blind_otp.read_otp(wire.answer())
    assert packet["message_type"] == "system_advertisement"
    assert list(packet["system_advertisement_layer"]["list_of_system_numbers"]) == [7]


def test_an_answer_is_marked_as_one(wire: _Wire, output: Callable[..., OtpServer]) -> None:
    output({1: "Hamlet"})
    for wanted in Request:
        wire.ask(ASKS[wanted])
        answer = wire.answer()
        assert answer[91] == 0x80
        assert read_request(answer) is None


def test_many_names_come_in_pages_of_one_folio(wire: _Wire, output: Callable[..., OtpServer]) -> None:
    output({number: f"Marker {number}" for number in range(1, 51)})
    wire.ask(ASKS[Request.NAMES])
    pages = [_blind_otp.read_otp(wire.answer()) for _ in range(2)]
    layers = [page["otp_layer"] for page in pages]
    assert [(layer["page"], layer["last_page"]) for layer in layers] == [(0, 1), (1, 1)]
    assert layers[0]["folio_number"] == layers[1]["folio_number"]
    assert [point[2] for page in pages for point in _names(page)] == list(range(1, 51))


def test_answers_and_the_regular_lists_share_one_count(wire: _Wire, output: Callable[..., OtpServer]) -> None:
    server = output({1: "Hamlet"})
    folios = []
    for wanted in (Request.NAMES, Request.NAMES, Request.SYSTEMS):
        wire.ask(ASKS[wanted])
        folios.append(_blind_otp.read_otp(wire.answer())["otp_layer"]["folio_number"])
    assert folios[1] == folios[0] + 1
    sent: list[bytes] = []
    server._send = lambda data, *_: sent.append(data)  # type: ignore[method-assign]
    server._send_advertisement_packets()
    counts = {p["message_type"]: p["otp_layer"]["folio_number"] for p in map(_blind_otp.read_otp, sent)}
    assert counts["name_advertisement"] == folios[1] + 1
    assert counts["system_advertisement"] == folios[2] + 1


def test_names_that_cannot_be_encoded_are_counted_and_the_next_request_is_answered(
    wire: _Wire, output: Callable[..., OtpServer], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    output({1: "Hamlet"})
    with monkeypatch.context() as patched:
        patched.setattr(
            otp_server, "encode_otp_name_advertisement_packet", MagicMock(side_effect=ValueError("too long"))
        )
        wire.ask(ASKS[Request.NAMES])
        wire.expect_silence()
    assert "OTP name advertisement folio dropped" in caplog.text
    wire.ask(ASKS[Request.NAMES])
    assert _names(_blind_otp.read_otp(wire.answer())) == [(7, 1, 1, "Hamlet")]


def test_a_station_that_sends_no_marker_stays_silent(wire: _Wire, output: Callable[..., OtpServer]) -> None:
    output({})
    for wanted in Request:
        wire.ask(ASKS[wanted])
    wire.expect_silence()


def test_a_new_name_of_the_station_is_in_the_next_answer(wire: _Wire, output: Callable[..., OtpServer]) -> None:
    output({1: "Hamlet"}).update_system_name("Renamed")
    wire.ask(ASKS[Request.SYSTEMS])
    assert _blind_otp.read_otp(wire.answer())["otp_layer"]["component_name"] == "Renamed"


def test_a_change_of_the_settings_moves_the_listener(wire: _Wire, output: Callable[..., OtpServer]) -> None:
    server = output({1: "Hamlet"}, source_iface="en0", source_ip="192.0.2.10")
    assert wire.ready.wait(_BOUND_S)
    wire.ready.clear()
    server.restart(
        system_name="A station", system_number=8, port=5600, source_ip="192.0.2.20", priority=100, source_iface="en1"
    )
    wire.ask(ASKS[Request.SYSTEMS])
    assert list(_blind_otp.read_otp(wire.answer())["system_advertisement_layer"]["list_of_system_numbers"]) == [8]
    assert wire.where == [  # type: ignore[attr-defined]
        ("239.159.2.1", 5568, "en0", "192.0.2.10"),
        ("239.159.2.1", 5600, "en1", "192.0.2.20"),
    ]
    assert [sock.fileno() for sock in wire.opened[0]] == [-1, -1]


def test_an_output_that_reopens_its_socket_after_a_failed_send_listens_anew(
    wire: _Wire, output: Callable[..., OtpServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(otp_server, "_SOCKET_RETRY_DELAY", 0.001)
    server = output({1: "Hamlet"})
    wire.ask(ASKS[Request.SYSTEMS])
    wire.answer()
    wire.ready.clear()
    server._handle_send_error(OSError(errno.ENETDOWN, "Network is down"))
    wire.ask(ASKS[Request.SYSTEMS])
    assert _blind_otp.read_otp(wire.answer())["message_type"] == "system_advertisement"
    assert len(wire.opened) == 2


def test_a_stopped_output_hears_nothing(wire: _Wire, output: Callable[..., OtpServer]) -> None:
    server = output({1: "Hamlet"})
    assert wire.ready.wait(_BOUND_S)
    server.stop()
    assert [sock.fileno() for sock in wire.opened[0]] == [-1, -1]


def test_an_output_that_cannot_hear_requests_still_sends(wire: _Wire, output: Callable[..., OtpServer]) -> None:
    wire.fails = 1_000
    server = output({1: "Hamlet"})
    health = server.send_health
    bound = time.monotonic() + _BOUND_S
    while health.status().sent_total == 0 and time.monotonic() < bound:
        time.sleep(0.005)
    assert health.status().sent_total > 0
    assert health.status().failed_total == 0


def test_an_asker_that_cannot_be_reached_is_no_fault_of_the_output(
    wire: _Wire, output: Callable[..., OtpServer]
) -> None:
    server = output({1: "Hamlet"})
    assert wire.ready.wait(_BOUND_S)
    refuses = MagicMock()
    refuses.sendto.side_effect = OSError("No route to host")
    assert server._requests is not None
    server._requests._send(refuses, ("192.0.2.99", 1), Request.NAMES)
    assert refuses.sendto.called
    assert server.send_health.status().failed_total == 0
