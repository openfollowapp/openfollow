# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
"""Recording against real GStreamer pipelines: the file, the live picture beside it, and the session."""

from __future__ import annotations

import io
import json
import os
import threading
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openfollow.recording import branch as branch_module
from openfollow.recording import diagnostics as diagnostics_module
from openfollow.recording import service as service_module
from openfollow.recording import store
from openfollow.recording import sync as sync_module
from openfollow.recording.branch import RecordBranch
from openfollow.recording.service import IDLE, PAUSED, RECORDING, RecordingRefused, RecordingService
from openfollow.recording.track import ControlledMarker, MarkerSnapshot
from openfollow.video.receiver import gst_runtime_available

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not gst_runtime_available(), reason="GStreamer runtime not available"),
    pytest.mark.usefixtures("recordings_end"),
]

if gst_runtime_available():
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import Gst

    Gst.init(None)

_GB = 1024**3
# RTP JPEG wants 4:2:0 and sides in multiples of 8; every element is in plugins-good.
_RTP_JPEG = (
    "videotestsrc is-live=true ! video/x-raw,format=I420,width=320,height=240,framerate=30/1 ! "
    "jpegenc ! rtpjpegpay ! tee name=record_tee record_tee. ! queue ! fakesink name=live sync=true"
)


def _h264_encoder() -> str:
    for name in ("x264enc", "openh264enc"):
        if Gst.ElementFactory.find(name) is not None:
            return name
    pytest.skip("no H.264 encoder on this host")


def _settings(encoder: str) -> str:
    if encoder == "x264enc":
        return "x264enc tune=zerolatency key-int-max=15"
    return "openh264enc gop-size=15"


class _Live:
    """A playing pipeline with a record tee and a live branch whose buffers are counted."""

    def __init__(self, description: str) -> None:
        self.pipeline = Gst.parse_launch(description)
        self.tee = self.pipeline.get_by_name("record_tee")
        self.live_buffers = 0
        # RTP payloaders push buffer lists.
        self.pipeline.get_by_name("live").get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, self._count
        )
        assert self.pipeline.set_state(Gst.State.PLAYING) != Gst.StateChangeReturn.FAILURE
        self.wait_for(lambda: self.live_buffers > 3)

    def _count(self, _pad: Any, _info: Any) -> Any:
        self.live_buffers += 1
        return Gst.PadProbeReturn.OK

    @staticmethod
    def wait_for(condition: Any, timeout_s: float = 5.0) -> None:
        end = time.monotonic() + timeout_s
        while not condition():
            assert time.monotonic() < end, "timed out"
            time.sleep(0.01)

    def errors(self) -> list[Any]:
        bus = self.pipeline.get_bus()
        found = []
        while (message := bus.pop_filtered(Gst.MessageType.ERROR)) is not None:
            found.append(message)
        return found

    def close(self) -> None:
        self.pipeline.set_state(Gst.State.NULL)


def _transport_stream(path: Path, encoder: str, pid: int) -> bytes:
    """Three seconds of H.264 in MPEG-TS, the video on *pid*."""
    pipeline = Gst.parse_launch(
        "videotestsrc num-buffers=90 ! video/x-raw,width=320,height=240,framerate=30/1 ! "
        f"{_settings(encoder)} ! h264parse config-interval=-1 ! mux.sink_{pid} mpegtsmux name=mux ! filesink name=out"
    )
    pipeline.get_by_name("out").set_property("location", str(path))
    pipeline.set_state(Gst.State.PLAYING)
    message = pipeline.get_bus().timed_pop_filtered(20 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipeline.set_state(Gst.State.NULL)
    assert message is not None and message.type == Gst.MessageType.EOS
    return path.read_bytes()


class _SlowDisk:
    """Gst for a branch whose file sink stops taking data once, until ``release``, as a slow disk does."""

    def __init__(self) -> None:
        self.ElementFactory = self
        self._stalled = False
        self._released = threading.Event()

    def __getattr__(self, name: str) -> Any:
        return getattr(Gst, name)

    def stall(self) -> None:
        self._stalled = True

    def release(self) -> None:
        self._released.set()

    def make(self, factory: str, name: str) -> Any:
        element = Gst.ElementFactory.make(factory, name)
        if factory == "filesink":
            element.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._take)
        return element

    def _take(self, _pad: Any, _info: Any) -> Any:
        if self._stalled:
            self._stalled = False
            self._released.wait(35.0)
        return Gst.PadProbeReturn.OK


def _sizes_synced(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, int]]:
    """Each path flushed to the disk, with a file's size as it was flushed (-1 for a folder)."""
    synced: list[tuple[Path, int]] = []
    real = sync_module.sync_path

    def note(path: Path) -> None:
        synced.append((path, path.stat().st_size if path.is_file() else -1))
        real(path)

    monkeypatch.setattr(sync_module, "sync_path", note)
    return synced


def _finished(service: RecordingService, name: str) -> None:
    """Listed once its files are on the disk, however long a loaded host took to finish them."""
    _Live.wait_for(lambda: name in [e.meta.name for e in service.recordings()], timeout_s=35.0)


@pytest.fixture
def live_jpeg() -> Any:
    live = _Live(_RTP_JPEG)
    yield live
    live.close()


def _read_back(path: Path) -> int:
    """Frames a player reads from *path*, start to end."""
    reader = Gst.parse_launch(f'filesrc location="{path}" ! matroskademux ! fakesink name=out')
    frames = [0]

    def count(_pad: Any, _info: Any) -> Any:
        frames[0] += 1
        return Gst.PadProbeReturn.OK

    reader.get_by_name("out").get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, count)
    reader.set_state(Gst.State.PLAYING)
    message = reader.get_bus().timed_pop_filtered(5 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    reader.set_state(Gst.State.NULL)
    assert message is not None and message.type == Gst.MessageType.EOS, "the file does not play to its end"
    return frames[0]


class TestRecordBranch:
    def test_a_branch_writes_a_file_that_plays_while_the_live_picture_runs_on(
        self, live_jpeg: _Live, tmp_path: Path
    ) -> None:
        stamps: list[float] = []
        branch = RecordBranch(Gst, tmp_path / "a.mkv", stamps.append)
        branch.attach(live_jpeg.pipeline, live_jpeg.tee)
        _Live.wait_for(lambda: branch.frames >= 15)

        assert branch.detach(wait_s=5.0) is True
        written = branch.frames
        before = live_jpeg.live_buffers
        _Live.wait_for(lambda: live_jpeg.live_buffers > before + 5)

        assert live_jpeg.pipeline.get_state(0)[1] == Gst.State.PLAYING
        assert not live_jpeg.errors()
        assert _read_back(tmp_path / "a.mkv") == written
        assert len(stamps) == written
        # Times count from the file's first frame, one frame apart at 30 fps.
        assert stamps[0] == 0.0
        assert stamps[1] == pytest.approx(1 / 30, abs=0.005)

    def test_a_branch_that_never_saw_a_frame_leaves_no_file(self, tmp_path: Path) -> None:
        live = _Live(_RTP_JPEG.replace("videotestsrc is-live=true", "videotestsrc is-live=true num-buffers=6"))
        try:
            _Live.wait_for(lambda: live.live_buffers >= 6)
            time.sleep(0.1)
            branch = RecordBranch(Gst, tmp_path / "empty.mkv", lambda _pts: None)
            branch.attach(live.pipeline, live.tee)
            time.sleep(0.2)
            assert branch.detach() is False
            assert branch.frames == 0
            _Live.wait_for(lambda: not branch.closing, timeout_s=35.0)
            assert not (tmp_path / "empty.mkv").exists()
        finally:
            live.close()

    def test_a_file_starts_at_a_keyframe(self, tmp_path: Path) -> None:
        encoder = _h264_encoder()
        live = _Live(
            "videotestsrc is-live=true ! video/x-raw,width=320,height=240,framerate=30/1 ! "
            f"{_settings(encoder)} ! h264parse ! rtph264pay config-interval=-1 ! "
            "tee name=record_tee record_tee. ! queue ! fakesink name=live sync=true"
        )
        try:
            # Attached mid-GOP: the frames before the next keyframe would not decode.
            _Live.wait_for(lambda: live.live_buffers > 20)
            branch = RecordBranch(Gst, tmp_path / "k.mkv", lambda _pts: None)
            branch.attach(live.pipeline, live.tee)
            _Live.wait_for(lambda: branch.frames >= 20)
            assert branch.detach(wait_s=5.0) is True
        finally:
            live.close()
        first = _first_frame_is_key(tmp_path / "k.mkv")
        assert first is True

    @pytest.mark.parametrize("codec", ["h264", "h265"])
    def test_a_byte_stream_is_written(self, codec: str, tmp_path: Path) -> None:
        # Matroska takes neither as a byte stream: the branch must have a parser convert it.
        if codec == "h264":
            encoder = _settings(_h264_encoder())
        elif Gst.ElementFactory.find("x265enc") is None:
            pytest.skip("no H.265 encoder on this host")
        else:
            encoder = "x265enc tune=zerolatency key-int-max=15"
        live = _Live(
            "videotestsrc is-live=true ! video/x-raw,width=320,height=240,framerate=30/1 ! "
            f"{encoder} ! {codec}parse config-interval=-1 ! video/x-{codec},stream-format=byte-stream,alignment=au ! "
            "tee name=record_tee record_tee. ! queue ! fakesink name=live sync=true"
        )
        try:
            branch = RecordBranch(Gst, tmp_path / "bs.mkv", lambda _pts: None)
            branch.attach(live.pipeline, live.tee)
            _Live.wait_for(lambda: branch.frames >= 20)
            assert branch.detach(wait_s=5.0) is True
        finally:
            live.close()
        assert _read_back(tmp_path / "bs.mkv") >= 20

    def test_mpeg_ts_over_srt_or_rtp_is_written_as_its_video(self, tmp_path: Path) -> None:
        encoder = _h264_encoder()
        if Gst.ElementFactory.find("mpegtsmux") is None or Gst.ElementFactory.find("tsdemux") is None:
            pytest.skip("no MPEG-TS elements on this host")
        live = _Live(
            "videotestsrc is-live=true ! video/x-raw,width=320,height=240,framerate=30/1 ! "
            f"{_settings(encoder)} ! h264parse ! mpegtsmux ! "
            "tee name=record_tee record_tee. ! queue ! fakesink name=live sync=true"
        )
        try:
            branch = RecordBranch(Gst, tmp_path / "ts.mkv", lambda _pts: None)
            branch.attach(live.pipeline, live.tee)
            _Live.wait_for(lambda: branch.frames >= 20)
            assert branch.detach(wait_s=5.0) is True
        finally:
            live.close()
        assert _read_back(tmp_path / "ts.mkv") >= 20

    def test_a_stream_that_never_lets_go_does_not_hold_the_station(self, live_jpeg: _Live, tmp_path: Path) -> None:
        branch = RecordBranch(Gst, tmp_path / "held.mkv", lambda _pts: None)
        branch.attach(live_jpeg.pipeline, live_jpeg.tee)
        _Live.wait_for(lambda: branch.frames >= 3)
        # The stream thread stays inside the branch's pad, so the tee never lets go of it.
        held = threading.Event()

        def hold(_pad: Any, _info: Any) -> Any:
            held.set()
            return Gst.PadProbeReturn.OK

        queue_pad = live_jpeg.pipeline.get_by_name("record_queue").get_static_pad("sink")
        queue_pad.add_probe(Gst.PadProbeType.BLOCK | Gst.PadProbeType.BUFFER_LIST | Gst.PadProbeType.BUFFER, hold)
        assert held.wait(2.0)
        started = time.monotonic()
        branch.detach(timeout_s=0.5)
        assert time.monotonic() - started < 1.5
        assert live_jpeg.pipeline.get_by_name("recorder") is None
        _Live.wait_for(lambda: not branch.closing, timeout_s=35.0)
        assert _read_back(tmp_path / "held.mkv") == branch.frames

    def test_a_slow_disk_still_gets_every_frame_and_the_end_of_the_file(self, live_jpeg: _Live, tmp_path: Path) -> None:
        disk = _SlowDisk()
        branch = RecordBranch(disk, tmp_path / "slow.mkv", lambda _pts: None)
        branch.attach(live_jpeg.pipeline, live_jpeg.tee)
        _Live.wait_for(lambda: branch.frames >= 20)
        # Frames pile up behind a disk that stops taking them for longer than the caller waits.
        disk.stall()
        try:
            held = branch.frames
            _Live.wait_for(lambda: branch.frames >= held + 8)
            started = time.monotonic()
            branch.detach(timeout_s=0.5)
            assert time.monotonic() - started < 2.5
            assert branch.closing
        finally:
            disk.release()
        _Live.wait_for(lambda: not branch.closing, timeout_s=35.0)
        assert _read_back(tmp_path / "slow.mkv") == branch.frames

    def test_the_end_a_slow_disk_takes_late_is_synced_with_the_files_folder_entry(
        self, live_jpeg: _Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        synced = _sizes_synced(monkeypatch)
        disk = _SlowDisk()
        branch = RecordBranch(disk, tmp_path / "slow.mkv", lambda _pts: None)
        branch.attach(live_jpeg.pipeline, live_jpeg.tee)
        _Live.wait_for(lambda: branch.frames >= 20)
        disk.stall()
        try:
            held = branch.frames
            _Live.wait_for(lambda: branch.frames >= held + 8)
            branch.detach(timeout_s=0.5)
            assert branch.closing
        finally:
            disk.release()
        _Live.wait_for(lambda: not branch.closing, timeout_s=35.0)
        path = tmp_path / "slow.mkv"
        assert synced == [(path, path.stat().st_size), (tmp_path, -1)]

    def test_a_close_does_not_wait_for_the_disk_to_sync_the_file(
        self, live_jpeg: _Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        disk = threading.Event()
        monkeypatch.setattr(sync_module, "sync_path", lambda _path: disk.wait(10.0))
        branch = RecordBranch(Gst, tmp_path / "a.mkv", lambda _pts: None)
        branch.attach(live_jpeg.pipeline, live_jpeg.tee)
        _Live.wait_for(lambda: branch.frames >= 10)
        try:
            started = time.monotonic()
            assert branch.detach(wait_s=5.0) is True
            # Well short of the sync held below.
            assert time.monotonic() - started < 5.0
            # Held until it is on the disk.
            assert branch.closing
        finally:
            disk.set()
        _Live.wait_for(lambda: not branch.closing)

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    def test_a_close_that_fails_does_not_hold_the_caller(
        self, live_jpeg: _Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        branch = RecordBranch(Gst, tmp_path / "a.mkv", lambda _pts: None)
        branch.attach(live_jpeg.pipeline, live_jpeg.tee)

        def fail(_closed: list[bool]) -> None:
            raise RuntimeError("close failed")

        monkeypatch.setattr(branch, "_close", fail)
        try:
            started = time.monotonic()
            assert branch.detach(wait_s=5.0) is False
            assert time.monotonic() - started < 3.0
            _Live.wait_for(lambda: not branch.closing)
        finally:
            branch._writer.set_state(Gst.State.NULL)

    def test_a_branch_never_taken_off_has_nothing_to_wait_for(self, tmp_path: Path) -> None:
        branch = RecordBranch(Gst, tmp_path / "a.mkv", lambda _pts: None)
        started = time.monotonic()
        branch.wait(5.0)
        assert time.monotonic() - started < 0.5

    def test_a_file_that_cannot_be_opened_is_refused_before_it_touches_the_video(
        self, live_jpeg: _Live, tmp_path: Path
    ) -> None:
        branch = RecordBranch(Gst, tmp_path / "missing" / "a.mkv", lambda _pts: None)
        with pytest.raises(RuntimeError):
            branch.attach(live_jpeg.pipeline, live_jpeg.tee)
        assert live_jpeg.pipeline.get_by_name("recorder") is None
        before = live_jpeg.live_buffers
        _Live.wait_for(lambda: live_jpeg.live_buffers > before + 5)
        assert not live_jpeg.errors()
        assert branch.detach() is False

    def test_a_branch_owns_only_its_own_elements(self, live_jpeg: _Live, tmp_path: Path) -> None:
        branch = RecordBranch(Gst, tmp_path / "a.mkv", lambda _pts: None)
        branch.attach(live_jpeg.pipeline, live_jpeg.tee)
        queue = live_jpeg.pipeline.get_by_name("record_queue")
        assert branch.owns(queue)
        assert not branch.owns(live_jpeg.pipeline.get_by_name("live"))
        assert not branch.owns(None)
        branch.detach()
        # A message the branch posted before it was taken off is still its own.
        assert branch.owns(queue)

    def test_a_disk_that_fails_mid_file_never_reaches_the_video(self, live_jpeg: _Live, tmp_path: Path) -> None:
        with _Fifo(tmp_path / "a.mkv") as fifo:
            branch = RecordBranch(Gst, fifo.path, lambda _pts: None)
            branch.attach(live_jpeg.pipeline, live_jpeg.tee)
            _Live.wait_for(lambda: branch.frames >= 3)
            fifo.close_reader()
            errors: list[str] = []
            _Live.wait_for(lambda: bool(errors.append(branch.writer_error() or "") or any(errors)))
            # The main loop has not taken the branch off yet; the source runs on regardless.
            before = live_jpeg.live_buffers
            _Live.wait_for(lambda: live_jpeg.live_buffers > before + 10)
            assert not live_jpeg.errors()
            branch.detach()

    def test_a_disk_that_hangs_does_not_hold_the_station(self, live_jpeg: _Live, tmp_path: Path) -> None:
        with _Fifo(tmp_path / "a.mkv") as fifo:
            branch = RecordBranch(Gst, fifo.path, lambda _pts: None)
            branch.attach(live_jpeg.pipeline, live_jpeg.tee)
            # The reader never reads: once the pipe is full every write blocks.
            _Live.wait_for(lambda: branch.frames >= 20)
            assert not branch.closing
            started = time.monotonic()
            assert branch.detach(wait_s=0.3) is False
            assert time.monotonic() - started < 1.5
            # The end of the file is still on its way.
            assert branch.closing
            before = live_jpeg.live_buffers
            _Live.wait_for(lambda: live_jpeg.live_buffers > before + 5)
            assert not live_jpeg.errors()
        # Once the disk takes it, it is done.
        _Live.wait_for(lambda: not branch.closing)


class TestWhatTheDiskCannotTake:
    def test_frames_the_disk_cannot_keep_up_with_are_in_neither_file_nor_track(
        self, live_jpeg: _Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(branch_module, "_QUEUE_TIME_NS", 300_000_000)
        stamps: list[float] = []
        with _Fifo(tmp_path / "a.mkv"):
            branch = RecordBranch(Gst, tmp_path / "a.mkv", stamps.append)
            branch.attach(live_jpeg.pipeline, live_jpeg.tee)
            # The reader never reads: the writer falls behind and stays there.
            _Live.wait_for(lambda: branch.dropped >= 10)
            assert len(stamps) == branch.frames
            assert branch.detach(wait_s=0.2) is False

    def test_after_a_gap_the_file_goes_on_at_a_keyframe(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        encoder = _h264_encoder()
        monkeypatch.setattr(branch_module, "_QUEUE_TIME_NS", 300_000_000)
        live = _Live(
            "videotestsrc is-live=true ! video/x-raw,width=320,height=240,framerate=30/1 ! "
            f"{_settings(encoder)} ! h264parse ! rtph264pay config-interval=-1 ! "
            "tee name=record_tee record_tee. ! queue ! fakesink name=live sync=true"
        )
        fifo = _Fifo(tmp_path / "g.mkv")
        try:
            branch = RecordBranch(Gst, fifo.path, lambda _pts: None)
            branch.attach(live.pipeline, live.tee)
            # The disk stalls until frames are dropped, then catches up.
            _Live.wait_for(lambda: branch.dropped >= 10, timeout_s=15)
            fifo.drain()
            resumed = branch.frames
            _Live.wait_for(lambda: branch.frames >= resumed + 30)
            assert branch.detach(wait_s=5.0) is True
        finally:
            live.close()
            fifo.close_reader()
        copy = tmp_path / "copy.mkv"
        copy.write_bytes(bytes(fifo.data))
        frames = _frames_in(copy)
        gaps = [i for i in range(1, len(frames)) if frames[i][0] - frames[i - 1][0] > 0.1]
        assert gaps, "no frames were dropped"
        assert all(frames[i][1] for i in gaps)

    def test_a_format_change_ends_the_file_at_the_frame_before_it(self, tmp_path: Path) -> None:
        live = _Live(
            "videotestsrc is-live=true ! videoscale ! "
            "capsfilter name=size caps=video/x-raw,format=I420,width=320,height=240,framerate=30/1 ! "
            "jpegenc ! rtpjpegpay ! tee name=record_tee record_tee. ! queue ! fakesink name=live sync=true"
        )
        try:
            branch = RecordBranch(Gst, tmp_path / "a.mkv", lambda _pts: None)
            branch.attach(live.pipeline, live.tee)
            _Live.wait_for(lambda: branch.frames >= 5)
            live.pipeline.get_by_name("size").set_property(
                "caps", Gst.Caps.from_string("video/x-raw,format=I420,width=640,height=480,framerate=30/1")
            )
            _Live.wait_for(lambda: branch.caps_changed)
            written = branch.frames
            time.sleep(0.2)
            assert branch.frames == written
            # Back to the first format: the file still takes nothing more.
            live.pipeline.get_by_name("size").set_property(
                "caps", Gst.Caps.from_string("video/x-raw,format=I420,width=320,height=240,framerate=30/1")
            )
            time.sleep(0.3)
            assert branch.frames == written
            assert branch.detach(wait_s=5.0) is True
        finally:
            live.close()
        assert _read_back(tmp_path / "a.mkv") == written


class _Fifo:
    """A named pipe standing in for a disk: its reader reads nothing until told to drain."""

    def __init__(self, path: Path) -> None:
        self.path = path
        os.mkfifo(path)
        self._fd: int | None = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        self.data = bytearray()
        self.draining = threading.Event()
        self._drainer: threading.Thread | None = None

    def drain(self) -> None:
        """From now on read everything the writer sends, as a disk that caught up would."""
        self.draining.set()
        if self._drainer is None:
            self._drainer = threading.Thread(target=self._read, daemon=True)
            self._drainer.start()

    def _read(self) -> None:
        while self._fd is not None:
            try:
                chunk = os.read(self._fd, 65536)
            except BlockingIOError:
                time.sleep(0.005)
                continue
            except OSError:
                return
            if chunk:
                self.data.extend(chunk)
            else:
                time.sleep(0.005)

    def close_reader(self) -> None:
        fd, self._fd = self._fd, None
        if self._drainer is not None:
            self._drainer.join(1.0)
        if fd is not None:
            os.close(fd)

    def __enter__(self) -> _Fifo:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close_reader()


def _first_frame_is_key(path: Path) -> bool:
    reader = Gst.parse_launch(f'filesrc location="{path}" ! matroskademux ! fakesink name=out')
    flags: list[bool] = []

    def first(_pad: Any, info: Any) -> Any:
        if not flags:
            flags.append(not info.get_buffer().has_flags(Gst.BufferFlags.DELTA_UNIT))
        return Gst.PadProbeReturn.OK

    reader.get_by_name("out").get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, first)
    reader.set_state(Gst.State.PLAYING)
    reader.get_bus().timed_pop_filtered(5 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    reader.set_state(Gst.State.NULL)
    return bool(flags and flags[0])


def _frames_in(path: Path) -> list[tuple[float, bool]]:
    """Each frame of *path* as (seconds, keyframe)."""
    reader = Gst.parse_launch(f'filesrc location="{path}" ! matroskademux ! fakesink name=out')
    frames: list[tuple[float, bool]] = []

    def note(_pad: Any, info: Any) -> Any:
        buf = info.get_buffer()
        frames.append((buf.pts / Gst.SECOND, not buf.has_flags(Gst.BufferFlags.DELTA_UNIT)))
        return Gst.PadProbeReturn.OK

    reader.get_by_name("out").get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, note)
    reader.set_state(Gst.State.PLAYING)
    reader.get_bus().timed_pop_filtered(5 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    reader.set_state(Gst.State.NULL)
    return frames


class _Feed:
    """Frames handed to a branch's appsink on the test thread, as the stream's own thread would."""

    _JPEG = "image/jpeg,width=320,height=240,framerate=30/1"

    def __init__(self, pipeline: Any) -> None:
        self.take = pipeline.get_by_name("record_take")
        self.pad = self.take.get_static_pad("sink")
        self.pts = 0

    def start(self, caps: str = _JPEG) -> None:
        self.pad.send_event(Gst.Event.new_stream_start("recording-test"))
        self.caps(caps)
        segment = Gst.Segment()
        segment.init(Gst.Format.TIME)
        self.pad.send_event(Gst.Event.new_segment(segment))

    def caps(self, caps: str) -> None:
        self.pad.send_event(Gst.Event.new_caps(Gst.Caps.from_string(caps)))

    def frame(self, *, key: bool = True, dts: bool = True) -> Any:
        buf = Gst.Buffer.new_wrapped(b"\xff\xd8" + bytes(256) + b"\xff\xd9")
        buf.pts = self.pts
        buf.dts = self.pts if dts else Gst.CLOCK_TIME_NONE
        buf.duration = Gst.SECOND // 30
        if not key:
            buf.set_flags(Gst.BufferFlags.DELTA_UNIT)
        self.pts += buf.duration
        return self.pad.chain(buf)


def _tapped() -> Any:
    """A playing pipeline with a record tee and no source: the test hands the frames in itself."""
    pipeline = Gst.parse_launch("tee name=record_tee ! fakesink name=end async=false")
    assert pipeline.set_state(Gst.State.PLAYING) != Gst.StateChangeReturn.FAILURE
    return pipeline


class _Without:
    """Gst, with some element factories missing or swapped for another."""

    def __init__(self, swap: dict[str, str | None]) -> None:
        self._swap = swap
        outer = self

        class _Factory:
            @staticmethod
            def make(kind: str, name: str) -> Any:
                kind_now = outer._swap.get(kind, kind)
                return None if kind_now is None else Gst.ElementFactory.make(kind_now, name)

        self.ElementFactory = _Factory

    def __getattr__(self, name: str) -> Any:
        return getattr(Gst, name)


class TestFramesAsTheyArrive:
    """The branch's frame path, with each frame handed in by the test."""

    def _branch(self, tmp_path: Path, on_frame: Any = None) -> tuple[RecordBranch, _Feed, Any]:
        pipeline = _tapped()
        branch = RecordBranch(Gst, tmp_path / "f.mkv", on_frame or (lambda _pts: None))
        branch.attach(pipeline, pipeline.get_by_name("record_tee"))
        feed = _Feed(pipeline)
        feed.start()
        return branch, feed, pipeline

    def test_the_file_starts_at_the_first_keyframe_at_time_zero(self, tmp_path: Path) -> None:
        stamps: list[float] = []
        branch, feed, pipeline = self._branch(tmp_path, stamps.append)
        try:
            feed.frame(key=False)
            feed.frame(key=False)
            feed.frame(key=True, dts=False)
            for _ in range(4):
                feed.frame(key=False, dts=False)
            assert branch.detach(wait_s=5.0) is True
        finally:
            pipeline.set_state(Gst.State.NULL)
        frames = _frames_in(tmp_path / "f.mkv")
        assert [key for _t, key in frames] == [True, False, False, False, False]
        assert frames[0][0] == 0.0
        assert stamps == pytest.approx([n / 30 for n in range(5)], abs=1e-6)

    def test_after_the_disk_fell_behind_writing_goes_on_at_a_keyframe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stamps: list[float] = []
        branch, feed, pipeline = self._branch(tmp_path, stamps.append)
        try:
            feed.frame(key=True)
            feed.frame(key=False)
            monkeypatch.setattr(branch_module, "_QUEUE_TIME_NS", 0)
            feed.frame(key=False)
            monkeypatch.undo()
            feed.frame(key=False)
            feed.frame(key=True)
            feed.frame(key=False)
            assert (branch.frames, branch.dropped) == (4, 2)
            assert branch.detach(wait_s=5.0) is True
        finally:
            pipeline.set_state(Gst.State.NULL)
        assert [key for _t, key in _frames_in(tmp_path / "f.mkv")] == [True, False, True, False]
        assert len(stamps) == 4

    def test_a_new_format_ends_what_the_file_takes(self, tmp_path: Path) -> None:
        branch, feed, pipeline = self._branch(tmp_path)
        try:
            feed.frame()
            feed.frame()
            feed.caps("image/jpeg,width=640,height=480,framerate=30/1")
            feed.frame()
            assert branch.caps_changed
            feed.caps(_Feed._JPEG)
            feed.frame()
            assert branch.frames == 2
            assert branch.detach(wait_s=5.0) is True
        finally:
            pipeline.set_state(Gst.State.NULL)
        assert _read_back(tmp_path / "f.mkv") == 2

    def test_whatever_the_recording_does_the_stream_goes_on(self, tmp_path: Path) -> None:
        def broken(_pts: float) -> None:
            raise RuntimeError("track broke")

        branch, feed, pipeline = self._branch(tmp_path, broken)
        try:
            assert feed.frame() == Gst.FlowReturn.OK
            # A sample asked for once the stream has ended is not there.
            feed.pad.send_event(Gst.Event.new_eos())
            assert feed.take.emit("new-sample") == Gst.FlowReturn.OK
            branch.detach()
        finally:
            pipeline.set_state(Gst.State.NULL)

    def test_only_one_video_stream_is_taken(self, tmp_path: Path) -> None:
        branch, _feed, pipeline = self._branch(tmp_path)
        parse = pipeline.get_by_name("record_parse")

        def pad(caps: str, name: str) -> Any:
            template = Gst.PadTemplate.new(
                name, Gst.PadDirection.SRC, Gst.PadPresence.SOMETIMES, Gst.Caps.from_string(caps)
            )
            return Gst.Pad.new_from_template(template, name)

        try:
            audio = pad("audio/x-raw", "audio")
            parse.emit("pad-added", audio)
            assert not audio.is_linked()
            video = pad("video/x-h264", "video")
            parse.emit("pad-added", video)
            assert video.is_linked() and branch.link_error == ""
            second = pad("video/x-h265", "second")
            parse.emit("pad-added", second)
            assert not second.is_linked() and branch.link_error == ""
            branch.detach()
        finally:
            pipeline.set_state(Gst.State.NULL)

    def test_a_file_is_complete_once_the_stream_takes_its_video_away(self, tmp_path: Path) -> None:
        branch, _feed, pipeline = self._branch(tmp_path)
        parse = pipeline.get_by_name("record_parse")

        def pad(name: str) -> Any:
            template = Gst.PadTemplate.new(
                name, Gst.PadDirection.SRC, Gst.PadPresence.SOMETIMES, Gst.Caps.from_string("video/x-h264")
            )
            return Gst.Pad.new_from_template(template, name)

        try:
            first, second = pad("first"), pad("second")
            parse.emit("pad-added", first)
            parse.emit("pad-added", second)
            parse.emit("pad-removed", second)
            assert not branch.caps_changed
            parse.emit("pad-removed", first)
            assert branch.caps_changed
            branch.detach()
        finally:
            pipeline.set_state(Gst.State.NULL)

    @pytest.mark.parametrize(("caps", "taken"), [("image/jpeg", True), ("video/x-unknown", False)])
    def test_a_stream_matroska_takes_as_it_is_goes_straight_in(self, caps: str, taken: bool, tmp_path: Path) -> None:
        branch, _feed, pipeline = self._branch(tmp_path)
        parse = pipeline.get_by_name("record_parse")
        template = Gst.PadTemplate.new("v", Gst.PadDirection.SRC, Gst.PadPresence.SOMETIMES, Gst.Caps.from_string(caps))
        video = Gst.Pad.new_from_template(template, "v")
        try:
            parse.emit("pad-added", video)
            peer = video.get_peer()
            assert (peer is not None and peer.get_parent_element().get_name() == "record_take") is taken
            assert branch.link_error == ("" if taken else f"{caps} cannot be recorded")
            branch.detach()
        finally:
            pipeline.set_state(Gst.State.NULL)

    def test_a_branch_owns_no_message_without_a_source(self, tmp_path: Path) -> None:
        assert not RecordBranch(Gst, tmp_path / "f.mkv", lambda _pts: None).owns(None)

    @pytest.mark.parametrize(
        ("swap", "error"),
        [
            ({"matroskamux": None}, "recording needs appsrc, matroskamux and filesink"),
            ({"parsebin": None}, "recording needs queue, parsebin and appsink"),
            ({"matroskamux": "fakesrc"}, "could not link the recording writer"),
        ],
    )
    def test_a_host_that_lacks_an_element_cannot_record(
        self, tmp_path: Path, swap: dict[str, str | None], error: str
    ) -> None:
        with pytest.raises(RuntimeError, match=error):
            RecordBranch(_Without(swap), tmp_path / "f.mkv", lambda _pts: None)

    def test_a_tee_of_another_pipeline_is_refused_and_leaves_no_file(self, tmp_path: Path) -> None:
        pipeline, other = _tapped(), _tapped()
        try:
            branch = RecordBranch(Gst, tmp_path / "f.mkv", lambda _pts: None)
            with pytest.raises(RuntimeError, match="could not link the recording branch"):
                branch.attach(pipeline, other.get_by_name("record_tee"))
            assert pipeline.get_by_name("recorder") is None
            assert other.get_by_name("record_tee").get_property("num-src-pads") == 1
        finally:
            pipeline.set_state(Gst.State.NULL)
            other.set_state(Gst.State.NULL)
        assert not (tmp_path / "f.mkv").exists()

    def test_a_tap_that_gives_no_branch_a_pad_leaves_no_file(self, tmp_path: Path) -> None:
        pipeline = _tapped()
        try:
            not_a_tee = pipeline.get_by_name("end")
            branch = RecordBranch(Gst, tmp_path / "f.mkv", lambda _pts: None)
            with pytest.raises(RuntimeError, match="could not link the recording branch"):
                branch.attach(pipeline, not_a_tee)
            assert pipeline.get_by_name("recorder") is None
        finally:
            pipeline.set_state(Gst.State.NULL)
        assert not (tmp_path / "f.mkv").exists()


class _Disk:
    def __init__(self, free: int = 100 * _GB) -> None:
        self.free = free
        self.error: OSError | None = None

    def __call__(self, _path: Path) -> int:
        if self.error is not None:
            raise self.error
        return self.free


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


_STARTED_AT = "2026-12-17T19:30:05.250+01:00"
_CONFIG = {"rtsp_password": "secret", "rtsp_url": "rtsp://user:pw@198.51.100.7/stream", "camera": {"fov": 60.0}}


def _service(tmp_path: Path, disk: _Disk | None = None, clock: _Clock | None = None) -> RecordingService:
    return RecordingService(Gst, root=tmp_path / "rec", free_bytes=disk or _Disk(), clock=clock or _Clock())


def _start(service: RecordingService, tap: Any = None, *, recordable: bool = True, diagnostics: Any = None) -> str:
    return service.start(
        _STARTED_AT,
        station="Stage Left",
        source_type="rtsp",
        source="rtsp://198.51.100.7/stream",
        config=_CONFIG,
        tap=tap,
        recordable=recordable,
        diagnostics=diagnostics,
    )


def _written(service: RecordingService) -> None:
    """Wait for the metadata a thread of its own writes."""
    syncers = [s for s in (service._syncer, *service._ending) if s is not None]
    _Live.wait_for(lambda: not any(s.closing for s in syncers))


def _stop(service: RecordingService) -> None:
    service.stop()
    _written(service)


def _meta(service: RecordingService, name: str) -> store.RecordingMeta:
    _written(service)
    meta = store.read_meta(service.root / name)
    assert meta is not None
    return meta


class TestRecordingService:
    def test_a_recording_writes_its_video_track_settings_and_end(self, live_jpeg: _Live, tmp_path: Path) -> None:
        service = _service(tmp_path)
        name = _start(service, (live_jpeg.pipeline, live_jpeg.tee))
        assert name == "Stage-Left-20261217-193005"
        _Live.wait_for(lambda: (service.poll(), service.status().state)[1] == RECORDING)
        marker = ControlledMarker(3, (1.23456, 2.0, 0.0), (1.2, 2.0, 0.0), (0.5, 0.0, 0.0), 1.0)
        service.note_markers(MarkerSnapshot(controlled=(marker,)))
        # Frames written after the markers were noted, however many came before.
        noted = (service.poll(), service.status().frames)[1]
        _Live.wait_for(lambda: (service.poll(), service.status().frames)[1] >= max(10, noted + 3))

        service.stop()
        _finished(service, name)

        folder = service.root / name
        meta = _meta(service, name)
        assert (meta.state, meta.end_reason) == (store.STATE_STOPPED, store.END_OPERATOR)
        assert [f.video for f in meta.files] == [f"{name}-01.mkv"]
        frames = _read_back(folder / f"{name}-01.mkv")
        rows = [json.loads(line) for line in (folder / f"{name}-01.jsonl").read_text().splitlines()]
        assert len(rows) == frames
        assert rows[-1]["controlled"] == [
            {
                "id": 3,
                "pos": [1.2346, 2.0, 0.0],
                "sent": [1.2, 2.0, 0.0],
                "speed": [0.5, 0.0, 0.0],
                "status": 1.0,
                "profile": "off",
            }
        ]
        assert rows[0]["time"].startswith("2026-12-17T19:30:05.250")
        settings = json.loads((folder / store.CONFIG_NAME).read_text())
        assert settings["rtsp_password"] == "***"
        assert "pw@" not in settings["rtsp_url"]
        assert settings["camera"] == {"fov": 60.0}
        status = service.status()
        assert (status.state, status.last_name, status.last_end_reason) == (IDLE, name, store.END_OPERATOR)
        assert live_jpeg.pipeline.get_state(0)[1] == Gst.State.PLAYING

    def test_a_video_outage_pauses_the_recording_and_the_next_feed_opens_a_new_file(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        first = _Live(_RTP_JPEG)
        try:
            name = _start(service, (first.pipeline, first.tee))
            _Live.wait_for(lambda: (service.poll(), service.status().frames)[1] >= 5)
            service.pipeline_closing()
        finally:
            first.close()
        assert service.status().state == PAUSED
        # A pipeline for a source that cannot be recorded leaves it paused.
        service.pipeline_built(object(), None)
        assert service.status().state == PAUSED

        second = _Live(_RTP_JPEG)
        try:
            service.pipeline_built(second.pipeline, second.tee)
            _Live.wait_for(lambda: (service.poll(), service.status().state)[1] == RECORDING)
            _Live.wait_for(lambda: (service.poll(), service.status().frames)[1] >= 5)
            service.stop()
        finally:
            second.close()
        _finished(service, name)
        meta = _meta(service, name)
        assert [f.video for f in meta.files] == [f"{name}-01.mkv", f"{name}-02.mkv"]
        assert all(_read_back(service.root / name / f.video) >= 5 for f in meta.files)

    def test_a_write_error_stops_the_recording_and_not_the_video(self, live_jpeg: _Live, tmp_path: Path) -> None:
        service = _service(tmp_path)
        name = _start(service)
        with _Fifo(service.root / name / f"{name}-01.mkv") as fifo:
            service.pipeline_built(live_jpeg.pipeline, live_jpeg.tee)
            _Live.wait_for(lambda: (service.poll(), service.status().frames)[1] >= 3)
            fifo.close_reader()
            _Live.wait_for(lambda: (service.poll(), not service.active)[1])

        meta = _meta(service, name)
        assert meta.end_reason == store.END_WRITE_ERROR
        assert meta.end_detail
        assert live_jpeg.pipeline.get_by_name("recorder") is None
        before = live_jpeg.live_buffers
        _Live.wait_for(lambda: live_jpeg.live_buffers > before + 5)
        assert not live_jpeg.errors()

    def test_a_late_message_from_a_closed_branch_is_still_the_recordings(
        self, live_jpeg: _Live, tmp_path: Path
    ) -> None:
        service = _service(tmp_path)
        _start(service, (live_jpeg.pipeline, live_jpeg.tee))
        queue = live_jpeg.pipeline.get_by_name("record_queue")
        assert service.owns(queue)
        service.stop()
        assert service.owns(queue)
        assert not service.owns(live_jpeg.pipeline.get_by_name("live"))

    def test_a_file_is_placed_on_the_recording_at_its_first_frame(self, tmp_path: Path) -> None:
        clock = _Clock()
        service = _service(tmp_path, clock=clock)
        pipeline = Gst.parse_launch(_RTP_JPEG)
        try:
            # Handed over as built, before it plays: connecting takes its time.
            name = _start(service, (pipeline, pipeline.get_by_name("record_tee")))
            assert _meta(service, name).files[0].started_s is None
            clock.now += 4.5
            pipeline.set_state(Gst.State.PLAYING)
            _Live.wait_for(lambda: (service.poll(), service.status().frames)[1] >= 3)
            assert _meta(service, name).files[0].started_s == 4.5
            assert service.status().current_file == f"{name}-01.mkv"
            service.pipeline_closing()
            assert service.status().current_file == ""
            service.stop()
        finally:
            pipeline.set_state(Gst.State.NULL)
        assert _meta(service, name).files[0].started_s == 4.5

    def test_a_file_stopped_before_housekeeping_saw_its_first_frame_is_still_placed(
        self, live_jpeg: _Live, tmp_path: Path
    ) -> None:
        clock = _Clock()
        service = _service(tmp_path, clock=clock)
        name = _start(service, (live_jpeg.pipeline, live_jpeg.tee))
        before = live_jpeg.live_buffers
        _Live.wait_for(lambda: live_jpeg.live_buffers > before + 10)
        # Later frames do not move the file's start.
        clock.now += 7.0
        _Live.wait_for(lambda: live_jpeg.live_buffers > before + 20)
        service.stop()
        assert _meta(service, name).files[0].started_s == 0.0

    def test_each_frame_written_is_on_the_track_and_places_its_file(self, tmp_path: Path) -> None:
        clock = _Clock()
        service = _service(tmp_path, clock=clock)
        pipeline = _tapped()
        try:
            name = _start(service, (pipeline, pipeline.get_by_name("record_tee")))
            assert service.writing
            feed = _Feed(pipeline)
            feed.start()
            clock.now += 2.0
            for _ in range(3):
                feed.frame()
            service.poll()
            assert service.status().frames == 3
            service.pipeline_closing()
            assert not service.writing
            service.stop()
        finally:
            pipeline.set_state(Gst.State.NULL)
        _finished(service, name)
        meta = _meta(service, name)
        assert meta.files[0].started_s == 2.0
        rows = (service.root / name / meta.files[0].track).read_text().splitlines()
        assert len(rows) == 3

    def test_a_new_file_that_cannot_be_opened_ends_the_recording(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = _service(tmp_path)
        pipeline = _tapped()
        try:
            name = _start(service, (pipeline, pipeline.get_by_name("record_tee")))
            feed = _Feed(pipeline)
            feed.start()
            feed.frame()
            feed.caps("image/jpeg,width=640,height=480,framerate=30/1")
            feed.frame()

            def refuse(*_args: object) -> None:
                raise RuntimeError("the disk said no")

            monkeypatch.setattr(service_module, "RecordBranch", refuse)
            service.poll()
        finally:
            pipeline.set_state(Gst.State.NULL)
        assert service.status().state == IDLE
        assert service.status().last_end_reason == store.END_WRITE_ERROR
        meta = _meta(service, name)
        assert meta.end_reason == store.END_WRITE_ERROR
        assert [f.video for f in meta.files] == [f"{name}-01.mkv"]
        assert service.wait_finished()
        assert not (service.root / name / f"{name}-02.jsonl").exists()

    def test_a_recording_keeps_its_files_on_the_disk_and_lets_go_when_it_ends(
        self, live_jpeg: _Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sync_module, "SYNC_S", 0.01)
        synced: list[Path] = []
        monkeypatch.setattr(sync_module, "sync_path", synced.append)
        service = _service(tmp_path)
        name = _start(service)
        folder = service.root / name
        # Paused, there is no file yet: the metadata and the folder are kept.
        _Live.wait_for(lambda: {folder, folder / store.META_NAME} <= set(synced))
        assert not any(p.suffix in (".mkv", ".jsonl") for p in synced)
        service.pipeline_built(live_jpeg.pipeline, live_jpeg.tee)
        files = {folder / f"{name}-01.mkv", folder / f"{name}-01.jsonl"}
        _Live.wait_for(lambda: files <= set(synced))
        service.stop()
        _Live.wait_for(lambda: not any(t.name == "RecordingSync" for t in threading.enumerate()))

    def test_an_app_stop_waits_a_bounded_time_for_a_file_a_slow_disk_is_finishing(
        self, live_jpeg: _Live, tmp_path: Path
    ) -> None:
        disk = _SlowDisk()
        service = RecordingService(disk, root=tmp_path / "rec", free_bytes=_Disk(), clock=_Clock())
        name = _start(service, (live_jpeg.pipeline, live_jpeg.tee))
        branch = service._branch
        assert branch is not None
        _Live.wait_for(lambda: branch.frames >= 20)
        disk.stall()
        try:
            held = branch.frames
            _Live.wait_for(lambda: branch.frames >= held + 8)
            started = time.monotonic()
            service.stop(store.END_APP_STOP)
            # The markers and the picture wait for no disk.
            assert time.monotonic() - started < 1.0
            started = time.monotonic()
            assert service.wait_finished(0.3) is False
            assert time.monotonic() - started < 1.0
            threading.Timer(0.3, disk.release).start()
            assert service.wait_finished(30.0) is True
        finally:
            disk.release()
        # Done when the wait returns, not some time after it.
        assert not branch.closing
        assert _read_back(service.root / name / f"{name}-01.mkv") == branch.frames

    def test_an_app_stop_waits_for_the_recordings_end_to_reach_the_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        synced: list[Path] = []
        slow, disk = threading.Event(), threading.Event()

        def sync(path: Path) -> None:
            if slow.is_set():
                disk.wait(5.0)
            synced.append(path)

        monkeypatch.setattr(sync_module, "sync_path", sync)
        service = _service(tmp_path)
        name = _start(service)
        slow.set()
        service.stop(store.END_APP_STOP)
        with caplog.at_level("WARNING", logger="openfollow.recording.service"):
            assert service.wait_finished(0.2) is False
        assert store.META_NAME in caplog.text
        threading.Timer(0.2, disk.set).start()
        assert service.wait_finished(5.0) is True
        assert synced[-2:] == [service.root / name / store.META_NAME, service.root / name]

    def test_an_app_stop_waits_for_the_end_of_every_recording_still_reaching_the_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        held: list[str] = []
        disk = threading.Event()

        def sync(path: Path) -> None:
            if any(name in path.parts for name in held):
                disk.wait(5.0)

        monkeypatch.setattr(sync_module, "sync_path", sync)
        service = _service(tmp_path)
        held.append(_start(service))
        service.stop()
        # A second recording starts and ends while the first one's end is still on its way.
        service.start(
            "2026-12-17T19:31:05.250+01:00",
            station="Stage Left",
            source_type="rtsp",
            source="rtsp://198.51.100.7/stream",
            config=_CONFIG,
            tap=None,
            recordable=True,
        )
        service.stop()
        assert service.wait_finished(0.2) is False
        disk.set()
        assert service.wait_finished(5.0) is True

    def test_a_sync_pass_that_lands_after_the_recording_ended_names_nothing(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        _start(service)
        service.stop()
        assert service._sync_paths() == ()

    def test_an_app_stop_with_nothing_to_finish_does_not_wait(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        started = time.monotonic()
        assert service.wait_finished(5.0) is True
        assert time.monotonic() - started < 0.5

    def test_a_pipeline_that_delivers_no_frame_leaves_it_paused(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        name = _start(service)
        # A live source does not run while paused: the reconnect that reaches nothing.
        failed = Gst.parse_launch(_RTP_JPEG)
        try:
            failed.set_state(Gst.State.PAUSED)
            service.pipeline_built(failed, failed.get_by_name("record_tee"))
            service.pipeline_closing()
        finally:
            failed.set_state(Gst.State.NULL)
        # Its number is taken again once nothing of the empty file is still closing.
        _Live.wait_for(lambda: not any(f.closing for f in service._finishing), timeout_s=35.0)
        silent = Gst.parse_launch(_RTP_JPEG)
        try:
            silent.set_state(Gst.State.PAUSED)
            service.pipeline_built(silent, silent.get_by_name("record_tee"))
            for _ in range(3):
                service.poll()
                assert service.status().state == PAUSED
                time.sleep(0.05)
            silent.set_state(Gst.State.PLAYING)
            _Live.wait_for(lambda: (service.poll(), service.status().state)[1] == RECORDING)
            service.stop()
        finally:
            silent.set_state(Gst.State.NULL)
        # The failed attempt's number is taken again: no gap in the file names.
        assert [f.video for f in _meta(service, name).files] == [f"{name}-01.mkv"]

    @pytest.mark.parametrize("suffix", [".mkv", ".jsonl"])
    def test_a_number_still_being_closed_is_not_taken_again(
        self, live_jpeg: _Live, tmp_path: Path, suffix: str
    ) -> None:
        service = _service(tmp_path)
        name = _start(service)
        held = SimpleNamespace(closing=True, path=service.root / name / f"{name}-01{suffix}")
        service._finishing = (held,)  # type: ignore[assignment]
        service.pipeline_built(live_jpeg.pipeline, live_jpeg.tee)
        _Live.wait_for(lambda: (service.poll(), service.status().frames)[1] >= 5)
        service.stop()
        assert [f.video for f in _meta(service, name).files] == [f"{name}-02.mkv"]

    def test_a_paused_recording_waits_for_a_source(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        _start(service)
        service.poll()
        assert service.status().state == PAUSED
        assert not service.writing

    def test_a_recording_whose_folder_cannot_be_written_still_ends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = _service(tmp_path)
        pipeline = Gst.parse_launch(_RTP_JPEG)
        try:
            _start(service, (pipeline, pipeline.get_by_name("record_tee")))

            def refuse(*_args: object, **_kwargs: object) -> None:
                raise OSError("read-only file system")

            monkeypatch.setattr(store, "write_meta", refuse)
            service.stop()
        finally:
            pipeline.set_state(Gst.State.NULL)
        assert service.status().state == IDLE
        assert service.status().last_end_reason == store.END_OPERATOR

    def test_the_main_loop_never_waits_for_the_metadata(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A busy disk holds even a rename: the markers would stand still for seconds."""
        service = _service(tmp_path)
        name = _start(service)
        free, held = threading.Event(), threading.Event()
        real = store.write_meta

        def slow(*args: Any, **options: Any) -> None:
            held.set()
            assert free.wait(5.0)
            real(*args, **options)

        monkeypatch.setattr(store, "write_meta", slow)
        service.stop()
        assert held.wait(5.0)
        assert service.status().state == IDLE
        assert service.recordings() == []
        with pytest.raises(RecordingRefused, match="still being written"):
            service.delete(name)
        service.wait_closed(0.02)
        assert service.recordings() == []
        free.set()
        service.wait_closed(5.0)
        assert [(e.meta.name, e.meta.state) for e in service.recordings()] == [(name, store.STATE_STOPPED)]

    def test_the_main_loop_never_waits_for_the_disk(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A flush there would hold the picture and every marker for as long as the card takes."""
        flushed: list[str] = []
        real = os.fsync
        monkeypatch.setattr(os, "fsync", lambda fd: (flushed.append(threading.current_thread().name), real(fd))[1])
        service = _service(tmp_path)
        pipeline = Gst.parse_launch(_RTP_JPEG)
        try:
            tap = (pipeline, pipeline.get_by_name("record_tee"))
            name = _start(service, tap)
            pipeline.set_state(Gst.State.PLAYING)
            _Live.wait_for(lambda: (service.poll(), service.status().frames)[1] > 3)
            service.pipeline_closing()
            service.pipeline_built(*tap)
            service.stop()
            assert service.wait_finished()
        finally:
            pipeline.set_state(Gst.State.NULL)
        assert "RecordingSync" in flushed
        assert threading.main_thread().name not in flushed
        assert _meta(service, name).state == store.STATE_STOPPED

    @pytest.mark.parametrize("at", ["open", "close"])
    def test_a_disk_gone_read_only_never_keeps_a_recording_going(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str
    ) -> None:
        service = _service(tmp_path)
        pipeline = Gst.parse_launch(_RTP_JPEG)
        tap = (pipeline, pipeline.get_by_name("record_tee"))

        def refuse(*_args: object, **_kwargs: object) -> None:
            raise OSError(30, "Read-only file system")

        _start(service, tap if at == "close" else None)
        monkeypatch.setattr(Path, "unlink", refuse)
        if at == "close":
            service.pipeline_closing()
            assert service.status().state == PAUSED
            service.stop()
            assert service.status().last_end_reason == store.END_OPERATOR
        else:
            monkeypatch.setattr(RecordBranch, "attach", refuse)
            service.pipeline_built(*tap)
            assert service.status().last_end_reason == store.END_WRITE_ERROR
        assert not service.active
        pipeline.set_state(Gst.State.NULL)

    def test_a_root_that_is_no_folder_holds_nothing_interrupted(self, tmp_path: Path) -> None:
        (tmp_path / "rec").write_text("not a folder")
        assert _service(tmp_path).mark_interrupted() == []

    def test_a_root_that_cannot_be_read_reports_nothing_interrupted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(_root: Path) -> list[str]:
            raise PermissionError("no access")

        monkeypatch.setattr(store, "mark_interrupted", refuse)
        assert _service(tmp_path).mark_interrupted() == []

    def test_a_format_change_continues_the_recording_in_a_new_file(self, tmp_path: Path) -> None:
        live = _Live(
            "videotestsrc is-live=true ! videoscale ! "
            "capsfilter name=size caps=video/x-raw,format=I420,width=320,height=240,framerate=30/1 ! "
            "jpegenc ! rtpjpegpay ! tee name=record_tee record_tee. ! queue ! fakesink name=live sync=true"
        )
        try:
            service = RecordingService(Gst, root=tmp_path / "rec", free_bytes=_Disk())
            name = _start(service, (live.pipeline, live.tee))
            _Live.wait_for(lambda: (service.poll(), service.status().frames)[1] >= 5)
            live.pipeline.get_by_name("size").set_property(
                "caps", Gst.Caps.from_string("video/x-raw,format=I420,width=640,height=480,framerate=30/1")
            )
            _Live.wait_for(lambda: (service.poll(), service.status().files)[1] == 2)
            _Live.wait_for(lambda: (service.poll(), service.status().frames)[1] >= 5)
            service.stop()
        finally:
            live.close()
        _finished(service, name)
        files = _meta(service, name).files
        assert [f.video for f in files] == [f"{name}-01.mkv", f"{name}-02.mkv"]
        assert all(_read_back(service.root / name / f.video) >= 5 for f in files)
        assert files[0].started_s is not None and files[1].started_s is not None
        assert files[1].started_s > files[0].started_s

    def test_a_sender_that_changes_its_program_continues_the_recording_in_a_new_file(self, tmp_path: Path) -> None:
        """The video moves to another PID, as after an encoder's audio or codec change; the connection stays up."""
        encoder = _h264_encoder()
        if Gst.ElementFactory.find("mpegtsmux") is None or Gst.ElementFactory.find("tsdemux") is None:
            pytest.skip("no MPEG-TS elements on this host")
        chunks = [_transport_stream(tmp_path / f"{pid}.ts", encoder, pid) for pid in (65, 70)]
        live = Gst.parse_launch(
            "appsrc name=in is-live=true do-timestamp=true format=time "
            "caps=video/mpegts,systemstream=true,packetsize=188 ! tee name=record_tee ! queue ! fakesink sync=false"
        )
        source = live.get_by_name("in")
        assert live.set_state(Gst.State.PLAYING) != Gst.StateChangeReturn.FAILURE
        service = RecordingService(Gst, root=tmp_path / "rec", free_bytes=_Disk())
        try:
            name = _start(service, (live, live.get_by_name("record_tee")))
            for data in chunks:
                for start in range(0, len(data), 1316):
                    source.emit("push-buffer", Gst.Buffer.new_wrapped(data[start : start + 1316]))
                    service.poll()
                    time.sleep(0.002)
            _Live.wait_for(lambda: (service.poll(), service.status().files)[1] == 2 and service.status().frames > 0)
            service.stop()
        finally:
            live.set_state(Gst.State.NULL)
        _finished(service, name)
        files = _meta(service, name).files
        assert [f.video for f in files] == [f"{name}-01.mkv", f"{name}-02.mkv"]
        assert all(_read_back(service.root / name / f.video) > 0 for f in files)

    def test_the_recording_stops_before_the_disk_runs_out(self, live_jpeg: _Live, tmp_path: Path) -> None:
        disk, clock = _Disk(), _Clock()
        service = _service(tmp_path, disk, clock)
        name = _start(service, (live_jpeg.pipeline, live_jpeg.tee))
        disk.free = store.RESERVE_BYTES - 1
        service.poll()
        assert service.active, "free space is read once a second, not every pass"
        clock.now += 1.0
        service.poll()
        assert not service.active
        assert _meta(service, name).end_reason == store.END_DISK_FULL
        assert service.status().last_end_reason == store.END_DISK_FULL

    def test_a_disk_that_cannot_be_read_stops_the_recording(self, live_jpeg: _Live, tmp_path: Path) -> None:
        disk, clock = _Disk(), _Clock()
        service = _service(tmp_path, disk, clock)
        name = _start(service, (live_jpeg.pipeline, live_jpeg.tee))
        disk.error = OSError(5, "Input/output error")
        clock.now += 1.0
        service.poll()
        assert _meta(service, name).end_reason == store.END_WRITE_ERROR

    @pytest.mark.parametrize(
        ("kwargs", "free", "message"),
        [
            ({"recordable": False}, 100 * _GB, "Only RTSP, RTP and SRT"),
            ({"started_at": "yesterday"}, 100 * _GB, "start time"),
            ({}, store.RESERVE_BYTES - 1, "GB free"),
        ],
    )
    def test_a_start_that_cannot_go_ahead_creates_nothing(
        self, tmp_path: Path, kwargs: dict[str, Any], free: int, message: str
    ) -> None:
        service = _service(tmp_path, _Disk(free))
        args: dict[str, Any] = {
            "station": "s",
            "source_type": "rtsp",
            "source": "x",
            "config": {},
            "tap": None,
            "recordable": True,
        }
        started_at = kwargs.pop("started_at", _STARTED_AT)
        args.update(kwargs)
        with pytest.raises(RecordingRefused, match=message):
            service.start(started_at, **args)
        assert not service.active
        assert not service.root.exists() or not any(service.root.iterdir())

    def test_only_one_recording_runs_at_a_time(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        _start(service)
        assert service.status().state == PAUSED
        with pytest.raises(RecordingRefused, match="already running"):
            _start(service)

    def test_a_file_that_never_got_a_frame_is_dropped_from_the_recording(self, tmp_path: Path) -> None:
        live = _Live(_RTP_JPEG.replace("videotestsrc is-live=true", "videotestsrc is-live=true num-buffers=6"))
        try:
            _Live.wait_for(lambda: live.live_buffers >= 6)
            time.sleep(0.1)
            service = _service(tmp_path)
            name = _start(service, (live.pipeline, live.tee))
            service.pipeline_closing()
        finally:
            live.close()
        _Live.wait_for(lambda: not any(f.closing for f in service._finishing), timeout_s=35.0)
        assert _meta(service, name).files == ()
        assert sorted(p.name for p in (service.root / name).iterdir()) == [store.CONFIG_NAME, store.META_NAME]

    def test_a_recording_a_previous_run_never_ended_reads_as_interrupted(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        name = _start(service)
        # The process ends without stopping it: a crash or a power loss.
        assert service.mark_interrupted() == []
        again = _service(tmp_path)
        assert again.mark_interrupted() == [name]
        assert _meta(again, name).state == store.STATE_INTERRUPTED
        assert again.mark_interrupted() == []

    def test_stopping_with_nothing_running_does_nothing(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        service.stop()
        service.poll()
        service.pipeline_closing()
        assert service.status() == service.status().__class__()


class TestFinishedRecordings:
    def test_the_running_recording_is_neither_listed_downloaded_nor_deleted(self, tmp_path: Path) -> None:
        clock = _Clock()
        service = _service(tmp_path, clock=clock)
        first = _start(service)
        _stop(service)
        clock.now += 60
        running = service.start(
            "2026-12-17T20:30:05+01:00",
            station="Stage Left",
            source_type="rtsp",
            source="",
            config={},
            tap=None,
            recordable=True,
        )
        assert [e.meta.name for e in service.recordings()] == [first]
        with pytest.raises(RecordingRefused, match="running cannot be downloaded"):
            service.download(running)
        with pytest.raises(RecordingRefused, match="running cannot be deleted"):
            service.delete(running)
        assert (service.root / running).is_dir()
        assert _zipped(service, first)

        _stop(service)
        assert [e.meta.name for e in service.recordings()] == [running, first]
        assert service.delete(first)
        assert service.download(first) is None
        assert not service.delete(first)

    def test_no_name_is_no_recording(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        assert service.recordings() == []
        assert service.download("") is None
        assert not service.delete("")


def test_a_recording_being_started_is_never_listed_or_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path)
    seen: list[Any] = []
    written = store.write_meta

    def write_meta(folder: Path, meta: store.RecordingMeta, **options: bool) -> None:
        written(folder, meta, **options)
        # Its metadata is on disk and the start has not finished.
        if meta.state == store.STATE_RECORDING and not seen:
            with pytest.raises(RecordingRefused, match="running cannot be deleted"):
                service.delete(folder.name)
            with pytest.raises(RecordingRefused, match="running cannot be downloaded"):
                service.download(folder.name)
            seen.append(service.recordings())

    monkeypatch.setattr(store, "write_meta", write_meta)
    name = _start(service)
    assert seen == [[]]
    assert (service.root / name).is_dir()


def test_a_start_that_cannot_write_its_folder_claims_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path)
    _start(service)
    _stop(service)

    def refuse(_folder: Path, _config: Any, **_options: bool) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "write_config_snapshot", refuse)
    with pytest.raises(OSError):
        service.start(
            "2026-12-17T20:00:00+01:00",
            station="Stage Left",
            source_type="rtsp",
            source="",
            config={},
            tap=None,
            recordable=True,
        )
    assert not service.active
    assert service.download("Stage-Left-20261217-200000") is None
    # Not running, so not refused as running: there is just no recording of that name.
    assert service.delete("Stage-Left-20261217-200000") is False
    assert [e.meta.name for e in service.recordings()] == ["Stage-Left-20261217-193005"]


class _Bundle:
    """A diagnostics builder that counts its runs and, once held, waits for ``release``."""

    def __init__(self, *, held: bool = False) -> None:
        self.runs = 0
        self._released = threading.Event()
        if not held:
            self._released.set()

    def release(self) -> None:
        self._released.set()

    def __call__(self) -> str:
        self.runs += 1
        assert self._released.wait(10.0)
        return f"A1. Station, run {self.runs}\n"


def _no_diagnostics_threads() -> None:
    _Live.wait_for(lambda: not any(t.name == "RecordingDiagnostics" for t in threading.enumerate()))


def _start_at(service: RecordingService, started_at: str, diagnostics: Any) -> str:
    return service.start(
        started_at,
        station="Stage Left",
        source_type="rtsp",
        source="rtsp://198.51.100.7/stream",
        config=_CONFIG,
        tap=None,
        recordable=True,
        diagnostics=diagnostics,
    )


class TestDiagnosticsInARecording:
    def test_a_recording_keeps_the_stations_diagnostics_from_its_start(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        name = _start(service, diagnostics=_Bundle())
        _stop(service)
        _finished(service, name)
        assert (service.root / name / store.DIAGNOSTICS_NAME).read_text() == "A1. Station, run 1\n"
        chunks = service.download(name)
        assert chunks is not None
        with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as archive:
            assert f"{name}/{store.DIAGNOSTICS_NAME}" in archive.namelist()

    def test_without_a_builder_there_is_no_diagnostics_file(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        name = _start(service)
        _stop(service)
        assert not (service.root / name / store.DIAGNOSTICS_NAME).exists()

    def test_a_recording_is_held_until_its_diagnostics_are_written(self, tmp_path: Path) -> None:
        bundle = _Bundle(held=True)
        service = _service(tmp_path)
        name = _start(service, diagnostics=bundle)
        # The recording runs on while the bundle is collected.
        assert service.status().state == PAUSED
        _stop(service)
        try:
            assert service.recordings() == []
            with pytest.raises(RecordingRefused, match="still being written"):
                service.delete(name)
            with pytest.raises(RecordingRefused, match="still being written"):
                service.download(name)
        finally:
            bundle.release()
        _finished(service, name)
        assert sorted(p.name for p in (service.root / name).iterdir()) == [
            store.CONFIG_NAME,
            store.DIAGNOSTICS_NAME,
            store.META_NAME,
        ]

    def test_no_recording_gets_a_bundle_collected_before_it_started(self, tmp_path: Path) -> None:
        bundle = _Bundle(held=True)
        service = _service(tmp_path)
        names = []
        try:
            names.append(_start_at(service, "2026-12-17T19:30:05+01:00", bundle))
            _stop(service)
            # The first collection is under way; the next waits for it, and both later starts share that one.
            _Live.wait_for(lambda: bundle.runs == 1)
            for second in ("06", "07"):
                names.append(_start_at(service, f"2026-12-17T19:30:{second}+01:00", bundle))
                _stop(service)
            assert bundle.runs == 1
        finally:
            bundle.release()
        texts = []
        for name in names:
            _finished(service, name)
            texts.append((service.root / name / store.DIAGNOSTICS_NAME).read_text())
        assert texts == ["A1. Station, run 1\n", "A1. Station, run 2\n", "A1. Station, run 2\n"]
        assert bundle.runs == 2

    def test_a_collection_that_hangs_does_not_hold_the_next(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(diagnostics_module, "_COLLECT_WAIT_S", 1.0)
        hung = _Bundle(held=True)
        service = _service(tmp_path)
        try:
            first = _start_at(service, "2026-12-17T19:30:05+01:00", hung)
            _stop(service)
            _Live.wait_for(lambda: hung.runs == 1)
            second = _start_at(service, "2026-12-17T19:31:05+01:00", _Bundle())
            _stop(service)
            _finished(service, second)
            assert (service.root / second / store.DIAGNOSTICS_NAME).read_text() == "A1. Station, run 1\n"
            _finished(service, first)
            assert not (service.root / first / store.DIAGNOSTICS_NAME).exists()
        finally:
            hung.release()

    def test_a_recording_started_after_a_bundle_was_collected_gets_its_own(self, tmp_path: Path) -> None:
        bundle = _Bundle()
        service = _service(tmp_path)
        first = _start_at(service, "2026-12-17T19:30:05+01:00", bundle)
        _stop(service)
        _finished(service, first)
        second = _start_at(service, "2026-12-17T19:31:05+01:00", bundle)
        _stop(service)
        _finished(service, second)
        assert (service.root / second / store.DIAGNOSTICS_NAME).read_text() == "A1. Station, run 2\n"

    def test_a_bundle_that_cannot_be_built_leaves_the_recording_as_it_is(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        def build() -> str:
            raise RuntimeError("journal unreadable")

        service = _service(tmp_path)
        with caplog.at_level("WARNING", logger="openfollow.recording.diagnostics"):
            name = _start(service, diagnostics=build)
            _stop(service)
            _finished(service, name)
        assert not (service.root / name / store.DIAGNOSTICS_NAME).exists()
        assert _meta(service, name).end_reason == store.END_OPERATOR
        assert "could not be collected" in caplog.text

    def test_a_bundle_that_cannot_be_written_leaves_the_recording_as_it_is(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def refuse(_folder: Path, _text: str) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(store, "write_diagnostics", refuse)
        service = _service(tmp_path)
        with caplog.at_level("WARNING", logger="openfollow.recording.diagnostics"):
            name = _start(service, diagnostics=_Bundle())
            _stop(service)
            _finished(service, name)
        assert not (service.root / name / store.DIAGNOSTICS_NAME).exists()
        assert "could not be written" in caplog.text

    def test_a_bundle_that_never_arrives_releases_the_recording(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(diagnostics_module, "_COLLECT_WAIT_S", 0.05)
        bundle = _Bundle(held=True)
        service = _service(tmp_path)
        try:
            with caplog.at_level("WARNING", logger="openfollow.recording.diagnostics"):
                name = _start(service, diagnostics=bundle)
                _stop(service)
                _finished(service, name)
            assert not (service.root / name / store.DIAGNOSTICS_NAME).exists()
            assert "not collected in time" in caplog.text
        finally:
            bundle.release()

    def test_a_bundle_whose_thread_cannot_start_leaves_the_recording_running(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def no_thread(_build: Any) -> None:
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(service_module, "DiagnosticsCollection", no_thread)
        service = _service(tmp_path)
        with caplog.at_level("WARNING", logger="openfollow.recording.service"):
            name = _start(service, diagnostics=_Bundle())
        assert service.status().name == name
        assert "its thread did not start" in caplog.text
        _stop(service)
        assert [e.meta.name for e in service.recordings()] == [name]

    def test_the_diagnostics_folder_entry_reaches_the_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Each folder flush, and whether the bundle was in the folder by then.
        flushed: list[bool] = []
        monkeypatch.setattr(
            sync_module, "sync_path", lambda path: flushed.append((path / store.DIAGNOSTICS_NAME).exists())
        )
        bundle = _Bundle(held=True)
        service = _service(tmp_path)
        name = _start(service, diagnostics=bundle)
        _stop(service)
        # The recording's own last flush has passed before the bundle lands.
        _Live.wait_for(lambda: not any(t.name == "RecordingSync" for t in threading.enumerate()))
        bundle.release()
        _finished(service, name)
        assert flushed[-1] is True

    def test_an_app_stop_drops_a_bundle_not_yet_written_without_waiting(self, tmp_path: Path) -> None:
        bundle = _Bundle(held=True)
        service = _service(tmp_path)
        name = _start(service, diagnostics=bundle)
        service.stop(store.END_APP_STOP)
        try:
            assert service.wait_finished(5.0) is True
        finally:
            bundle.release()
        _no_diagnostics_threads()
        assert not (service.root / name / store.DIAGNOSTICS_NAME).exists()

    def test_finished_diagnostics_are_not_kept_track_of(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        for minute in range(30, 35):
            name = _start_at(service, f"2026-12-17T19:{minute}:05+01:00", _Bundle())
            _stop(service)
            _finished(service, name)
        assert len(service._finishing) <= 1


class TestARecordingInUse:
    def test_a_name_in_another_case_is_the_same_running_recording(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        name = _start(service)
        for other in (name, name.lower(), name.upper()):
            with pytest.raises(RecordingRefused, match="running cannot be downloaded"):
                service.download(other)
            with pytest.raises(RecordingRefused, match="running cannot be deleted"):
                service.delete(other)
        assert (service.root / name).is_dir()

    @pytest.mark.parametrize("suffix", [".mkv", ".jsonl"])
    def test_a_recording_whose_file_is_still_closing_is_held(self, tmp_path: Path, suffix: str) -> None:
        service = _service(tmp_path)
        name = _start(service)
        _stop(service)
        closing = SimpleNamespace(closing=True, path=service.root / name / f"{name}-01{suffix}")
        service._finishing = (closing,)  # type: ignore[assignment]
        for other in (name, name.lower()):
            with pytest.raises(RecordingRefused, match="still being written"):
                service.download(other)
            with pytest.raises(RecordingRefused, match="still being written"):
                service.delete(other)
        # Not listed until its file is finished.
        assert service.recordings() == []
        closing.closing = False
        assert [e.meta.name for e in service.recordings()] == [name]
        assert _zipped(service, name)
        assert service.delete(name)

    def test_a_track_a_slow_disk_is_still_finishing_holds_its_recording(
        self, live_jpeg: _Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lagging = [True]

        class LaggingTrack(service_module.TrackWriter):
            @property
            def closing(self) -> bool:
                return lagging[0]

        monkeypatch.setattr(service_module, "TrackWriter", LaggingTrack)
        service = _service(tmp_path)
        name = _start(service, (live_jpeg.pipeline, live_jpeg.tee))
        _Live.wait_for(lambda: (service.poll(), service.status().frames)[1] >= 5)
        _stop(service)
        assert service.recordings() == []
        with pytest.raises(RecordingRefused, match="still being written"):
            service.delete(name)
        lagging[0] = False
        _Live.wait_for(lambda: [e.meta.name for e in service.recordings()] == [name], timeout_s=35.0)

    def test_a_file_a_slow_disk_is_still_finishing_holds_its_recording_through_later_files(
        self, live_jpeg: _Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lagging: list[str] = []

        class LaggingBranch(service_module.RecordBranch):
            @property
            def closing(self) -> bool:
                return self.path.parent.name in lagging or super().closing

        monkeypatch.setattr(service_module, "RecordBranch", LaggingBranch)
        service = _service(tmp_path)
        first = _start(service, (live_jpeg.pipeline, live_jpeg.tee))
        _Live.wait_for(lambda: (service.poll(), service.status().frames)[1] >= 5)
        lagging.append(first)
        _stop(service)
        # The next recording reconnects again and again while it does.
        _start(service)
        for _ in range(6):
            service.pipeline_built(live_jpeg.pipeline, live_jpeg.tee)
            service.pipeline_closing()
        assert first not in [e.meta.name for e in service.recordings()]
        with pytest.raises(RecordingRefused, match="still being written"):
            service.delete(first)
        lagging.clear()
        _finished(service, first)

    def test_a_recording_being_downloaded_is_not_deleted(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        name = _start(service)
        _stop(service)
        first = service.download(name)
        second = service.download(name)
        assert first is not None and second is not None
        next(first)
        with pytest.raises(RecordingRefused, match="being downloaded"):
            service.delete(name)
        first.close()
        first.close()
        with pytest.raises(RecordingRefused, match="being downloaded"):
            service.delete(name.lower())
        # Read to its end, a download lets go by itself.
        assert b"".join(second)
        assert service.delete(name)

    def test_a_delete_waits_for_a_download_being_looked_up(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = _service(tmp_path)
        name = _start(service)
        _stop(service)
        outcome: list[object] = []

        def delete() -> None:
            try:
                outcome.append(service.delete(name))
            except RecordingRefused as exc:
                outcome.append(exc)

        found = store.recording_folder

        def lookup(root: Path, wanted: str) -> Path | None:
            # A delete that lands while the download finds its folder.
            racer = threading.Thread(target=delete)
            racer.start()
            racer.join(timeout=0.2)
            return found(root, wanted)

        monkeypatch.setattr(store, "recording_folder", lookup)
        chunks = service.download(name)
        assert chunks is not None
        monkeypatch.setattr(store, "recording_folder", found)
        _Live.wait_for(lambda: bool(outcome))
        assert isinstance(outcome[0], RecordingRefused)
        assert b"".join(chunks)

    def test_a_download_that_fails_lets_go(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        service = _service(tmp_path)
        name = _start(service)
        _stop(service)

        def broken(_folder: Path) -> Iterator[bytes]:
            raise OSError(5, "I/O error")
            yield b""

        monkeypatch.setattr(store, "iter_zip", broken)
        chunks = service.download(name)
        assert chunks is not None
        with pytest.raises(OSError):
            next(chunks)
        assert service.delete(name)


def _zipped(service: RecordingService, name: str) -> bool:
    chunks = service.download(name)
    assert chunks is not None
    with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as archive:
        return f"{name}/{store.META_NAME}" in archive.namelist()
