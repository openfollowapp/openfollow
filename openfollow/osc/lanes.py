# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
"""One sender thread per OSC endpoint, so a slow one delays nobody else.

A TCP connect to a desk that is switched off takes up to 250 ms and a host
name lookup up to a second. Messages for one endpoint are sent in the order
they came; endpoints do not wait for each other.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field

from openfollow.net_egress import Egress

logger = logging.getLogger(__name__)

# ``(host, port, protocol, framing, egress)``, as the service keeps its clients.
Endpoint = tuple[str, int, str, str, Egress | None]

# Messages waiting for one endpoint; above it the oldest is dropped, so an "off" never goes before its "on".
LANE_LIMIT = 256
# A thread with nothing to send ends after this long, and the next message starts a new one.
_IDLE_S = 10.0


@dataclass
class _Job:
    run: Callable[[], object]
    key: Hashable | None
    on_drop: Callable[[str], object]


@dataclass
class _Lane:
    ready: threading.Condition
    jobs: deque[_Job] = field(default_factory=deque)
    # The waiting jobs that carry a key.
    keyed: dict[Hashable, _Job] = field(default_factory=dict)
    thread: threading.Thread = field(init=False)

    def take(self) -> _Job:
        job = self.jobs.popleft()
        if job.key is not None:
            del self.keyed[job.key]
        return job

    def clear(self) -> None:
        self.jobs.clear()
        self.keyed.clear()


class SendLanes:
    """The lanes of one owner, from its start to its stop; a stopped one is never used again."""

    def __init__(self, name: str, *, idle_s: float = _IDLE_S) -> None:
        self._name = name
        self._idle_s = idle_s
        # Guards every lane as well.
        self._lock = threading.Lock()
        self._lanes: dict[Endpoint, _Lane] = {}
        self._stopped = False

    def submit(
        self,
        endpoint: Endpoint,
        run: Callable[[], object],
        *,
        on_drop: Callable[[str], object],
        key: Hashable | None = None,
    ) -> None:
        """Have *endpoint*'s thread call *run*, or *on_drop* with the reason if it never will.

        A job still waiting under the same *key* is replaced in its place: a
        position that could not be sent yet is worth nothing beside a newer one.
        What :meth:`stop` ends is not reported.
        """
        job = _Job(run, key, on_drop)
        with self._lock:
            if self._stopped:
                return
            lane = self._lanes.get(endpoint) or self._open(endpoint)
            if lane is None:
                dropped, reason = job, "the sender thread could not start"
            elif key is not None and (waiting := lane.keyed.get(key)) is not None:
                waiting.run, waiting.on_drop = run, on_drop
                return
            else:
                lane.jobs.append(job)
                if key is not None:
                    lane.keyed[key] = job
                lane.ready.notify()
                if len(lane.jobs) <= LANE_LIMIT:
                    return
                dropped, reason = lane.take(), f"{LANE_LIMIT} newer ones are waiting to be sent"
        dropped.on_drop(reason)

    def _open(self, endpoint: Endpoint) -> _Lane | None:
        """Start a thread for *endpoint*; None if the system has none left. Caller holds the lock."""
        lane = _Lane(threading.Condition(self._lock))
        lane.thread = threading.Thread(
            target=self._work, args=(endpoint, lane), daemon=True, name=f"{self._name}-{endpoint[0]}"
        )
        try:
            lane.thread.start()
        except RuntimeError:
            return None
        self._lanes[endpoint] = lane
        return lane

    def stop(self, timeout: float, *, drain: bool = False) -> bool:
        """End every thread within *timeout*; True once none is left.

        With *drain* what waits is sent first, as far as the time allows. A
        thread still inside a send ends after it.
        """
        deadline = time.monotonic() + timeout
        with self._lock:
            self._stopped = True
            lanes = list(self._lanes.values())
            for lane in lanes:
                if not drain:
                    lane.clear()
                lane.ready.notify()
        for lane in lanes:
            lane.thread.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            for lane in self._lanes.values():
                lane.clear()
            return not self._lanes

    def _work(self, endpoint: Endpoint, lane: _Lane) -> None:
        while True:
            with self._lock:
                while not lane.jobs:
                    woken = not self._stopped and lane.ready.wait(self._idle_s)
                    if not woken and not lane.jobs:
                        del self._lanes[endpoint]
                        return
                job = lane.take()
            try:
                job.run()
            except Exception:
                # The thread has to outlive one bad message, or the endpoint goes silent.
                logger.exception("OSC message to %s:%d failed", endpoint[0], endpoint[1])
