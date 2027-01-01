# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The report of a run as a page: first what did not pass, the rest folded."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .markup import Markup, tags
from .reports import INTERNAL, ROOM, time_of
from .view import AREAS, OUTCOMES, about_long, alert, badge, card, checks, small, title_of, when

QUIET = ("passed", "skipped")
SETTINGS = {"restored": "The station has its own settings back.", "not changed": "Its settings were not changed."}


def _words(value: Any) -> str:
    return ", ".join(map(str, value)) if isinstance(value, list) else str(value)


def _named(name: str) -> str:
    return name.replace("_", " ")


def marks(head: Mapping[str, int], missed: int, *, broken_off: bool = False) -> Markup:
    """The outcomes of a run with their number. A branch may have one that is not known here."""
    shown = [badge(name, head[name]) for name in [*OUTCOMES, *sorted(set(head) - set(OUTCOMES))] if name in head]
    if broken_off:
        shown.append(tags.span("broken off", cls="badge text-bg-danger"))
    if missed:
        shown.append(tags.span(f"{missed} not run", cls="badge text-bg-secondary"))
    return Markup(" ".join(shown))


def heading(run: Mapping[str, Any], going: bool) -> Markup:
    counts: dict[str, int] = {}
    for result in run["results"]:
        counts[result["outcome"]] = counts.get(result["outcome"], 0) + 1
    about = []
    if run["ended"]:
        about.append(f"Took {about_long(run['ended'] - run['started'])}.")
    if version := run["about"].get("openfollow"):
        about.append(f"OpenFollow {version}.")
    about += [f"Checks: {run['source']}."] * bool(run["source"]) + [f"Started by {run['by']}."] * bool(run["by"])
    if run["ended"] and run["settings"] in SETTINGS:
        about.append(SETTINGS[run["settings"]])
    title = f"{title_of(run['wanted'])}, {when(time_of(run['name']), datetime.now(), inside=True)}"
    return tags.div(
        tags.h1(
            title, " ", marks(counts, len(run["missed"]), broken_off=not run["ended"] and not going), cls="h4 mb-1"
        ),
        small(" ".join(about)),
    )


def notes(run: Mapping[str, Any], going: bool) -> list[Markup]:
    shown = [alert("danger", "The run did not go as planned.", trouble) for trouble in run["trouble"]]
    if going:
        shown.append(alert("primary", "This run goes on.", tags.a("See how far it is", href="/")))
    elif run["settings"] == "not restored":
        shown.append(alert("danger", "The station did not get its own settings back in this run."))
    return shown


def _measured(attempt: Mapping[str, Any]) -> Markup | None:
    if not attempt["values"]:
        return None
    limits = attempt["limits"]
    rows = [
        tags.tr(
            tags.th(_named(name), cls="fw-normal", scope="row"),
            tags.td(_words(value)),
            limits and tags.td(limits.get(name)),
        )
        for name, value in attempt["values"].items()
    ]
    titles = [tags.th(title, scope="col") for title in ("Measured", "", *["Had to be"] * bool(limits))]
    return tags.div(
        tags.table(tags.thead(tags.tr(*titles)), tags.tbody(*rows), cls="table table-sm mb-0 w-auto"),
        cls="table-responsive",
    )


def _pictures(name: str, attempt: Mapping[str, Any]) -> list[Markup]:
    shown = []
    for file, shows in attempt["pictures"].items():
        if shows == INTERNAL:
            shown.append(small(f"An internal picture stays on the test Pi: ~/station-checks/{name}/{file}"))
            continue
        address = f"/reports/{name}/{file}"
        picture = tags.img(src=address, alt=f"HDMI: {file}", loading="lazy", cls="shot border rounded")
        shown.append(tags.div(tags.a(picture, href=address), shows == ROOM and small("With the room camera.")))
    return shown


def _attempt(name: str, attempt: Mapping[str, Any]) -> list[Any]:
    reason = attempt["reason"]
    return [
        reason and (tags.pre(reason, cls="mb-0") if "\n" in reason else tags.div(reason)),
        _measured(attempt),
        attempt["pictures"] and tags.div(*_pictures(name, attempt), cls="d-flex flex-wrap gap-3"),
        attempt["files"]
        and tags.div(
            [[tags.a("Log of OpenFollow", href=f"/reports/{name}/{file}"), " "] for file in attempt["files"]],
        ),
    ]


def _loud(name: str, result: Mapping[str, Any]) -> Markup:
    attempts = result["attempts"]
    body = []
    for number, attempt in enumerate(attempts, 1):
        if len(attempts) > 1:
            body.append(tags.div(tags.b(f"Try {number}: "), badge(attempt["outcome"])))
        body += _attempt(name, attempt)
    return tags.div(
        tags.div(
            badge(result["outcome"]),
            tags.b(result["title"], cls="me-auto"),
            tags.span(result["name"], cls="small text-body-secondary"),
            cls="card-header d-flex flex-wrap align-items-center gap-2",
        ),
        tags.div(*body, cls="card-body vstack gap-3"),
        cls="card",
    )


def _not_run(run: Mapping[str, Any]) -> Markup | None:
    titles = {item["name"]: item["title"] for item in run["plan"]}
    why = {
        result["name"]: (result["title"], result["attempts"][-1]["reason"])
        for result in run["results"]
        if result["outcome"] == "skipped"
    }
    why |= {name: (titles[name], "the run ended before") for name in run["missed"]}
    if not why:
        return None
    rows = [tags.li(title, small(reason), cls="list-group-item") for title, reason in why.values()]
    return _folded(f"Not run, {len(rows)}", tags.ul(*rows, cls="list-group list-group-flush"))


def _folded(title: str, *body: Any) -> Markup:
    return tags.details(tags.summary(title, cls="card-header"), *body, cls="card")


def _passed(run: Mapping[str, Any]) -> list[Markup]:
    areas: dict[str, list[Markup]] = {}
    for result in run["results"]:
        if result["outcome"] != "passed":
            continue
        attempt = result["attempts"][-1]
        values = ", ".join(f"{_named(name)} {_words(value)}" for name, value in attempt["values"].items())
        row = tags.li(result["title"], values and small(values), cls="list-group-item")
        areas.setdefault(result["area"], []).append(row)
    return [
        _folded(f"Passed: {AREAS.get(area, area)}, {len(rows)}", tags.ul(*rows, cls="list-group list-group-flush"))
        for area, rows in areas.items()
    ]


def found(run: Mapping[str, Any]) -> list[Any]:
    ranks = list(OUTCOMES)[::-1]  # the worst first
    loud = [result for result in run["results"] if result["outcome"] not in QUIET]
    loud.sort(key=lambda result: ranks.index(result["outcome"]) if result["outcome"] in ranks else len(ranks))
    return [
        checks(run),
        *(_loud(run["name"], result) for result in loud),
        tags.div(_not_run(run), *_passed(run), cls="vstack gap-1"),
    ]


# -- compared with an earlier one ------------------------------------------------------


def choose_earlier(name: str, earlier: Sequence[str], chosen: str) -> Markup | None:
    if not earlier:
        return None
    now = datetime.now()
    options = [tags.option(when(time_of(each), now), value=each, selected=each == chosen) for each in earlier]
    return tags.form(
        tags.label("Compare with", for_="earlier", cls="col-form-label"),
        tags.select(*options, id="earlier", name_="earlier", cls="form-select w-auto"),
        tags.button("Compare", cls="btn btn-outline-primary"),
        method="get",
        action=f"/reports/{name}",
        cls="hstack gap-2 flex-wrap",
    )


def _table(titles: Sequence[str], rows: Sequence[Markup]) -> Markup:
    head = tags.thead(tags.tr(*(tags.th(title, scope="col") for title in titles)))
    return tags.div(tags.table(head, tags.tbody(*rows), cls="table mb-0"), cls="table-responsive")


def compared(run: Mapping[str, Any]) -> Markup:
    differs = run["compared"]
    title = {item["name"]: item["title"] for item in [*run["plan"], *run["results"]]}
    outcomes = [
        tags.tr(tags.td(title.get(name, name)), *(tags.td([[badge(each), " "] for each in side]) for side in sides))
        for name, sides in differs["different_outcome"].items()
    ]
    values = [
        tags.tr(tags.td(title.get(name, name)), tags.td(_named(value)), *(tags.td(_words(each)) for each in sides))
        for name, changed in differs["different_values"].items()
        for value, sides in changed.items()
    ]
    before, now = (version or "unknown" for version in differs["versions"])
    only = [
        tags.details(
            tags.summary(f"{words}: {len(differs[key])}"),
            tags.ul([tags.li(title.get(name, name)) for name in differs[key]], cls="mb-0"),
        )
        for words, key in (("Checks only in this run", "only_now"), ("Checks only in the earlier one", "only_earlier"))
        if differs[key]
    ]
    return card(
        f"Compared with {when(time_of(differs['earlier']), datetime.now(), inside=True)}",
        tags.div(
            tags.div(f"OpenFollow {before} then, {now} now." if before != now else f"OpenFollow {now} in both."),
            tags.div("Every check that ran in both ended the same.") if not outcomes else None,
            *only,
            cls="card-body vstack gap-2",
        ),
        outcomes and _table(("Ended differently", "Earlier", "Now"), outcomes),
        values
        and tags.details(
            tags.summary(f"Measured differently, {len(values)}", cls="card-header border-top"),
            _table(("Check", "Value", "Earlier", "Now"), values),
        ),
    )


# -- what assistants see ---------------------------------------------------------------


def assistants(run: Mapping[str, Any]) -> Markup | None:
    """Which pictures they see, and the button that lets them see those of the room camera."""
    shows = [
        shown for result in run["results"] for attempt in result["attempts"] for shown in attempt["pictures"].values()
    ]
    room, allowed = shows.count(ROOM), run["room_camera_allowed"]
    if not room:
        return None
    pictures = "1 picture of this run shows" if room == 1 else f"{room} pictures of this run show"
    state = "Assistants may see them." if allowed else "Assistants do not see them unless you allow it."
    return tags.div(
        tags.div("Pictures for assistants", cls="card-header fw-semibold"),
        tags.div(
            tags.div(f"{pictures} the room camera. {state}", cls="me-auto"),
            tags.button(
                "No longer allow" if allowed else "Allow for this run",
                cls=f"btn btn-{'outline-secondary' if allowed else 'primary'}",
                hx_post=f"/reports/{run['name']}/{'withhold' if allowed else 'allow'}",
                hx_target="#assistants",
                hx_swap="outerHTML",
            ),
            cls="card-body d-flex flex-wrap align-items-center gap-3",
        ),
        cls="card",
        id="assistants",
    )
