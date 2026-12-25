# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Render the pictures the boot splash shows while the first start of a new image runs.

One picture per step of the spinner's turn, played in a loop by ``splash.sh``. Run by ``build-deb.sh``
with the package's own Python, so spinner and QR code are drawn by the Operator Screen's code:

    python render_first_start.py <logo.svg> <out dir> <width> <height>
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import cairo

from openfollow.runtime.overlay_draw_hud import _SPIN_PERIOD_S, draw_spinner
from openfollow.runtime.overlay_links import FIRST_START, draw_link_qr

NAME = "splash-first-start-%02d.png"
STEPS = 12
HEADLINE = "Setting up this station for the first time"
WARNING = "This can take a few minutes. Do not disconnect the power."


def _text(ctx: Any, text: str, size: float, x: float, y: float, *, centered: bool = False) -> None:
    ctx.select_font_face("sans")
    ctx.set_font_size(size)
    extents = ctx.text_extents(text)
    if extents.width <= 0:
        raise SystemExit("no font to draw the first start's text with")
    ctx.set_source_rgb(0.92, 0.92, 0.92)
    ctx.move_to(x - extents.width / 2.0 - extents.x_bearing if centered else x, y)
    ctx.show_text(text)


def picture(logo: Any, width: int, height: int, turn: float) -> Any:
    """The whole picture, its spinner *turn* of the way round."""
    surface = cairo.ImageSurface(cairo.FORMAT_RGB24, width, height)
    ctx = cairo.Context(surface)
    size = logo.get_dimensions()
    scale = 0.5 * width / size.width
    ctx.save()
    ctx.translate(0.25 * width, 0.12 * height)
    ctx.scale(scale, scale)
    logo.render_cairo(ctx)
    ctx.restore()

    _text(ctx, HEADLINE, 0.044 * height, width / 2.0, 0.49 * height, centered=True)
    _text(ctx, WARNING, 0.032 * height, width / 2.0, 0.55 * height, centered=True)

    ctx.save()
    zoom = height / 400.0
    ctx.scale(zoom, zoom)
    draw_spinner(ctx, width / 2.0 / zoom, 0.63 * height / zoom, 9.0, turn * _SPIN_PERIOD_S)
    ctx.restore()

    code = 0.206 * height
    left = 0.33 * width
    top = 0.73 * height
    draw_link_qr(ctx, FIRST_START, left, top, code)
    for line, text in enumerate(FIRST_START.lines):
        _text(
            ctx, text, 0.028 * height, left + code + 0.03 * height, top + code / 2.0 + (line * 0.045 - 0.012) * height
        )
    return surface


def main(argv: list[str]) -> None:
    import gi

    gi.require_version("Rsvg", "2.0")
    from gi.repository import Rsvg

    logo = Rsvg.Handle.new_from_file(argv[0])
    out, width, height = Path(argv[1]), int(argv[2]), int(argv[3])
    for step in range(STEPS):
        picture(logo, width, height, step / STEPS).write_to_png(str(out / (NAME % step)))


if __name__ == "__main__":
    main(sys.argv[1:])
