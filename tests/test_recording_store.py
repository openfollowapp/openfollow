# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
"""Recording folders, their metadata, and the marker track written beside each video."""

from __future__ import annotations

import io
import json
import os
import queue
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openfollow.marker_catalog.control_conflicts import remote_control_values
from openfollow.marker_catalog.sync import ControlValues, PeerSelection
from openfollow.psn.receiver import ViewerPositions
from openfollow.recording import store, sync, track
from openfollow.recording.track import ControlledMarker, MarkerSnapshot, ReceivedMarker, TrackWriter

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("recordings_end")]


class TestWhereRecordingsLive:
    def test_on_the_nvme_when_it_is_mounted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(store.os.path, "ismount", lambda path: path == "/mnt/nvme")
        assert store.resolve_recordings_path() == Path("/mnt/nvme/openfollow/recordings")

    def test_beside_the_station_otherwise(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(store.os.path, "ismount", lambda _path: False)
        monkeypatch.chdir(tmp_path)
        assert store.resolve_recordings_path() == tmp_path / "recordings"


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

    @pytest.mark.parametrize(
        ("station", "expected"),
        [("Straße 2", "Strasse-2"), ("Bühne Links", "Buhne-Links"), ("Café Süd", "Cafe-Sud"), ("ÄÖÜ", "AOU")],
    )
    def test_a_station_name_is_spelled_in_ascii(self, tmp_path: Path, station: str, expected: str) -> None:
        folder = store.create_recording_dir(tmp_path, station, "2026-12-17T07:08:09")
        assert folder.name == f"{expected}-20261217-070809"

    @pytest.mark.parametrize("station", ["", "  ", "///", "\ue000\U000f0000"])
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

    @pytest.mark.parametrize(
        "content",
        [
            "",
            "{",
            "[]",
            '"x"',
            '{"duration_s": "x"}',
            '{"files": 3}',
            '{"duration_s": [1]}',
            '{"duration_s": Infinity}',
            '{"duration_s": NaN}',
            '{"duration_s": 1' + "0" * 400 + "}",
        ],
    )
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


def _config(profiles: dict[int, str] | None = None, *, prediction: bool = True) -> SimpleNamespace:
    features = ["output_prediction"] if prediction else []
    return SimpleNamespace(marker_prediction_profiles=profiles or {}, ui=SimpleNamespace(shown_features=features))


_PEER = "192.0.2.20"


def _viewer_positions(entries: dict[tuple[int, str], ViewerPositions]) -> Any:
    return lambda marker_id, source: entries.get((marker_id, source))


class TestMarkerSnapshot:
    def test_controlled_and_received_markers_as_they_are_this_frame(self) -> None:
        server_markers = {2: _marker((1.0, 2.0, 0.0), sent=(0.9, 2.0, 0.0)), 1: _marker((0.0, 0.0, 1.0))}
        received = {5: _marker((3.0, 3.0, 0.0), speed=(0.1, 0.0, 0.0)), 2: _marker((9.0, 9.0, 9.0))}
        app = SimpleNamespace(
            _config=_config(),
            _controlled_ids=[2, 1, 7],
            _viewer_ids=[5, 2, 8, 1],
            _server=SimpleNamespace(get_marker=server_markers.get),
            _psn_receiver=SimpleNamespace(
                get_marker=received.get,
                is_marker_online=lambda marker_id: marker_id == 5,
                viewer_positions=_viewer_positions({}),
            ),
        )
        snapshot = track.marker_snapshot(app)
        # Sorted; a controlled marker is never also listed as received; an unknown id is skipped.
        assert [m.marker_id for m in snapshot.controlled] == [1, 2]
        assert snapshot.controlled[1].sent == (0.9, 2.0, 0.0)
        assert snapshot.received == (ReceivedMarker(5, (3.0, 3.0, 0.0), (0.1, 0.0, 0.0), True),)

    def test_no_psn_services_means_no_markers(self) -> None:
        app = SimpleNamespace(
            _config=_config(), _controlled_ids=[1], _viewer_ids=[1, 2], _server=None, _psn_receiver=None
        )
        assert track.marker_snapshot(app) == track.EMPTY_SNAPSHOT

    @pytest.mark.parametrize(("prediction", "want"), [(True, ["off", "fast"]), (False, ["off", "off"])])
    def test_each_controlled_marker_carries_the_profile_it_runs_on(self, prediction: bool, want: list[str]) -> None:
        markers = {1: _marker((0.0, 0.0, 0.0)), 2: _marker((1.0, 0.0, 0.0))}
        app = SimpleNamespace(
            _config=_config({2: "fast"}, prediction=prediction),
            _controlled_ids=[1, 2],
            _viewer_ids=[],
            _server=SimpleNamespace(get_marker=markers.get),
            _psn_receiver=None,
        )
        assert [m.profile for m in track.marker_snapshot(app).controlled] == want

    @pytest.mark.parametrize(
        ("controllers", "entries", "want"),
        [
            ({5: _PEER}, {(5, _PEER): ViewerPositions((3.0, 3.0, 0.0), (2.5, 3.0, 0.0))}, (2.5, 3.0, 0.0)),
            ({5: _PEER}, {}, None),
            ({}, {(5, _PEER): ViewerPositions((3.0, 3.0, 0.0), (2.5, 3.0, 0.0))}, None),
            (None, {(5, _PEER): ViewerPositions((3.0, 3.0, 0.0), (2.5, 3.0, 0.0))}, None),
        ],
    )
    def test_a_received_marker_carries_its_operator_position_where_its_stream_gives_one(
        self, controllers: dict[int, str] | None, entries: dict[tuple[int, str], ViewerPositions], want: Any
    ) -> None:
        received = {5: _marker((3.0, 3.0, 0.0))}
        app = SimpleNamespace(
            _config=_config(),
            _controlled_ids=[],
            _viewer_ids=[5],
            _server=None,
            _psn_receiver=SimpleNamespace(
                get_marker=received.get, is_marker_online=lambda _: True, viewer_positions=_viewer_positions(entries)
            ),
        )
        (marker,) = track.marker_snapshot(app, controllers).received
        assert (marker.pos, marker.operator) == ((3.0, 3.0, 0.0), want)

    @staticmethod
    def _peer(name: str, profile: str | None) -> PeerSelection:
        values = {} if profile is None else {5: ControlValues(1.0, 0.1, 3.0, profile)}
        return PeerSelection(station_id=name, station_name=name, controlled_ids=[5], control_values=values)

    @pytest.mark.parametrize(
        ("controlled", "peers", "want"),
        [
            pytest.param([], [("A", "fast")], "fast", id="one-controller"),
            pytest.param([], [("A", "off")], "off", id="one-controller-off"),
            pytest.param([], [("A", None)], None, id="older-version-sends-none"),
            pytest.param([], [("A", "fast"), ("B", "slow")], None, id="two-controllers"),
            pytest.param([], [], None, id="no-controller"),
            pytest.param([5], [("A", "fast")], None, id="this-station-controls-it"),
        ],
    )
    def test_a_received_marker_carries_its_controllers_profile_as_its_card_reads_it(
        self, controlled: list[int], peers: list[tuple[str, str | None]], want: str | None
    ) -> None:
        received = {5: _marker((3.0, 3.0, 0.0))}
        app = SimpleNamespace(
            _config=_config(),
            _controlled_ids=controlled,
            _viewer_ids=[5],
            _server=SimpleNamespace(get_marker=received.get),
            _psn_receiver=SimpleNamespace(
                get_marker=received.get, is_marker_online=lambda _: True, viewer_positions=_viewer_positions({})
            ),
        )
        values = remote_control_values(controlled, [self._peer(*peer) for peer in peers])
        snapshot = track.marker_snapshot(app, {}, values)
        assert [m.profile for m in snapshot.received] == ([] if controlled else [want])

    def test_values_for_another_marker_leave_the_profile_out(self) -> None:
        received = {5: _marker((3.0, 3.0, 0.0))}
        app = SimpleNamespace(
            _config=_config(),
            _controlled_ids=[],
            _viewer_ids=[5],
            _server=None,
            _psn_receiver=SimpleNamespace(
                get_marker=received.get, is_marker_online=lambda _: True, viewer_positions=_viewer_positions({})
            ),
        )
        (marker,) = track.marker_snapshot(app, None, {6: ControlValues(1.0, 0.1, 3.0, "fast")}).received
        assert marker.profile is None


_SNAPSHOT = MarkerSnapshot(
    controlled=(ControlledMarker(1, (1.000049, 2.5, -0.00004), (1.0, 2.5, 0.0), (0.12345, 0.0, 0.0), 0.5, "slow"),),
    received=(
        ReceivedMarker(4, (0.0, 1.0, 2.0), (0.0, 0.0, 0.0), False),
        ReceivedMarker(6, (1.0, 1.0, 0.0), (0.0, 0.0, 0.0), True, (0.900049, 1.0, 0.0)),
        ReceivedMarker(7, (2.0, 1.0, 0.0), (0.0, 0.0, 0.0), True, profile="medium"),
    ),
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
                {
                    "id": 1,
                    "pos": [1.0, 2.5, -0.0],
                    "sent": [1.0, 2.5, 0.0],
                    "speed": [0.1235, 0.0, 0.0],
                    "status": 0.5,
                    "profile": "slow",
                }
            ],
            "received": [
                {"id": 4, "pos": [0.0, 1.0, 2.0], "speed": [0.0, 0.0, 0.0], "online": False},
                {
                    "id": 6,
                    "pos": [1.0, 1.0, 0.0],
                    "speed": [0.0, 0.0, 0.0],
                    "online": True,
                    "operator": [0.9, 1.0, 0.0],
                },
                {"id": 7, "pos": [2.0, 1.0, 0.0], "speed": [0.0, 0.0, 0.0], "online": True, "profile": "medium"},
            ],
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
        writer.close(wait_s=0.5)
        lines = (tmp_path / "t.jsonl").read_text().splitlines()
        assert [json.loads(line)["pts"] for line in lines] == [round(i / 30, 4) for i in range(50)]
        assert (writer.written, writer.dropped, writer.error) == (50, 0, "")
        assert " " not in lines[0]

    def test_a_closed_track_is_synced_whole_with_its_folder_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        synced: list[tuple[Path, int]] = []
        monkeypatch.setattr(sync, "sync_path", lambda p: synced.append((p, p.stat().st_size if p.is_file() else -1)))
        writer = TrackWriter(tmp_path / "t.jsonl", None)
        for i in range(50):
            writer.add(i / 30, i / 30, _SNAPSHOT)
        writer.close(wait_s=0.5)
        writer.wait(5.0)
        assert not writer.closing
        path = tmp_path / "t.jsonl"
        assert synced == [(path, path.stat().st_size), (tmp_path, -1)]

    def test_a_track_a_slow_disk_is_finishing_can_be_waited_for(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        disk = threading.Event()

        def slow_row(*_args: Any) -> dict[str, Any]:
            disk.wait(5.0)
            return {}

        monkeypatch.setattr(track, "track_row", slow_row)
        monkeypatch.setattr(sync, "sync_path", lambda _path: None)
        writer = TrackWriter(tmp_path / "t.jsonl", None)
        writer.add(0.0, 0.0, _SNAPSHOT)
        writer.close(wait_s=0.05)
        assert writer.closing
        # A row still waiting for the disk is not a dropped one.
        assert writer.dropped == 0
        started = time.monotonic()
        writer.wait(0.2)
        assert time.monotonic() - started < 1.0
        assert writer.closing
        threading.Timer(0.2, disk.set).start()
        writer.wait(5.0)
        assert not writer.closing
        assert writer.written == 1

    def test_a_close_does_not_wait_for_the_disk_to_sync_the_track(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        disk = threading.Event()
        monkeypatch.setattr(sync, "sync_path", lambda _path: disk.wait(5.0))
        writer = TrackWriter(tmp_path / "t.jsonl", None)
        writer.add(0.0, 0.0, _SNAPSHOT)
        started = time.monotonic()
        writer.close(wait_s=5.0)
        # Well short of the sync held below.
        assert time.monotonic() - started < 3.0
        assert writer.written == 1
        assert writer.closing
        disk.set()
        writer.wait(5.0)
        assert not writer.closing

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    def test_a_track_whose_rows_cannot_be_made_does_not_hold_the_caller(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*_args: Any) -> dict[str, Any]:
            raise ValueError("row failed")

        monkeypatch.setattr(track, "track_row", fail)
        writer = TrackWriter(tmp_path / "t.jsonl", None)
        writer.add(0.0, 0.0, _SNAPSHOT)
        started = time.monotonic()
        writer.close(wait_s=5.0)
        assert time.monotonic() - started < 3.0
        writer.wait(5.0)
        assert not writer.closing

    def test_a_track_that_waited_for_rows_still_writes_the_next_one(self, tmp_path: Path) -> None:
        writer = TrackWriter(tmp_path / "t.jsonl", None)
        # Longer than the writer waits for a row before it looks again.
        time.sleep(track._POLL_S * 4)
        writer.add(0.5, 0.5, _SNAPSHOT)
        _wait(lambda: writer.written == 1)
        writer.close(wait_s=0.5)
        assert len((tmp_path / "t.jsonl").read_text().splitlines()) == 1

    def test_a_track_that_cannot_be_written_drops_its_rows_without_blocking(self, tmp_path: Path) -> None:
        writer = TrackWriter(tmp_path / "missing" / "t.jsonl", None)
        _wait(lambda: writer.error != "")
        started = time.monotonic()
        for _ in range(5):
            writer.add(0.0, 0.0, track.EMPTY_SNAPSHOT)
        writer.close(wait_s=5.0)
        assert time.monotonic() - started < 1.0
        assert (writer.written, writer.dropped) == (0, 5)

    def test_a_track_closed_while_it_fails_counts_only_its_rows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        failing, closed = threading.Event(), threading.Event()

        def hold_the_writer(*_args: Any) -> None:
            failing.set()
            closed.wait(5.0)

        monkeypatch.setattr(track.logger, "warning", hold_the_writer)
        writer = TrackWriter(tmp_path / "missing" / "t.jsonl", None)
        assert failing.wait(5.0)
        for _ in range(5):
            writer.add(0.0, 0.0, track.EMPTY_SNAPSHOT)
        writer.close()
        closed.set()
        writer.wait(5.0)
        assert not writer.closing
        assert (writer.written, writer.dropped) == (0, 5)

    def test_a_row_handed_over_as_the_track_fails_is_counted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handing_over = threading.Event()

        def fail_to_open(*_args: Any, **_kwargs: Any) -> None:
            handing_over.wait(5.0)
            raise OSError("disk gone")

        class LateQueue(queue.Queue[Any]):
            def put_nowait(self, item: Any) -> None:
                # The caller found no error; the writer gives up before the row is in.
                handing_over.set()
                writer.wait(5.0)
                super().put_nowait(item)

        monkeypatch.setattr(track.queue, "Queue", LateQueue)
        monkeypatch.setattr(Path, "open", fail_to_open)
        writer = TrackWriter(tmp_path / "t.jsonl", None)
        writer.add(0.0, 0.0, track.EMPTY_SNAPSHOT)
        assert writer.error == "disk gone"
        assert (writer.written, writer.dropped) == (0, 1)

    def test_the_row_whose_write_failed_is_counted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def disk_full(*_args: Any) -> dict[str, Any]:
            raise OSError("disk full")

        monkeypatch.setattr(track, "track_row", disk_full)
        writer = TrackWriter(tmp_path / "t.jsonl", None)
        writer.add(0.0, 0.0, _SNAPSHOT)
        writer.wait(5.0)
        assert writer.error == "disk full"
        assert (writer.written, writer.dropped) == (0, 1)

    def test_a_discarded_track_is_removed_by_its_own_thread(self, tmp_path: Path) -> None:
        path = tmp_path / "t.jsonl"
        writer = TrackWriter(path, None)
        writer.close(discard=True)
        writer.wait(5.0)
        assert not writer.closing
        assert not path.exists()

    def test_a_track_whose_thread_gave_up_is_still_discarded(self, tmp_path: Path) -> None:
        writer = TrackWriter(tmp_path / "late" / "t.jsonl", None)
        writer.wait(5.0)
        writer.path.parent.mkdir()
        writer.path.touch()
        writer.close(discard=True)
        assert not writer.path.exists()

    def test_a_full_queue_drops_the_newest_rows(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(track, "_QUEUE_ROWS", 3)
        path = tmp_path / "t.jsonl"
        os.mkfifo(path)
        # A reader, so the writer's open does not block.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            writer = TrackWriter(path, None)
            for _ in range(2000):
                writer.add(0.0, 0.0, _SNAPSHOT)
            assert writer.dropped > 0
            writer.close(wait_s=5.0)
            writer.wait(5.0)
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
            writer.close(wait_s=0.2)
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

    def test_a_track_closed_before_its_rows_are_written_is_still_closing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        disk = threading.Event()

        def slow_row(*_args: Any) -> dict[str, Any]:
            disk.wait(5.0)
            return {}

        monkeypatch.setattr(track, "track_row", slow_row)
        path = tmp_path / "t.jsonl"
        writer = TrackWriter(path, None)
        assert writer.path == path
        writer.add(0.0, 0.0, _SNAPSHOT)
        assert not writer.closing
        writer.close(wait_s=0.05)
        assert writer.closing
        disk.set()
        _wait(lambda: not writer.closing)
        assert writer.written == 1


def _recorded(root: Path, folder: str, *, started_at: str = "2026-12-17T07:08:09", **changes: Any) -> Path:
    path = root / folder
    path.mkdir(parents=True)
    store.write_meta(path, _meta(name=folder, started_at=started_at, **changes))
    return path


def _files(*names: str) -> tuple[store.RecordedFile, ...]:
    return tuple(store.RecordedFile(f"{n}.mkv", f"{n}.jsonl", 0.0) for n in names)


class TestRecordingsOnDisk:
    def test_newest_first_and_only_recordings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        listed = Path.iterdir
        monkeypatch.setattr(Path, "iterdir", lambda self: iter(sorted(listed(self))))
        _recorded(tmp_path, "b", started_at="2026-12-17T07:00:00")
        _recorded(tmp_path, "a", started_at="2026-12-17T09:00:00")
        _recorded(tmp_path, "c", started_at="2026-12-17T07:00:00")
        _recorded(tmp_path, "d", started_at="not a time")
        (tmp_path / "no-meta").mkdir()
        (tmp_path / "broken").mkdir()
        (tmp_path / "broken" / store.META_NAME).write_text("{")
        (tmp_path / "loose.txt").write_text("x")
        # Equal starts go by name; an unreadable start sorts last.
        assert [e.meta.name for e in store.list_recordings(tmp_path)] == ["a", "c", "b", "d"]

    def test_no_folder_lists_nothing(self, tmp_path: Path) -> None:
        assert store.list_recordings(tmp_path / "missing") == []

    def test_the_folder_names_the_recording(self, tmp_path: Path) -> None:
        path = _recorded(tmp_path, "renamed")
        store.write_meta(path, _meta(name="original"))
        assert store.list_recordings(tmp_path)[0].meta.name == "renamed"

    def test_size_counts_every_file_in_the_folder(self, tmp_path: Path) -> None:
        path = _recorded(tmp_path, "r")
        (path / "r-01.mkv").write_bytes(b"x" * 1000)
        (path / "r-01.jsonl").write_bytes(b"y" * 24)
        (path / "sub").mkdir()
        (path / "sub" / "ignored").write_bytes(b"z" * 5000)
        expected = 1024 + (path / store.META_NAME).stat().st_size
        assert store.list_recordings(tmp_path)[0].size_bytes == expected

    def test_a_stopped_recording_lasts_what_it_recorded(self, tmp_path: Path) -> None:
        path = _recorded(tmp_path, "r", state=store.STATE_STOPPED, duration_s=42.5, files=_files("r-01"))
        (path / "r-01.jsonl").write_text('{"t": 99.0}\n')
        assert store.list_recordings(tmp_path)[0].duration_s == 42.5

    @pytest.mark.parametrize("state", [store.STATE_INTERRUPTED, store.STATE_RECORDING])
    def test_an_unfinished_recording_lasts_until_its_last_track_row(self, tmp_path: Path, state: str) -> None:
        path = _recorded(tmp_path, "r", state=state, duration_s=5.0, files=_files("r-01", "r-02", "r-03"))
        (path / "r-01.jsonl").write_text('{"t": 1.0}\n{"t": 12.5}\n')
        # The newest file with a readable row counts: a missing track and a torn last line are passed over.
        (path / "r-02.jsonl").write_text('{"t": 20.0}\n{"t": 31.25}\n{"t": 3')
        assert store.list_recordings(tmp_path)[0].duration_s == 31.25

    @pytest.mark.parametrize("bad", ["Infinity", "NaN", "1" + "0" * 400])
    def test_a_track_row_with_no_real_time_is_passed_over(self, tmp_path: Path, bad: str) -> None:
        path = _recorded(tmp_path, "r", state=store.STATE_INTERRUPTED, files=_files("r-01"))
        (path / "r-01.jsonl").write_text(f'{{"t": 12.5}}\n{{"t": {bad}}}\n')
        assert store.list_recordings(tmp_path)[0].duration_s == 12.5

    @pytest.mark.parametrize("bad", ["Infinity", "NaN", "1" + "0" * 400])
    def test_a_file_start_with_no_real_time_reads_as_unknown(self, tmp_path: Path, bad: str) -> None:
        (tmp_path / store.META_NAME).write_text(
            f'{{"state": "stopped", "files": [{{"video": "a.mkv", "track": "a.jsonl", "started_s": {bad}}}]}}'
        )
        meta = store.read_meta(tmp_path)
        assert meta is not None
        assert meta.files[0].started_s is None

    def test_an_interrupted_recording_without_rows_lasts_nothing(self, tmp_path: Path) -> None:
        path = _recorded(tmp_path, "r", state=store.STATE_INTERRUPTED, files=_files("r-01"))
        (path / "r-01.jsonl").write_text('{"pts": 1.0}\nnot json\n[]\n')
        assert store.list_recordings(tmp_path)[0].duration_s == 0.0

    def test_only_the_tail_of_a_long_track_is_read(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(store, "_TAIL_BYTES", 40)
        path = _recorded(tmp_path, "r", state=store.STATE_INTERRUPTED, files=_files("r-01"))
        rows = "".join(f'{{"t": {i}.0, "pad": "{"p" * 10}"}}\n' for i in range(1000))
        (path / "r-01.jsonl").write_text(rows)
        assert store.list_recordings(tmp_path)[0].duration_s == 999.0
        # A tail too short for one whole row finds none, rather than reading the whole file.
        monkeypatch.setattr(store, "_TAIL_BYTES", 10)
        assert store.list_recordings(tmp_path)[0].duration_s == 0.0

    @pytest.mark.parametrize("name", ["", "../r", "r/../r", "r.json", "r x", ".."])
    def test_an_unsafe_name_finds_no_folder(self, tmp_path: Path, name: str) -> None:
        _recorded(tmp_path / "rec", "r")
        assert store.recording_folder(tmp_path / "rec", name) is None
        assert not store.delete_recording(tmp_path / "rec", name)
        assert (tmp_path / "rec" / "r" / store.META_NAME).exists()

    def test_a_folder_that_is_not_a_recording_is_not_found(self, tmp_path: Path) -> None:
        (tmp_path / "other").mkdir()
        assert store.recording_folder(tmp_path, "other") is None
        assert store.recording_folder(tmp_path, "missing") is None
        assert not store.delete_recording(tmp_path, "other")
        assert (tmp_path / "other").is_dir()

    def test_deleting_a_recording_removes_its_folder(self, tmp_path: Path) -> None:
        path = _recorded(tmp_path, "r-1")
        (path / "r-1-01.mkv").write_bytes(b"x")
        keep = _recorded(tmp_path, "r-2")
        assert store.recording_folder(tmp_path, "r-1") == path
        assert store.delete_recording(tmp_path, "r-1")
        assert not path.exists()
        assert keep.exists()


class TestDiagnosticsFile:
    def test_the_bundle_is_written_whole_beside_the_recording(self, tmp_path: Path) -> None:
        store.write_diagnostics(tmp_path, "A1. Station\n")
        assert (tmp_path / store.DIAGNOSTICS_NAME).read_text() == "A1. Station\n"
        assert [p.name for p in tmp_path.iterdir()] == [store.DIAGNOSTICS_NAME]

    def test_a_write_that_fails_leaves_nothing_behind(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(_src: Any, _dst: Any) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(store.os, "replace", refuse)
        with pytest.raises(OSError):
            store.write_diagnostics(tmp_path, "A1. Station\n")
        assert list(tmp_path.iterdir()) == []


class TestRecordingZip:
    def _unzipped(self, data: bytes) -> dict[str, bytes]:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            assert archive.testzip() is None
            return {info.filename: archive.read(info) for info in archive.infolist()}

    def test_the_zip_holds_the_recordings_files_under_its_name(self, tmp_path: Path) -> None:
        path = _recorded(tmp_path, "r")
        (path / "r-01.mkv").write_bytes(os.urandom(5000))
        (path / "r-01.jsonl").write_text('{"t": 0.0}\n')
        (path / "sub").mkdir()
        (path / "sub" / "skipped").write_text("x")
        files = self._unzipped(b"".join(store.iter_zip(path)))
        assert list(files) == ["r/r-01.jsonl", "r/r-01.mkv", f"r/{store.META_NAME}"]
        assert files["r/r-01.mkv"] == (path / "r-01.mkv").read_bytes()

    def test_a_write_cut_short_is_left_out(self, tmp_path: Path) -> None:
        path = _recorded(tmp_path, "r")
        (path / f".{store.DIAGNOSTICS_NAME}.tmp").write_text("half")
        files = self._unzipped(b"".join(store.iter_zip(path)))
        assert list(files) == [f"r/{store.META_NAME}"]

    def test_a_large_file_streams_in_pieces(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(store, "_ZIP_CHUNK", 1000)
        path = tmp_path / "r"
        path.mkdir()
        video = os.urandom(20_000)
        (path / "v.mkv").write_bytes(video)
        pieces = list(store.iter_zip(path))
        assert max(len(p) for p in pieces) < 2000
        assert self._unzipped(b"".join(pieces)) == {"r/v.mkv": video}

    def test_an_empty_folder_is_an_empty_zip(self, tmp_path: Path) -> None:
        assert self._unzipped(b"".join(store.iter_zip(tmp_path))) == {}


class TestStorage:
    def test_free_and_total_of_the_nearest_folder_that_exists(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A fixed reading: the real disk is shared with the other test workers and changes between two reads.
        asked: list[str] = []
        caller = threading.get_ident()

        def statvfs(path: Any) -> SimpleNamespace:
            if threading.get_ident() == caller:
                asked.append(os.fspath(path))
            return SimpleNamespace(f_bavail=7, f_bfree=9, f_blocks=100, f_frsize=4096, f_bsize=512)

        monkeypatch.setattr(store.os, "statvfs", statvfs)
        found = store.storage(tmp_path / "rec" / "not" / "yet")
        assert (found.free_bytes, found.total_bytes) == (7 * 4096, 100 * 4096)
        assert store.free_bytes(tmp_path / "rec") == 7 * 4096
        assert asked == [str(tmp_path), str(tmp_path)]

    def test_the_nvme_recordings_folder_is_on_the_nvme(self) -> None:
        assert store.storage(Path("/mnt/nvme/openfollow/recordings")).kind == store.STORAGE_NVME

    @pytest.mark.parametrize(("major", "kind"), [(179, store.STORAGE_SD_CARD), (259, store.STORAGE_DISK)])
    def test_a_folder_on_an_sd_card(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, major: int, kind: str
    ) -> None:
        devices: list[int] = []

        def major_of(device: int) -> int:
            devices.append(device)
            return major

        monkeypatch.setattr(store.os, "major", major_of)
        monkeypatch.setattr(store, "_SYS_DEV_BLOCK", tmp_path / "no-sysfs")
        assert store.storage(tmp_path / "rec").kind == kind
        assert set(devices) == {tmp_path.stat().st_dev}


class TestFolderBytes:
    def test_only_the_files_directly_in_the_folder(self, tmp_path: Path) -> None:
        (tmp_path / "a.mkv").write_bytes(b"x" * 1000)
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "b").write_bytes(b"x" * 5000)
        assert store.folder_bytes(tmp_path) == 1000

    def test_a_file_gone_while_counting_counts_nothing(self, tmp_path: Path) -> None:
        (tmp_path / "a.mkv").write_bytes(b"x" * 1000)
        # A name listed whose file is gone by the time it is read, as a replaced or removed file is.
        (tmp_path / ".recording.json.tmp").symlink_to(tmp_path / "gone")
        assert store.folder_bytes(tmp_path) == 1000

    @pytest.mark.parametrize("name", ["missing", "a.mkv"])
    def test_no_folder_holds_nothing(self, tmp_path: Path, name: str) -> None:
        (tmp_path / "a.mkv").write_bytes(b"x")
        assert store.folder_bytes(tmp_path / name) == 0

    def test_a_listing_skips_the_named_recording(self, tmp_path: Path) -> None:
        _recorded(tmp_path, "a")
        _recorded(tmp_path, "b")
        assert [e.meta.name for e in store.list_recordings(tmp_path, skip=["a"])] == ["b"]


class TestMmcKind:
    def _card(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, card_type: str | None, *, partition: bool) -> Path:
        folder = tmp_path / "rec"
        folder.mkdir()
        device = folder.stat().st_dev
        disk = tmp_path / "sys" / "devices" / "mmcblk0"
        block = disk / "mmcblk0p2" if partition else disk
        block.mkdir(parents=True)
        if card_type is not None:
            (disk / "device").mkdir()
            (disk / "device" / "type").write_text(card_type + "\n")
        links = tmp_path / "sys" / "dev" / "block"
        links.mkdir(parents=True)
        (links / f"179:{os.minor(device)}").symlink_to(block)
        monkeypatch.setattr(store, "_SYS_DEV_BLOCK", links)
        monkeypatch.setattr(store.os, "major", lambda _device: 179)
        return folder

    @pytest.mark.parametrize("partition", [True, False])
    @pytest.mark.parametrize(
        ("card_type", "kind"),
        [("SD", store.STORAGE_SD_CARD), ("MMC", store.STORAGE_EMMC), (None, store.STORAGE_SD_CARD)],
    )
    def test_an_emmc_is_not_an_sd_card(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, card_type: str | None, kind: str, partition: bool
    ) -> None:
        folder = self._card(tmp_path, monkeypatch, card_type, partition=partition)
        assert store.storage(folder).kind == kind

    def test_a_listing_skips_names_in_any_case(self, tmp_path: Path) -> None:
        _recorded(tmp_path, "Stage-1")
        _recorded(tmp_path, "Stage-2")
        _recorded(tmp_path, "Stage-3")
        listed = store.list_recordings(tmp_path, skip=["stage-1", "STAGE-3", ""])
        assert [e.meta.name for e in listed] == ["Stage-2"]

    def test_a_copy_named_by_hand_is_not_listed(self, tmp_path: Path) -> None:
        _recorded(tmp_path, "Stage-1")
        _recorded(tmp_path, "Stage-1 copy")
        _recorded(tmp_path, 'Stage-"1"')
        assert [e.meta.name for e in store.list_recordings(tmp_path)] == ["Stage-1"]
