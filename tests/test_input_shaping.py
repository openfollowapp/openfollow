# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Shared analog-axis shaping used by the gamepad sticks and the 3D mouse."""

from __future__ import annotations

import math
from pathlib import Path
from xml.etree import ElementTree

import pytest

from openfollow.input.shaping import apply_curve, shape_axis, shape_pair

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


_CURVES = ("linear", "square", "log")


@pytest.mark.parametrize("curve", _CURVES)
@pytest.mark.parametrize("length", [0.2, 0.5, 0.8])
@pytest.mark.parametrize("degrees", [20, 45, 110, -160])
def test_shape_pair_keeps_the_direction(curve: str, length: float, degrees: float) -> None:
    angle = math.radians(degrees)
    x, y = shape_pair(length * math.cos(angle), length * math.sin(angle), 0.05, 0.05, curve)
    assert math.degrees(math.atan2(y, x)) == pytest.approx(degrees)


@pytest.mark.parametrize("curve", _CURVES)
def test_shape_pair_is_as_fast_diagonally_as_straight(curve: str) -> None:
    part = 0.6 * math.sqrt(0.5)
    assert math.hypot(*shape_pair(part, part, 0.0, 0.0, curve)) == pytest.approx(apply_curve(0.6, curve))


@pytest.mark.parametrize("curve", _CURVES)
@pytest.mark.parametrize("value", [-1.0, -0.3, 0.04, 0.05, 0.5, 1.0])
def test_shape_pair_shapes_a_straight_push_like_one_axis(curve: str, value: float) -> None:
    alone = shape_axis(value, 0.05, curve)
    assert shape_pair(value, 0.0, 0.05, 0.05, curve) == pytest.approx((alone, 0.0))
    assert shape_pair(0.0, value, 0.05, 0.05, curve) == pytest.approx((0.0, alone))


def test_shape_pair_is_still_while_both_axes_are_inside_the_deadzone() -> None:
    # Each axis rests within the band, though together they are further out than it.
    assert shape_pair(0.19, -0.19, 0.2, 0.2, "linear") == (0.0, 0.0)


def test_shape_pair_starts_from_zero_at_the_edge_of_the_deadzone() -> None:
    assert math.hypot(*shape_pair(0.301, 0.301, 0.3, 0.3, "linear")) < 0.01


@pytest.mark.parametrize("deadzone", [0.0, 0.05, 0.8])
def test_shape_pair_never_exceeds_full_speed(deadzone: float) -> None:
    x, y = shape_pair(1.0, 1.0, deadzone, deadzone, "log")
    assert (x, y) == pytest.approx((math.sqrt(0.5), math.sqrt(0.5)))


def test_shape_pair_keeps_a_band_of_its_own_for_each_axis() -> None:
    assert shape_pair(0.5, 0.5, 0.9, 0.0, "square") == pytest.approx((0.0, 0.25))


@pytest.mark.parametrize("value", [0.0, 0.5, 1.0])
def test_shape_pair_full_deadzone_is_inert(value: float) -> None:
    assert shape_pair(value, value, 1.0, 1.0, "linear") == (0.0, 0.0)


def test_shape_pair_at_rest_without_a_deadzone() -> None:
    assert shape_pair(0.0, 0.0, 0.0, 0.0, "linear") == (0.0, 0.0)
