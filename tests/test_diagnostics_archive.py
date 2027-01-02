# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The logs, settings and bundles a station keeps across restarts."""

from __future__ import annotations

import errno
import gzip
import io
import logging
import os
import threading
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import openfollow.diagnostics_archive as da
from openfollow.configuration import AppConfig, save_config
from openfollow.diagnostics_archive import BUNDLES, LOGS, SETTINGS, DiagnosticsArchive, build_zip

pytestmark = pytest.mark.unit

_START = datetime(2026, 12, 24, 20, 0, 0, tzinfo=UTC)


class _Station:
    """An archive whose wall clock, monotonic clock, boot and free space the test sets."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.config = folder / "config.toml"
        self.root = folder / "diagnostics"
        self.wall = _START
        self.mono = 1000.0
        self.boot = "boot-1"
        self.free = 10**12

    def archive(self, limit_bytes: int = 10**9) -> DiagnosticsArchive:
        return DiagnosticsArchive(
            self.config,
            self.root,
            limit_bytes=limit_bytes,
            now=lambda: self.wall,
            clock=lambda: self.mono,
            boot_id=lambda: self.boot,
            free_bytes=lambda _path: self.free,
        )

    def later(self, seconds: float) -> None:
        self.wall += timedelta(seconds=seconds)
        self.mono += seconds


@pytest.fixture
def station(tmp_path: Path) -> _Station:
    return _Station(tmp_path)


def _log(archive: DiagnosticsArchive, message: str, level: int = logging.INFO, *args: object) -> None:
    log = logging.Logger("openfollow.test")
    log.addHandler(archive.handler)
    log.log(level, message, *args)


def _text(archive: DiagnosticsArchive, folder: str) -> list[str]:
    """The content of *folder*, newest file first."""
    out = []
    for saved in archive.files():
        if saved.folder == folder:
            data = saved.path.read_bytes()
            out.append((gzip.decompress(data) if saved.path.suffix == ".gz" else data).decode())
    return out


# -- where it is --------------------------------------------------------------


def test_it_is_on_the_nvme_when_that_is_mounted_and_beside_the_config_otherwise(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(da.os.path, "ismount", lambda p: False)
    local = da.resolve_archive_path(tmp_path / "config.toml")
    assert local == tmp_path.resolve() / "diagnostics"
    assert da.archive_limit(local) == 50 * 1000**2
    monkeypatch.setattr(da.os.path, "ismount", lambda p: p == "/mnt/nvme")
    nvme = da.resolve_archive_path(tmp_path / "config.toml")
    assert nvme == Path("/mnt/nvme/openfollow/diagnostics")
    assert da.archive_limit(nvme) == 200 * 1000**2


# -- the log ------------------------------------------------------------------


class TestLog:
    def test_info_and_above_is_kept_with_the_date_and_the_zone(self, station: _Station) -> None:
        archive = station.archive()
        _log(archive, "too quiet", logging.DEBUG)
        _log(archive, "camera %s is back", logging.INFO, "A")
        archive.tick()
        (text,) = _text(archive, LOGS)
        assert "too quiet" not in text
        stamp, rest = text.split(" [INFO] ")
        assert rest == "openfollow.test: camera A is back\n"
        datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S%z")

    def test_credentials_are_gone_before_anything_is_written(self, station: _Station) -> None:
        archive = station.archive()
        _log(archive, "first line\nrtsp://operator:hunter2@192.0.2.10/s failed\nX-Auth-Signature: deadbeef")
        archive.tick()
        (text,) = _text(archive, LOGS)
        assert "hunter2" not in text and "deadbeef" not in text
        assert "192.0.2.10/s failed" in text

    def test_a_full_segment_is_compressed_and_the_log_goes_on(self, station: _Station, monkeypatch) -> None:
        monkeypatch.setattr(da, "SEGMENT_BYTES", 100)
        archive = station.archive()
        _log(archive, "a" * 200)
        archive.tick()
        _log(archive, "b")
        archive.tick()
        assert [f.path.name.split(".", 1)[1] for f in archive.files()] == ["log", "log.gz"]
        newest, oldest = _text(archive, LOGS)
        assert "b\n" in newest and "a" * 200 in oldest

    def test_the_disk_is_synced_now_and_then_and_sooner_for_an_error(self, station: _Station, monkeypatch) -> None:
        synced: list[int] = []
        monkeypatch.setattr(da.os, "fsync", synced.append)
        archive = station.archive()

        def tick_after(seconds: float, message: str = "", level: int = logging.INFO) -> int:
            station.later(seconds)
            if message:
                _log(archive, message, level)
            synced.clear()
            archive.tick()
            return len(synced)

        assert tick_after(1, "a") == 0
        assert tick_after(9) == 1
        assert tick_after(20) == 0  # nothing new
        assert tick_after(0, "b") == 1
        assert tick_after(2, "broken", logging.ERROR) == 0  # a storm of errors is no storm of syncs
        assert tick_after(1) == 1

    def test_a_runaway_log_is_cut_and_says_so(self, station: _Station, monkeypatch) -> None:
        monkeypatch.setattr(da, "_MAX_PENDING_LINES", 3)
        archive = station.archive()
        for i in range(5):
            _log(archive, f"line {i}")
        archive.tick()
        lines = _text(archive, LOGS)[0].splitlines()
        assert lines[0] == "[2 lines dropped]"
        assert [line[-1] for line in lines[1:]] == ["2", "3", "4"]

    def test_a_broken_log_call_does_not_reach_the_caller(self, station: _Station, monkeypatch) -> None:
        monkeypatch.setattr(logging, "raiseExceptions", False)
        archive = station.archive()
        _log(archive, "%d", logging.INFO, "not a number")
        assert archive.handler.take() == ([], 0)

    def test_errors_are_handed_over_once_without_their_arguments(self, station: _Station) -> None:
        archive = station.archive()
        _log(archive, "only a warning", logging.WARNING)
        _log(archive, "port %d failed", logging.ERROR, 7)
        assert archive.handler.take_errors() == [("openfollow.test", "port %d failed")]
        assert archive.handler.take_errors() == []

    def test_a_disk_that_refuses_is_left_alone_for_a_while_and_said_once(
        self, station: _Station, monkeypatch, caplog
    ) -> None:
        archive = station.archive()
        real, calls = open, []

        def full(path: Any, *args: Any, **kw: Any) -> Any:
            calls.append(path)
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(da, "open", full, raising=False)
        with caplog.at_level(logging.WARNING, logger=da.__name__):
            for _ in range(3):
                _log(archive, "lost")
                archive.tick()
                station.later(1)
            assert len(calls) == 1
            station.later(30)
            archive.tick()
        assert len(calls) == 2
        assert [r.getMessage() for r in caplog.records] == [
            "The diagnostics archive can't be written: [Errno 28] No space left on device"
        ]
        monkeypatch.setattr(da, "open", real, raising=False)
        station.later(30)
        _log(archive, "back")
        archive.tick()
        assert [line.rsplit(" ", 1)[-1] for line in _text(archive, LOGS)[0].splitlines()] == ["lost"] * 3 + ["back"]

    @pytest.mark.parametrize("before", [[], ["earlier"]], ids=["new segment", "open segment"])
    @pytest.mark.parametrize("step", ["flush", "fsync"])
    def test_lines_the_disk_refused_are_written_once_when_it_takes_them(
        self, station: _Station, monkeypatch, before: list[str], step: str
    ) -> None:
        archive = station.archive()
        for message in before:
            _log(archive, message)
            archive.tick()
        real_open_log = archive._open_log

        class _HalfWritten:
            """Takes the bytes, then says the disk is full."""

            def __init__(self, log: Any) -> None:
                self._log = log

            def __getattr__(self, name: str) -> Any:
                return getattr(self._log, name)

            def flush(self) -> None:
                self._log.flush()
                raise OSError(errno.ENOSPC, "No space left on device")

        def refuse(_fd: int) -> None:
            raise OSError(errno.EIO, "Input/output error")

        with monkeypatch.context() as patched:
            if step == "flush":
                patched.setattr(archive, "_open_log", lambda: _HalfWritten(real_open_log()))
            else:
                patched.setattr(da.os, "fsync", refuse)
            _log(archive, "refused")
            archive.flush()
        assert [text.split()[-1] for text in _text(archive, LOGS)] == before
        _log(archive, "after")
        archive.flush()
        written = [line.rsplit(" ", 1)[-1] for text in reversed(_text(archive, LOGS)) for line in text.splitlines()]
        assert written == [*before, "refused", "after"]

    def test_a_sync_that_fails_later_leaves_the_written_lines_alone(self, station: _Station, monkeypatch) -> None:
        archive = station.archive()
        _log(archive, "written")
        archive.tick()
        with monkeypatch.context() as patched:
            patched.setattr(da.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("I/O error")))
            archive.flush()
        archive.flush()
        assert [text.split()[-1] for text in _text(archive, LOGS)] == ["written"]

    def test_a_long_refusal_keeps_the_newest_lines_and_counts_the_rest(self, station: _Station, monkeypatch) -> None:
        monkeypatch.setattr(da, "_MAX_PENDING_LINES", 3)
        archive = station.archive()
        with monkeypatch.context() as patched:

            def full(*_args: Any, **_kw: Any) -> Any:
                _log(archive, "line 4")  # logged while the write runs
                raise OSError("full")

            patched.setattr(da, "open", full, raising=False)
            for i in range(4):
                _log(archive, f"line {i}")
            archive.flush()
            _log(archive, "line 5")
        archive.flush()
        lines = _text(archive, LOGS)[0].splitlines()
        assert lines[0] == "[3 lines dropped]"
        assert [line[-1] for line in lines[1:]] == ["3", "4", "5"]

    def test_a_settings_copy_that_keeps_failing_is_said_once(self, station: _Station, monkeypatch, caplog) -> None:
        station.config.write_text("web_port = 8080\n")
        archive = station.archive()
        monkeypatch.setattr(da.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("read-only")))
        with caplog.at_level(logging.WARNING, logger=da.__name__):
            for _ in range(3):
                _log(archive, "the log still works")
                archive.tick()
                station.later(31)
        assert len(caplog.records) == 1
        assert _text(archive, LOGS)[0].count("the log still works") == 3


# -- the settings -------------------------------------------------------------


class TestSettings:
    def test_every_change_leaves_a_redacted_copy(self, station: _Station) -> None:
        archive = station.archive()
        save_config(AppConfig(web_pin="4321", web_port=8080), str(station.config))
        archive.tick()
        archive.tick()
        save_config(AppConfig(web_pin="4321", web_port=2010), str(station.config))
        archive.tick()
        newest, oldest = _text(archive, SETTINGS)
        assert "web_port = 2010" in newest and "web_port = 8080" in oldest
        assert "4321" not in newest + oldest
        assert 'web_pin = "***"' in newest

    @pytest.mark.parametrize(
        "written",
        [
            'web_pin = """\n4321"""',
            "'web_pin' = '4321'",
            '"web_pin"="4321"',
            "video_inputs = {rtsp = {rtsp_password = '4321'}}",
            "web_pin = ['4321']",
            "rtsp_password = {is = '4321'}",
            "my_old_camera = 'rtsp://operator:4321@192.0.2.10/s'",
            "notes = ['rtsp://operator:4321@192.0.2.10/s']",
        ],
        ids=["multi-line", "quoted-key", "no-spaces", "inline-table", "list", "table", "url-elsewhere", "url-in-list"],
    )
    def test_a_password_written_by_hand_in_any_form_is_removed(self, station: _Station, written: str) -> None:
        station.config.write_text(written)
        archive = station.archive()
        archive.tick()
        assert "4321" not in _text(archive, SETTINGS)[0]

    def test_a_save_that_changes_nothing_leaves_none(self, station: _Station) -> None:
        archive = station.archive()
        for _ in range(2):
            save_config(AppConfig(), str(station.config))
            archive.tick()
        assert len(_text(archive, SETTINGS)) == 1

    def test_a_restart_with_the_same_settings_leaves_none(self, station: _Station) -> None:
        save_config(AppConfig(), str(station.config))
        station.archive().tick()
        again = station.archive()
        again._tidy(())
        again.tick()
        assert len(_text(again, SETTINGS)) == 1

    @pytest.mark.parametrize("content", [b"web_port = ", b"\xff\xfe"], ids=["half-written", "not-text"])
    def test_an_unreadable_file_waits_for_the_next_change(self, station: _Station, content: bytes) -> None:
        archive = station.archive()
        archive.tick()  # no file yet
        station.config.write_bytes(content)
        archive.tick()
        assert _text(archive, SETTINGS) == []
        station.config.write_text("web_port = 8080\n")
        archive.tick()
        assert _text(archive, SETTINGS) == ["web_port = 8080\n"]

    def test_a_copy_the_disk_refused_is_written_later(self, station: _Station, monkeypatch) -> None:
        station.config.write_text("web_port = 8080\n")
        archive = station.archive()
        with monkeypatch.context() as patched:
            patched.setattr(da.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("full")))
            archive.tick()
        assert _text(archive, SETTINGS) == []
        assert list((station.root / SETTINGS).iterdir()) == []  # no half-written file either
        station.later(31)
        archive.tick()
        assert _text(archive, SETTINGS) == ["web_port = 8080\n"]

    def test_a_file_that_cannot_be_opened_is_tried_again(self, station: _Station, monkeypatch) -> None:
        station.config.write_text("web_port = 8080\n")
        archive = station.archive()
        with monkeypatch.context() as patched:
            patched.setattr(Path, "read_text", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError()))
            archive.tick()
        archive.tick()
        assert _text(archive, SETTINGS) == ["web_port = 8080\n"]


# -- the size limit -----------------------------------------------------------


class TestLimit:
    def _filled(self, station: _Station, limit: int) -> DiagnosticsArchive:
        archive = station.archive(limit)
        for i in range(6):
            archive.save_bundle(os.urandom(500).hex(), f"b{'abcdef'[i]}"[1:])
            station.later(60)
        return archive

    def test_the_oldest_go_first_whichever_folder_they_are_in(self, station: _Station) -> None:
        archive = self._filled(station, 2000)
        kept = [f.kind for f in archive.files()]
        assert kept == ["f", "e", "d"]
        assert sum(f.size for f in archive.files()) <= 2000

    def test_age_is_the_number_not_the_clock(self, station: _Station) -> None:
        """A station without a clock battery can start in the past."""
        archive = station.archive()
        archive.save_bundle("before", "stop")
        station.wall = datetime(1970, 1, 1, tzinfo=UTC)
        archive.save_bundle("after", "crash")
        assert [f.kind for f in archive.files()] == ["crash", "stop"]

    def test_the_open_log_the_settings_in_force_and_the_last_bundle_stay(self, station: _Station) -> None:
        archive = station.archive(1)
        station.config.write_text("web_port = 8080\n")
        _log(archive, "still writing")
        archive.tick()
        archive.save_bundle("too much", "stop")
        saved = archive.save_bundle("too much", "crash")
        assert [f.path for f in archive.files() if f.folder == BUNDLES] == [saved]
        assert {f.folder for f in archive.files()} == {LOGS, SETTINGS, BUNDLES}

    def test_a_crash_bundle_outlives_a_disk_with_little_room_left(self, station: _Station) -> None:
        """What says why the station fell over is worth more than its own size."""
        station.free = da.MIN_FREE_BYTES // 2
        archive = station.archive()
        saved = archive.save_bundle("why", "crash")
        archive.tick()
        assert saved is not None and saved.exists()

    def test_it_makes_room_when_the_disk_runs_full(self, station: _Station) -> None:
        archive = self._filled(station, 10**9)
        used = sum(f.size for f in archive.files())
        station.free = da.MIN_FREE_BYTES - used // 2
        archive.save_bundle("one more", "stop")
        assert 0 < sum(f.size for f in archive.files()) <= used // 2 + 100
        assert "stop" in [f.kind for f in archive.files()]

    def test_a_disk_that_cannot_be_measured_keeps_the_limit(self, station: _Station) -> None:
        archive = station.archive()
        archive._free_bytes = lambda _p: (_ for _ in ()).throw(OSError())
        assert archive.save_bundle("x", "stop") is not None
        assert len(archive.files()) == 1

    def test_other_files_in_the_folder_are_not_touched(self, station: _Station) -> None:
        (station.root / BUNDLES).mkdir(parents=True)
        for name in ("notes.txt", "00000001-20261399T000000Z-stop.txt.gz"):
            (station.root / BUNDLES / name).write_text("mine")
        archive = station.archive(1)
        for _ in range(2):
            saved = archive.save_bundle("x", "stop")
        assert {p.name for p in (station.root / BUNDLES).iterdir()} == {
            "00000001-20261399T000000Z-stop.txt.gz",
            "notes.txt",
            saved.name,
        }


def test_how_long_ago_a_kind_of_bundle_was_saved(station: _Station) -> None:
    archive = station.archive()
    assert archive.bundle_age_s("crash") is None
    archive.save_bundle("x", "crash")
    station.later(90)
    archive.save_bundle("x", "stop")
    assert (archive.bundle_age_s("crash"), archive.bundle_age_s("stop")) == (90, 0)


# -- one run after another ----------------------------------------------------


class TestRuns:
    def _run_once(self, station: _Station, *, clean: bool | None) -> str | None:
        archive = station.archive()
        archive.start()
        if clean is not None:
            archive.close(clean=clean)
        else:
            assert archive._stop is not None and archive._thread is not None
            archive._stop.set()  # killed: the marker stays
            archive._thread.join(5)
        return archive.unclean

    def test_a_first_run_and_one_after_a_stop_find_nothing_wrong(self, station: _Station) -> None:
        assert self._run_once(station, clean=True) is None
        assert self._run_once(station, clean=True) is None

    def test_a_run_that_was_killed_reads_as_a_crash_in_the_same_boot(self, station: _Station) -> None:
        self._run_once(station, clean=None)
        assert self._run_once(station, clean=False) == da.CRASH

    def test_and_as_a_power_loss_in_the_next(self, station: _Station) -> None:
        self._run_once(station, clean=None)
        station.boot = "boot-2"
        assert self._run_once(station, clean=True) == da.POWER_LOSS

    def test_where_the_system_names_no_boot_it_was_just_not_in_order(self, station: _Station) -> None:
        station.boot = ""
        self._run_once(station, clean=None)
        assert self._run_once(station, clean=True) == da.UNCLEAN

    @pytest.mark.parametrize("marker", [b"", b"[]", b"{}", b"\xff"], ids=["empty", "list", "no-boot", "not-text"])
    def test_a_damaged_marker_still_says_the_run_did_not_end(self, station: _Station, marker: bytes) -> None:
        station.root.mkdir()
        (station.root / "running").write_bytes(marker)
        assert self._run_once(station, clean=True) == da.UNCLEAN

    def test_the_writer_writes_and_a_close_writes_the_rest(self, station: _Station, monkeypatch) -> None:
        monkeypatch.setattr(da, "_TICK_S", 0.01)
        archive = station.archive()
        archive.start()
        _log(archive, "early")
        deadline = time.monotonic() + 5
        while not archive.files():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        _log(archive, "last words")
        archive.close(clean=True)
        archive.close(clean=True)  # a second close has nothing to do
        text = "".join(reversed(_text(archive, LOGS)))
        assert text.index("early") < text.index("last words")
        assert [p.name for p in station.root.iterdir()] == [LOGS]

    def test_what_a_killed_run_left_open_is_compressed_and_cleaned_up(self, station: _Station) -> None:
        archive = station.archive()
        _log(archive, "before the crash")
        archive.tick()
        (station.root / LOGS / ".tmp-half").write_text("half")
        after = station.archive()
        after._tidy(())
        assert [f.path.suffix for f in after.files()] == [".gz"]
        assert "before the crash" in _text(after, LOGS)[0]
        assert len(list((station.root / LOGS).iterdir())) == 1

    def test_a_folder_that_cannot_be_made_costs_only_the_archive(self, station: _Station, caplog) -> None:
        station.root = station.folder / "file" / "archive"
        (station.folder / "file").write_text("")
        archive = station.archive()
        with caplog.at_level(logging.WARNING, logger=da.__name__):
            archive.start()
        assert "can't be written" in caplog.text
        assert archive.save_bundle("x", "stop") is None
        archive.close(clean=True)
        assert archive.files() == []

    def test_a_writer_that_trips_goes_on(self, station: _Station, monkeypatch, caplog) -> None:
        monkeypatch.setattr(da, "_TICK_S", 0.001)
        monkeypatch.setattr(da, "_RETRY_AFTER_S", 0.001)
        archive = station.archive()
        again = threading.Event()
        calls: list[int] = []

        def tick() -> None:
            calls.append(1)
            if len(calls) > 1:
                again.set()
            raise RuntimeError("boom")

        monkeypatch.setattr(archive, "tick", tick)
        monkeypatch.setattr(archive, "_tidy", lambda _adopt: 1 / 0)
        with caplog.at_level(logging.WARNING, logger=da.__name__):
            archive.start()
            assert again.wait(5)
            archive.close(clean=True)
        assert "Tidying the diagnostics archive failed" in caplog.text

    def test_a_close_does_not_wait_for_a_writer_stuck_in_the_disk(self, station: _Station) -> None:
        archive = station.archive()

        class _Stuck:
            def join(self, timeout: float) -> None:
                assert timeout == 5.0

            def is_alive(self) -> bool:
                return True

        archive.start()
        thread = archive._thread
        assert thread is not None
        archive._thread = _Stuck()  # type: ignore[assignment]
        archive.close(clean=True)
        thread.join(5)
        assert (station.root / "running").exists()  # not known to be written, so not marked as in order

    def test_loose_bundles_are_taken_over_oldest_first(self, station: _Station) -> None:
        loose = station.folder / "loose"
        loose.mkdir()
        for stamp in ("20261002T100000Z", "20261001T100000Z"):
            (loose / f"ofdiag-Zulu-{stamp}.txt").write_text(stamp)
        (loose / "ofdiag-Zulu-20261399T100000Z.txt").write_text("no such day")
        (loose / "notes.txt").write_text("mine")
        archive = station.archive()
        archive._tidy((loose, station.folder / "missing"))
        assert _text(archive, BUNDLES) == ["20261002T100000Z", "20261001T100000Z"]
        assert [f.kind for f in archive.files()] == ["manual", "manual"]
        assert sorted(p.name for p in loose.iterdir()) == ["notes.txt", "ofdiag-Zulu-20261399T100000Z.txt"]

    def test_loose_bundles_that_cannot_be_deleted_are_left_alone(self, station: _Station, monkeypatch) -> None:
        loose = station.folder / "loose"
        loose.mkdir()
        (loose / "ofdiag-Zulu-20261001T100000Z.txt").write_text("x")
        monkeypatch.setattr(da.os, "access", lambda path, _mode: path != loose)
        archive = station.archive()
        archive._tidy((loose,))
        assert archive.files() == []

    def test_a_loose_bundle_stays_when_the_archive_refuses_it(self, station: _Station) -> None:
        loose = station.folder / "loose"
        loose.mkdir()
        (loose / "ofdiag-Zulu-20261001T100000Z.txt").write_text("the only copy")
        station.root.write_text("a file where the folder should be")
        station.archive()._adopt(loose)
        assert (loose / "ofdiag-Zulu-20261001T100000Z.txt").read_text() == "the only copy"


def test_the_bundle_says_what_is_kept_and_how_the_last_run_ended(station: _Station) -> None:
    archive = station.archive(50 * 1000**2)
    assert archive.summary()[2:4] == ["  Last run: ended in order", "  logs: 0"]
    archive.unclean = da.CRASH
    archive.save_bundle("x", "crash")
    rows = archive.summary()
    assert rows[1] == "  Size: 0.0 MB of 50 MB"
    assert rows[2] == "  Last run: OpenFollow ended without a stop (a crash or a kill)"
    assert rows[-2:] == ["  bundles: 1, since 2026-12-24 20:00:00 UTC", "    2026-12-24 20:00:00 UTC  crash"]


def test_the_bundle_names_only_the_newest_of_many_kept_bundles(station: _Station) -> None:
    archive = station.archive(50 * 1000**2)
    for kind in ["crash"] * 3 + ["stop"] * 50:
        archive.save_bundle("x", kind)
    rows = archive.summary()
    listed = rows[rows.index("  bundles: 53, since 2026-12-24 20:00:00 UTC") + 1 :]
    assert [row.split()[-1] for row in listed[:-1]] == ["stop"] * 50
    assert listed[-1] == "    and 3 older ones"


# -- the ZIP ------------------------------------------------------------------


def _unzip(data: bytes) -> dict[str, str]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None
        return {name: archive.read(name).decode() for name in archive.namelist()}


class TestZip:
    def test_the_bundle_comes_first_then_everything_kept_readable(self, station: _Station) -> None:
        archive = station.archive()
        station.config.write_text("web_port = 8080\n")
        _log(archive, "during the show")
        archive.tick()
        archive.save_bundle("the show", "video-lost")
        own = archive.save_bundle("now", "manual")
        _log(archive, "a moment ago")  # not yet written when the ZIP is made
        files = _unzip(build_zip("b.txt", "now", archive, _START, skip=own))
        assert list(files) == [
            "b.txt",
            "bundles/00000003-20261224T200000Z-video-lost.txt",
            "settings/00000002-20261224T200000Z.toml",
            "logs/00000001-20261224T200000Z.log",
            "contents.txt",
        ]
        assert files["b.txt"] == "now"
        assert files["settings/00000002-20261224T200000Z.toml"] == "web_port = 8080\n"
        assert "a moment ago" in files["logs/00000001-20261224T200000Z.log"]
        assert "Left out" not in files["contents.txt"]

    def test_without_an_archive_it_is_the_bundle(self) -> None:
        assert list(_unzip(build_zip("b.txt", "now", None, _START))) == ["b.txt", "contents.txt"]

    def test_the_newest_fit_and_the_rest_is_named(self, station: _Station) -> None:
        archive = station.archive()
        for i in range(20):
            archive.save_bundle(f"{i} " + os.urandom(5000).hex(), "stop")
        data = build_zip("b.txt", "now", archive, _START, limit_bytes=30_000)
        assert len(data) <= 30_000
        files = _unzip(data)
        kept = [text.split()[0] for name, text in files.items() if name.startswith("bundles/")]
        assert kept == ["19", "18", "17", "16", "15"][: len(kept)] and kept
        assert f"the {20 - len(kept)} oldest files" in files["contents.txt"]
        assert str(station.root) in files["contents.txt"]

    def test_it_fits_what_the_usb_helper_writes(self) -> None:
        from openfollow.privilege.media_writer import MAX_BYTES

        assert da.ZIP_LIMIT_BYTES < MAX_BYTES

    @pytest.mark.parametrize(
        ("left", "out"),
        [
            ("rtsp://op:Stage55@192.0.2.9/cam", "rtsp://192.0.2.9/cam"),
            ("srt://192.0.2.9:9000?passphrase=Stage55", "srt://192.0.2.9:9000?passphrase=***"),
        ],
    )
    def test_a_login_an_older_version_left_in_a_kept_bundle_stays_on_the_station(
        self, station: _Station, left: str, out: str
    ) -> None:
        archive = station.archive()
        kept = 'name = "Bühne"\nrtp_url = "{}"\nmode = 1920x1080@60.00\n'
        archive.save_bundle(kept.format(left), "stop")
        files = _unzip(build_zip("b.txt", "now", archive, _START))
        assert [t for n, t in files.items() if n.startswith("bundles/")] == [kept.format(out)]

    def test_a_damaged_file_is_named_and_the_rest_is_there(self, station: _Station) -> None:
        archive = station.archive()
        archive.save_bundle("fine", "stop")
        bad = archive.save_bundle("bad", "crash")
        assert bad is not None
        bad.write_bytes(b"not gzip")
        files = _unzip(build_zip("b.txt", "now", archive, _START))
        assert f"bundles/{bad.name}: could not be read" in files["contents.txt"]
        assert [t for n, t in files.items() if n.startswith("bundles/")] == ["fine"]

    def test_a_log_the_writer_closes_meanwhile_is_still_in_it(self, station: _Station, monkeypatch) -> None:
        archive = station.archive()
        _log(archive, "the minute it is about")
        listed = archive.files

        def files() -> list[da.SavedFile]:
            found = listed()
            archive._close_log()
            return found

        monkeypatch.setattr(archive, "files", files)
        zipped = _unzip(build_zip("b.txt", "now", archive, _START))
        assert "the minute it is about" in zipped["logs/00000001-20261224T200000Z.log"]
        assert "could not be read" not in zipped["contents.txt"]

    def test_a_clock_before_1980_does_not_stop_it(self, station: _Station) -> None:
        station.wall = datetime(1970, 1, 1, tzinfo=UTC)
        archive = station.archive()
        archive.save_bundle("x", "stop")
        assert len(_unzip(build_zip("b.txt", "now", archive, station.wall))) == 3


# -- device-local -------------------------------------------------------------


def test_the_settings_backup_leaves_the_archive_out(station: _Station) -> None:
    from openfollow.privilege.settings_backup import _sources

    station.config.write_text("")
    assert not any(Path(path).is_relative_to(station.root) for _name, path in _sources(station.config, {}))
