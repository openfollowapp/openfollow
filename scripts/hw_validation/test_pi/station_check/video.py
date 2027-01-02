# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The test Pi as a camera: prepare a clip once, send it, and have the station show it for a while.

A Pi 5 cannot encode high resolutions live, so a clip is encoded when it is first needed and then only played.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Collection, Iterator, Mapping
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import hand, testdata
from .runner import Signals
from .station import CheckFailed, RigError, Station

CLIPS = Path.home() / "test-clips"
CONCERT = Path(__file__).with_name("concert.jpg")  # a link to the picture OpenFollow brings
RECIPE = 2  # raise it when sender.py encodes differently, so the clips are made anew
RATES = (25, 30, 50, 60)
CODECS = {"h264": "H.264", "h265": "H.265"}
PROTOCOLS = {"rtsp": "RTSP", "srt": "SRT", "rtp": "RTP"}
PORTS = {"rtsp": 8554, "srt": 8555, "rtp": 5004}  # of the test Pi, that for RTP of the station
VIDEO_FILES = (".mp4", ".mov", ".mkv")
SENDER = (sys.executable, "-m", "station_check.sender")
MINUTES = 30
SPARE_MINUTES = 10  # the station is held for longer: it also changes its settings twice
CUT_S = 5
MOUNT = "/testbench"  # the path of its RTSP address
ASKED_S = 2.0  # how often the station is asked what it makes of the video
RESTORE_TRIES, RESTORE_PAUSE_S = 3, 10.0
PREPARING, STARTING, SHOWN, ENDING = "preparing", "starting", "shown", "ending"


@dataclass(frozen=True)
class Size:
    width: int
    height: int
    kbit: int  # H.264 at 30 fps
    pixel: Fraction = Fraction(1)  # its width to its height

    @property
    def shape(self) -> Fraction:
        """Width to height of the picture as it is to be seen."""
        return Fraction(self.width, self.height) * self.pixel

    @property
    def title(self) -> str:
        title = f"{self.width} × {self.height}"
        if self.shape == Fraction(16, 9) and self.pixel == 1:
            return title
        return f"{title}{'' if self.pixel == 1 else ' shown as'} {self.shape.numerator}:{self.shape.denominator}"


SIZES = {
    "720p": Size(1280, 720, 5_000),
    "1080p": Size(1920, 1080, 10_000),
    "2160p": Size(3840, 2160, 30_000),
    "480p-4x3": Size(640, 480, 2_000),
    "1080p-4x3": Size(1440, 1080, 8_000),
    "1080p-narrow": Size(1440, 1080, 8_000, Fraction(4, 3)),
    "576p-4x3": Size(720, 576, 2_500, Fraction(16, 15)),
    "576p-16x9": Size(720, 576, 2_500, Fraction(64, 45)),
}


@dataclass(frozen=True)
class Picture:
    title: str
    file: Path | None
    seconds: int
    data: str = ""  # the data set it belongs to


def pictures() -> dict[str, Picture]:
    """What can be sent. Of the show videos only those that are free; an internal one is not even named."""
    found = {
        "clock": Picture("Clock with a frame counter", None, 20),
        "concert": Picture("Concert, the still picture of OpenFollow", CONCERT, 10),
        "circle": Picture("Circle, to see whether the shape is right", None, 10),
    }
    for name, files in testdata.load_list(testdata.LIST).items():
        video = next((file for file in files if file.endswith(VIDEO_FILES)), None)
        if video and testdata.class_of(name, testdata.LIST) == "free" and (testdata.FOLDER / name / video).exists():
            found[name] = Picture(f"Show video {name}", testdata.FOLDER / name / video, 60, name)
    return found


@dataclass(frozen=True)
class Source:
    """One of each of the choices."""

    picture: str = "clock"
    size: str = "1080p"
    fps: int = 30
    codec: str = "h264"
    protocol: str = "rtsp"

    def __post_init__(self) -> None:
        there: dict[str, Collection[Any]] = {"picture": pictures(), "size": SIZES, "fps": RATES}
        there |= {"codec": CODECS, "protocol": PROTOCOLS}
        for name, known in there.items():
            value = getattr(self, name)
            if type(value) is not (int if name == "fps" else str) or value not in known:
                raise ValueError(f"no such {name}: {value!r}; there are {', '.join(map(str, known))}")

    @property
    def title(self) -> str:
        name = pictures()[self.picture].title.partition(",")[0]
        size = self.size if self.size.isalnum() else SIZES[self.size].title
        return f"{name}, {size}, {self.fps} fps, {CODECS[self.codec]} over {PROTOCOLS[self.protocol]}"

    def encoding(self) -> dict[str, Any]:
        """The order for ``sender.py``, which says everything the clip depends on."""
        picture, size = pictures()[self.picture], SIZES[self.size]
        kbit = size.kbit * (1.5 if self.fps > 30 else 1) * (0.6 if self.codec == "h265" else 1)
        file = None if picture.file is None else str(picture.file)
        return {
            "picture": self.picture,
            "file": file,
            "width": size.width,
            "height": size.height,
            "pixel": f"{size.pixel.numerator}/{size.pixel.denominator}",
            "fps": self.fps,
            "codec": self.codec,
            "kbit": round(kbit),
            "frames": picture.seconds * self.fps,
        }

    def clip(self) -> Path:
        picture, order = pictures()[self.picture], self.encoding()
        made_of = json.dumps([RECIPE, order | {"file": None}]).encode()
        if picture.data:
            made_of += json.dumps(testdata.load_list(testdata.LIST)[picture.data]).encode()
        elif picture.file is not None:
            made_of += picture.file.read_bytes()
        digest = hashlib.sha256(made_of).hexdigest()[:10]
        return CLIPS / f"{self.picture}-{self.size}-{self.fps}-{digest}.{self.codec}"

    def settings(self, here: str, mount: str = MOUNT) -> dict[str, Any]:
        """Those of the station. What its own source logs in with is left out, so it never gets to the test Pi."""
        port = PORTS[self.protocol]
        common = {"video_source_type": self.protocol, f"{self.protocol}_orientation": "normal", "video_input_iface": ""}
        if self.protocol == "rtsp":
            return common | {"rtsp_url": f"rtsp://{here}:{port}{mount}", "rtsp_user": "", "rtsp_password": ""}
        if self.protocol == "srt":
            return common | {"srt_host": f"srt://{here}:{port}", "srt_passphrase": ""}
        return common | {"rtp_url": f"rtp://0.0.0.0:{port}", "rtp_encoding": self.codec.upper()}


class State:
    """What goes on, in a file for whoever asks. It stays behind while the station has not got its settings back."""

    def __init__(self, file: Path, source: Source) -> None:
        self._file = file
        left = read_state(file) or {}
        self.words: dict[str, Any] = {"pid": os.getpid(), **asdict(source), "title": source.title}
        self.words |= {"phase": PREPARING, "done": 0.0, "until": None, "cut_until": None, "says": None}
        self.words["loaded"] = bool(left.get("loaded"))
        self.tell()

    def tell(self, **words: Any) -> None:
        self.words |= words
        whole = self._file.with_name(f"{self._file.name}.new")
        whole.write_text(json.dumps(self.words), encoding="utf-8")
        whole.replace(self._file)

    def over(self) -> None:
        if not self.words["loaded"]:
            self._file.unlink(missing_ok=True)


def read_state(file: Path) -> dict[str, Any] | None:
    try:
        state = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


class _Program:
    """``sender.py`` at work. It ends with this one, whatever becomes of it."""

    def __init__(self, what: str, order: Mapping[str, Any] | None = None, *, politely: bool = False) -> None:
        words = [*(["nice", "-n", "19"] if politely else []), *SENDER, what]
        self._process = subprocess.Popen(
            [*words, json.dumps(order)] if order is not None else words,
            cwd=Path(__file__).parents[1],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            start_new_session=True,
        )

    def answers(self) -> Iterator[dict[str, Any]]:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            words = json.loads(line)
            if "error" in words:
                raise RigError(f"the video source failed: {words['error']}")
            yield words

    def tell(self, words: str) -> None:
        assert self._process.stdin is not None
        with contextlib.suppress(OSError):  # ``expect_running`` says so
            self._process.stdin.write(f"{words}\n")
            self._process.stdin.flush()

    def expect_running(self) -> None:
        if self._process.poll() is not None:
            for _ in self.answers():  # it says why
                pass
            raise RigError("the video source ended")

    def close(self) -> None:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            self._process.communicate("", timeout=10)
        if self._process.poll() is None:
            self._process.kill()
            self._process.wait()


@contextlib.contextmanager
def _program(what: str, order: Mapping[str, Any] | None = None, *, politely: bool = False) -> Iterator[_Program]:
    program = _Program(what, order, politely=politely)
    try:
        yield program
    finally:
        program.close()


def missing() -> list[str]:
    """The packages the test Pi still needs for this."""
    with _program("missing") as program:
        answer = next(program.answers(), None)
    if answer is None:
        raise RigError("the video source does not start")
    return list(answer["missing"])


def prepare(source: Source, state: State | None = None, lock: Path | None = None) -> Path:
    """The clip, encoded if it is not there yet. That rests while something holds ``lock``, a run for one."""
    clip, picture = source.clip(), pictures()[source.picture]
    if clip.exists():
        return clip
    if picture.data and (changed := testdata.missing(picture.data, testdata.FOLDER, testdata.LIST)):
        raise RigError(f"needs {changed}")
    CLIPS.mkdir(parents=True, exist_ok=True)
    part, order, ready = clip.with_name(f"{clip.name}.part"), source.encoding(), False
    try:
        with _program("encode", order | {"clip": str(part), "lock": lock and str(lock)}, politely=True) as program:
            for words in program.answers():
                if state is not None:
                    state.tell(done=round(words["done"] / order["frames"], 3))
                ready = ready or "ready" in words
        if not ready:
            raise RigError("the video could not be prepared")
        for earlier in CLIPS.glob(f"{source.picture}-{source.size}-{source.fps}-*.{source.codec}"):
            earlier.unlink()
        part.replace(clip)
    finally:
        part.unlink(missing_ok=True)
    return clip


def _says(station: Station) -> dict[str, Any]:
    """What the station makes of the video; about this one only, never about its own source."""
    try:
        if not station.connected:
            station.connect()
        video = station.stats()["video"]
        return {
            "answers": True,
            "connected": video["connected"],
            "width": video["resolution"]["width"],
            "height": video["resolution"]["height"],
            "fps": round(video["source_fps"], 1),
            "trouble": "" if video["connected"] else video["failure_text"] or video["error_message"],
            "warning": (video.get("limits") or {}).get("text", ""),
        }
    except (CheckFailed, RigError, KeyError, TypeError):  # the last two: an OpenFollow that says it differently
        return {"answers": False}


def _give_back(station: Station, state: State) -> None:
    for left in reversed(range(RESTORE_TRIES)):
        try:
            if not station.connected:
                station.connect()
            station.restore()
            state.tell(loaded=False)
            return
        except (CheckFailed, RigError) as exc:
            reason = exc
        if left:
            time.sleep(RESTORE_PAUSE_S)
    raise RigError(f"the station may still have the video source, run the restore command: {reason}")


@contextlib.contextmanager
def sending(source: Source, clip: Path, network: Mapping[str, str], mount: str = MOUNT) -> Iterator[_Program]:
    """Send the clip meanwhile. ``network`` is what the station says of it."""
    if ":" in network["test_pi"]:
        raise RigError("the test Pi reaches the station over IPv6, the video source needs IPv4")
    to = network["station" if source.protocol == "rtp" else "test_pi"]
    order = {"protocol": source.protocol, "codec": source.codec, "fps": source.fps, "clip": str(clip), "mount": mount}
    with _program("send", order | {"address": to, "port": PORTS[source.protocol]}) as sender:
        if next(sender.answers(), None) is None:
            raise RigError("the video source does not start")
        yield sender


def show(station: Station, source: Source, clip: Path, state: State, signals: Signals) -> None:
    """Have the station show the clip until it is stopped, ``MINUTES`` at most. It then has its own settings again."""
    cuts: list[int] = []
    signal.signal(signal.SIGUSR1, lambda *_: cuts.append(CUT_S))
    with hand.held(station, MINUTES + SPARE_MINUTES):
        network = station.call("network")
        with sending(source, clip, network) as sender:
            try:
                state.tell(loaded=True)
                station.load(source.settings(network["test_pi"]), settle_s=0)
                state.tell(phase=SHOWN, until=time.time() + MINUTES * 60)
                _watch(station, sender, state, cuts)
            finally:
                signals.shield()
                with contextlib.suppress(OSError):  # a full disk must not keep the station from its settings
                    state.tell(phase=ENDING, until=None, cut_until=None, says=None)
                _give_back(station, state)


def _watch(station: Station, sender: _Program, state: State, cuts: list[int]) -> None:
    until, asked = time.monotonic() + MINUTES * 60, 0.0
    while (now := time.monotonic()) < until:
        sender.expect_running()
        if cuts:
            cuts.clear()
            sender.tell(f"cut {CUT_S}")
            state.tell(cut_until=time.time() + CUT_S)
        if now >= asked:
            asked = now + ASKED_S
            state.tell(says=_says(station))
        time.sleep(0.2)
