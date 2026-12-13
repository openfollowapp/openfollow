# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for the operator-message Cairo draw pass.

Uses the recording ``FakeCairo`` + ``FakeRenderer`` to assert against observable
draw calls (text strings, rectangles, chip arcs) without real rendering.
"""

from __future__ import annotations

from typing import Any

import cairo
import pytest

from openfollow.runtime import overlay_draw_style as style
from openfollow.runtime.overlay_draw_messages import (
    _truncate,
    draw_operator_messages,
    draw_station_cards,
)
from openfollow.runtime.overlay_state import OperatorMessageView, OverlayState
from tests._fake_cairo import FakeCairo, FakeRenderer

pytestmark = pytest.mark.unit


def _view(
    *,
    message: str = "Next cue",
    info: str = "",
    marker_id: int = 0,
    marker_name: str = "",
    marker_color: str = "#ee5a24",
    is_forever: bool = False,
    remaining_fraction: float = 0.5,
    headline: str = "",
    headline_level: str = "",
) -> OperatorMessageView:
    return OperatorMessageView(
        message=message,
        info=info,
        marker_id=marker_id,
        marker_name=marker_name,
        marker_color=marker_color,
        is_forever=is_forever,
        remaining_fraction=remaining_fraction,
        headline=headline,
        headline_level=headline_level,
    )


def _draw(
    views: list[OperatorMessageView],
    *,
    overflow: int = 0,
    position: str = "bottom",
    scale: float = 1.0,
    w: int = 1280,
    h: int = 720,
) -> FakeCairo:
    state = OverlayState()
    state.operator_messages = list(views)
    state.operator_message_overflow = overflow
    state.operator_message_position = position
    state.operator_message_scale = scale
    renderer = FakeRenderer(state=state)
    cr = FakeCairo()
    draw_operator_messages(renderer, cr, state, w, h)
    return cr


def test_empty_is_noop() -> None:
    cr = _draw([])
    assert cr.texts == []
    assert cr.fills == 0


def test_timed_broadcast_card_renders_message_and_bar() -> None:
    cr = _draw([_view(message="Next: SQ12", remaining_fraction=0.5)])
    assert cr.find_texts("Next: SQ12")
    # Countdown bar = track rectangle + remaining-fill rectangle.
    assert len(cr.rects) == 2


def test_timed_card_zero_remaining_skips_fill_rect() -> None:
    cr = _draw([_view(remaining_fraction=0.0)])
    # Only the track rectangle – no fill rectangle when nothing remains.
    assert len(cr.rects) == 1


def test_keyed_forever_card_shows_title_no_bar() -> None:
    cr = _draw([_view(message="Hold", marker_id=3, marker_name="Spot 3", is_forever=True)])
    assert cr.find_texts("Spot 3")  # marker title-bar name
    assert cr.find_texts("Hold")
    assert cr.rects == []  # forever → no countdown bar, no hint


def _headline_card() -> FakeCairo:
    return _draw(
        [_view(message="Latency test about to start", is_forever=True, headline="WARNING", headline_level="caution")]
    )


def test_a_headline_card_has_a_bar_in_the_caution_chip_fill_with_off_white_text_and_no_countdown() -> None:
    cr = _headline_card()
    assert ("rgba", *style.COLOR_CAUTION_FILL) in cr.calls
    title = cr.find_texts("WARNING")
    assert title and title[0].rgba == (*style.COLOR_TEXT, 1.0)
    assert cr.find_texts("Latency test about to start")
    assert cr.rects == []


def test_the_headline_bar_follows_the_caution_token(monkeypatch: pytest.MonkeyPatch) -> None:
    tuned = (0.612, 0.243, 0.0, 0.8)
    monkeypatch.setattr(style, "COLOR_CAUTION_FILL", tuned)
    assert ("rgba", *tuned) in _headline_card().calls


def test_a_headline_card_is_as_tall_as_a_marker_card() -> None:
    headline = _draw([_view(is_forever=True, headline="WARNING", headline_level="caution")])
    keyed = _draw([_view(is_forever=True, marker_id=4, marker_name="WARNING")])
    assert [(t.text, t.y) for t in headline.texts] == [(t.text, t.y) for t in keyed.texts]


def _r(values: Any) -> tuple[Any, ...]:
    return tuple(round(v, 2) for v in values)


def _what_lands(calls: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """Each fill and stroke with its path's bounds, each text and rectangle, with the colour and font they take."""
    out: list[tuple[Any, ...]] = []
    colour: tuple[Any, ...] = ()
    font: tuple[Any, ...] = ()
    at: tuple[Any, ...] = ()
    points: list[tuple[Any, ...]] = []
    for op, *args in calls:
        if op in ("rgb", "rgba"):
            colour = _r(args)
        elif op == "set_font_face":
            font = ("bold" if args[1] == cairo.FontWeight.BOLD else "normal",)
        elif op == "font_size":
            font = (*font[:1], args[0])
        elif op in ("move_to", "line_to"):
            at = _r(args)
            points.append(at)
        elif op == "show_text":
            out.append(("text", args[0], at, colour, font))
            points = []
        elif op == "rectangle":
            out.append(("rect", _r(args), colour))
        elif op in ("fill", "stroke") and points:
            xs, ys = [p[0] for p in points], [p[1] for p in points]
            out.append((op, _r((min(xs), min(ys), max(xs), max(ys))), colour))
            if op == "stroke":
                points = []
    return out


def test_a_broadcast_a_keyed_and_a_timed_keyed_card_draw_their_layout() -> None:
    state = OverlayState()
    state.operator_messages = [
        OperatorMessageView("Next: SQ12", "Stand by", 0, "", "", False, 0.4),
        OperatorMessageView("Hold", "detail", 3, "Spot 3", "#0652dd", True, 1.0),
        OperatorMessageView("Go", "", 7, "", "#f5f5f5", False, 0.9),
    ]
    state.operator_message_overflow = 2
    cr = FakeCairo()
    draw_operator_messages(FakeRenderer(state=state), cr, state, 1920, 1080)
    card = (0.03, 0.07, 0.05, 0.9)
    border = track = (1.0, 1.0, 1.0, 0.12)
    ink = (0.97, 0.96, 0.91)
    muted = (0.97, 0.96, 0.91, 0.68)
    assert _what_lands(cr.calls) == [
        ("fill", (730.0, 812.0, 1190.0, 877.0), card),
        ("stroke", (730.0, 812.0, 1190.0, 877.0), border),
        ("text", "Next: SQ12", (742.0, 835.0), ink, ("bold", 11.0)),
        ("text", "Stand by", (742.0, 851.0), muted, ("normal", 11.0)),
        ("rect", (742.0, 862.0, 436.0, 3.0), track),
        ("rect", (742.0, 862.0, 174.4, 3.0), (1.0, 0.74, 0.0)),
        ("fill", (730.0, 885.0, 1190.0, 957.0), card),
        ("stroke", (730.0, 885.0, 1190.0, 957.0), border),
        ("fill", (730.0, 885.0, 1190.0, 907.0), (0.02, 0.32, 0.87)),
        ("text", "Spot 3", (742.0, 900.95), (1.0, 1.0, 1.0), ("bold", 11.0)),
        ("text", "Hold", (742.0, 924.0), ink, ("bold", 11.0)),
        ("text", "detail", (742.0, 940.0), muted, ("normal", 11.0)),
        ("fill", (730.0, 965.0, 1190.0, 1030.0), card),
        ("stroke", (730.0, 965.0, 1190.0, 1030.0), border),
        ("fill", (730.0, 965.0, 1190.0, 987.0), (0.96, 0.96, 0.96)),
        ("text", "M7", (742.0, 980.95), (0.08, 0.08, 0.08), ("bold", 11.0)),
        ("text", "Go", (742.0, 1004.0), ink, ("bold", 11.0)),
        ("rect", (742.0, 1015.0, 436.0, 3.0), track),
        ("rect", (742.0, 1015.0, 392.4, 3.0), (0.96, 0.96, 0.96)),
        ("text", "+2 more", (936.9, 1049.0), muted, ("normal", 11.0)),
    ]


@pytest.mark.parametrize("position", ["bottom", "top"])
def test_the_station_s_card_keeps_its_place_at_the_edge_with_or_without_the_osc_cards(position: str) -> None:
    station = _view(
        message="Latency test about to start", is_forever=True, headline="WARNING", headline_level="caution"
    )
    osc = [_view(message="Next cue", is_forever=True), _view(message="Hold", is_forever=True)]
    state = OverlayState()
    state.operator_messages = [station, *osc]
    state.operator_message_position = position
    hud = FakeCairo()
    draw_operator_messages(FakeRenderer(state=state), hud, state, 1280, 720)
    menu = FakeCairo()
    draw_station_cards(FakeRenderer(state=state), menu, state, 1280, 720)
    assert hud.find_texts("WARNING")[0].y == menu.find_texts("WARNING")[0].y
    # Nearest the edge; the OSC stack moves in by the card and the gap: 12 pad, 28 bar and gap, one 16 line, 8 gap.
    alone = OverlayState()
    alone.operator_messages = osc
    alone.operator_message_position = position
    without = FakeCairo()
    draw_operator_messages(FakeRenderer(state=alone), without, alone, 1280, 720)
    moved = [hud.find_texts(t)[0].y - without.find_texts(t)[0].y for t in ("Next cue", "Hold")]
    assert moved == ([64.0, 64.0] if position == "top" else [-64.0, -64.0])


def test_keyed_card_without_name_falls_back_to_m_id() -> None:
    cr = _draw([_view(marker_id=7, marker_name="", is_forever=True)])
    assert cr.find_texts("M7")


def test_marker_title_bar_dark_ink_on_light_colour() -> None:
    # A light marker colour gets dark title text (luminance path) for legibility.
    cr = _draw([_view(marker_id=5, marker_name="Spot 5", marker_color="#ffe600", is_forever=True)])
    title = cr.find_texts("Spot 5")
    assert title and title[0].rgba == (0.08, 0.08, 0.08, 1.0)


def test_marker_title_bar_white_ink_on_dark_colour() -> None:
    # A dark marker colour gets white title text (the other luminance branch).
    cr = _draw([_view(marker_id=6, marker_name="Spot 6", marker_color="#101010", is_forever=True)])
    title = cr.find_texts("Spot 6")
    assert title and title[0].rgba == (1.0, 1.0, 1.0, 1.0)


def test_info_line_rendered() -> None:
    cr = _draw([_view(message="Go", info="stand by please")])
    assert cr.find_texts("stand by please")


def test_wrap_error_message_honors_bold_weight() -> None:
    # Wrap weight must match the requested ``bold``.
    import cairo

    from openfollow.runtime.overlay_draw_hud import _wrap_error_message

    renderer = FakeRenderer()
    cr_regular = FakeCairo()
    _wrap_error_message(renderer, cr_regular, "some words to wrap", 1000, 12.0, bold=False)
    regular = [c[2] for c in cr_regular.calls if c[0] == "set_font_face"]
    assert regular and regular[-1] == cairo.FONT_WEIGHT_NORMAL

    cr_bold = FakeCairo()
    _wrap_error_message(renderer, cr_bold, "some words to wrap", 1000, 12.0, bold=True)
    bold = [c[2] for c in cr_bold.calls if c[0] == "set_font_face"]
    assert bold and bold[-1] == cairo.FONT_WEIGHT_BOLD


def test_overflow_hint_rendered() -> None:
    cr = _draw([_view()], overflow=3)
    assert cr.find_texts("+3 more")


def test_top_vs_bottom_placement_changes_y() -> None:
    top = _draw([_view()], position="top")
    bottom = _draw([_view()], position="bottom")
    top_y = min(t.y for t in top.texts)
    bottom_y = min(t.y for t in bottom.texts)
    assert top_y < 360 < bottom_y  # top hugs the top edge; bottom the bottom


def test_degenerate_width_is_noop() -> None:
    cr = _draw([_view()], w=0)
    assert cr.texts == []


def test_long_chip_name_is_truncated() -> None:
    cr = _draw([_view(marker_id=2, marker_name="X" * 200, is_forever=True)])
    chip_texts = [t.text for t in cr.texts if "…" in t.text]
    assert chip_texts, "expected the long chip name to be ellipsized"


def test_multiple_cards_stack() -> None:
    cr = _draw([_view(message="first"), _view(message="second")])
    assert cr.find_texts("first") and cr.find_texts("second")


# --------------------------------------------------------------------------- #
# Scale – uniform window + text scaling
# --------------------------------------------------------------------------- #
# A wide surface (w=4000) keeps the 60%-of-width cap from clamping the 2× card,
# so the card window genuinely doubles instead of saturating the screen guard.


def test_scale_doubles_message_text_and_window() -> None:
    view = [_view(message="Go", remaining_fraction=0.5)]
    base = _draw(view, w=4000)
    big = _draw(view, w=4000, scale=2.0)

    # Message font size doubles.
    base_msg = base.find_texts("Go")[0]
    big_msg = big.find_texts("Go")[0]
    assert big_msg.font_size == pytest.approx(base_msg.font_size * 2.0)

    # Countdown-bar track (first recorded rect) doubles in width and height –
    # the window scales with the text, not just the glyphs.
    base_track = base.rects[0]
    big_track = big.rects[0]
    assert big_track[2] == pytest.approx(base_track[2] * 2.0)  # width
    assert big_track[3] == pytest.approx(base_track[3] * 2.0)  # height


def test_scale_doubles_marker_title_text() -> None:
    view = [_view(marker_id=3, marker_name="Spot 3", is_forever=True)]
    base = _draw(view, w=4000)
    big = _draw(view, w=4000, scale=2.0)
    assert big.find_texts("Spot 3")[0].font_size == pytest.approx(base.find_texts("Spot 3")[0].font_size * 2.0)


def test_scale_doubles_overflow_hint_text() -> None:
    base = _draw([_view()], overflow=3, w=4000)
    big = _draw([_view()], overflow=3, w=4000, scale=2.0)
    assert big.find_texts("+3 more")[0].font_size == pytest.approx(base.find_texts("+3 more")[0].font_size * 2.0)


# --------------------------------------------------------------------------- #
# _truncate helper
# --------------------------------------------------------------------------- #


def test_truncate_returns_text_when_it_fits() -> None:
    cr = FakeCairo()
    assert _truncate(cr, "short", 10_000) == "short"


def test_truncate_nonpositive_width_returns_text() -> None:
    cr = FakeCairo()
    assert _truncate(cr, "anything", 0) == "anything"


def test_truncate_ellipsizes_long_text() -> None:
    cr = FakeCairo()
    out = _truncate(cr, "a-very-long-marker-name-indeed", 40)
    assert out.endswith("…") and len(out) < len("a-very-long-marker-name-indeed")


def test_truncate_returns_bare_ellipsis_when_nothing_fits() -> None:
    cr = FakeCairo()
    # Width smaller than even a single char + ellipsis → bare ellipsis.
    assert _truncate(cr, "abc", 0.1) == "…"


# --- the card over a lost source's last picture ---------------------------------------------------------


def _still(
    keys: tuple[str, ...] = ("M", "Back"),
    *,
    w: int = 1920,
    views: list[OperatorMessageView] | None = None,
    position: str = "top",
    still: bool = True,
    waiting: bool = False,
) -> FakeCairo:
    state = OverlayState(video_still=still, video_still_keys=keys, video_still_waiting=waiting)
    state.operator_messages = list(views or [])
    state.operator_message_position = position
    cr = FakeCairo()
    draw_operator_messages(FakeRenderer(state=state), cr, state, w, 1080)
    return cr


def test_the_still_picture_card_names_what_shows_and_the_keys_that_open_its_menu() -> None:
    cr = _still()
    assert cr.show_text_strings() == [
        "LIVE VIDEO LOST: SHOWING LAST RECEIVED IMAGE",
        "Press ",
        "M",
        " / ",
        "Back",
        " to open video source menu",
    ]
    assert ("rgba", *style.COLOR_WARNING_FILL) in cr.calls
    assert cr.find_texts("Press ")[0].rgba == style.COLOR_TEXT_MUTED
    # Drawn 1.8 times the card's own size, centred on the screen.
    assert cr.scales == [(1.8, 1.8)]
    assert cr.find_texts("LIVE VIDEO LOST")[0].font_size == pytest.approx(11.0 * 1.8)
    assert cr.translates == [(pytest.approx((1920 - 460 * 1.8) / 2 + 12 * 1.8), pytest.approx(24 + 28 * 1.8))]


@pytest.mark.parametrize(("station", "drawn"), [(1.0, 1.8), (2.5, 2.5)])
def test_the_still_picture_card_is_never_smaller_than_the_station_cards(station: float, drawn: float) -> None:
    state = OverlayState(video_still=True, video_still_keys=("M",), operator_message_scale=station)
    cr = FakeCairo()
    draw_operator_messages(FakeRenderer(state=state), cr, state, 1920, 1080)
    assert cr.scales == [(drawn, drawn)]


def test_one_bound_key_is_named_alone() -> None:
    assert _still(("BACK",)).show_text_strings()[1:] == ["Press ", "BACK", " to open video source menu"]


def test_with_no_key_to_name_the_card_is_its_headline() -> None:
    cr = _still(())
    assert cr.show_text_strings() == ["LIVE VIDEO LOST: SHOWING LAST RECEIVED IMAGE"]
    assert cr.scales == []


@pytest.mark.parametrize(("w", "keyed"), [(1000, True), (800, False)])
def test_a_key_line_too_wide_for_the_card_is_left_out(w: int, keyed: bool) -> None:
    cr = _still(w=w)
    assert bool(cr.find_texts("Press ")) is keyed
    assert cr.find_texts("LIVE VIDEO LOST")


def test_a_picture_held_for_a_new_source_says_it_waits_for_its_first_image() -> None:
    cr = _still(waiting=True)
    assert cr.show_text_strings()[:3] == [
        "LIVE VIDEO LOST: SHOWING LAST RECEIVED IMAGE",
        "Waiting for the first image from the new source",
        "Press ",
    ]
    assert cr.find_texts("Waiting")[0].rgba == style.COLOR_TEXT_MUTED
    # The key line moves down one line below it.
    assert cr.translates[1] == (0.0, pytest.approx(16.0))


@pytest.mark.parametrize(("w", "shown"), [(1920, True), (1000, False)])
def test_a_waiting_line_too_wide_for_the_card_is_left_out(w: int, shown: bool) -> None:
    assert bool(_still((), w=w, waiting=True).find_texts("Waiting")) is shown


@pytest.mark.parametrize("w", [0, 20])
def test_no_room_draws_no_card(w: int) -> None:
    assert _still(w=w).texts == []


def test_while_video_arrives_there_is_no_card() -> None:
    assert _still(still=False).texts == []


@pytest.mark.parametrize(
    ("position", "keys", "waiting", "moved"),
    [
        # 12 pad, 22 bar, 6 gap, one 16 line, 8 gap: all 1.8 times.
        pytest.param("top", ("M",), False, 64 * 1.8, id="top"),
        pytest.param("top", ("M",), True, 80 * 1.8, id="top-waiting"),
        pytest.param("top", (), False, 48 * 1.8, id="top-no-keys"),
        pytest.param("bottom", ("M",), True, 0.0, id="bottom"),
    ],
)
def test_the_cards_at_the_top_edge_move_in_below_it(
    position: str, keys: tuple[str, ...], waiting: bool, moved: float
) -> None:
    station = _view(message="Latency test", is_forever=True, headline="WARNING", headline_level="caution")
    views = [station, _view(message="Next cue", is_forever=True)]
    held = _still(keys, views=views, position=position, waiting=waiting)
    live = _still(keys, views=views, position=position, still=False)
    assert [held.find_texts(t)[0].y - live.find_texts(t)[0].y for t in ("WARNING", "Next cue")] == [
        pytest.approx(moved),
        pytest.approx(moved),
    ]


def test_over_a_menu_screen_the_still_picture_card_is_left_out() -> None:
    state = OverlayState(video_still=True, video_still_keys=("M",))
    cr = FakeCairo()
    draw_station_cards(FakeRenderer(state=state), cr, state, 1920, 1080)
    assert cr.texts == []
