# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""How the station checks read the capture card, and what they object to in its pictures."""

from __future__ import annotations

import importlib
import math
import os
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from tests._station_screen import HEIGHT, WIDTH, ball, ppm, stage, yuyv

_TEST_PI = Path(__file__).resolve().parents[1] / "scripts" / "hw_validation" / "test_pi"


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    names = ("registry", "runner", "station", "picture", "capture", "checks.hud")
    return SimpleNamespace(
        **{name.rpartition(".")[2]: importlib.import_module(f"station_check.{name}") for name in names}
    )


# --------------------------------------------------------------------------- #
# Pictures
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_the_blocks_of_the_card_and_of_a_screenshot_agree(tool: SimpleNamespace) -> None:
    image = stage()
    seen, drawn = tool.picture.Picture(yuyv(image)).blocks(), tool.picture.ppm_blocks(ppm(image))
    assert len(seen) == len(drawn) == 96 * 54
    for there, here in zip(seen, drawn, strict=True):
        assert there == pytest.approx(here, abs=1.0)
    assert drawn[0] == pytest.approx((92.5, 101.0, 222.1), abs=0.2)


@pytest.mark.unit
@pytest.mark.parametrize(
    "data", [b"", b"P6\n1280 720\n255\n" + bytes(1280 * 720 * 3), b"P6\n1920 1080\n255\n" + bytes(9)]
)
def test_a_screenshot_of_another_size_is_refused(tool: SimpleNamespace, data: bytes) -> None:
    with pytest.raises(ValueError, match="not a PPM picture of 1920 x 1080"):
        tool.picture.ppm_blocks(data)


@pytest.mark.unit
def test_a_saved_picture_has_the_colours_of_the_card(tool: SimpleNamespace, tmp_path: Path) -> None:
    cv2 = pytest.importorskip("cv2")
    image = stage()
    path = tmp_path / "picture.png"
    path.write_bytes(tool.picture.Picture(yuyv(image)).png())
    saved = cv2.imread(str(path))[:, :, ::-1]
    assert saved.shape == image.shape
    assert np.abs(saved.astype(int) - image).max() <= 10  # with the black of the card


@pytest.mark.unit
def test_only_pixels_inside_the_box_that_changed_enough_count(tool: SimpleNamespace) -> None:
    before, after = np.full((HEIGHT, WIDTH, 3), 100, dtype=np.uint8), np.full((HEIGHT, WIDTH, 3), 100, dtype=np.uint8)
    after[10:12, 1910:1914] = 160
    after[10:12, 1915] = 110
    after[40, 1911] = 255
    after[1070:, 1912:] = 255  # rows above the picture are not its last ones
    pictures = [tool.picture.Picture(yuyv(image)) for image in (before, after)]
    pixels = tool.picture.changed(*pictures, (1912, -5, 2000, 30), 40)
    assert pixels == [(1912, 10), (1913, 10), (1912, 11), (1913, 11)]
    assert tool.picture.centre(pixels) == (1912.5, 10.5)


@pytest.mark.unit
@pytest.mark.parametrize("colour", [(100, 71, 250), (200, 49, 100)], ids=["bluer", "redder"])
def test_a_pixel_as_bright_as_before_in_another_colour_counts(
    tool: SimpleNamespace, colour: tuple[int, int, int]
) -> None:
    before, after = np.full((HEIGHT, WIDTH, 3), 100, dtype=np.uint8), np.full((HEIGHT, WIDTH, 3), 100, dtype=np.uint8)
    after[20, 100:104] = colour
    pictures = [tool.picture.Picture(yuyv(image)) for image in (before, after)]
    assert tool.picture.changed(*pictures, (91, 10, 131, 30), 40) == [(x, 20) for x in range(100, 104)]


# --------------------------------------------------------------------------- #
# The card
# --------------------------------------------------------------------------- #


@pytest.fixture
def card(tool: SimpleNamespace, tmp_path: Path) -> Iterator[Any]:
    """A card that hands on the pictures in the file it is given, then waits."""
    cards = []

    def start(*pictures: bytes, magic: bytes = b"rdhV", fluent: tuple[bytes, ...] = ()) -> Any:
        script = (
            "import sys,time; o=sys.stdout; o.buffer.write(open(sys.argv[1],'rb').read()); o.flush(); time.sleep(60)"
        )
        commands = []
        for name, each in (("stream", pictures), ("fluent", fluent)):
            stream = tmp_path / name
            stream.write_bytes(b"".join(magic + struct.pack("!I", len(data)) + data for data in each))
            commands.append([sys.executable, "-c", script, str(stream)])
        cards.append(tool.capture.Capture(*commands))
        return cards[-1]

    yield start
    for each in cards:
        each.close()


def _wait(true: Any) -> None:
    deadline = time.monotonic() + 30
    while not true() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert true()


@pytest.mark.integration
def test_the_newest_whole_picture_is_kept(tool: SimpleNamespace, card: Any, tmp_path: Path) -> None:
    old, new, part = (
        bytes([level]) * size for level, size in ((10, WIDTH * HEIGHT * 2), (90, WIDTH * HEIGHT * 2), (200, 5000))
    )
    opened = card(old, new, part)
    _wait(lambda: (picture := opened.newest()) is not None and picture.data == new)
    assert opened.save(tmp_path / "picture.png")
    assert (tmp_path / "picture.png").read_bytes().startswith(b"\x89PNG")


@pytest.mark.integration
def test_what_is_no_picture_ends_the_reading(card: Any) -> None:
    opened = card(bytes(WIDTH * HEIGHT * 2), magic=b"what")
    opened._thread.join(30)
    assert not opened._thread.is_alive() and opened.newest() is None


@pytest.mark.integration
@pytest.mark.parametrize("fails", [False, True])
def test_the_fluent_pictures_come_between_the_others(
    tool: SimpleNamespace, card: Any, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    monkeypatch.setattr(tool.capture, "LOGO_S", 0.0)
    monkeypatch.setattr(tool.capture, "CLOSED_S", 0.0)
    whole = bytes(WIDTH * HEIGHT * 2)
    opened = card(whole, fluent=(b"one", b"one", b"other"))
    seen: list[Any] = []

    def during() -> None:
        opened._newest = None
        _wait(lambda: opened._process.poll() is None)
        time.sleep(0.5)
        if fails:
            raise tool.station.CheckFailed("the check")

    if fails:
        with pytest.raises(tool.station.CheckFailed, match="the check"):
            opened.fluent(during)
    else:
        seen = opened.fluent(during)
        assert len(seen) == 3 and seen[0][0] <= seen[2][0]
        assert seen[0][1] == seen[1][1] != seen[2][1]
    _wait(lambda: (picture := opened.newest()) is not None and picture.data == whole)


@pytest.mark.unit
def test_an_old_picture_is_not_what_the_station_shows(
    tool: SimpleNamespace, card: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = card()
    opened._newest = tool.picture.Picture(b"", time.monotonic())
    assert opened.next(wait_s=0.01) is None
    opened._newest = tool.picture.Picture(b"", time.monotonic() + 60)
    assert opened.next(wait_s=0.01) is opened._newest
    opened._newest = tool.picture.Picture(b"", time.monotonic() - 60)
    assert opened.newest() is None
    assert not opened.save(tmp_path / "picture.png") and not (tmp_path / "picture.png").exists()


# --------------------------------------------------------------------------- #
# The checks
# --------------------------------------------------------------------------- #


class _Screen:
    """A station whose picture the card sees. ``fault`` is what is wrong with it."""

    def __init__(self, tool: SimpleNamespace, fault: str = "") -> None:
        self.tool, self.fault = tool, fault
        self.places: dict[int, Any] = {}
        self.context = tool.runner.Context(self, {}, tool.runner.Rig(card=self))

    def place(self, places: dict[int, Any]) -> None:
        self.places |= places

    def project(self, *places: Any) -> list[tuple[float, float]]:
        return [(960.3 - 90 * x, 700.6 - 60 * y - 80 * z) for x, y, z in places]

    def _draw(self) -> Any:
        image = stage()
        for marker, place in self.places.items():
            x, y = self.project(place)[0]
            if self.fault == "a marker is missing" and marker == 2:
                continue
            if self.fault == "four pixels off":
                x += 4
            if self.fault == "markers do not move":
                x, y = 960, 540
            radius = 3 if self.fault == "markers are dots" else 14
            ball(image, x, y, {1: (255, 255, 0), 2: (0, 40, 0)}[marker], radius)
        return image

    def next(self) -> Any:
        image = self._draw()
        if self.fault == "a strip is black":
            image[:, 960:980] = 0
        if self.fault == "colours are swapped":
            image = image[:, :, ::-1]
        image[10:30, 1700:1800] = 255  # the load of the station, which changes
        return self.tool.picture.Picture(yuyv(image)) if self.fault != "no picture" else None

    def screenshot(self) -> Any:
        image = np.full((HEIGHT, WIDTH, 3), 90, dtype=np.uint8) if self.fault == "nothing is drawn" else self._draw()
        return self.tool.picture.ppm_blocks(ppm(image))


@pytest.mark.unit
def test_the_picture_checks_pass_a_station_that_shows_what_it_draws(tool: SimpleNamespace) -> None:
    for check in (tool.hud.picture, tool.hud.markers):
        screen = _Screen(tool)
        check(screen.context)
        assert screen.context.values


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "fault", "reason"),
    [
        ("picture", "a strip is black", "of the picture on HDMI differ"),
        ("picture", "colours are swapped", "of the picture on HDMI differ"),
        ("picture", "nothing is drawn", "draws an even area"),
        ("markers", "a marker is missing", "marker 2 at .* is not on HDMI"),
        ("markers", "markers are dots", "is not on HDMI"),
        ("markers", "four pixels off", "is on HDMI at"),
        ("markers", "markers do not move", "is not on HDMI"),
    ],
)
def test_a_picture_check_finds(tool: SimpleNamespace, name: str, fault: str, reason: str) -> None:
    with pytest.raises(tool.station.CheckFailed, match=reason):
        getattr(tool.hud, name)(_Screen(tool, fault).context)


class _Film:
    """A card that hands on 60 pictures a second of a marker that ``Pico 1`` moves, on a clock of its own."""

    def __init__(self, tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, shown: Any, *, rate: int = 60) -> None:
        self.now, self.pushed, self._shown, self._rate = 100.0, False, shown, rate
        self._pushes: list[tuple[float, bool]] = []
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self._sleep)
        monkeypatch.setattr(tool.hud, "time", clock)
        self.context = tool.runner.Context(None, {1: self}, tool.runner.Rig(card=self))

    def _sleep(self, seconds: float) -> None:
        self.now += seconds

    def do(self, command: str) -> None:
        self._pushes.append((self.now, command != "release"))

    def fluent(self, during: Any) -> list[tuple[float, bytes]]:
        begun = self.now
        during()
        seen, place, step = [], 0, 0
        for number in range(int((self.now - begun) * self._rate)):
            at = begun + number / self._rate
            if [moves for when, moves in self._pushes if when <= at][-1:] == [True]:
                step += 1
                if self._shown(step):
                    place += 1
            seen.append((at, b"%d" % place))
        return seen


@pytest.mark.unit
@pytest.mark.parametrize("shown", [lambda step: True, lambda step: step % 4 != 0], ids=["every", "three of four"])
def test_an_even_movement_passes(tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, shown: Any) -> None:
    film = _Film(tool, monkeypatch, shown)
    tool.hud.evenness(film.context)
    assert film.context.values["longest_repeat"] <= 1


@pytest.mark.unit
@pytest.mark.parametrize(
    ("shown", "reason"),
    [
        (lambda step: step % 200 > 3, "stood still for 5 refreshes"),
        (lambda step: step % 2, "only 4. pictures of a movement"),
        (lambda step: step % 9 not in (0, 1, 3, 5), "4.% of the refreshes showed no new picture"),
        (lambda step: False, "only 0 pictures of a movement"),
    ],
    ids=["a hang", "half the pictures", "stutter", "nothing moves"],
)
def test_an_uneven_movement_is_found(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, shown: Any, reason: str
) -> None:
    with pytest.raises(tool.station.CheckFailed, match=reason):
        tool.hud.evenness(_Film(tool, monkeypatch, shown).context)


@pytest.mark.unit
def test_a_card_that_loses_pictures_is_no_fault_of_openfollow(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(tool.station.RigError, match="the capture card delivers"):
        tool.hud.evenness(_Film(tool, monkeypatch, lambda step: True, rate=30).context)


@pytest.mark.unit
def test_a_card_without_a_picture_is_no_fault_of_openfollow(tool: SimpleNamespace) -> None:
    with pytest.raises(tool.station.RigError, match="delivers no picture"):
        _Screen(tool, "no picture").context.picture()
    with pytest.raises(tool.station.RigError, match="there is no capture card"):
        tool.runner.Context(None, {}).picture()


# --------------------------------------------------------------------------- #
# What HDMI shows during a run
# --------------------------------------------------------------------------- #


@pytest.fixture
def live(tool: SimpleNamespace) -> Any:
    return importlib.import_module("station_check.live")


def _soon(there: Callable[[], Any]) -> Any:
    deadline = time.monotonic() + 10
    while not (found := there()):
        assert time.monotonic() < deadline
        time.sleep(0.005)
    return found


@pytest.mark.unit
def test_a_small_picture_for_the_web_interface(tool: SimpleNamespace, tmp_path: Path) -> None:
    cv2 = pytest.importorskip("cv2")
    image = stage()
    (tmp_path / "small.png").write_bytes(tool.picture.Picture(yuyv(image)).small_png())
    saved = cv2.imread(str(tmp_path / "small.png"))[:, :, ::-1]
    assert saved.shape == (HEIGHT // 2, WIDTH // 2, 3)
    assert np.abs(saved[100].astype(int) - image[200, ::2]).max() <= 10


@pytest.mark.unit
def test_a_run_shows_its_pictures_while_somebody_looks(live: Any, tool: SimpleNamespace, tmp_path: Path) -> None:
    newest = tool.picture.Picture(yuyv(stage()), math.inf)
    asked: list[int] = []
    taken = threading.Event()

    def take() -> Any:
        asked.append(1)
        return newest if taken.is_set() else None

    there = live.Live(tmp_path)
    there.allow(True)
    with there.shown(take, every_s=0.005):
        time.sleep(0.05)
        assert not asked and not list(tmp_path.iterdir())
        assert there.ask() is None
        taken.set()
        _, picture = _soon(there.ask)
        assert picture.data == newest.data
        long_ago = time.time() - live.ASKED_S - 5
        os.utime(tmp_path / "station-check.asked", (long_ago, long_ago))
        time.sleep(0.05)
        before = len(asked)
        time.sleep(0.05)
        assert len(asked) == before
    assert not list(tmp_path.glob("*.yuyv"))  # nobody sees the last one of a run as if it went on


@pytest.mark.unit
def test_a_run_goes_on_without_a_picture_to_show(live: Any, tool: SimpleNamespace, tmp_path: Path) -> None:
    there = live.Live(tmp_path)
    there.ask()
    asked: list[int] = []
    with there.shown(lambda: asked.append(1), every_s=0.005):
        _soon(lambda: len(asked) > 2)
    (tmp_path / "station-check.new").mkdir()  # nowhere to write it
    there.allow(True)
    asked.clear()
    picture = tool.picture.Picture(yuyv(stage()), math.inf)
    with there.shown(lambda: asked.append(1) or picture, every_s=0.005):
        _soon(lambda: len(asked) > 2)
        assert there.ask() is None


@pytest.mark.unit
def test_only_pictures_of_what_may_be_seen_are_shown(
    live: Any, tool: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr(live, "time", SimpleNamespace(time=time.time, monotonic=lambda: now))
    picture, asked = tool.picture.Picture(yuyv(stage()), 100.5), []
    there = live.Live(tmp_path)

    def looks() -> bool:
        asked.clear()
        _soon(lambda: there.ask() or len(asked) > 2)
        return there.ask() is not None

    with there.shown(lambda: asked.append(1) or picture, every_s=0.005):
        assert not looks()
        there.allow(True)
        assert not looks()  # taken when the card may still have shown what was there before
        picture = tool.picture.Picture(yuyv(stage()), now + live.DELAY_S)
        assert looks()
        now = 200.0
        there.allow(True)  # nothing has changed
        assert looks()
        there.allow(False)
        assert not list(tmp_path.glob("*.yuyv")) and not looks()


@pytest.mark.unit
def test_the_picture_for_the_web_interface_is_private(live: Any, tool: SimpleNamespace, tmp_path: Path) -> None:
    there = live.Live(tmp_path)
    there.allow(True)
    picture = tool.picture.Picture(yuyv(stage()), math.inf)
    with there.shown(lambda: picture, every_s=0.005):
        _soon(there.ask)
        modes = {path.stat().st_mode & 0o777 for path in tmp_path.glob("station-check.[ay]*")}
    assert modes == {0o600}
