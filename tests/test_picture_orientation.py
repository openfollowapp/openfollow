# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""A video input's picture orientation: the four choices and what each turns over."""

from __future__ import annotations

import pytest

from openfollow.picture_orientation import (
    DEFAULT_ORIENTATION,
    ORIENTATION_VALUES,
    PICTURE_ORIENTATIONS,
    flip_method,
    flips_between,
)

pytestmark = pytest.mark.unit


def test_the_four_choices_in_menu_order() -> None:
    assert [(value, label) for value, label, _method in PICTURE_ORIENTATIONS] == [
        ("normal", "Normal"),
        ("rotate_180", "Rotate 180°"),
        ("mirror_horizontal", "Mirror horizontally"),
        ("mirror_vertical", "Mirror vertically"),
    ]
    assert ORIENTATION_VALUES == ("normal", "rotate_180", "mirror_horizontal", "mirror_vertical")
    assert DEFAULT_ORIENTATION == "normal"


@pytest.mark.parametrize(
    ("orientation", "method"),
    [
        ("normal", None),
        ("rotate_180", "rotate-180"),
        ("mirror_horizontal", "horizontal-flip"),
        ("mirror_vertical", "vertical-flip"),
        ("sideways", None),
        ("", None),
    ],
)
def test_each_orientation_names_its_videoflip_method(orientation: str, method: str | None) -> None:
    assert flip_method(orientation) == method


@pytest.mark.parametrize(
    ("old", "new", "axes"),
    [
        ("normal", "normal", (False, False)),
        ("normal", "rotate_180", (True, True)),
        ("normal", "mirror_horizontal", (True, False)),
        ("normal", "mirror_vertical", (False, True)),
        ("rotate_180", "normal", (True, True)),
        ("rotate_180", "mirror_horizontal", (False, True)),
        ("rotate_180", "mirror_vertical", (True, False)),
        ("mirror_horizontal", "mirror_vertical", (True, True)),
        ("mirror_vertical", "mirror_vertical", (False, False)),
        ("sideways", "mirror_horizontal", (True, False)),
        ("mirror_vertical", "sideways", (False, True)),
    ],
)
def test_a_change_turns_over_the_axes_the_two_orientations_differ_on(
    old: str, new: str, axes: tuple[bool, bool]
) -> None:
    """(left-right, top-bottom); a value that is none of them reads as Normal."""
    assert flips_between(old, new) == axes
