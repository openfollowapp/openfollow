# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""OSC marker-position input: subscriptions & sparse update queue (last-write-wins)."""

from __future__ import annotations

import functools
import logging
import math
import threading
import time
from collections.abc import Callable
from typing import Any

from openfollow.osc.service import OscService

logger = logging.getLogger(__name__)


# String axis keys so the queue JSON round-trips.
_AXES: tuple[str, ...] = ("x", "y", "z")
_OTHER_PLANAR_AXIS = {"x": "y", "y": "x"}
# A sender that wrote the other planar axis this recently writes both, so a lone /x or /y waits a frame for its pair.
_PAIR_WINDOW_S = 1.0


def _number(arg: Any) -> float:
    """*arg* as a float; an OSC ``T`` / ``F`` arrives as a bool, which is no number."""
    if isinstance(arg, bool):
        raise TypeError(f"{arg!r} is not a number")
    return float(arg)


class OscMarkerAdapter:
    """Listens for marker-position OSC messages and queues them.

    Marker id is parsed from the address (``/marker/2`` → 2). The pending
    queue is sparse: ``flush_updates()`` returns
    ``dict[int, dict[str, float]]`` whose inner dicts carry only the axes
    written in the current window; the consumer fills unset axes from the
    marker's current position before calling ``set_pos``.

    :meth:`start` subscribes and starts the listener; :meth:`stop`
    reverses it. The service may be shared with other callers; only the
    listener is owned exclusively by marker input.
    """

    _TRIPLE_PATTERN = "/marker/*"
    _AXIS_PATTERN_FMT = "/marker/*/{axis}"
    # Park state per address; arguments are ignored, so a press and its release land on one state.
    _PARK_PATTERNS: dict[str, bool] = {"/marker/*/park": True, "/marker/*/unpark": False}
    _PREDICTION_PATTERN = "/marker/*/prediction"
    # Surface Lock per address; arguments are ignored like the park addresses'.
    _SURFACE_PATTERNS: dict[str, bool] = {"/surface/lock": True, "/surface/unlock": False}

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
        # When each marker's /x and /y last arrived, and the markers whose lone axis a flush held back.
        self._axis_arrived: dict[tuple[int, str], float] = {}
        self._held: set[int] = set()
        self._pending_parks: dict[int, bool] = {}
        self._pending_predictions: dict[int, float] = {}
        self._pending_surface: bool | None = None
        self._started = False

    def _all_patterns(self) -> tuple[str, ...]:
        return (
            self._TRIPLE_PATTERN,
            *(self._AXIS_PATTERN_FMT.format(axis=a) for a in _AXES),
            *self._PARK_PATTERNS,
            self._PREDICTION_PATTERN,
            *self._SURFACE_PATTERNS,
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
        """Return all pending position updates and clear the queue.

        Sparse: each marker id maps to a dict carrying only the axes
        written in this window (a subset of ``{'x', 'y', 'z'}``); the
        consumer merges missing axes against the marker's current
        position before applying.

        A lone ``x`` or ``y`` from a sender that writes both waits one flush
        for the other, so the two land as one step and the velocity estimate
        sees the motion they describe.
        """
        now = self._clock()
        with self._lock:
            updates: dict[int, dict[str, float]] = {}
            held: dict[int, dict[str, float]] = {}
            for marker_id, axes in self._pending.items():
                axes = dict(axes)
                lone = self._lone_planar_axis(marker_id, axes, now)
                if lone is not None:
                    held[marker_id] = {lone: axes.pop(lone)}
                if axes:
                    updates[marker_id] = axes
            self._pending = held
            self._held = set(held)
            self._axis_arrived = {key: at for key, at in self._axis_arrived.items() if now - at <= _PAIR_WINDOW_S}
        return updates

    def _lone_planar_axis(self, marker_id: int, axes: dict[str, float], now: float) -> str | None:
        planar = [axis for axis in _OTHER_PLANAR_AXIS if axis in axes]
        if len(planar) != 1 or marker_id in self._held:
            return None
        other = self._axis_arrived.get((marker_id, _OTHER_PLANAR_AXIS[planar[0]]))
        return planar[0] if other is not None and now - other <= _PAIR_WINDOW_S else None

    def flush_parks(self) -> dict[int, bool]:
        """Return the latest park (``True``) or unpark (``False``) per marker and clear them."""
        with self._lock:
            parks = dict(self._pending_parks)
            self._pending_parks.clear()
        return parks

    def flush_surface(self) -> bool | None:
        """Return the latest Surface Lock state asked for (``None`` when none) and clear it."""
        with self._lock:
            locked, self._pending_surface = self._pending_surface, None
        return locked

    def flush_predictions(self) -> dict[int, float]:
        """Return the latest prediction in ms per marker and clear them."""
        with self._lock:
            predictions = dict(self._pending_predictions)
            self._pending_predictions.clear()
        return predictions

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
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            logger.debug("OSC %s: non-finite args %s – ignoring", address, args)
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
        if not math.isfinite(value):
            logger.debug("OSC %s: non-finite arg %r – ignoring", address, args[0])
            return
        now = self._clock()
        with self._lock:
            self._pending.setdefault(marker_id, {})[axis] = value
            self._axis_arrived[(marker_id, axis)] = now
        logger.debug("OSC → marker %d  %s=%.3f", marker_id, axis, value)

    def _handle_park(self, parked: bool, address: str, *_args: Any) -> None:
        parts = address.strip("/").split("/")
        if len(parts) != 3 or parts[2] != ("park" if parked else "unpark"):
            return
        try:
            marker_id = int(parts[1])
        except ValueError:
            return
        with self._lock:
            self._pending_parks[marker_id] = parked
        logger.debug("OSC → marker %d %s", marker_id, parts[2])

    def _handle_surface(self, locked: bool, address: str, *_args: Any) -> None:
        with self._lock:
            self._pending_surface = locked
        logger.debug("OSC → %s", address)

    def _handle_prediction(self, address: str, *args: Any) -> None:
        parts = address.strip("/").split("/")
        if len(parts) != 3 or parts[2] != "prediction" or len(args) != 1:
            return
        try:
            marker_id = int(parts[1])
            value = _number(args[0])
        except (TypeError, ValueError):
            return
        if not math.isfinite(value):
            return
        with self._lock:
            self._pending_predictions[marker_id] = value
        logger.debug("OSC → marker %d prediction=%.0f ms", marker_id, value)
