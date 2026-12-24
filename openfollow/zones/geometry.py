# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Pure-function polygon geometry helpers for the zone trigger engine."""

from __future__ import annotations

from collections.abc import Sequence

Vertex = tuple[float, float]
Polygon = Sequence[Vertex]


def point_in_polygon(px: float, py: float, vertices: Polygon) -> bool:
    """Test whether (px, py) lies inside the polygon via ray casting."""
    n = len(vertices)
    if n < 3:
        return False

    inside = False
    x1, y1 = vertices[n - 1]
    for i in range(n):
        x2, y2 = vertices[i]
        if (y1 > py) != (y2 > py):
            x_intersect = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px < x_intersect:
                inside = not inside
        x1, y1 = x2, y2
    return inside


def polygon_signed_area(vertices: Polygon) -> float:
    """Shoelace signed area (positive = counter-clockwise)."""
    n = len(vertices)
    total = 0.0
    x1, y1 = vertices[n - 1]
    for i in range(n):
        x2, y2 = vertices[i]
        total += (x1 * y2) - (x2 * y1)
        x1, y1 = x2, y2
    return total * 0.5


def near_outline(px: float, py: float, vertices: Polygon, reach: float) -> bool:
    """Whether (px, py) lies within ``reach`` of an edge of the polygon, on either side."""
    limit = reach * reach
    x1, y1 = vertices[-1]
    for x2, y2 in vertices:
        ex, ey = x2 - x1, y2 - y1
        length = ex * ex + ey * ey
        t = min(1.0, max(0.0, ((px - x1) * ex + (py - y1) * ey) / length)) if length > 0.0 else 0.0
        dx, dy = px - (x1 + t * ex), py - (y1 + t * ey)
        if dx * dx + dy * dy <= limit:
            return True
        x1, y1 = x2, y2
    return False


def hidden_by_zone(
    point: tuple[float, float, float],
    eye: tuple[float, float, float],
    vertices: Polygon,
    bottom: float,
    top: float,
) -> bool:
    """Whether the solid zone standing from ``bottom`` to ``top`` over ``vertices`` hides ``point`` from ``eye``.

    A point on the zone's own surface is hidden only when the sight line runs through the zone to reach it.
    """
    ex, ey, ez = eye
    dx, dy, dz = point[0] - ex, point[1] - ey, point[2] - ez
    if abs(dz) < 1e-12:
        if not bottom <= ez <= top:
            return False
        t0, t1 = 0.0, 1.0
    else:
        ta, tb = (bottom - ez) / dz, (top - ez) / dz
        t0, t1 = max(0.0, min(ta, tb)), min(1.0, max(ta, tb))
        if t1 - t0 < 1e-12:
            return False
    # The stretch of the sight line within the zone's height, in plan: hidden when any part of it is inside.
    ax, ay = ex + t0 * dx, ey + t0 * dy
    sx, sy = (t1 - t0) * dx, (t1 - t0) * dy
    cuts = [0.0, 1.0]
    n = len(vertices)
    for i in range(n):
        (cx, cy), (fx, fy) = vertices[i], vertices[(i + 1) % n]
        ux, uy = fx - cx, fy - cy
        den = sx * uy - sy * ux
        if abs(den) < 1e-12:
            continue
        s = ((cx - ax) * uy - (cy - ay) * ux) / den
        u = ((cx - ax) * sy - (cy - ay) * sx) / den
        if 0.0 < s < 1.0 and 0.0 <= u <= 1.0:
            cuts.append(s)
    cuts.sort()
    return any(
        b - a > 1e-9 and point_in_polygon(ax + sx * (a + b) / 2, ay + sy * (a + b) / 2, vertices)
        for a, b in zip(cuts, cuts[1:], strict=False)
    )
