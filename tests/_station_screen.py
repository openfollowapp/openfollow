# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Pictures of an Operator Screen, as the capture card and a screenshot hand them to the station checks."""

from __future__ import annotations

from typing import Any

import numpy as np

WIDTH, HEIGHT = 1920, 1080


def stage() -> Any:
    """An RGB picture, bright to the right, red at the top left and blue at the bottom."""
    image = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    image[:, :] = np.linspace(20, 200, WIDTH, dtype=np.uint8)[None, :, None]
    image[:200, :400] = (220, 30, 40)
    image[900:, :] = (10, 20, 180)
    return image


def yuyv(image: Any) -> bytes:
    red, green, blue = (image[:, :, n].astype(float) for n in range(3))
    y = 0.299 * red + 0.587 * green + 0.114 * blue
    data = np.empty((HEIGHT, WIDTH * 2), dtype=np.uint8)
    data[:, 0::2] = np.round(7 + y * 248 / 255)  # its black is not quite 0
    data[:, 1::4] = np.clip(np.round(128 + 0.564 * (blue - y)[:, ::2]), 0, 255)
    data[:, 3::4] = np.clip(np.round(128 + 0.713 * (red - y)[:, ::2]), 0, 255)
    return data.tobytes()


def ppm(image: Any) -> bytes:
    return b"P6\n1920 1080\n255\n" + bytes(image.tobytes())


def ball(image: Any, x: float, y: float, colour: tuple[int, int, int], radius: int) -> None:
    rows, columns = np.ogrid[:HEIGHT, :WIDTH]
    image[(columns - x) ** 2 + (rows - y) ** 2 <= radius**2] = colour
