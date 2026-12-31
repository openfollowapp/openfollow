# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""How the station checks switch the plugs, and what they object to when the camera loses its power."""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import subprocess
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from tests.test_hw_station_picture import _TEST_PI, HEIGHT, WIDTH, ball, yuyv


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    names = ("agent", "runner", "station", "picture", "plug", "moves", "checks.hud", "checks.video")
    return SimpleNamespace(
        **{name.rpartition(".")[2]: importlib.import_module(f"station_check.{name}") for name in names}
    )


# --------------------------------------------------------------------------- #
# The plugs
# --------------------------------------------------------------------------- #


class _Shelly:
    """What a plug answers. ``fault`` is what is wrong with it."""

    def __init__(self, tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str = "") -> None:
        self.on, self.fault, self.asked, self.now = True, fault, [], 0.0
        self.watts = [6.2, 3.0, 0.4]
        monkeypatch.setattr(tool.plug.urllib.request, "urlopen", self._answer)
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self._sleep)
        monkeypatch.setattr(tool.plug, "time", clock)

    def _sleep(self, seconds: float) -> None:
        self.now += seconds
        if len(self.watts) > 1 and self.fault != "keeps drawing":
            self.watts.pop(0)

    def _answer(self, url: str, timeout: float) -> Any:
        asked = urllib.parse.urlsplit(url)
        self.asked.append((asked.path, dict(urllib.parse.parse_qsl(asked.query))))
        if self.fault == "gone" or (self.fault == "gone once" and len(self.asked) == 1):
            raise OSError("no route")
        if self.fault == "nonsense":
            return io.BytesIO(b"<html>")
        if asked.path.endswith("Switch.Set") and self.fault != "stuck":
            self.on = "on=true" in asked.query
        return io.BytesIO(json.dumps({"output": self.on, "apower": self.watts[0]}).encode())


@pytest.mark.unit
def test_a_cut_brings_its_own_end(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    shelly = _Shelly(tool, monkeypatch)
    plug = tool.plug.Plug("camera", "192.0.2.11")
    plug.cut(5)
    assert shelly.asked[0] == ("/rpc/Switch.Set", {"id": "0", "on": "false", "toggle_after": "5"})
    assert not plug.is_on()
    plug.restore()
    assert plug.is_on()
    assert plug.wait_below(1.0, 5) == 1.0


@pytest.mark.unit
def test_a_lost_answer_of_a_plug_is_asked_for_again(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    shelly = _Shelly(tool, monkeypatch, "gone once")
    tool.plug.Plug("camera", "192.0.2.11").cut(5)
    assert not shelly.on and shelly.asked[0] == shelly.asked[1]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fault", "ask", "reason"),
    [
        ("gone", lambda plug: plug.watts(), "the plug of the camera does not answer"),
        ("nonsense", lambda plug: plug.is_on(), "the plug of the camera does not answer"),
        ("stuck", lambda plug: plug.cut(5), "did not switch off"),
        ("keeps drawing", lambda plug: plug.wait_below(1.0, 5), "the camera still draws 6.2 W after 5 s"),
    ],
)
def test_a_plug_that_fails_is_no_fault_of_openfollow(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str, ask: Any, reason: str
) -> None:
    shelly = _Shelly(tool, monkeypatch, fault)
    with pytest.raises(tool.station.RigError, match=reason):
        ask(tool.plug.Plug("camera", "192.0.2.11"))
    assert shelly.now <= 6


@pytest.mark.unit
def test_the_plugs_are_named_in_a_file_of_the_test_pi(tool: SimpleNamespace, tmp_path: Path) -> None:
    path = tmp_path / "station-check.toml"
    assert tool.plug.load_plugs(path) == {}
    path.write_text('[plugs]\ncamera = "192.0.2.11"\n', encoding="utf-8")
    assert [plug.name for plug in tool.plug.load_plugs(path).values()] == ["camera"]
    for text, reason in (("[plugs", "cannot be read"), ('[plugs]\nkettle = "192.0.2.12"\n', "no such plug: kettle")):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError, match=reason):
            tool.plug.load_plugs(path)


# --------------------------------------------------------------------------- #
# The camera
# --------------------------------------------------------------------------- #


class _House:
    """A station with a camera behind a plug, on a clock of its own. ``fault`` is what is wrong with it."""

    def __init__(self, tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str = "") -> None:
        self.tool, self.fault, self.now = tool, fault, 100.0
        self.off_from, self.off_until, self.started, self.pushed = 1e9, 1e9, 0.0, False
        self.place_ = {1: [0.0, 0.0, 1.6], 2: [0.0, 0.0, 1.6]}
        self._motion: Any = None
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.sleep)
        for module in (tool.video, tool.moves):
            monkeypatch.setattr(module, "time", clock)
        rig = tool.runner.Rig(card=self, camera_plug=self)
        self.context = tool.runner.Context(self, {1: self}, rig)

    # -- the plug

    def cut(self, seconds: float) -> None:
        self.off_from, self.off_until = self.now, self.now + seconds

    def restore(self) -> None:
        self.off_until = min(self.off_until, self.now)

    def is_on(self) -> bool:
        return not self.off_from <= self.now < self.off_until

    # -- the station

    def call(self, op: str, timeout: float) -> float | None:
        assert op == "camera_light"
        return {"a dark room": 3.0, "a silent camera": None}.get(self.fault, 90.0)

    def get(self, path: str) -> dict[str, Any]:
        assert path == "/api/recording"
        return {"state": "recording" if self.fault == "someone records" else "idle"}

    def _video(self) -> bool:
        lost = self.off_from + (60 if self.fault == "the loss is reported late" else 4)
        back = self.off_until + (500 if self.fault == "the camera stays lost" else 15)
        return not lost <= self.now < back

    def _menu(self) -> bool:
        late = self.fault == "the settings stay closed"
        return self.started > self.off_from and self.now > self.started + 5 and not self._video() and not late

    def stats(self) -> dict[str, Any]:
        reason = "lost" if self.fault == "a failure is reported" else ""
        size = 0 if self.fault == "the video has no size" else 1920
        video = {"connected": self._video(), "phase": "decoding", "failure_text": reason, "source_fps": 30.0}
        return {"video": video | {"resolution": {"width": size}}}

    def wait_until(self, what: str, true: Any, seconds: float) -> None:
        end = self.now + seconds
        while not true():
            if self.now >= end:
                raise self.tool.station.StationError(f"{what} did not happen within {seconds:.0f} s")
            self.sleep(0.1)

    def restart(self) -> None:
        self.started = self.now

    def place(self, places: dict[int, Any]) -> None:
        self.place_ |= {marker: list(place) for marker, place in places.items()}

    def position(self, marker: int) -> tuple[float, ...]:
        return tuple(self.place_[marker])

    def project(self, *places: Any) -> list[tuple[float, float]]:
        return [(960.0 - 90 * x, 700.0 - 60 * y - 80 * z) for x, y, z in places]

    @contextlib.contextmanager
    def track(self, *markers: int) -> Iterator[Any]:
        self._motion = self.tool.station.Motion()
        self._motion.samples = {marker: [(self.now, *self.place_[marker])] for marker in markers}
        yield self._motion
        self._motion = None

    # -- the 3D Mouse

    def do(self, command: str) -> None:
        stuck = self.fault == "the marker does not follow" and not self._video()
        self.pushed = command != "release" and not stuck and not self._menu()

    def sleep(self, seconds: float) -> None:
        for _ in range(round(seconds / 0.02)):
            self.now += 0.02
            self.place_[1][0] += 0.04 * self.pushed
            for marker, samples in (self._motion.samples if self._motion else {}).items():
                samples.append((self.now, *self.place_[marker]))

    # -- the capture card

    def next(self) -> Any:
        image = np.full((HEIGHT, WIDTH, 3), 90, dtype=np.uint8)
        lost = not self._video()
        if (
            (lost and (self.started > self.off_from or self.fault == "the picture is gone"))
            or (not lost and self.off_until < self.now and self.fault == "the picture stays black")
            or self.fault in ("a dark room", "a silent camera")
        ):
            image[:] = 0
        if lost and not self.started > self.off_from and self.fault != "nothing says so":
            image[440:640, 660:1260] = 30
        if self._menu():
            image[340:400, 540:1380] = (92, 18, 22)
        elif self.fault != "no marker on HDMI":
            ball(image, *self.project(self.place_[1])[0], (255, 255, 0), 16)
        return self.tool.picture.Picture(yuyv(image))


_CHECKS = {
    "camera": lambda tool, ctx: tool.video.camera(ctx),
    "outage": lambda tool, ctx: tool.video.outage(ctx, 60),
    "short": lambda tool, ctx: tool.video.outage(ctx, 5),
    "absent": lambda tool, ctx: tool.video.absent_at_start(ctx),
}


@pytest.mark.unit
@pytest.mark.parametrize("name", list(_CHECKS))
def test_a_station_that_gets_over_the_loss_passes(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    house = _House(tool, monkeypatch)
    _CHECKS[name](tool, house.context)
    assert house.context.values and house.is_on()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "fault", "reason"),
    [
        ("camera", "a failure is reported", "the video is decoding: lost"),
        ("camera", "the video has no size", "the video has no size"),
        ("outage", "the loss is reported late", "the report of the lost video did not happen"),
        ("outage", "the picture is gone", "without video 100% of the picture changed"),
        ("outage", "nothing says so", "nothing on HDMI says that the video is lost"),
        ("outage", "the marker does not follow", "without video: marker 1 moved at 0.00 m/s"),
        ("outage", "no marker on HDMI", "without video: marker 1 is not on HDMI"),
        ("outage", "the camera stays lost", "the video of the camera did not happen"),
        ("outage", "the picture stays black", "with video again 100% of the picture"),
        ("absent", "the settings stay closed", "the settings did not open with the error"),
        ("absent", "the camera stays lost", "the video of the camera did not happen"),
        ("absent", "the picture stays black", "shows no picture of the camera"),
    ],
)
def test_a_camera_check_finds(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, fault: str, reason: str
) -> None:
    house = _House(tool, monkeypatch, fault)
    with pytest.raises(tool.station.CheckFailed, match=reason):
        _CHECKS[name](tool, house.context)


@pytest.mark.unit
@pytest.mark.parametrize("name", ["short", "absent"])
def test_a_camera_someone_records_keeps_its_power(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    house = _House(tool, monkeypatch, "someone records")
    with pytest.raises(tool.station.RigError, match="the station is recording"):
        _CHECKS[name](tool, house.context)
    assert house.is_on()


@pytest.mark.unit
@pytest.mark.parametrize("name", ["camera", "absent"])
@pytest.mark.parametrize("fault", ["a dark room", "a silent camera"])
def test_a_camera_in_the_dark_says_nothing_about_openfollow(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, fault: str
) -> None:
    house = _House(tool, monkeypatch, fault)
    with pytest.raises(tool.station.RigError, match="light what it looks at"):
        _CHECKS[name](tool, house.context)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("answer", "status", "light"), [("91.5\n", 0, 91.5), ("0.0\n", 0, 0.0), ("\n", 0, None), ("91.5\n", 1, None)]
)
def test_the_light_of_the_camera_is_told_without_its_password_in_the_process_list(
    tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, status: int, light: Any
) -> None:
    asked = []

    def run(command: list[str], **options: Any) -> Any:
        asked.append((command, options))
        return subprocess.CompletedProcess(command, status, stdout=answer)

    agent = tool.agent.Agent(tmp_path)
    monkeypatch.setattr(tool.agent.subprocess, "run", run)
    settings = (
        'video_source_type = "rtsp"\nrtsp_url = "rtsp://192.0.2.7/main"\nrtsp_user = ""\nrtsp_password = "secret"\n'
    )
    agent.config.write_text(settings, encoding="utf-8")
    assert agent.op_camera_light() == light
    ((command, options),) = asked
    assert "secret" not in " ".join(command)
    assert json.loads(options["input"]) == {"location": "rtsp://192.0.2.7/main", "user-pw": "secret"}

    agent.config.write_text('video_source_type = "ndi"\n', encoding="utf-8")
    assert agent.op_camera_light() is None and len(asked) == 1
