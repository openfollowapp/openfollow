# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The station checks of video that is not 16:9 and of pixels that are not square."""

from __future__ import annotations

import contextlib
import importlib
import tomllib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from tests._station_screen import HEIGHT, WIDTH, ball, yuyv
from tests.test_hw_station_picture import _TEST_PI

_SCALE = 100  # pixels a metre on the stage is wide, in a video 1000 pixels wide


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_TEST_PI))
    names = ("picture", "runner", "sender", "station", "video", "checks.shape")
    return SimpleNamespace(
        **{name.rpartition(".")[2]: importlib.import_module(f"station_check.{name}") for name in names}
    )


def _screen(tool: SimpleNamespace, size: Any, box: tuple[int, int, int, int], *, crop: float = 1.0) -> Any:
    """An Operator Screen that shows the circle in that box, ``crop`` of its height and width."""
    left, top, right, bottom = box
    data = tool.sender.circle(size.width, size.height, float(size.pixel))[: size.width * size.height]
    luma = np.frombuffer(data, np.uint8).reshape(size.height, size.width)
    rows = ((np.arange(bottom - top) + 0.5) / (bottom - top) - 0.5) * crop + 0.5
    columns = ((np.arange(right - left) + 0.5) / (right - left) - 0.5) * crop + 0.5
    video = luma[(rows * size.height).astype(int)[:, None], (columns * size.width).astype(int)]
    image = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    image[top:bottom, left:right] = video[:, :, None]
    return image


def _hud(image: Any) -> None:
    """The cards in the corners, a menu, and the grid, which also lies on the edges."""
    image[10:45, 10:150] = image[970:1070, 10:360] = (40, 90, 50)
    image[20:30, 20:140] = image[925:1065, 1725:1905] = 255
    image[535:538, 200:1700] = image[:, 958:962] = (150, 150, 150)
    for row in range(HEIGHT):
        image[row, 400 + row // 3 : 403 + row // 3] = (150, 150, 150)


# -- the measurement -------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("size", ["1080p", "1080p-4x3", "480p-4x3", "1080p-narrow", "576p-4x3", "576p-16x9"])
def test_the_outline_is_found_under_the_hud(tool: SimpleNamespace, size: str) -> None:
    box = tool.picture.fitted(float(tool.video.SIZES[size].shape))
    image = _screen(tool, tool.video.SIZES[size], box)
    _hud(image)
    found = tool.picture.outline(tool.picture.Picture(yuyv(image)))
    assert found.video == box
    left, top, right, bottom = found.circle
    assert right - left == pytest.approx(bottom - top, abs=4) == pytest.approx(0.7 * HEIGHT, abs=4)
    assert (left + right) / 2 == pytest.approx(WIDTH / 2, abs=2)


@pytest.mark.unit
@pytest.mark.parametrize("what", ["black", "bright", "bright to the left"])
def test_a_picture_without_the_circle_has_no_outline(tool: SimpleNamespace, what: str) -> None:
    image = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    if what != "black":
        image[:, : WIDTH if what == "bright" else WIDTH // 3] = 230
    assert tool.picture.outline(tool.picture.Picture(yuyv(image))) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("shape", "box"),
    [
        (16 / 9, (0, 0, 1920, 1080)),
        (4 / 3, (240, 0, 1680, 1080)),
        (2.0, (0, 60, 1920, 1020)),
        (1.0, (420, 0, 1500, 1080)),
    ],
)
def test_where_a_video_fits(tool: SimpleNamespace, shape: float, box: tuple[int, ...]) -> None:
    assert tool.picture.fitted(shape) == box


@pytest.mark.unit
def test_the_grid_of_the_test_settings_is_not_taken_for_the_circle(tool: SimpleNamespace) -> None:
    grid = tomllib.loads(tool.runner.PROFILE)["grid"]
    assert {"visible", "spacing", "color", "thickness", "transparency"} <= set(grid)
    line = int(grid["color"][1:3], 16) * grid["transparency"] + tool.sender.BRIGHT * (1 - grid["transparency"])
    for brightness, is_round in ((int(line), True), (30, False)):  # a dark one would be
        image = _screen(tool, tool.video.SIZES["1080p"], tool.picture.WHOLE)
        image[:, 440:444] = brightness
        left, top, right, bottom = tool.picture.outline(tool.picture.Picture(yuyv(image))).circle
        assert (right - left == pytest.approx(bottom - top, abs=4)) is is_round


@pytest.mark.unit
def test_places_on_the_stage_are_reckoned_in_the_video_and_not_in_the_whole_picture(tool: SimpleNamespace) -> None:
    asked = []

    def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        asked.append((path, body))
        return {"points": [[body["w"] / 2, body["h"] / 4]]}

    station = SimpleNamespace(post=post)
    assert tool.station.Station.project(station, (1.0, 2.0, 0.5), video=(240, 60, 1680, 1020)) == [(960, 300)]
    assert asked == [("/api/scene/project", {"w": 1440, "h": 960, "points": [[1.0, 2.0, 0.5]]})]


# -- the checks ------------------------------------------------------------------------


class _House:
    """A station that shows what it is sent. ``fault`` is what is wrong with it."""

    def __init__(self, tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str = "") -> None:
        self.tool, self.fault, self.now = tool, fault, 0.0
        self.sent, self.shown = "", ""
        self.places = {1: (0.0, 0.0, 1.6), 2: (0.0, 0.0, 1.6)}
        self.settings: list[dict[str, str]] = []
        self.asked_from, self.old_snapshots = 0.0, 2
        monkeypatch.setattr(tool.shape, "time", SimpleNamespace(monotonic=lambda: self.now, sleep=self._sleep))
        monkeypatch.setattr(tool.video, "prepare", lambda source: f"clip {source.size}")
        monkeypatch.setattr(tool.video, "sending", self._sending)
        self.context = tool.runner.Context(self, {}, tool.runner.Rig(card=self, test_video=True))

    def _sleep(self, seconds: float) -> None:
        self.now += seconds

    @contextlib.contextmanager
    def _sending(self, source: Any, clip: str, network: dict[str, str], mount: str) -> Iterator[None]:
        assert clip == f"clip {source.size}" and network["test_pi"] == "192.0.2.1"
        self.sent = mount
        yield
        self.sent = ""

    # -- the station

    def call(self, op: str) -> Any:
        if op == "network":
            return {"test_pi": "192.0.2.1", "station": "192.0.2.2"}
        assert op == "snapshot_size"
        size = self.tool.video.SIZES[self.shown]
        self.old_snapshots -= 1
        if self.old_snapshots >= 0:
            return [1000, 100]
        if self.fault == "pixels are taken for square":
            return [size.width, size.height]
        return [round(size.height * float(size.shape)), size.height]

    def submit(self, path: str, **form: str) -> None:
        assert path == "/section/video_source" and form["rtsp_url"] == f"rtsp://192.0.2.1:8554{self.sent}"
        assert (form["rtsp_user"], form["rtsp_password"]) == ("", "")
        if self.fault != "it keeps the old video":
            self.shown = self.sent[1:]
        self.settings.append(form)

    def stats(self) -> dict[str, Any]:
        size = self.tool.video.SIZES[self.shown or "1080p"]
        return {"video": {"connected": True, "resolution": {"width": size.width, "height": size.height}}}

    def wait_until(self, what: str, true: Any, seconds: float) -> None:
        if not true():
            raise self.tool.station.StationError(f"{what} did not happen within {seconds:.0f} s")

    def place(self, places: dict[int, tuple[float, float, float]]) -> None:
        self.places |= places

    def project(self, *places: Any, video: tuple[int, int, int, int]) -> list[tuple[float, float]]:
        left, top, right, bottom = video
        scale = (right - left) / 1000 * _SCALE
        return [((left + right) / 2 - x * scale, (top + bottom) / 2 + (y - 2) * scale) for x, y, _z in places]

    # -- the capture card

    def _box(self) -> tuple[int, int, int, int]:
        size = self.tool.video.SIZES[self.shown]
        shape = float(size.shape)
        if self.fault == "pixels are taken for square":
            shape = size.width / size.height
        box: tuple[int, int, int, int] = self.tool.picture.fitted(shape)
        if self.fault == "it is stretched":
            return 0, 0, WIDTH, HEIGHT
        if self.fault == "it is not in the middle":
            return 0, box[1], box[2] - box[0], box[3]
        return box

    def next(self) -> Any:
        size = self.tool.video.SIZES[self.shown]
        if self.fault == "black":
            return self.tool.picture.Picture(bytes([7, 128]) * (WIDTH * HEIGHT))
        image = _screen(self.tool, size, self._box(), crop=0.9 if self.fault == "it is cropped" else 1.0)
        _hud(image)
        whole = self.fault == "the markers lie on the whole screen"
        points = self.project(*self.places.values(), video=(0, 0, WIDTH, HEIGHT) if whole else self._box())
        for (x, y), colour in zip(points, ((10, 90, 240), (255, 160, 30)), strict=True):
            ball(image, x, y, colour, 17)
        return self.tool.picture.Picture(yuyv(image))

    def newest(self) -> Any:
        return self.next()


@pytest.mark.unit
@pytest.mark.parametrize("name", ["square_pixels", "other_pixels"])
def test_a_station_that_shows_every_shape_passes(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    house = _House(tool, monkeypatch)
    getattr(tool.shape, name)(house.context)
    sizes = tool.shape.SQUARE if name == "square_pixels" else tool.shape.NOT_SQUARE
    assert [form["rtsp_url"].rpartition("/")[2] for form in house.settings] == list(sizes)
    assert set(house.context.pictures) == set(sizes)
    assert not house.context.fresh  # the next check needs the still picture again
    for size in sizes:
        assert (
            house.context.values[f"{size}_edges_off_px"] <= 1 and abs(house.context.values[f"{size}_oval_percent"]) < 1
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "fault", "reason"),
    [
        ("square_pixels", "it keeps the old video", "the change to the new video did not happen"),
        ("square_pixels", "black", "1440 × 1080 4:3: the circle is not on HDMI; 1920 × 1080: the circle is not"),
        ("square_pixels", "it is stretched", "^1440 × 1080 4:3: the video is on HDMI at 0, 0 to 1920, 1080, not 240"),
        ("square_pixels", "it is stretched", r"the circle is 10\d\d wide and 75\d high on HDMI; 640 × 480"),
        ("square_pixels", "it is not in the middle", "the video is on HDMI at 0, 0 to 1440, 1080, not 240, 0 to 1680"),
        ("square_pixels", "it is cropped", "HDMI does not show the whole picture"),
        ("square_pixels", "the markers lie on the whole screen", "4:3: marker 1 at .* is not on HDMI; 640 × 480"),
        ("other_pixels", "pixels are taken for square", "shown as 4:3: the full snapshot is 720 x 576"),
        ("other_pixels", "pixels are taken for square", "shown as 16:9: .*not 0, 0 to 1920, 1080, the circle is 5"),
    ],
)  # fmt: skip
def test_a_shape_check_finds(
    tool: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, fault: str, reason: str
) -> None:
    house = _House(tool, monkeypatch, fault)
    with pytest.raises(tool.station.CheckFailed, match=reason):
        getattr(tool.shape, name)(house.context)


@pytest.mark.unit
def test_no_size_is_followed_by_one_openfollow_could_take_for_it(tool: SimpleNamespace) -> None:
    for sizes in (tool.shape.SQUARE, tool.shape.NOT_SQUARE):
        pixels = [(1920, 1080), *((tool.video.SIZES[name].width, tool.video.SIZES[name].height) for name in sizes)]
        shapes = [(1920, 1080)]
        for name in sizes:  # also once OpenFollow makes the pixels square
            size = tool.video.SIZES[name]
            shapes.append((round(size.height * size.shape), size.height))
        for seen in (pixels, shapes):
            assert all(one != other for one, other in zip(seen, seen[1:], strict=False))
