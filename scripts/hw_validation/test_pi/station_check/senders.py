# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What the test Pi sends to the network, as another system there would."""

from __future__ import annotations

import contextlib
import socket
import threading
import time
from collections.abc import Iterator, Sequence

from .receivers import PSN_PORT
from .station import RigError

RATE = 60


@contextlib.contextmanager
def sending_psn(here: str, group: str, datagrams: Sequence[bytes], between: bytes) -> Iterator[None]:
    """Send ``datagrams`` 60 times a second inside the block, and ``between`` once a second, from address ``here``."""
    stop = threading.Event()
    failed: list[OSError] = []

    def send() -> None:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sender.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(here))
                count = 0
                while not stop.is_set():
                    for datagram in (between, *datagrams) if count % RATE == 0 else datagrams:
                        sender.sendto(datagram, (group, PSN_PORT))
                    count += 1
                    stop.wait(1 / RATE)
        except OSError as exc:
            failed.append(exc)

    thread = threading.Thread(target=send, daemon=True)
    try:
        thread.start()
        yield
    finally:
        stop.set()
        if thread.ident is not None:
            thread.join()
        if failed:  # what the check found without its packets says nothing about OpenFollow
            raise RigError(f"the test Pi could not send PSN: {failed[0]}") from failed[0]


def ask(here: str, group: str, port: int, questions: Sequence[bytes], seconds: float) -> list[tuple[float, bytes, str]]:
    """Send ``questions`` to ``group`` from one socket, and give what comes back: after how long, what, from whom."""
    heard = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as asker:
            asker.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(here))
            asker.bind((here, 0))
            begun = time.monotonic()
            for question in questions:
                asker.sendto(question, (group, port))
            while (left := begun + seconds - time.monotonic()) > 0:
                asker.settimeout(left)
                with contextlib.suppress(TimeoutError):
                    data, (sender, _port) = asker.recvfrom(65535)
                    heard.append((time.monotonic() - begun, data, sender))
    except OSError as exc:
        raise RigError(f"the test Pi could not ask over the network: {exc}") from exc
    return heard


class OscSender:
    """Sends OSC packets as they are, all from one socket, so they arrive in their order."""

    def __init__(self, here: str, station: str, port: int) -> None:
        self._station, self._port = station, port
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(here))

    def __enter__(self) -> OscSender:
        return self

    def __exit__(self, *_: object) -> None:
        self._socket.close()

    def send(self, *packets: bytes, group: str = "") -> None:
        """Send to the station, or to a multicast ``group`` it listens to."""
        try:
            for packet in packets:
                self._socket.sendto(packet, (group or self._station, self._port))
        except OSError as exc:
            raise RigError(f"the test Pi could not send OSC: {exc}") from exc
