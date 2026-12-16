# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
"""Which stage direction each axis of an output carries.

OpenFollow's stage frame is X stage left, Y upstage, Z up. An output's axis
settings (up axis, X/Y swap, per-axis flip) map it onto the axes a receiver
expects. Only the sending and receiving edges use this: ``marker.pos`` and
everything else inside stays in the stage frame.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

Vec3 = tuple[float, float, float]

AXES_UP_Z = "z"
AXES_UP_CHOICES = (AXES_UP_Z, "y_toward_audience", "y_upstage")
AXES_UP_LABELS = {
    "z": "Z up (default)",
    "y_toward_audience": "Y up, Z toward the audience",
    "y_upstage": "Y up, Z upstage",
}

# One (stage axis, sign) per wire axis.
_Row = tuple[int, float]
_Rows = tuple[_Row, _Row, _Row]
_IDENTITY_ROWS: _Rows = ((0, 1.0), (1, 1.0), (2, 1.0))
_UP_ROWS: dict[str, _Rows] = {
    "z": _IDENTITY_ROWS,
    "y_toward_audience": ((0, 1.0), (2, 1.0), (1, -1.0)),
    "y_upstage": ((0, 1.0), (2, 1.0), (1, 1.0)),
}
_WIRE = "XYZ"
_STAGE_NAMES = (("Stage left", "Stage right"), ("Upstage", "Downstage"), ("Up", "Down"))


@dataclass(frozen=True)
class AxisMap:
    """A signed permutation from the stage frame to an output's wire axes."""

    rows: _Rows = _IDENTITY_ROWS

    @classmethod
    def from_settings(cls, up: str, swap_xy: bool, flip_x: bool, flip_y: bool, flip_z: bool) -> AxisMap:
        """Up axis first, then the X/Y swap, then each flip, all on the wire axes."""
        rows = list(_UP_ROWS.get(up, _IDENTITY_ROWS))
        if swap_xy:
            rows[0], rows[1] = rows[1], rows[0]
        for i, flip in enumerate((flip_x, flip_y, flip_z)):
            if flip:
                rows[i] = (rows[i][0], -rows[i][1])
        return cls((rows[0], rows[1], rows[2]))

    @classmethod
    def from_code(cls, code: object) -> AxisMap | None:
        """Parse :attr:`code`; ``None`` for anything that is not a signed permutation."""
        if not isinstance(code, str):
            return None
        parts = code.split(",")
        if len(parts) != 3:
            return None
        rows: list[_Row] = []
        for part in parts:
            sign = -1.0 if part.startswith("-") else 1.0
            letter = part[1:] if part.startswith("-") else part
            if letter not in ("X", "Y", "Z"):
                return None
            rows.append((_WIRE.index(letter), sign))
        if sorted(axis for axis, _ in rows) != [0, 1, 2]:
            return None
        return cls((rows[0], rows[1], rows[2]))

    @property
    def code(self) -> str:
        """Compact form, one signed stage axis per wire axis: ``"X,Z,-Y"``."""
        return ",".join(("-" if sign < 0 else "") + _WIRE[axis] for axis, sign in self.rows)

    @property
    def is_identity(self) -> bool:
        return self.rows == _IDENTITY_ROWS

    @property
    def determinant(self) -> float:
        """+1 keeps handedness, -1 mirrors it."""
        perm = [axis for axis, _ in self.rows]
        inversions = sum(1 for i in range(3) for j in range(i + 1, 3) if perm[i] > perm[j])
        det = -1.0 if inversions % 2 else 1.0
        for _, sign in self.rows:
            det *= sign
        return det

    def to_wire(self, v: Vec3) -> Vec3:
        if self.is_identity:
            return v
        (a, sa), (b, sb), (c, sc) = self.rows
        return (sa * v[a], sb * v[b], sc * v[c])

    def from_wire(self, v: Vec3) -> Vec3:
        if self.is_identity:
            return v
        out = [0.0, 0.0, 0.0]
        for wire_value, (axis, sign) in zip(v, self.rows, strict=True):
            out[axis] = sign * wire_value
        return (out[0], out[1], out[2])

    def orientation_to_wire(self, v: Vec3) -> Vec3:
        """An axis-angle rotation vector is a pseudo-vector: a mirror reverses its sense."""
        x, y, z = self.to_wire(v)
        det = self.determinant
        return (det * x, det * y, det * z) if det < 0 else (x, y, z)

    def sent_as(self) -> tuple[tuple[str, str], ...]:
        """Each wire axis and the stage direction it carries: ``("Y", "Up")``."""
        return tuple((_WIRE[i], _STAGE_NAMES[axis][0 if sign > 0 else 1]) for i, (axis, sign) in enumerate(self.rows))


IDENTITY = AxisMap()

# The status badge holds about this many characters per row.
PSN_AXES_ROW_MAX_CHARS = 42
PSN_AXES_STEP = "Set the same axes under PSN Output → Advanced on every station."


def _peer_label(peer: Mapping[str, str]) -> str:
    return peer.get("name") or peer.get("ip") or "another station"


def psn_axes_row(peers: Sequence[Mapping[str, str]]) -> tuple[str, str] | None:
    """The status-badge row for stations on other PSN axes; ``None`` while there are none."""
    if not peers:
        return None
    more = f" and {len(peers) - 1} more" if len(peers) > 1 else ""
    name = _peer_label(peers[0])
    room = PSN_AXES_ROW_MAX_CHARS - len("PSN axes differ: ") - len(more)
    if len(name) > room:
        name = name[: max(room - 1, 1)].rstrip() + "…"
    return "caution", f"PSN axes differ: {name}{more}"


def psn_axes_alert(peers: Sequence[Mapping[str, str]]) -> tuple[str, str] | None:
    """The Live Statistics notice and its step; ``None`` while every station agrees."""
    if not peers:
        return None
    return f"PSN axes differ from {', '.join(_peer_label(peer) for peer in peers)}.", PSN_AXES_STEP
