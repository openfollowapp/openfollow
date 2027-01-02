# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The page says when the station stopped answering, run in node."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_WEB = Path(__file__).parents[1] / "openfollow" / "web"

# The clock and timers are the test's; ``pass(ms)`` moves them. An xhr and a fetch stay open until answered.
_HARNESS = """
var now = 1000, timers = [], listeners = {}, shown = [], out = [], sent = [];
Date.now = function () { return now; };
function setTimeout(fn, ms) { var t = {at: now + ms, fn: fn}; timers.push(t); return t; }
function clearTimeout(t) { timers = timers.filter(function (x) { return x !== t; }); }
function pass(ms, late) {
    var end = now + ms;
    for (;;) {
        timers.sort(function (a, b) { return a.at - b.at; });
        if (!timers.length || timers[0].at > end) break;
        var t = timers.shift();
        now = late ? end : t.at;
        t.fn();
    }
    now = end;
}
var time = {textContent: ''};
var box = {hidden: true, querySelector: function () { return time; }};
var classes = {};
var document = {hidden: false,
    body: {classList: {toggle: function (c, on) { classes[c] = on; }}},
    getElementById: function (id) { return id === 'station-silent' ? box : null; },
    addEventListener: function (name, fn) { (listeners[name] = listeners[name] || []).push(fn); }};
var window = {document: document, location: {href: 'http://192.0.2.1/', origin: 'http://192.0.2.1', protocol: 'http:'},
    announcePollsShown: function () { shown.push(now); },
    fetch: function (url, init) {
        return new Promise(function (resolve, reject) {
            var f = {url: url, init: init, resolve: resolve, reject: reject};
            sent.push(f);
            if (init && init.signal) init.signal.addEventListener('abort', function () { reject(init.signal.reason); });
        });
    }};
function request() {
    var done = [], xhr = {status: 0, aborted: false,
        addEventListener: function (name, fn) { if (name === 'loadend') done.push(fn); },
        finish: function (status) { xhr.status = status; done.forEach(function (fn) { fn(); }); },
        abort: function () { xhr.aborted = true; xhr.finish(0); }};
    listeners['htmx:beforeSend'].forEach(function (fn) { fn({detail: {xhr: xhr}}); });
    return xhr;
}
function state() { return [!box.hidden, !!classes['station-silent']]; }
"""


def _run(steps: str) -> list[object]:
    source = _HARNESS + (_WEB / "static" / "js" / "station-silent.js").read_text(encoding="utf-8")
    source += f"\n(async function () {{\n{steps}\n}})().then(function () {{\n"
    source += "process.stdout.write(JSON.stringify(out)); });"
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, check=True, timeout=10)  # nosec B603
    return json.loads(done.stdout)


def test_a_request_without_an_answer_shows_the_station_silent_and_is_ended() -> None:
    steps = """
    var xhr = request();
    pass(5900); out.push(state(), xhr.aborted);
    pass(200); out.push(state(), xhr.aborted, window.OpenFollow.stationSilent.ended(xhr), time.textContent !== '');
    """
    assert _run(steps) == [[False, False], False, [True, True], True, True, True]


def test_refused_connections_count_from_the_first_one() -> None:
    steps = """
    request().finish(0);
    pass(3000); request().finish(0); out.push(state());
    pass(3100); out.push(state());
    """
    assert _run(steps) == [[False, False], [True, True]]


@pytest.mark.parametrize("status", [200, 204, 403, 503])
def test_any_answer_ends_it_and_refreshes_what_is_shown(status: int) -> None:
    steps = f"""
    request(); pass(6100); out.push(state()[0]);
    request().finish({status}); out.push(state(), shown.length);
    pass(60000); out.push(state()[0]);
    """
    assert _run(steps) == [True, [False, False], 1, False]


def test_a_slow_request_goes_on_while_the_station_answers_others() -> None:
    steps = """
    var slow = request();
    for (var i = 0; i < 20; i++) { pass(3000); request().finish(200); }
    out.push(slow.aborted, state()[0], shown.length);
    """
    assert _run(steps) == [False, False, 0]


def test_polls_ask_again_while_it_is_silent_and_each_is_ended() -> None:
    steps = """
    request(); pass(6100);
    var again = request(); pass(5900); out.push(again.aborted);
    pass(200); out.push(again.aborted, state()[0]);
    """
    assert _run(steps) == [False, True, True]


def test_a_hidden_tab_decides_nothing() -> None:
    steps = """
    document.hidden = true;
    var xhr = request(); pass(20000); out.push(state()[0], xhr.aborted);
    document.hidden = false; pass(6100); out.push(state()[0], xhr.aborted);
    """
    assert _run(steps) == [False, False, True, True]


def test_a_request_from_a_hidden_tab_gets_its_whole_time_when_the_tab_is_back() -> None:
    steps = """
    document.hidden = true;
    var save = request(); pass(11900);
    document.hidden = false; listeners.visibilitychange.forEach(function (fn) { fn(); });
    var poll = request(); pass(200); out.push(state()[0], save.aborted);
    poll.finish(200); pass(60000); out.push(state()[0], save.aborted);
    """
    assert _run(steps) == [False, False, False, False]


@pytest.mark.parametrize(("body", "ended"), [("new Blob(['x'])", False), ("new FormData()", True)])
def test_an_upload_is_not_ended_a_form_is(body: str, ended: bool) -> None:
    steps = f"""
    var failed = false;
    window.fetch('/upload', {{method: 'POST', body: {body}}}).catch(function () {{ failed = true; }});
    request(); pass(6100); await new Promise(setImmediate);
    out.push(state()[0], failed);
    """
    assert _run(steps) == [True, ended]


def test_a_computer_that_slept_waits_again() -> None:
    steps = """
    var xhr = request(); pass(3600000, true); out.push(state()[0], xhr.aborted);
    pass(6100); out.push(state()[0]);
    """
    assert _run(steps) == [False, False, True]


def test_a_script_s_request_is_ended_as_timed_out_not_as_a_failed_connection() -> None:
    steps = """
    var failed = null;
    window.fetch('/api/zones', {method: 'POST'}).catch(function (e) { failed = e; });
    pass(6100); await new Promise(setImmediate);
    out.push(state()[0], failed.name, sent[0].init.method);
    """
    assert _run(steps) == [True, "AbortError", "POST"]


def test_a_script_s_answer_and_own_abort_pass_through() -> None:
    steps = """
    var got = window.fetch('/api/info'); sent[0].resolve({status: 200}); out.push((await got).status);
    var ctl = new AbortController(), name = '';
    var p = window.fetch('/api/info', {signal: ctl.signal}).catch(function (e) { name = e.name; });
    ctl.abort(); await p; out.push(name);
    """
    assert _run(steps) == [200, "AbortError"]


def test_another_station_s_answer_says_nothing_about_this_one() -> None:
    steps = """
    window.fetch('http://192.0.2.2/api/info').catch(function () {});
    pass(6100); out.push(state()[0], sent[0].init === undefined);
    request(); pass(3000); var p = window.fetch('http://192.0.2.2/api/info'); sent[1].resolve({status: 200}); await p;
    pass(3100); out.push(state()[0]);
    """
    assert _run(steps) == [False, True, True]


def test_a_picture_the_page_holds_itself_is_no_answer() -> None:
    steps = """
    request(); pass(6100); out.push(state()[0]);
    var p = window.fetch('blob:http://192.0.2.1/0b1c'); sent[0].resolve({status: 200}); await p;
    out.push(state()[0]);
    """
    assert _run(steps) == [True, True]
