# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Shared analog-axis shaping used by the gamepad sticks and the 3D mouse."""

from __future__ import annotations

import math
from pathlib import Path
from xml.etree import ElementTree

import pytest

from openfollow.input.shaping import apply_curve, shape_axis

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "curve,value,expected",
    [
        ("linear", 0.5, 0.5),
        ("square", 0.5, 0.25),
        ("square", 1.0, 1.0),
        ("log", 0.0, 0.0),
        ("log", 1.0 / 3.0, 9.0 / 999.0),  # 1000^(1/3) = 10
        ("log", 2.0 / 3.0, 99.0 / 999.0),
        ("log", 1.0, 1.0),
        ("unknown-name", 0.42, 0.42),  # falls through to linear
    ],
)
def test_apply_curve(curve: str, value: float, expected: float) -> None:
    assert apply_curve(value, curve) == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize("value", [0.05, 0.2, 0.5, 0.8, 0.95])
def test_apply_curve_log_stays_below_square_and_square_below_linear(value: float) -> None:
    assert 0.0 < apply_curve(value, "log") < apply_curve(value, "square") < value


def test_the_help_diagram_draws_every_curve_as_it_is() -> None:
    from openfollow.configuration import VALID_CURVES

    svg = Path(__file__).resolve().parents[1] / "openfollow/web/static/help/response-curves.svg"
    lines = ElementTree.parse(svg).getroot().iter("{http://www.w3.org/2000/svg}polyline")
    drawn = {
        line.get("id"): [tuple(map(float, p.split(","))) for p in line.get("points", "").split()] for line in lines
    }
    assert set(drawn) == set(VALID_CURVES)
    for curve, points in drawn.items():
        (left, bottom), (right, top) = points[0], points[-1]
        for x, y in points:
            assert (bottom - y) / (bottom - top) == pytest.approx(
                apply_curve((x - left) / (right - left), curve), abs=0.002
            )


def test_shape_axis_inside_deadzone_is_zero() -> None:
    assert shape_axis(0.1, 0.2, "linear") == 0.0
    assert shape_axis(-0.19, 0.2, "linear") == 0.0


def test_shape_axis_rescales_above_deadzone() -> None:
    # 0.6 with a 0.2 band -> (0.6-0.2)/(1-0.2) = 0.5, linear -> 0.5.
    assert shape_axis(0.6, 0.2, "linear") == pytest.approx(0.5)


def test_shape_axis_preserves_sign_and_full_deflection() -> None:
    assert shape_axis(-1.0, 0.15, "linear") == pytest.approx(-1.0)
    assert shape_axis(1.0, 0.15, "linear") == pytest.approx(1.0)


@pytest.mark.parametrize("value", [0.0, 0.5, 1.0, -1.0])
def test_shape_axis_full_deadzone_is_inert_no_divide_by_zero(value: float) -> None:
    # deadzone >= 1 makes the axis inert and guards the (1 - deadzone) divisor;
    # value == 1.0 would otherwise hit 0/0.
    out = shape_axis(value, 1.0, "linear")
    assert out == 0.0
    assert math.isfinite(out)
