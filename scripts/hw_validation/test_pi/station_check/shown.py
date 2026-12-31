# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Who may see a picture of HDMI: it has the class of the video and the data it was taken with."""

from __future__ import annotations

from . import testdata

# From the one anybody may see to the one that stays on the test Pi.
RELEASED, ROOM, INTERNAL = CLASSES = ("released", "room camera", "internal")
CAMERAS = ("rtsp", "picam", "v4l2")
_DATA = {"free": RELEASED, "anonymised": RELEASED, "internal": INTERNAL}


def strictest(*classes: str) -> str:
    return max(classes, key=CLASSES.index)


def of_video(kind: str, media: str) -> str:
    """The class of a video source of the station. Whatever is not known to be harmless is internal."""
    if kind == "testpattern" and media.startswith("default:"):  # the pictures OpenFollow brings
        return RELEASED
    return ROOM if kind in CAMERAS else INTERNAL


def of_data(name: str) -> str:
    return _DATA[testdata.class_of(name)] if name else RELEASED
