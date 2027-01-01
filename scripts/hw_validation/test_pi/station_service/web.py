# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The web interface for people: what the Testbench is doing, after signing in with the PIN.

It has a session of its own in a cookie, which the API and MCP do not take, and it takes no key.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import http.cookies
import math
import re
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from email.message import Message
from pathlib import Path
from typing import Any

from station_check import live
from station_check.video import PREPARING

from . import hand_page, report_page, start_form, video_card
from .access import PERSON, SESSION_S, Access, Caller, Locked
from .jobs import BROKEN_OFF, LAPSED, REFUSED, RUN, Refused
from .markup import Markup, tags
from .redact import clean
from .reports import time_of
from .screen import Screen
from .service import NotFound, Service, Silent, Wrong, told
from .versions import MAIN
from .view import about_long, alert, card, checks, order_details, order_title, sentence, small, title_of, when

STATIC = Path(__file__).with_name("static")
KINDS = {".css": "text/css", ".js": "text/javascript", ".txt": "text/plain"}
COMMIT = Path(__file__).parents[1] / "commit"  # written when the service is installed
REPOSITORY = "https://github.com/openfollowapp/openfollow"
COOKIE = "testbench"
PAGES = {"Status": "/", "By hand": "/hand", "Reports": "/reports"}
RENEWED_S = 4
# Looking at the devices takes seconds and keeps a run from starting meanwhile.
LOOK_S, LOOK_ON_LOAD_S, LOOK_BY_HAND_S = 60.0, 10.0, 20.0
LEAST_WATTS = 0.5
ME = Caller(PERSON, person=True)
REPORTS, TROUBLES = 8, 3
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
    form: Mapping[str, list[str]]  # or the query
    headers: Message
    address: str

    def value(self, name: str) -> str:
        return self.form.get(name, [""])[-1]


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
        return Device(name, "no power", "Its plug is off. It can be switched on under By hand.")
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
    shown.append(Device("Capture card", "ready" if card else "not there", "" if card else cable))
    if (source := found.get("video_source")) is not None:  # nothing but test videos needs it
        ready = "packages missing" if source.get("missing") else "no answer" if "trouble" in source else "ready"
        shown.append(Device("Video source", ready))
    return shown


class Web:
    def __init__(self, service: Service, access: Access, log: Callable[[str], None]) -> None:
        self._service, self._access, self._log = service, access, log
        self._devices = Devices(service, log)
        self._static = {path.name: path.read_bytes() for path in STATIC.iterdir() if path.is_file()}
        self._sums = {name: hashlib.sha256(data).hexdigest()[:10] for name, data in self._static.items()}
        self._version, self._source = _source()
        self._screen = Screen(live.directory())
        self._film = service.film()
        self._by_hand = threading.Lock()  # one thing at a time
        self._doing = ""  # what goes on by hand
        report = r"/reports/(\d{8}-\d{6})"
        self._routes: list[tuple[str, re.Pattern[str], Callable[..., Answer]]] = [
            ("GET", re.compile(r"/"), self._status_page),
            ("GET", re.compile(r"/status"), self._status_part),
            ("GET", re.compile(r"/screen"), self._screen_picture),
            ("GET", re.compile(r"/choices"), self._choices),
            ("POST", re.compile(r"/runs"), self._start),
            ("POST", re.compile(r"/orders/(\d{1,9})/stop"), self._stop),
            ("GET", re.compile(r"/hand"), self._hand_page),
            ("GET", re.compile(r"/hand/state"), self._hand_state),
            ("GET", re.compile(r"/hand/hdmi"), self._hdmi),
            ("POST", re.compile(r"/hand/picos/([12])/(\w+)/([\w-]+)"), self._play),
            ("POST", re.compile(r"/hand/stop"), self._stop_movement),
            ("POST", re.compile(r"/hand/plugs/(station|camera)/(on|off)"), self._switch),
            ("POST", re.compile(r"/hand/restart"), self._restart),
            ("POST", re.compile(r"/hand/video/show"), self._show_video),
            ("POST", re.compile(r"/hand/video/cut"), self._cut_video),
            ("POST", re.compile(r"/hand/video/end"), self._end_video),
            ("GET", re.compile(r"/reports"), self._reports_page),
            ("GET", re.compile(report), self._report_page),
            ("GET", re.compile(report + r"/([\w.-]+\.png)"), self._picture),
            ("GET", re.compile(report + r"/([\w.-]+\.log)"), self._station_log),
            ("POST", re.compile(report + r"/(allow|withhold)"), self._allow),
        ]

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
        for method, path, act in self._routes:
            if method == request.method and (match := path.fullmatch(request.path)):
                try:
                    return act(request, *match.groups())
                except NotFound as exc:
                    return self._page(404, "Not found", tags.p(clean(str(exc))), signed_in=True)
                except Refused as exc:
                    return self._page(409, "Not possible", tags.p(clean(str(exc))), signed_in=True)
        return self._page(404, "Not found", tags.p("There is no such page."), signed_in=True)

    # -- around every page ------------------------------------------------------------

    def _file(self, name: str) -> str:
        return f"/static/{name}?{self._sums[name]}"

    def _page(self, status: int, title: str, *content: Any, signed_in: bool = False, tab: str = "") -> Answer:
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
            self._head(tab or title, signed_in),
            signed_in and self._lost(),
            tags.main(*content, cls="flex-grow-1"),
            self._foot(),
            cls="d-flex flex-column min-vh-100",
        )
        whole = tags.html(head, body, lang="en")
        return Answer(status, f"<!DOCTYPE html>\n{whole}".encode())

    def _head(self, tab: str, signed_in: bool) -> Markup | None:
        if not signed_in:
            return None
        tabs = [
            tags.li(tags.a(name, href=path, cls=f"nav-link{' active' if name == tab else ''}"), cls="nav-item")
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

    @staticmethod
    def _lost() -> Markup:
        return tags.div(
            tags.b("The test Pi did not answer that."),
            " What this page shows may be old.",
            cls="alert alert-danger rounded-0 mb-0",
            id="lost",
            role="alert",
            hidden=True,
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
            token = self._access.sign_in(request.value("pin"), request.address)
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
        runs, going = self._runs()
        state = tags.div(
            self._state(going, LOOK_ON_LOAD_S),
            id="state",
            hx_get="/status",
            hx_trigger=f"every {RENEWED_S}s",
            cls="vstack gap-4",
        )
        orders = tags.div(card("Start a run", start_form.form()), self._next(runs), cls="col-lg-5 vstack gap-4")
        below = tags.div(orders, tags.div(self._latest(going), cls="col-lg-7"), cls="row g-4")
        return self._page(200, "Status", tags.div(state, below, cls="p-4 vstack gap-4"), signed_in=True)

    def _runs(self) -> tuple[dict[str, Any], dict[str, Any] | None]:
        return clean(self._service.runs()), clean(self._service.going())

    def _status_part(self, _request: Request) -> Answer:
        runs, going = self._runs()
        return Answer(200, (self._state(going, LOOK_S) + self._beside(runs, going)).encode())

    def _beside(self, runs: dict[str, Any], going: dict[str, Any] | None) -> Markup:
        """What changes too on a page that is open, each to go where it is now."""
        there = {"hx_swap_oob": "true"}
        return Markup(self._next(runs, **there) + self._latest(going, **there) + self._openfollow(**there))

    def _now_different(self, what: Markup) -> Answer:
        """An answer to a button of the status page: what it came to, and everything that changed with it."""
        runs, going = self._runs()
        state = tags.div(self._state(going, LOOK_S), id="state", hx_swap_oob="innerHTML")
        return Answer(200, (what + state + self._beside(runs, going)).encode())

    def _state(self, going: dict[str, Any] | None, look_after_s: float) -> Markup:
        if going is None:
            self._devices.look(look_after_s)
        sections = [self._devices_row(going is not None), *self._notes(going is not None)]
        shows = clean(self._service.video_going())
        if shows is not None and shows["phase"] != PREPARING:
            words = ("Runs wait until it is over. ", tags.a("End it under By hand", href="/hand"))
            sections.append(alert("primary", f"The station shows a test video: {shows['title']}.", *words))
        if going is not None:
            sections.append(self._going(going))
        return Markup("".join(sections))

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
        return tags.div(tags.div(*cells, cls="row row-cols-2 row-cols-lg-6 g-2"), note)

    def _notes(self, running: bool) -> list[Markup]:
        """What is wrong, and what to do about it."""
        found = self._devices.found
        if found is None or running:
            return []
        notes = [alert("danger", f"{each.name}: {each.state}.", each.wrong) for each in devices(found) if each.wrong]
        if self._devices.trouble:
            notes.append(alert("danger", "The devices could not be looked at.", self._devices.trouble))
        station = found["station"]
        if station.get("in_use_by"):
            notes.append(alert("secondary", f"The station is in use: {station['in_use_by']}.", "A run waits for it."))
        if station.get("has_test_settings"):
            words = "A run could not put its own ones back. The next run does that first."
            notes.append(alert("warning", "The station has the test settings.", words))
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
            return tags.div(self._now(f"{title_of(going)} begins", by), self._stop_button(going), cls="vstack gap-3")
        plan = {item["name"]: item for item in run["plan"]}
        done = [result["name"] for result in run["results"]]
        left = sum(item["seconds"] * max(0, item["runs"] - done.count(name)) for name, item in plan.items())
        head = tags.div(
            tags.h1(f"{title_of(going)}, {len(done)} of {run['planned']}", cls="h4 mb-0 me-auto"),
            left > 0 and tags.span(f"{about_long(left)} left", cls="text-body-secondary"),
            cls="d-flex align-items-baseline gap-3",
        )
        if going.get("state") == "stopping":
            now, more = "The run ends", "The station gets its own settings back."
        elif going.get("waits_for"):
            now, more = "Waits for the station", going["waits_for"]
        elif run["now"]:
            item = plan.get(run["now"], {})
            now, more = item.get("title", run["now"]), about_long(item["seconds"]) if item else ""
        elif len(done) < run["planned"] and not run["trouble"]:
            now, more = "The station gets the test settings", ""
        else:
            now, more = "The station gets its own settings back", ""
        source = f"Checks: {run['source']}." if run["source"] else ""
        screen = tags.div(
            tags.div(id="screen", hx_preserve=True, cls="screen rounded", role="img", aria_label="What HDMI shows"),
            small("What the station shows on HDMI, every few seconds"),
            cls="col-lg-5 order-lg-last",
        )
        words = tags.div(
            self._now(now, more),
            small(f"{by} {source}"),
            tags.div(
                self._stop_button(going),
                tags.a("Results so far", id="results", href=f"/reports/{run['name']}", cls="btn btn-outline-primary"),
                cls="hstack gap-2",
            ),
            cls="col-lg-7 vstack gap-3",
        )
        return tags.div(head, checks(run), tags.div(words, screen, cls="row g-3"), cls="vstack gap-3")

    @staticmethod
    def _stop_button(going: Mapping[str, Any]) -> Markup:
        if "id" not in going:
            return small("It was started on the command line: make station-check ARGS=stop ends it.")
        return tags.button(
            "Stop the run",
            id=f"stop-{going['id']}",  # the page is renewed and the focus stays on the same one
            cls="btn btn-outline-danger",
            disabled=going["state"] == "stopping",
            hx_post=f"/orders/{going['id']}/stop",
            hx_confirm="Stop the run? The station still gets its own settings back.",
            hx_target="#ordered",
        )

    @staticmethod
    def _now(what: str, more: str) -> Markup:
        return tags.div(
            tags.div(cls="spinner-border spinner-border-sm flex-shrink-0", aria_hidden="true"),
            tags.div(tags.b(what), more and tags.div(more, cls="small")),
            cls="alert alert-primary d-flex align-items-center gap-3 mb-0",
        )

    def _next(self, runs: dict[str, Any], **attributes: str) -> Markup:
        rows = [
            tags.li(
                tags.div(tags.div(order_title(job), cls="fw-semibold"), small(order_details(job)), cls="me-auto"),
                tags.button(
                    "Remove",
                    id=f"remove-{job['id']}",
                    cls="btn btn-sm btn-outline-secondary",
                    aria_label=f"Remove order {job['id']}",
                    hx_post=f"/orders/{job['id']}/stop",
                    hx_target="#ordered",
                ),
                cls="list-group-item hstack gap-3",
            )
            for job in runs["waiting"]
        ]
        for job in runs["over"][:TROUBLES]:
            if job["state"] in (REFUSED, LAPSED, BROKEN_OFF):
                title = f"{order_title(job)}: {job['state']}"
                rows.append(
                    tags.li(tags.div(title, cls="fw-semibold text-danger"), small(job["why"]), cls="list-group-item")
                )
        if not rows:
            rows = [tags.li("No order waits.", cls="list-group-item text-body-secondary")]
        return tags.div(card("Next", tags.ul(*rows, cls="list-group list-group-flush")), id="next", **attributes)

    def _latest(self, going: dict[str, Any] | None, **attributes: str) -> Markup:
        return tags.div(card("Latest reports", self._table(going, REPORTS)), id="latest", **attributes)

    def _table(self, going: dict[str, Any] | None, most: int | None = None) -> Markup:
        now = datetime.now()
        rows = [
            tags.tr(
                tags.td(
                    tags.a(
                        when(time_of(head["name"]), now), id=f"report-{head['name']}", href=f"/reports/{head['name']}"
                    ),
                    cls="text-nowrap ps-3",
                ),
                tags.td(title_of(head["wanted"])),
                tags.td(report_page.marks(head["outcomes"], head["missed"], broken_off=not head["finished"])),
                tags.td(head["by"], cls="text-body-secondary"),
            )
            for head in clean(self._service.reports())["newest"][:most]
            if going is None or going.get("report") != head["name"]
        ]
        if not rows:
            return tags.div("There is no report yet.", cls="card-body text-body-secondary")
        return tags.div(tags.table(tags.tbody(*rows), cls="table mb-0"), cls="table-responsive")

    def _screen_picture(self, _request: Request) -> Answer:
        picture = self._screen.picture()
        return Answer(404) if picture is None else Answer(200, picture, "image/png")

    # -- starting and stopping --------------------------------------------------------

    def _choices(self, request: Request) -> Answer:
        if not request.headers.get("HX-Request"):  # a link on another page could have a branch's checks run here
            return self._page(403, "Not from here", tags.p("This belongs to the form that starts a run."))
        try:
            known = clean(self._service.checks(request.value("branch").strip() or MAIN))
        except (Wrong, Refused) as exc:
            return Answer(200, alert("danger", "These checks cannot be run.", clean(str(exc))).encode())
        chosen = {"scopes": request.form.get("scope", []), "tests": request.form.get("test", [])}
        profile = request.value("profile") if "profile" in request.form else start_form.SHORT
        return Answer(
            200, start_form.choices(known, profile=profile, repeat=request.value("repeat") or "1", **chosen).encode()
        )

    def _start(self, request: Request) -> Answer:
        try:
            asked = start_form.order(request.value, request.form.get("scope", []), request.form.get("test", []))
            job = self._service.start(ME, asked)
        except (Wrong, Refused) as exc:
            return Answer(200, alert("danger", "Not ordered.", sentence(clean(str(exc)))).encode())
        self._log(f"{ME.name}: POST /runs, {told(job)}")
        job = clean(job)
        if job.get("waits_for") != "its time":  # this stays on the page while the order begins
            job["waits_for"] = ""
        return self._now_different(alert("success", f"Order {job['id']}: {title_of(job)}.", order_details(job)))

    def _stop(self, _request: Request, number: str) -> Answer:
        try:
            job = self._service.stop(ME, int(number))
        except (Wrong, Refused) as exc:
            return self._now_different(alert("danger", "Not stopped.", sentence(clean(str(exc)))))
        self._log(f"{ME.name}: POST /orders/{number}/stop, {told(job)}")
        words = "The run ends." if job["state"] == "stopping" else f"Order {number} is removed."
        return self._now_different(alert("success", words))

    # -- by hand ----------------------------------------------------------------------

    def _devices_now(self, request: Request | None) -> hand_page.Now:
        """``request`` says which device is chosen for each Pico."""
        movements = self._service.movements()
        going = movements["going"] or {}
        chosen = {}
        for number, first in hand_page.PICOS.items():
            wanted = request.value(f"device-{number}") if request else ""
            plays = going.get("device") if going.get("pico") == number else None
            chosen[number] = wanted if wanted in movements["devices"] else plays or first
        found = self._devices.found or {"station": {"answers": False}}
        states = {each.name.lower(): each.state for each in devices(found)}
        plugs = {name: (states[name], plug.get("on") is not False) for name, plug in found.get("plugs", {}).items()}
        run = self._service.going() is not None
        shows = clean(self._service.video_going())
        holds = shows is not None and shows["phase"] != PREPARING
        missing = (found.get("video_source") or {}).get("missing", [])
        trouble = clean(self._service.video_trouble)
        return hand_page.Now(movements, chosen, plugs, run, self._doing, shows, holds, missing, trouble)

    def _hand_notes(self, now: hand_page.Now) -> list[Markup]:
        if now.run:
            return []
        if not now.going and not self._doing:
            self._devices.look(LOOK_BY_HAND_S)
        trouble = clean(self._service.movement_trouble)
        broke = [alert("danger", "The movement run broke off.", trouble)] if trouble else []
        return [*broke, *self._notes(running=False)]

    def _hand_page(self, _request: Request) -> Answer:
        now = self._devices_now(None)
        return self._page(200, "By hand", hand_page.page(now, *self._hand_notes(now)), signed_in=True)

    def _hand_state(self, request: Request) -> Answer:
        return Answer(200, self._hand_now(request).encode())

    def _hand_now(self, request: Request) -> Markup:
        now = self._devices_now(request)
        return Markup(hand_page.renewed(now, *self._hand_notes(now)) + self._openfollow(hx_swap_oob="true"))

    def _do(self, request: Request, doing: str, act: Callable[[], dict[str, Any]], anyway: str = "") -> Answer:
        """An answer to a button of the page. With ``anyway`` a person may do it on a station that is silent."""
        if not self._by_hand.acquire(blocking=False):
            return Answer(200, (alert("danger", "Not done.", f"{self._doing}.") + self._hand_now(request)).encode())
        self._doing = doing
        said = Markup("")
        try:
            done = act()
            self._log(f"{ME.name}: POST {request.path}, {told(done)}")
            if "on_again_in_s" in done:
                said = alert("success", f"The {done['plug']} is without power.", f"For {done['on_again_in_s']} s.")
            elif "restarted" in done:
                said = alert("success", "OpenFollow runs again.", f"That took {done['took_s']} s.")
        except Silent as exc:
            said = hand_page.silent(clean(exc.said), request.path.removeprefix("/hand/"), anyway)
        except (Wrong, Refused) as exc:
            said = alert("danger", "Not done.", sentence(clean(str(exc))))
        finally:
            self._doing = ""
            self._by_hand.release()
        return Answer(200, (said + self._hand_now(request)).encode())

    def _play(self, request: Request, pico: str, device: str, name: str) -> Answer:
        order = {"device": device, "name": name}
        return self._do(request, hand_page.BEGINS, lambda: self._service.play(ME, int(pico), order))

    def _stop_movement(self, request: Request) -> Answer:
        with contextlib.suppress(Refused):  # it was over already
            self._log(f"{ME.name}: POST {request.path}, {told(self._service.stop_movement(ME))}")
        return Answer(200, self._hand_now(request).encode())

    def _show_video(self, request: Request) -> Answer:
        order = video_card.order(request.value)
        return self._do(request, "The test video begins", lambda: self._service.show_video(ME, order))

    def _cut_video(self, request: Request) -> Answer:
        return self._do(request, "The video is interrupted", lambda: self._service.cut_video(ME))

    def _end_video(self, request: Request) -> Answer:
        return self._do(request, "The test video ends", lambda: self._service.stop_video(ME))

    def _switch(self, request: Request, plug: str, state: str) -> Answer:
        order: dict[str, Any] = {"on": state == "on"}
        if state == "off":
            order |= {"seconds": hand_page.CUT_S[plug], "although_silent": bool(request.value("anyway"))}

        def act() -> dict[str, Any]:
            done = self._service.switch(ME, plug, order)
            self._devices.look(0.0)
            return done

        doing = f"The power of the {plug} is switched {state}"
        return self._do(request, doing, act, "Cut it anyway")

    def _restart(self, request: Request) -> Answer:
        order = {"although_silent": bool(request.value("anyway"))}
        act = functools.partial(self._service.restart, ME, order)
        return self._do(request, "OpenFollow starts again", act, "Restart it anyway")

    def _hdmi(self, request: Request) -> Answer:
        """One picture for each question, so a slow connection gets fewer and never old ones."""
        after = request.value("after")
        picture = self._film.next(int(after) if after.isdecimal() else 0)
        if picture is None:
            return Answer(404, self._film.trouble.encode(), "text/plain")
        return Answer(200, picture[1], "image/jpeg", {"X-Picture": str(picture[0])})

    # -- reports ----------------------------------------------------------------------

    def _reports_page(self, _request: Request) -> Answer:
        _runs, going = self._runs()
        older = [
            tags.li(tags.a(when(time_of(name), datetime.now()), href=f"/reports/{name}"))
            for name in self._service.reports()["older"]
        ]
        folded = older and tags.details(
            tags.summary(f"Older ones, {len(older)}", cls="card-header"),
            tags.ul(*older, cls="card-body ps-5 mb-0"),
            cls="card",
        )
        body = tags.div(tags.div(self._table(going), cls="card"), folded, cls="p-4 vstack gap-4")
        return self._page(200, "Reports", body, signed_in=True)

    def _report_page(self, request: Request, name: str) -> Answer:
        earlier = request.value("earlier")
        run = clean(self._service.report(name, earlier or None))
        going = self._service.going() if not run["ended"] else None
        goes_on = going is not None and going.get("report") == name
        listed = self._service.reports()
        before = [each for each in [*(head["name"] for head in listed["newest"]), *listed["older"]] if each < name]
        body = tags.div(
            tags.div(
                tags.div(report_page.heading(run, goes_on), cls="me-auto"),
                report_page.choose_earlier(name, before, earlier),
                cls="d-flex flex-wrap align-items-start gap-3",
            ),
            *report_page.notes(run, goes_on),
            earlier and report_page.compared(run),
            *report_page.found(run),
            report_page.assistants(run),
            cls="p-4 vstack gap-3",
        )
        return self._page(200, f"Report {name}", body, signed_in=True, tab="Reports")

    def _picture(self, _request: Request, name: str, file: str) -> Answer:
        return Answer(200, self._service.picture(ME, name, file), "image/png")

    def _station_log(self, _request: Request, name: str, file: str) -> Answer:
        """As plain text: whatever somebody got into it is not run as a page."""
        return Answer(200, clean(self._service.log(name, file)["log"]).encode(), "text/plain")

    def _allow(self, _request: Request, name: str, how: str) -> Answer:
        allowed = self._service.allow_pictures(ME, name, {"allow": how == "allow"})
        self._log(f"{ME.name}: POST /reports/{name}/{how}, {told(allowed)}")
        return Answer(200, (report_page.assistants(self._service.report(name)) or "").encode())


def _from_here(headers: Message) -> bool:
    """Whether a page of this web interface sent the request: a browser says so, whatever that page tells it to."""
    return urllib.parse.urlsplit(headers.get("Origin", "")).netloc == headers.get("Host", "-")
