"""The station's diagnostics bundle, kept in a recording's folder from its start."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from openfollow.recording import store, sync

logger = logging.getLogger(__name__)


class DiagnosticsWriter:
    """Builds the bundle with *build* on a thread of its own and writes it into *folder*."""

    def __init__(self, folder: Path, build: Callable[[], str]) -> None:
        self._folder = folder
        self._build = build
        self._thread = threading.Thread(target=self._run, daemon=True, name="RecordingDiagnostics")
        self._thread.start()

    @property
    def path(self) -> Path:
        return self._folder / store.DIAGNOSTICS_NAME

    @property
    def closing(self) -> bool:
        """The bundle is not yet on the disk."""
        return self._thread.is_alive()

    def wait(self, timeout_s: float) -> None:
        self._thread.join(timeout_s)

    def _run(self) -> None:
        try:
            store.write_diagnostics(self._folder, self._build())
        except Exception:  # noqa: BLE001 - the recording goes on without it
            logger.warning("Recording %s: no diagnostics bundle", self._folder.name, exc_info=True)
            return
        sync.sync_path(self._folder)
