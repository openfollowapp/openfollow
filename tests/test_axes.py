# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
"""Output axes: which stage direction each wire axis carries."""

from __future__ import annotations

import itertools

import numpy as np
import pytest

from openfollow.axes import IDENTITY, PSN_AXES_STEP, AxisMap, psn_axes_alert, psn_axes_row

pytestmark = pytest.mark.unit

# 1 m stage left, 2 m upstage, 3 m up.
_STAGE = (1.0, 2.0, 3.0)


def _settings(up: str = "z", swap: bool = False, fx: bool = False, fy: bool = False, fz: bool = False) -> AxisMap:
    return AxisMap.from_settings(up, swap, fx, fy, fz)


def _every_signed_permutation() -> list[AxisMap]:
    return [
        AxisMap(tuple(zip(perm, signs, strict=True)))  # type: ignore[arg-type]
        for perm in itertools.permutations(range(3))
        for signs in itertools.product((1.0, -1.0), repeat=3)
    ]


def _matrix(axes: AxisMap) -> np.ndarray:
    m = np.zeros((3, 3))
    for wire, (stage, sign) in enumerate(axes.rows):
        m[wire, stage] = sign
    return m


def _rotation(r: tuple[float, float, float]) -> np.ndarray:
    """Rodrigues: the rotation an axis-angle vector describes."""
    v = np.array(r)
    angle = float(np.linalg.norm(v))
    k = v / angle
    cross = np.array([[0.0, -k[2], k[1]], [k[2], 0.0, -k[0]], [-k[1], k[0], 0.0]])
    return np.eye(3) + np.sin(angle) * cross + (1.0 - np.cos(angle)) * cross @ cross


def test_the_default_settings_send_the_stage_frame_untouched() -> None:
    axes = _settings()
    assert axes == IDENTITY
    assert axes.code == "X,Y,Z"
    assert axes.to_wire(_STAGE) == _STAGE
    assert axes.from_wire(_STAGE) == _STAGE


@pytest.mark.parametrize(
    ("axes", "wire"),
    [
        (_settings("y_toward_audience"), (1.0, 3.0, -2.0)),
        (_settings("y_upstage"), (1.0, 3.0, 2.0)),
        (_settings(swap=True), (2.0, 1.0, 3.0)),
        (_settings(fx=True), (-1.0, 2.0, 3.0)),
        (_settings(fy=True), (1.0, -2.0, 3.0)),
        (_settings(fz=True), (1.0, 2.0, -3.0)),
        # The up axis first, then the swap, then the flips, all on the wire axes.
        (_settings("y_toward_audience", swap=True), (3.0, 1.0, -2.0)),
        (_settings("y_upstage", fz=True), (1.0, 3.0, -2.0)),
        (_settings("y_upstage", swap=True, fx=True), (-3.0, 1.0, 2.0)),
    ],
)
def test_a_stage_point_reaches_the_wire_on_the_chosen_axes(axes: AxisMap, wire: tuple[float, float, float]) -> None:
    assert axes.to_wire(_STAGE) == wire
    assert axes.from_wire(wire) == _STAGE


@pytest.mark.parametrize("up", ["sideways", "", "Z"])
def test_an_unknown_up_axis_keeps_z_up(up: str) -> None:
    assert _settings(up) == IDENTITY
    assert _settings(up, fx=True).code == "-X,Y,Z"


@pytest.mark.parametrize("axes", _every_signed_permutation(), ids=lambda a: a.code)
def test_every_signed_permutation_reads_back_what_it_sent(axes: AxisMap) -> None:
    assert axes.from_wire(axes.to_wire(_STAGE)) == _STAGE
    assert AxisMap.from_code(axes.code) == axes


@pytest.mark.parametrize("axes", _every_signed_permutation(), ids=lambda a: a.code)
def test_the_determinant_says_whether_the_axes_mirror(axes: AxisMap) -> None:
    assert axes.determinant == pytest.approx(np.linalg.det(_matrix(axes)))


@pytest.mark.parametrize("axes", _every_signed_permutation(), ids=lambda a: a.code)
def test_an_orientation_describes_the_same_rotation_on_the_wire(axes: AxisMap) -> None:
    stage_rotation = (0.3, -0.4, 0.5)
    m = _matrix(axes)
    expected = m @ _rotation(stage_rotation) @ m.T
    assert np.allclose(_rotation(axes.orientation_to_wire(stage_rotation)), expected)


@pytest.mark.parametrize(
    ("axes", "det"),
    [
        (IDENTITY, 1.0),
        (_settings("y_toward_audience"), 1.0),
        (_settings("y_upstage"), -1.0),
        (_settings(swap=True), -1.0),
        (_settings(fx=True), -1.0),
        (_settings(fx=True, fy=True), 1.0),
    ],
)
def test_the_presets_keep_or_mirror_handedness(axes: AxisMap, det: float) -> None:
    assert axes.determinant == det


@pytest.mark.parametrize(
    "code",
    [None, 3, "", "X,Y", "X,Y,Z,", "X,X,Z", "X,Y,W", "x,y,z", " X,Y,Z", "--X,Y,Z", "+X,Y,Z"],
)
def test_a_code_that_is_no_signed_permutation_is_refused(code: object) -> None:
    assert AxisMap.from_code(code) is None


@pytest.mark.parametrize(
    ("axes", "sent_as"),
    [
        (IDENTITY, (("X", "Stage left"), ("Y", "Upstage"), ("Z", "Up"))),
        (_settings("y_toward_audience"), (("X", "Stage left"), ("Y", "Up"), ("Z", "Downstage"))),
        (_settings("y_upstage", fx=True, fy=True), (("X", "Stage right"), ("Y", "Down"), ("Z", "Upstage"))),
    ],
)
def test_sent_as_names_the_stage_direction_of_each_wire_axis(
    axes: AxisMap, sent_as: tuple[tuple[str, str], ...]
) -> None:
    assert axes.sent_as() == sent_as


def test_no_differing_station_raises_no_row() -> None:
    assert psn_axes_row([]) is None
    assert psn_axes_alert([]) is None


def test_one_differing_station_is_named() -> None:
    peers = [{"name": "Stage Right", "ip": "192.0.2.7", "code": "X,Z,-Y"}]
    assert psn_axes_row(peers) == ("caution", "PSN axes differ: Stage Right")
    assert psn_axes_alert(peers) == ("PSN axes differ from Stage Right.", PSN_AXES_STEP)


def test_several_differing_stations_are_counted_on_the_badge_and_named_in_the_notice() -> None:
    peers = [
        {"name": "Balcony", "ip": "192.0.2.7", "code": "X,Z,-Y"},
        {"name": "", "ip": "192.0.2.8", "code": "X,Z,Y"},
        {"name": "Truss", "ip": "192.0.2.9", "code": "-X,Y,Z"},
    ]
    assert psn_axes_row(peers) == ("caution", "PSN axes differ: Balcony and 2 more")
    assert psn_axes_alert(peers) == ("PSN axes differ from Balcony, 192.0.2.8, Truss.", PSN_AXES_STEP)


def test_a_long_station_name_is_cut_so_the_badge_row_keeps_its_count() -> None:
    peers = [{"name": "Downstage Centre Follow Spot Station", "ip": "192.0.2.7"}, {"name": "B"}, {"name": "C"}]
    _level, row = psn_axes_row(peers)  # type: ignore[misc]
    assert row == "PSN axes differ: Downstage Cen… and 2 more"
    assert len(row) == 42
