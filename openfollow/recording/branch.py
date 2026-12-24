"""A recording branch on a live video pipeline: the encoded stream, written as received.

Two halves, so nothing the disk does reaches the live picture. In the live
pipeline, ``queue → parsebin → appsink`` hangs off the input's record ``tee``
ahead of the decoder; its queue leaks and the appsink never returns an error,
so a slow, full or failing disk can neither stall nor stop the source. The
frames it takes go to a pipeline of their own, ``appsrc → matroskamux →
filesink``, whose errors stay on its own bus.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from openfollow.recording import sync

logger = logging.getLogger(__name__)

# Encoded video held while the disk or the main loop lags, before frames are dropped.
_QUEUE_TIME_NS = 2_000_000_000
# How long the end of a file may take to reach a slow disk, on its own thread; the caller does not wait for it.
_FINISH_S = 30.0
# parsebin hands these over in the form they came in; a parser of our own converts them for Matroska.
_CONVERTERS = {"video/x-h264": "h264parse", "video/x-h265": "h265parse"}


class RecordBranch:
    """One recorded file. ``on_frame(pts_s)`` runs on a streaming thread for every frame written."""

    def __init__(self, gst: Any, video_path: Path, on_frame: Callable[[float], None]) -> None:
        self._gst = gst
        self._path = video_path
        self._closer: threading.Thread | None = None
        # Set once the writer has let go of the file, before it is synced.
        self._file_closed = threading.Event()
        self._on_frame = on_frame
        self._tee: Any = None
        self._tee_pad: Any = None
        self._pipeline: Any = None
        self._caps = ""
        self._base_ns: int | None = None
        self._frames = 0
        self._dropped_before_key = 0
        self._dropped = 0
        self._resync = False
        self._caps_changed = False
        # The parsebin pad whose video this file takes.
        self._video_pad: Any = None
        self._link_error = ""
        self._writer, self._src = self._build_writer()
        self._bin = self._build_tap()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def closing(self) -> bool:
        """Closed, but the file is not yet on the disk."""
        closer = self._closer
        return closer is not None and closer.is_alive()

    def wait(self, timeout_s: float) -> None:
        """Wait up to *timeout_s* for a file still closing to be finished."""
        closer = self._closer
        if closer is not None:
            closer.join(timeout_s)

    @property
    def frames(self) -> int:
        return self._frames

    @property
    def dropped(self) -> int:
        """Frames the disk could not keep up with, never in the file nor in its track."""
        return self._dropped

    @property
    def caps_changed(self) -> bool:
        """The stream changed its format or its program: this file is complete, the next one takes what comes now."""
        return self._caps_changed

    @property
    def link_error(self) -> str:
        """Why the stream could not be recorded, once parsebin offered it."""
        return self._link_error

    def owns(self, element: Any) -> bool:
        """Whether *element* (a live pipeline bus message's source) belongs to this branch."""
        if element is None:
            return False
        return bool(element is self._bin or element.has_as_ancestor(self._bin))

    def writer_error(self) -> str | None:
        """The writing pipeline's next error, if it has one."""
        message = self._writer.get_bus().pop_filtered(self._gst.MessageType.ERROR)
        if message is None:
            return None
        err, _debug = message.parse_error()
        return (getattr(err, "message", "") or "the recording could not be written") if err else "unknown error"

    # -- Build ---------------------------------------------------------------

    def _build_writer(self) -> tuple[Any, Any]:
        gst = self._gst
        writer = gst.Pipeline.new("recording_writer")
        src = gst.ElementFactory.make("appsrc", "record_src")
        mux = gst.ElementFactory.make("matroskamux", "record_mux")
        sink = gst.ElementFactory.make("filesink", "record_file")
        if None in (src, mux, sink):
            raise RuntimeError("recording needs appsrc, matroskamux and filesink")
        src.set_property("format", gst.Format.TIME)
        src.set_property("block", False)
        src.set_property("max-bytes", 0)
        src.set_property("max-buffers", 0)
        # A backstop only: ``_take`` stops feeding at ``_QUEUE_TIME_NS``. Never blocks the streaming thread.
        src.set_property("max-time", 2 * _QUEUE_TIME_NS)
        src.set_property("leaky-type", 1)
        sink.set_property("location", str(self._path))
        # Written as it arrives; ``FileSyncer`` puts it on the disk.
        sink.set_property("buffer-mode", 2)
        sink.set_property("sync", False)
        for element in (src, mux, sink):
            writer.add(element)
        if not (src.link(mux) and mux.link(sink)):
            raise RuntimeError("could not link the recording writer")
        return writer, src

    def _build_tap(self) -> Any:
        gst = self._gst
        branch = gst.Bin.new("recorder")
        queue = gst.ElementFactory.make("queue", "record_queue")
        parse = gst.ElementFactory.make("parsebin", "record_parse")
        sink = gst.ElementFactory.make("appsink", "record_take")
        if None in (queue, parse, sink):
            raise RuntimeError("recording needs queue, parsebin and appsink")
        queue.set_property("leaky", 2)
        queue.set_property("max-size-time", _QUEUE_TIME_NS)
        queue.set_property("max-size-buffers", 0)
        queue.set_property("max-size-bytes", 0)
        sink.set_property("emit-signals", True)
        sink.set_property("sync", False)
        # Only what Matroska takes, so the parser converts (H.264 as a byte stream becomes avc).
        sink.set_property("caps", self._writer.get_by_name("record_mux").get_pad_template("video_%u").get_caps())
        sink.set_property("async", False)
        sink.connect("new-sample", self._on_sample)
        for element in (queue, parse, sink):
            branch.add(element)
        queue.link(parse)
        parse.connect("pad-added", self._on_parsed_pad, sink)
        parse.connect("pad-removed", self._on_parsed_pad_gone)
        branch.add_pad(gst.GhostPad.new("sink", queue.get_static_pad("sink")))
        return branch

    def _on_parsed_pad(self, _parse: Any, pad: Any, sink: Any) -> None:
        gst = self._gst
        caps = pad.get_current_caps() or pad.query_caps(None)
        caps_str = caps.to_string() if caps is not None else ""
        if not caps_str.startswith("video/") and not caps_str.startswith("image/"):
            return
        if self._video_pad is not None:
            logger.info(
                "Recording: the stream offers more video (%s), this file keeps to its own", caps_str.split(",")[0]
            )
            return
        if pad.link(self._input(caps_str, sink)) != gst.PadLinkReturn.OK:
            self._link_error = f"{caps_str.split(',')[0]} cannot be recorded"
            logger.warning("Recording: %s", self._link_error)
            return
        self._video_pad = pad

    def _on_parsed_pad_gone(self, _parse: Any, pad: Any) -> None:
        # An MPEG-TS sender changed its program: parsebin offers the video on a new pad.
        if pad is self._video_pad:
            self._caps_changed = True

    def _input(self, caps_str: str, sink: Any) -> Any:
        """Where a stream of *caps_str* goes in: through a parser of our own where Matroska needs another form."""
        converter = _CONVERTERS.get(caps_str.split(",")[0])
        if converter is None:
            return sink.get_static_pad("sink")
        parser = self._gst.ElementFactory.make(converter, "record_convert")
        self._bin.add(parser)
        parser.link(sink)
        parser.sync_state_with_parent()
        return parser.get_static_pad("sink")

    # -- Streaming thread ----------------------------------------------------

    def _on_sample(self, sink: Any) -> Any:
        try:
            self._take(sink.emit("pull-sample"))
        except Exception:
            logger.exception("Recording dropped a frame")
        # Whatever the writer does, the live stream goes on.
        return self._gst.FlowReturn.OK

    def _take(self, sample: Any) -> None:
        gst = self._gst
        if sample is None:
            return
        if self._caps_changed:
            return
        buf = sample.get_buffer()
        key = not buf.has_flags(gst.BufferFlags.DELTA_UNIT)
        if self._src.get_property("current-level-time") >= _QUEUE_TIME_NS:
            # The disk is behind: drop, and go on at a keyframe so every frame written decodes.
            self._dropped += 1
            self._resync = True
            return
        if self._resync:
            if not key:
                self._dropped += 1
                return
            self._resync = False
        if self._base_ns is None:
            # A file starts at a keyframe, so every frame in it decodes.
            if not key:
                self._dropped_before_key += 1
                return
            stamps = [t for t in (buf.dts, buf.pts) if t != gst.CLOCK_TIME_NONE]
            self._base_ns = min(stamps) if stamps else 0
            if self._dropped_before_key:
                logger.info("Recording starts at a keyframe, %d frames before it skipped", self._dropped_before_key)
        caps = sample.get_caps()
        caps_str = caps.to_string() if caps is not None else ""
        if caps_str != self._caps:
            if self._caps:
                # A Matroska track keeps the format it started with.
                self._caps_changed = True
                return
            self._src.set_property("caps", caps)
            self._caps = caps_str
        # The file's time starts at its first frame.
        out = buf.copy()
        out.pts = self._rebased(buf.pts, self._base_ns)
        out.dts = self._rebased(buf.dts, self._base_ns)
        self._src.emit("push-buffer", out)
        self._frames += 1
        self._on_frame((out.pts if out.pts != gst.CLOCK_TIME_NONE else 0) / 1e9)

    def _rebased(self, stamp: int, base: int) -> int:
        if stamp == self._gst.CLOCK_TIME_NONE:
            return int(stamp)
        return max(0, stamp - base)

    # -- Main loop -----------------------------------------------------------

    def attach(self, pipeline: Any, tee: Any) -> None:
        """Open the file and hang the branch off *tee*; it records once the pipeline plays."""
        gst = self._gst
        if self._writer.set_state(gst.State.PLAYING) == gst.StateChangeReturn.FAILURE:
            error = self.writer_error() or "the recording file could not be opened"
            self._writer.set_state(gst.State.NULL)
            raise RuntimeError(error)
        pipeline.add(self._bin)
        self._bin.sync_state_with_parent()
        tee_pad = tee.request_pad_simple("src_%u")
        if tee_pad is None or tee_pad.link(self._bin.get_static_pad("sink")) != gst.PadLinkReturn.OK:
            self._bin.set_state(gst.State.NULL)
            pipeline.remove(self._bin)
            if tee_pad is not None:
                tee.release_request_pad(tee_pad)
            self._writer.set_state(gst.State.NULL)
            self._path.unlink(missing_ok=True)
            raise RuntimeError("could not link the recording branch to the record tee")
        self._pipeline, self._tee, self._tee_pad = pipeline, tee, tee_pad

    def detach(self, timeout_s: float = 1.0) -> bool:
        """Take the branch off the pipeline and close the file; ``True`` once it was closed cleanly.

        Returns within about twice *timeout_s*. A thread waits up to ``_FINISH_S``
        for the end of the file to reach a slow disk, then stops the writer and
        syncs the file; ``closing`` is true until it has. A file that never got
        a frame is removed, since it holds nothing to play.
        """
        gst = self._gst
        if self._pipeline is None:
            return False
        sink_pad = self._bin.get_static_pad("sink")
        tee = self._tee
        unlinked = threading.Event()

        def on_idle(pad: Any, _info: Any) -> int:
            pad.unlink(sink_pad)
            tee.release_request_pad(pad)
            unlinked.set()
            return int(gst.PadProbeReturn.REMOVE)

        self._tee_pad.add_probe(gst.PadProbeType.IDLE, on_idle)
        if not unlinked.wait(timeout_s):
            logger.warning("Recording %s: the stream did not pause to let go of it", self._path.name)
        # Nothing in it waits on the disk: the appsink hands every frame on at once.
        self._bin.set_state(gst.State.NULL)
        self._pipeline.remove(self._bin)
        self._pipeline = self._tee = self._tee_pad = None

        closed: list[bool] = []
        closer = self._closer = threading.Thread(
            target=self._finish, args=(closed,), daemon=True, name="RecordingClose"
        )
        closer.start()
        if not self._file_closed.wait(timeout_s + 0.5):
            logger.warning("Recording %s: the end of the file is still on its way to the disk", self._path.name)
            return False
        return bool(closed and closed[0])

    def _finish(self, closed: list[bool]) -> None:
        try:
            self._close(closed)
        finally:
            self._file_closed.set()
        if self._frames > 0:
            sync.sync_path(self._path)
            sync.sync_path(self._path.parent)

    def _close(self, closed: list[bool]) -> None:
        gst = self._gst
        clean = False
        if self._frames > 0:
            self._src.emit("end-of-stream")
            message = self._writer.get_bus().timed_pop_filtered(
                int(_FINISH_S * 1e9), gst.MessageType.EOS | gst.MessageType.ERROR
            )
            clean = message is not None and message.type == gst.MessageType.EOS
            if not clean:
                logger.warning("Recording %s did not close cleanly", self._path.name)
        self._writer.set_state(gst.State.NULL)
        if self._frames == 0:
            self._path.unlink(missing_ok=True)
        if self._dropped:
            logger.warning(
                "Recording %s: %d frames dropped, the disk could not keep up", self._path.name, self._dropped
            )
        closed.append(clean)
