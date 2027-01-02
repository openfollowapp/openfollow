# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""What is drawn on the stage follows the video's picture on a screen of another shape; the HUD keeps the screen."""

from __future__ import annotations

import dataclasses
from typing import Any

import cairo
import numpy as np
import numpy.typing as npt
import pytest

from openfollow.picture_area import picture_area
from openfollow.runtime.overlay_layers import LayerContext
from openfollow.runtime.overlay_state import OverlayState
from openfollow.video import overlay as overlay_module
from openfollow.video.detection import DetectionBox
from openfollow.video.gl_display import letterbox
from openfollow.video.overlay import CairoOverlayRenderer
from tests._hud_scenes import frames

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("shape", "canvas", "area"),
    [
        ((1920, 1080), (1920, 1080), (0, 0, 1920, 1080)),
        ((1280, 720), (1920, 1080), (0, 0, 1920, 1080)),
        ((1024, 768), (1920, 1080), (240, 0, 1440, 1080)),
        ((720, 480), (1920, 1080), (150, 0, 1620, 1080)),
        ((1080, 1920), (1920, 1080), (656, 0, 608, 1080)),
        ((1920, 1080), (1920, 1200), (0, 60, 1920, 1080)),
        # A 1366 panel is a fraction of a pixel wider than 16:9: no bars.
        ((1920, 1080), (1366, 768), (0, 0, 1366, 768)),
        (None, (1920, 1080), (0, 0, 1920, 1080)),
        ((0, 0), (1920, 1080), (0, 0, 1920, 1080)),
        ((1920, 1080), (0, 0), (0, 0, 0, 0)),
    ],
)
def test_the_picture_is_centred_and_keeps_its_shape(shape: Any, canvas: Any, area: Any) -> None:
    assert picture_area(shape, *canvas) == area


@pytest.mark.parametrize("shape", [(1024, 768), (720, 480), (1080, 1920), (1920, 1080)])
@pytest.mark.parametrize("canvas", [(1920, 1080), (1920, 1200), (1365, 768)])
def test_the_area_is_where_the_display_puts_the_frame(shape: tuple[int, int], canvas: tuple[int, int]) -> None:
    w, h = canvas
    x0, y0, x1, y1 = letterbox(*shape, w, h)
    shown = ((x0 + 1) / 2 * w, (1 - y1) / 2 * h, (x1 + 1) / 2 * w, (1 - y0) / 2 * h)
    x, y, pw, ph = picture_area(shape, w, h)
    assert (x, y, x + pw, y + ph) == pytest.approx(shown, abs=1.01)


def _pixels(surface: cairo.ImageSurface) -> npt.NDArray[np.int32]:
    surface.flush()
    flat = np.frombuffer(surface.get_data(), dtype=np.uint8)
    return flat.reshape(surface.get_height(), surface.get_width(), 4).astype(np.int32)


def _drawn(w: int, h: int, state: OverlayState, *, layered: bool) -> npt.NDArray[np.int32]:
    out = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    if not layered:
        CairoOverlayRenderer().draw(cairo.Context(out), w, h, state)
        return _pixels(out)
    cr = LayerContext(w, h, (1.0, 1.0), out.get_font_options())
    CairoOverlayRenderer().draw(cr, w, h, state)
    ctx = cairo.Context(out)
    for sprite in cr.finish().sprites:
        ctx.set_source_surface(sprite.picture, sprite.x, sprite.y)
        ctx.paint()
    return _pixels(out)


def _scene(name: str) -> OverlayState:
    state = frames(name, count=1)[0][2]
    return dataclasses.replace(
        state, detections=[DetectionBox(-0.1, 0.3, 0.3, 1.1, 0.9)], detection_show_boxes=True, show_origin=True
    )


@pytest.mark.parametrize("layered", [False, True])
@pytest.mark.parametrize("shape", [(1024, 768), (1080, 1920), (1920, 800)])
@pytest.mark.parametrize("scene", ["full", "cones"])
def test_the_stage_is_drawn_on_the_picture_and_nothing_of_it_on_the_bars(
    monkeypatch: pytest.MonkeyPatch, scene: str, shape: tuple[int, int], layered: bool
) -> None:
    monkeypatch.setattr(overlay_module, "draw_hud_pass", lambda *_args: None)
    state = _scene(scene)
    w, h = 1920, 1080
    x, y, pw, ph = picture_area(shape, w, h)
    on_screen = _drawn(w, h, dataclasses.replace(state, video_shape=shape), layered=layered)
    alone = _drawn(pw, ph, state, layered=False)

    assert (alone > 0).any()
    assert (np.abs(on_screen[y : y + ph, x : x + pw] - alone) > 8).sum() < 50
    on_screen[y : y + ph, x : x + pw] = 0
    assert not on_screen.any()


@pytest.mark.parametrize("layered", [False, True])
def test_the_hud_keeps_the_whole_screen(monkeypatch: pytest.MonkeyPatch, layered: bool) -> None:
    sizes = []

    def corners(_renderer: Any, cr: Any, _state: OverlayState, w: int, h: int) -> None:
        sizes.append((w, h))
        cr.set_source_rgba(1, 1, 1, 1)
        cr.rectangle(0, 0, 4, 4)
        cr.rectangle(w - 4, h - 4, 4, 4)
        cr.fill()

    monkeypatch.setattr(overlay_module, "draw_hud_pass", corners)
    shown = _drawn(1920, 1080, dataclasses.replace(_scene("full"), video_shape=(1024, 768)), layered=layered)
    assert sizes == [(1920, 1080)]
    assert (shown[:4, :4] == 255).all() and (shown[-4:, -4:] == 255).all()
