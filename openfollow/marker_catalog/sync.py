# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""UDP multicast sync for :class:`~openfollow.marker_catalog.MarkerCatalog`.

Mirrors the structure of :mod:`openfollow.web.discovery` (two daemon
threads, transient-errno recovery, identical multicast group at a
different port). Each station emits a heartbeat every 5 s carrying
the full catalog plus its own selection (controlled / viewer ids);
on local catalog edit, a smaller "delta" beacon is queued and
flushed after a short debounce.

A catalog too large for one sub-MTU datagram is split across several
beacons. Entries merge independently and idempotently on the receiver,
so every chunk is a complete beacon in its own right - there is no
sequencing and no reassembly.

Selection is broadcast for display ("controlled by: this station +
bright-fox") and for the control-conflict check (``control_conflicts``);
it's never applied as a remote write. So are the control values of each
controlled marker (move speed, speed range, prediction profile), which a
viewing station draws on that marker's card.

Versions order only the edits of stations in contact. So what a station brings
along when it joins one that has listened for longer never renames, recolours or
deletes a marker under control there: the controlling station keeps its entry
and stamps it anew for everybody.
"""

from __future__ import annotations

import bisect
import errno
import json
import logging
import math
import secrets
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from openfollow.marker_catalog.catalog import MarkerCatalog, MarkerEntry, _sanitize_text, entry_rank
from openfollow.net_utils import (
    InterfaceUnavailable,
    bind_multicast_send_iface,
    join_multicast_group_on_iface,
)
from openfollow.send_health import FailureCause, SendHealth

logger = logging.getLogger(__name__)


CATALOG_MCAST_GROUP = "239.255.50.50"
CATALOG_PORT = 50506
HEARTBEAT_INTERVAL = 5.0
DELTA_DEBOUNCE = 0.3
PEER_TIMEOUT = 15.0  # 3 missed heartbeats
# How much longer than another station one must have listened for the other to be the one joining.
JOIN_MARGIN_S = 30.0
# Bound on what a beacon says it has listened for, and on its length in one.
_MAX_LISTENING_S = 10**9
# Bound on the (station run, marker) pairs whose first heard entry is remembered.
_MAX_FIRST_HEARD = 65536

# Cap the untrusted-keyed peer-selection table so a flood of unique
# station_ids can't grow it without bound (mirrors web.discovery.MAX_PEERS).
MAX_PEER_SELECTIONS = 256
# Bound untrusted station_id / station_name length on intake; a real
# station_id is a UUID (~36 chars).
_STATION_ID_MAX_LEN = 128
_STATION_NAME_MAX_LEN = 128
_PEER_CAP_LOG_INTERVAL = 30.0
_INSTANCE_LEN = 16
_SAME_ID_LOG_INTERVAL = 3600.0

# Back-off prevents CPU spin on persistent send failures.
_SEND_ERROR_BACKOFF = HEARTBEAT_INTERVAL

# Longest the send loop sleeps in one go, so a repoint is acted on within this
# rather than at the next heartbeat.
_REPOINT_CHECK_INTERVAL_S = 0.5

# Reject packets larger than 60KB to prevent receive buffer exhaustion.
_MAX_RX_PACKET = 60 * 1024

# Receive-socket open retries. The budget has to outlast a DHCP re-lease
# (5-15s is normal), because that is exactly the window the retry exists to
# cover - a shorter one gives up in the case it was added for. A port that is
# permanently taken still stops rather than spinning for the whole show.
# One line per minute while an interface is out, per loop.
_IFACE_DOWN_LOG_INTERVAL_S = 60.0
_RX_OPEN_MAX_RETRIES = 30
_RX_OPEN_RETRY_S = 1.0

# Stay under a typical MTU so a beacon is never IP-fragmented on multicast.
_MAX_TX_PACKET = 1400
# ``json.dumps`` writes ", " between array items.
_JSON_ITEM_SEPARATOR_LEN = 2
# Chunks per heartbeat; the rest ride the following beats.
_MAX_HEARTBEAT_CHUNKS = 8
# Bytes the envelope must leave for entries, so a large selection can never
# squeeze the catalog out of its own beacon.
_MIN_ENTRY_BUDGET = 400
_CHUNK_LOG_INTERVAL = 30.0

_TRANSIENT_SEND_ERRNOS: frozenset[int] = frozenset(
    {
        errno.EADDRNOTAVAIL,
        errno.ENETUNREACH,
        errno.ENETDOWN,
        errno.EHOSTDOWN,
        errno.EHOSTUNREACH,
    }
)


# Profile names on the wire; anything else drops that marker's control values.
CONTROL_PROFILES: frozenset[str] = frozenset({"off", "slow", "medium", "fast"})
# Bound on a received speed, so a crafted value cannot widen the card's speed line.
_MAX_WIRE_SPEED = 1000.0
_MAX_ID_KEY_LEN = 10


@dataclass(frozen=True)
class ControlValues:
    """How a controlling station drives one marker: its card's speed, the speed range, the profile."""

    speed: float
    min_speed: float
    max_speed: float
    profile: str

    def to_wire(self) -> dict[str, object]:
        return {
            "speed": round(self.speed, 3),
            "min": round(self.min_speed, 3),
            "max": round(self.max_speed, 3),
            "profile": self.profile,
        }


@dataclass
class PeerSelection:
    """A peer's broadcast selection – displayed and checked for control conflicts, never applied."""

    station_id: str
    station_name: str
    controlled_ids: list[int] = field(default_factory=list)
    viewer_ids: list[int] = field(default_factory=list)
    last_seen: float = 0.0  # ``time.monotonic()``
    # Only for ids in ``controlled_ids``; a marker whose values were malformed has none.
    control_values: dict[int, ControlValues] = field(default_factory=dict)
    # The beacon's source address, which the peer's PSN viewer stream comes from too.
    address: str = ""


def _entry_to_dict(entry: MarkerEntry) -> dict[str, object]:
    return {
        "id": entry.id,
        "name": entry.name,
        "color": entry.color,
        "updated_at": entry.updated_at,
        "tombstone": entry.tombstone,
        "version": entry.version,
        "origin": entry.origin,
    }


def _entry_from_dict(raw: object) -> MarkerEntry | None:
    if not isinstance(raw, dict):
        return None
    # Require real bool; bool("false") is True in Python.
    tombstone_raw = raw.get("tombstone", False)
    tombstone = tombstone_raw if isinstance(tombstone_raw, bool) else False
    # Require a real int id from peers (matches MarkerEntry.__post_init__ and
    # load_catalog's on-disk path). ``int("5")`` / ``int(5.9)`` / ``int(True)``
    # would all coerce and let a malformed peer payload collide with a valid
    # marker id under LWW; reject instead of coercing.
    raw_id = raw.get("id", 0)
    if not isinstance(raw_id, int) or isinstance(raw_id, bool):
        return None
    # Pass version/origin raw; MarkerEntry.__post_init__ normalises both (caps
    # version, sanitises + length-bounds origin) for disk and wire alike.
    # Absent from old-format peers -> 0 / "" (sort below any real edit).
    try:
        return MarkerEntry(
            id=raw_id,
            name=raw.get("name", ""),
            color=str(raw.get("color", "#ffffff")),
            updated_at=float(raw.get("updated_at", 0.0)),
            tombstone=tombstone,
            version=raw.get("version", 0),
            origin=raw.get("origin", ""),
        )
    except (TypeError, ValueError, OverflowError):
        return None


def _build_beacon(
    *,
    kind: str,
    station_id: str,
    station_name: str,
    controlled_ids: list[int],
    viewer_ids: list[int],
    entries: list[MarkerEntry],
    instance: str = "",
    control_values: dict[int, ControlValues] | None = None,
    listening_s: int = 0,
) -> bytes:
    payload: dict[str, object] = {
        "type": "openfollow-markers",
        "kind": kind,
        "station_id": station_id,
        "instance": instance,
        "listening_s": listening_s,
        "station_name": station_name,
        "controlled_ids": list(controlled_ids),
        "viewer_ids": list(viewer_ids),
        "entries": [_entry_to_dict(e) for e in entries],
    }
    if control_values:
        payload["control_values"] = {str(mid): v.to_wire() for mid, v in control_values.items()}
    return json.dumps(payload).encode("utf-8")


def _chunk_entries(
    entries: list[MarkerEntry],
    budget: int,
) -> tuple[list[list[MarkerEntry]], list[int]]:
    """Split ``entries`` into groups whose JSON array body fits ``budget`` bytes.

    ``budget`` is the room the beacon envelope leaves for the array contents:
    each entry's serialised size plus the separator between items. Also returns
    the ids of entries too large to fit a group on their own: ``MarkerEntry``
    bounds ``name`` and ``origin`` in code points, but ``json.dumps`` escapes
    non-ASCII to 6-12 bytes apiece, so a bounded entry can still outgrow a whole
    datagram. Reporting them keeps one outsized entry from stalling the rest.
    """
    chunks: list[list[MarkerEntry]] = []
    skipped: list[int] = []
    current: list[MarkerEntry] = []
    used = 0
    for entry in entries:
        size = len(json.dumps(_entry_to_dict(entry)).encode("utf-8"))
        if size > budget:
            skipped.append(entry.id)
            continue
        extra = size if not current else size + _JSON_ITEM_SEPARATOR_LEN
        if used + extra > budget:
            chunks.append(current)
            current = [entry]
            used = size
            continue
        current.append(entry)
        used += extra
    if current:
        chunks.append(current)
    return chunks, skipped


def _fit_envelope(
    *,
    kind: str,
    station_id: str,
    station_name: object,
    controlled_ids: list[int],
    viewer_ids: list[int],
    instance: str = "",
    control_values: dict[int, ControlValues] | None = None,
) -> tuple[str, list[int], list[int], dict[int, ControlValues], bool]:
    """Shrink the beacon envelope until it leaves ``_MIN_ENTRY_BUDGET`` for entries.

    The envelope is as unbounded as the entry array was: a station viewing every
    marker on the LAN serialises hundreds of ids, which would otherwise crowd the
    catalog out of its own beacon or push the empty-entries shell past the cap and
    drop the beacon outright. Selection is never applied, so trimming ids (then the
    station name) degrades a peer's "controlled by" list and conflict check rather
    than stopping the catalog from syncing. Control values, display-only, go before
    any controlled id. Returns the fitted parts and whether anything was cut.
    """
    limit = _MAX_TX_PACKET - _MIN_ENTRY_BUDGET
    # The name comes from a caller-supplied provider, so it is sanitised rather
    # than trusted: a non-string return degrades to "" instead of raising out of
    # the send loop, which only recovers from OSError.
    name = _sanitize_text(station_name, _STATION_NAME_MAX_LEN)
    controlled = list(controlled_ids)
    viewer = list(viewer_ids)
    kept = set(controlled)
    values = {mid: v for mid, v in (control_values or {}).items() if mid in kept}
    trimmed = name != station_name

    def envelope_len() -> int:
        return len(
            _build_beacon(
                kind=kind,
                station_id=station_id,
                station_name=name,
                controlled_ids=controlled,
                viewer_ids=viewer,
                entries=[],
                instance=instance,
                control_values=values,
                listening_s=_MAX_LISTENING_S,
            )
        )

    # One pop per iteration, but only for selections far larger than any real
    # station's - a typical envelope clears the limit on the first check.
    while envelope_len() > limit:
        if viewer and len(viewer) >= len(controlled):
            viewer.pop()
        elif values:
            values.popitem()
        elif controlled:
            controlled.pop()
        elif name:
            name = name[: len(name) * 3 // 4]
        else:
            break  # station_id alone busts the limit; caller drops the beacon
        trimmed = True
    return name, controlled, viewer, values, trimmed


def _parse_beacon(data: bytes) -> dict[str, object] | None:
    """Parse an untrusted datagram. Returns ``None`` on any malformed input."""
    if len(data) > _MAX_RX_PACKET:
        return None
    try:
        decoded = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):  # also a number of 4300 digits, and nesting past the stack
        return None
    if not isinstance(decoded, dict):
        return None
    if decoded.get("type") != "openfollow-markers":
        return None
    return decoded


def _coerce_id_list(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    out: list[int] = []
    for v in value:
        if isinstance(v, bool) or not isinstance(v, int):
            continue
        if v < 1:
            continue
        out.append(v)
    return out


def _wire_speed(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Before ``float()``, which overflows on a huge int. NaN and infinity fail the range too.
    if not 0.0 <= value <= _MAX_WIRE_SPEED:
        return None
    return float(value)


def _control_values_from_wire(raw: object) -> ControlValues | None:
    if not isinstance(raw, dict):
        return None
    speed = _wire_speed(raw.get("speed"))
    lo = _wire_speed(raw.get("min"))
    hi = _wire_speed(raw.get("max"))
    profile = raw.get("profile")
    if speed is None or lo is None or hi is None or lo > hi:
        return None
    if not isinstance(profile, str) or profile not in CONTROL_PROFILES:
        return None
    return ControlValues(speed=speed, min_speed=lo, max_speed=hi, profile=profile)


def _coerce_listening_s(value: object) -> float:
    """Seconds a station says it has listened; 0 for one that says nothing usable."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= _MAX_LISTENING_S:
        return 0.0
    return float(value)


def _coerce_control_values(value: object, controlled_ids: list[int]) -> dict[int, ControlValues]:
    """A peer's control values, per marker: malformed entries and ids it does not control are dropped."""
    if not isinstance(value, dict):
        return {}
    controlled = set(controlled_ids)
    out: dict[int, ControlValues] = {}
    for key, raw in value.items():
        # Length first: ``int()`` raises past 4300 digits, which would end the receive thread.
        if not isinstance(key, str) or len(key) > _MAX_ID_KEY_LEN or not key.isascii() or not key.isdigit():
            continue
        marker_id = int(key)
        if marker_id not in controlled:
            continue
        values = _control_values_from_wire(raw)
        if values is not None:
            out[marker_id] = values
    return out


class MarkerCatalogSync:
    """Background multicast sync service for MarkerCatalog.

    Two daemon threads (sender + receiver). on_change callback runs
    on receiver thread; UI mutations need dispatch to main thread.
    """

    def __init__(
        self,
        catalog: MarkerCatalog,
        station_id: str,
        *,
        station_name_provider: Callable[[], str],
        selection_provider: Callable[[], tuple[list[int], list[int]]],
        on_change: Callable[[list[int]], None] | None = None,
        iface_ip: str | None = "",
        iface: str = "",
    ) -> None:
        self._catalog = catalog
        self._station_id = station_id
        # Tells this run's own beacons from those of a station with the same id, as a copied SD card gives.
        self._instance = secrets.token_hex(_INSTANCE_LEN // 2)
        self._station_name_provider = station_name_provider
        self._selection_provider = selection_provider
        self._on_change = on_change
        self._iface_ip = iface_ip
        self._iface = iface

        self._stop_event = threading.Event()
        # One event per loop. A shared event is a trap: whichever loop wakes
        # first clears it and the other never sees the repoint - the RX loop
        # wakes within its 1s socket timeout while TX is parked for a whole
        # heartbeat, so TX would keep IP_MULTICAST_IF on the dead address
        # forever. ``web/discovery.py`` has the same shape for the same reason.
        self._tx_reopen = threading.Event()
        self._rx_reopen = threading.Event()
        self._send_health = SendHealth("Marker sync")
        self._send_thread: threading.Thread | None = None
        self._recv_thread: threading.Thread | None = None

        self._pending_delta_ids: set[int] = set()
        self._pending_lock = threading.Lock()
        self._delta_due_at: float | None = None
        # Written by the GTK thread (``set_control_values``), read by the send loop; under ``_pending_lock``.
        self._control_values: dict[int, ControlValues] = {}
        self._selection_due_at: float | None = None

        self._peer_selections: dict[str, PeerSelection] = {}
        self._peer_lock = threading.Lock()
        # Receive thread only. The rank of the first entry heard from each station per marker: what it came with.
        # Keyed by the run of the station too: after a restart it joins anew.
        self._first_heard: dict[tuple[str, int], tuple[int, float, str]] = {}
        self._listening_since = math.inf
        # -inf so the first cap warning always fires: time.monotonic() can start
        # below _PEER_CAP_LOG_INTERVAL at boot, which 0.0 would suppress for ~30s
        # during a startup flood. Mirrors web.discovery.
        self._peer_cap_log_ts = float("-inf")
        self._bad_packet_log_ts = float("-inf")
        self._same_id_log_ts = float("-inf")
        # Send-thread only. Highest id sent by the last heartbeat; the next one
        # resumes above it when the catalog needs more than one burst.
        self._heartbeat_cursor_id = 0
        self._rotation_log_ts = float("-inf")
        self._unchunkable_log_ts = float("-inf")
        self._envelope_log_ts = float("-inf")
        # Rate-limits the "interface is down" line on each loop; separate
        # counters because the two loops retry on different periods.
        self._tx_down_log_ts = float("-inf")
        self._rx_down_log_ts = float("-inf")

    def _came_with(self, sender_run: str, entry: MarkerEntry) -> bool:
        """Whether *entry* is what its station had for that marker when first heard, not an edit made since."""
        key, rank = (sender_run, entry.id), entry_rank(entry)
        first = self._first_heard.get(key)
        if first is None and len(self._first_heard) < _MAX_FIRST_HEARD:
            self._first_heard[key] = rank
        return first is None or first == rank

    def _protected_from(self, sender: PeerSelection, now: float) -> tuple[set[int], set[int]]:
        """The markers *sender* may not change by what it came with: those under control here, and on another station.

        The latter leave out what *sender* controls too: that is for the two controlling stations to settle.
        """
        own = set(self._selection_provider()[0])
        with self._peer_lock:
            self._prune_stale_peers_locked(now)
            peers = [peer for key, peer in self._peer_selections.items() if key != sender.station_id]
        others = {marker_id for peer in peers for marker_id in peer.controlled_ids}
        return own, others - set(sender.controlled_ids)

    # -- Public API ----------------------------------------------------------

    def update_iface_ip(self, iface_ip: str | None, *, iface: str = "", force: bool = False) -> None:
        """Repoint both sockets after the station's address changed.

        ``None`` means the station interface currently has no address, which
        stops sync until it returns rather than moving it elsewhere. The sync
        is constructed either way, so a station that booted with a dark
        interface still has an object to bring back when the link returns.

        The TX socket pins ``IP_MULTICAST_IF`` and the RX socket joins
        ``IP_ADD_MEMBERSHIP`` on the address they were opened with, and neither
        notices when that address goes away – an idle recv times out rather
        than raising, so nothing triggers a rebuild. Without this, sync stops
        converging after an interface switch until the app restarts.

        A no-op when the address and *iface* are unchanged, unless *force* is set. An
        interface that drops and returns with the same lease has had its
        memberships torn down by the kernel while the address string stayed
        put, so recovery passes ``force=True``. It is a flag here rather than a
        separate :meth:`reopen` call afterwards because the two together
        rebuild twice whenever the address *did* move, and a worker that
        rebuilds between them tears down sockets it has just opened.
        """
        if iface_ip == self._iface_ip and iface == self._iface and not force:
            return
        self._iface_ip = iface_ip
        self._iface = iface
        self.reopen()

    def reopen(self) -> None:
        """Force both sockets to rebuild on their next loop iteration.

        For a link that flapped: removing an address drops the multicast
        membership and the egress route, and getting the identical address back
        does not restore either.
        """
        self._send_health.reset()
        self._tx_reopen.set()
        self._rx_reopen.set()

    @property
    def send_health(self) -> SendHealth:
        return self._send_health

    def start(self) -> None:
        if self._send_thread is not None:
            return
        self._stop_event.clear()
        self._send_thread = threading.Thread(
            target=self._send_loop,
            daemon=True,
            name="MarkerCatalogSync-Tx",
        )
        self._recv_thread = threading.Thread(
            target=self._recv_loop,
            daemon=True,
            name="MarkerCatalogSync-Rx",
        )
        self._send_thread.start()
        self._recv_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._send_thread is not None:
            self._send_thread.join(timeout=HEARTBEAT_INTERVAL + 1.0)
            self._send_thread = None
        if self._recv_thread is not None:
            # Recv socket has 1s timeout; allow margin for in-flight packets.
            self._recv_thread.join(timeout=2.0)
            self._recv_thread = None

    def request_delta(self, ids: list[int]) -> None:
        """Queue a delta beacon covering ``ids`` (flushed after debounce)."""
        if not ids:
            return
        now = time.monotonic()
        with self._pending_lock:
            self._pending_delta_ids.update(int(i) for i in ids if int(i) >= 1)
            self._delta_due_at = now + DELTA_DEBOUNCE

    def set_control_values(self, values: dict[int, ControlValues]) -> None:
        """Hand over the controlled markers' current values; a change goes out in a beacon at once.

        The beacon is due ``DELTA_DEBOUNCE`` after the first change and is not
        pushed back by later ones, so a held speed button still sends one every
        ``DELTA_DEBOUNCE``, each with the latest values.
        """
        values = dict(values)
        with self._pending_lock:
            if values == self._control_values:
                return
            self._control_values = values
            if self._selection_due_at is None:
                self._selection_due_at = time.monotonic() + DELTA_DEBOUNCE

    def get_peer_selections(self) -> list[PeerSelection]:
        """Return non-stale peer selections (excluding self)."""
        now = time.monotonic()
        with self._peer_lock:
            self._prune_stale_peers_locked(now)
            return list(self._peer_selections.values())

    def _prune_stale_peers_locked(self, now: float) -> None:
        """Drop peer selections not seen within ``PEER_TIMEOUT``. Caller holds ``_peer_lock``."""
        stale = [k for k, v in self._peer_selections.items() if (now - v.last_seen) > PEER_TIMEOUT]
        for k in stale:
            del self._peer_selections[k]

    def _note_peer_cap(self) -> None:
        """Log the peer-table-full condition, throttled to avoid flood spam."""
        now = time.monotonic()
        if (now - self._peer_cap_log_ts) >= _PEER_CAP_LOG_INTERVAL:
            logger.warning(
                "MarkerCatalogSync: peer-selection table full at %d entries; dropping new "
                "stations until existing ones age out (possible beacon flood).",
                MAX_PEER_SELECTIONS,
            )
            self._peer_cap_log_ts = now

    def _note_same_id(self, sender_ip: str) -> None:
        """Log another station with this one's identity, throttled."""
        now = time.monotonic()
        if now - self._same_id_log_ts >= _SAME_ID_LOG_INTERVAL:
            logger.warning(
                "The station at %s has the same identity as this one, as a copied SD card or config.toml gives it.",
                sender_ip,
            )
            self._same_id_log_ts = now

    def _note_bad_packet(self) -> None:
        """Log a datagram that could not be handled, throttled like the peer table's."""
        now = time.monotonic()
        if (now - self._bad_packet_log_ts) >= _PEER_CAP_LOG_INTERVAL:
            logger.warning("MarkerCatalogSync: dropped a datagram that could not be handled", exc_info=True)
            self._bad_packet_log_ts = now

    def _note_chunk_rotation(self, total_chunks: int) -> None:
        """Log that the catalog outgrew one heartbeat's chunk budget."""
        now = time.monotonic()
        if (now - self._rotation_log_ts) >= _CHUNK_LOG_INTERVAL:
            logger.warning(
                "MarkerCatalogSync: catalog needs %d beacons but a heartbeat sends %d; "
                "rotating the window so every entry still reaches peers within %.0fs.",
                total_chunks,
                _MAX_HEARTBEAT_CHUNKS,
                math.ceil(total_chunks / _MAX_HEARTBEAT_CHUNKS) * HEARTBEAT_INTERVAL,
            )
            self._rotation_log_ts = now

    def _note_unchunkable(self, ids: list[int]) -> None:
        """Log entries too large to fit a beacon of their own."""
        now = time.monotonic()
        if (now - self._unchunkable_log_ts) >= _CHUNK_LOG_INTERVAL:
            logger.error(
                "MarkerCatalogSync: %d entr(y/ies) too large for a %d-byte beacon; not sent to peers (ids: %s).",
                len(ids),
                _MAX_TX_PACKET,
                ", ".join(str(i) for i in ids[:10]),
            )
            self._unchunkable_log_ts = now

    def _note_envelope_trim(self) -> None:
        """Log that the selection had to be cut to leave room for entries."""
        now = time.monotonic()
        if (now - self._envelope_log_ts) >= _CHUNK_LOG_INTERVAL:
            logger.warning(
                "MarkerCatalogSync: selection too large for a %d-byte beacon; "
                "trimming the ids peers display so the catalog still syncs.",
                _MAX_TX_PACKET,
            )
            self._envelope_log_ts = now

    # -- Send path ------------------------------------------------------------

    def _open_tx_socket(self) -> socket.socket:
        # Read once: a repoint from another thread can land at any step below.
        iface_ip, iface = self._iface_ip, self._iface
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        try:
            bind_multicast_send_iface(sock, iface_ip, iface)
            if iface_ip:
                # Bound, so the beacon leaves from the address the PSN viewer stream is bound to and matched by.
                sock.bind((iface_ip, 0))
        except OSError as exc:
            sock.close()
            # A pinned interface is selected by index, so an address that just left it shows only here.
            if exc.errno == errno.EADDRNOTAVAIL:
                raise InterfaceUnavailable(f"interface address {iface_ip} is unavailable") from exc
            raise
        return sock

    def _wait_before_reopen(self, seconds: float) -> None:
        """Back off after a failed TX open, without sleeping through a repoint.

        Parked on the full interval this loop would ignore an address change
        for up to a heartbeat - and a failed open is the state most likely to
        be parked when the address moves, since it is what a down interface
        produces. Polled in the same slices as the normal-path wait rather than
        waiting on a second event, so there is one place that decides how long
        a repoint can go unnoticed.
        """
        deadline = time.monotonic() + seconds
        while not self._stop_event.is_set() and not self._tx_reopen.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stop_event.wait(min(remaining, _REPOINT_CHECK_INTERVAL_S))

    def _send_loop(self) -> None:
        sock: socket.socket | None = None
        next_heartbeat = time.monotonic()
        while not self._stop_event.is_set():
            if self._tx_reopen.is_set() and sock is not None:
                sock.close()
                sock = None
            if sock is None:
                # Cleared BEFORE the open reads _iface_ip: clearing afterwards
                # discards a repoint that landed in between, and nothing
                # re-arms it.
                self._tx_reopen.clear()
                try:
                    sock = self._open_tx_socket()
                except InterfaceUnavailable as exc:
                    self._send_health.record_skipped(FailureCause.from_exception(exc), CATALOG_MCAST_GROUP)
                    # Expected while the station interface is down, and it
                    # retries every heartbeat - a traceback per attempt would
                    # bury the journal for as long as the cable is out.
                    now = time.monotonic()
                    if now - self._tx_down_log_ts >= _IFACE_DOWN_LOG_INTERVAL_S:
                        self._tx_down_log_ts = now
                        logger.warning("MarkerCatalogSync: %s", exc)
                    self._wait_before_reopen(HEARTBEAT_INTERVAL)
                    continue
                except Exception as exc:
                    self._send_health.record_skipped(FailureCause.from_exception(exc), CATALOG_MCAST_GROUP)
                    logger.exception("MarkerCatalogSync: TX socket open failed")
                    self._wait_before_reopen(HEARTBEAT_INTERVAL)
                    continue

            now = time.monotonic()
            delta_due = False
            selection_due = False
            with self._pending_lock:
                if self._delta_due_at is not None and now >= self._delta_due_at:
                    delta_due = True
                if self._selection_due_at is not None and now >= self._selection_due_at:
                    selection_due = True
                    self._selection_due_at = None

            if delta_due or selection_due:
                ids = self._consume_pending_ids() if delta_due else set()
                entries = [e for e in self._catalog.all_entries() if e.id in ids] if ids else []
                # Every beacon carries the selection, so a changed one rides an
                # entry-less delta when no catalog edit is due with it.
                if entries or selection_due:
                    try:
                        self._send_packet(sock, kind="delta", entries=entries)
                    except OSError as exc:
                        sock = self._handle_send_error(sock, exc)
                        # Pending ids already consumed; back off to avoid spin.
                        self._stop_event.wait(_SEND_ERROR_BACKOFF)
                        continue

            if now >= next_heartbeat:
                entries = self._catalog.all_entries()
                try:
                    self._send_packet(sock, kind="heartbeat", entries=entries)
                except OSError as exc:
                    sock = self._handle_send_error(sock, exc)
                    # Advance clock and back off to avoid busy loop.
                    next_heartbeat = time.monotonic() + HEARTBEAT_INTERVAL
                    self._stop_event.wait(_SEND_ERROR_BACKOFF)
                    continue
                next_heartbeat = now + HEARTBEAT_INTERVAL

            # Wake on the earliest of (delta_due, selection_due, next_heartbeat).
            wait_until = next_heartbeat
            with self._pending_lock:
                if self._delta_due_at is not None:
                    wait_until = min(wait_until, self._delta_due_at)
                if self._selection_due_at is not None:
                    wait_until = min(wait_until, self._selection_due_at)
            # Capped so a repoint is picked up promptly. Parked on the full
            # heartbeat, this loop would keep IP_MULTICAST_IF on the dead
            # address for up to HEARTBEAT_INTERVAL after the address moved.
            # The extra wakeups are a no-op - the heartbeat is scheduled by
            # ``next_heartbeat``, not by how often the loop turns.
            wait = min(max(0.0, wait_until - time.monotonic()), _REPOINT_CHECK_INTERVAL_S)
            self._stop_event.wait(wait)

        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _consume_pending_ids(self) -> set[int]:
        with self._pending_lock:
            ids = self._pending_delta_ids
            self._pending_delta_ids = set()
            self._delta_due_at = None
        return ids

    def _send_packet(
        self,
        sock: socket.socket,
        *,
        kind: str,
        entries: list[MarkerEntry],
    ) -> None:
        """Emit ``entries`` as one or more sub-MTU beacons.

        A mid-burst ``OSError`` propagates to the caller, which rebuilds the
        socket and backs off. Undelivered heartbeat chunks are retried from the
        same cursor next beat; a failed delta is lost until a heartbeat happens
        to carry those ids, which is why the cursor only advances on success.
        """
        try:
            station_name = self._station_name_provider()
        except Exception:
            station_name = ""
        try:
            controlled, viewer = self._selection_provider()
        except Exception:
            controlled, viewer = [], []
        with self._pending_lock:
            control_values = self._control_values
        station_name, controlled_ids, viewer_ids, values, trimmed = _fit_envelope(
            kind=kind,
            station_id=self._station_id,
            station_name=station_name,
            controlled_ids=list(controlled),
            viewer_ids=list(viewer),
            instance=self._instance,
            control_values=control_values,
        )
        if trimmed:
            self._note_envelope_trim()

        listening_s = min(int(max(0.0, time.monotonic() - self._listening_since)), _MAX_LISTENING_S)

        def build(chunk: list[MarkerEntry]) -> bytes:
            return _build_beacon(
                kind=kind,
                station_id=self._station_id,
                station_name=station_name,
                controlled_ids=controlled_ids,
                viewer_ids=viewer_ids,
                entries=chunk,
                instance=self._instance,
                control_values=values,
                listening_s=listening_s,
            )

        shell = build([])
        if len(shell) > _MAX_TX_PACKET:
            # Irreducible envelope – only a station_id past the cap gets here.
            # Truncating JSON would wire-poison peers with an unparseable packet.
            logger.error(
                "MarkerCatalogSync: %s envelope alone is %d bytes, over the %d-byte cap; dropping beacon.",
                kind,
                len(shell),
                _MAX_TX_PACKET,
            )
            return

        ordered = self._heartbeat_order(entries) if kind == "heartbeat" else entries
        chunks, skipped = _chunk_entries(ordered, _MAX_TX_PACKET - len(shell))
        if skipped:
            self._note_unchunkable(skipped)
        if kind == "heartbeat" and len(chunks) > _MAX_HEARTBEAT_CHUNKS:
            self._note_chunk_rotation(len(chunks))
            chunks = chunks[:_MAX_HEARTBEAT_CHUNKS]
        if not chunks:
            # No entries (or none sendable) – the selection still has to reach peers.
            chunks = [[]]
        for chunk in chunks:
            sock.sendto(build(chunk), (CATALOG_MCAST_GROUP, CATALOG_PORT))
            self._send_health.record_success()
        if kind == "heartbeat" and chunks[-1]:
            # Only after the whole burst lands, so a mid-burst failure retries
            # these entries next beat instead of skipping past them.
            self._heartbeat_cursor_id = chunks[-1][-1].id

    def _heartbeat_order(self, entries: list[MarkerEntry]) -> list[MarkerEntry]:
        """Rotate ``entries`` to resume above the last id the previous beat sent.

        Keyed on the id rather than a chunk index so that adding or removing
        markers between beats reshuffles chunk boundaries without starving the
        entries the window was about to reach.
        """
        if not entries:
            return entries
        start = bisect.bisect_right([e.id for e in entries], self._heartbeat_cursor_id)
        if start >= len(entries):
            return entries  # cursor past the end: wrap to the start
        return entries[start:] + entries[:start]

    def _handle_send_error(
        self,
        sock: socket.socket,
        exc: OSError,
    ) -> socket.socket | None:
        # SendHealth logs the outage; the rebuild itself is routine.
        self._send_health.record_failure(exc, CATALOG_MCAST_GROUP)
        if exc.errno in _TRANSIENT_SEND_ERRNOS:
            logger.debug("MarkerCatalogSync: transient send error %s; rebuilding socket.", exc)
            try:
                sock.close()
            except OSError:
                pass
            return None
        return sock

    # -- Receive path ---------------------------------------------------------

    def _open_rx_socket(self) -> socket.socket | None:
        """Bind the catalog port and join the group on the current interface.

        Returns ``None`` when the port can't be bound or the group can't be
        joined at all; the caller retries so a transient failure during an
        interface switch doesn't kill sync for the session.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except (AttributeError, OSError):
            pass
        try:
            sock.bind(("", CATALOG_PORT))
        except OSError as exc:
            logger.error("MarkerCatalogSync: bind failed: %s", exc)
            sock.close()
            return None

        try:
            join_multicast_group_on_iface(sock, CATALOG_MCAST_GROUP, self._iface_ip, self._iface)
        except InterfaceUnavailable:
            # Propagated, not folded into the ``None`` that means "open
            # failed": a pinned interface with no address is a state the
            # caller is waiting out, and the generic failure budget would
            # escalate it to an ERROR and park the loop.
            sock.close()
            raise
        except OSError as exc:
            logger.error("MarkerCatalogSync: join failed: %s", exc)
            sock.close()
            return None
        sock.settimeout(1.0)
        return sock

    def _wait_before_rx_reopen(self, seconds: float) -> None:
        """Back off after a down-interface RX open, waking on a repoint.

        The RX counterpart of :meth:`_wait_before_reopen`, polled in the same
        slices: a down interface is the state most likely to be parked when
        the address returns, so the wait has to notice that rather than sleep
        the interval out.
        """
        deadline = time.monotonic() + seconds
        while not self._stop_event.is_set() and not self._rx_reopen.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stop_event.wait(min(remaining, _REPOINT_CHECK_INTERVAL_S))

    def _recv_loop(self) -> None:
        # Outer loop so a repoint rebuilds the socket: the group membership is
        # bound to the address it was joined with, and an idle recv times out
        # rather than raising, so nothing else would ever notice the change.
        #
        # A failed open is retried rather than fatal - during an interface
        # switch the address is briefly gone - but only for a bounded run, so a
        # permanently unavailable port logs and gives up instead of spinning
        # for the life of the process.
        failures = 0
        while not self._stop_event.is_set():
            # Cleared before the open, for the same reason as TX.
            self._rx_reopen.clear()
            try:
                sock = self._open_rx_socket()
            except InterfaceUnavailable as exc:
                # Expected while the station interface is down, and outside the
                # failure budget below: that budget exists to give up on a port
                # this station will never get, whereas this one returns when the
                # cable does. Counting it would retire sync input with an ERROR
                # for a condition the operator already knows about.
                now = time.monotonic()
                if now - self._rx_down_log_ts >= _IFACE_DOWN_LOG_INTERVAL_S:
                    self._rx_down_log_ts = now
                    logger.warning("MarkerCatalogSync: %s", exc)
                self._wait_before_rx_reopen(_RX_OPEN_RETRY_S)
                continue
            if sock is None:
                failures += 1
                if failures >= _RX_OPEN_MAX_RETRIES:
                    # Park instead of returning: the thread is never restarted
                    # (``start()`` short-circuits while it exists), so exiting
                    # here would disable sync input for the process with no way
                    # back. A later repoint wakes it.
                    logger.error(
                        "MarkerCatalogSync: receive socket unavailable after %d attempts; "
                        "sync input paused until the interface changes.",
                        failures,
                    )
                    while not self._stop_event.is_set() and not self._rx_reopen.is_set():
                        self._stop_event.wait(_RX_OPEN_RETRY_S)
                    failures = 0
                    continue
                self._stop_event.wait(_RX_OPEN_RETRY_S)
                continue
            failures = 0
            self._listening_since = min(self._listening_since, time.monotonic())
            try:
                while not self._stop_event.is_set() and not self._rx_reopen.is_set():
                    try:
                        data, addr = sock.recvfrom(_MAX_RX_PACKET)
                    except TimeoutError:
                        continue
                    except OSError:
                        continue
                    try:
                        self._handle_packet(data, addr[0])
                    except Exception:  # noqa: BLE001 - one bad datagram must not end the sync
                        self._note_bad_packet()
            finally:
                sock.close()

    def _handle_packet(self, data: bytes, sender_ip: str = "") -> None:
        decoded = _parse_beacon(data)
        if decoded is None:
            return
        sender_id = decoded.get("station_id")
        if not isinstance(sender_id, str) or not sender_id:
            return
        sender_id = _sanitize_text(sender_id, _STATION_ID_MAX_LEN)
        if not sender_id:
            return  # became empty after dropping control characters
        instance = _sanitize_text(decoded.get("instance"), _INSTANCE_LEN)
        sender_run = f"{sender_id}#{instance}"
        if sender_id == self._station_id:
            if instance in ("", self._instance):
                return  # ignore our own beacons
            self._note_same_id(sender_ip)
            sender_id = sender_run

        # Record peer selection for UI display (subject to MAX_PEER_SELECTIONS cap), regardless of catalog merge.
        station_name = _sanitize_text(decoded.get("station_name", ""), _STATION_NAME_MAX_LEN)
        now = time.monotonic()
        controlled_ids = _coerce_id_list(decoded.get("controlled_ids"))
        peer = PeerSelection(
            station_id=sender_id,
            station_name=station_name,
            controlled_ids=controlled_ids,
            viewer_ids=_coerce_id_list(decoded.get("viewer_ids")),
            last_seen=now,
            control_values=_coerce_control_values(decoded.get("control_values"), controlled_ids),
            address=sender_ip,
        )
        # Cap the table like discovery.MAX_PEERS: prune stale entries before
        # refusing a new station, so a flood of unique station_ids can't grow
        # _peer_selections without bound between read-side prunes.
        refused = False
        with self._peer_lock:
            is_new = sender_id not in self._peer_selections
            if is_new and len(self._peer_selections) >= MAX_PEER_SELECTIONS:
                self._prune_stale_peers_locked(now)
                if len(self._peer_selections) >= MAX_PEER_SELECTIONS:
                    refused = True
            if not refused:
                self._peer_selections[sender_id] = peer
        if refused:
            self._note_peer_cap()

        raw_entries = decoded.get("entries", [])
        if not isinstance(raw_entries, list):
            return
        # A delta carries an edit made just now, so only a heartbeat can hold what its station came with.
        own: set[int] = set()
        others: set[int] = set()
        longer = now - self._listening_since - _coerce_listening_s(decoded.get("listening_s"))
        if decoded.get("kind") != "delta" and longer >= JOIN_MARGIN_S:
            own, others = self._protected_from(peer, now)
        changed: list[int] = []
        kept: list[int] = []
        for raw in raw_entries:
            entry = _entry_from_dict(raw)
            if entry is None:
                continue
            brought = self._came_with(sender_run, entry)
            if brought and (entry.id in own or entry.id in others):
                mine = entry.id in own
                if self._catalog.keep_entry(entry, restamp_origin=self._station_id if mine else None):
                    if mine:
                        kept.append(entry.id)
                    continue
            if self._catalog.merge_entry(entry):
                changed.append(entry.id)
        if kept:
            logger.info(
                "MarkerCatalogSync: markers %s are controlled here and stay as they are; %s joined with other entries.",
                kept,
                station_name or sender_id,
            )
            self.request_delta(kept)
            changed += kept
        # Rate ceiling: on_change fires synchronously on the recv thread once
        # per *datagram* that merges any change - so up to _MAX_HEARTBEAT_CHUNKS
        # times per peer heartbeat while a station converges on a large catalog,
        # each costing the app a persist (fsync + atomic rename). Writes are
        # serialized and atomic; a persistence consumer that wants to decouple
        # should debounce on its side (the send path already debounces deltas).
        if changed and self._on_change is not None:
            try:
                self._on_change(changed)
            except Exception:
                logger.exception("MarkerCatalogSync: on_change callback failed")
