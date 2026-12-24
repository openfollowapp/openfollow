# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""What a marker may be for every output to carry it."""

from __future__ import annotations

# PSN and RTTrPM carry the marker id as 16 bits.
MAX_MARKER_ID = 0xFFFF
# Furthest from the origin a position set as a number goes, per axis; anything past it is a slip.
MAX_REACH_M = 10_000.0
