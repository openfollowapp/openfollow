# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The Surface Lock's cover over the Operator Screen."""

from __future__ import annotations

import dataclasses
import math

import cairo
import numpy as np
import numpy.typing as npt
import pytest

from openfollow.runtime import overlay_draw_lock
from openfollow.runtime.overlay_layers import LayerContext
from openfollow.runtime.overlay_state import OverlayState
from openfollow.video.overlay import CairoOverlayRenderer
from tests._hud_scenes import frames

pytestmark = pytest.mark.unit


def _render(state: OverlayState, w: int, h: int) -> npt.NDArray[np.uint8]:
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    CairoOverlayRenderer().draw(cairo.Context(surface), w, h, state)
    surface.flush()
    return np.frombuffer(surface.get_data(), dtype=np.uint8).reshape(h, surface.get_stride() // 4, 4)[:, :w]


def _locked(state: OverlayState, progress: float | None = None) -> OverlayState:
    return dataclasses.replace(state, surface_locked=True, surface_unlock_progress=progress)


def _ring_point(w: int, h: int, turn: float) -> tuple[int, int]:
    """Where the ring sits ``turn`` of the way round, clockwise from the top."""
    angle = -math.pi / 2 + 2 * math.pi * turn
    cx, cy = w / 2, h / 2 - 20
    return round(cx + 120 * math.cos(angle)), round(cy + 120 * math.sin(angle))


def _is_accent(pixel: npt.NDArray[np.uint8]) -> bool:
    b, g, r, _a = (int(c) for c in pixel)
    return r > 200 and 140 < g < 220 and b < 60


@pytest.fixture
def scene() -> tuple[int, int, OverlayState]:
    return frames("full", count=1)[0]


def test_the_cover_dims_the_whole_canvas(scene) -> None:  # noqa: ANN001
    w, h, state = scene
    open_ = _render(state, w, h)
    locked = _render(_locked(state), w, h)
    assert (open_[..., 3] == 0).any()
    # Every pixel is at least the scrim's alpha: nothing of the HUD stays undimmed.
    assert locked[..., 3].min() >= round(0.62 * 255) - 1


def test_the_cover_is_drawn_without_a_camera_too() -> None:
    state = _locked(OverlayState())
    assert state.camera_params is None
    pixels = _render(state, 640, 480)
    assert pixels[..., 3].min() >= round(0.62 * 255) - 1


def test_the_cover_is_drawn_over_a_menu_screen_too() -> None:
    menu = OverlayState(settings_menu_active=True, settings_items=["About"], settings_items_enabled=[True])
    open_ = _render(menu, 640, 480).astype(int)
    locked = _render(_locked(menu), 640, 480).astype(int)
    # The menu's own panel shows through darker, under the lock's alpha floor.
    assert locked[..., 3].min() >= round(0.62 * 255) - 1
    assert locked[..., :3].sum() != open_[..., :3].sum()


def test_no_cover_while_unlocked(scene) -> None:  # noqa: ANN001
    w, h, state = scene
    assert np.array_equal(_render(state, w, h), _render(dataclasses.replace(state, surface_locked=False), w, h))


def test_the_ring_fills_clockwise_from_the_top(scene) -> None:  # noqa: ANN001
    w, h, state = scene
    pixels = _render(_locked(state, 0.5), w, h)
    for turn in (0.05, 0.25, 0.45):
        x, y = _ring_point(w, h, turn)
        assert _is_accent(pixels[y, x]), turn
    for turn in (0.6, 0.75, 0.95):
        x, y = _ring_point(w, h, turn)
        assert not _is_accent(pixels[y, x]), turn


def test_no_ring_while_nothing_is_held(scene) -> None:  # noqa: ANN001
    w, h, state = scene
    pixels = _render(_locked(state, None), w, h)
    x, y = _ring_point(w, h, 0.25)
    assert not _is_accent(pixels[y, x])
    # A hold just begun draws the ring's track.
    assert not np.array_equal(pixels, _render(_locked(state, 0.0), w, h))


@pytest.mark.parametrize("progress", [-0.5, 1.5])
def test_a_progress_out_of_range_is_clamped(scene, progress: float) -> None:  # noqa: ANN001
    w, h, state = scene
    pixels = _render(_locked(state, progress), w, h)
    x, y = _ring_point(w, h, 0.75)
    assert _is_accent(pixels[y, x]) is (progress > 1)


def test_the_words_are_drawn(monkeypatch: pytest.MonkeyPatch, scene) -> None:  # noqa: ANN001
    shown: list[str] = []
    w, h, state = scene
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    ctx = cairo.Context(surface)

    class _Spy:
        def __getattr__(self, name: str):  # noqa: ANN204
            return getattr(ctx, name)

        def show_text(self, text: str) -> None:
            shown.append(text)
            ctx.show_text(text)

    overlay_draw_lock.draw_surface_lock(CairoOverlayRenderer(), _Spy(), _locked(state), w, h)
    assert shown == ["SURFACE LOCKED"]


def test_the_layered_screen_shows_the_same_cover(scene) -> None:  # noqa: ANN001
    w, h, state = scene
    whole = _render(_locked(state, 0.5), w, h)
    layered = LayerContext(w, h, (1.0, 1.0), cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1).get_font_options())
    CairoOverlayRenderer().draw(layered, w, h, _locked(state, 0.5))
    out = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    ctx = cairo.Context(out)
    for sprite in layered.finish().sprites:
        ctx.set_source_surface(sprite.picture, sprite.x, sprite.y)
        ctx.paint()
    out.flush()
    composite = np.frombuffer(out.get_data(), dtype=np.uint8).reshape(h, out.get_stride() // 4, 4)[:, :w]
    diff = np.abs(composite.astype(int) - whole.astype(int))
    assert (diff > 8).sum() < 50
