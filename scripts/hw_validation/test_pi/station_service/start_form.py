# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The form that orders a run."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from typing import Any

from .markup import Markup, tags
from .service import MAX_REPEAT, Wrong
from .versions import MAIN
from .view import AREAS, about_long, small

SHORT = "short"
SLOW = '{"timeout": 90000}'  # GitHub is asked for the newest checks


def _busy(words: str, key: str) -> Markup:
    wheel = tags.span(cls="spinner-border spinner-border-sm me-2", aria_hidden="true")
    return tags.div(wheel, words, id=key, cls="busy text-body-secondary")


def form() -> Markup:
    branch = tags.div(
        tags.label("Checks of the branch", cls="form-label", for_="branch"),
        tags.input(
            id="branch",
            name_="branch",
            value=MAIN,
            cls="form-control",
            autocapitalize="off",
            spellcheck="false",
            hx_get="/choices",
            hx_trigger="change",
            hx_target="#choices",
            hx_include="closest form",
            hx_request=SLOW,
            hx_indicator="#looking",
            hx_disabled_elt="#start, #choices",  # what is ticked meanwhile would be lost
        ),
        cls="col-sm-6",
    )
    at = tags.div(
        tags.label("At (time of the test Pi)", cls="form-label", for_="at"),
        tags.input(id="at", name_="at", type="datetime-local", cls="form-control"),
        tags.div("Without a time it starts now.", cls="form-text"),
        cls="col-sm-6",
    )
    choices = tags.fieldset(
        id="choices",
        hx_get="/choices",
        hx_trigger="load",
        hx_target="this",  # not that of the form around it
        hx_include="closest form",
        hx_request=SLOW,
        hx_indicator="#looking",
        cls="vstack gap-3",
    )
    start = tags.div(
        tags.button("Start", cls="btn btn-primary px-4", id="start"), _busy("Ordering", "ordering"), cls="hstack gap-3"
    )
    return tags.form(
        _busy("Looking up the checks", "looking"),
        choices,
        tags.div(branch, at, cls="row g-3"),
        start,
        tags.div(id="ordered", aria_live="polite"),
        hx_post="/runs",
        hx_target="#ordered",
        hx_request=SLOW,
        hx_indicator="#ordering",
        hx_disabled_elt="#start",
        cls="card-body vstack gap-3",
    )


def _tick(name: str, value: str, chosen: bool, *label: Any, inline: bool = False) -> Markup:
    key = f"{name}-{value}"
    return tags.div(
        tags.input(type="checkbox", cls="form-check-input", id=key, name_=name, value=value, checked=chosen),
        tags.label(*label, cls="form-check-label", for_=key),
        cls=f"form-check{' form-check-inline' if inline else ''}",
    )


def choices(
    known: Mapping[str, Any],
    *,
    profile: str = SHORT,
    scopes: Collection[str] = (),
    tests: Collection[str] = (),
    repeat: str = "1",
) -> Markup:
    """What can be run, with what is chosen already still chosen."""
    options = [
        tags.option(
            f"{name.capitalize()}: {len(each['checks'])} checks, {about_long(each['seconds'])}",
            value=name,
            selected=name == profile,
        )
        for name, each in known["profiles"].items()
    ]
    areas: dict[str, list[dict[str, Any]]] = {}
    for check in known["checks"]:
        areas.setdefault(check["area"], []).append(check)
    singles = [
        tags.details(
            tags.summary(f"{AREAS.get(area, area)}, {len(those)}"),
            [
                _tick("test", item["name"], item["name"] in tests, item["title"], small(about_long(item["seconds"])))
                for item in those
            ],
            open=any(item["name"] in tests for item in those),
            cls="mb-1",
        )
        for area, those in areas.items()
    ]
    return Markup(
        tags.div(
            tags.label("Profile", cls="form-label", for_="profile"),
            tags.select(
                *options,
                tags.option("Only single checks", value="", selected=not profile),
                id="profile",
                name_="profile",
                cls="form-select",
            ),
        )
        + tags.fieldset(
            tags.legend("And all checks of", cls="fs-6"),
            [_tick("scope", area, area in scopes, AREAS.get(area, area), inline=True) for area in areas],
        )
        + tags.details(
            tags.summary("And single checks"), tags.div(*singles, cls="ps-3 pt-2"), open=any(tests), cls="singles"
        )
        + tags.div(
            tags.label("How often each of those runs", cls="form-label", for_="repeat"),
            tags.input(
                id="repeat",
                name_="repeat",
                type="number",
                min=1,
                max=MAX_REPEAT,
                value=repeat,
                cls="form-control narrow",
            ),
        )
        + small(f"From {known['source']}.")
    )


def order(value: Callable[[str], str], scopes: list[str], tests: list[str]) -> dict[str, Any]:
    """What the form asks the service for."""
    profile, repeat, at = value("profile"), value("repeat") or "1", value("at")
    if not profile and not tests:
        raise Wrong("Areas come on top of a profile: choose one, or single checks" if scopes else "Nothing is chosen")
    if not repeat.isdecimal():
        raise Wrong("The number of times is a whole number")
    times = int(repeat) if scopes or tests else 1  # a profile says itself how often each check runs
    asked: dict[str, Any] = {"scopes": scopes, "tests": tests, "repeat": times}
    asked["branch"] = value("branch").strip() or MAIN
    return asked | ({"profile": profile} if profile else {}) | ({"at": at} if at else {})
