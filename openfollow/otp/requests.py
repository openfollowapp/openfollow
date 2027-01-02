# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Answers OTP receivers that ask for the list of systems or the names of the points (E1.59, 7.2.2.2 and 7.3.2.2)."""

from __future__ import annotations

import contextlib
import logging
import random
import socket
import struct
import threading
import time
from collections.abc import Callable
from enum import Enum

from openfollow.net_egress import Egress, pin_socket_egress
from openfollow.net_utils import join_multicast_group_on_iface, multicast_iface_info, resolve_iface_ip
from openfollow.receive_gate import ReceiveGate
from openfollow.retry_backoff import retry_with_backoff

logger = logging.getLogger(__name__)

# OTP_SYSTEM_ADVERTISEMENT_MAX_BACKOFF and OTP_NAME_ADVERTISEMENT_MAX_BACKOFF, table A-29.
MAX_BACKOFF_S = 5.0
# Requests come from anyone on the network; past this many waiting answers a new asker has to ask again.
MAX_WAITING = 64
_JOIN_TIMEOUT_S = 1.0

_IDENTIFIER = b"OTP-E1.59\x00\x00\x00"
_ADVERTISEMENT_MESSAGE = 0x0002
_LIST = 0x0001
_LAYERS_AT = 79  # past the OTP layer: advertisement layer, then the layer of the list
_SHORTEST = 96  # table 6-4
_RESPONSE = 0x80


class Request(Enum):
    """What a receiver asks for, by the vector of the advertisement layer."""

    NAMES = 0x0002
    SYSTEMS = 0x0003


def read_request(data: bytes) -> Request | None:
    """What *data* asks a sender for, or ``None``: an answer, another message, or none of OTP."""
    if len(data) < _SHORTEST or not data.startswith(_IDENTIFIER):
        return None
    if struct.unpack_from("!H", data, 12)[0] != _ADVERTISEMENT_MESSAGE:
        return None
    wanted, _length, _reserved, layer, _length, options = struct.unpack_from("!HHIHHB", data, _LAYERS_AT)
    if layer != _LIST or options & _RESPONSE:
        return None
    try:
        return Request(wanted)
    except ValueError:
        return None


def open_sockets(group: str, port: int, iface: str, source_ip: str) -> tuple[socket.socket, socket.socket]:
    """A socket that hears *group* and one the answers leave by, both on the interface the sender uses."""
    info = multicast_iface_info(iface, source_ip if iface else resolve_iface_ip(source_ip))
    address = str(info.ip4_addrs[0].ip)
    with contextlib.ExitStack() as undo:
        hears = undo.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        # Other OTP software on this machine listens on the same port.
        hears.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        hears.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        hears.bind((group, port))
        join_multicast_group_on_iface(hears, group, address, info.machine_name)
        # Its own socket: one bound to a group has no address to send from.
        answers = undo.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        pin_socket_egress(answers, Egress(info.machine_name, address))
        undo.pop_all()
    return hears, answers


class RequestListener:
    """Hears requests on its own thread and answers each after a random delay, to the address and port it came from.

    One listener serves one start of the sender and is not started again. Without its
    socket the sender goes on: its lists are also sent every 10 s without a request.
    """

    def __init__(
        self,
        answer: Callable[[Request], list[bytes]],
        open_sockets: Callable[[], tuple[socket.socket, socket.socket]],
        *,
        delay: Callable[[], float] = lambda: random.uniform(0, MAX_BACKOFF_S),  # nosec B311 - spreads the answers
    ) -> None:
        self._answer = answer
        self._open_sockets = open_sockets
        self._delay = delay
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._gate: ReceiveGate | None = None
        # When each answer is due, kept over a reopen. By asker and question, so one that repeats itself gets one.
        self._waiting: dict[tuple[tuple[str, int], Request], float] = {}
        self._thread = threading.Thread(target=self._run, daemon=True, name="OTP-Requests")

    def start(self) -> None:
        self._thread.start()

    def reopen(self) -> None:
        """Take new sockets: an interface that was gone for a moment came back without the group."""
        with self._lock:
            if self._gate is not None:
                self._gate.stop()

    def stop(self) -> None:
        """End the thread, which closes the sockets; answers still waiting are dropped."""
        with self._lock:
            self._stopped.set()
            if self._gate is not None:
                self._gate.stop()
        if self._thread.ident is not None:
            self._thread.join(timeout=_JOIN_TIMEOUT_S)
            if self._thread.is_alive():
                logger.warning("OTP request thread did not stop within timeout")

    def _run(self) -> None:
        while not self._stopped.is_set():
            if not self._serve(1):
                retry_with_backoff(self._serve, self._stopped, first=2)

    def _serve(self, attempt: int) -> bool:
        """Open the sockets and answer until stopped or reopened; False when they do not open."""
        with contextlib.ExitStack() as sockets:
            try:
                hears, answers = self._open_sockets()
                sockets.enter_context(hears)
                sockets.enter_context(answers)
                hears.setblocking(False)
                answers.setblocking(False)  # askers out of reach fill its buffer, and a stop waits for this thread
                gate = ReceiveGate(hears)
            except Exception as exc:
                level = logging.WARNING if attempt == 1 else logging.DEBUG
                logger.log(level, "OTP requests of receivers stay unanswered (attempt %d): %s", attempt, exc)
                return False
            sockets.callback(gate.close)
            with self._lock:
                self._gate = gate
                if self._stopped.is_set():
                    return True
            if attempt > 1:
                logger.info("OTP requests of receivers are answered since attempt %d.", attempt)
            self._receive(gate, hears, answers)
            return True

    def _receive(self, gate: ReceiveGate, hears: socket.socket, answers: socket.socket) -> None:
        waiting = self._waiting
        while gate.wait(max(0.0, min(waiting.values()) - time.monotonic()) if waiting else None):
            with contextlib.suppress(OSError):  # a wait that ran out, or readiness without a datagram
                data, asker = hears.recvfrom(65535)
                wanted = read_request(data)
                if wanted is not None and len(waiting) < MAX_WAITING:
                    waiting.setdefault((asker, wanted), time.monotonic() + self._delay())
            now = time.monotonic()
            for key in [key for key, due in waiting.items() if due <= now]:
                del waiting[key]
                self._send(answers, *key)

    def _send(self, answers: socket.socket, asker: tuple[str, int], wanted: Request) -> None:
        # Never recorded as a fault of the output: whoever asked may be gone, or have made its address up.
        try:
            for payload in self._answer(wanted):
                answers.sendto(payload, asker)
        except Exception as exc:
            logger.debug("OTP request for %s not answered: %s", wanted.name.lower(), exc)
