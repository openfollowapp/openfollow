# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The keys the lost-video card names, and when the "Video recovered" row shows."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openfollow.button_names import ButtonNameStyle
from openfollow.runtime.still_image import (
    RECOVERED_ROW,
    RECOVERED_SHOW_S,
    RecoveryNotice,
    settings_keys,
    showing_last_frame,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("key", "button", "keys"),
    [
        pytest.param("m", "BACK", ("M", "Back"), id="both"),
        pytest.param("", "BACK", ("Back",), id="button-only"),
        pytest.param("Numpad5", "", ("Num5",), id="key-only"),
        pytest.param("", "", (), id="none"),
    ],
)
def test_an_unbound_side_is_left_out(key: str, button: str, keys: tuple[str, ...]) -> None:
    controller = SimpleNamespace(key_settings=key, btn_settings=button)
    assert settings_keys(controller, ButtonNameStyle.STANDARD) == keys


@pytest.mark.parametrize(
    ("receiver", "held"),
    [
        pytest.param(None, False, id="no-receiver"),
        pytest.param(SimpleNamespace(showing_last_frame=False), False, id="live"),
        pytest.param(SimpleNamespace(showing_last_frame=True), True, id="held"),
    ],
)
def test_showing_the_last_frame_is_the_receiver_s_word(receiver: object, held: bool) -> None:
    assert showing_last_frame(SimpleNamespace(_video_receiver=receiver)) is held


def test_video_returning_to_a_held_picture_shows_the_row_for_its_time() -> None:
    notice = RecoveryNotice()
    assert notice.row(held=True, live=True, cleared=False, now=0.0) is None
    assert notice.row(held=False, live=True, cleared=False, now=1.0) == RECOVERED_ROW
    assert notice.row(held=False, live=True, cleared=False, now=1.0 + RECOVERED_SHOW_S - 0.01) == RECOVERED_ROW
    assert notice.row(held=False, live=True, cleared=False, now=1.0 + RECOVERED_SHOW_S) is None
    assert notice.row(held=False, live=True, cleared=False, now=50.0) is None


def test_losing_video_again_clears_the_row_and_the_next_return_shows_it_afresh() -> None:
    notice = RecoveryNotice()
    notice.row(held=True, live=True, cleared=False, now=0.0)
    notice.row(held=False, live=True, cleared=False, now=1.0)
    assert notice.row(held=True, live=True, cleared=False, now=2.0) is None
    assert notice.row(held=False, live=True, cleared=False, now=9.0) == RECOVERED_ROW
    assert notice.row(held=False, live=True, cleared=False, now=9.0 + RECOVERED_SHOW_S - 0.01) == RECOVERED_ROW


def test_a_source_cleared_after_a_held_picture_owes_no_row_to_the_next_one() -> None:
    notice = RecoveryNotice()
    notice.row(held=True, live=False, cleared=False, now=0.0)
    notice.row(held=False, live=False, cleared=True, now=1.0)
    assert notice.row(held=False, live=True, cleared=False, now=2.0) is None


def test_no_row_without_a_held_picture() -> None:
    notice = RecoveryNotice()
    notice.row(held=False, live=False, cleared=False, now=0.0)
    assert notice.row(held=False, live=True, cleared=False, now=1.0) is None


def test_a_held_picture_dropped_without_a_frame_waits_for_the_first_frame() -> None:
    notice = RecoveryNotice()
    notice.row(held=True, live=False, cleared=False, now=0.0)
    assert notice.row(held=False, live=False, cleared=False, now=1.0) is None
    assert notice.row(held=False, live=False, cleared=False, now=2.0) is None
    assert notice.row(held=False, live=True, cleared=False, now=3.0) == RECOVERED_ROW
    assert notice.row(held=False, live=True, cleared=False, now=3.0 + RECOVERED_SHOW_S) is None
    assert notice.row(held=False, live=True, cleared=False, now=50.0) is None
