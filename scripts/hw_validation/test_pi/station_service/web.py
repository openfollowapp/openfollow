# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The web interface for people: what the Testbench is doing, after signing in with the PIN.

It has a session of its own in a cookie, which the API and MCP do not take, and it takes no key.
"""

from __future__ import annotations

import hashlib
import http.cookies
import math
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from email.message import Message
from pathlib import Path
from typing import Any

from .access import SESSION_S, Access, Locked
from .jobs import BROKEN_OFF, LAPSED, REFUSED, RUN, Refused
from .markup import Markup, tags
from .redact import clean
from .reports import time_of
from .service import Service

STATIC = Path(__file__).with_name("static")
KINDS = {".css": "text/css", ".js": "text/javascript", ".txt": "text/plain"}
COMMIT = Path(__file__).parents[1] / "commit"  # written when the service is installed
REPOSITORY = "https://github.com/openfollowapp/openfollow"
COOKIE = "testbench"
PAGES = {"Status": "/"}
RENEWED_S = 4
# Looking at the devices takes seconds and keeps a run from starting meanwhile.
LOOK_S, LOOK_ON_LOAD_S = 60.0, 10.0
LEAST_WATTS = 0.5
REPORTS, TROUBLES = 8, 3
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
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "same-origin",  # without one a form would not say where it was sent from
    "X-Content-Type-Options": "nosniff",
}
HTMX = '{"includeIndicatorStyles": false, "allowEval": false, "selfRequestsOnly": true, "timeout": 10000}'


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    form: Mapping[str, str]
    headers: Message
    address: str


@dataclass(frozen=True)
class Answer:
    status: int
    body: bytes = b""
    kind: str = "text/html"
    headers: Mapping[str, str] = field(default_factory=dict)


def _to(path: str, **headers: str) -> Answer:
    return Answer(303, headers={"Location": path, **{name.replace("_", "-"): value for name, value in headers.items()}})


def _cookie(token: str, seconds: float) -> str:
    return f"{COOKIE}={token}; Path=/; Max-Age={seconds:.0f}; HttpOnly; SameSite=Lax"


def _token(headers: Message) -> str:
    try:
        found = http.cookies.SimpleCookie(headers.get("Cookie", "")).get(COOKIE)
    except http.cookies.CookieError:
        return ""
    return found.value if found else ""


def _source() -> tuple[str, str]:
    """Which version of the repository this is, and where its source code is."""
    try:
        commit, *changed = COMMIT.read_text(encoding="utf-8").split()
    except (OSError, ValueError):
        return "a checkout of the repository", REPOSITORY
    return f"commit {commit[:10]}" + (", with changes" if changed else ""), f"{REPOSITORY}/tree/{commit}"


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


def _when(at: datetime, now: datetime) -> str:
    days = (at.date() - now.date()).days
    day = {-1: "Yesterday", 0: "Today", 1: "Tomorrow"}.get(days) or f"{at:%a} {at.day} {at:%b}"
    return f"{day} {at:%H:%M}"


def _about_long(seconds: float) -> str:
    if seconds < 90:
        return f"about {max(10, round(seconds, -1)):.0f} s"
    return f"about {seconds / 60:.0f} min" if seconds < 5400 else f"about {seconds / 3600:.1f} h"


def badge(outcome: str, count: int | None = None) -> Markup:
    _, color = OUTCOMES.get(outcome, ("", "secondary"))
    plural = "s" if outcome == "error" and (count or 0) > 1 else ""
    words = outcome if count is None else f"{count} {outcome}{plural}"
    return tags.span(words, cls=f"badge text-bg-{color}")


def _alert(color: str, title: str, *more: Any) -> Markup:
    return tags.div(tags.b(title), " " if more else "", *more, cls=f"alert alert-{color} mb-0")


def _card(title: str, *body: Any) -> Markup:
    return tags.div(tags.div(title, cls="card-header fw-semibold"), *body, cls="card h-100")


class Devices:
    """What of the Testbench is there, as it was seen last. Looked at in the background, while somebody asks."""

    def __init__(self, service: Service, log: Callable[[str], None]) -> None:
        self._service, self._log = service, log
        self._lock = threading.Lock()
        self._looking, self._looked = False, -math.inf
        self.found: dict[str, Any] | None = None
        self.seen: datetime | None = None
        self.trouble = ""

    def look(self, older_than_s: float) -> None:
        with self._lock:
            if self._looking or time.monotonic() < self._looked + older_than_s:
                return
            self._looking = True
        threading.Thread(target=self._look, daemon=True).start()

    def _look(self) -> None:
        try:
            found = clean(self._service.testbench())
            if "in_use" not in found:
                self.found, self.seen, self.trouble = found, datetime.now(), ""
        except Refused as exc:
            self.trouble = clean(str(exc))
        except Exception as exc:
            self.trouble = "the service failed, its log says why"
            self._log(f"Looking at the devices failed: {type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._looking, self._looked = False, time.monotonic()


@dataclass(frozen=True)
class Device:
    name: str
    state: str
    wrong: str = ""  # what to do about it


def _power(name: str, plug: Mapping[str, Any] | None) -> Device:
    if plug is None:
        return Device(name, "without a plug")
    if "on" not in plug:
        return Device(name, "plug without answer", "Look whether its plug is in the Wi-Fi.")
    if not plug["on"]:
        how = f'On a computer with the repository, make station-check ARGS="plug {name.lower()} on" switches it on.'
        return Device(name, "no power", f"Its plug is off. {how}")
    if plug["watts"] < LEAST_WATTS:
        return Device(name, "takes no power", "Its plug is on. Look at its supply and the cable.")
    return Device(name, f"on, {plug['watts']:.1f} W")


def devices(found: Mapping[str, Any]) -> list[Device]:
    plugs, station = found.get("plugs", {}), found["station"]
    power = _power("Station", plugs.get("station"))
    if not station["answers"] and not power.wrong:
        said = f"{station['trouble'].rstrip('.')}. " if station.get("trouble") else ""
        why = f"{said}It takes about a minute to start. Otherwise look at its network cable."
        power = Device("Station", "no answer", why)
    shown = [power, _power("Camera", plugs.get("camera"))]
    for number in (1, 2):
        there = number in found.get("picos", [])
        wires = "Checks that need it are skipped. Look at its jumper wires on the test Pi."
        shown.append(Device(f"Pico {number}", "ready" if there else "no answer", "" if there else wires))
    card = bool(found.get("capture_card"))
    cable = "Checks that need a picture are skipped. Look at its USB cable."
    return [*shown, Device("Capture card", "ready" if card else "not there", "" if card else cable)]


class Web:
    def __init__(self, service: Service, access: Access, log: Callable[[str], None]) -> None:
        self._service, self._access, self._log = service, access, log
        self._devices = Devices(service, log)
        self._static = {path.name: path.read_bytes() for path in STATIC.iterdir() if path.is_file()}
        self._sums = {name: hashlib.sha256(data).hexdigest()[:10] for name, data in self._static.items()}
        self._version, self._source = _source()
        self._routes: dict[tuple[str, str], Callable[[Request], Answer]] = {
            ("GET", "/"): self._status_page,
            ("GET", "/status"): self._status_part,
        }

    def answer(self, request: Request) -> Answer:
        name = request.path.removeprefix("/static/")
        if request.method == "GET" and name != request.path and name in self._static:
            kept = {"Cache-Control": "private, max-age=31536000, immutable"}  # its address names the version
            return Answer(200, self._static[name], KINDS[Path(name).suffix], kept)
        if request.method != "GET" and not _from_here(request.headers):
            return self._page(403, "Not from here", tags.p("This has to come from a page of the Testbench itself."))
        open_to_all = {
            ("GET", "/sign-in"): lambda _: self._sign_in_page(200),
            ("POST", "/sign-in"): self._sign_in,
            ("GET", "/about"): self._about,
        }
        if act := open_to_all.get((request.method, request.path)):
            return act(request)
        if self._access.session(_token(request.headers)) is None:
            if request.headers.get("HX-Request"):  # the page is there already, it has to go
                return Answer(401, headers={"HX-Redirect": "/sign-in"})
            return _to("/sign-in")
        if (request.method, request.path) == ("POST", "/sign-out"):
            self._access.sign_out(_token(request.headers))
            return _to("/sign-in", Set_Cookie=_cookie("", 0))
        if act := self._routes.get((request.method, request.path)):
            return act(request)
        return self._page(404, "Not found", tags.p("There is no such page."), signed_in=True)

    # -- around every page ------------------------------------------------------------

    def _file(self, name: str) -> str:
        return f"/static/{name}?{self._sums[name]}"

    def _page(self, status: int, title: str, *content: Any, signed_in: bool = False) -> Answer:
        head = tags.head(
            tags.meta(charset="utf-8"),
            tags.meta(name_="viewport", content="width=device-width, initial-scale=1"),
            tags.meta(name_="htmx-config", content=HTMX),
            tags.title(f"{title}, OpenFollow Testbench"),
            tags.link(rel="icon", href="data:,"),
            tags.link(rel="stylesheet", href=self._file("bootstrap.min.css")),
            tags.link(rel="stylesheet", href=self._file("testbench.css")),
            tags.script(src=self._file("htmx.min.js"), defer=True),
            tags.script(src=self._file("testbench.js"), defer=True),
        )
        body = tags.body(
            self._head(title, signed_in),
            tags.main(*content, cls="flex-grow-1"),
            self._foot(),
            cls="d-flex flex-column min-vh-100",
        )
        whole = tags.html(head, body, lang="en")
        return Answer(status, f"<!DOCTYPE html>\n{whole}".encode())

    def _head(self, title: str, signed_in: bool) -> Markup | None:
        if not signed_in:
            return None
        tabs = [
            tags.li(tags.a(name, href=path, cls=f"nav-link{' active' if name == title else ''}"), cls="nav-item")
            for name, path in PAGES.items()
        ]
        return tags.header(
            tags.div(
                tags.a("OpenFollow Testbench", href="/", cls="h5 mb-0 me-auto text-reset text-decoration-none"),
                self._openfollow(),
                tags.form(
                    tags.button("Sign out", cls="btn btn-sm btn-outline-secondary"), method="post", action="/sign-out"
                ),
                cls="d-flex flex-wrap align-items-center gap-3",
            ),
            tags.ul(*tabs, cls="nav nav-tabs border-0 mt-2"),
            cls="border-bottom bg-body-tertiary px-4 pt-3",
        )

    def _openfollow(self, **attributes: str) -> Markup:
        version = (self._devices.found or {}).get("station", {}).get("openfollow")
        words = version and f"OpenFollow {version} on the station"
        return tags.span(words, id="openfollow", cls="text-body-secondary small", **attributes)

    def _foot(self) -> Markup:
        words = "OpenFollow Testbench. Free software under AGPL-3.0-or-later, without any warranty."
        return tags.footer(
            tags.span(words, cls="me-auto"),
            tags.a("About", href="/about"),
            tags.a("Source code", href=self._source),
            cls="border-top px-4 py-3 small text-body-secondary d-flex flex-wrap gap-3",
        )

    # -- open to all ------------------------------------------------------------------

    def _sign_in_page(self, status: int, wrong: str = "") -> Answer:
        if not self._access.has_pin():
            wrong = "There is no PIN yet. Set it on the test Pi, in ~/station-service: python3 -m station_service pin"
        form = tags.form(
            tags.h1("OpenFollow Testbench", cls="h4 mb-0"),
            wrong and tags.div(wrong, cls="alert alert-danger mb-0", role="alert"),
            tags.div(
                tags.label("PIN", cls="form-label", for_="pin"),
                tags.input(
                    cls="form-control form-control-lg",
                    id="pin",
                    name_="pin",
                    type="password",
                    autocomplete="current-password",
                    required=True,
                    autofocus=True,
                ),
            ),
            tags.button("Sign in", cls="btn btn-primary btn-lg"),
            tags.div("Stays signed in on this device for 30 days.", cls="form-text"),
            method="post",
            action="/sign-in",
            cls="narrow mx-auto p-5 vstack gap-3",
        )
        return self._page(status, "Sign in", form)

    def _sign_in(self, request: Request) -> Answer:
        try:
            token = self._access.sign_in(request.form.get("pin", ""), request.address)
        except Locked:
            return self._sign_in_page(429, "Too many wrong tries. Wait a minute.")
        if token is None:
            return self._sign_in_page(403, "That is not the PIN.")
        self._log("a person: signed in")
        return _to("/", Set_Cookie=_cookie(token, SESSION_S))

    def _about(self, request: Request) -> Answer:
        facts = (
            ("This web interface and its service", self._version),
            ("License", "AGPL-3.0-or-later"),
            ("Source code of exactly this version", tags.a(self._source, href=self._source)),
            ("Other software in it", "Bootstrap 5.3.9, MIT License; htmx 1.9.10, BSD 2-Clause License"),
        )
        rows = [
            tags.tr(tags.th(name, cls="fw-normal text-body-secondary", scope="row"), tags.td(value))
            for name, value in facts
        ]
        body = tags.div(
            tags.h1("About", cls="h4 mb-0"),
            tags.table(tags.tbody(*rows), cls="table mb-0"),
            tags.div("Copyright (C) 2026 The OpenFollow Project: Paul Hermann and Michel Honold"),
            tags.div(
                "OpenFollow Testbench is free software: you can redistribute it and/or modify it under the terms of "
                "the GNU Affero General Public License as published by the Free Software Foundation, either version 3 "
                "of the License, or (at your option) any later version."
            ),
            tags.div(
                "It is distributed in the hope that it will be useful, but ",
                tags.b("without any warranty"),
                "; without even the implied warranty of merchantability or fitness for a particular purpose. See the "
                "GNU Affero General Public License for more details.",
            ),
            tags.div("The OpenFollow name and logo are not covered by this license.", cls="text-body-secondary"),
            tags.div(
                tags.a("License text", href=self._file("LICENSE.txt")),
                tags.a("License of Bootstrap", href=self._file("bootstrap-LICENSE.txt")),
                tags.a("License of htmx", href=self._file("htmx-LICENSE.txt")),
                cls="hstack gap-3",
            ),
            cls="readable p-4 vstack gap-3",
        )
        return self._page(200, "About", body, signed_in=self._access.session(_token(request.headers)) is not None)

    # -- status -----------------------------------------------------------------------

    def _status_page(self, _request: Request) -> Answer:
        lost = tags.div(
            tags.b("The test Pi does not answer."),
            " This page shows what was last known and goes on by itself.",
            cls="alert alert-danger rounded-0 mb-0",
            id="lost",
            hidden=True,
        )
        state = tags.div(
            self._status(LOOK_ON_LOAD_S),
            hx_get="/status",
            hx_trigger=f"every {RENEWED_S}s",
            cls="p-4 vstack gap-4",
        )
        return self._page(200, "Status", lost, state, signed_in=True)

    def _status_part(self, _request: Request) -> Answer:
        return Answer(200, (self._status(LOOK_S) + self._openfollow(hx_swap_oob="true")).encode())

    def _status(self, look_after_s: float) -> Markup:
        runs, going = clean(self._service.runs()), clean(self._service.going())
        if going is None:
            self._devices.look(look_after_s)
        sections = [self._devices_row(going is not None), *self._notes(going is not None)]
        if going is not None:
            sections.append(self._going(going))
        columns = tags.div(
            tags.div(self._next(runs), cls="col-lg-5"), tags.div(self._reports(going), cls="col-lg-7"), cls="row g-4"
        )
        return Markup("".join([*sections, columns]))

    def _devices_row(self, running: bool) -> Markup:
        found = self._devices.found
        if found is None:
            return tags.div(
                self._devices.trouble
                or ("The devices are looked at after the run." if running else "Looking at the devices"),
                cls="text-body-secondary",
            )
        cells = []
        for device in devices(found):
            wrong = device.wrong and not running
            state = f"small {'text-danger fw-semibold' if wrong else 'text-body-secondary'}"
            inside = tags.div(
                tags.div(device.name, cls="fw-semibold"),
                tags.div(device.state, cls=state),
                cls=f"border rounded px-3 py-2 h-100{' border-danger' if wrong else ''}",
            )
            cells.append(tags.div(inside, cls="col"))
        seen = self._devices.seen
        note = running and seen and tags.div(f"As it was at {seen:%H:%M}, before the run.", cls="form-text")
        return tags.div(tags.div(*cells, cls="row row-cols-2 row-cols-lg-5 g-2"), note)

    def _notes(self, running: bool) -> list[Markup]:
        """What is wrong, and what to do about it."""
        found = self._devices.found
        if found is None or running:
            return []
        notes = [_alert("danger", f"{each.name}: {each.state}.", each.wrong) for each in devices(found) if each.wrong]
        if self._devices.trouble:
            notes.append(_alert("danger", "The devices could not be looked at.", self._devices.trouble))
        station = found["station"]
        if station.get("in_use_by"):
            notes.append(_alert("secondary", f"The station is in use: {station['in_use_by']}.", "A run waits for it."))
        if station.get("has_test_settings"):
            words = "A run could not put its own ones back. The next run does that first."
            notes.append(_alert("warning", "The station has the test settings.", words))
        return notes

    def _going(self, going: dict[str, Any]) -> Markup:
        by = f"Started by {going['by']}."
        if going["kind"] != RUN:
            return self._now("The station gets its own settings back", by)
        try:
            run = clean(self._service.report(going["report"])) if "report" in going else None
        except Refused:
            run = None
        if run is None:
            return self._now(f"{title_of(going)} begins", by)
        plan = {item["name"]: item for item in run["plan"]}
        done = [result["name"] for result in run["results"]]
        left = sum(item["seconds"] * max(0, item["runs"] - done.count(name)) for name, item in plan.items())
        head = tags.div(
            tags.h1(f"{title_of(going)}, {len(done)} of {run['planned']}", cls="h4 mb-0 me-auto"),
            left > 0 and tags.span(f"{_about_long(left)} left", cls="text-body-secondary"),
            cls="d-flex align-items-baseline gap-3",
        )
        if going.get("state") == "stopping":
            now, more = "The run ends", "The station gets its own settings back."
        elif going.get("waits_for"):
            now, more = "Waits for the station", going["waits_for"]
        elif run["now"]:
            item = plan.get(run["now"], {})
            now, more = item.get("title", run["now"]), _about_long(item["seconds"]) if item else ""
        elif len(done) < run["planned"] and not run["trouble"]:
            now, more = "The station gets the test settings", ""
        else:
            now, more = "The station gets its own settings back", ""
        source = f"Checks: {run['source']}." if run["source"] else ""
        return tags.div(head, checks(run), self._now(now, more), _small(f"{by} {source}"), cls="vstack gap-3")

    @staticmethod
    def _now(what: str, more: str) -> Markup:
        return tags.div(
            tags.div(cls="spinner-border spinner-border-sm flex-shrink-0", aria_hidden="true"),
            tags.div(tags.b(what), more and tags.div(more, cls="small")),
            cls="alert alert-primary d-flex align-items-center gap-3 mb-0",
        )

    def _next(self, runs: dict[str, Any]) -> Markup:
        rows = [
            tags.li(tags.div(_order_title(job), cls="fw-semibold"), _small(_order_details(job)), cls="list-group-item")
            for job in runs["waiting"]
        ]
        for job in runs["over"][:TROUBLES]:
            if job["state"] in (REFUSED, LAPSED, BROKEN_OFF):
                title = f"{_order_title(job)}: {job['state']}"
                rows.append(
                    tags.li(tags.div(title, cls="fw-semibold text-danger"), _small(job["why"]), cls="list-group-item")
                )
        if not rows:
            return _card("Next", tags.div("No order waits.", cls="card-body text-body-secondary"))
        return _card("Next", tags.ul(*rows, cls="list-group list-group-flush"))

    def _reports(self, going: dict[str, Any] | None) -> Markup:
        now = datetime.now()
        rows = []
        for head in clean(self._service.reports())["newest"][:REPORTS]:
            if going is not None and going.get("report") == head["name"]:
                continue
            marks = [badge(name, head["outcomes"][name]) for name in OUTCOMES if name in head["outcomes"]]
            if not head["finished"]:
                marks.append(tags.span("broken off", cls="badge text-bg-danger"))
            if head["missed"]:
                marks.append(tags.span(f"{head['missed']} not run", cls="badge text-bg-secondary"))
            rows.append(
                tags.tr(
                    tags.td(_when(time_of(head["name"]), now), cls="text-nowrap ps-3"),
                    tags.td(title_of(head["wanted"])),
                    tags.td([[mark, " "] for mark in marks]),
                    tags.td(head["by"], cls="text-body-secondary"),
                )
            )
        if not rows:
            return _card("Latest reports", tags.div("There is no report yet.", cls="card-body text-body-secondary"))
        table = tags.table(tags.tbody(*rows), cls="table mb-0")
        return _card("Latest reports", tags.div(table, cls="table-responsive"))


def _small(text: Any) -> Markup:
    return tags.div(text, cls="small text-body-secondary")


def _order_title(job: Mapping[str, Any]) -> str:
    return title_of(job) if job["kind"] == RUN else "Restoring the station's settings"


def _order_details(job: Mapping[str, Any]) -> str:
    wait = job.get("waits_for", "")
    when = f"Waits for {wait}"
    if wait == "its time":
        when = _when(datetime.fromisoformat(job["at"]).replace(tzinfo=None), datetime.now())
    source = f" Checks: {job['source']}." if job.get("source") else ""
    return " ".join(part for part in (f"{when}, ordered by {job['by']}.{source}", job["why"]) if part)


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


def _from_here(headers: Message) -> bool:
    """Whether a page of this web interface sent the request: a browser says so, whatever that page tells it to."""
    return urllib.parse.urlsplit(headers.get("Origin", "")).netloc == headers.get("Host", "-")
