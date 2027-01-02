# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The test Pi as the station's video source, ordered from the service of the OpenFollow Testbench."""

from __future__ import annotations

import json
import os
import signal
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests._testbench import ALL_THERE, Browser, Rig, Seen, load, running
from tests.test_hw_testbench_hand import _CIRCLE, _use, _wait

_RECEIVES = {
    "answers": True,
    "connected": True,
    "width": 1920,
    "height": 1080,
    "fps": 29.9,
    "trouble": "",
    "warning": "",
}
_BUSY = "the station shows a test video, Clock over RTSP; end it first"


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    return load(monkeypatch)


@pytest.fixture
def rig(tmp_path: Path, tool: SimpleNamespace) -> Iterator[Rig]:
    with running(tmp_path, tool) as rig:
        rig.how(testbench=ALL_THERE, station=_RECEIVES)
        rig.held.touch()
        yield rig
        rig.encoding.unlink(missing_ok=True)
        rig.held.unlink(missing_ok=True)
        _wait(lambda: rig.jobs.video() is None)


@pytest.fixture
def person(rig: Rig) -> Browser:
    browser = Browser(rig)
    assert browser.sign_in() == 303
    return browser


def _going(rig: Rig, phase: str = "shown") -> dict[str, Any]:
    def there() -> dict[str, Any] | None:
        going = rig.service.video_going()
        return going if going is not None and going["phase"] == phase else None

    found: dict[str, Any] = _wait(there)
    return found


def _gone(rig: Rig) -> None:
    _wait(lambda: rig.ask("GET", "/video")[1]["going"] is None)


# -- API and MCP -------------------------------------------------------------------------


@pytest.mark.integration
def test_a_test_video_from_the_list_to_its_end(rig: Rig) -> None:
    listed = rig.ask("GET", "/video")[1]
    assert {"720p", "1080p", "2160p", "1080p-4x3", "576p-16x9"} <= set(listed["choices"]["size"])
    assert listed["choices"]["fps"] == [25, 30, 50, 60]
    assert {"clock", "concert"} <= set(listed["choices"]["picture"])
    assert (listed["missing"], listed["going"], listed["trouble"]) == ([], None, "")

    rig.encoding.touch()
    asked = {"picture": "concert", "size": "2160p", "fps": 60, "codec": "h265", "protocol": "srt"}
    assert rig.ask("POST", "/video", asked) == (200, {"title": "Clock over SRT", "prepared": False})
    assert rig.calls()[-1] == ["video", "show", *(f"--{name}={value}" for name, value in asked.items())]
    going = rig.ask("GET", "/video")[1]["going"]
    assert going == {"kind": "video", "phase": "preparing", "title": "Clock over SRT", "done": 0.5} | asked | {
        "left_s": None,
        "cut_left_s": None,
        "says": None,
    }

    rig.encoding.unlink()
    shown = _going(rig)
    assert shown["left_s"] == pytest.approx(1800, abs=30) and shown["says"] == _RECEIVES
    assert rig.ask("GET", "/testbench")[1]["in_use"]["title"] == "Clock over SRT"
    assert rig.ask("POST", "/video/cut") == (200, {"cut_s": 5})
    _wait(lambda: rig.ask("GET", "/video")[1]["going"]["cut_left_s"])
    assert rig.ask("DELETE", "/video") == (200, {"ends": "Clock over SRT"})
    _gone(rig)
    assert rig.ask("DELETE", "/video")[1]["error"] == "no test video goes on"
    assert rig.ask("POST", "/video/cut")[1]["error"] == "the station shows no test video"
    assert rig.service.video_trouble == ""


@pytest.mark.integration
def test_an_assistant_shows_a_test_video(rig: Rig) -> None:
    assert _use(rig, "show_video_source", protocol="rtp") == (False, {"title": "Clock over RTP", "prepared": False})
    assert _going(rig)["codec"] == "h264"  # what was not said is as usual
    assert _use(rig, "cut_video_source") == (False, {"cut_s": 5})
    assert _use(rig, "get_video_source")[1]["going"]["protocol"] == "rtp"
    assert _use(rig, "stop_video_source") == (False, {"ends": "Clock over RTP"})
    _gone(rig)
    failed, said = _use(rig, "show_video_source", fps=29)
    assert failed and "fps" in said


@pytest.mark.integration
@pytest.mark.parametrize(
    ("order", "error"),
    [
        ({"size": "4320p"}, "no such size: '4320p'; there are 720p, 1080p, 2160p"),
        ({"fps": "30"}, "no such fps: '30'"),
        ({"fps": True}, "no such fps: True"),
        ({"codec": None}, "no such codec: None"),
        ({"protocol": ["rtsp"]}, "no such protocol"),
        ({"picture": "internal show"}, "no such picture"),
        ({"minutes": 90}, "no such field: minutes"),
    ],
)
def test_an_order_that_makes_no_sense(rig: Rig, order: dict[str, Any], error: str) -> None:
    status, said = rig.ask("POST", "/video", order)
    assert status == 400 and said["error"].startswith(error)
    assert not (rig.checks / "calls").exists()


@pytest.mark.integration
def test_nothing_else_is_done_by_hand_meanwhile(rig: Rig) -> None:
    rig.ask("POST", "/video", {})
    _going(rig)
    for path, order in (
        ("/plugs/camera", {"on": False}),
        ("/picos/2", {"commands": ["status"]}),
        ("/picos/2/movement", _CIRCLE),
        ("/restart", {}),
        ("/video", {}),
    ):
        status, said = rig.ask("POST", path, order)
        assert (status, said["error"]) == (409, _BUSY), path
    assert len(rig.calls()) == 1


@pytest.mark.integration
def test_everything_goes_on_while_it_is_prepared(rig: Rig) -> None:
    rig.encoding.touch()
    rig.ask("POST", "/video", {})
    assert rig.ask("POST", "/plugs/camera", {"on": True})[0] == 200
    assert "in_use" not in rig.ask("GET", "/testbench")[1]
    assert rig.ask("POST", "/video", {})[1]["error"].startswith("a test video is being prepared, Clock over RTSP")
    number = rig.order()
    rig.until(number, "running")
    rig.how(exit=4, says="a run or a movement run is going on already; end it with stop")
    for path, order in (("/plugs/camera", {"on": True}), ("/picos/1/movement", _CIRCLE), ("/video", {})):
        assert f"order {number} of laptop goes on" in rig.ask("POST", path, order)[1]["error"]
    rig.held.unlink()
    rig.until(number, "finished")


@pytest.mark.integration
def test_it_is_not_shown_during_a_run_or_a_movement_run(rig: Rig) -> None:
    rig.ask("POST", "/picos/1/movement", _CIRCLE)
    assert "a movement run goes on" in rig.ask("POST", "/video", {})[1]["error"]
    rig.ask("DELETE", "/movement")
    number = rig.order()
    rig.until(number, "running")
    assert f"order {number} of laptop goes on" in rig.ask("POST", "/video", {})[1]["error"]
    rig.held.unlink()
    rig.until(number, "finished")


@pytest.mark.integration
def test_a_run_waits_until_it_is_over(rig: Rig) -> None:
    rig.ask("POST", "/video", {})
    _going(rig)
    number = rig.order()
    rig.jobs.tick()
    waiting = rig.ask("GET", f"/runs/{number}")[1]
    assert (waiting["state"], waiting["waits_for"]) == ("waiting", "the end of the test video")
    rig.held.unlink()
    rig.until(number, "finished")


@pytest.mark.integration
def test_why_it_broke_off_is_said(rig: Rig) -> None:
    rig.how(breaks=True)
    rig.ask("POST", "/video", {})
    _wait(lambda: rig.service.video_trouble)
    assert rig.ask("GET", "/video")[1]["trouble"] == "the station is in use: a gate"
    rig.how(exit=1, says="the test Pi needs these packages to be a video source: gstreamer1.0-x", missing=["x"])
    status, said = rig.ask("POST", "/video", {})
    assert status == 409 and said["error"].endswith("gstreamer1.0-x")
    assert rig.ask("GET", "/video")[1]["missing"] == ["x"]


# -- its own settings afterwards -----------------------------------------------------------


@pytest.mark.integration
def test_it_outlives_the_service(rig: Rig) -> None:
    rig.ask("POST", "/video", {})
    _going(rig)
    rig.stop()
    rig.start()
    rig.jobs.tick()
    assert rig.jobs.all() == [] and _going(rig)["title"] == "Clock over RTSP"
    assert rig.ask("DELETE", "/video")[0] == 200
    _gone(rig)


@pytest.mark.integration
@pytest.mark.parametrize("again", [False, True])
def test_the_station_gets_its_settings_back_after_one_that_died(rig: Rig, again: bool) -> None:
    rig.ask("POST", "/video", {})
    _going(rig)
    if again:  # the service comes back to it only afterwards, as after a power cut of the test Pi
        rig.stop()
    os.kill(rig.jobs.video()["pid"], signal.SIGKILL)
    _wait(lambda: rig.jobs.video() is None)
    if again:
        rig.start()
    rig.how(restore=1)
    rig.held.unlink()
    rig.jobs.tick()
    (job,) = rig.jobs.all()
    assert (job["kind"], job["by"]) == ("restore", "the service")
    _wait(lambda: rig.jobs.tick() or rig.jobs.all()[0]["not_before"])  # type: ignore[func-returns-value]
    assert (rig.runs / "video.json").exists()
    rig.how()
    rig.later = 120.0
    rig.until(job["id"], "finished")
    assert not (rig.runs / "video.json").exists()
    rig.jobs.tick()
    assert len(rig.jobs.all()) == 1


@pytest.mark.integration
@pytest.mark.parametrize("left", ["", "[]", "{}", '{"loaded": false, "phase": "shown", "pid": 1}'])
def test_a_file_that_says_nothing_is_no_video(rig: Rig, left: str) -> None:
    (rig.runs / "video.json").write_text(left, encoding="utf-8")
    rig.jobs.tick()
    assert rig.jobs.all() == [] and rig.ask("GET", "/video")[1]["going"] is None


# -- the page By hand ----------------------------------------------------------------------

_CHOSEN = {
    "video-picture": "clock",
    "video-size": "1080p",
    "video-fps": "50",
    "video-codec": "h265",
    "video-protocol": "srt",
}


def _press(person: Browser, what: str) -> Seen:
    status, text = person.ask("POST", f"/hand/video/{what}", _CHOSEN, HX_Request="true")
    assert status == 200
    return Seen(text)


def _ids(seen: Seen) -> set[str | None]:
    return {button.get("id") for button in seen.all("button") if "disabled" not in button}


@pytest.mark.integration
def test_the_page_shows_a_test_video(rig: Rig, person: Browser) -> None:
    page = person.see("/hand")
    chosen = {each["name"] for each in page.all("select")}
    assert chosen == {*_CHOSEN, "device-1", "device-2"}
    assert "3840 × 2160, too large for OpenFollow" in page.text and "60 fps, too many for OpenFollow" in page.text
    rig.encoding.touch()
    assert "Is prepared, 50%." in _press(person, "show").text
    asked = [f"--{name.removeprefix('video-')}={value}" for name, value in _CHOSEN.items()]
    assert ["video", "show", *asked] in rig.calls()
    assert "play-1-mouse3d-circle" in _ids(person.see("/hand/state"))

    rig.encoding.unlink()
    _going(rig)
    shown = person.see("/hand/state")
    assert "The station shows it for 30 min at most" in shown.text
    assert "The station receives 1920 × 1080, 29.9 fps." in shown.text
    assert {"video-cut", "video-end"} <= _ids(shown)
    assert "play-1-mouse3d-circle" not in _ids(shown) and all("disabled" in each for each in shown.all("fieldset"))
    assert "The station shows a test video: Clock over SRT." in person.see("/status").text
    _press(person, "cut")
    _wait(lambda: "It is interrupted." in person.see("/hand/state").text)
    _press(person, "end")
    _wait(lambda: "video-show" in _ids(person.see("/hand/state")))


@pytest.mark.integration
@pytest.mark.parametrize(
    ("says", "words"),
    [
        ({"answers": False}, "The station does not answer."),
        (_RECEIVES | {"connected": False, "trouble": "No video arrives."}, "has no video. No video arrives."),
        (_RECEIVES | {"connected": False}, "The station waits for the video."),
        (_RECEIVES | {"warning": "Over <Full HD>."}, "The station warns. Over <Full HD>."),
    ],
)
def test_the_page_says_what_the_station_makes_of_it(
    rig: Rig, person: Browser, says: dict[str, Any], words: str
) -> None:
    rig.how(testbench=ALL_THERE, station=says)
    _press(person, "show")
    _going(rig)
    assert words in person.see("/hand/state").text


@pytest.mark.integration
def test_the_page_says_what_is_missing(rig: Rig, person: Browser) -> None:
    rig.how(testbench=ALL_THERE | {"video_source": {"missing": ["gstreamer1.0-x", "python3-gi"]}})
    person.until("packages missing")
    seen = person.see("/hand")
    assert "sudo apt install --no-install-recommends gstreamer1.0-x python3-gi" in seen.text
    ids = _ids(seen)
    assert "video-show" not in ids and "play-1-mouse3d-circle" in ids


@pytest.mark.integration
def test_the_page_says_why_it_broke_off(rig: Rig, person: Browser) -> None:
    rig.how(testbench=ALL_THERE, breaks=True)
    _press(person, "show")
    _wait(lambda: rig.service.video_trouble)
    seen = person.see("/hand/state")
    assert "The test video broke off. The station is in use: a gate." in seen.text and "video-show" in _ids(seen)


@pytest.mark.unit
def test_everything_the_page_offers_can_be_ordered(tool: SimpleNamespace, rig: Rig, person: Browser) -> None:
    offered = person.see("/hand").all("option")
    assert {"clock", "concert", "2160p", "60", "h265", "rtp"} <= {option["value"] for option in offered}
    asked = tool.video_card.order(lambda name: _CHOSEN[name])
    assert json.loads(json.dumps(asked)) == {
        "picture": "clock",
        "size": "1080p",
        "fps": 50,
        "codec": "h265",
        "protocol": "srt",
    }
