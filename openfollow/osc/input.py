# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""OSC marker-position input: subscriptions & sparse update queue (last-write-wins)."""

from __future__ import annotations

import functools
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from openfollow.configuration import parse_prediction_profile
from openfollow.marker_limits import MAX_REACH_M
from openfollow.osc.service import OscService

logger = logging.getLogger(__name__)


# String axis keys so the queue JSON round-trips.
_AXES: tuple[str, ...] = ("x", "y", "z")
_OTHER_PLANAR_AXIS = {"x": "y", "y": "x"}
# A marker whose lone axes were answered this many times running by the other axis alone, a flush
# later, is written by a sender that splits them, until a lone axis gets any other answer or none.
_SPLITS_TO_HOLD = 4
# A run is forgotten this long after its last answer.
_SPLIT_MEMORY_S = 1.0


# Park and profile requests held between two frames: at most one per marker, so only a flood of ids reaches it.
_MAX_PENDING_REQUESTS = 256
# In place of a marker id: every marker this station controls.
ALL_MARKERS = "all"


def _number(arg: Any) -> float:
    """*arg* as a float; an OSC ``T`` / ``F`` arrives as a bool, which is no number."""
    if isinstance(arg, bool):
        raise TypeError(f"{arg!r} is not a number")
    return float(arg)


def _in_reach(value: float) -> bool:
    """Whether *value* is a coordinate a marker can take; NaN and infinities are not."""
    return abs(value) <= MAX_REACH_M


class OscMarkerAdapter:
    """Listens for marker-position OSC messages and queues them.

    Marker id is parsed from the address (``/marker/2`` → 2). The pending
    queue is sparse: ``flush_updates()`` returns
    ``dict[int, dict[str, float]]`` whose inner dicts carry only the axes
    written since the last flush, plus an axis that flush held back; the
    consumer fills unset axes from the marker's current position before
    calling ``set_pos``.

    :meth:`start` subscribes and starts the listener; :meth:`stop`
    reverses it. The service may be shared with other callers; only the
    listener is owned exclusively by marker input.
    """

    _TRIPLE_PATTERN = "/marker/*"
    _AXIS_PATTERN_FMT = "/marker/*/{axis}"
    # Park state per address; arguments are ignored, so a press and its release land on one state.
    _PARK_PATTERNS: dict[str, bool] = {"/marker/*/park": True, "/marker/*/unpark": False}
    # ``/marker/<id>/prediction`` and ``/marker/all/prediction``: a prediction profile by name or number.
    _PREDICTION_PATTERN = "/marker/*/prediction"
    # Surface Lock per address; arguments are ignored like the park addresses'.
    _SURFACE_PATTERNS: dict[str, bool] = {"/surface/lock": True, "/surface/unlock": False}

    # Start or stop a recording; arguments are ignored like the park addresses'.
    _RECORDING_PATTERNS: dict[str, bool] = {"/recording/start": True, "/recording/stop": False}

    # Alias kept for external callers that reference ``PATTERN``.
    PATTERN = _TRIPLE_PATTERN

    def __init__(
        self,
        service: OscService,
        *,
        port: int = 8765,
        allowed_sender_ips: list[str] | None = None,
        multicast_group: str = "",
        multicast_iface: str | None = "",
        multicast_iface_name: str = "",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._service = service
        self._clock = clock
        self._port = port
        self._allowed_ips = list(allowed_sender_ips or [])
        # Optional multicast group the listener joins.
        self._multicast_group = multicast_group
        # Interface the membership is taken on, already resolved from the pin:
        # "" = routing table's choice, an address = that interface, None =
        # pinned but currently down, so no membership at all.
        self._multicast_iface = multicast_iface
        self._multicast_iface_name = multicast_iface_name
        self._lock = threading.Lock()
        self._pending: dict[int, dict[str, float]] = {}
        # Per marker: the lone axis the last flush sent unpaired, the axis and value held back,
        # and the answered pairs running and when the last came.
        self._open: dict[int, str] = {}
        self._held: dict[int, tuple[str, float]] = {}
        self._splits: dict[int, tuple[int, float]] = {}
        # In arrival order (``None``: every marker), so a message for every marker never outranks a
        # later one for a single marker.
        self._pending_parks: list[tuple[int | None, bool]] = []
        self._pending_profiles: list[tuple[int | None, str]] = []
        self._pending_surface: bool | None = None
        # The last two suffice: with a repeated command dropped, they leave the state the whole run would.
        self._pending_recording: deque[bool] = deque(maxlen=2)
        self._started = False

    def _all_patterns(self) -> tuple[str, ...]:
        return (
            self._TRIPLE_PATTERN,
            *(self._AXIS_PATTERN_FMT.format(axis=a) for a in _AXES),
            *self._PARK_PATTERNS,
            self._PREDICTION_PATTERN,
            *self._SURFACE_PATTERNS,
            *self._RECORDING_PATTERNS,
        )

    def start(self) -> None:
        """Subscribe and start the inbound listener.

        A second call without an intervening :meth:`stop` is a no-op.
        """
        if self._started:
            return
        self._service.subscribe(self._TRIPLE_PATTERN, self._handle_triple)
        for axis in _AXES:
            self._service.subscribe(
                self._AXIS_PATTERN_FMT.format(axis=axis),
                functools.partial(self._handle_axis, axis),
            )
        for pattern, parked in self._PARK_PATTERNS.items():
            self._service.subscribe(pattern, functools.partial(self._handle_park, parked))
        self._service.subscribe(self._PREDICTION_PATTERN, self._handle_prediction)
        for pattern, locked in self._SURFACE_PATTERNS.items():
            self._service.subscribe(pattern, functools.partial(self._handle_surface, locked))
        for pattern, start in self._RECORDING_PATTERNS.items():
            self._service.subscribe(pattern, functools.partial(self._handle_recording, start))
        try:
            self._service.start_listener(
                self._port,
                allowed_ips=self._allowed_ips,
                multicast_group=self._multicast_group,
                multicast_iface=self._multicast_iface,
                multicast_iface_name=self._multicast_iface_name,
            )
        except OSError:
            # Bind failed; unsubscribe and allow retry on restart.
            for pattern in self._all_patterns():
                self._service.unsubscribe(pattern)
            raise
        self._started = True

    def stop(self) -> None:
        """Unsubscribe and stop the inbound listener. Idempotent."""
        if not self._started:
            return
        for pattern in self._all_patterns():
            self._service.unsubscribe(pattern)
        self._service.stop_listener()
        self._started = False

    def flush_updates(self) -> dict[int, dict[str, float]]:
        """Return the pending position updates and clear the queue.

        Sparse: each marker id maps to a dict carrying only the axes
        written since the last flush (a subset of ``{'x', 'y', 'z'}``),
        plus an axis the last flush held back; the consumer merges missing
        axes against the marker's current position before applying.

        A marker whose sender splits ``x`` and ``y`` across flushes has its
        next lone ``x`` or ``y`` held one flush for the other, so the two
        land as one step and the velocity estimate sees the motion they
        describe.
        """
        now = self._clock()
        with self._lock:
            self._splits = {mid: run for mid, run in self._splits.items() if now - run[1] <= _SPLIT_MEMORY_S}
            updates: dict[int, dict[str, float]] = {}
            held: dict[int, tuple[str, float]] = {}
            opened: dict[int, str] = {}
            for marker_id in self._pending.keys() | self._held.keys() | self._open.keys():
                axes = dict(self._pending.get(marker_id, {}))
                self._pair(marker_id, axes, now, held, opened)
                if axes:
                    updates[marker_id] = axes
            self._pending = {}
            self._held = held
            self._open = opened
        return updates

    def _pair(
        self,
        marker_id: int,
        axes: dict[str, float],
        now: float,
        held: dict[int, tuple[str, float]],
        opened: dict[int, str],
    ) -> None:
        """Count an answer to the axis the last flush held or sent alone; release, hold or open an axis."""
        holding = self._held.get(marker_id)
        waiting = holding[0] if holding is not None else self._open.get(marker_id)
        if waiting is not None:
            # Only the other axis alone answers: a sender writing x every frame and y every other one
            # brings y with the next x.
            if _OTHER_PLANAR_AXIS[waiting] in axes and waiting not in axes:
                count = self._splits.get(marker_id, (0, now))[0]
                self._splits[marker_id] = (count + 1, now)
            else:
                self._splits.pop(marker_id, None)
        if holding is not None:
            axis, value = holding
            # A newer sample of the held axis wins, as it does unheld.
            axes.setdefault(axis, value)
            if _OTHER_PLANAR_AXIS[axis] not in axes:
                opened[marker_id] = axis
            return
        planar = [axis for axis in _OTHER_PLANAR_AXIS if axis in axes]
        if len(planar) != 1 or waiting == _OTHER_PLANAR_AXIS[planar[0]]:
            return
        if self._splits.get(marker_id, (0, now))[0] >= _SPLITS_TO_HOLD:
            held[marker_id] = (planar[0], axes.pop(planar[0]))
        else:
            opened[marker_id] = planar[0]

    def flush_parks(self) -> list[tuple[int | None, bool]]:
        """Return the parks (``True``) and unparks asked for, in arrival order (``None``: every marker); clear them."""
        with self._lock:
            parks, self._pending_parks = self._pending_parks, []
        return parks

    def flush_surface(self) -> bool | None:
        """Return the latest Surface Lock state asked for (``None`` when none) and clear it."""
        with self._lock:
            locked, self._pending_surface = self._pending_surface, None
        return locked

    def flush_recording(self) -> list[bool]:
        """Return the recording starts (``True``) and stops asked for, in arrival order, and clear them."""
        with self._lock:
            commands = list(self._pending_recording)
            self._pending_recording.clear()
        return commands

    def flush_profiles(self) -> list[tuple[int | None, str]]:
        """Return the prediction profiles asked for, in arrival order (``None``: every marker), and clear them."""
        with self._lock:
            profiles, self._pending_profiles = self._pending_profiles, []
        return profiles

    @property
    def port(self) -> int:
        """Configured listener port."""
        return self._port

    def _parse_marker_id(self, address: str, expected_parts: int) -> int | None:
        """Pull the integer marker id out of the address path.

        Returns ``None`` if the address shape doesn't match the expected
        number of segments (``2`` for ``/marker/N``, ``3`` for
        ``/marker/N/<axis>``) or the id segment isn't an integer.
        """
        parts = address.strip("/").split("/")
        if len(parts) != expected_parts:
            return None
        try:
            return int(parts[1])
        except ValueError:
            return None

    def _handle_triple(self, address: str, *args: Any) -> None:
        marker_id = self._parse_marker_id(address, expected_parts=2)
        if marker_id is None:
            return
        if len(args) < 3:
            logger.debug(
                "OSC %s: expected 3 float args, got %d – ignoring",
                address,
                len(args),
            )
            return
        try:
            x, y, z = _number(args[0]), _number(args[1]), _number(args[2])
        except (TypeError, ValueError) as exc:
            logger.debug("OSC %s: bad args %s – %s", address, args, exc)
            return
        if not all(_in_reach(v) for v in (x, y, z)):
            logger.debug("OSC %s: args out of range %s – ignoring", address, args)
            return
        with self._lock:
            # Triple replaces any per-axis writes in the same window.
            self._pending[marker_id] = {"x": x, "y": y, "z": z}
        logger.debug("OSC → marker %d  (%.3f, %.3f, %.3f)", marker_id, x, y, z)

    def _handle_axis(self, axis: str, address: str, *args: Any) -> None:
        # Confirm the address's trailing token matches the bound axis.
        parts = address.strip("/").split("/")
        if len(parts) != 3 or parts[2] != axis or axis not in _AXES:
            return
        try:
            marker_id = int(parts[1])
        except ValueError:
            return
        if len(args) != 1:
            logger.debug(
                "OSC %s: expected 1 numeric arg, got %d – ignoring",
                address,
                len(args),
            )
            return
        try:
            value = _number(args[0])
        except (TypeError, ValueError) as exc:
            logger.debug("OSC %s: bad arg %r – %s", address, args[0], exc)
            return
        if not _in_reach(value):
            logger.debug("OSC %s: arg out of range %r – ignoring", address, args[0])
            return
        with self._lock:
            self._pending.setdefault(marker_id, {})[axis] = value
        logger.debug("OSC → marker %d  %s=%.3f", marker_id, axis, value)

    def _handle_park(self, parked: bool, address: str, *_args: Any) -> None:
        parts = address.strip("/").split("/")
        if len(parts) != 3 or parts[2] != ("park" if parked else "unpark"):
            return
        try:
            marker_id = marker_target(parts[1])
        except ValueError:
            return
        with self._lock:
            _enqueue(self._pending_parks, marker_id, parked)
        logger.debug("OSC → %s %s", _target_name(marker_id), parts[2])

    def _handle_surface(self, locked: bool, address: str, *_args: Any) -> None:
        with self._lock:
            self._pending_surface = locked
        logger.debug("OSC → %s", address)

    def _handle_recording(self, start: bool, address: str, *_args: Any) -> None:
        with self._lock:
            if not self._pending_recording or self._pending_recording[-1] != start:
                self._pending_recording.append(start)
        logger.debug("OSC → %s", address)

    def _handle_prediction(self, address: str, *args: Any) -> None:
        parts = address.strip("/").split("/")
        if len(parts) != 3 or parts[2] != "prediction" or len(args) != 1:
            return
        try:
            marker_id = marker_target(parts[1])
        except ValueError:
            return
        profile = parse_prediction_profile(args[0])
        if profile is None:
            logger.debug("OSC %s: %r is no prediction profile - ignoring", address, args[0])
            return
        with self._lock:
            _enqueue(self._pending_profiles, marker_id, profile)
        logger.debug("OSC → %s prediction=%s", _target_name(marker_id), profile)


def marker_target(segment: str) -> int | None:
    """The marker an address's id segment names: its id, or ``None`` for :data:`ALL_MARKERS`.

    Raises :class:`ValueError` for any other segment.
    """
    return None if segment == ALL_MARKERS else int(segment)


def _enqueue[T](queue: list[tuple[int | None, T]], marker_id: int | None, value: T) -> None:
    """Append a request to *queue*, dropping the requests it supersedes: all of them for every marker."""
    if marker_id is None:
        queue.clear()
    else:
        queue[:] = [entry for entry in queue if entry[0] != marker_id]
    queue.append((marker_id, value))
    del queue[:-_MAX_PENDING_REQUESTS]


def _target_name(marker_id: int | None) -> str:
    return "every marker" if marker_id is None else f"marker {marker_id}"
