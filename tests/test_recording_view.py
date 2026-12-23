# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""What the web Recording section shows for each state of the recorder and the disk."""

from __future__ import annotations

import locale
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openfollow.configuration import AppConfig
from openfollow.recording import store
from openfollow.recording.service import RecordingService
from openfollow.web import recording_view
from openfollow.web.recording_view import Notice, RecordingRow, recorder_state, recorder_view, recordings_view

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("recordings_end")]

_GB = 1000**3


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def disk(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"kind": store.STORAGE_NVME, "free": 412 * _GB, "total": 476 * _GB, "error": None}

    def read(_path: Path) -> store.Storage:
        if state["error"] is not None:
            raise state["error"]
        return store.Storage(state["kind"], state["free"], state["total"])

    monkeypatch.setattr(store, "storage", read)
    return state


@pytest.fixture()
def clock() -> _Clock:
    return _Clock()


@pytest.fixture()
def control(tmp_path: Path, clock: _Clock) -> SimpleNamespace:
    return SimpleNamespace(
        recording=RecordingService(None, root=tmp_path / "rec", free_bytes=lambda _p: 100 * _GB, clock=clock)
    )


def _cfg(source: str = "rtsp") -> AppConfig:
    cfg = AppConfig()
    cfg.video_source_type = source
    return cfg


def _start(control: SimpleNamespace, started_at: str = "2026-12-17T21:05:00+01:00") -> str:
    service: RecordingService = control.recording
    return service.start(
        started_at, station="Stage", source_type="rtsp", source="", config={}, tap=None, recordable=True
    )


class TestRecorder:
    def test_idle_with_a_source_that_records(self, control: SimpleNamespace, disk: dict[str, Any]) -> None:
        view = recorder_view(control, _cfg())
        assert (view.chip_level, view.chip) == ("info", "Idle")
        assert view.lines == ("Source: RTSP", "Storage: NVMe, 412 GB free of 476 GB")
        assert view.notices == ()
        assert (view.running, view.can_act) == (False, True)

    @pytest.mark.parametrize("source", ["ndi", "testpattern", "no-such-input"])
    def test_a_source_that_cannot_be_recorded_holds_back_the_start(
        self, control: SimpleNamespace, disk: dict[str, Any], source: str
    ) -> None:
        view = recorder_view(control, _cfg(source))
        assert not view.can_act
        assert view.notices[0].sub == "Only RTSP, RTP and SRT video can be recorded."
        assert view.notices[0].text.endswith(" cannot be recorded.")

    def test_an_ndi_source_is_named(self, control: SimpleNamespace, disk: dict[str, Any]) -> None:
        view = recorder_view(control, _cfg("ndi"))
        assert view.notices[0].text == "NDI® cannot be recorded."
        assert view.lines[0] == "Source: NDI®"

    @pytest.mark.parametrize(
        ("reason", "text"),
        [
            (store.END_DISK_FULL, "The last recording stopped: less than 2 GB free."),
            (store.END_OPERATOR, "Less than 2 GB free for recordings."),
        ],
    )
    def test_a_disk_without_room_holds_back_the_start(
        self, control: SimpleNamespace, disk: dict[str, Any], reason: str, text: str
    ) -> None:
        _start(control)
        control.recording.stop(reason)
        disk["free"] = store.RESERVE_BYTES - 1
        view = recorder_view(control, _cfg())
        assert view.notices == (Notice("error", text, "Delete recordings you no longer need, then record again."),)
        assert not view.can_act
        disk["free"] = store.RESERVE_BYTES
        assert recorder_view(control, _cfg()).can_act

    def test_the_reserve_is_in_the_units_the_page_shows(self, control: SimpleNamespace, disk: dict[str, Any]) -> None:
        disk["free"] = 2_100_000_000
        view = recorder_view(control, _cfg())
        assert view.lines[1].startswith("Storage: NVMe, 2.1 GB free")
        assert view.can_act

    def test_a_write_error_is_named_until_the_next_recording(
        self, control: SimpleNamespace, disk: dict[str, Any]
    ) -> None:
        _start(control)
        control.recording.stop(store.END_WRITE_ERROR, "Could not write")
        view = recorder_view(control, _cfg())
        assert view.notices == (
            Notice(
                "error", "The last recording stopped: it could not be written.", "Check the storage, then record again."
            ),
        )
        assert view.can_act

    def test_unreadable_storage_holds_back_the_start(self, control: SimpleNamespace, disk: dict[str, Any]) -> None:
        disk["error"] = OSError(5, "I/O error")
        view = recorder_view(control, _cfg())
        assert view.lines[1] == "Storage: not readable"
        assert view.notices[0].text == "The recording storage cannot be read."
        assert not view.can_act

    @pytest.mark.parametrize(
        ("kind", "name"),
        [(store.STORAGE_SD_CARD, "SD card"), (store.STORAGE_EMMC, "eMMC"), (store.STORAGE_DISK, "System disk")],
    )
    def test_the_storage_is_named_and_an_sd_card_is_a_caution(
        self, control: SimpleNamespace, disk: dict[str, Any], kind: str, name: str
    ) -> None:
        disk.update(kind=kind, free=int(21.4 * _GB), total=int(59.1 * _GB))
        view = recorder_view(control, _cfg())
        assert view.lines[1] == f"Storage: {name}, 21.4 GB free of 59.1 GB"
        sd = Notice("warning", "Recordings are stored on the SD card.", "Record to an NVMe for long recordings.")
        assert view.notices == ((sd,) if kind == store.STORAGE_SD_CARD else ())
        assert view.can_act

    def test_a_paused_recording(self, control: SimpleNamespace, disk: dict[str, Any], clock: _Clock) -> None:
        _start(control)
        clock.now += 754
        control.recording.poll()
        view = recorder_view(control, _cfg())
        assert (view.chip_level, view.chip, view.running, view.can_act) == ("info", "Paused", True, True)
        assert view.lines[0] == "Running for 0:12:34, since 17 Dec 2026, 21:05"
        assert view.lines[1] == "No file yet"
        assert view.notices == (
            Notice(
                "",
                "No video is arriving from the camera.",
                "The recording goes on in a new file when the video returns.",
            ),
        )

    def test_a_recording_paused_on_a_source_that_cannot_be_recorded(
        self, control: SimpleNamespace, disk: dict[str, Any]
    ) -> None:
        _start(control)
        view = recorder_view(control, _cfg("ndi"))
        assert view.notices[0] == Notice(
            "", "NDI® cannot be recorded.", "The recording goes on in a new file when RTSP, RTP or SRT video returns."
        )
        assert view.can_act

    @pytest.mark.parametrize(("files", "line"), [(1, "1 file, 2.9 GB"), (2, "2 files, 2.9 GB"), (3, "3 files, 2.9 GB")])
    def test_a_recording_that_writes(
        self, control: SimpleNamespace, disk: dict[str, Any], monkeypatch: pytest.MonkeyPatch, files: int, line: str
    ) -> None:
        _start(control)
        status = control.recording.status()
        monkeypatch.setattr(
            control.recording,
            "status",
            lambda: recording_view.RecordingStatus(**{**status.__dict__, "state": "recording", "files": files}),
        )
        monkeypatch.setattr(store, "folder_bytes", lambda _folder: int(2.9 * _GB))
        view = recorder_view(control, _cfg())
        assert (view.chip_level, view.chip) == ("ok", "Recording")
        assert view.lines[1] == line
        assert view.notices == ()

    def test_the_size_of_a_running_recording_is_its_folder(
        self, control: SimpleNamespace, disk: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        name = _start(control)
        status = control.recording.status()
        monkeypatch.setattr(
            control.recording,
            "status",
            lambda: recording_view.RecordingStatus(**{**status.__dict__, "files": 1}),
        )
        folder = control.recording.root / name
        (folder / "a.mkv").write_bytes(b"x" * (3 * 1000**3 // 1000))
        assert (
            recorder_view(control, _cfg()).lines[1]
            == f"1 file, {recording_view.format_bytes(store.folder_bytes(folder))}"
        )

    def test_a_station_without_recording(self, disk: dict[str, Any]) -> None:
        for control in (None, SimpleNamespace(recording=None)):
            view = recorder_view(control, _cfg())
            assert (view.chip, view.can_act, view.running) == ("Unavailable", False, False)
            assert view.notices[0].text == "Recording is not available on this station."

    def test_the_key_follows_what_is_shown(self, control: SimpleNamespace, disk: dict[str, Any]) -> None:
        first = recorder_view(control, _cfg()).key
        assert recorder_view(control, _cfg()).key == first
        disk["free"] -= 10 * _GB
        assert recorder_view(control, _cfg()).key != first


def _recorded(root: Path, name: str, **changes: Any) -> None:
    folder = root / name
    folder.mkdir(parents=True)
    meta = store.RecordingMeta(
        name=name, station="s", started_at="2026-12-17T19:30:05+01:00", source_type="rtsp", source=""
    )
    store.write_meta(folder, store.RecordingMeta(**{**meta.__dict__, **changes}))


class TestRecordings:
    @pytest.mark.parametrize(
        ("changes", "level", "ended"),
        [
            ({"state": store.STATE_STOPPED, "end_reason": store.END_OPERATOR}, "", "Stopped"),
            ({"state": store.STATE_STOPPED, "end_reason": store.END_APP_STOP}, "", "OpenFollow stopped"),
            ({"state": store.STATE_STOPPED, "end_reason": store.END_DISK_FULL}, "off", "Disk full"),
            ({"state": store.STATE_STOPPED, "end_reason": store.END_WRITE_ERROR}, "off", "Write error"),
            ({"state": store.STATE_STOPPED, "end_reason": store.END_STATION_RESTART}, "", "Station restarted"),
            ({"state": store.STATE_STOPPED, "end_reason": store.END_STATION_SHUTDOWN}, "", "Station shut down"),
            ({"state": store.STATE_STOPPED, "end_reason": "something new"}, "", "Stopped"),
            ({"state": store.STATE_INTERRUPTED}, "warn", "Interrupted"),
            ({"state": store.STATE_RECORDING}, "warn", "Interrupted"),
        ],
    )
    def test_how_each_recording_ended(
        self, control: SimpleNamespace, changes: dict[str, Any], level: str, ended: str
    ) -> None:
        _recorded(control.recording.root, "r", **changes)
        (row,) = recordings_view(control)
        assert (row.ended_level, row.ended) == (level, ended)

    def test_a_row(self, control: SimpleNamespace) -> None:
        files = tuple(store.RecordedFile(f"r-0{i}.mkv", f"r-0{i}.jsonl", 0.0) for i in (1, 2))
        _recorded(
            control.recording.root,
            "r",
            state=store.STATE_STOPPED,
            end_reason=store.END_OPERATOR,
            duration_s=6130.9,
            files=files,
        )
        (row,) = recordings_view(control)
        size = (control.recording.root / "r" / store.META_NAME).stat().st_size
        assert row == RecordingRow(
            "r", "17 Dec 2026, 19:30", "1:42:10", 2, f"{size / 1000**2:.0f} MB", size, "", "Stopped"
        )

    def test_no_service_lists_nothing(self) -> None:
        assert recordings_view(None) == ()
        assert recordings_view(SimpleNamespace(recording=None)) == ()

    def test_a_folder_that_cannot_be_read_lists_nothing_it_could_mistake(self, control: SimpleNamespace) -> None:
        def unreadable() -> list[store.RecordingEntry]:
            raise PermissionError(13, "Permission denied")

        control.recording.recordings = unreadable
        assert recordings_view(control) is None
        assert recording_view.rows_key(None) != recording_view.rows_key(())

    def test_the_key_follows_the_rows(self, control: SimpleNamespace) -> None:
        empty = recording_view.rows_key(recordings_view(control))
        _recorded(control.recording.root, "r", state=store.STATE_STOPPED)
        assert recording_view.rows_key(recordings_view(control)) != empty


def _row(files: int) -> RecordingRow:
    return RecordingRow("r", "17 Dec 2026, 19:30", "1:42:10", files, "9.8 GB", 9_800_000_000, "", "Stopped")


@pytest.mark.parametrize(
    ("files", "what"),
    [
        (1, "its video file (9.8 GB) and its marker track"),
        (3, "its 3 video files (9.8 GB) and their marker tracks"),
        (0, "its folder (9.8 GB)"),
    ],
)
def test_the_delete_question_names_what_goes(files: int, what: str) -> None:
    assert _row(files).delete_question == (
        f"The recording started on 17 Dec 2026, 19:30 is removed from this station: {what}. This cannot be undone."
    )


@pytest.mark.parametrize(
    ("count", "text"),
    [
        (0, "0 MB"),
        (849_600_000, "850 MB"),
        (999_999_999, "1000 MB"),
        (1_000_000_000, "1.0 GB"),
        (99_940_000_000, "99.9 GB"),
        (100 * _GB, "100 GB"),
        (476 * _GB, "476 GB"),
    ],
)
def test_sizes(count: int, text: str) -> None:
    assert recording_view.format_bytes(count) == text


@pytest.mark.parametrize(
    ("seconds", "text"), [(0, "0:00:00"), (59.9, "0:00:59"), (754, "0:12:34"), (36610, "10:10:10"), (-1, "0:00:00")]
)
def test_durations(seconds: float, text: str) -> None:
    assert recording_view.format_duration(seconds) == text


@pytest.mark.parametrize(
    ("started_at", "text"),
    [
        ("2026-12-07T09:05:00+01:00", "7 Dec 2026, 09:05"),
        ("2026-12-17T21:05:59.999-08:00", "17 Dec 2026, 21:05"),
        ("garbage", "garbage"),
    ],
)
def test_start_times_read_as_the_browser_showed_them(started_at: str, text: str) -> None:
    assert recording_view.format_started(started_at) == text


_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


@pytest.fixture
def german_time_names() -> Any:
    # GTK sets the process locale from the system's, so a station may run under any.
    before = locale.setlocale(locale.LC_TIME)
    for name in ("de_DE.UTF-8", "de_DE.utf8", "de_DE"):
        try:
            locale.setlocale(locale.LC_TIME, name)
            break
        except locale.Error:
            continue
    else:
        pytest.skip("no German locale on this host")
    yield
    locale.setlocale(locale.LC_TIME, before)


@pytest.mark.usefixtures("german_time_names")
def test_a_start_names_its_month_in_english_whatever_the_locale() -> None:
    texts = [recording_view.format_started(f"2026-{month:02d}-17T19:30:00") for month in range(1, 13)]
    assert texts == [f"17 {name} 2026, 19:30" for name in _MONTHS]


class TestRecorderState:
    """The recorder as the JSON API gives it."""

    @pytest.fixture()
    def cfg(self) -> AppConfig:
        cfg = _cfg()
        cfg.ui.shown_features = ["recording"]
        return cfg

    def test_idle(self, control: SimpleNamespace, disk: dict[str, Any], cfg: AppConfig) -> None:
        assert recorder_state(control, cfg) == {
            "state": "idle",
            "name": None,
            "started_at": None,
            "elapsed_s": 0.0,
            "files": 0,
            "size_bytes": 0,
            "current_file": None,
            "source": {"type": "rtsp", "recordable": True},
            "storage": {
                "kind": "nvme",
                "free_bytes": 412 * _GB,
                "total_bytes": 476 * _GB,
                "reserve_bytes": 2 * _GB,
            },
            "can_start": True,
            "reason": None,
            "last": None,
        }

    def test_running_gives_its_age_and_its_sizes(
        self,
        control: SimpleNamespace,
        disk: dict[str, Any],
        cfg: AppConfig,
        clock: _Clock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        name = _start(control)
        folder = control.recording.root / name
        for file in folder.iterdir():
            file.unlink()
        (folder / f"{name}-01.mkv").write_bytes(b"x" * 300)
        (folder / f"{name}-02.mkv").write_bytes(b"x" * 70)
        clock.now += 754.2
        control.recording.poll()
        running = replace(control.recording.status(), state="recording", files=2, current_file=f"{name}-02.mkv")
        monkeypatch.setattr(control.recording, "status", lambda: running)
        state = recorder_state(control, cfg)
        assert (state["state"], state["name"], state["elapsed_s"]) == ("recording", name, 754.2)
        assert (state["files"], state["size_bytes"]) == (2, 370)
        assert state["current_file"] == {"name": f"{name}-02.mkv", "size_bytes": 70}
        (folder / f"{name}-02.mkv").unlink()
        assert recorder_state(control, cfg)["current_file"]["size_bytes"] == 0

    @pytest.mark.parametrize(
        ("source", "disk_state", "features", "reason"),
        [
            ("rtsp", {}, [], "Recording is switched off on this station."),
            ("ndi", {}, ["recording"], "Only RTSP, RTP and SRT video can be recorded."),
            ("rtsp", {"error": OSError(5, "gone")}, ["recording"], "The recording storage cannot be read."),
            ("rtsp", {"free": 2 * _GB - 1}, ["recording"], "Less than 2 GB free on the recording disk."),
        ],
    )
    def test_says_why_a_start_is_not_possible(
        self,
        control: SimpleNamespace,
        disk: dict[str, Any],
        source: str,
        disk_state: dict[str, Any],
        features: list[str],
        reason: str,
    ) -> None:
        disk.update(disk_state)
        cfg = _cfg(source)
        cfg.ui.shown_features = features
        state = recorder_state(control, cfg)
        assert (state["can_start"], state["reason"]) == (False, reason)
        assert (state["storage"] is None) == ("error" in disk_state)

    def test_the_last_recordings_end_stays_while_the_next_runs(
        self, control: SimpleNamespace, disk: dict[str, Any], cfg: AppConfig
    ) -> None:
        name = _start(control)
        control.recording.stop(store.END_DISK_FULL, "less than 2 GB free")
        _start(control, "2026-12-17T22:00:00+01:00")
        last = recorder_state(control, cfg)["last"]
        assert last == {"name": name, "end_reason": "disk_full", "end_detail": "less than 2 GB free"}

    def test_never_gives_the_stream_url(self, control: SimpleNamespace, disk: dict[str, Any], cfg: AppConfig) -> None:
        cfg.rtsp_url = "rtsp://user:secret@198.51.100.7/s"
        _start(control)
        assert "198.51.100.7" not in repr(recorder_state(control, cfg))
