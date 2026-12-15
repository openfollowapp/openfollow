# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Edge suggestions on synthetic frames: long smooth edges are offered, rims, corners and repeats are not."""

from __future__ import annotations

import numpy as np
import pytest

from openfollow.lens_model import C_BOUND, pull_back_to_valid
from openfollow.scene.edge_chains import (
    EDGE_MAP_WIDTH,
    MAX_CANDIDATES,
    MAX_EDGE_SCALE,
    candidate_sample_points,
    edge_map_scale,
    edge_map_size,
    find_edge_candidates,
)
from openfollow.scene.edge_snap import LINE_SAMPLE_FRACTIONS, NearEdge, end_search_radius, snap_line_to_edges
from openfollow.scene.solver import apply_overlay_distortion, invert_overlay_distortion
from tests._lens_band import cut_band, scaled_luma
from tests._lens_scene import Scene, Strip, render
from tests.test_edge_snap import BARREL, BRIGHT, DARK, STRAIGHT, H, W, distance_to_strip_centre, strip_frame

pytestmark = pytest.mark.unit

SCALE = edge_map_scale(W)
HALF_DIAG = 0.5 * float(np.hypot(W, H))


def find(img, **kwargs):
    return find_edge_candidates(scaled_luma(img, SCALE), SCALE, W, H, **kwargs).candidates


def straight_strip(p0, p1, *, half_width: float = 7.0, bright: float = BRIGHT, base=None) -> np.ndarray:
    """A bright strip between two points on a dark floor, or added to ``base``; it ends at the points."""
    yy, xx = np.mgrid[0:H, 0:W]
    a, b = np.asarray(p0, dtype=np.float64), np.asarray(p1, dtype=np.float64)
    d = b - a
    t = np.clip(((xx - a[0]) * d[0] + (yy - a[1]) * d[1]) / float(d @ d), 0.0, 1.0)
    distance = np.hypot(xx - a[0] - t * d[0], yy - a[1] - t * d[1])
    img = np.where(distance <= half_width, bright, DARK).astype(np.float64)
    return img if base is None else np.maximum(base, img)


def noisy(img: np.ndarray, sigma: float = 4.0, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return np.clip(img + rng.normal(0.0, sigma, img.shape), 0, 255)


def ends_of(candidate) -> tuple[np.ndarray, np.ndarray]:
    return np.asarray(candidate.points[0]), np.asarray(candidate.points[-1])


# --------------------------------------------------------------------------- #
# Geometry
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("width", "scale"), [(320, 1), (1280, 1), (1281, 2), (1920, 2), (2560, 2), (3840, 3), (99999, MAX_EDGE_SCALE)]
)
def test_the_scale_brings_the_snapshot_under_the_map_width(width: int, scale: int) -> None:
    assert edge_map_scale(width) == scale
    assert width / scale <= EDGE_MAP_WIDTH or scale == MAX_EDGE_SCALE


@pytest.mark.parametrize(("w", "h", "scale", "size"), [(1920, 1080, 2, (960, 540)), (1279, 719, 2, (640, 360))])
def test_the_scaled_size_rounds_up(w: int, h: int, scale: int, size: tuple[int, int]) -> None:
    assert edge_map_size(w, h, scale) == size


def test_sample_points_sit_at_fractions_of_the_arc_length() -> None:
    pts = candidate_sample_points([(0.0, 0.0), (10.0, 0.0), (10.0, 10.0)], (0.0, 0.5, 0.75, 1.0))
    assert pts == [(0.0, 0.0), (10.0, 0.0), (10.0, 5.0), (10.0, 10.0)]


def test_sample_points_of_a_point_stay_on_it() -> None:
    assert candidate_sample_points([(3.0, 4.0), (3.0, 4.0)], LINE_SAMPLE_FRACTIONS) == [(3.0, 4.0)] * 5


# --------------------------------------------------------------------------- #
# What is offered
# --------------------------------------------------------------------------- #


def test_a_bowed_edge_is_offered_with_its_points_on_it() -> None:
    p0, p1 = (90.0, 1010.0), (1830.0, 990.0)
    found = find(noisy(strip_frame(p0, p1, BARREL, noise=0.0)))
    assert found, "the strip's edge was not offered"
    best = found[0]
    assert best.length > 0.8 * np.hypot(p1[0] - p0[0], p1[1] - p0[1])
    samples = candidate_sample_points(best.points, LINE_SAMPLE_FRACTIONS)
    distance = distance_to_strip_centre(samples, p0, p1, BARREL)
    # All five on one edge of the strip, each within the scaled pixel the map resolves.
    assert np.all(np.sign(distance) == np.sign(distance[0]))
    np.testing.assert_allclose(np.abs(distance), 7.0, atol=SCALE + 1.0)


def test_an_offered_edge_snaps_at_full_resolution() -> None:
    """Tapping a suggestion traces a line from its ends, which the band snap then refines."""
    p0, p1 = (90.0, 1010.0), (1830.0, 990.0)
    img = noisy(strip_frame(p0, p1, BARREL, noise=0.0))
    samples = candidate_sample_points(find(img)[0].points, LINE_SAMPLE_FRACTIONS)
    pts = snap_line_to_edges(samples[0], samples[4], cut_band(img, samples[0], samples[4]), W, H)
    assert all(p.snapped for p in pts)
    np.testing.assert_allclose(
        np.abs(distance_to_strip_centre([[p.x, p.y] for p in pts], p0, p1, BARREL)), 7.0, atol=1.0
    )
    for p, click in ((pts[0], samples[0]), (pts[4], samples[4])):
        assert np.hypot(p.x - click[0], p.y - click[1]) <= end_search_radius(W)


def test_the_two_edges_of_a_strip_are_one_suggestion() -> None:
    assert len(find(straight_strip((200.0, 300.0), (1700.0, 330.0)))) == 1


def test_a_long_faint_line_is_offered_before_a_short_bright_one() -> None:
    """A line's worth to the fit grows with its length; brightness beyond clear adds nothing."""
    img = straight_strip((300.0, 300.0), (1500.0, 300.0), bright=DARK + 40.0)
    img = straight_strip((800.0, 780.0), (1100.0, 780.0), base=img, bright=BRIGHT)
    found = find(img)
    assert len(found) == 2
    assert found[0].length > 1000.0


def test_a_line_far_from_the_centre_is_offered_first() -> None:
    img = straight_strip((400.0, 540.0), (1500.0, 540.0))
    img = straight_strip((400.0, 60.0), (1500.0, 60.0), base=img)
    found = find(img)
    assert len(found) == 2
    assert abs(ends_of(found[0])[0][1] - 60.0) < 12.0


def test_a_crossing_offers_both_lines_whole() -> None:
    """Each line's edge is interrupted where the other strip covers it, and is joined across the gap."""
    img = straight_strip((300.0, 540.0), (1600.0, 540.0))
    img = straight_strip((960.0, 100.0), (960.0, 1000.0), base=img)
    found = find(img)
    assert len(found) == 2
    spans = sorted(
        (abs(float(ends_of(c)[1][0] - ends_of(c)[0][0])), abs(float(ends_of(c)[1][1] - ends_of(c)[0][1])))
        for c in found
    )
    assert spans[0][0] < 12.0 and spans[0][1] > 850.0
    assert spans[1][0] > 1250.0 and spans[1][1] < 12.0


def test_a_tape_grid_offers_its_lines_whole() -> None:
    img = np.full((H, W), DARK)
    for y in (300.0, 500.0, 700.0):
        img = straight_strip((200.0, y), (1700.0, y), base=img, half_width=3.0)
    for x in (400.0, 700.0, 1000.0, 1300.0):
        img = straight_strip((x, 150.0), (x, 850.0), base=img, half_width=3.0)
    found = find(img)
    assert len(found) == 7
    assert all(c.length > 650.0 for c in found)


def test_a_line_crossed_twice_is_joined_whatever_the_order_of_its_gaps() -> None:
    """The wider strip leaves the larger gap, so the right-hand gap closes first and the left joins a run."""
    img = straight_strip((200.0, 500.0), (1700.0, 500.0))
    img = straight_strip((600.0, 150.0), (600.0, 850.0), base=img, half_width=9.0)
    img = straight_strip((1300.0, 150.0), (1300.0, 850.0), base=img, half_width=3.0)
    found = find(img)
    assert len(found) == 3
    lengths = sorted(c.length for c in found)
    assert lengths[0] > 600.0 and lengths[1] > 600.0 and lengths[2] > 1400.0


def test_pieces_meeting_at_an_angle_are_not_joined() -> None:
    """A small gap between two straight strips that meet at 15 degrees: aligned enough to try, but no one line."""
    img = straight_strip((200.0, 500.0), (900.0, 500.0), half_width=3.0)
    img = straight_strip((910.0, 500.0), (1586.0, 681.0), base=img, half_width=3.0)
    found = find(img)
    assert len(found) == 2
    assert all(c.length < 800.0 for c in found)


def test_pieces_offset_sideways_are_not_joined() -> None:
    """Two collinear-looking strips a few pixels apart across the line are not one edge."""
    img = straight_strip((200.0, 500.0), (900.0, 500.0), half_width=3.0)
    img = straight_strip((930.0, 516.0), (1700.0, 516.0), base=img, half_width=3.0)
    found = find(img)
    assert len(found) == 2
    assert all(c.length < 800.0 for c in found)


SMALL = (960, 540)
LENSES = {"pinhole": (0.0, 0.0), "stage-camera": (-0.26, 0.05), "wide-lens": (-0.47, 0.25)}


def find_through(lens: tuple[float, float], *strips: Strip):
    """The suggestions for the strips seen through ``lens`` in a small picture."""
    img = render(Scene(list(strips)), lens, size=SMALL, noise=2.0)
    scale = edge_map_scale(SMALL[0])
    return find_edge_candidates(scaled_luma(img, scale), scale, *SMALL).candidates


@pytest.mark.parametrize(
    ("lens", "angle"),
    [("pinhole", 21.0), ("stage-camera", 0.0), ("stage-camera", 29.0), ("wide-lens", 13.0)],
)
def test_a_slanted_line_through_a_lens_is_joined_across_an_occlusion(lens: str, angle: float) -> None:
    """A slanted line bowed by the lens and cut by an occlusion: its pixel staircase is no step aside."""
    centre = np.array([480.0, 330.0])
    d = np.array([np.cos(np.radians(angle)), np.sin(np.radians(angle))])
    found = find_through(
        LENSES[lens],
        Strip(tuple(centre - 380.0 * d), tuple(centre - 3.0 * d), 1.5, BRIGHT),
        Strip(tuple(centre + 3.0 * d), tuple(centre + 380.0 * d), 1.5, BRIGHT),
    )
    assert len(found) == 1
    assert found[0].length > 600.0


@pytest.mark.parametrize("lens", list(LENSES))
def test_a_line_running_on_beside_another_is_not_joined_to_it(lens: str) -> None:
    """A deck seam and the riser seam that runs on a few pixels beside it, beyond a small gap, are two lines."""
    found = find_through(
        LENSES[lens],
        Strip((100.0, 400.0), (470.0, 400.0), 1.5, BRIGHT),
        Strip((482.0, 406.0), (862.0, 406.0), 1.5, BRIGHT),
    )
    assert len(found) == 2
    assert all(c.length < 450.0 for c in found)


def test_a_u_shape_is_cut_into_its_three_straight_sides() -> None:
    img = straight_strip((300.0, 200.0), (1600.0, 200.0))
    img = straight_strip((300.0, 200.0), (300.0, 900.0), base=img)
    img = straight_strip((1600.0, 200.0), (1600.0, 900.0), base=img)
    found = find(img)
    assert len(found) == 3
    for c in found:
        a, b = ends_of(c)
        # Each side runs along one axis only: no suggestion turns the corner.
        assert min(abs(a[0] - b[0]), abs(a[1] - b[1])) < 12.0


def test_edges_close_together_are_thinned_out_but_not_those_far_apart() -> None:
    treads = np.full((H, W), DARK)
    for k in range(5):
        treads = straight_strip((700.0, 700.0 + 40.0 * k), (1300.0, 700.0 + 40.0 * k), base=treads)
    assert 1 <= len(find(treads)) <= 2
    apart = np.full((H, W), DARK)
    for y in (150.0, 500.0, 850.0):
        apart = straight_strip((300.0, y), (1600.0, y), base=apart)
    assert len(find(apart)) == 3


def test_the_limit_caps_the_suggestions() -> None:
    img = np.full((H, W), DARK)
    for y in (150.0, 500.0, 850.0):
        img = straight_strip((300.0, y), (1600.0, y), base=img)
    assert len(find(img, limit=2)) == 2


def test_more_lines_than_the_cap_offer_the_cap() -> None:
    img = np.full((H, W), DARK)
    for x in (320.0, 960.0, 1600.0):
        for y in (120.0, 330.0, 540.0, 750.0, 960.0):
            img = straight_strip((x - 200.0, y), (x + 200.0, y), base=img)
    assert len(find(img)) == MAX_CANDIDATES


# --------------------------------------------------------------------------- #
# Thin lines, at the size a soft 720p camera is analysed at
# --------------------------------------------------------------------------- #

W720, H720 = 1280, 720


def one_pixel_lines(contrast: float, *, floor: float = 120.0) -> np.ndarray:
    """A 720p floor with a one-pixel seam across and one down, ``contrast`` above or below the floor."""
    yy, xx = np.mgrid[0:H720, 0:W720]
    img = np.full((H720, W720), floor)
    img[np.abs(yy - (400.0 + 0.03 * xx)) < 0.5] += contrast
    img[(np.abs(xx - (700.0 + 0.02 * yy)) < 0.5) & (yy > 100) & (yy < 650)] += contrast
    rng = np.random.default_rng(2)
    return np.clip(img + rng.normal(0.0, 1.5, img.shape), 0, 255)


def find_720(img: np.ndarray):
    assert edge_map_scale(W720) == 1
    return find_edge_candidates(img, 1, W720, H720).candidates


@pytest.mark.parametrize("contrast", [40.0, -40.0], ids=["bright-seam", "dark-seam"])
def test_a_one_pixel_seam_is_offered_whole(contrast: float) -> None:
    found = find_720(one_pixel_lines(contrast))
    assert len(found) == 2
    spans = sorted(
        (abs(float(ends_of(c)[1][0] - ends_of(c)[0][0])), abs(float(ends_of(c)[1][1] - ends_of(c)[0][1])))
        for c in found
    )
    assert spans[0][1] > 500.0 and spans[1][0] > 1200.0


def test_a_seam_under_the_weak_level_is_not_offered() -> None:
    assert find_720(one_pixel_lines(10.0)) == []


def test_a_step_edge_has_no_line_beside_it() -> None:
    """The flanks of a step curve too, but carry the gradient: only the step itself is offered."""
    yy, xx = np.mgrid[0:H720, 0:W720]
    halves = np.where(yy < 360 + 0.05 * xx, 60.0, 180.0)
    result = find_edge_candidates(halves, 1, W720, H720)
    assert len(result.candidates) == 1
    ys, xs = np.nonzero(result.edge_map)
    assert np.all(np.abs(ys - (360.0 + 0.05 * xs)) <= 2.0)


@pytest.mark.parametrize(("upper", "lower"), [(60.0, 180.0), (180.0, 60.0)], ids=["darker-above", "brighter-above"])
def test_a_step_edge_is_offered_with_its_contrast_side(upper: float, lower: float) -> None:
    """The snap keeps a used suggestion on its own side of the contrast: luma rising or falling along the
    normal of the chord from its first point to its last."""
    yy, xx = np.mgrid[0:H720, 0:W720]
    img = np.where(yy < 360 + 0.05 * xx, upper, lower)
    (found,) = find_edge_candidates(img, 1, W720, H720).candidates
    a, b = ends_of(found)
    tangent = (b - a) / np.linalg.norm(b - a)
    normal = np.array([-tangent[1], tangent[0]])
    mid = np.asarray(candidate_sample_points(found.points, LINE_SAMPLE_FRACTIONS)[2])
    before, after = (img[int(round(p[1])), int(round(p[0]))] for p in (mid - 6.0 * normal, mid + 6.0 * normal))
    assert found.polarity == int(np.sign(after - before))


@pytest.mark.parametrize("contrast", [40.0, -40.0], ids=["bright-seam", "dark-seam"])
def test_a_used_seam_snaps_onto_one_side_of_it(contrast: float) -> None:
    img = one_pixel_lines(contrast)
    across = max(find_720(img), key=lambda c: abs(ends_of(c)[1][0] - ends_of(c)[0][0]))
    samples = candidate_sample_points(across.points, LINE_SAMPLE_FRACTIONS)
    near = NearEdge(tuple(samples), across.polarity)
    band = cut_band(img, samples[0], samples[4])
    pts = snap_line_to_edges(samples[0], samples[4], band, W720, H720, near=near)
    assert all(p.snapped for p in pts)
    off = np.array([p.y - (400.0 + 0.03 * p.x) for p in pts])
    assert np.all(np.abs(off) < 1.5)
    assert np.ptp(off) < 0.6


# --------------------------------------------------------------------------- #
# What is not offered
# --------------------------------------------------------------------------- #


def test_a_spotlight_rim_is_not_offered() -> None:
    yy, xx = np.mgrid[0:H, 0:W]
    disc = np.where(np.hypot(xx - 900.0, yy - 500.0) <= 150.0, BRIGHT, DARK)
    assert find(disc) == []


def _off_curve(points, curve: np.ndarray) -> np.ndarray:
    """Each point's distance (px) from the polyline ``curve``."""
    pts = np.asarray(points, dtype=np.float64)
    a, d = curve[:-1], np.diff(curve, axis=0)
    t = np.clip(np.einsum("pij,ij->pi", pts[:, None, :] - a, d) / np.einsum("ij,ij->i", d, d), 0.0, 1.0)
    return np.linalg.norm(pts[:, None, :] - a - t[:, :, None] * d, axis=2).min(axis=1)


@pytest.mark.parametrize(
    "lens",
    [(-0.527, -0.069, 0.0, 0.0), (-0.3, -0.3, 0.0, 0.0), (-0.527, -0.069, 80.0 / HALF_DIAG, 50.0 / HALF_DIAG)],
    ids=["126-degree", "corner-heavy", "126-degree-off-centre"],
)
def test_a_line_along_the_top_edge_of_a_wide_lens_is_offered_and_snapped(lens) -> None:
    """Across the whole picture just under its top edge the line sags a tenth of its chord and more."""
    mid = invert_overlay_distortion(np.array([[960.0, 30.0]]), W, H, *lens)[0]
    img = render(Scene([Strip((mid[0] - 6000.0, mid[1]), (mid[0] + 6000.0, mid[1]), 4.0, BRIGHT)]), lens, noise=3.0)
    xs = np.linspace(mid[0] - 6000.0, mid[0] + 6000.0, 20001)
    curve = apply_overlay_distortion(np.column_stack([xs, np.full_like(xs, mid[1])]), W, H, *lens)
    found = find(img)
    assert len(found) == 1
    assert found[0].length > 1900.0
    assert np.all(_off_curve(found[0].points, curve) < 6.0)
    samples = candidate_sample_points(found[0].points, LINE_SAMPLE_FRACTIONS)
    pts = snap_line_to_edges(samples[0], samples[4], cut_band(img, samples[0], samples[4]), W, H)
    on = [(p.x, p.y) for p in pts if p.snapped]
    assert len(on) >= 4
    assert np.all(_off_curve(on, curve) < 6.0)


@pytest.mark.parametrize(("radius", "span_deg"), [(1000.0, 110.0), (800.0, 120.0), (1500.0, 80.0)])
def test_a_wide_arc_is_never_offered_whole(radius: float, span_deg: float) -> None:
    # A round truss or a curved stage front: gently curved at its middle, as a line near a
    # wide lens's corner is, but sagging a quarter of its length from its own chord. A short
    # piece of it bows like a line and may be offered; the arc may not.
    yy, xx = np.mgrid[0:H, 0:W]
    centre_y = 120.0 + radius
    angle = np.degrees(np.arctan2(xx - 960.0, centre_y - yy))
    on_arc = (np.abs(np.hypot(xx - 960.0, yy - centre_y) - radius) <= 7.0) & (np.abs(angle) <= span_deg / 2)
    arc_length = radius * np.radians(span_deg)
    assert all(c.length < 0.3 * arc_length for c in find(np.where(on_arc, BRIGHT, DARK)))


def _widest_straight_sag(a, b) -> float:
    """How far (px) a straight line seen from ``a`` to ``b`` strays from its chord through the slider ends,
    each with its lens centre at the picture's centre or on the edge of its bound, pulled back to valid."""
    a, b = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    normal = np.array([a[1] - b[1], b[0] - a[0]]) / np.hypot(*(b - a))
    widest = 0.0
    for k1, k2 in ((-1.0, 0.0), (0.0, -0.8), (0.5, 0.0), (0.0, 0.3)):
        for x in (-1.0, 0.0, 1.0):
            for y in (-1.0, 0.0, 1.0):
                lens = pull_back_to_valid(k1, k2, C_BOUND * x, C_BOUND * y)
                ends = invert_overlay_distortion(np.array([a, b]), W, H, *lens)
                t = np.linspace(0.0, 1.0, 401)[:, None]
                seen = apply_overlay_distortion(ends[0] + t * (ends[1] - ends[0]), W, H, *lens)
                widest = max(widest, float(np.max(np.abs((seen - a) @ normal))))
    return widest


@pytest.mark.parametrize(("share", "offered"), [(0.9, True), (1.1, False)])
def test_an_arc_near_the_frame_edge_is_offered_up_to_the_margin_over_the_widest_lens(
    share: float, offered: bool
) -> None:
    # Near the top right corner a pincushion slider end with its centre off at the bound
    # bends a straight line the most; an arc bowing toward the centre by a share of that
    # times the margin is offered within it and not past it.
    a, b = np.array([1000.0, 30.0]), np.array([1880.0, 300.0])
    sag = share * 1.25 * _widest_straight_sag(a, b)
    chord = float(np.hypot(*(b - a)))
    inward = np.array([a[1] - b[1], b[0] - a[0]]) / chord
    inward *= np.sign(inward @ (np.array([W / 2.0, H / 2.0]) - (a + b) / 2.0))
    radius = (chord * chord / 4.0 + sag * sag) / (2.0 * sag)
    centre = (a + b) / 2.0 + inward * (sag - radius)
    yy, xx = np.mgrid[0:H, 0:W]
    rel_x, rel_y = xx - centre[0], yy - centre[1]
    angle = np.arctan2(rel_x * inward[1] - rel_y * inward[0], rel_x * inward[0] + rel_y * inward[1])
    on_arc = (np.abs(np.hypot(rel_x, rel_y) - radius) <= 4.0) & (np.abs(angle) <= np.arcsin(chord / 2.0 / radius))
    found = find(np.where(on_arc, BRIGHT, DARK))
    assert (len(found) == 1 and found[0].length > chord) is offered


def test_a_wavy_edge_is_not_offered() -> None:
    yy, xx = np.mgrid[0:H, 0:W]
    wave = np.where(yy > 500.0 + 8.0 * np.sin(2.0 * np.pi * xx / 600.0), BRIGHT, DARK)
    assert find(wave) == []


def test_a_short_edge_is_not_offered() -> None:
    assert find(straight_strip((900.0, 300.0), (1050.0, 300.0))) == []
    assert len(find(straight_strip((800.0, 300.0), (1100.0, 300.0)))) == 1


@pytest.mark.parametrize("contrast", [12.0, 20.0], ids=["below-the-weak-level", "weak-but-never-strong"])
def test_a_faint_edge_is_not_offered(contrast: float) -> None:
    assert find(straight_strip((200.0, 300.0), (1700.0, 330.0), bright=DARK + contrast)) == []


def bars(width: int, height: int) -> np.ndarray:
    """Rows of short bars, the texture of a perforated panel or an LED wall."""
    img = np.full((height, width), 40.0)
    for y in range(8, height - 8, 16):
        for x0 in range(4, width - 34, 36):
            img[y : y + 2, x0 : x0 + 30] = 220.0
    return img


def test_a_textured_picture_costs_no_more_memory_than_a_flat_one() -> None:
    # Every bar is a piece; pairing each piece's ends with every other's took gigabytes.
    import tracemalloc

    def peak(img: np.ndarray) -> int:
        tracemalloc.start()
        try:
            find_edge_candidates(img, 1, img.shape[1], img.shape[0])
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    assert peak(bars(640, 360)) < 1.5 * peak(np.full((360, 640), 40.0))


def test_noise_alone_offers_nothing() -> None:
    assert find(noisy(np.full((H, W), DARK), sigma=6.0)) == []


def test_the_picture_border_is_no_edge() -> None:
    yy, xx = np.mgrid[0:H, 0:W]
    halves = np.where(xx < 960, BRIGHT, DARK)
    found = find(halves)
    assert len(found) == 1
    a, b = ends_of(found[0])
    assert abs(a[0] - 960.0) < 6.0 and abs(b[0] - 960.0) < 6.0


def test_the_edge_map_marks_the_strip_only() -> None:
    p0, p1 = (200.0, 300.0), (1700.0, 330.0)
    result = find_edge_candidates(scaled_luma(straight_strip(p0, p1), SCALE), SCALE, W, H)
    ys, xs = np.nonzero(result.edge_map)
    assert len(ys) > 500
    marked = np.column_stack([xs, ys]) * SCALE + (SCALE - 1) / 2.0
    # Away from the strip's rounded ends, every marked cell lies on one of its two edges.
    along = (marked[:, 0] - p0[0]) / (p1[0] - p0[0])
    between = (along > 0.02) & (along < 0.98)
    assert between.sum() > 400
    distance = distance_to_strip_centre(marked[between], p0, p1, STRAIGHT)
    assert np.all(np.abs(np.abs(distance) - 7.0) <= 2.0 * SCALE)
    assert result.edge_map.dtype == np.uint8
    flat = find_edge_candidates(scaled_luma(np.full((H, W), DARK), SCALE), SCALE, W, H)
    assert not flat.edge_map.any() and flat.candidates == []


# --------------------------------------------------------------------------- #
# Letterbox and pillarbox bars
# --------------------------------------------------------------------------- #

FLOOR = 120.0
PILLARBOX = (240, 0, 1680, 1080)
LETTERBOX = (0, 140, 1920, 940)


def boxed(box, *, bar=0.0, bar_noise: float = 0.0, seed: int = 0) -> np.ndarray:
    """A lit picture inside ``box`` (x0, y0, x1, y1) with a dark strip across it and one down it, ``bar`` around it."""
    x0, y0, x1, y1 = box
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:H, 0:W]
    across = (np.abs(yy - (y0 + y1) / 2.0) <= 7.0) & (xx > x0 + 0.1 * (x1 - x0)) & (xx < x1 - 0.1 * (x1 - x0))
    down = (np.abs(xx - (x0 + (x1 - x0) / 3.0)) <= 7.0) & (yy > y0 + 0.1 * (y1 - y0)) & (yy < y1 - 0.1 * (y1 - y0))
    picture = np.clip(np.where(across | down, DARK, FLOOR) + rng.normal(0.0, 4.0, (H, W)), 0, 255)
    bars = np.clip(bar + rng.normal(0.0, bar_noise, (H, W)), 0, 255)
    inside = (xx >= x0) & (xx < x1) & (yy >= y0) & (yy < y1)
    return np.where(inside, picture, bars)


def ringing_bars(box) -> np.ndarray:
    """Black pillarbox bars whose last 12 px before the picture ring, as an upscaling filter leaves them."""
    x0, _, x1, _ = box
    ring = np.array([4.0, 9.0, 22.0, 17.0, 14.0, 16.0, 4.0, 9.0, 22.0, 17.0, 14.0, 16.0])
    bar = np.zeros(W)
    bar[x0 - ring.size : x0] = ring
    bar[x1 : x1 + ring.size] = ring[::-1]
    return bar[None, :]


def runs_along(candidate, *, x: float | None = None, y: float | None = None) -> bool:
    """Whether every point of the suggestion lies within a few pixels of the column ``x`` or the row ``y``."""
    pts = np.asarray(candidate.points)
    off = pts[:, 0] - x if x is not None else pts[:, 1] - y
    return bool(np.all(np.abs(off) <= 2.0 * SCALE + 2.0))


def box_edges(box) -> list[dict[str, float]]:
    """The picture's own edges inside the frame, where a bar meets it."""
    x0, y0, x1, y1 = box
    sides = [({"x": x0}, x0 > 0), ({"x": x1}, x1 < W), ({"y": y0}, y0 > 0), ({"y": y1}, y1 < H)]
    return [side for side, inside in sides if inside]


def offers_the_strips(found, box) -> bool:
    x0, y0, x1, y1 = box
    return any(runs_along(c, y=(y0 + y1) / 2.0 - 7.0) or runs_along(c, y=(y0 + y1) / 2.0 + 7.0) for c in found) and any(
        runs_along(c, x=x0 + (x1 - x0) / 3.0 - 7.0) or runs_along(c, x=x0 + (x1 - x0) / 3.0 + 7.0) for c in found
    )


@pytest.mark.parametrize(
    ("box", "bar", "bar_noise"),
    [
        (PILLARBOX, 0.0, 0.0),
        (LETTERBOX, 0.0, 0.0),
        ((240, 140, 1680, 940), 0.0, 0.0),
        # A network feed's own bars: near black, noisy, a few pixels off centre.
        ((244, 0, 1680, 1080), 12.0, 4.0),
        ((0, 139, 1920, 939), 12.0, 4.0),
        # A converter that places the picture 8 px off centre.
        ((236, 0, 1676, 1080), 0.0, 0.0),
        # A fill with a little banding across it is still one level.
        (PILLARBOX, 12.0 + 1.5 * np.sin(np.arange(W) / 3.0)[None, :], 0.0),
        # As off centre top to bottom as the pillarbox above is side to side.
        ((0, 136, 1920, 936), 0.0, 0.0),
        # An upscaled picture's scaler rings into the bars beside it.
        (PILLARBOX, ringing_bars(PILLARBOX), 0.0),
    ],
    ids=[
        "pillarbox",
        "letterbox",
        "windowbox",
        "noisy-pillarbox",
        "noisy-letterbox",
        "off-centre-pillarbox",
        "banded-pillarbox",
        "off-centre-letterbox",
        "ringing-pillarbox",
    ],
)
def test_no_suggestion_runs_along_the_bars_of_a_boxed_picture(box, bar: float, bar_noise: float) -> None:
    found = find(boxed(box, bar=bar, bar_noise=bar_noise))
    assert offers_the_strips(found, box)
    assert not [c for c in found for edge in box_edges(box) if runs_along(c, **edge)]


@pytest.mark.parametrize(
    ("box", "bar"),
    [
        # A black drape down one side, or two of different widths.
        ((300, 0, 1920, 1080), 0.0),
        ((300, 0, 1420, 1080), 0.0),
        # Dark sides that are uneven from top to bottom: the dark of the scene, not a bar.
        (PILLARBOX, np.linspace(0.0, 40.0, H)[:, None]),
        # Even sides that are not dark.
        (PILLARBOX, 80.0),
        (LETTERBOX, 80.0),
        # Two black drapes 40 px apart in width: too uneven for bars.
        ((300, 0, 1580, 1080), 0.0),
        # Bars 12 px apart in width, either way boxed: past what a converter's misplacement explains.
        ((234, 0, 1674, 1080), 0.0),
        ((0, 134, 1920, 934), 0.0),
        # Matching black masking, lit unevenly across its width: dark and even top to bottom, yet no bar.
        (PILLARBOX, np.interp(np.arange(W), [0, 240, 1680, W], [28.0, 4.0, 4.0, 28.0])[None, :]),
        # Such masking on one side beside a bar on the other: each side is judged.
        (PILLARBOX, np.interp(np.arange(W), [0, 240, 1680, W], [28.0, 4.0, 0.0, 0.0])[None, :]),
        (PILLARBOX, np.interp(np.arange(W), [0, 240, 1680, W], [0.0, 0.0, 4.0, 28.0])[None, :]),
    ],
    ids=[
        "one-drape",
        "two-drapes",
        "uneven-dark",
        "grey-sides",
        "grey-top-and-bottom",
        "two-drapes-close",
        "pillarbox-off-centre-past-tolerance",
        "letterbox-off-centre-past-tolerance",
        "masking-lit-across",
        "masking-left-only",
        "masking-right-only",
    ],
)
def test_a_dark_or_even_edge_of_the_picture_itself_is_offered(box, bar) -> None:
    found = find(boxed(box, bar=bar))
    assert offers_the_strips(found, box)
    for edge in box_edges(box):
        assert any(runs_along(c, **edge) for c in found), edge


@pytest.mark.parametrize(
    ("left", "right", "luma"), [(4, 4, 220.0), (4, 0, 0.0)], ids=["bright-strips", "one-thin-dark-strip"]
)
def test_an_edge_beside_the_frame_border_is_offered_without_bars(left: int, right: int, luma: float) -> None:
    img = np.full((H, W), FLOOR)
    img[:, :left] = luma
    img[:, W - right :] = luma
    assert any(runs_along(c, x=left) for c in find(img))


def test_a_bar_is_found_where_its_edge_blurs_into_a_dark_picture_edge() -> None:
    """An odd bar width shares a scaled column with the picture; a dark picture edge keeps that column dark."""
    box = (237, 0, 1683, 1080)
    img = boxed(box)
    img[:, 237:500] = img[:, 1420:1683] = 60.0
    found = find(img)
    assert offers_the_strips(found, box)
    assert not [c for c in found for edge in box_edges(box) if runs_along(c, **edge)]


def test_a_thin_line_along_the_edge_of_a_boxed_picture_is_no_suggestion() -> None:
    """A picture framed by a thin light line: the line is a ridge beside the bar, still no picture edge."""
    img = boxed(PILLARBOX)
    img[:, [240, 241, 1678, 1679]] = 230.0
    found = find(img)
    assert offers_the_strips(found, PILLARBOX)
    assert not [c for c in found for edge in box_edges(PILLARBOX) if runs_along(c, **edge)]


# --------------------------------------------------------------------------- #
# Input rules
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("scale", [0, MAX_EDGE_SCALE + 1])
def test_a_scale_outside_the_range_is_refused(scale: int) -> None:
    with pytest.raises(ValueError, match="scale"):
        find_edge_candidates(np.zeros((540, 960)), scale, W, H)


@pytest.mark.parametrize("shape", [(540, 961), (539, 960), (540, 960, 3), (960,)])
def test_a_luma_that_is_not_the_scaled_snapshot_is_refused(shape: tuple[int, ...]) -> None:
    with pytest.raises(ValueError, match="scaled"):
        find_edge_candidates(np.zeros(shape), 2, W, H)
