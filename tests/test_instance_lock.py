# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""One running station per config file."""

from __future__ import annotations

import errno
import os

import pytest

from openfollow.instance_lock import (
    AlreadyRunningError,
    InstanceLockUnavailableError,
    acquire_instance_lock,
    lock_path_for,
)

pytestmark = pytest.mark.unit


def test_the_lock_sits_beside_the_config(tmp_path) -> None:
    assert lock_path_for(tmp_path / "config.toml") == tmp_path / "config.toml.lock"


def test_a_relative_config_locks_beside_its_absolute_path(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert lock_path_for("config.toml") == tmp_path / "config.toml.lock"


def test_a_config_reached_through_a_symlink_shares_its_lock(tmp_path) -> None:
    (tmp_path / "show").mkdir()
    real = tmp_path / "show" / "config.toml"
    real.write_text("")
    link = tmp_path / "config.toml"
    link.symlink_to(real)

    held = acquire_instance_lock(real)
    with pytest.raises(AlreadyRunningError):
        acquire_instance_lock(link)
    held.close()


def test_a_second_holder_is_refused_and_named(tmp_path) -> None:
    config = tmp_path / "config.toml"
    held = acquire_instance_lock(config)
    assert held is not None

    with pytest.raises(AlreadyRunningError) as excinfo:
        acquire_instance_lock(config)

    assert excinfo.value.pid == os.getpid()
    assert excinfo.value.lock_path == tmp_path / "config.toml.lock"
    assert f"PID {os.getpid()}" in str(excinfo.value)
    held.close()


def test_a_released_lock_can_be_taken_again(tmp_path) -> None:
    config = tmp_path / "config.toml"
    first = acquire_instance_lock(config)
    assert first is not None
    first.close()

    second = acquire_instance_lock(config)

    assert second is not None
    assert (tmp_path / "config.toml.lock").read_text(encoding="ascii") == f"{os.getpid()}\n"
    second.close()


def test_a_stale_pid_from_a_dead_holder_does_not_block(tmp_path) -> None:
    (tmp_path / "config.toml.lock").write_text("999999\n", encoding="ascii")

    held = acquire_instance_lock(tmp_path / "config.toml")

    assert held is not None
    assert (tmp_path / "config.toml.lock").read_text(encoding="ascii") == f"{os.getpid()}\n"
    held.close()


def test_different_configs_do_not_share_a_lock(tmp_path) -> None:
    first = acquire_instance_lock(tmp_path / "a.toml")
    second = acquire_instance_lock(tmp_path / "b.toml")

    assert first is not None and second is not None
    first.close()
    second.close()


@pytest.mark.parametrize("content", ["", "abc", "-1"])
def test_a_holder_without_a_readable_pid_is_still_refused(tmp_path, content) -> None:
    config = tmp_path / "config.toml"
    held = acquire_instance_lock(config)
    assert held is not None
    held.seek(0)
    held.truncate()
    held.write(content)
    held.flush()

    with pytest.raises(AlreadyRunningError) as excinfo:
        acquire_instance_lock(config)

    assert excinfo.value.pid is None
    assert "another process" in str(excinfo.value)
    held.close()


def test_a_holder_whose_file_is_not_ascii_is_still_refused(tmp_path) -> None:
    config = tmp_path / "config.toml"
    held = acquire_instance_lock(config)
    lock_path_for(config).write_bytes(b"\xff\xfe12\n")

    with pytest.raises(AlreadyRunningError) as excinfo:
        acquire_instance_lock(config)

    assert excinfo.value.pid is None
    held.close()


def test_the_lock_is_not_inherited_by_a_child_process(tmp_path) -> None:
    """A restart through ``os.execv`` must hand the lock to the new image, never keep it in a child."""
    import subprocess
    import sys

    config = tmp_path / "config.toml"
    held = acquire_instance_lock(config)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], close_fds=False)  # noqa: S603
    try:
        held.close()
        again = acquire_instance_lock(config)
        again.close()
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes a read-only file")
def test_a_lock_file_this_user_cannot_write_still_guards(tmp_path) -> None:
    """The PID it holds is whoever made it, so the refusal names no process."""
    config = tmp_path / "config.toml"
    lock_path_for(config).write_text("4242\n")
    lock_path_for(config).chmod(0o444)

    held = acquire_instance_lock(config)
    with pytest.raises(AlreadyRunningError) as excinfo:
        acquire_instance_lock(config)

    assert excinfo.value.pid is None
    assert lock_path_for(config).read_text() == "4242\n"
    held.close()


@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM, errno.EROFS])
def test_a_lock_file_that_opens_only_for_reading_still_guards(tmp_path, monkeypatch, code: int) -> None:
    import builtins

    import openfollow.instance_lock as instance_lock

    real_open = builtins.open

    def _read_only(path, mode="r", *args, **kwargs):
        if mode != "r":
            raise OSError(code, os.strerror(code))
        return real_open(path, mode, *args, **kwargs)

    config = tmp_path / "config.toml"
    lock_path_for(config).write_text("")
    monkeypatch.setattr(instance_lock, "open", _read_only, raising=False)

    held = acquire_instance_lock(config)
    with pytest.raises(AlreadyRunningError):
        acquire_instance_lock(config)
    held.close()


def test_an_unopenable_lock_is_reported_as_unavailable(tmp_path) -> None:
    with pytest.raises(InstanceLockUnavailableError, match="would not be refused"):
        acquire_instance_lock(tmp_path / "missing" / "config.toml")


def test_a_lock_the_filesystem_refuses_is_reported_as_unavailable(tmp_path, monkeypatch) -> None:
    import openfollow.instance_lock as instance_lock

    def _refuse(fd, op):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(instance_lock.fcntl, "flock", _refuse)

    with pytest.raises(InstanceLockUnavailableError, match="No locks available"):
        acquire_instance_lock(tmp_path / "config.toml")


def test_a_pid_that_cannot_be_recorded_still_holds_the_lock(tmp_path, monkeypatch) -> None:
    import builtins

    import openfollow.instance_lock as instance_lock

    real_open = builtins.open

    class _FullDisk:
        def __init__(self, handle) -> None:
            self._handle = handle

        def __getattr__(self, name):
            return getattr(self._handle, name)

        def write(self, text: str) -> int:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    config = tmp_path / "config.toml"
    monkeypatch.setattr(
        instance_lock, "open", lambda *args, **kwargs: _FullDisk(real_open(*args, **kwargs)), raising=False
    )
    held = acquire_instance_lock(config)
    monkeypatch.undo()

    assert held is not None
    with pytest.raises(AlreadyRunningError):
        acquire_instance_lock(config)
    held.close()
