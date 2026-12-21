# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The viewer stream: a second PSN stream, for OpenFollow stations only.

Each station sends every marker it controls with the output position as position
and the operator position as target position, in the stage frame, so another
station can draw a viewed marker where its operator steers it, with the output
beside it. Group and port are fixed and apart from the PSN output's.
"""

from __future__ import annotations

VIEWER_GROUP = "239.255.50.51"
VIEWER_PORT = 50507
VIEWER_SUFFIX = " Viewer"
# PSN's system name limit, the same cap ``psn_system_name`` is held to.
SYSTEM_NAME_MAX_CHARS = 64


def viewer_system_name(system_name: str) -> str:
    """*system_name* with the viewer suffix, the name shortened to fit, never the suffix."""
    room = SYSTEM_NAME_MAX_CHARS - len(VIEWER_SUFFIX)
    return system_name[:room].rstrip() + VIEWER_SUFFIX
