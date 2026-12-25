# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Writes what the frame loop changes in the config file, on a thread of its own.

A save waits until the card has the data, half a minute on a busy or slow one,
and it shares ``config_write_lock`` with the web UI's saves. On the frame loop
that wait would stop every marker, so the loop changes its running config, hands
the save over with :meth:`ConfigWriter.put` and goes on.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from openfollow.configuration import save_config_fields
from openfollow.restore_hold import HeldForRestartError

if TYPE_CHECKING:
    from openfollow.app import OpenFollowApp

__all__ = ["ConfigWriter"]

logger = logging.getLogger(__name__)

# A save that took this long is logged: it names a slow card before the operator looks for another cause.
SLOW_SAVE_S = 2.0


@dataclass
class _Save:
    write: Callable[[dict[Any, Any]], object]
    changes: dict[Any, Any] = field(default_factory=dict)
    whats: dict[str, None] = field(default_factory=dict)
    on_failure: list[Callable[[], None]] = field(default_factory=list)
    on_end: list[Callable[[], None]] = field(default_factory=list)


class ConfigWriter:
    """One save at a time, in the order they came; saves of one *key* that still wait become one.

    Before :meth:`start` and after :meth:`stop` a save runs on the caller's thread.
    While :attr:`busy`, the file is behind the running config, so nothing may be
    reloaded from it.
    """

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._waiting: dict[Hashable, _Save] = {}
        self._writing = False
        self._reports: list[Callable[[], None]] = []
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    @property
    def busy(self) -> bool:
        """Whether a change is not in the file yet, or its end not reported."""
        with self._changed:
            return bool(self._waiting or self._writing or self._reports)

    def start(self) -> None:
        with self._changed:
            if self._thread is not None:
                return
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(self._stop,), daemon=True, name="ConfigWriter")
            self._thread.start()

    def stop(self, timeout: float) -> None:
        """Write what still waits, for at most *timeout* seconds."""
        with self._changed:
            thread, self._thread = self._thread, None
            self._stop.set()
            self._changed.notify_all()
        if thread is None:
            return
        thread.join(timeout)
        if thread.is_alive():
            logger.warning("The last change of the settings was not saved: the storage did not finish in time.")

    def put(
        self,
        key: Hashable,
        changes: Mapping[Any, Any],
        write: Callable[[dict[Any, Any]], object],
        *,
        what: str,
        on_failure: Callable[[], None] | None = None,
        on_end: Callable[[], None] | None = None,
    ) -> None:
        """Have ``write(changes)`` save *what*; one still waiting under *key* takes the changes in, newer over older.

        *write* runs on the writer's thread, so it holds copies of what the frame loop goes on changing.
        *on_failure*, and *on_end* whether the save worked or not, run on the caller's thread, from :meth:`report`.
        """
        with self._changed:
            save = self._waiting.setdefault(key, _Save(write)) if self._thread is not None else _Save(write)
            save.write = write
            save.changes.update(changes)
            save.whats[what] = None
            if on_failure is not None:
                save.on_failure.append(on_failure)
            if on_end is not None:
                save.on_end.append(on_end)
            if self._thread is not None:
                self._changed.notify_all()
                return
        for ended in self._save(save):
            ended()

    def put_fields(
        self,
        app: OpenFollowApp,
        *names: str,
        what: str = "",
        on_failure: Callable[[], None] | None = None,
        on_end: Callable[[], None] | None = None,
    ) -> None:
        """Save the named fields of the running config as they are now; see :func:`save_config_fields`."""
        config, path = copy.deepcopy(app._config), app._config_path
        self.put(
            "fields",
            dict.fromkeys(names),
            lambda fields: save_config_fields(config, path, tuple(fields)),
            what=what or ", ".join(names),
            on_failure=on_failure,
            on_end=on_end,
        )

    def report(self) -> None:
        """Run what the saves that ended asked for. Main loop only."""
        with self._changed:
            reports, self._reports = self._reports, []
        for report in reports:
            report()

    def _run(self, stop: threading.Event) -> None:
        while True:
            with self._changed:
                while not self._waiting and not stop.is_set():
                    self._changed.wait()
                if not self._waiting:
                    return
                save = self._waiting.pop(next(iter(self._waiting)))
                self._writing = True
            reports = self._save(save)
            with self._changed:
                self._writing = False
                self._reports.extend(reports)

    def _save(self, save: _Save) -> list[Callable[[], None]]:
        """Write *save* and return what to run on the main loop now that it ended."""
        what = ", ".join(save.whats)
        began = time.monotonic()
        try:
            save.write(save.changes)
        except HeldForRestartError:
            logger.info("Not saved, OpenFollow is restarting after a restore: %s.", what)
            return save.on_failure + save.on_end
        except Exception:
            logger.exception("Failed to save %s.", what)
            return save.on_failure + save.on_end
        took = time.monotonic() - began
        if took >= SLOW_SAVE_S:
            logger.warning("Saving %s took %.1f s: the storage is slow or busy.", what, took)
        return save.on_end
