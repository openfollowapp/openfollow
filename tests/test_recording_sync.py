"""A recording's files are put on the disk at a steady pace, never by the main loop."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from openfollow.recording import sync
from openfollow.recording.sync import FileSyncer, sync_path

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("recordings_end")]


def _wait(condition: Any, timeout_s: float = 5.0) -> None:
    end = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.005)


@pytest.fixture
def synced(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    monkeypatch.setattr(sync, "SYNC_S", 0.01)
    seen: list[Path] = []
    monkeypatch.setattr(sync, "sync_path", seen.append)
    return seen


class TestSyncPath:
    def test_a_file_and_a_folder_are_flushed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        flushed: list[int] = []
        real = os.fsync
        monkeypatch.setattr(sync.os, "fsync", lambda fd: (flushed.append(os.fstat(fd).st_ino), real(fd)))
        (tmp_path / "a.mkv").write_bytes(b"x")
        sync_path(tmp_path / "a.mkv")
        sync_path(tmp_path)
        assert flushed == [(tmp_path / "a.mkv").stat().st_ino, tmp_path.stat().st_ino]

    def test_a_path_that_is_gone_is_passed_over(self, tmp_path: Path) -> None:
        sync_path(tmp_path / "gone.mkv")

    def test_a_pipe_in_a_files_place_does_not_hold_the_thread(self, tmp_path: Path) -> None:
        os.mkfifo(tmp_path / "a.mkv")
        done = threading.Thread(target=sync_path, args=(tmp_path / "a.mkv",), daemon=True)
        done.start()
        done.join(2.0)
        assert not done.is_alive()

    def test_a_disk_that_refuses_closes_what_it_opened(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(_fd: int) -> None:
            raise OSError(5, "I/O error")

        closed: list[int] = []
        real_close = os.close
        monkeypatch.setattr(sync.os, "fsync", refuse)
        monkeypatch.setattr(sync.os, "close", lambda fd: (closed.append(fd), real_close(fd)))
        (tmp_path / "a.mkv").write_bytes(b"x")
        sync_path(tmp_path / "a.mkv")
        assert len(closed) == 1


class TestFileSyncer:
    def test_the_named_paths_are_flushed_again_and_again(self, synced: list[Path]) -> None:
        syncer = FileSyncer(lambda: (Path("a.mkv"), Path("rec")))
        _wait(lambda: len(synced) >= 6)
        syncer.stop()
        _wait(lambda: not syncer.running)
        assert set(synced) == {Path("a.mkv"), Path("rec")}

    def test_a_start_and_a_request_are_flushed_at_once(
        self, synced: list[Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sync, "SYNC_S", 60.0)
        syncer = FileSyncer(lambda: (Path("recording.json"),))
        _wait(lambda: len(synced) == 1)
        written: list[int] = []
        syncer.request(lambda: written.append(len(synced)))
        _wait(lambda: len(synced) == 2)
        # Written first, so that what it wrote is flushed.
        assert written == [1]
        assert not syncer.closing
        syncer.stop()
        _wait(lambda: not syncer.running)

    def test_a_stop_flushes_the_paths_last_named_once_more(self, synced: list[Path]) -> None:
        named = [(Path("a.mkv"), Path("recording.json"))]
        syncer = FileSyncer(lambda: named[0])
        _wait(lambda: Path("a.mkv") in synced)
        # The recording has ended: nothing is named any more.
        named[0] = ()
        before = len(synced)
        syncer.stop()
        _wait(lambda: not syncer.running)
        assert synced[before:][-2:] == [Path("a.mkv"), Path("recording.json")]

    def test_a_stop_flushes_the_paths_named_as_it_is_asked(
        self, synced: list[Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sync, "SYNC_S", 60.0)
        named: list[tuple[Path, ...]] = [()]
        syncer = FileSyncer(lambda: named[0])
        named[0] = (Path("a.mkv"), Path("recording.json"))
        syncer.stop()
        # The caller lets go of them before the thread has woken.
        named[0] = ()
        syncer.wait(5.0)
        assert not syncer.running
        assert synced[-2:] == [Path("a.mkv"), Path("recording.json")]

    def test_a_stop_can_be_waited_for_a_bounded_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        disk = threading.Event()
        monkeypatch.setattr(sync, "sync_path", lambda _path: disk.wait(5.0))
        syncer = FileSyncer(lambda: (Path("a.mkv"),))
        syncer.stop()
        started = time.monotonic()
        syncer.wait(0.2)
        assert time.monotonic() - started < 1.0
        assert syncer.running
        threading.Timer(0.2, disk.set).start()
        syncer.wait(5.0)
        assert not syncer.running

    def test_a_stop_never_waits_for_a_disk_that_hangs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sync, "SYNC_S", 0.01)
        disk = threading.Event()
        entered = threading.Event()

        def hang(_path: Path) -> None:
            entered.set()
            disk.wait(5.0)

        monkeypatch.setattr(sync, "sync_path", hang)
        syncer = FileSyncer(lambda: (Path("a.mkv"),))
        assert entered.wait(5.0)
        started = time.monotonic()
        syncer.stop()
        assert time.monotonic() - started < 0.1
        assert syncer.running
        disk.set()
        _wait(lambda: not syncer.running)
