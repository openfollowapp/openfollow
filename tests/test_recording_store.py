# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
"""Recording folders, their metadata, and the marker track written beside each video."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openfollow.recording import store, track
from openfollow.recording.track import ControlledMarker, MarkerSnapshot, ReceivedMarker, TrackWriter

pytestmark = pytest.mark.unit


class TestWhereRecordingsLive:
    def test_on_the_nvme_when_it_is_mounted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(store.os.path, "ismount", lambda path: path == "/mnt/nvme")
        assert store.resolve_recordings_path() == Path("/mnt/nvme/openfollow/recordings")

    def test_beside_the_station_otherwise(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(store.os.path, "ismount", lambda _path: False)
        monkeypatch.chdir(tmp_path)
        assert store.resolve_recordings_path() == tmp_path / "recordings"

    def test_free_space_of_a_folder_not_made_yet_is_its_disks(self, tmp_path: Path) -> None:
        assert store.free_bytes(tmp_path / "not" / "yet") == store.free_bytes(tmp_path)
        assert store.free_bytes(tmp_path) > 0


class TestRecordingNames:
    def test_a_name_is_the_station_and_the_browsers_time(self, tmp_path: Path) -> None:
        folder = store.create_recording_dir(tmp_path, "Stage Left / FOH", "2026-12-17T07:08:09.5-05:00")
        assert folder.name == "Stage-Left-FOH-20261217-070809"
        assert folder.is_dir()

    def test_a_second_recording_in_the_same_second_gets_its_own_folder(self, tmp_path: Path) -> None:
        first = store.create_recording_dir(tmp_path, "s", "2026-12-17T07:08:09")
        second = store.create_recording_dir(tmp_path, "s", "2026-12-17T07:08:09")
        assert (first.name, second.name) == ("s-20261217-070809", "s-20261217-070809-2")

    def test_a_second_with_no_free_name_left_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "s-20261217-070809").mkdir()
        for n in range(2, 1000):
            (tmp_path / f"s-20261217-070809-{n}").mkdir()
        with pytest.raises(FileExistsError, match="no free recording name"):
            store.create_recording_dir(tmp_path, "s", "2026-12-17T07:08:09")

    @pytest.mark.parametrize("station", ["", "  ", "///", "ÄÖÜ"])
    def test_a_station_name_with_nothing_usable_still_names_the_folder(self, tmp_path: Path, station: str) -> None:
        assert store.create_recording_dir(tmp_path, station, "2026-12-17T07:08:09").name == "station-20261217-070809"

    def test_a_long_station_name_is_cut(self, tmp_path: Path) -> None:
        name = store.create_recording_dir(tmp_path, "x" * 80, "2026-12-17T07:08:09").name
        assert name == "x" * 40 + "-20261217-070809"

    @pytest.mark.parametrize("started_at", ["", "yesterday", None, 17])
    def test_an_unreadable_time_is_refused(self, tmp_path: Path, started_at: Any) -> None:
        with pytest.raises(ValueError, match="ISO 8601"):
            store.create_recording_dir(tmp_path, "s", started_at)
        assert not any(tmp_path.iterdir())


def _meta(**changes: Any) -> store.RecordingMeta:
    meta = store.RecordingMeta(
        name="s-20261217-070809",
        station="s",
        started_at="2026-12-17T07:08:09",
        source_type="srt",
        source="srt://198.51.100.7:5000",
    )
    return store.RecordingMeta(**{**meta.__dict__, **changes})


class TestRecordingMeta:
    def test_metadata_survives_the_disk(self, tmp_path: Path) -> None:
        meta = (
            _meta()
            .with_file(store.RecordedFile("a-01.mkv", "a-01.jsonl", 0.0))
            .with_file(store.RecordedFile("a-02.mkv", "a-02.jsonl", 12.5))
            .ended(store.END_DISK_FULL, "less than 2 GB free", 61.25)
        )
        store.write_meta(tmp_path, meta)
        assert store.read_meta(tmp_path) == meta
        on_disk = json.loads((tmp_path / store.META_NAME).read_text())
        assert on_disk["version"] == 1
        assert on_disk["state"] == store.STATE_STOPPED
        assert not list(tmp_path.glob(".*.tmp"))

    def test_a_file_without_a_frame_yet_has_no_start(self, tmp_path: Path) -> None:
        meta = _meta().with_file(store.RecordedFile("a.mkv", "a.jsonl", None))
        store.write_meta(tmp_path, meta)
        assert store.read_meta(tmp_path) == meta
        placed = meta.with_start("a.mkv", 2.5).with_start("missing.mkv", 9.0)
        assert placed.files == (store.RecordedFile("a.mkv", "a.jsonl", 2.5),)

    @pytest.mark.parametrize(("value", "expected"), [(2.5, 2.5), (3, 3.0), ("1.25", 1.25), (None, None)])
    def test_a_written_start_reads_back(self, value: Any, expected: float | None) -> None:
        meta = store.RecordingMeta.from_json({"files": [{"video": "a.mkv", "track": "a.jsonl", "started_s": value}]})
        assert meta.files[0].started_s == expected

    @pytest.mark.parametrize("value", ["soon", [1], {}])
    def test_an_unreadable_start_reads_as_none(self, value: Any) -> None:
        meta = store.RecordingMeta.from_json({"files": [{"video": "a.mkv", "track": "a.jsonl", "started_s": value}]})
        assert meta.files[0].started_s is None

    def test_a_file_is_taken_out_by_its_video(self) -> None:
        meta = _meta().with_file(store.RecordedFile("a.mkv", "a.jsonl", 0.0))
        meta = meta.with_file(store.RecordedFile("b.mkv", "b.jsonl", 3.0))
        assert [f.video for f in meta.without_file("a.mkv").files] == ["b.mkv"]

    @pytest.mark.parametrize("content", ["", "{", "[]", '"x"'])
    def test_unreadable_metadata_reads_as_none(self, tmp_path: Path, content: str) -> None:
        (tmp_path / store.META_NAME).write_text(content)
        assert store.read_meta(tmp_path) is None

    def test_missing_metadata_reads_as_none(self, tmp_path: Path) -> None:
        assert store.read_meta(tmp_path) is None

    def test_metadata_with_gaps_reads_as_interrupted_and_keeps_its_good_files(self) -> None:
        meta = store.RecordingMeta.from_json(
            {"name": "n", "files": [{"video": "a.mkv", "track": "a.jsonl"}, {"video": "b.mkv"}, "junk"]}
        )
        assert meta.state == store.STATE_INTERRUPTED
        assert meta.files == (store.RecordedFile("a.mkv", "a.jsonl", None),)
        assert meta.duration_s == 0.0

    def test_a_recording_that_cannot_be_marked_is_not_reported_as_marked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
            store.write_meta(tmp_path / name, _meta(name=name, state=store.STATE_RECORDING))
        real_write = store.write_meta

        def write(folder: Path, meta: store.RecordingMeta) -> None:
            if folder.name == "a":
                raise OSError("read-only")
            real_write(folder, meta)

        monkeypatch.setattr(store, "write_meta", write)
        assert store.mark_interrupted(tmp_path) == ["b"]

    def test_only_recordings_still_running_are_marked_interrupted(self, tmp_path: Path) -> None:
        for name, state in (("a", store.STATE_RECORDING), ("b", store.STATE_STOPPED), ("c", store.STATE_RECORDING)):
            (tmp_path / name).mkdir()
            store.write_meta(tmp_path / name, _meta(name=name, state=state))
        (tmp_path / "no-meta").mkdir()
        (tmp_path / "stray.txt").write_text("x")

        assert store.mark_interrupted(tmp_path) == ["a", "c"]
        assert [store.read_meta(tmp_path / n).state for n in "abc"] == [  # type: ignore[union-attr]
            store.STATE_INTERRUPTED,
            store.STATE_STOPPED,
            store.STATE_INTERRUPTED,
        ]

    def test_no_recordings_folder_means_nothing_to_mark(self, tmp_path: Path) -> None:
        assert store.mark_interrupted(tmp_path / "none") == []

    def test_the_settings_snapshot_carries_no_secret(self, tmp_path: Path) -> None:
        store.write_config_snapshot(
            tmp_path,
            {
                "web_pin": "1234",
                "rtsp_user": "",
                "srt_host": "srt://198.51.100.7:5000?passphrase=hunter22",
                "outputs": [{"rtsp_password": "x", "name": "keep"}],
                "grid": {"width": 10.0},
            },
        )
        saved = json.loads((tmp_path / store.CONFIG_NAME).read_text())
        assert saved["web_pin"] == "***"
        assert saved["rtsp_user"] == "(empty)"
        assert "hunter22" not in saved["srt_host"]
        assert saved["outputs"] == [{"rtsp_password": "***", "name": "keep"}]
        assert saved["grid"] == {"width": 10.0}


def _marker(pos: tuple[float, float, float], **extra: Any) -> SimpleNamespace:
    return SimpleNamespace(
        pos=pos, sent_pos=extra.get("sent", pos), speed=extra.get("speed", (0.0, 0.0, 0.0)), status=1.0
    )


class TestMarkerSnapshot:
    def test_controlled_and_received_markers_as_they_are_this_frame(self) -> None:
        server_markers = {2: _marker((1.0, 2.0, 0.0), sent=(0.9, 2.0, 0.0)), 1: _marker((0.0, 0.0, 1.0))}
        received = {5: _marker((3.0, 3.0, 0.0), speed=(0.1, 0.0, 0.0)), 2: _marker((9.0, 9.0, 9.0))}
        app = SimpleNamespace(
            _controlled_ids=[2, 1, 7],
            _viewer_ids=[5, 2, 8, 1],
            _server=SimpleNamespace(get_marker=server_markers.get),
            _psn_receiver=SimpleNamespace(get_marker=received.get, is_marker_online=lambda marker_id: marker_id == 5),
        )
        snapshot = track.marker_snapshot(app)
        # Sorted; a controlled marker is never also listed as received; an unknown id is skipped.
        assert [m.marker_id for m in snapshot.controlled] == [1, 2]
        assert snapshot.controlled[1].sent == (0.9, 2.0, 0.0)
        assert snapshot.received == (ReceivedMarker(5, (3.0, 3.0, 0.0), (0.1, 0.0, 0.0), True),)

    def test_no_psn_services_means_no_markers(self) -> None:
        app = SimpleNamespace(_controlled_ids=[1], _viewer_ids=[1, 2], _server=None, _psn_receiver=None)
        assert track.marker_snapshot(app) == track.EMPTY_SNAPSHOT


_SNAPSHOT = MarkerSnapshot(
    controlled=(ControlledMarker(1, (1.000049, 2.5, -0.00004), (1.0, 2.5, 0.0), (0.12345, 0.0, 0.0), 0.5),),
    received=(ReceivedMarker(4, (0.0, 1.0, 2.0), (0.0, 0.0, 0.0), False),),
)


class TestTrackRows:
    def test_a_row_carries_the_frames_times_and_the_markers(self) -> None:
        start = datetime.fromisoformat("2026-12-17T19:30:05.250+01:00")
        row = track.track_row(0.033333, 12.0004999, start, _SNAPSHOT)
        assert row == {
            "pts": 0.0333,
            "t": 12.0005,
            "time": "2026-12-17T19:30:17.250+01:00",
            "controlled": [
                {"id": 1, "pos": [1.0, 2.5, -0.0], "sent": [1.0, 2.5, 0.0], "speed": [0.1235, 0.0, 0.0], "status": 0.5}
            ],
            "received": [{"id": 4, "pos": [0.0, 1.0, 2.0], "speed": [0.0, 0.0, 0.0], "online": False}],
        }

    def test_without_a_start_time_a_row_has_no_clock_time(self) -> None:
        assert "time" not in track.track_row(0.0, 0.0, None, track.EMPTY_SNAPSHOT)


def _wait(condition: Any) -> None:
    end = time.monotonic() + 5.0
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


class TestTrackWriter:
    def test_rows_are_written_one_per_line_in_order(self, tmp_path: Path) -> None:
        writer = TrackWriter(tmp_path / "t.jsonl", None)
        for i in range(50):
            writer.add(i / 30, i / 30, _SNAPSHOT)
        writer.close()
        lines = (tmp_path / "t.jsonl").read_text().splitlines()
        assert [json.loads(line)["pts"] for line in lines] == [round(i / 30, 4) for i in range(50)]
        assert (writer.written, writer.dropped, writer.error) == (50, 0, "")
        assert " " not in lines[0]

    def test_a_track_that_waited_for_rows_still_writes_the_next_one(self, tmp_path: Path) -> None:
        writer = TrackWriter(tmp_path / "t.jsonl", None)
        # Longer than the writer waits for a row before it looks again.
        time.sleep(track._POLL_S * 4)
        writer.add(0.5, 0.5, _SNAPSHOT)
        _wait(lambda: writer.written == 1)
        writer.close()
        assert len((tmp_path / "t.jsonl").read_text().splitlines()) == 1

    def test_a_track_that_cannot_be_written_drops_its_rows_without_blocking(self, tmp_path: Path) -> None:
        writer = TrackWriter(tmp_path / "missing" / "t.jsonl", None)
        _wait(lambda: writer.error != "")
        started = time.monotonic()
        for _ in range(5):
            writer.add(0.0, 0.0, track.EMPTY_SNAPSHOT)
        writer.close()
        assert time.monotonic() - started < 1.0
        assert (writer.written, writer.dropped) == (0, 5)

    def test_a_full_queue_drops_the_newest_rows(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(track, "_QUEUE_ROWS", 3)
        path = tmp_path / "t.jsonl"
        os.mkfifo(path)
        # Opened, never read: the writer stalls on its first row.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            writer = TrackWriter(path, None)
            for _ in range(2000):
                writer.add(0.0, 0.0, _SNAPSHOT)
            assert writer.dropped > 0
        finally:
            os.close(fd)

    def test_closing_on_a_stalled_disk_returns_and_the_file_is_still_finished(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        os.mkfifo(path)
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            writer = TrackWriter(path, None)
            for i in range(600):
                writer.add(i, i, _SNAPSHOT)
            started = time.monotonic()
            writer.close(timeout_s=0.2)
            assert time.monotonic() - started < 1.0
            # Once the disk takes it, every row arrives and the file is closed.
            os.set_blocking(fd, True)
            data = b""
            while chunk := os.read(fd, 65536):
                data += chunk
        finally:
            os.close(fd)
        assert len(data.splitlines()) == 600
        assert writer.written == 600
