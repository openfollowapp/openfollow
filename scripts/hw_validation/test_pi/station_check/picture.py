# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""A picture of the capture card, read with the standard library alone."""

from __future__ import annotations

import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass

WIDTH, HEIGHT = 1920, 1080
SIZE = WIDTH * HEIGHT * 2  # YUYV: two pixels share a U and a V
BLACK = 7
BLOCK = 20  # pixels, for the comparison with the station's own screenshot

Box = tuple[int, int, int, int]  # left, top, right, bottom
WHOLE: Box = (0, 0, WIDTH, HEIGHT)
EDGE = 120  # brightness between the video with the circle and the black beside it, and between it and the circle


@dataclass(frozen=True)
class Picture:
    data: bytes
    at: float = 0.0  # time.monotonic() when it had arrived

    @property
    def luma(self) -> bytes:
        return self.data[0::2]

    def blocks(self) -> list[tuple[float, float, float]]:
        """Mean Y, U and V of each ``BLOCK`` x ``BLOCK`` pixels, row by row."""
        return list(
            zip(
                means(self.data[0::2], WIDTH, BLOCK, BLOCK),
                means(self.data[1::4], WIDTH // 2, BLOCK // 2, BLOCK),
                means(self.data[3::4], WIDTH // 2, BLOCK // 2, BLOCK),
                strict=True,
            )
        )

    def png(self) -> bytes:
        rows = bytearray()
        for top in range(0, SIZE, WIDTH * 2):
            row = self.data[top : top + WIDTH * 2]
            line = bytearray(WIDTH * 3)
            for first in (0, 1):
                y, u, v = row[2 * first :: 4], row[1::4], row[3::4]
                line[first * 3 :: 6] = bytes(_BYTE[a + _RED[c]] for a, c in zip(y, v, strict=True))
                green = (_BYTE[a + _GREEN_U[b] + _GREEN_V[c]] for a, b, c in zip(y, u, v, strict=True))
                line[first * 3 + 1 :: 6] = bytes(green)
                line[first * 3 + 2 :: 6] = bytes(_BYTE[a + _BLUE[b]] for a, b in zip(y, u, strict=True))
            rows += b"\0" + line
        return _png(WIDTH, HEIGHT, bytes(rows))

    def small_png(self) -> bytes:
        """At half the size, every second pixel of every second row: a quarter of the work, to look at."""
        rows = bytearray()
        for top in range(0, SIZE, WIDTH * 4):
            row = self.data[top : top + WIDTH * 2]
            y, u, v = row[0::4], row[1::4], row[3::4]
            line = bytearray(WIDTH // 2 * 3)
            line[0::3] = bytes(_BYTE[a + _RED[c]] for a, c in zip(y, v, strict=True))
            line[1::3] = bytes(_BYTE[a + _GREEN_U[b] + _GREEN_V[c]] for a, b, c in zip(y, u, v, strict=True))
            line[2::3] = bytes(_BYTE[a + _BLUE[b]] for a, b in zip(y, u, strict=True))
            rows += b"\0" + line
        return _png(WIDTH // 2, HEIGHT // 2, bytes(rows))


def _png(width: int, height: int, rows: bytes) -> bytes:
    header = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunks = (b"IHDR", header), (b"IDAT", zlib.compress(rows, 1)), (b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        struct.pack("!I", len(body)) + name + body + struct.pack("!I", zlib.crc32(name + body)) for name, body in chunks
    )


# BT.601, full range, which is what the card delivers. Indices below 0 count from the end of ``_BYTE``.
_RED = [round(1.402 * (v - 128)) for v in range(256)]
_GREEN_U = [round(-0.344 * (u - 128)) for u in range(256)]
_GREEN_V = [round(-0.714 * (v - 128)) for v in range(256)]
_BLUE = [round(1.772 * (u - 128)) for u in range(256)]
_BYTE = [*range(256), *[255] * 256, *[0] * 256]


def means(plane: bytes, width: int, across: int, down: int) -> list[float]:
    """The mean of each block of ``across`` x ``down`` values of a plane, row by row."""
    return [
        sum(sum(plane[row + left : row + left + across]) for row in range(top, top + width * down, width))
        / (across * down)
        for top in range(0, len(plane), width * down)
        for left in range(0, width, across)
    ]


def ppm_blocks(data: bytes) -> list[tuple[float, float, float]]:
    """A PPM picture of the size of the card's, as ``Picture.blocks`` gives it."""
    header = b"P6\n%d %d\n255\n" % (WIDTH, HEIGHT)
    if not data.startswith(header) or len(data) != len(header) + WIDTH * HEIGHT * 3:
        raise ValueError(f"not a PPM picture of {WIDTH} x {HEIGHT}")
    pixels = data[len(header) :]
    colours = (means(pixels[colour::3], WIDTH, BLOCK, BLOCK) for colour in range(3))
    return [from_rgb(*colour) for colour in zip(*colours, strict=True)]


def from_rgb(red: float, green: float, blue: float) -> tuple[float, float, float]:
    """Y, U and V as the card delivers them; its black is not quite 0."""
    y = 0.299 * red + 0.587 * green + 0.114 * blue
    return BLACK + y * (255 - BLACK) / 255, 128 + 0.564 * (blue - y), 128 + 0.713 * (red - y)


def changed(before: Picture, after: Picture, box: Box, least: int) -> list[tuple[int, int]]:
    """The pixels inside ``box`` whose brightness or colour changed by ``least`` or more."""
    # Two pixels share their colour, so the box begins with a first of two.
    left, top, right, bottom = max(0, box[0]) & ~1, max(0, box[1]), min(WIDTH, box[2] + 1 & ~1), min(HEIGHT, box[3])
    found = []
    for y in range(top, bottom):
        start, end = (y * WIDTH + left) * 2, (y * WIDTH + right) * 2
        off = [abs(a - b) >= least for a, b in zip(before.data[start:end], after.data[start:end], strict=True)]
        for at in range(0, len(off), 4):
            colour = off[at + 1] or off[at + 3]
            found += [(left + (at + n) // 2, y) for n in (0, 2) if colour or off[at + n]]
    return found


def centre(pixels: Sequence[tuple[int, int]]) -> tuple[float, float]:
    return sum(x for x, _ in pixels) / len(pixels), sum(y for _, y in pixels) / len(pixels)


@dataclass(frozen=True)
class Outline:
    """Where a picture of the capture card shows the video with the circle, and the circle in it."""

    video: Box
    circle: Box


def outline(shown: Picture) -> Outline | None:
    """``None`` when the video with the circle cannot be made out. What lies over it in some places does not matter."""
    luma = shown.luma
    rows = [luma[y * WIDTH : (y + 1) * WIDTH] for y in range(HEIGHT * 3 // 8, HEIGHT * 5 // 8, 5)]
    columns = [luma[x::WIDTH] for x in range(WIDTH * 3 // 8, WIDTH * 5 // 8, 5)]
    across, down = _ends(rows, 0, WIDTH, bright=True), _ends(columns, 0, HEIGHT, bright=True)
    if across is None or down is None:
        return None
    (left, right), (top, bottom) = across, down
    # Near the middle a circle is as good as at its widest.
    x, y, near = (left + right) // 2, (top + bottom) // 2, (bottom - top) // 32
    rows = [luma[row * WIDTH : (row + 1) * WIDTH] for row in range(y - near, y + near + 1)]
    columns = [luma[column::WIDTH] for column in range(x - near, x + near + 1)]
    across = _ends(rows, left + near, right - near, bright=False)
    down = _ends(columns, top + near, bottom - near, bright=False)
    if across is None or down is None:
        return None
    return Outline((left, top, right, bottom), (across[0], down[0], across[1], down[1]))


def _ends(lines: Sequence[bytes], start: int, end: int, *, bright: bool) -> tuple[int, int] | None:
    """Where the first and the last value above ``EDGE``, or below it, lie in most of the lines."""
    marks = bytes((value > EDGE) == bright for value in range(256))
    found = []
    for line in lines:
        marked = line[start:end].translate(marks)
        if (first := marked.find(1)) >= 0:
            found.append((start + first, start + marked.rfind(1) + 1))
    if len(found) * 2 <= len(lines):
        return None
    return sorted(first for first, _ in found)[len(found) // 2], sorted(last for _, last in found)[len(found) // 2]


def fitted(shape: float) -> Box:
    """Where the capture card shows a video of that width to height: as large as it can be, in the middle."""
    width, height = min(WIDTH, round(HEIGHT * shape)), min(HEIGHT, round(WIDTH / shape))
    left, top = (WIDTH - width) // 2, (HEIGHT - height) // 2
    return left, top, left + width, top + height
