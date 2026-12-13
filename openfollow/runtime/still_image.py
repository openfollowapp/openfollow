# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The Operator Screen while it shows a lost source's last picture, and the row when video returns."""

from __future__ import annotations

from typing import Any

from openfollow.runtime.overlay_layout import friendly_button_label, key_label

HEADLINE = "LIVE VIDEO LOST: SHOWING LAST RECEIVED IMAGE"
KEYS_LEAD = "Press"
KEYS_TAIL = "to open video source menu"
WAITING = "Waiting for the first image from the new source"
CARD_SCALE = 1.8

RECOVERED_FLAG = "video_recovered"
RECOVERED_ROW = ("success", "Video recovered")
RECOVERED_SHOW_S = 10.0


def showing_last_frame(app: Any) -> bool:
    """Whether the Operator Screen shows the last picture of a source whose video is lost."""
    receiver = getattr(app, "_video_receiver", None)
    return bool(receiver is not None and receiver.showing_last_frame)


def settings_keys(controller: Any, style: Any) -> tuple[str, ...]:
    """The bound Settings key and button, as their keycaps read; an unbound one is left out."""
    keys = []
    if controller.key_settings:
        keys.append(key_label(controller.key_settings))
    if controller.btn_settings:
        keys.append(friendly_button_label(controller.btn_settings, style))
    return tuple(keys)


class RecoveryNotice:
    """The "Video recovered" row: from the first frame after a still picture, for ``RECOVERED_SHOW_S``."""

    def __init__(self) -> None:
        self._lost = False
        self._since: float | None = None

    def row(self, *, held: bool, live: bool, cleared: bool, now: float) -> tuple[str, str] | None:
        """This frame's row; *live*: a frame arrived since the feed (re)started; *cleared*: no source is set."""
        if held:
            self._lost = True
            self._since = None
        elif cleared:
            self._lost = False
        elif self._lost and live:
            self._lost = False
            self._since = now
        if self._since is not None and now - self._since >= RECOVERED_SHOW_S:
            self._since = None
        return RECOVERED_ROW if self._since is not None else None
