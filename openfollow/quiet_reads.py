"""Reads that log nothing and spend no warn-once guard, on the calling thread only."""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Iterator

_state = threading.local()


def active() -> bool:
    """True while this thread is reading quietly; a warn-once guard then neither warns nor records."""
    return bool(getattr(_state, "active", False))


class _QuietOnThisThread(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not active()


_FILTER = _QuietOnThisThread()


@contextlib.contextmanager
def quietly() -> Iterator[None]:
    """Drop what this thread logs inside the block; other threads log as ever."""
    # On the root handlers, so a module the read reaches through is quieted too.
    for handler in logging.getLogger().handlers:
        handler.addFilter(_FILTER)
    was = active()
    _state.active = True
    try:
        yield
    finally:
        _state.active = was
