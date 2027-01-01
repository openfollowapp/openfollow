# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The page By hand: what HDMI shows now, a test video, movement runs for both Picos, the plugs and a restart."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from station_check.video import SHOWN

from . import video_card
from .markup import Markup, tags
from .view import alert, sentence, small

RENEWED_S = 2
BEGINS = "A movement run begins"  # its button says so; a note would push the button away from under the pointer
PICOS = {1: "mouse3d", 2: "gamepad"}  # with the device each one offers at first
CUT_S = {"station": 10, "camera": 30}
AFTERWARDS = {"station": "It takes about a minute to start after that.", "camera": "It takes a while to start too."}
SHAPES = {"Play": "M3 1.5v13l11-6.5z", "Stop": "M2 2h12v12H2z"}


@dataclass(frozen=True)
class Now:
    """What the page depends on."""

    movements: Mapping[str, Any]
    chosen: Mapping[int, str]  # the device of each Pico
    plugs: Mapping[str, tuple[str, bool]]  # what each one that is there says, and whether it is on
    run: bool  # one goes on, which needs everything itself
    doing: str  # what somebody has ordered by hand and is not done yet
    video: Mapping[str, Any] | None = None  # the test video that goes on
    video_has_station: bool = False  # not while it is prepared
    video_missing: list[str] = field(default_factory=list)  # packages
    video_trouble: str = ""

    @property
    def going(self) -> Mapping[str, Any] | None:
        going: Mapping[str, Any] | None = self.movements["going"]
        return going

    @property
    def locked(self) -> bool:
        return self.run or bool(self.doing) or self.going is not None or self.video_has_station


def _icon(name: str) -> Markup:
    shape = tags.path(d=SHAPES[name])
    return tags.svg(shape, width=14, height=14, viewBox="0 0 16 16", fill="currentColor", aria_hidden="true")


def _wheel() -> Markup:
    return tags.span(cls="spinner-border spinner-border-sm", aria_hidden="true")


def _button(words: str, color: str, path: str, **attributes: Any) -> Markup:
    return tags.button(
        tags.span(_wheel(), cls="busy me-2"), words, cls=f"btn btn-{color}", hx_post=f"/hand/{path}", **attributes
    )


def _stop(going: Mapping[str, Any], key: str) -> Markup:
    label = f"Stop: {going['title']}"
    return tags.button(
        _icon("Stop"), id=key, cls="btn btn-danger lh-1 py-2", aria_label=label, title="Stop", hx_post="/hand/stop"
    )


def _played(going: Mapping[str, Any]) -> Markup:
    if going["played_s"] is None:
        return small("The device is plugged in.")
    done = min(going["played_s"], going["seconds"])
    return tags.progress(value=done, max=going["seconds"], aria_label="Played", cls="w-100 d-block")


def moves(now: Now, number: int, **attributes: str) -> Markup:
    """The movement runs of the device that is chosen for a Pico."""
    device, going = now.chosen[number], now.going
    rows = []
    for run in now.movements["devices"][device]["runs"]:
        key = f"play-{number}-{device}-{run['name']}"
        plays = going is not None and (going["pico"], going["device"], going["name"]) == (number, device, run["name"])
        if plays and going is not None:
            button = _stop(going, key)
        else:
            button = tags.button(
                tags.span(_icon("Play"), cls="still"),
                tags.span(_wheel(), cls="busy"),
                id=key,
                cls="btn btn-primary lh-1 py-2",
                aria_label=f"Play: {run['title']}",
                title="Play",
                disabled=now.locked,
                hx_post=f"/hand/picos/{number}/{device}/{run['name']}",
            )
        rows.append(
            tags.li(
                button,
                tags.div(run["title"], plays and going is not None and _played(going), cls="flex-grow-1"),
                tags.span(f"{run['seconds']} s", cls="text-body-secondary text-nowrap"),
                cls="list-group-item hstack gap-3",
            )
        )
    return tags.ul(*rows, id=f"moves-{number}", cls="list-group list-group-flush", **attributes)


def power(now: Now, **attributes: str) -> Markup:
    rows = []
    for name, (state, is_on) in now.plugs.items():
        title = name.capitalize()
        buttons = []
        if name == "station":
            words = "Restart OpenFollow? Its picture and its outputs are gone for a few seconds."
            restart = _button("Restart OpenFollow", "outline-secondary", "restart", id="restart", hx_confirm=words)
            buttons.append((restart, is_on))
        if is_on:
            words = f"Cut the power of the {name} for {CUT_S[name]} s? It goes off hard. {AFTERWARDS[name]}"
            cut = f"Power off for {CUT_S[name]} s"
            path = f"plugs/{name}/off"
            buttons.append((_button(cut, "outline-danger", path, id=f"plug-{name}", hx_confirm=words), True))
        else:
            on = _button("Switch on", "primary", f"plugs/{name}/on", id=f"plug-{name}")
            buttons.append((on, True))
        rows.append(
            tags.li(
                tags.div(tags.b(title), " ", tags.span(state, cls="text-body-secondary"), cls="me-auto"),
                tags.fieldset([button for button, shown in buttons if shown], disabled=now.locked, cls="hstack gap-2"),
                cls="list-group-item d-flex flex-wrap align-items-center gap-2",
            )
        )
    return tags.ul(*rows, id="power", cls="list-group", **attributes)


def video_state(now: Now, **attributes: str) -> Markup:
    return video_card.state(now.video, now.video_missing, now.video_trouble, now.locked, _button, **attributes)


def notes(now: Now, *more: Markup, **attributes: str) -> Markup:
    shown = list(more)
    going = now.going
    if now.run:
        link = tags.a("See how far it is", href="/")
        shown.append(alert("primary", "A run goes on.", "It needs the devices until it is over. ", link))
    elif now.video_has_station and now.video is not None and now.video["phase"] == SHOWN:
        shown.append(alert("primary", "The station shows a test video.", "Everything else waits until it is over."))
    elif now.doing and now.doing != BEGINS:
        shown.append(alert("primary", now.doing))
    if going is not None and now.chosen[going["pico"]] != going["device"]:  # somebody else began it
        device = now.movements["devices"][going["device"]]["title"]
        words = tags.div(tags.b(f"Pico {going['pico']} plays: {device}, {going['title']}"), cls="me-auto")
        shown.append(tags.div(words, _stop(going, "stop"), cls="alert alert-primary mb-0 hstack gap-3"))
    return tags.div(*shown, id="hand-notes", cls="vstack gap-3", **attributes)


def silent(said: str, path: str, words: str) -> Markup:
    """The station does not say what it is doing, which a person may decide to ignore."""
    return tags.div(
        tags.div(
            tags.b("Not done. "),
            f"{sentence(said)} Whatever goes on there, a recording for one, would end.",
        ),
        _button(words, "danger", path, hx_vals='{"anyway": "yes"}'),
        cls="alert alert-danger mb-0 vstack gap-2 align-items-start",
    )


def _pico(now: Now, number: int) -> Markup:
    options = [
        tags.option(each["title"], value=device, selected=device == now.chosen[number])
        for device, each in now.movements["devices"].items()
    ]
    choice = tags.select(
        *options,
        id=f"device-{number}",
        name_=f"device-{number}",
        aria_label=f"Device of Pico {number}",
        autocomplete="off",
        cls="form-select form-select-sm w-auto",
        hx_get="/hand/state",
        hx_trigger="change",
        hx_swap="none",
    )
    head = tags.div(tags.b(f"Pico {number}", cls="me-auto"), choice, cls="card-header hstack")
    return tags.div(head, moves(now, number), cls="card")


def page(now: Now, *more: Markup) -> Markup:
    film = tags.div(
        tags.canvas(id="hdmi", width=1920, height=1080, role="img", aria_label="What HDMI shows", hidden=True),
        tags.div("The picture comes in a few seconds.", id="hdmi-none", cls="p-3"),
        cls="screen rounded overflow-hidden",
    )
    shown = tags.div(film, small("What the station shows on HDMI now, whatever that is"))
    begins = small("A movement run moves the real markers of the station, which sends them to its network.")
    return tags.div(
        notes(now, *more),
        tags.div(id="said", aria_live="polite"),
        tags.div(
            tags.div(tags.div(shown, power(now), cls="vstack gap-3 sticky-lg-top pt-lg-3"), cls="col-lg-6"),
            tags.div(
                video_card.card(video_state(now)),
                begins,
                *(_pico(now, number) for number in PICOS),
                cls="col-lg-6 vstack gap-3 pt-lg-3",
            ),
            cls="row g-4",
        ),
        tags.div(
            id="hand",
            hx_get="/hand/state",
            hx_trigger=f"every {RENEWED_S}s",
            hx_swap="none",
            hx_request='{"timeout": 10000}',
        ),
        cls="p-4 vstack gap-3",
        hx_include="#device-1, #device-2",
        hx_target="#said",
        hx_request='{"timeout": 240000}',
    )


def renewed(now: Now, *more: Markup) -> Markup:
    there = {"hx_swap_oob": "true"}
    return Markup(
        notes(now, *more, **there)
        + power(now, **there)
        + video_state(now, **there)
        + "".join(moves(now, number, **there) for number in PICOS)
    )
