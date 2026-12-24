# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for zone geometry: point-in-polygon and miter-clamped polygon shrink."""

from __future__ import annotations

import pytest

from openfollow.zones.geometry import hidden_by_zone, near_outline, point_in_polygon

pytestmark = pytest.mark.unit

SQUARE = [(0.0, 0.0), (4.0, 0.0), (4.0, 4.0), (0.0, 4.0)]
# Concave L-shape
L_SHAPE = [
    (0.0, 0.0),
    (4.0, 0.0),
    (4.0, 2.0),
    (2.0, 2.0),
    (2.0, 4.0),
    (0.0, 4.0),
]


class TestPointInPolygon:
    def test_center_is_inside(self) -> None:
        assert point_in_polygon(2.0, 2.0, SQUARE) is True

    def test_far_point_is_outside(self) -> None:
        assert point_in_polygon(10.0, 10.0, SQUARE) is False

    def test_negative_point_is_outside(self) -> None:
        assert point_in_polygon(-1.0, 2.0, SQUARE) is False

    def test_concave_notch_is_outside(self) -> None:
        # Point in the "missing" corner of the L-shape
        assert point_in_polygon(3.0, 3.0, L_SHAPE) is False

    def test_concave_arms_are_inside(self) -> None:
        assert point_in_polygon(1.0, 3.0, L_SHAPE) is True
        assert point_in_polygon(3.0, 1.0, L_SHAPE) is True

    def test_empty_polygon_is_outside(self) -> None:
        assert point_in_polygon(0.0, 0.0, []) is False

    def test_degenerate_line_is_outside(self) -> None:
        assert point_in_polygon(0.5, 0.0, [(0.0, 0.0), (1.0, 0.0)]) is False

    def test_counterclockwise_and_clockwise_winding_give_same_result(self) -> None:
        ccw = SQUARE
        cw = list(reversed(SQUARE))
        for x in (0.5, 1.5, 3.5):
            for y in (0.5, 2.0, 3.5):
                assert point_in_polygon(x, y, ccw) == point_in_polygon(x, y, cw)


class TestNearOutline:
    @pytest.mark.parametrize(
        ("x", "y", "near"),
        [
            (-0.4, 2.0, True),
            (0.4, 2.0, True),
            (-0.6, 2.0, False),
            (2.0, 2.0, False),
            (-0.3, -0.3, True),
            (-0.4, -0.4, False),
            (5.0, 0.0, False),
        ],
    )
    def test_measures_to_the_nearest_edge_or_corner(self, x: float, y: float, near: bool) -> None:
        assert near_outline(x, y, SQUARE, 0.5) is near
        assert near_outline(x, y, list(reversed(SQUARE)), 0.5) is near

    def test_two_corners_on_one_spot_are_no_obstacle(self) -> None:
        doubled = [SQUARE[0], *SQUARE]
        assert near_outline(-0.4, 0.0, doubled, 0.5) is True
        assert near_outline(-0.6, 0.0, doubled, 0.5) is False


_EYE = (2.0, -10.0, 8.0)


@pytest.mark.parametrize(
    ("point", "hidden"),
    [
        ((2.0, 0.0, 0.0), False),
        ((2.0, 4.0, 0.0), True),
        ((4.0, 4.0, 0.0), True),
        ((0.0, 0.0, 0.5), False),
        ((4.0, 4.0, 0.5), True),
        ((4.0, 4.0, 1.0), False),
        ((2.0, 2.0, 1.0), False),
        ((2.0, 5.0, 0.0), True),
        ((2.0, 9.0, 0.0), False),
    ],
    ids=[
        "near floor edge",
        "far floor edge",
        "far floor corner",
        "near corner post",
        "far corner post",
        "far top corner",
        "on the top",
        "floor in its shadow",
        "floor beyond its shadow",
    ],
)
def test_a_solid_zone_hides_what_lies_behind_it_from_the_camera(
    point: tuple[float, float, float], hidden: bool
) -> None:
    assert hidden_by_zone(point, _EYE, SQUARE, 0.0, 1.0) is hidden


@pytest.mark.parametrize(
    ("point", "eye", "hidden"),
    [
        ((2.0, 2.2, 0.0), (10.0, -2.0, 2.0), True),
        ((2.0, 3.5, 0.0), (10.0, 6.0, 2.0), False),
    ],
    ids=["behind the other arm", "seen through the notch"],
)
def test_a_side_facing_the_camera_can_still_be_hidden_by_the_zones_other_arm(
    point: tuple[float, float, float], eye: tuple[float, float, float], hidden: bool
) -> None:
    """The inner side of the L faces the camera in both cases; only the first sight line crosses the other arm."""
    assert hidden_by_zone(point, eye, L_SHAPE, 0.0, 1.0) is hidden


@pytest.mark.parametrize(
    ("eye", "hidden"),
    [((2.0, -10.0, 0.5), True), ((2.0, -10.0, 3.0), False)],
    ids=["level with the zone", "level above it"],
)
def test_a_sight_line_level_with_the_ground_is_hidden_only_inside_the_zones_height(
    eye: tuple[float, float, float], hidden: bool
) -> None:
    assert hidden_by_zone((2.0, 6.0, eye[2]), eye, SQUARE, 0.0, 1.0) is hidden
