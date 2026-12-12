# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The Surface Lock's cover: the HUD dimmed, a lock, and the unlock hold's ring."""

from __future__ import annotations

import math
from typing import Any

import cairo

from openfollow.runtime import overlay_draw_style as _style
from openfollow.runtime.overlay_state import OverlayState

LOCKED_TEXT = "SURFACE LOCKED"
_ICON_SIZE = 150.0
_ICON_LINE_WIDTH = 9.0
_RING_RADIUS = 120.0
_RING_WIDTH = 10.0
_TEXT_SIZE = 28.0
_TEXT_BELOW = 185.0
_TEXT_ALPHA = 0.95


def draw_surface_lock(renderer: Any, cr: Any, state: OverlayState, w: int, h: int) -> None:
    """Cover the canvas while the surface is locked; nothing otherwise."""
    if not state.surface_locked:
        return
    cr.save()
    try:
        # A rectangle, not paint(): a recorded layer is cut to its ink, and paint has none to cut to.
        cr.set_source_rgba(*_style.COLOR_LOCK_SCRIM)
        cr.rectangle(0, 0, w, h)
        cr.fill()
        cx, cy = w / 2.0, h / 2.0 - 20.0
        progress = state.surface_unlock_progress
        if progress is not None:
            _draw_ring(cr, cx, cy, min(1.0, max(0.0, progress)))
        _draw_padlock(cr, cx, cy)
        renderer._set_ui_font(cr, _TEXT_SIZE, bold=True)
        ext = cr.text_extents(LOCKED_TEXT)
        cr.set_source_rgba(*_style.COLOR_TEXT, _TEXT_ALPHA)
        cr.move_to(cx - ext.width / 2.0 - ext.x_bearing, cy + _TEXT_BELOW)
        cr.show_text(LOCKED_TEXT)
    finally:
        cr.restore()


def _draw_ring(cr: Any, cx: float, cy: float, progress: float) -> None:
    cr.set_line_width(_RING_WIDTH)
    cr.set_source_rgba(*_style.COLOR_LOCK_RING_TRACK)
    cr.new_sub_path()
    cr.arc(cx, cy, _RING_RADIUS, 0.0, 2.0 * math.pi)
    cr.stroke()
    if progress <= 0.0:
        return
    cr.set_source_rgb(*_style.COLOR_ACCENT)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    start = -math.pi / 2.0
    cr.new_sub_path()
    cr.arc(cx, cy, _RING_RADIUS, start, start + 2.0 * math.pi * progress)
    cr.stroke()
    cr.set_line_cap(cairo.LINE_CAP_BUTT)


def _draw_padlock(cr: Any, cx: float, cy: float) -> None:
    size = _ICON_SIZE
    bw, bh = size * 0.72, size * 0.52
    bx, by = cx - bw / 2.0, cy - bh / 2.0 + size * 0.14
    rad = size * 0.08
    cr.set_source_rgba(*_style.COLOR_TEXT, _TEXT_ALPHA)
    cr.set_line_width(_ICON_LINE_WIDTH)
    cr.new_sub_path()
    cr.arc(bx + bw - rad, by + rad, rad, -math.pi / 2.0, 0.0)
    cr.arc(bx + bw - rad, by + bh - rad, rad, 0.0, math.pi / 2.0)
    cr.arc(bx + rad, by + bh - rad, rad, math.pi / 2.0, math.pi)
    cr.arc(bx + rad, by + rad, rad, math.pi, 3.0 * math.pi / 2.0)
    cr.close_path()
    cr.stroke()
    shackle = bw * 0.30
    top = by - size * 0.16
    cr.move_to(cx - shackle, by)
    cr.line_to(cx - shackle, top)
    cr.arc(cx, top, shackle, math.pi, 0.0)
    cr.line_to(cx + shackle, by)
    cr.stroke()
    cr.new_sub_path()
    cr.arc(cx, by + bh * 0.45, _ICON_LINE_WIDTH * 0.9, 0.0, 2.0 * math.pi)
    cr.fill()
