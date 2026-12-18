"""The station's diagnostics bundle, kept in a recording's folder from its start."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from openfollow.recording import store, sync

logger = logging.getLogger(__name__)

# Longer than a collection takes, which stops itself well before; past it, it is not waited for.
_COLLECT_WAIT_S = 60.0


class DiagnosticsCollection:
    """One run of *build* on a thread of its own, begun once the *previous* collection has finished.

    Recordings started before it begins share its bundle, which then still describes the station as they started.
    """

    def __init__(self, build: Callable[[], str], previous: DiagnosticsCollection | None = None) -> None:
        self._build = build
        self._previous = previous
        self._text: str | None = None
        self._begun = threading.Event()
        self._done = threading.Event()
        threading.Thread(target=self._run, daemon=True, name="RecordingDiagnostics").start()

    @property
    def begun(self) -> bool:
        return self._begun.is_set()

    @property
    def running(self) -> bool:
        return not self._done.is_set()

    def text(self) -> str | None:
        """The bundle once collected; ``None`` when it could not be, or not in time."""
        # It may first wait for the collection before it.
        if not self._done.wait(2 * _COLLECT_WAIT_S):
            logger.warning("The diagnostics bundle for a recording was not collected in time")
        return self._text

    def _run(self) -> None:
        previous, self._previous = self._previous, None
        if previous is not None:
            previous._done.wait(_COLLECT_WAIT_S)
        self._begun.set()
        try:
            self._text = self._build()
        except Exception:  # noqa: BLE001 - the recording goes on without it
            logger.warning("The diagnostics bundle for a recording could not be collected", exc_info=True)
        finally:
            self._done.set()


class DiagnosticsWriter:
    """Writes *collection*'s bundle into *folder* on a thread of its own, unless cancelled first."""

    def __init__(self, folder: Path, collection: DiagnosticsCollection) -> None:
        self._folder = folder
        self._collection = collection
        self._cancelled = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="RecordingDiagnostics")
        self._thread.start()

    @property
    def path(self) -> Path:
        return self._folder / store.DIAGNOSTICS_NAME

    @property
    def closing(self) -> bool:
        """The bundle is not yet on the disk."""
        return self._thread.is_alive()

    def cancel(self) -> None:
        """Write nothing that is not written yet: the station is going down, and a bundle now would describe that."""
        self._cancelled.set()

    def wait(self, timeout_s: float) -> None:
        self._thread.join(timeout_s)

    def _run(self) -> None:
        text = self._collection.text()
        if text is None or self._cancelled.is_set():
            return
        try:
            store.write_diagnostics(self._folder, text)
        except OSError:
            logger.warning(
                "Recording %s: the diagnostics bundle could not be written", self._folder.name, exc_info=True
            )
            return
        sync.sync_path(self._folder)
