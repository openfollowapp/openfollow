# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""One running station per config file.

The lock is an ``flock`` on ``<config>.lock``, held for the process lifetime.
The kernel drops it when the process exits, so a crash never leaves it stale,
and Python opens the file non-inheritable, so a restart through ``os.execv``
releases it to the new image.
"""

from __future__ import annotations

import errno
import fcntl
import logging
import os
from pathlib import Path
from typing import IO

logger = logging.getLogger(__name__)


class AlreadyRunningError(RuntimeError):
    """Another process holds the lock for this config."""

    def __init__(self, lock_path: Path, pid: int | None) -> None:
        self.lock_path = lock_path
        self.pid = pid
        holder = f"PID {pid}" if pid is not None else "another process"
        super().__init__(f"OpenFollow is already running on this config ({holder}, lock {lock_path}).")


class InstanceLockUnavailableError(RuntimeError):
    """The lock file cannot be opened or locked, so a second copy would not be refused."""

    def __init__(self, lock_path: Path, exc: OSError) -> None:
        super().__init__(f"Cannot take the instance lock {lock_path} ({exc}); a second copy would not be refused.")


def lock_path_for(config_path: str | os.PathLike[str]) -> Path:
    # Resolved, so a config reached through a symlink shares the one lock.
    path = Path(config_path).expanduser().resolve()
    return path.with_name(path.name + ".lock")


def _holder_pid(handle: IO[str]) -> int | None:
    handle.seek(0)
    text = handle.read().strip()
    return int(text) if text.isdigit() else None


def _open_lock_file(lock_path: Path) -> tuple[IO[str], bool]:
    """The open lock file, and whether it records the PID of whoever holds it."""
    try:
        # "a+" never truncates the holder's PID before the lock is ours.
        return open(lock_path, "a+", encoding="ascii", errors="replace"), True  # noqa: SIM115 - held for the process lifetime
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise
    # flock needs no write access: a file another user left, or a read-only filesystem, still guards.
    return open(lock_path, encoding="ascii", errors="replace"), False  # noqa: SIM115 - held for the process lifetime


def acquire_instance_lock(config_path: str | os.PathLike[str]) -> IO[str]:
    """Take the lock for ``config_path``; the caller keeps the handle open.

    Raises ``AlreadyRunningError`` when another process holds it, and
    ``InstanceLockUnavailableError`` when the lock file cannot be opened or
    locked: the caller then runs unguarded, so a read-only config directory
    never stops the show.
    """
    lock_path = lock_path_for(config_path)
    try:
        handle, recorded = _open_lock_file(lock_path)
    except OSError as exc:
        raise InstanceLockUnavailableError(lock_path, exc) from None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # A file nobody can write still holds whoever made it, not the holder.
        pid = _holder_pid(handle) if recorded else None
        handle.close()
        raise AlreadyRunningError(lock_path, pid) from None
    except OSError as exc:
        handle.close()
        raise InstanceLockUnavailableError(lock_path, exc) from None
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
    except OSError:
        logger.debug("Could not record the PID in %s.", lock_path, exc_info=True)
    return handle
