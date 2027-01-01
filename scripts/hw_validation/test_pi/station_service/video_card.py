# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The test Pi as the station's video source, on the page By hand."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from station_check import video

from .markup import Markup, tags
from .view import alert, sentence, small

CHOICE = "video-choice"
FIELDS = {"picture": "Picture", "size": "Size", "fps": "Rate", "codec": "Codec", "protocol": "Protocol"}
FIRST = video.Source()
MOST_FPS, MOST_SIZE = 30, "1080p"  # what OpenFollow is made for


def _options(name: str) -> dict[Any, str]:
    if name == "picture":
        return {key: each.title for key, each in video.pictures().items()}
    if name == "size":
        return {
            size: f"{width} × {height}{'' if height <= video.SIZES[MOST_SIZE][1] else ', too large for OpenFollow'}"
            for size, (width, height) in video.SIZES.items()
        }
    if name == "fps":
        return {fps: f"{fps} fps{'' if fps <= MOST_FPS else ', too many for OpenFollow'}" for fps in video.RATES}
    return video.CODECS if name == "codec" else video.PROTOCOLS


def _choice(name: str, label: str) -> Markup:
    options = [
        tags.option(title, value=value, selected=value == getattr(FIRST, name))
        for value, title in _options(name).items()
    ]
    key = f"video-{name}"
    return tags.div(
        tags.label(label, for_=key, cls="form-label small mb-1"),
        tags.select(*options, id=key, name_=key, autocomplete="off", cls="form-select form-select-sm"),
        cls="col-sm-12" if name == "picture" else "col-sm-6",
    )


def order(value: Callable[[str], str]) -> dict[str, Any]:
    """What the form of the card asks for."""
    asked: dict[str, Any] = {name: value(f"video-{name}") for name in FIELDS}
    return asked | {"fps": int(asked["fps"]) if asked["fps"].isdecimal() else asked["fps"]}


def _minutes(seconds: int) -> str:
    return f"{seconds} s" if seconds < 90 else f"{round(seconds / 60)} min"


def _station_says(says: Mapping[str, Any] | None) -> Markup:
    if says is None:
        return Markup("")
    if not says["answers"]:
        return small("The station does not answer.")
    if not says["connected"]:
        if not says["trouble"]:
            return small("The station waits for the video.")
        return alert("warning", "The station has no video.", says["trouble"])
    received = small(f"The station receives {says['width']} × {says['height']}, {says['fps']:g} fps.")
    return Markup(received + (alert("warning", "The station warns.", says["warning"]) if says["warning"] else ""))


def _going(going: Mapping[str, Any], button: Callable[..., Markup]) -> list[Any]:
    phase, title = going["phase"], tags.b(going["title"])
    end = button("End it", "danger", "video/end", id="video-end")
    if phase == video.PREPARING:
        bar = tags.progress(value=going["done"], max=1, aria_label="Prepared", cls="w-100 d-block")
        words = f"Is prepared, {going['done']:.0%}. That is needed only once, and rests while a run goes on."
        return [title, bar, small(words), tags.div(end)]
    if phase == video.STARTING:
        return [title, small("OpenFollow starts with it."), tags.div(end)]
    if phase == video.ENDING:
        return [title, small("It is over. The station gets its own settings back.")]
    cut = button(
        f"Cut for {video.CUT_S} s", "outline-secondary", "video/cut", id="video-cut", disabled=bool(going["cut_left_s"])
    )
    left = f"The station shows it for {_minutes(going['left_s'])} at most, then it gets its own settings back."
    state = small("It is interrupted.") if going["cut_left_s"] else _station_says(going["says"])
    return [title, small(left), state, tags.div(cut, end, cls="hstack gap-2")]


def state(
    going: Mapping[str, Any] | None,
    missing: list[str],
    trouble: str,
    locked: bool,
    button: Callable[..., Markup],
    **attributes: str,
) -> Markup:
    """The part of the card that is renewed."""
    if going is not None:
        rows = _going(going, button)
    elif missing:
        rows = [
            tags.div("The test Pi needs more packages to send video. On the test Pi, once:"),
            tags.pre(
                f"sudo apt install --no-install-recommends {' '.join(missing)}",
                cls="border rounded p-2 mb-0 text-wrap",
            ),
        ]
    else:
        words = "OpenFollow starts again to show it, and with its settings of now at the end, so change none meanwhile."
        show = button("Show it on the station", "primary", "video/show", id="video-show", disabled=locked)
        rows = [tags.div(show), small(words)]
        if trouble:
            rows.insert(0, alert("danger", "The test video broke off.", sentence(trouble)))
    return tags.div(*rows, id="video", cls="vstack gap-2", **attributes)


def card(now: Markup) -> Markup:
    fields = tags.div(*(_choice(name, label) for name, label in FIELDS.items()), id=CHOICE, cls="row g-2")
    return tags.div(
        tags.div(tags.b("Video source"), cls="card-header"),
        tags.div(fields, now, cls="card-body vstack gap-3"),
        cls="card",
        hx_include=f"#device-1, #device-2, #{CHOICE} select",
    )
