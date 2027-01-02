# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The one restart flow every restart runs, in node on the fake DOM: the Restart buttons,
Restore Defaults and a switch to Simple network mode that restarts OpenFollow."""

from __future__ import annotations

import json
import re
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path
from typing import Any

import pytest

from tests._template_source import function_body, restart_script

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_TESTS = Path(__file__).parent
_WEB = _TESTS.parent / "openfollow" / "web"
_TEMPLATES = _WEB / "templates"
_REFUSAL = {"error": "An update is running.", "action": "Restart once it has finished."}
_RELOADS = "This page reloads when the station is back."
_UNREACHABLE = (
    "Not restarted. The station did not answer. Check that it is switched on and on this network, then save again."
)


def _onclick(partial: str) -> str:
    """The onclick of the partial's one Restart button, as written in the template."""
    text = (_TEMPLATES / "partials" / partial).read_text(encoding="utf-8")
    calls = re.findall(r'onclick="(openfollowRestart\([^"]*\))"', text)
    assert len(calls) == 1, f"{partial}: expected one Restart button"
    return calls[0]


_KEYBOARD = _onclick("keyboard.tpl")
_MARKUP = (
    '<form class="section" id="sec"><div class="actions">'
    '<button type="button" class="danger">Restart OpenFollow</button></div></form>'
)

# The modal helpers stand in for base.tpl's: they record what each dialog shows.
_HELPERS = """
var asked = [], answer = true, reloaded = 0, info = 'unreachable';
var restartAnswer = { body: { success: true, instance: 'old' } };
var modal = null, now = 0;
performance.now = function () { return now; };
function escapeHTML(v) { return String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;'); }
function modalConfirm(opts) { asked.push(opts); return Promise.resolve(answer); }
function openModal(opts) {
    if (modal) closeModal();
    var specs = opts.footerButtons || [];
    modal = { title: opts.title, body: opts.bodyHTML, locked: opts.dismissable === false, onClose: opts.onClose,
              buttons: specs.map(function (b) { return b.label; }) };
    modal.press = function (label) { specs.find(function (b) { return b.label === label; }).onClick(); };
}
function closeModal() { var was = modal; modal = null; if (was && was.onClose) was.onClose(); }
globalThis.location = { reload: function () { reloaded++; } };
var answers = {};
station = function (req) {
    if (answers[req.method + ' ' + req.url]) return answers[req.method + ' ' + req.url];
    if (req.url === '/api/restart') return restartAnswer;
    if (req.url === '/api/info') return info;
    return { status: 404 };
};
var button = document.querySelector('button.danger');
// Confirm the dialog; the station's answer to the restart waits for release().
async function confirmHeld(onclick) {
    holdWhen = function (r) { return r.method === 'POST'; };
    button.click();
    (0, eval)(onclick);
    await settle();
}
async function press(onclick) { await confirmHeld(onclick); release(); await settle(); }
async function tick(ms) { now += ms; tickIntervals(); await settle(); }
function shown() {
    return modal && { title: modal.title, body: modal.body, locked: modal.locked, buttons: modal.buttons };
}
function urls() { return requests.map(function (r) { return r.method + ' ' + r.url; }); }
function errorLine() { var l = document.querySelector('.save-error'); return l ? l.textContent : null; }
"""


def _progress(note: str = _RELOADS) -> dict[str, Any]:
    return {
        "title": "Restart OpenFollow",
        "body": '<div class="modal-progress"><div class="modal-spinner"></div>'
        '<p role="status" aria-live="polite" tabindex="-1">Restarting OpenFollow…</p></div>'
        f"<p>{note}</p>",
        "locked": True,
        "buttons": [],
    }


def _run(steps: str, onclick: str = _KEYBOARD, markup: str = _MARKUP, script: str = "") -> Any:
    source = "\n".join(
        [
            (_TESTS / "_fake_dom.js").read_text(encoding="utf-8"),
            f"parseHTML({json.dumps(markup)}, document.body);",
            (_WEB / "static" / "js" / "save-feedback.js").read_text(encoding="utf-8"),
            restart_script(),
            script,
            _HELPERS,
            f"var ONCLICK = {json.dumps(onclick)};",
            "var out = {};",
            "(async function () {",
            steps,
            "process.stdout.write(JSON.stringify(out));",
            "})();",
        ]
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_cancelled_restart_asks_the_station_nothing() -> None:
    out = _run("answer = false; await press(ONCLICK); out.urls = urls(); out.modal = shown();")
    assert out == {"urls": [], "modal": None}


def test_the_confirmed_dialog_shows_progress_before_the_station_answers() -> None:
    out = _run("await confirmHeld(ONCLICK); out.urls = urls(); out.modal = shown(); out.error = errorLine();")
    assert out == {"urls": ["POST /api/restart"], "modal": _progress(), "error": None}


def test_the_dialog_stays_until_a_new_openfollow_answers_then_the_page_reloads() -> None:
    out = _run(
        "await press(ONCLICK); out.accepted = shown();"
        # The old process still answers while it shuts down, then it is gone: still open, no reload.
        "info = { body: { instance: 'old' } }; await tick(2000); out.dying = [shown(), reloaded];"
        "info = 'unreachable'; await tick(2000); await tick(2000); out.away = [shown(), reloaded];"
        # Up but not serving yet, or not letting this browser in: still not back.
        "for (var st of [401, 403, 503]) { info = { status: st }; await tick(2000); }"
        "out.starting = [shown(), reloaded];"
        "info = { body: { instance: 'new' } }; await tick(2000); out.back = reloaded;"
        # Polling stops once it reloaded.
        "var polls = urls().length; await tick(2000); out.after = urls().length - polls;"
        "out.polls = urls().length; out.error = errorLine();"
    )
    assert out == {
        "accepted": _progress(),
        "dying": [_progress(), 0],
        "away": [_progress(), 0],
        "starting": [_progress(), 0],
        "back": 1,
        "after": 0,
        "polls": 1 + 7,
        "error": None,
    }


def test_two_polls_that_find_the_new_openfollow_reload_once() -> None:
    out = _run(
        "await press(ONCLICK); info = { body: { instance: 'new' } };"
        "holdWhen = function (r) { return r.url === '/api/info'; };"
        "now += 2000; tickIntervals(); now += 2000; tickIntervals(); await settle();"
        "release(); await settle(); out.reloaded = reloaded;"
    )
    assert out == {"reloaded": 1}


def test_a_restart_answer_without_an_identity_still_waits_for_the_station() -> None:
    out = _run(
        "restartAnswer = { body: 'restarting' }; await press(ONCLICK);"
        "await tick(2000); out.away = reloaded;"
        "info = { body: { instance: 'new' } }; await tick(2000); out.back = reloaded;"
    )
    assert out == {"away": 0, "back": 1}


def test_a_refused_restart_closes_the_dialog_and_says_an_update_is_running() -> None:
    out = _run(
        f"restartAnswer = {{ status: 409, body: {json.dumps(_REFUSAL)} }};"
        "await press(ONCLICK); await tick(2000);"
        "out.error = errorLine(); out.modal = shown(); out.urls = urls();"
    )
    assert out == {
        "error": "Not restarted. An update is running. Restart once it has finished.",
        "modal": None,
        "urls": ["POST /api/restart"],
    }


def test_a_restart_that_gets_no_answer_closes_the_dialog_and_says_so() -> None:
    out = _run(
        "restartAnswer = 'unreachable'; await press(ONCLICK); await tick(2000);"
        "out.error = errorLine(); out.modal = shown(); out.urls = urls();"
    )
    assert out == {"error": _UNREACHABLE, "modal": None, "urls": ["POST /api/restart"]}


def test_a_station_that_does_not_come_back_is_reported_after_ninety_seconds() -> None:
    out = _run(
        "await press(ONCLICK);"
        "await tick(89999); out.waiting = shown();"
        "await tick(1); out.gone = shown();"
        # Polling ends with the wait: a station back later reloads nothing.
        "info = { body: { instance: 'new' } }; var polls = urls().length; await tick(2000);"
        "out.after = [urls().length - polls, reloaded];"
        # Closed, it stays closed.
        "modal.press('Close'); await tick(2000); out.closed = shown();"
    )
    assert out == {
        "waiting": _progress(),
        "gone": {
            "title": "Station not back",
            "body": '<div class="notice error">The station has not answered for 90 s.<div class="notice-sub">'
            "Check that it is switched on and on this network, then reload this page.</div></div>",
            "locked": False,
            "buttons": ["Close"],
        },
        "after": [0, 0],
        "closed": None,
    }


_MOVED = "The web UI may have moved: the station's Network screen lists the address that reaches it."
_MOVED_NOTE = (
    f"{_RELOADS} If it does not, the web UI has moved - the station's Network screen lists the address that reaches it."
)


@pytest.mark.parametrize(
    ("partial", "title", "message", "note"),
    [
        ("diagnostics.tpl", "Restart OpenFollow?", "Outputs pause until OpenFollow is back.", _RELOADS),
        ("keyboard.tpl", "Restart OpenFollow?", "Outputs pause until OpenFollow is back.", _RELOADS),
        *[
            (partial, "Restart OpenFollow?", message, _MOVED_NOTE)
            for partial, message in [
                (
                    "interface_assignment.tpl",
                    "Outputs pause until OpenFollow is back. The web UI may then answer at a different address.",
                ),
                ("network.tpl", "Outputs pause until OpenFollow is back."),
            ]
        ],
    ],
)
def test_every_restart_button_runs_the_shared_flow_with_its_own_wording(
    partial: str, title: str, message: str, note: str
) -> None:
    out = _run("await press(ONCLICK); out.asked = asked; out.urls = urls(); out.modal = shown();", _onclick(partial))
    assert out == {
        "asked": [{"title": title, "message": message, "confirmLabel": "Restart", "danger": True}],
        "urls": ["POST /api/restart"],
        "modal": _progress(note),
    }


@pytest.mark.parametrize("partial", ["interface_assignment.tpl", "network.tpl"])
def test_a_restart_that_may_move_the_web_ui_names_the_network_screen_if_the_station_is_not_back(
    partial: str,
) -> None:
    out = _run("await press(ONCLICK); await tick(90000); out.body = shown().body;", _onclick(partial))
    assert f'<div class="notice-sub">{_MOVED}</div>' in out["body"]


def test_no_template_restarts_by_any_other_route() -> None:
    sources = [*_TEMPLATES.rglob("*.tpl"), _WEB / "routes.py"]
    offenders = [p.name for p in sources if re.search(r"/section/\w+/restart\b", p.read_text(encoding="utf-8"))]
    assert offenders == []


# -- Restore Defaults: the reset restarts the station ---------------------------------

_TRANSFER = (_TEMPLATES / "partials" / "config_transfer.tpl").read_text(encoding="utf-8")
_TRANSFER_MARKUP = _TRANSFER[: _TRANSFER.index("<script>")]
_TRANSFER_SCRIPT = (
    "var NO_BACKUP_MADE = 'No backup was made. Details in Logs.', toasts = [];"
    "function toastOnNextLoad(message, level) { toasts.push([message, level]); return true; }"
    + _TRANSFER[_TRANSFER.index("<script>") + len("<script>") : _TRANSFER.index("</script>")]
)
_RESET = {"success": True, "needs_restart": True, "restarting": True, "instance": "old"}


def _restore(answer: str, steps: str) -> Any:
    return _run(
        f"answers['POST /api/config/reset'] = {answer};"
        "holdWhen = function (r) { return r.method === 'POST'; }; restoreDefaults(); await settle();" + steps,
        markup=_TRANSFER_MARKUP,
        script=_TRANSFER_SCRIPT,
    )


def test_restore_defaults_waits_for_a_new_openfollow_like_every_restart() -> None:
    out = _restore(
        f"{{ body: {json.dumps(_RESET)} }}",
        "out.asked = asked.map(function (a) { return a.title; }); out.sent = shown();"
        "release(); await settle();"
        "info = { body: { instance: 'old' } }; await tick(2000); out.dying = [shown(), reloaded];"
        "info = 'unreachable'; await tick(2000); out.away = [shown(), reloaded];"
        "info = { body: { instance: 'new' } }; await tick(2000); out.back = reloaded;"
        "out.toasts = toasts; out.error = errorLine();",
    )
    assert out == {
        "asked": ["Restore defaults?"],
        "sent": _progress(),
        "dying": [_progress(), 0],
        "away": [_progress(), 0],
        "back": 1,
        "toasts": [],
        "error": None,
    }


@pytest.mark.parametrize(
    ("answer", "note"),
    [
        ({"station_name": "OpenFollow bold-ant"}, "The station is now called OpenFollow bold-ant."),
        (
            {"station_name": "OpenFollow bold-ant", "address": "http://openfollow-bold-ant.local/"},
            "The station is now called OpenFollow bold-ant. "
            "If this page does not come back, open http://openfollow-bold-ant.local/",
        ),
    ],
    ids=["name", "address"],
)
def test_restore_defaults_names_what_the_station_is_called_now(answer: dict[str, str], note: str) -> None:
    out = _restore(
        f"{{ body: {json.dumps({**_RESET, **answer})} }}",
        "release(); await settle(); out.modal = shown();",
    )
    assert out == {"modal": _progress(note)}


def test_restore_defaults_without_a_backup_says_so_after_the_reload() -> None:
    out = _restore(
        f"{{ body: {json.dumps({**_RESET, 'backup_error': 'disk full'})} }}",
        "release(); await settle(); out.toasts = toasts; out.modal = shown();",
    )
    assert out == {
        "toasts": [["Restored defaults. No backup was made. Details in Logs.", "caution"]],
        "modal": _progress(),
    }


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ("{ status: 500, body: { error: 'Disk full.' } }", "Not restored. Disk full."),
        (
            "{ status: 409, body: { error: 'An update is running.',"
            " action: 'Restore defaults once it has finished.' } }",
            "Not restored. An update is running. Restore defaults once it has finished.",
        ),
        ("{ body: { error: 'Locked.' } }", "Not restored. Locked."),
        (
            "'unreachable'",
            "Not restored. The station did not answer. Check that it is switched on and on this network, "
            "then save again.",
        ),
        (
            f"{{ body: {json.dumps(_RESET)}, unreadable: true }}",
            "Not restored. The station did not answer. Check that it is switched on and on this network, "
            "then save again.",
        ),
    ],
    ids=["error", "update", "unsuccessful", "unreachable", "answer-cut-off"],
)
def test_a_restore_that_fails_closes_the_progress_and_says_why(answer: str, error: str) -> None:
    out = _restore(
        answer,
        "release(); await settle(); await tick(2000);out.modal = shown(); out.error = errorLine(); out.urls = urls();",
    )
    # The page asked for its backups list when it loaded.
    assert out == {"modal": None, "error": error, "urls": ["GET /api/config/backups", "POST /api/config/reset"]}


# -- Restore a backup: the list, the question, the restart ---------------------------------

_BACKUPS = [
    {
        "name": "Stage-v0.6.0-import-20261029T071200.000Z.ofbackup",
        "kind": "import",
        "before": "Import",
        "made_before": "an import",
        "version": "0.6.0",
        "created": "2026-10-29T07:12:00+00:00",
        "newer": True,
        "parts": ["the marker catalog", "saved templates", "lens calibrations"],
    },
    {
        "name": "Stage-v0.5.0rc2-20261028T204000Z.ofbackup",
        "kind": "update",
        "before": "Update to 0.5.0rc3",
        "made_before": "the update to 0.5.0rc3",
        "version": "0.5.0rc2",
        "created": "2026-10-28T20:40:00+00:00",
        "newer": False,
        "parts": ["the marker catalog", "saved templates", "lens calibrations"],
    },
]
_ROWS = """
function rows() {
    return document.querySelectorAll('#backups-list tbody tr').map(function (tr) {
        var button = tr.querySelector('button');
        return { row: tr.className, cells: tr.querySelectorAll('td').map(function (td) { return td.textContent; }),
                 button: [button.className, button.disabled],
                 named: [button.getAttribute('aria-label'), button.getAttribute('aria-describedby')] };
    });
}
function listed() { return document.getElementById('backups-list').textContent; }
"""


def _backups(steps: str, listing: str = f"{{ body: {{ backups: {json.dumps(_BACKUPS)} }} }}", tz: str = "UTC") -> Any:
    """The Configuration Backup & Import section with its list as the station answers *listing*, then *steps*."""
    return _run(
        f"process.env.TZ = {json.dumps(tz)}; answers['GET /api/config/backups'] = {listing};"
        "requests.length = 0; await loadBackups();" + steps,
        markup=_TRANSFER_MARKUP,
        script=_TRANSFER_SCRIPT + _ROWS,
    )


def test_the_list_shows_each_backup_and_keeps_a_newer_one_from_being_restored() -> None:
    out = _backups(
        "out.rows = rows(); out.head = document.querySelector('#backups-list thead').textContent;"
        "out.note = document.getElementById('backup-note-0').textContent;"
    )
    assert out == {
        "head": "MadeBeforeVersionRestore",
        "rows": [
            {
                "row": "backup-newer",
                "cells": ["29 Oct 2026, 07:12", "Import", "0.6.0Newer than this station", "Restore\u2026"],
                "button": ["btn-secondary small", True],
                "named": ["Restore the backup from 29 Oct 2026, 07:12, made before an import", "backup-note-0"],
            },
            {
                "row": "",
                "cells": ["28 Oct 2026, 20:40", "Update to 0.5.0rc3", "0.5.0rc2", "Restore\u2026"],
                "button": ["btn-secondary small", False],
                "named": ["Restore the backup from 28 Oct 2026, 20:40, made before the update to 0.5.0rc3", None],
            },
        ],
        "note": "Newer than this station",
    }


def test_the_list_shows_the_browser_s_local_time() -> None:
    out = _backups("out.made = rows().map(function (r) { return r.cells[0]; });", tz="Europe/Berlin")
    assert out == {"made": ["29 Oct 2026, 08:12", "28 Oct 2026, 21:40"]}


def test_a_station_without_backups_says_so() -> None:
    out = _backups("out.text = listed(); out.rows = rows();", listing="{ body: { backups: [] } }")
    assert out == {"text": "No backups are saved on this station yet.", "rows": []}


@pytest.mark.parametrize(
    ("listing", "text"),
    [
        (
            "{ status: 500, body: { error: 'The backups on this station could not be read.',"
            " action: 'Details in Logs.' } }",
            "The backups on this station could not be read.Details in Logs.",
        ),
        ("'unreachable'", "The backups on this station could not be read.Reload the page."),
        ("{ body: 'not json' }", "The backups on this station could not be read.Reload the page."),
        ("{ body: {} }", "The backups on this station could not be read.Reload the page."),
        ("{ body: { backups: 'none' } }", "The backups on this station could not be read.Reload the page."),
    ],
    ids=["refused", "unreachable", "not-json", "no-list", "not-a-list"],
)
def test_a_list_that_cannot_be_read_says_so(listing: str, text: str) -> None:
    out = _backups(
        "out.text = listed(); out.notice = document.querySelector('#backups-list .notice.error') !== null;",
        listing=listing,
    )
    assert out == {"text": text, "notice": True}


def _press_restore(row: int = 1) -> str:
    return (
        "holdWhen = function (r) { return r.method === 'POST'; };"
        f"document.querySelectorAll('#backups-list button')[{row}].click(); await settle();"
    )


def test_a_newer_backup_cannot_be_restored() -> None:
    out = _backups(_press_restore(0) + "out.asked = asked; out.urls = urls();")
    assert out == {"asked": [], "urls": ["GET /api/config/backups"]}


def test_the_question_names_the_backup_and_only_its_final_button_is_red() -> None:
    out = _backups("answer = false;" + _press_restore() + "out.asked = asked; out.urls = urls(); out.modal = shown();")
    assert out == {
        "asked": [
            {
                "title": "Restore this backup?",
                "message": "The settings from 28 Oct 2026, 20:40 (made before the update to 0.5.0rc3, "
                "version 0.5.0rc2) replace the current ones, together with the marker catalog, saved templates and "
                "lens calibrations of that time, and the station restarts. This station's name, network access and "
                "local file paths stay as they are. A backup of the current settings is saved on the station first.",
                "confirmLabel": "Restore and Restart",
                "danger": True,
            }
        ],
        "urls": ["GET /api/config/backups"],
        "modal": None,
    }


@pytest.mark.parametrize(
    ("parts", "named"),
    [
        (
            ["the marker catalog", "saved templates"],
            "together with the marker catalog and saved templates of that time, ",
        ),
        (["lens calibrations"], "together with lens calibrations of that time, "),
        ([], ""),
    ],
    ids=["two", "one", "config only"],
)
def test_the_question_names_only_the_parts_the_backup_holds(parts: list, named: str) -> None:
    listing = [dict(_BACKUPS[0]), {**_BACKUPS[1], "parts": parts}]
    out = _backups(
        "answer = false;" + _press_restore() + "out.asked = asked;",
        listing=f"{{ body: {{ backups: {json.dumps(listing)} }} }}",
    )
    assert out["asked"][0]["message"] == (
        "The settings from 28 Oct 2026, 20:40 (made before the update to 0.5.0rc3, version 0.5.0rc2) replace the "
        f"current ones, {named}and the station restarts. This station's name, network access and local file paths "
        "stay as they are. A backup of the current settings is saved on the station first."
    )


def test_a_restore_names_its_backup_and_waits_for_a_new_openfollow() -> None:
    out = _backups(
        f"answers['POST /api/config/backups/restore'] = {{ body: {json.dumps(_RESET)} }};"
        + _press_restore()
        + "out.sent = [shown(), requests[requests.length - 1]];"
        "release(); await settle();"
        "info = { body: { instance: 'old' } }; await tick(2000); out.dying = [shown(), reloaded];"
        "info = { body: { instance: 'new' } }; await tick(2000); out.back = reloaded;"
        "out.toasts = toasts; out.error = errorLine();"
    )
    assert out == {
        "sent": [
            _progress(),
            {"method": "POST", "url": "/api/config/backups/restore", "body": {"name": _BACKUPS[1]["name"]}},
        ],
        "dying": [_progress(), 0],
        "back": 1,
        "toasts": [],
        "error": None,
    }


def test_a_restore_without_a_backup_says_so_after_the_reload() -> None:
    out = _backups(
        f"answers['POST /api/config/backups/restore'] = {{ body: {json.dumps({**_RESET, 'backup_error': 'x'})} }};"
        + _press_restore()
        + "release(); await settle(); out.toasts = toasts; out.modal = shown();"
    )
    assert out == {
        "toasts": [["Restored the backup. No backup was made. Details in Logs.", "caution"]],
        "modal": _progress(),
    }


def test_a_restore_that_went_part_way_says_what_was_not_restored_and_waits_for_the_restart() -> None:
    partial = {
        "error": "The marker catalog could not be written.",
        "action": "OpenFollow is restarting with the rest of the backup.",
        "needs_restart": True,
        "restarting": True,
        "instance": "old",
    }
    out = _backups(
        f"answers['POST /api/config/backups/restore'] = {{ status: 500, body: {json.dumps(partial)} }};"
        + _press_restore()
        + "release(); await settle(); out.waiting = shown(); out.error = errorLine();"
        "info = { body: { instance: 'new' } }; await tick(2000); out.back = reloaded; out.toasts = toasts;"
    )
    assert out == {
        "waiting": _progress(
            "Not all restored. The marker catalog could not be written. "
            "OpenFollow is restarting with the rest of the backup."
        ),
        "error": None,
        "back": 1,
        "toasts": [["Not all restored. The marker catalog could not be written. Details in Logs.", "caution"]],
    }


def test_a_restore_part_way_without_a_backup_says_both() -> None:
    partial = {
        "error": "The marker catalog could not be written.",
        "action": "OpenFollow is restarting with the rest of the backup.",
        "restarting": True,
        "instance": "old",
        "backup_error": "disk full",
    }
    out = _backups(
        f"answers['POST /api/config/backups/restore'] = {{ status: 500, body: {json.dumps(partial)} }};"
        + _press_restore()
        + "release(); await settle(); out.toasts = toasts;"
    )
    assert out == {
        "toasts": [
            [
                "Not all restored. The marker catalog could not be written. No backup was made. Details in Logs.",
                "caution",
            ]
        ]
    }


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (
            "{ status: 409, body: { error: 'This backup was made by OpenFollow 0.6.0, which is newer than this "
            "station (0.5.0rc3).', action: 'Update the station first.' } }",
            "Not restored. This backup was made by OpenFollow 0.6.0, which is newer than this station (0.5.0rc3). "
            "Update the station first.",
        ),
        (
            "{ status: 422, body: { error: 'This backup could not be read.', action: 'Choose another one.' } }",
            "Not restored. This backup could not be read. Choose another one.",
        ),
        (
            "{ status: 404, body: { error: 'This backup is no longer on the station.', action: 'Reload the page.' } }",
            "Not restored. This backup is no longer on the station. Reload the page.",
        ),
        (
            "'unreachable'",
            "Not restored. The station did not answer. Check that it is switched on and on this network, "
            "then try again.",
        ),
    ],
    ids=["newer", "damaged", "gone", "unreachable"],
)
def test_a_refused_restore_closes_the_progress_and_says_why_under_the_list(answer: str, error: str) -> None:
    out = _backups(
        f"answers['POST /api/config/backups/restore'] = {answer};"
        + _press_restore()
        + "release(); await settle(); await tick(2000);"
        "out.modal = shown(); out.error = errorLine();"
        "out.under = document.querySelector('#backups-list').nextSibling.className;"
    )
    assert out == {"modal": None, "error": error, "under": "save-error"}


# -- A switch to Simple network mode that clears a web UI pin in force ---------------------

_BASE = (_TEMPLATES / "base.tpl").read_text(encoding="utf-8")
_TOAST_MS = int(re.search(r"const TOAST_MS = (\d+);", _BASE).group(1))
_SWITCH_SCRIPT = (
    f"var TOAST_MS = {_TOAST_MS}, storable = true, toasts = [], delays = [];\n"
    "function toastOnNextLoad(message, level) { toasts.push([message, level]); return storable; }\n"
    "var queueTimeout = setTimeout;\n"
    "setTimeout = function (fn, ms) { delays.push(ms); return queueTimeout(fn); };\n"
    "function netConfirmSimple(preview) {"
    + function_body(_BASE, "netConfirmSimple")
    + "}\nasync function netSwitchMode(input) {"
    + function_body(_BASE, "netSwitchMode")
    + "}"
)


def _switch_markup(mode: str) -> str:
    return (
        '<div id="network-interface"><form class="section">'
        '<div id="net-busy" class="network-banner network-banner-info network-banner-busy" role="status" hidden>'
        '<span class="modal-spinner" aria-hidden="true"></span><span class="net-busy-text"></span></div>'
        f'<div class="seg-toggle net-mode-switch" data-mode="{mode}">'
        f'<input type="radio" name="network_mode" value="simple"{" checked" if mode == "simple" else ""}>'
        f'<input type="radio" name="network_mode" value="advanced"{" checked" if mode == "advanced" else ""}></div>'
        '<div class="actions"></div></form></div>'
    )


_PREVIEW = {"station": "eth0", "pins": [], "vlans": [], "kept": [], "remove": [], "restart": True}


def _switch(mode_answer: str, steps: str, *, restart: bool = True, to: str = "simple") -> Any:
    return _run(
        f"answers['GET /section/network/mode/preview'] = {{ body: {json.dumps({**_PREVIEW, 'restart': restart})} }};"
        f"answers['POST /section/network/mode'] = {mode_answer};"
        "holdWhen = function (r) { return r.method === 'POST'; };"
        f"netSwitchMode(document.querySelector('input[value={to}]')); await settle();"
        "if (modal && modal.title === 'Switch to Simple network mode?') modal.press('Switch to Simple');"
        "await settle();" + steps,
        markup=_switch_markup("advanced" if to == "simple" else "simple"),
        script=_SWITCH_SCRIPT,
    )


_REFUSED_ANSWER = (
    "{ body: '', headers: { 'X-OpenFollow-Restart-Refused': 'An update is running. Restart once it has finished.' } }"
)


def _radios() -> str:
    return "document.querySelectorAll('input').map(function (r) { return [r.disabled, r.checked]; })"


def _busy() -> str:
    return "[document.getElementById('net-busy').hidden, document.querySelector('.net-busy-text').textContent]"


@pytest.mark.parametrize("previewed", [True, False], ids=["preview-restarts", "preview-does-not"])
def test_a_switch_that_restarts_shows_the_progress_once_the_station_names_its_process(previewed: bool) -> None:
    out = _switch(
        "{ body: '', headers: { 'X-OpenFollow-Restarting': 'old' } }",
        # While it is sent the page stays open, so a password prompt can be answered.
        f"out.sent = [shown(), {_radios()}];"
        "release(); await settle(); out.answered = shown();"
        "info = { body: { instance: 'old' } }; await tick(2000); out.dying = reloaded;"
        "info = 'unreachable'; await tick(2000); out.away = reloaded;"
        "info = { body: { instance: 'new' } }; await tick(2000); out.back = reloaded; out.toasts = toasts;",
        restart=previewed,
    )
    assert out == {
        "sent": [None, [[True, False], [True, True]]],
        "answered": _progress(_MOVED_NOTE),
        "dying": 0,
        "away": 0,
        "back": 1,
        "toasts": [],
    }


def test_a_switch_whose_station_does_not_come_back_names_the_network_screen() -> None:
    out = _switch(
        "{ body: '', headers: { 'X-OpenFollow-Restarting': 'old' } }",
        "release(); await settle(); await tick(90000); out.body = shown().body;",
    )
    assert f'<div class="notice-sub">{_MOVED}</div>' in out["body"]


def test_a_switch_whose_restart_an_update_refused_says_so_after_the_reload() -> None:
    out = _switch(
        _REFUSED_ANSWER,
        "release(); await settle(); out.reloaded = reloaded; out.toasts = toasts; out.modal = shown();"
        "await tick(2000); out.polls = urls().length;",
    )
    assert out == {
        "reloaded": 1,
        "toasts": [["Not restarted. An update is running. Restart once it has finished.", "caution"]],
        "modal": None,
        "polls": 2,
    }


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ("{ status: 500, body: { error: 'Disk full.' } }", "Not switched. Disk full."),
        ("'unreachable'", _UNREACHABLE.replace("Not restarted.", "Not switched.")),
        (
            "{ body: '', redirected: true }",
            "Not switched. Your session has expired. Reload the page and sign in again.",
        ),
    ],
    ids=["error", "unreachable", "session-expired"],
)
def test_a_switch_that_fails_hides_the_busy_line_and_puts_the_mode_back(answer: str, error: str) -> None:
    out = _switch(
        answer,
        f"release(); await settle(); out.modal = shown(); out.error = errorLine(); out.radios = {_radios()};"
        f"out.busy = {_busy()}; out.reloaded = reloaded;",
    )
    assert out == {
        "modal": None,
        "error": error,
        "radios": [[False, False], [False, True]],
        "busy": [True, "Switching to Simple…"],
        "reloaded": 0,
    }


@pytest.mark.parametrize("to", ["simple", "advanced"])
def test_a_switch_shows_it_is_busy_until_the_station_answers(to: str) -> None:
    out = _switch(
        "{ body: '' }",
        f"out.sent = {_busy()}; release(); await settle(); out.answered = {_busy()};",
        restart=False,
        to=to,
    )
    assert out == {
        "sent": [False, f"Switching to {to.capitalize()}…"],
        "answered": [True, f"Switching to {to.capitalize()}…"],
    }


def test_a_refused_restart_the_reload_cannot_carry_is_shown_before_the_reload() -> None:
    out = _switch(
        _REFUSED_ANSWER,
        "storable = false; release(); await settle(); out.reloaded = reloaded; out.delays = delays;"
        "timeouts[timeouts.length - 1](); out.later = reloaded;",
    )
    assert out == {"reloaded": 0, "delays": [_TOAST_MS], "later": 1}


def test_a_switch_that_does_not_restart_reloads_into_the_new_mode() -> None:
    out = _switch(
        "{ body: '' }",
        "out.sent = shown(); release(); await settle(); out.reloaded = reloaded; out.toasts = toasts;"
        "out.modal = shown(); await tick(2000); out.polls = urls().length;",
        restart=False,
    )
    assert out == {"sent": None, "reloaded": 1, "toasts": [], "modal": None, "polls": 2}


# -- Export: a refusal is reported on the page, a file is downloaded ------------------


def _export(answer: str) -> Any:
    return _run(
        f"answers['GET /api/config/export'] = {answer};"
        "var made = [], create = document.createElement.bind(document);"
        "document.createElement = function (tag) { var el = create(tag); made.push(el); return el; };"
        "await exportConfig(); await settle();"
        "out.error = errorLine();"
        "out.links = made.filter(function (el) { return el.tagName === 'A'; })"
        ".map(function (el) { return [el.download, String(el.href).slice(0, 5)]; });",
        markup=_TRANSFER_MARKUP,
        script=_TRANSFER_SCRIPT,
    )


def test_an_export_the_station_refused_says_why_and_downloads_nothing() -> None:
    refusal = {"error": "The settings file on this station is empty", "action": "Restart OpenFollow."}
    out = _export(json.dumps({"status": 409, "body": refusal}))
    assert out == {
        "error": "Not exported. The settings file on this station is empty. Restart OpenFollow.",
        "links": [],
    }


def test_an_export_downloads_the_file_under_the_name_the_station_gave() -> None:
    out = _export(
        json.dumps(
            {
                "body": {"psn_system_name": "Stage"},
                "headers": {"Content-Disposition": 'attachment; filename="Stage.ofsettings"'},
            }
        )
    )
    assert out == {"error": None, "links": [["Stage.ofsettings", "blob:"]]}


# -- Restart Station / Shut Down Station ---------------------------------------------

_DIAGNOSTICS = (_TEMPLATES / "partials" / "diagnostics.tpl").read_text(encoding="utf-8")


def _station_progress(title: str, status: str, note: str) -> dict[str, Any]:
    return {
        "title": title,
        "body": '<div class="modal-progress"><div class="modal-spinner"></div>'
        f'<p role="status" aria-live="polite" tabindex="-1">{status}</p></div><p>{note}</p>',
        "locked": True,
        "buttons": [],
    }


_STATION_RESTARTING = _station_progress("Restart Station", "Restarting the station…", _RELOADS)
_SHUTTING_DOWN = _station_progress(
    "Shut Down Station", "Shutting down…", "Keep power connected until this says it is safe."
)


@pytest.mark.parametrize(
    ("onclick", "title", "label"),
    [
        ("openfollowStationRestart()", "Restart station?", "Restart Station"),
        ("openfollowStationShutdown()", "Shut down station?", "Shut Down Station"),
    ],
)
def test_each_station_action_is_on_overview_and_asks_first(onclick: str, title: str, label: str) -> None:
    assert f'onclick="{onclick}"' in _DIAGNOSTICS
    out = _run("answer = false; await press(ONCLICK); out.asked = asked; out.urls = urls();", onclick)
    (asked,) = out["asked"]
    assert (asked["title"], asked["confirmLabel"], asked["danger"]) == (title, label, True)
    assert "A recording in progress is ended and kept." in asked["message"]
    assert out["urls"] == []


def test_a_station_restart_reloads_once_the_station_is_back_and_waits_three_minutes() -> None:
    out = _run(
        "answers['POST /api/station/restart'] = { body: { success: true, instance: 'old' } };"
        "await confirmHeld(ONCLICK); out.held = shown(); release(); await settle();"
        "await tick(179999); out.waiting = shown(); await tick(1); out.gone = shown().title;"
        "out.urls = urls()[0];",
        "openfollowStationRestart()",
    )
    assert out == {
        "held": _STATION_RESTARTING,
        "waiting": _STATION_RESTARTING,
        "gone": "Station not back",
        "urls": "POST /api/station/restart",
    }


def test_a_station_restart_reloads_when_a_new_openfollow_answers() -> None:
    out = _run(
        "answers['POST /api/station/restart'] = { body: { success: true, instance: 'old' } };"
        "await press(ONCLICK); info = { body: { instance: 'new' } }; await tick(2000); out.reloaded = reloaded;",
        "openfollowStationRestart()",
    )
    assert out == {"reloaded": 1}


@pytest.mark.parametrize(
    ("onclick", "path", "lead"),
    [
        ("openfollowStationRestart()", "/api/station/restart", "Not restarted."),
        ("openfollowStationShutdown()", "/api/station/shutdown", "Not shut down."),
    ],
)
def test_a_refused_station_action_closes_the_dialog_and_says_why(onclick: str, path: str, lead: str) -> None:
    out = _run(
        f"answers['POST {path}'] = {{ status: 409, body: {json.dumps(_REFUSAL)} }};"
        "await press(ONCLICK); out.error = errorLine(); out.modal = shown();"
        f"answers['POST {path}'] = 'unreachable'; await press(ONCLICK); out.unreachable = errorLine();",
        onclick,
    )
    assert out == {
        "error": f"{lead} An update is running. Restart once it has finished.",
        "modal": None,
        "unreachable": _UNREACHABLE.replace("Not restarted.", lead).replace("save again", "try again"),
    }


def test_a_shutdown_says_it_is_safe_only_after_the_station_stopped_answering() -> None:
    out = _run(
        "answers['POST /api/station/shutdown'] = { body: { success: true, instance: 'old' } };"
        "info = { body: { instance: 'old' } };"
        "await press(ONCLICK); await tick(2000); await tick(2000); out.answering = shown();"
        # One poll without an answer is a slow station, not one that is off.
        "info = 'unreachable'; await tick(2000); info = { body: { instance: 'old' } }; await tick(2000);"
        "info = 'unreachable'; await tick(2000); await tick(2000); out.down = shown();"
        # The answer between reset the count: the station is still polled for a third miss.
        "var before = urls().length; await tick(2000); out.settling = [shown(), urls().length - before];"
        "timeouts[timeouts.length - 1](); out.safe = shown();"
        "var polls = urls().length; await tick(2000); out.after = urls().length - polls;"
        "modal.press('Close'); out.closed = shown();",
        "openfollowStationShutdown()",
    )
    assert out == {
        "answering": _SHUTTING_DOWN,
        "down": _SHUTTING_DOWN,
        "settling": [_SHUTTING_DOWN, 1],
        "safe": {
            "title": "Station shut down",
            "body": (
                '<p class="station-off">It is safe to remove power. '
                "On a Raspberry Pi, wait until the green light is off.</p>"
            ),
            "locked": False,
            "buttons": ["Close"],
        },
        "after": 0,
        "closed": None,
    }


def test_two_polls_that_find_the_station_gone_say_it_is_safe_once() -> None:
    out = _run(
        "answers['POST /api/station/shutdown'] = { body: { success: true, instance: 'old' } };"
        "await press(ONCLICK); info = 'unreachable'; await tick(2000); await tick(2000);"
        "holdWhen = function (r) { return r.url === '/api/info'; };"
        "now += 2000; tickIntervals(); now += 2000; tickIntervals(); await settle();"
        "release(); await settle();"
        "out.safe = 0;"
        "for (var fn of timeouts.slice()) { fn(); if (modal && modal.title === 'Station shut down') {"
        " out.safe++; modal.press('Close'); } }",
        "openfollowStationShutdown()",
    )
    assert out == {"safe": 1}


def test_a_station_that_keeps_answering_is_reported_as_still_on_after_three_minutes() -> None:
    out = _run(
        "answers['POST /api/station/shutdown'] = { body: { success: true, instance: 'old' } };"
        "info = { body: { instance: 'old' } };"
        "await press(ONCLICK); await tick(179999); out.waiting = shown(); await tick(1); out.still = shown();"
        "var polls = urls().length; await tick(2000); out.after = urls().length - polls;",
        "openfollowStationShutdown()",
    )
    assert out == {
        "waiting": _SHUTTING_DOWN,
        "still": {
            "title": "Station still on",
            "body": '<div class="notice error">The station has kept answering for 180 s.<div class="notice-sub">'
            "Check it on its own screen before removing power.</div></div>",
            "locked": False,
            "buttons": ["Close"],
        },
        "after": 0,
    }


def test_a_proxy_answering_for_a_station_that_is_off_counts_as_no_answer() -> None:
    out = _run(
        "answers['POST /api/station/shutdown'] = { body: { success: true, instance: 'old' } };"
        "await press(ONCLICK); info = { status: 502 }; for (var i = 0; i < 4; i++) await tick(2000);"
        "timeouts[timeouts.length - 1](); out.title = shown().title;",
        "openfollowStationShutdown()",
    )
    assert out == {"title": "Station shut down"}
