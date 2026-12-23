# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Keeps the station's clock in step: with NTP, else a web browser, else another station.

Every station picks the same reference from what the discovery beacons carry
(``best_source``), so exactly one direct source leads and the others follow it.
A followed time is never offered on, which rules out chains and loops.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openfollow.net_utils import get_local_ipv4_addresses, is_private_peer_ip
from openfollow.privilege.capabilities import SYSTEM_SET_CLOCK, CapabilityState
from openfollow.runtime.time_sync import DRIFT_THRESHOLD_S, is_plausible_epoch, set_system_clock

if TYPE_CHECKING:
    from openfollow.privilege.broker import PrivilegeBroker
    from openfollow.web.discovery import PeerInfo

logger = logging.getLogger(__name__)

NTP = "ntp"
BROWSER = "browser"
_RANK = {BROWSER: 1, NTP: 2}
MAX_SOURCE_AGE_S = 24 * 3600.0
# Syncs this close count as equally old: a beacon's age is a few ms off, and each station must pick the same one.
TIE_S = 5.0
# How far a clock this application cannot set, or a second source, may be off before it is reported.
TOLERANCE_S = 2.0

STATE_FILE = "clock-source.json"
_TICK_S = 2.0
# A browser waits until every station in reach had time to send its beacon (three intervals).
_LISTEN_FIRST_S = 6.0
_REPORT_VALID_S = 10.0
_OS_CHECK_S = 30.0
_SET_RETRY_S = 60.0
_MAX_SET_LEAD_S = 1.0


def steady_now() -> float:
    """Seconds on a clock no correction moves and suspend does not stop; the same for every process of one boot."""
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


@dataclass(frozen=True)
class ClockSource:
    """A direct time source: the wall clock it gives is ``offset + steady_now()``."""

    kind: str
    offset: float
    synced_at: float  # steady
    station: str = ""  # the holder's id in the beacon
    name: str = ""
    ip: str = ""

    def valid(self, now: float) -> bool:
        return self.kind in _RANK and now - self.synced_at <= MAX_SOURCE_AGE_S


def best_source(sources: Iterable[ClockSource]) -> ClockSource | None:
    """The one every station follows: the highest rank, then the oldest sync, then the lowest station id."""
    candidates = list(sources)
    if not candidates:
        return None
    rank = max(_RANK[source.kind] for source in candidates)
    equal = [source for source in candidates if _RANK[source.kind] == rank]
    oldest = min(source.synced_at for source in equal)
    return min((s for s in equal if s.synced_at - oldest <= TIE_S), key=lambda s: (s.station, s.ip))


def os_reports_synchronised() -> bool:
    """Whether the system keeps its clock by NTP itself. macOS has no unprivileged answer and counts as yes."""
    if sys.platform == "darwin":
        return True
    if not sys.platform.startswith("linux"):
        return False
    try:
        result = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() == "yes"


def read_boot_id(path: Path = Path("/proc/sys/kernel/random/boot_id")) -> str:
    """This boot's id; ``""`` where the system has none, and then no source outlives the process."""
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return ""


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


class ClockSync:
    """Holds this station's direct source, picks the reference and sets the clock by it.

    One worker thread evaluates and sets. The web and beacon threads only leave
    a browser report or read what the last evaluation published.
    """

    def __init__(
        self,
        broker: PrivilegeBroker | None,
        peers: Callable[[], Iterable[PeerInfo]],
        listening: Callable[[], bool],
        *,
        set_clock: Callable[[PrivilegeBroker | None, float], bool] = set_system_clock,
        os_synchronised: Callable[[], bool] = os_reports_synchronised,
        boot_id: Callable[[], str] = read_boot_id,
        local_ips: Callable[[], set[str]] = get_local_ipv4_addresses,
        steady: Callable[[], float] = steady_now,
        wall: Callable[[], float] = time.time,
        platform: str = sys.platform,
        station: str = "",
    ) -> None:
        self._broker = broker
        self._peers = peers
        self._listening = listening  # whether the other stations' beacons can arrive
        self._set_clock = set_clock
        self._os_synchronised = os_synchronised
        self._boot_id = boot_id
        self._local_ips = local_ips
        self._steady = steady
        self._wall = wall
        self._linux = platform.startswith("linux")
        self._station = station or secrets.token_hex(4)

        self._lock = threading.Lock()  # held across an evaluation, the clock-set included
        self._own: ClockSource | None = None
        self._own_is_os = False
        self._os_checked_at: float | None = None
        self._os_synced = False
        self._set_retry_at = float("-inf")
        self._set_lead = 0.0  # how long a clock-set takes to act, measured at each one
        self._listening_since: float | None = None
        self._state_path: Path | None = None
        self._saved: ClockSource | None = None

        # Published whole for the web and beacon threads.
        self._report: tuple[float, float] | None = None  # (offset, received at)
        self._reference: ClockSource | None = None
        self._offered: ClockSource | None = None
        self._unset: ClockSource | None = None  # its own source, while the clock could not be set by it
        self._blocked = ""
        self._conflicts: tuple[ClockSource, ...] = ()
        self._correction: tuple[float, ClockSource, float] | None = None  # (seconds, source, at)

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    # ----- lifecycle -----------------------------------------------------

    def start(self, state_path: Path | None = None) -> None:
        """Take back the source this boot already had, then evaluate every two seconds."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._state_path = state_path
        with self._lock:
            self._own = self._saved = self._load()
        self._stop_event = stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(stop_event,), daemon=True, name="ClockSync")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _run(self, stop_event: threading.Event) -> None:
        while True:
            try:
                self.evaluate()
            except Exception:
                logger.exception("clock sync evaluation failed")
            if stop_event.wait(_TICK_S):
                return

    # ----- what the sources deliver --------------------------------------

    def report_browser(self, epoch: float, address: str) -> bool:
        """Take a browser's clock; ``False`` for one that runs on a station, which only shows that station's clock."""
        try:
            on_station = ipaddress.ip_address(address).is_loopback
        except ValueError:
            return False
        if on_station or address in self._local_ips() or any(peer.ip == address for peer in self._peers()):
            return False
        now = self._steady()
        self._report = (epoch - now, now)
        return True

    def ntp_answer(self, epoch: float) -> str:
        """Take the NTP server's time as this station's source; what came of it, for the diagnostics bundle."""
        drift = abs(epoch - self._wall())
        now = self._steady()
        with self._lock:
            before = self._correction
            self._own = ClockSource(NTP, epoch - now, now, self._station)
            self._evaluate_locked()
            unset, reference, corrected = self._unset, self._reference, self._correction is not before
        if unset is not None:
            return f"answered, but the clock was NOT set (drift {drift:.1f}s): {self._blocked}"
        if reference is not None and reference.ip:
            return f"answered (drift {drift:.1f}s); following the older NTP sync of {reference.name or reference.ip}"
        if drift <= DRIFT_THRESHOLD_S:
            return f"clock within {drift:.2f}s of NTP; not set"
        if corrected:
            return f"clock set (drift was {drift:.1f}s)"
        return f"answered (drift {drift:.1f}s); the system's own NTP sync stands"

    # ----- evaluation ----------------------------------------------------

    def evaluate(self) -> None:
        with self._lock:
            self._evaluate_locked()

    def _evaluate_locked(self) -> None:
        now = self._steady()
        self._refresh_os(now)
        if self._own is not None and not self._own.valid(now):
            self._own = None
        if not self._listening():
            self._listening_since = None
        elif self._listening_since is None:
            self._listening_since = now
        peers = self._peer_sources(now)
        sources = [*([self._own] if self._own else []), *peers]
        if self._own_is_os and self._linux:
            # Setting this clock by another station would only have the system's NTP client set it back.
            reference = self._own
        else:
            reference = best_source(sources)
        if reference is None:
            reference = self._own = self._claim_browser(now)
        on_time = reference is None or self._follow(reference)
        if on_time:
            self._blocked = ""
        # With its clock wrong the station has nothing to offer; the source stays, so the set is tried again.
        self._unset = reference if reference is self._own and not on_time else None
        self._reference = reference if self._unset is None else None
        self._offered = self._reference if self._reference is self._own else None
        self._conflicts = self._conflicting(self._reference, sources)
        self._save(None if self._own_is_os else self._own)

    def _refresh_os(self, now: float) -> None:
        if self._os_checked_at is None or now - self._os_checked_at >= _OS_CHECK_S:
            self._os_synced = self._os_synchronised()
            self._os_checked_at = now
        if self._os_synced:
            self._own = ClockSource(NTP, self._wall() - self._steady(), now, self._station)
        self._own_is_os = self._os_synced

    def _peer_sources(self, now: float) -> list[ClockSource]:
        return [
            peer.clock
            for peer in self._peers()
            if peer.clock is not None and peer.clock.valid(now) and is_private_peer_ip(peer.ip)
        ]

    def _claim_browser(self, now: float) -> ClockSource | None:
        report = self._report
        since = self._listening_since
        if report is None or since is None or now - since < _LISTEN_FIRST_S:
            return None
        self._report = None
        offset, at = report
        # Held no longer than the wait above, so a page opened during it still counts.
        if now - at > _REPORT_VALID_S:
            return None
        return ClockSource(BROWSER, offset, at, self._station)

    def _follow(self, source: ClockSource) -> bool:
        """Whether the clock is within the threshold of *source*, set by it first when it is not."""
        drift = source.offset + self._steady() - self._wall()
        if abs(drift) <= (DRIFT_THRESHOLD_S if self._linux else TOLERANCE_S):
            return True
        if not self._linux:
            self._blocked = "macOS sets its own clock."
            return False
        if self._broker is None or self._broker.state(SYSTEM_SET_CLOCK) is not CapabilityState.PASSWORDLESS:
            self._blocked = "No permission to set the clock."
            return False
        if self._steady() < self._set_retry_at:
            return False
        if self._os_synchronised():
            # Its NTP client moved the clock since the last look; the next evaluation takes that as the source.
            self._os_checked_at = None
            return True
        blocked = "The clock could not be set exactly enough."
        for _ in range(2):  # the second one knows how long a set takes on this system
            if not self._set_clock(self._broker, source.offset + self._steady() + self._set_lead):
                blocked = "The system refused to set the clock."
                break
            left = source.offset + self._steady() - self._wall()
            self._set_lead = min(max(self._set_lead + left, 0.0), _MAX_SET_LEAD_S)
            # Setting the clock clears the system's own NTP state.
            self._os_checked_at = None
            self._correction = (drift, source, self._steady())
            if abs(left) <= DRIFT_THRESHOLD_S:
                logger.info("Clock corrected by %+.2f s (%s).", drift, source.name or source.ip or source.kind)
                return True
        self._blocked = blocked
        self._set_retry_at = self._steady() + _SET_RETRY_S
        return False

    @staticmethod
    def _conflicting(reference: ClockSource | None, sources: list[ClockSource]) -> tuple[ClockSource, ...]:
        if reference is None:
            return ()
        return tuple(
            source
            for source in sources
            if source is not reference
            and source.kind == reference.kind
            and abs(source.offset - reference.offset) > TOLERANCE_S
        )

    # ----- state across restarts of the application ----------------------

    def _load(self) -> ClockSource | None:
        if self._state_path is None:
            return None
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        boot = self._boot_id()
        if not isinstance(data, dict) or not boot or data.get("boot_id") != boot:
            return None
        kind, offset, synced_at = data.get("kind"), _finite(data.get("offset")), _finite(data.get("synced_at"))
        now = self._steady()
        if kind not in (NTP, BROWSER) or offset is None or synced_at is None or synced_at > now:
            return None
        if not is_plausible_epoch(offset + now):
            return None
        return ClockSource(kind, offset, synced_at, self._station)

    def _save(self, own: ClockSource | None) -> None:
        if own == self._saved or self._state_path is None:
            return
        self._saved = own
        boot = self._boot_id()
        if own is not None and boot:
            data = {"boot_id": boot, "kind": own.kind, "offset": own.offset, "synced_at": own.synced_at}
        else:
            data = {}
        tmp = self._state_path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except OSError as exc:
            logger.debug("Clock source not kept across a restart: %s", exc)

    # ----- published -----------------------------------------------------

    def beacon_fields(self) -> dict[str, Any]:
        """The beacon's time fields: the reference's time while this station offers one, else its clock."""
        offered, now = self._offered, self._steady()
        if offered is None or not offered.valid(now):
            return {"time": self._wall(), "time_source": "", "time_sync_age": 0.0, "time_station": self._station}
        return {
            "time": offered.offset + now,
            "time_source": offered.kind,
            "time_sync_age": max(0.0, now - offered.synced_at),
            "time_station": self._station,
        }

    def status(self) -> dict[str, Any]:
        """The ``clock`` block of ``/api/stats``; the page and the bundle read it too."""
        now, wall = self._steady(), self._wall()
        reference, unset, correction = self._reference, self._unset, self._correction
        shown = reference if reference is not None else unset
        return {
            "source": reference.kind if reference is not None else None,
            "peer": _peer_dict(reference),
            "age_s": max(0.0, now - reference.synced_at) if reference is not None else None,
            "difference_s": shown.offset + now - wall if shown is not None else None,
            "unset_source": unset.kind if unset is not None else None,
            "not_set_because": self._blocked,
            "last_correction": {
                "seconds": correction[0],
                "source": correction[1].kind,
                "peer": _peer_dict(correction[1]),
                "age_s": max(0.0, now - correction[2]),
            }
            if correction is not None
            else None,
            "disagreeing": [
                {"name": c.name, "ip": c.ip, "source": c.kind, "difference_s": c.offset - reference.offset}
                for c in self._conflicts
                if reference is not None
            ],
        }


def _peer_dict(source: ClockSource | None) -> dict[str, str] | None:
    if source is None or not source.ip:
        return None
    return {"name": source.name, "ip": source.ip}
