# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The test Pi as the station's video source (scripts/hw_validation/test_pi/station_check/video.py and sender.py).

A small program stands in for the one with GStreamer, except in the last tests, which encode and send a tiny clip.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests import test_hw_station_check as house
from tests._real_gst import real_gst

tool, station, command = house.tool, house.station, house.command

# Behaves as the file ``how`` beside it says, and writes down what it was told.
_SENDER = """
import json, pathlib, sys
here = pathlib.Path(__file__).parent
how = json.loads((here / "how").read_text())
what, *order = sys.argv[1:]
order = json.loads(order[0]) if order else {}
def say(**words):
    print(json.dumps(words), flush=True)
def note(*words):
    with (here / "told").open("a") as told:
        told.write(json.dumps(words) + "\\n")
note(what, order)
if what == "missing":
    say(missing=how.get("missing", []))
elif what == "encode":
    pathlib.Path(order["clip"]).write_text("half")
    say(done=order["frames"] // 2)
    if how.get("waits"):
        sys.stdin.read()
        sys.exit(1)
    if how.get("breaks") == "encode":
        say(error="no space")
        sys.exit(1)
    pathlib.Path(order["clip"]).write_text("whole")
    say(done=order["frames"], ready=True)
else:
    say(ready=True)
    if how.get("breaks") == "send":
        sys.stdin.readline()
        say(error="the network is gone")
        sys.exit(1)
    for line in sys.stdin:
        note(line.strip())
    note("end")
"""
_OWN = {
    "video_source_type": "rtsp",
    "rtsp_url": "rtsp://192.0.2.9/own",
    "rtsp_user": "somebody",
    "rtsp_password": "secret",
    "video_input_iface": "eth9",
}
_RECEIVES = {
    "connected": True,
    "resolution": {"width": 1920, "height": 1080},
    "source_fps": 29.97,
    "failure_text": "",
    "error_message": "",
    "limits": {"text": ""},
}


@pytest.fixture
def video(tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    module = importlib.import_module("station_check.video")
    folder = tmp_path / "data sets"
    (folder / "ours").mkdir(parents=True)
    (folder / "ours" / "show.mp4").write_bytes(b"a show")
    (folder / "theirs").mkdir()
    (folder / "theirs" / "show.mp4").write_bytes(b"somebody else's show")
    listed = tmp_path / "testdata.toml"
    sums = {name: hashlib.sha256((folder / name / "show.mp4").read_bytes()).hexdigest() for name in ("ours", "theirs")}
    listed.write_text(
        f'[ours]\nclass = "free"\n"show.mp4" = "{sums["ours"]}"\n'
        f'[theirs]\nclass = "internal"\n"show.mp4" = "{sums["theirs"]}"\n'
        f'[gone]\nclass = "free"\n"show.mp4" = "{sums["ours"]}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(module.testdata, "LIST", listed)
    monkeypatch.setattr(module.testdata, "FOLDER", folder)
    monkeypatch.setattr(module, "CLIPS", tmp_path / "clips")
    return module


class _Sender:
    def __init__(self, folder: Path, missing: Callable[[], list[str]]) -> None:
        self.folder, self.missing = folder, missing
        self.how()

    def how(self, **values: Any) -> None:
        (self.folder / "how").write_text(json.dumps(values), encoding="utf-8")

    def told(self) -> list[Any]:
        file = self.folder / "told"
        return [json.loads(line) for line in file.read_text("utf-8").splitlines()] if file.exists() else []

    def order(self, what: str) -> dict[str, Any]:
        found: dict[str, Any] = next(words[1] for words in self.told() if words[0] == what)
        return found


@pytest.fixture
def sender(video: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Sender:
    folder = tmp_path / "sender"
    folder.mkdir()
    (folder / "sender.py").write_text(_SENDER, encoding="utf-8")
    monkeypatch.setattr(video, "SENDER", (sys.executable, str(folder / "sender.py")))
    return _Sender(folder, video.missing)


# -- what can be sent ------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("name", ["picture", "size", "codec", "protocol", "fps"])
@pytest.mark.parametrize("value", [None, True, 31, 30.0, "", "ndi", "theirs", "gone", "../clock", [], {}])
def test_only_what_is_offered_can_be_chosen(video: Any, name: str, value: Any) -> None:
    with pytest.raises(ValueError, match=f"no such {name}"):
        video.Source(**{name: value})


@pytest.mark.unit
def test_a_show_video_is_offered_only_when_it_is_free_and_there(video: Any) -> None:
    assert list(video.pictures()) == ["clock", "concert", "circle", "ours"]
    assert video.Source("ours").title == "Show video ours, 1080p, 30 fps, H.264 over RTSP"


@pytest.mark.unit
def test_the_list_in_the_repository_offers_no_internal_video(tool: SimpleNamespace) -> None:
    video = importlib.import_module("station_check.video")
    assert {"clock", "concert"} <= set(video.pictures())
    assert video.CONCERT.read_bytes()[:2] == b"\xff\xd8"  # the link leads to the picture


@pytest.mark.unit
@pytest.mark.parametrize(
    ("size", "title", "shape"),
    [
        ("720p", "1280 × 720", 16 / 9),
        ("480p-4x3", "640 × 480 4:3", 4 / 3),
        ("1080p-4x3", "1440 × 1080 4:3", 4 / 3),
        ("1080p-narrow", "1440 × 1080 shown as 16:9", 16 / 9),
        ("576p-4x3", "720 × 576 shown as 4:3", 4 / 3),
        ("576p-16x9", "720 × 576 shown as 16:9", 16 / 9),
    ],
)
def test_the_shape_of_a_size(video: Any, size: str, title: str, shape: float) -> None:
    assert video.SIZES[size].title == title
    assert float(video.SIZES[size].shape) == pytest.approx(shape)
    assert video.Source("circle", size).title == (
        f"Circle, {size if size == '720p' else title}, 30 fps, H.264 over RTSP"
    )


@pytest.mark.unit
def test_a_clip_is_used_again_only_for_the_same_video(video: Any, tmp_path: Path) -> None:
    clock = video.Source()
    assert clock.clip() == video.Source(protocol="srt").clip()
    others = [video.Source(size="2160p"), video.Source(fps=60), video.Source(codec="h265"), video.Source("concert")]
    assert len({clock.clip(), *(other.clip() for other in others)}) == 5
    ours = video.Source("ours").clip()
    video.testdata.LIST.write_text('[ours]\nclass = "free"\n"show.mp4" = "another sum"\n', encoding="utf-8")
    assert video.Source("ours").clip() != ours


@pytest.mark.unit
@pytest.mark.parametrize(
    ("protocol", "expected"),
    [
        ("rtsp", {"rtsp_url": "rtsp://192.0.2.1:8554/testbench", "rtsp_user": "", "rtsp_password": ""}),
        ("srt", {"srt_host": "srt://192.0.2.1:8555", "srt_passphrase": ""}),
        ("rtp", {"rtp_url": "rtp://0.0.0.0:5004", "rtp_encoding": "H265"}),
    ],
)
def test_the_station_gets_settings_openfollow_knows(video: Any, protocol: str, expected: dict[str, str]) -> None:
    settings = video.Source(codec="h265", protocol=protocol).settings("192.0.2.1")
    common = {"video_source_type": protocol, "video_input_iface": "", f"{protocol}_orientation": "normal"}
    assert settings == common | expected
    config = house.AppConfig(**settings)
    assert {name: getattr(config, name) for name in settings} == settings


# -- preparing it ----------------------------------------------------------------------


def _state(video: Any, tmp_path: Path, source: Any) -> Any:
    return video.State(tmp_path / "video.json", source)


@pytest.mark.integration
def test_a_clip_is_prepared_once(video: Any, sender: _Sender, tmp_path: Path) -> None:
    source = video.Source("concert", "720p", 25, "h265")
    state, lock = _state(video, tmp_path, source), tmp_path / "running.lock"
    (tmp_path / "clips").mkdir()
    for name in ("concert-720p-25-earlier.h265", "concert-720p-25-other.h264"):
        (tmp_path / "clips" / name).touch()
    clip = video.prepare(source, state, lock)
    assert clip.read_text() == "whole"
    assert {each.name for each in clip.parent.iterdir()} == {clip.name, "concert-720p-25-other.h264"}
    order = sender.order("encode")
    assert (order["width"], order["height"], order["fps"], order["frames"]) == (1280, 720, 25, 250)
    assert order["file"] == str(video.CONCERT) and order["lock"] == str(lock)
    assert state.words["done"] == 1.0
    assert video.prepare(source, state, lock) == clip
    assert len(sender.told()) == 1


@pytest.mark.integration
def test_nothing_is_left_of_a_clip_that_broke_off(video: Any, sender: _Sender, tmp_path: Path) -> None:
    sender.how(breaks="encode")
    source = video.Source()
    with pytest.raises(video.RigError, match="the video source failed: no space"):
        video.prepare(source, _state(video, tmp_path, source), tmp_path / "running.lock")
    assert list((tmp_path / "clips").iterdir()) == []


@pytest.mark.integration
def test_a_show_video_that_changed_is_not_sent(video: Any, sender: _Sender, tmp_path: Path) -> None:
    (video.testdata.FOLDER / "ours" / "show.mp4").write_bytes(b"something else")
    source = video.Source("ours")
    with pytest.raises(video.RigError, match="needs the test data ours as it was, but show.mp4 changed"):
        video.prepare(source, _state(video, tmp_path, source), tmp_path / "running.lock")
    assert sender.told() == []


# -- showing it ------------------------------------------------------------------------


@pytest.fixture
def show(
    sender: _Sender, station: Any, command: Callable[..., int], video: Any, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., int]]:
    """``video show``, with a station that has a source of its own."""
    own = "".join(f"{name} = {json.dumps(value)}\n" for name, value in _OWN.items())
    station.config.write_text(own + station.config.read_text(encoding="utf-8"), encoding="utf-8")
    station.web.video = _RECEIVES
    main = station.tool.main
    monkeypatch.setattr(video, "missing", sender.missing)
    monkeypatch.setattr(main, "_ours", lambda pid: pid == os.getpid())  # no /proc on a Mac
    monkeypatch.setattr(video, "RESTORE_PAUSE_S", 0.01)
    monkeypatch.setattr(video, "ASKED_S", 0.05)
    previous = signal.getsignal(signal.SIGUSR1)
    yield lambda *words: command("video", "show", *words)
    signal.signal(signal.SIGUSR1, previous)


def _once(station: Any, true: Callable[[dict[str, Any]], bool], act: Callable[[], None]) -> dict[str, Any]:
    """Do ``act`` beside the command once what it says about itself is ``true``, and return that."""
    seen: dict[str, Any] = {}

    def watch() -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                state = json.loads((station.runs / "video.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state = None
            if state is not None and true(state):
                seen.update(state)
                act()
                return
            time.sleep(0.005)

    threading.Thread(target=watch, daemon=True).start()
    return seen


def _stop() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


@pytest.mark.integration
def test_the_station_shows_the_video_until_it_is_stopped(
    station: Any, show: Callable[..., int], sender: _Sender, capsys: pytest.CaptureFixture[str]
) -> None:
    before = station.files()
    seen = _once(station, lambda state: state["phase"] == "shown" and state["says"], _stop)
    assert show("--picture=clock", "--protocol=srt", "--fps=50") == 0
    said = capsys.readouterr().out
    title = "Clock with a frame counter, 1080p, 50 fps, H.264 over SRT"
    assert json.loads(said.splitlines()[0]) == {"title": title, "prepared": False}
    assert seen["title"] == title and seen["loaded"] is True
    assert seen["until"] == pytest.approx(time.time() + 30 * 60, abs=60)
    size = {"width": 1920, "height": 1080, "fps": 30.0}
    assert seen["says"] == {"answers": True, "connected": True, **size, "trouble": "", "warning": ""}

    shown = station.loaded()
    assert (shown["video_source_type"], shown["srt_host"]) == ("srt", "srt://192.0.2.1:8555")
    assert shown["video_input_iface"] == "" and shown["grid"]["width"] == 31.0
    order = sender.order("send")
    assert (order["protocol"], order["address"], order["port"], order["fps"]) == ("srt", "192.0.2.1", 8555, 50)

    assert station.files() == before
    assert "The test video was stopped." in said
    assert not (station.runs / "video.json").exists()
    assert sender.told()[-1] == ["end"]
    assert (station.home / ".openfollow-busy").read_text(encoding="utf-8") == ""


@pytest.mark.integration
def test_the_login_of_its_own_source_stays_on_the_station(
    station: Any, show: Callable[..., int], sender: _Sender, capfd: pytest.CaptureFixture[str]
) -> None:
    seen = _once(station, lambda state: state["phase"] == "shown" and state["says"], _stop)
    assert show() == 0
    shown = station.loaded()
    assert shown["rtsp_url"] == "rtsp://192.0.2.1:8554/testbench"
    assert shown["rtsp_user"] == shown["rtsp_password"] == ""
    here = json.dumps([seen, sender.told(), *capfd.readouterr()])
    assert not [value for value in _OWN.values() if value != "rtsp" and value in here]


@pytest.mark.integration
def test_rtp_goes_to_the_station(station: Any, show: Callable[..., int], sender: _Sender) -> None:
    _once(station, lambda state: state["phase"] == "shown", _stop)
    assert show("--protocol=rtp") == 0
    assert (sender.order("send")["address"], sender.order("send")["port"]) == ("192.0.2.2", 5004)


@pytest.mark.integration
def test_it_ends_by_itself(
    station: Any, show: Callable[..., int], video: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    before = station.files()
    monkeypatch.setattr(video, "MINUTES", 0.005)
    monkeypatch.setattr(video.hand, "_take", lambda _station, _minutes: None)
    assert show() == 0
    assert "The test video is over" in capsys.readouterr().out
    assert station.files() == before


@pytest.mark.integration
def test_the_video_is_interrupted(
    station: Any, show: Callable[..., int], command: Callable[..., int], sender: _Sender
) -> None:
    def cut() -> None:
        assert command("video", "cut") == 0
        _once(station, lambda state: bool(state["cut_until"]), _stop)

    _once(station, lambda state: state["phase"] == "shown", cut)
    assert show() == 0
    assert ["cut 5"] in sender.told()
    assert command("video", "cut") == 1


@pytest.mark.integration
@pytest.mark.parametrize("how", ["the sender", "the station", "the stop"])
def test_the_station_gets_its_settings_back_when_something_breaks(
    station: Any, show: Callable[..., int], sender: _Sender, monkeypatch: pytest.MonkeyPatch, capsys: Any, how: str
) -> None:
    before = station.files()
    if how == "the sender":
        sender.how(breaks="send")
        _once(station, lambda state: state["phase"] == "shown", lambda: os.kill(os.getpid(), signal.SIGUSR1))
    elif how == "the station":
        monkeypatch.setattr(station.tool.station, "READY_S", 0.5)
        station.web.stalled = True
        _once(station, lambda state: state["phase"] == "ending", lambda: setattr(station.web, "stalled", False))
    else:
        _once(station, lambda state: state["loaded"], _stop)
    assert show() == (0 if how == "the stop" else 1)
    words = {"the sender": "the network is gone", "the station": "the start of OpenFollow did not happen"}
    assert words.get(how, "") in capsys.readouterr().err
    assert station.files() == before
    assert not (station.runs / "video.json").exists()


@pytest.mark.integration
def test_it_is_known_when_the_station_could_not_get_its_settings_back(
    station: Any, show: Callable[..., int], command: Callable[..., int], capsys: Any
) -> None:
    before = station.files()

    def refuse() -> None:
        (station.home / "refuse-stop").touch()
        _stop()

    _once(station, lambda state: state["phase"] == "shown", refuse)
    assert show() == 1
    assert "the station may still have the video source, run the restore command" in capsys.readouterr().err
    assert json.loads((station.runs / "video.json").read_text(encoding="utf-8"))["loaded"] is True

    # Another one that does not even begin must not make that forgotten.
    station.tool.main.video.missing = lambda: ["a-package"]
    assert show() == 1
    assert "needs these packages to be a video source: a-package" in capsys.readouterr().err
    assert json.loads((station.runs / "video.json").read_text(encoding="utf-8"))["loaded"] is True

    (station.home / "refuse-stop").unlink()
    assert command("restore") == 0
    assert station.files() == before


@pytest.mark.integration
def test_a_station_in_use_is_left_alone(station: Any, show: Callable[..., int], capsys: Any) -> None:
    held = {"id": "gate", "who": "a gate", "since": time.time(), "until": time.time() + 600}
    (station.home / ".openfollow-busy").write_text(json.dumps(held), encoding="utf-8")
    assert show() == 1
    assert "the station is in use: a gate" in capsys.readouterr().err
    assert station.services() == [] and not (station.runs / "video.json").exists()


@pytest.mark.integration
def test_a_stop_while_it_is_prepared_touches_nothing(
    station: Any, show: Callable[..., int], sender: _Sender, video: Any
) -> None:
    sender.how(waits=True)
    _once(station, lambda state: state["done"] == 0.5, _stop)
    assert show() == 0
    assert station.services() == [] and list(video.CLIPS.iterdir()) == []
    assert not (station.runs / "video.json").exists()


@pytest.mark.integration
def test_the_station_says_what_it_makes_of_the_video(station: Any, show: Callable[..., int]) -> None:
    station.web.video = _RECEIVES | {"connected": False, "failure_text": "No video arrives."}
    answers: list[dict[str, Any]] = []

    def warn() -> None:
        station.web.video = _RECEIVES | {"limits": {"text": "Too large."}}
        answers.append(_once(station, lambda state: bool((state["says"] or {}).get("warning")), _stop))

    first = _once(station, lambda state: bool(state["says"]), warn)
    assert show() == 0
    assert (first["says"]["connected"], first["says"]["trouble"]) == (False, "No video arrives.")
    assert (answers[0]["says"]["trouble"], answers[0]["says"]["warning"]) == ("", "Too large.")


@pytest.mark.integration
@pytest.mark.parametrize("says", [{}, {"connected": True, "resolution": None}])
def test_an_openfollow_that_says_it_differently_still_shows_it(
    station: Any, show: Callable[..., int], says: dict[str, Any]
) -> None:
    station.web.video = says
    seen = _once(station, lambda state: bool(state["says"]), _stop)
    assert show() == 0
    assert seen["says"] == {"answers": False}


@pytest.mark.integration
def test_who_looks_whether_it_goes_on_does_not_keep_it_from_beginning(station: Any, show: Callable[..., int]) -> None:
    looking = (station.runs / "video.lock").open("a")
    fcntl.flock(looking, fcntl.LOCK_SH)
    threading.Timer(0.15, looking.close).start()
    _once(station, lambda state: state["phase"] == "shown", _stop)
    assert show() == 0


@pytest.mark.integration
def test_only_one_video_source_at_a_time(station: Any, show: Callable[..., int], capsys: Any) -> None:
    with (station.runs / "video.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert show() == 1
    assert "the test Pi is a video source already" in capsys.readouterr().err
    assert not (station.runs / "video.json").exists()


@pytest.mark.integration
@pytest.mark.parametrize(("phase", "words"), [("shown", "the station shows a test video"), ("preparing", "a run or")])
def test_other_commands_do_not_wait_for_a_video(
    station: Any, command: Callable[..., int], monkeypatch: pytest.MonkeyPatch, capsys: Any, phase: str, words: str
) -> None:
    main = station.tool.main
    monkeypatch.setattr(main, "_ours", lambda _pid: True)
    monkeypatch.setattr(main, "LOCK_S", 60.0 if phase == "shown" else 0.0)
    (station.runs / "video.json").write_text(json.dumps({"pid": 1, "phase": phase}), encoding="utf-8")
    with (station.runs / "running.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert command("testbench") == 4
    assert words in capsys.readouterr().err


@pytest.mark.integration
def test_the_stop_command_ends_a_video(station: Any, show: Callable[..., int], command: Callable[..., int]) -> None:
    before = station.files()
    _once(station, lambda state: state["phase"] == "shown", lambda: command("stop"))  # type: ignore[func-returns-value]
    assert show() == 0
    assert station.files() == before


@pytest.mark.integration
def test_the_missing_command_names_the_packages(
    show: Callable[..., int], command: Callable[..., int], sender: _Sender, capsys: Any
) -> None:
    sender.how(missing=["gstreamer1.0-x"])
    assert command("video", "missing") == 0
    assert json.loads(capsys.readouterr().out) == {"missing": ["gstreamer1.0-x"]}


# -- the program with GStreamer ----------------------------------------------------------


@pytest.fixture
def real(tool: SimpleNamespace) -> Any:
    real_gst()
    sender = importlib.import_module("station_check.sender")
    if missing := sender.missing():
        pytest.skip(f"needs {' '.join(missing)}")
    return sender


def _run(what: str, order: dict[str, Any], **more: Any) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "station_check.sender", what, json.dumps(order)],
        cwd=house._TEST_PI,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        **more,
    )


def _tiny(tmp_path: Path, codec: str, file: Path | None = None) -> dict[str, Any]:
    size = {"picture": "clock", "width": 320, "height": 180, "pixel": "1/1", "fps": 10}
    more = {"file": None if file is None else str(file), "kbit": 300, "frames": 20, "lock": str(tmp_path / "lock")}
    return size | more | {"codec": codec, "clip": str(tmp_path / f"clip.{codec}")}


@pytest.mark.unit
def test_every_package_is_needed_where_there_is_no_gstreamer(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    sender = importlib.import_module("station_check.sender")
    monkeypatch.setitem(sys.modules, "gi", None)
    assert sender.missing() == ["python3-gi", "gir1.2-gst-rtsp-server-1.0", *sender.ELEMENTS]


@pytest.mark.integration
@pytest.mark.parametrize("codec", ["h264", "h265"])
@pytest.mark.parametrize("picture", ["clock", "concert"])
def test_every_second_of_a_clip_can_be_begun_with(
    real: Any, video: Any, tmp_path: Path, codec: str, picture: str
) -> None:
    order = _tiny(tmp_path, codec, video.pictures()[picture].file)
    said = _run("encode", order)
    assert json.loads(said.stdout.read().splitlines()[-1]) == {"done": 20, "ready": True}  # type: ignore[union-attr]
    assert said.wait(10) == 0
    pictures = real.pictures_of(order["clip"], codec)
    assert [number for number, (_, begins) in enumerate(pictures) if begins] == [0, 10]
    assert len(pictures) == 20


@pytest.mark.integration
@pytest.mark.parametrize("codec", ["h264", "h265"])
@pytest.mark.parametrize("size", ["480p-4x3", "576p-16x9"])
def test_a_clip_says_the_shape_of_its_pixels_and_its_circle_is_round(
    real: Any, video: Any, tmp_path: Path, codec: str, size: str
) -> None:
    order = video.Source("circle", size, 25, codec).encoding() | {"clip": str(tmp_path / "clip"), "lock": None}
    said = _run("encode", order | {"frames": 30})
    assert json.loads(said.stdout.read().splitlines()[-1]) == {"done": 30, "ready": True}  # type: ignore[union-attr]
    gst = real._gst()
    line = gst.parse_launch(
        f"filesrc location={order['clip']} ! {codec}parse ! avdec_{codec} ! video/x-raw,format=I420 ! appsink name=end"
    )
    line.set_state(gst.State.PLAYING)
    try:
        sample = line.get_by_name("end").emit("pull-sample")
        caps, data = (
            sample.get_caps().get_structure(0),
            sample.get_buffer().extract_dup(0, sample.get_buffer().get_size()),
        )
    finally:
        line.set_state(gst.State.NULL)
    wanted = video.SIZES[size]
    _, above, below = caps.get_fraction("pixel-aspect-ratio")
    width, height = caps.get_value("width"), caps.get_value("height")
    assert (width, height, Fraction(above, below)) == (wanted.width, wanted.height, wanted.pixel)
    row, column = data[width * (height // 2) :][:width], data[width // 2 : width * height : width]
    wide, high = (sum(value < 120 for value in values) for values in (row, column))
    assert wide * above / below == pytest.approx(high, abs=3)
    assert high == pytest.approx(2 * real.RADIUS * height, abs=3)


@pytest.mark.integration
def test_the_encoder_rests_while_the_station_is_used(real: Any, tmp_path: Path) -> None:
    with (tmp_path / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        encoder = _run("encode", _tiny(tmp_path, "h264"))
        with pytest.raises(subprocess.TimeoutExpired):
            encoder.wait(2)
    assert encoder.wait(20) == 0


@pytest.mark.integration
@pytest.mark.parametrize("what", ["encode", "send"])
def test_the_sender_ends_with_whoever_started_it(real: Any, tmp_path: Path, what: str) -> None:
    order = _tiny(tmp_path, "h264")
    if what == "send":
        assert _run("encode", order).wait(20) == 0
        order |= {"protocol": "srt", "address": "127.0.0.1", "port": _free_port(), "mount": "/testbench"}
    with (tmp_path / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        program = _run(what, order)
        if what == "send":
            assert json.loads(program.stdout.readline()) == {"ready": True}  # type: ignore[union-attr]
        program.stdin.close()  # type: ignore[union-attr]
        program.wait(20)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as free:
        free.bind(("127.0.0.1", 0))
        port: int = free.getsockname()[1]
        return port


@pytest.mark.integration
def test_rtp_is_sent_at_the_rate_of_the_clip_and_can_be_interrupted(real: Any, tmp_path: Path) -> None:
    order = _tiny(tmp_path, "h264")
    assert _run("encode", order).wait(20) == 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(20)
        program = _run("send", order | {"protocol": "rtp", "address": "127.0.0.1", "port": receiver.getsockname()[1]})
        try:
            stamps: list[int] = []
            while len(stamps) < 31:  # longer than the clip, so it begins again meanwhile
                packet = receiver.recv(2000)
                stamp = int.from_bytes(packet[4:8], "big")
                if stamp not in stamps:
                    stamps.append(stamp)
            assert {later - earlier for earlier, later in zip(stamps, stamps[1:], strict=False)} == {9000}  # of 90 kHz
            program.stdin.write("cut 30\n")  # type: ignore[union-attr]
            program.stdin.flush()  # type: ignore[union-attr]
            receiver.settimeout(1)
            with pytest.raises(TimeoutError):
                while True:
                    receiver.recv(2000)
        finally:
            program.stdin.close()  # type: ignore[union-attr]
            assert program.wait(20) == 0


@pytest.mark.integration
def test_what_goes_wrong_is_said_as_an_answer(real: Any, tmp_path: Path) -> None:
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"no picture")
    program = _run("encode", _tiny(tmp_path, "h264", broken))
    assert "error" in json.loads(program.stdout.read().splitlines()[-1])  # type: ignore[union-attr]
    assert program.wait(20) == 1
