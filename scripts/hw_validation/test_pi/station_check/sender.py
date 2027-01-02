# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Encode test clips and send them like a camera. A program of its own, the only one here that needs GStreamer.

    python3 -m station_check.sender missing
    python3 -m station_check.sender encode '<JSON>'
    python3 -m station_check.sender send '<JSON>'

``video.py`` starts it and says what to do. It ends with its standard input, so never outlives who started it. What it
prints are lines of JSON.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import sys
import threading
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

# What ``encode`` and ``send`` use of each package.
ELEMENTS = {
    "gstreamer1.0-plugins-base": ("appsrc", "appsink", "videotestsrc", "videoconvertscale", "videorate"),
    "gstreamer1.0-x": ("timeoverlay",),
    "gstreamer1.0-plugins-good": ("jpegdec", "imagefreeze", "qtdemux", "rtph264pay", "rtph265pay", "udpsink"),
    "gstreamer1.0-plugins-bad": ("h264parse", "h265parse", "x265enc", "mpegtsmux", "srtsink"),
    "gstreamer1.0-plugins-ugly": ("x264enc",),
    "gstreamer1.0-libav": ("avdec_h264", "avdec_h265"),
}
# The circle: its radius to the height of the picture, and the brightness of it, of what is around it and of the rim.
RADIUS, DARK, BRIGHT, RIM = 0.35, 50, 210, 150
STALLED_S = 120.0  # an encoder that delivers nothing for this long has stopped


def say(**words: Any) -> None:
    print(json.dumps(words), flush=True)


def missing() -> list[str]:
    """The Debian packages that are not installed."""
    try:
        import gi
    except ImportError:
        return ["python3-gi", "gir1.2-gst-rtsp-server-1.0", *ELEMENTS]
    absent = []
    try:
        gi.require_version("Gst", "1.0")
        gi.require_version("GstRtspServer", "1.0")
    except ValueError:
        absent.append("gir1.2-gst-rtsp-server-1.0")
    try:
        gst = _gst()
    except (ImportError, ValueError):
        return [*absent, *ELEMENTS]
    return absent + [
        package
        for package, names in ELEMENTS.items()
        if not all(gst.ElementFactory.find(name) is not None for name in names)
    ]


def _gst() -> Any:
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import Gst

    Gst.init(None)
    return Gst


# -- encoding --------------------------------------------------------------------------


def circle(width: int, height: int, pixel: float) -> bytes:
    """An I420 picture with a dark circle in its middle, round where ``pixel`` is the width of a pixel to its height."""
    rim, rows = height // 54, bytearray()
    for row in range(height):
        if min(row, height - 1 - row) < rim:
            rows += bytes([RIM]) * width
            continue
        line = bytearray([BRIGHT]) * width
        line[:rim] = line[-rim:] = bytes([RIM]) * rim
        reach = (RADIUS * height) ** 2 - (row + 0.5 - height / 2) ** 2
        if reach > 0:
            left = round(width / 2 - math.sqrt(reach) / pixel)
            line[left : width - left] = bytes([DARK]) * (width - 2 * left)
        rows += line
    return bytes(rows) + bytes([128]) * (width * height // 2)


def _pictures(order: dict[str, Any]) -> str:
    size = f"width={order['width']},height={order['height']},pixel-aspect-ratio={order['pixel']}"
    raw = f"video/x-raw,format=I420,{size},colorimetry=bt709"
    rate = f"framerate={order['fps']}/1"
    if order["picture"] == "circle":
        return f'appsrc name=drawn format=time caps="{raw},framerate=0/1" ! imagefreeze ! {raw},{rate}'
    if order["file"] is None:
        big, small = 'font-desc="Sans Bold 48"', 'font-desc="Sans Bold 24"'
        middle = "halignment=center valignment=center shaded-background=true"
        return (
            f"videotestsrc pattern=smpte75 ! {raw},{rate} "
            f"! timeoverlay time-mode=buffer-count {big} {middle} "
            f"! timeoverlay time-mode=stream-time {small} halignment=center valignment=bottom shaded-background=true"
        )
    if order["file"].endswith((".jpg", ".jpeg")):
        return f"filesrc name=file ! jpegdec ! videoconvertscale ! {raw} ! imagefreeze ! {raw},{rate}"
    return f"filesrc name=file ! decodebin ! videoconvertscale add-borders=true ! videorate ! {raw},{rate}"


def _encoder(order: dict[str, Any]) -> str:
    common = f"bitrate={order['kbit']} key-int-max={order['fps']}"
    if order["codec"] == "h264":
        encoder = "x264enc tune=zerolatency speed-preset=veryfast vbv-buf-capacity=500"
    else:
        encoder = "x265enc tune=zerolatency speed-preset=ultrafast"
    # A receiver can only begin with a picture that has the parameters of the stream before it.
    return f"{encoder} {common} ! {order['codec']}parse config-interval=-1"


def _held(lock: Path) -> bool:
    try:
        with lock.open("rb") as file:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def _end_with_input() -> None:
    sys.stdin.read()
    os._exit(1)


def _draw(gst: Any, drawn: Any, order: dict[str, Any]) -> None:
    if drawn is not None:
        picture = circle(order["width"], order["height"], float(Fraction(order["pixel"])))
        drawn.emit("push-buffer", gst.Buffer.new_wrapped(picture))
        drawn.emit("end-of-stream")


def encode(order: dict[str, Any]) -> None:
    """Write ``order["frames"]`` pictures, or as many as a shorter video has, to ``order["clip"]``.

    While a run or something else holds the file ``order["lock"]``, if it names one, nothing is taken from the encoder,
    so it rests.
    """
    threading.Thread(target=_end_with_input, daemon=True).start()
    gst = _gst()
    stream = f"video/x-{order['codec']},stream-format=byte-stream,alignment=au"
    line = gst.parse_launch(f"{_pictures(order)} ! {_encoder(order)} ! {stream} ! appsink name=end sync=false")
    if order["file"] is not None:
        line.get_by_name("file").set_property("location", order["file"])
    end, done = line.get_by_name("end"), 0
    end.set_property("max-buffers", 5)
    line.set_state(gst.State.PLAYING)
    _draw(gst, line.get_by_name("drawn"), order)
    said = 0.0
    try:
        with Path(order["clip"]).open("wb") as clip:
            while done < order["frames"]:
                while order["lock"] and _held(Path(order["lock"])):
                    time.sleep(1)
                sample = end.emit("try-pull-sample", int(STALLED_S * gst.SECOND))
                if sample is None:
                    break
                buffer = sample.get_buffer()
                clip.write(buffer.extract_dup(0, buffer.get_size()))
                done += 1
                if time.monotonic() - said > 0.5:
                    said = time.monotonic()
                    say(done=done)
            clip.flush()
            os.fsync(clip.fileno())  # else a power cut can leave an empty one that counts as ready
        error = line.get_bus().pop_filtered(gst.MessageType.ERROR)
        if error is not None:
            raise RuntimeError(error.parse_error()[0].message)
        if done < order["fps"]:
            raise RuntimeError(f"only {done} pictures came")
    finally:
        line.set_state(gst.State.NULL)
    say(done=done, ready=True)


# -- sending ---------------------------------------------------------------------------


def pictures_of(clip: str, codec: str) -> list[tuple[bytes, bool]]:
    """The encoded pictures of a clip, each with whether a receiver can begin with it."""
    gst = _gst()
    line = gst.parse_launch(
        f"filesrc name=file ! {codec}parse ! video/x-{codec},stream-format=byte-stream,alignment=au "
        "! appsink name=end sync=false"
    )
    line.get_by_name("file").set_property("location", clip)
    end, pictures = line.get_by_name("end"), []
    line.set_state(gst.State.PLAYING)
    try:
        while (sample := end.emit("pull-sample")) is not None:
            buffer = sample.get_buffer()
            begins = not buffer.has_flags(gst.BufferFlags.DELTA_UNIT)
            pictures.append((buffer.extract_dup(0, buffer.get_size()), begins))
    finally:
        line.set_state(gst.State.NULL)
    if not pictures or not pictures[0][1]:
        raise RuntimeError("the clip cannot be read")
    return pictures


class _Receiver:
    """One pipeline that gets the pictures, beginning with one that can be decoded alone."""

    def __init__(self, source: Any) -> None:
        self.source, self.first, self.base = source, None, 0


class Sender:
    """Plays a clip again and again at its rate, into every pipeline that is there."""

    def __init__(self, order: dict[str, Any]) -> None:
        self._gst = _gst()
        self._fps, self._codec = order["fps"], order["codec"]
        self._pictures = pictures_of(order["clip"], self._codec)
        self._receivers: list[Any] = []
        self._lock = threading.Lock()
        self._silent_until = 0.0
        self._caps = f"video/x-{self._codec},stream-format=byte-stream,alignment=au,framerate={self._fps}/1"
        self._payload = f"rtp{self._codec}pay config-interval=-1 pt=96"

    def _source(self) -> str:
        # Never waits for a pipeline: one that is held up loses pictures, the others do not.
        return (
            f'appsrc name=source is-live=true format=time caps="{self._caps}" max-buffers={2 * self._fps} '
            f"max-bytes=0 max-time=0 leaky-type=downstream ! {self._codec}parse config-interval=-1"
        )

    def add(self, source: Any) -> None:
        with self._lock:
            self._receivers.append(_Receiver(source))

    def remove(self, source: Any) -> None:
        with self._lock:
            self._receivers = [each for each in self._receivers if each.source is not source]

    def cut(self, seconds: float) -> None:
        self._silent_until = time.monotonic() + seconds

    def _push(self, number: int) -> None:
        data, begins = self._pictures[number % len(self._pictures)]
        period = self._gst.SECOND // self._fps
        with self._lock:
            for each in self._receivers:
                if each.first is None:
                    clock = each.source.get_clock()
                    if not begins or clock is None:  # not running yet
                        continue
                    each.first, each.base = number, clock.get_time() - each.source.get_base_time()
                buffer = self._gst.Buffer.new_wrapped(data)
                buffer.pts = buffer.dts = each.base + (number - each.first) * period
                buffer.duration = period
                each.source.emit("push-buffer", buffer)

    def run(self) -> None:
        begun, number = time.monotonic(), 0
        while True:
            time.sleep(max(0.0, begun + number / self._fps - time.monotonic()))
            if time.monotonic() >= self._silent_until:
                self._push(number)
            number += 1

    # -- the protocols

    def over_rtsp(self, address: str, port: int, mount: str) -> Any:
        import gi

        gi.require_version("GstRtspServer", "1.0")
        from gi.repository import GstRtspServer

        server = GstRtspServer.RTSPServer(address=address, service=str(port))
        factory = GstRtspServer.RTSPMediaFactory()
        factory.set_launch(f"( {self._source()} ! {self._payload} name=pay0 )")
        factory.set_shared(True)

        def configure(_factory: Any, media: Any) -> None:
            source = media.get_element().get_by_name_recurse_up("source")
            media.connect("unprepared", lambda _media: self.remove(source))
            self.add(source)

        factory.connect("media-configure", configure)
        server.get_mount_points().add_factory(mount, factory)
        if not server.attach(None):
            raise RuntimeError(f"port {port} is in use")
        return server

    def over(self, line: str) -> Any:
        pipeline = self._gst.parse_launch(f"{self._source()} ! {line}")
        self.add(pipeline.get_by_name("source"))
        if pipeline.set_state(self._gst.State.PLAYING) == self._gst.StateChangeReturn.FAILURE:
            raise RuntimeError("the stream does not start")
        return pipeline


def send(order: dict[str, Any]) -> None:
    """Send until standard input ends; ``cut 5`` there interrupts the video for 5 seconds."""
    _gst()
    from gi.repository import GLib

    sender = Sender(order)
    address, port = order["address"], order["port"]
    loop, failed = GLib.MainLoop(), []
    if order["protocol"] == "rtsp":
        _server = sender.over_rtsp(address, port, order["mount"])
    else:
        if order["protocol"] == "srt":
            line = f'mpegtsmux alignment=7 ! srtsink uri="srt://{address}:{port}?mode=listener"'
            line += " wait-for-connection=false sync=false"
        else:
            line = f"{sender._payload} ! udpsink host={address} port={port} sync=false"
        pipeline = sender.over(line)
        bus = pipeline.get_bus()
        bus.add_signal_watch()

        def broken(_bus: Any, message: Any) -> None:
            failed.append(message.parse_error()[0].message)
            loop.quit()

        bus.connect("message::error", broken)

    def listen() -> None:
        for words in map(str.split, sys.stdin):
            if words and words[0] == "cut":
                sender.cut(float(words[1]))
        GLib.idle_add(loop.quit)  # the loop may not run yet

    threading.Thread(target=listen, daemon=True).start()
    threading.Thread(target=sender.run, daemon=True).start()
    say(ready=True)
    loop.run()
    if failed:
        raise RuntimeError(failed[0])
    os._exit(0)  # taking an SRT sink without a receiver apart takes seconds


def main(arguments: list[str]) -> int:
    match arguments:
        case ["missing"]:
            say(missing=missing())
            return 0
        case [("encode" | "send") as what, order]:
            try:
                (encode if what == "encode" else send)(json.loads(order))
            except Exception as exc:  # whoever started it reads only these lines
                say(error=str(exc))
                os._exit(1)
            return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
