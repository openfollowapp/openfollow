# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The words and building blocks that several pages of the web interface share."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .jobs import RUN
from .markup import Markup, tags

AREAS = {
    "base": "Base",
    "gamepad": "Gamepad",
    "hud": "HUD",
    "input": "Keyboard, mouse, MIDI",
    "long": "Long show",
    "mouse3d": "3D Mouse",
    "osc": "OSC",
    "otp": "OTP",
    "power": "Power",
    "psn": "PSN",
    "rttrpm": "RTTrPM",
    "video": "Video",
}
# From the best to the worst, with the sign and the color of each.
OUTCOMES = {
    "passed": ("", "success"),
    "skipped": ("–", "secondary"),
    "unstable": ("~", "warning"),
    "error": ("!", "dark"),
    "failed": ("×", "danger"),
}


def title_of(wanted: Mapping[str, Any]) -> str:
    """What somebody asked for, in words: ``Full run``, ``Gamepad, HUD, 2 checks``."""
    profile, scopes, tests = wanted.get("profile"), wanted.get("scopes") or [], wanted.get("tests") or []
    parts = [str(profile).capitalize()] if profile else []
    parts += [AREAS.get(name, name) for name in scopes]
    if tests:
        parts.append("1 check" if len(tests) == 1 else f"{len(tests)} checks")
    if not scopes and not tests:
        parts = [f"{' '.join(parts)} run".strip().capitalize()]
    if (repeat := wanted.get("repeat") or 1) > 1:
        parts.append(f"{repeat} times")
    return ", ".join(parts)


def when(at: datetime, now: datetime, *, inside: bool = False) -> str:
    """``Today 20:18``, and ``inside`` a sentence ``today 20:18``."""
    days = (at.date() - now.date()).days
    day = {-1: "Yesterday", 0: "Today", 1: "Tomorrow"}.get(days, "")
    day = (day.lower() if inside else day) or f"{at:%a} {at.day} {at:%b}"
    return f"{day} {at:%H:%M}"


def about_long(seconds: float) -> str:
    if seconds < 90:
        return f"about {max(10, round(seconds, -1)):.0f} s"
    return f"about {seconds / 60:.0f} min" if seconds < 5400 else f"about {seconds / 3600:.1f} h"


def badge(outcome: str, count: int | None = None) -> Markup:
    _, color = OUTCOMES.get(outcome, ("", "secondary"))
    plural = "s" if outcome == "error" and (count or 0) > 1 else ""
    words = outcome if count is None else f"{count} {outcome}{plural}"
    return tags.span(words, cls=f"badge text-bg-{color}")


def alert(color: str, title: str, *more: Any) -> Markup:
    return tags.div(tags.b(title), " " if more else "", *more, cls=f"alert alert-{color} mb-0")


def sentence(said: str) -> str:
    """What the service or the checks said, as a sentence of its own."""
    return f"{said[:1].upper()}{said[1:]}."


def card(title: str, *body: Any) -> Markup:
    return tags.div(tags.div(title, cls="card-header fw-semibold"), *body, cls="card h-100")


def small(text: Any) -> Markup:
    return tags.div(text, cls="small text-body-secondary")


def order_title(job: Mapping[str, Any]) -> str:
    return title_of(job) if job["kind"] == RUN else "Restoring the station's settings"


def order_details(job: Mapping[str, Any]) -> str:
    wait = job.get("waits_for", "")
    begins = f"Waits for {wait}, ordered" if wait else "Ordered"
    if wait == "its time":
        begins = f"{when(datetime.fromisoformat(job['at']).replace(tzinfo=None), datetime.now())}, ordered"
    source = f" Checks: {job['source']}." if job.get("source") else ""
    return " ".join(part for part in (f"{begins} by {job['by']}.{source}", job["why"]) if part)


def checks(run: Mapping[str, Any]) -> Markup:
    """A cell for each check of a run, by area."""
    ended: dict[str, list[str]] = {}
    for result in run["results"]:
        ended.setdefault(result["name"], []).append(result["outcome"])
    ranks = list(OUTCOMES)
    areas: dict[str, list[Markup]] = {}
    for item in run["plan"] or run["results"]:
        outcomes = [outcome for outcome in ended.get(item["name"], []) if outcome in ranks]
        state = max(outcomes, key=ranks.index) if outcomes else ""
        if item["name"] == run["now"]:
            state = "now"
        sign = OUTCOMES.get(state, ("",))[0]
        says = f"{item['title']}: {state or 'not yet'}"
        areas.setdefault(item["area"], []).append(
            tags.span(sign, cls=f"cell {state}".strip(), title=says, role="img", aria_label=says)
        )
    return tags.div(
        *(
            tags.div(
                tags.div(*cells, cls="cells"),
                tags.small(AREAS.get(area, area), cls="text-body-secondary"),
                cls="area",
            )
            for area, cells in areas.items()
        ),
        cls="checks",
    )
