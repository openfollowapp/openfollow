# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Trusted-time fetch (SNTP) and system-clock set via the privilege broker.

A Pi has no battery-backed RTC, so it boots with a stale clock (restored from
``fake-hwclock`` at last shutdown). When the show LAN briefly has internet,
fetch the real time over NTP and set the clock – this runs *before* any HTTPS
so TLS certificate validation isn't broken by a wildly wrong clock.
"""

from __future__ import annotations

import logging
import os
import socket
import struct
import time

from openfollow.privilege.broker import PrivilegeBroker, PrivilegeError
from openfollow.privilege.capabilities import SYSTEM_SET_CLOCK, CapabilityState

logger = logging.getLogger(__name__)

# Seconds between the NTP epoch (1900-01-01) and the Unix epoch (1970-01-01).
_NTP_EPOCH_OFFSET = 2_208_988_800
# NTP timestamps roll over every 2**32 s (~136 y). A value below the era-0/Unix
# boundary belongs to era 1 (post-2036-02-07); add this to land back in Unix
# time instead of computing a negative epoch.
_NTP_ERA1_OFFSET = 2**32 - _NTP_EPOCH_OFFSET
_NTP_PORT = 123

# Plausibility window for a fetched wall-clock time. A value outside it is a
# malformed / garbage reply, never a real drift correction, so we refuse to
# set the clock to it. Lower bound sits comfortably in the past (well before
# this code could run); upper bound guards a far-future garbage value.
_MIN_PLAUSIBLE_EPOCH = 1_735_689_600  # 2025-01-01T00:00:00Z
_MAX_PLAUSIBLE_EPOCH = 4_102_444_800  # 2100-01-01T00:00:00Z

# To the reference. Two stations on opposite sides of it stay within a quarter of a second of each other.
DRIFT_THRESHOLD_S = 0.12


def _ntp_to_unix(timestamp: bytes) -> float:
    """Convert a 64-bit NTP timestamp (seconds, fraction) to Unix epoch, era-aware.

    Values at/above the NTP epoch offset are era 0 (1968-2036); smaller values
    have wrapped into era 1 (2036-2172), so the feature keeps working past the
    2036-02-07 rollover instead of returning a negative epoch.
    """
    seconds, fraction = struct.unpack("!II", timestamp)
    era = -_NTP_EPOCH_OFFSET if seconds >= _NTP_EPOCH_OFFSET else _NTP_ERA1_OFFSET
    return float(seconds + era + fraction / 0x1_0000_0000)


def query_ntp(server: str, timeout: float = 5.0) -> float:
    """Return *server*'s current wall-clock time as Unix epoch seconds.

    Minimal SNTP client (RFC 4330): one UDP request; the reply's transmit
    timestamp plus half the time the packets were under way. Raises ``OSError`` (network) or ``ValueError``
    (empty server / malformed reply / spoofed reply); the caller swallows both.

    Anti-spoofing: the socket is ``connect()``-ed so the kernel only delivers
    datagrams from the queried server, and the request carries a random nonce
    in its transmit-timestamp field that the reply must echo back in its
    originate field – a blind off-path spoofer can't reproduce it.
    """
    server = (server or "").strip()
    if not server:
        raise ValueError("empty NTP server")
    nonce = os.urandom(8)
    request = bytearray(48)
    request[0] = 0x1B  # LI 0, VN 3, Mode 3 (client)
    request[40:48] = nonce  # transmit timestamp -> echoed into the reply's originate field
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.connect((server, _NTP_PORT))
        sent_at = time.monotonic()
        sock.send(bytes(request))
        data = sock.recv(48)
        round_trip = time.monotonic() - sent_at
    if len(data) < 48:
        raise ValueError(f"short NTP reply ({len(data)} bytes)")
    # Originate timestamp: bytes 24-31, must echo the nonce we sent.
    if data[24:32] != nonce:
        raise ValueError("NTP reply originate timestamp does not echo the request nonce")
    # Transmit timestamp: bytes 40-47, whole seconds in the first 4.
    if data[40:44] == bytes(4):
        raise ValueError("NTP reply has a zero transmit timestamp")
    transmitted = _ntp_to_unix(data[40:48])
    # The server held the request from its receive timestamp (bytes 32-39) on; a nonsense one counts as no time.
    held = transmitted - _ntp_to_unix(data[32:40])
    under_way = round_trip - held if 0 <= held <= round_trip else round_trip
    return transmitted + under_way / 2


def is_plausible_epoch(epoch: float) -> bool:
    """True when *epoch* falls inside the accepted clock-set window."""
    return _MIN_PLAUSIBLE_EPOCH <= epoch <= _MAX_PLAUSIBLE_EPOCH


def set_system_clock(broker: PrivilegeBroker | None, epoch: float) -> bool:
    """Set the system clock to *epoch* (Unix seconds) via ``date -s @<epoch>``, to the millisecond.

    Returns ``True`` on success. Returns ``False`` (logged, never raised) when
    the value is implausible, the broker is missing, the capability is not
    granted passwordless, or the command fails – the caller treats every
    non-success as a silent no-op.

    The capability is run ONLY when already ``PASSWORDLESS``: a background sync
    must never pop the operator password prompt. Until the sudoers drop-in is
    applied (Device page), auto time-sync simply no-ops.
    """
    if broker is None:
        return False
    if not is_plausible_epoch(epoch):
        logger.warning("Refusing to set the clock to an implausible epoch (%.3f).", epoch)
        return False
    if broker.state(SYSTEM_SET_CLOCK) is not CapabilityState.PASSWORDLESS:
        logger.debug("Clock-set not granted passwordless; skipping auto time-sync.")
        return False
    try:
        # ``allow_prompt=False``: if the grant vanished since the (cached) state
        # check, fail closed rather than pop a password dialog from this
        # background thread.
        broker.run(
            SYSTEM_SET_CLOCK,
            ["/usr/bin/date", "-s", f"@{epoch:.3f}"],
            reason="Sync system clock from a trusted time source",
            timeout=10,
            allow_prompt=False,
        )
    except PrivilegeError as exc:
        logger.debug("Clock-set failed: %s", exc)
        return False
    logger.info("System clock set from trusted time source (epoch %.3f).", epoch)
    return True
