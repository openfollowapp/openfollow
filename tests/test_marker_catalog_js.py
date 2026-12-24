# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The marker catalog table (partials/marker.tpl), run in node on the fake DOM: its Conflict flag."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 - runs the local node binary on a fixed script
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.skipif(shutil.which("node") is None, reason="needs node")]

_TESTS = Path(__file__).parent
_TEMPLATE = _TESTS.parent / "openfollow" / "web" / "templates" / "partials" / "marker.tpl"

_PAGE = """
window.OpenFollow = {
    attachColorPicker: function () {}, nextUnusedColor: function () { return '#ff0000'; }, saveError: {},
};
var root = document.body.appendChild(document.createElement('div'));
root.setAttribute('id', 'marker-catalog-root');
function poll(conflicts) {
    var data = {
        entries: [{id: 3, name: 'Lead', color: '#ff0000'}, {id: 4, name: 'Second', color: '#00ff00'}],
        peer_selections: [{station_id: 'p1', station_name: 'Stage Left', controlled_ids: [3], viewer_ids: [3]}],
        this_station: {station_id: 'me', station_name: 'FOH', controlled_ids: [3], viewer_ids: [3]},
        next_free_id: 5,
    };
    if (conflicts !== undefined) data.marker_conflicts = conflicts;
    document.body.dispatchEvent(makeEvent('htmx:afterRequest', {
        detail: {elt: root, xhr: {responseText: JSON.stringify(data)}},
    }));
}
function flags() {
    var out = {};
    root.querySelectorAll('tr[data-marker-id]').forEach(function (tr) {
        out[tr.getAttribute('data-marker-id')] = {
            red: tr.classList.contains('conflict'),
            chip: tr.querySelectorAll('.conflict-flag').length,
        };
    });
    return out;
}
"""


def _script() -> str:
    text = _TEMPLATE.read_text(encoding="utf-8")
    start = text.index("<script>", text.index('id="marker-catalog-root"')) + len("<script>")
    return text[start : text.index("</script>", start)]


def _run(steps: str) -> Any:
    source = "\n".join(
        [
            (_TESTS / "_fake_dom.js").read_text(encoding="utf-8"),
            _PAGE,
            _script(),
            "var out = {};",
            steps,
            "process.stdout.write(JSON.stringify(out));",
        ]
    )
    node = shutil.which("node")
    assert node is not None
    done = subprocess.run([node, "-e", source], capture_output=True, text=True, timeout=20)  # nosec B603
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


_CONFLICT_3 = '[{"marker_id": 3, "stations": ["Stage Left"], "this_station": true}]'


def test_the_marker_the_runtime_lists_is_flagged_and_no_other() -> None:
    out = _run(f"poll({_CONFLICT_3}); out.flags = flags();")
    assert out["flags"] == {"3": {"red": True, "chip": 1}, "4": {"red": False, "chip": 0}}


@pytest.mark.parametrize("conflicts", ["[]", "undefined"], ids=["empty", "absent"])
def test_two_controllers_the_runtime_has_not_flagged_are_no_conflict(conflicts: str) -> None:
    """This station and a peer both list marker 3, but the flag is the runtime's to raise."""
    out = _run(f"poll({conflicts}); out.flags = flags();")
    assert out["flags"] == {"3": {"red": False, "chip": 0}, "4": {"red": False, "chip": 0}}


def test_a_conflict_the_runtime_withdraws_clears_at_the_next_poll() -> None:
    out = _run(f"poll({_CONFLICT_3}); out.before = flags()['3']; poll([]); out.after = flags()['3'];")
    assert out == {"before": {"red": True, "chip": 1}, "after": {"red": False, "chip": 0}}


_PARK_PAGE = """
window.OpenFollow.saveError = {clear: function () {}, boxFor: function () { return null; }, show: function () {}};
station = function () { return {status: 200, body: {success: true}}; };
function pollPark(parked, controlled) {
    controlled = controlled || [3];
    document.body.dispatchEvent(makeEvent('htmx:afterRequest', {detail: {elt: root, xhr: {responseText: JSON.stringify({
        entries: [{id: 3, name: 'Lead', color: '#ff0000'}, {id: 4, name: 'Second', color: '#00ff00'}],
        peer_selections: [],
        this_station: {
            station_id: 'me', station_name: 'FOH',
            controlled_ids: controlled, viewer_ids: controlled, parked_ids: parked,
        },
        next_free_id: 5,
    })}}}));
}
function radio(id, value) {
    return root.querySelector('tr[data-marker-id="' + id + '"] input[data-this-station][value="' + value + '"]');
}
function park(id) { return root.querySelector('tr[data-marker-id="' + id + '"] button[data-park]'); }
function parkState(id) { return {pressed: park(id).getAttribute('aria-pressed'), disabled: park(id).disabled}; }
function posted() {
    return requests.filter(function (r) { return r.url === '/api/markers/selection'; })
        .map(function (r) { return r.body.park; });
}
"""


def _run_async(steps: str) -> Any:
    """Like :func:`_run`, with ``await settle()`` available to let saves answer."""
    source = "\n".join(
        [
            (_TESTS / "_fake_dom.js").read_text(encoding="utf-8"),
            _PAGE,
            _script(),
            _PARK_PAGE,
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


def test_the_park_toggle_shows_the_saved_park_and_only_a_controlled_row_can_take_one() -> None:
    out = _run_async("pollPark([3]); out.lead = parkState(3); out.second = parkState(4);")
    assert out == {"lead": {"pressed": "true", "disabled": False}, "second": {"pressed": "false", "disabled": True}}


def test_a_click_on_p_sends_only_that_rows_change() -> None:
    out = _run_async(
        "pollPark([]); park(3).click(); await settle(); out.on = parkState(3);"
        " park(3).click(); await settle(); out.off = parkState(3); out.posted = posted();"
    )
    assert out["on"] == {"pressed": "true", "disabled": False}
    assert out["off"] == {"pressed": "false", "disabled": False}
    assert out["posted"] == [{"3": True}, {"3": False}]


def test_another_rows_save_never_sends_a_park_it_did_not_click() -> None:
    """A park the poll showed (set by OSC, say) is the station's; only a P click changes it."""
    out = _run_async(
        "pollPark([3]);"
        ' var ctrl = root.querySelector(\'tr[data-marker-id="4"] input[data-this-station][value="control"]\');'
        " ctrl.checked = true; ctrl.dispatchEvent(makeEvent('change')); await settle();"
        " out.posted = posted();"
    )
    assert out["posted"] == [{}]


def test_moving_a_parked_row_off_view_and_control_clears_its_park() -> None:
    out = _run_async(
        "pollPark([3]);"
        ' var view = root.querySelector(\'tr[data-marker-id="3"] input[data-this-station][value="view"]\');'
        ' var ctrl = root.querySelector(\'tr[data-marker-id="3"] input[data-this-station][value="control"]\');'
        " ctrl.checked = false; view.checked = true; view.dispatchEvent(makeEvent('change')); await settle();"
        " out.state = parkState(3); out.posted = posted();"
    )
    # The server drops the park of a marker that leaves View & Control; the save carries no change.
    assert out == {"state": {"pressed": "false", "disabled": True}, "posted": [{}]}


def test_a_park_set_elsewhere_shows_while_focus_stays_on_p() -> None:
    out = _run_async(
        "pollPark([]); park(3).focus(); pollPark([3]); out.parked = parkState(3);"
        " pollPark([]); out.unparked = parkState(3);"
    )
    assert out == {
        "parked": {"pressed": "true", "disabled": False},
        "unparked": {"pressed": "false", "disabled": False},
    }


def test_the_this_station_choice_follows_the_station_under_focus() -> None:
    """A click saves at once, so a toggle that keeps the focus holds nothing unsaved."""
    out = _run_async(
        "pollPark([]); radio(3, 'control').focus(); pollPark([], [4]);"
        " out.control = radio(3, 'control').checked; out.hide = radio(3, 'hide').checked;"
        " out.park = parkState(3);"
    )
    assert out == {"control": False, "hide": True, "park": {"pressed": "false", "disabled": True}}


def test_a_choice_is_kept_until_its_save_has_settled_and_sent_for_its_row_only() -> None:
    out = _run_async(
        "pollPark([]); radio(3, 'control').checked = false; radio(4, 'view').checked = true;"
        " radio(4, 'view').dispatchEvent(makeEvent('change'));"
        " pollPark([], [3]); out.inFlight = radio(4, 'view').checked; await settle();"
        " pollPark([], [3]); out.settling = radio(4, 'view').checked;"
        " out.changes = requests.map(function (r) { return r.body.changes; });"
    )
    assert out == {"inFlight": True, "settling": True, "changes": [{"4": "view"}]}


def test_the_colour_picked_for_a_new_marker_survives_the_poll_until_it_is_added() -> None:
    out = _run_edit(
        "function added() { return document.getElementById('new-marker-color'); }"
        "pollCatalog(LEAD, SECOND); out.suggested = !!added().dataset.value;"
        " added()._pick('#123456'); pollCatalog(LEAD, SECOND); out.kept = added().dataset.value;"
        " document.getElementById('add-marker-btn').click(); await settle(); out.puts = puts();"
        " pollCatalog(LEAD, SECOND); out.next = added().dataset.value;"
    )
    assert out["suggested"] is True
    assert out["kept"] == "#123456"
    assert out["puts"][0]["color"] == "#123456"
    assert out["next"] != "#123456"


_EDIT_PAGE = """
window.OpenFollow.saveError = {
    clear: function () {}, boxFor: function () { return null; }, show: function () {},
    fromResponse: function () { return Promise.resolve({}); },
};
window.OpenFollow.attachColorPicker = function (el, opts) {
    el._pick = function (hex) {
        el.dataset.value = hex;
        el.style.background = hex;
        (opts.onChange || function () {})(hex);
    };
};
station = function () { return {status: 200, body: {success: true}}; };
var realNow = Date.now;
function later(ms) { var base = realNow(); Date.now = function () { return base + ms; }; }
function pollCatalog(lead, second) {
    document.body.dispatchEvent(makeEvent('htmx:afterRequest', {detail: {elt: root, xhr: {responseText: JSON.stringify({
        entries: [{id: 3, name: lead[0], color: lead[1]}, {id: 4, name: second[0], color: second[1]}],
        peer_selections: [],
        this_station: {station_id: 'me', station_name: 'FOH', controlled_ids: [3], viewer_ids: [3], parked_ids: []},
        next_free_id: 5,
    })}}}));
}
function row(id) { return root.querySelector('tr[data-marker-id="' + id + '"]'); }
function nameOf(id) { return row(id).querySelector('[data-field="name"]'); }
function swatchOf(id) { return row(id).querySelector('[data-field="color"]'); }
function state(id) {
    return {
        name: nameOf(id).value,
        color: swatchOf(id).dataset.value,
        unsaved: !row(id).querySelector('.unsaved-chip').hidden,
        outlined: ['name', 'color'].filter(function (f) {
            return row(id).querySelector('[data-field="' + f + '"]').classList.contains('field-unsaved');
        }),
    };
}
function puts() {
    return requests.filter(function (r) { return r.method === 'PUT'; }).map(function (r) { return r.body; });
}
var LEAD = ['Lead', '#ff0000'];
var SECOND = ['Second', '#00ff00'];
"""


def _run_edit(steps: str) -> Any:
    return _run_async(_EDIT_PAGE + steps)


def test_a_rename_left_unsaved_survives_the_next_poll() -> None:
    """Clicking away from an edited name used to let the next poll put the catalog's name back."""
    out = _run_edit(
        "pollCatalog(LEAD, SECOND); typeInto(nameOf(3), 'Lead Vocal'); nameOf(3).blur();"
        " pollCatalog(LEAD, SECOND); out.lead = state(3); out.second = state(4);"
    )
    assert out["lead"] == {"name": "Lead Vocal", "color": "#ff0000", "unsaved": True, "outlined": ["name"]}
    assert out["second"] == {"name": "Second", "color": "#00ff00", "unsaved": False, "outlined": []}


def test_a_picked_colour_left_unsaved_survives_the_next_poll() -> None:
    out = _run_edit(
        "pollCatalog(LEAD, SECOND); swatchOf(3)._pick('#0000ff'); pollCatalog(LEAD, SECOND); out.lead = state(3);"
    )
    assert out["lead"] == {"name": "Lead", "color": "#0000ff", "unsaved": True, "outlined": ["color"]}


def test_a_row_the_operator_has_not_edited_follows_another_stations_change() -> None:
    out = _run_edit(
        "pollCatalog(LEAD, SECOND); typeInto(nameOf(3), 'Lead Vocal'); nameOf(3).blur();"
        " pollCatalog(['Lead', '#ff0000'], ['Spot', '#ffff00']); out.lead = state(3); out.second = state(4);"
    )
    assert out["lead"]["name"] == "Lead Vocal"
    assert out["second"] == {"name": "Spot", "color": "#ffff00", "unsaved": False, "outlined": []}


def test_a_held_colour_still_takes_another_stations_rename() -> None:
    out = _run_edit(
        "pollCatalog(LEAD, SECOND); swatchOf(3)._pick('#0000ff');"
        " pollCatalog(['Lead Vocal', '#ff0000'], SECOND); out.lead = state(3);"
    )
    assert out["lead"] == {"name": "Lead Vocal", "color": "#0000ff", "unsaved": True, "outlined": ["color"]}


def test_an_edit_typed_back_to_the_saved_value_is_clean_and_follows_the_catalog_again() -> None:
    out = _run_edit(
        "pollCatalog(LEAD, SECOND); typeInto(nameOf(3), 'Lead Vocal'); typeInto(nameOf(3), 'Lead');"
        " nameOf(3).blur(); out.typedBack = state(3);"
        " pollCatalog(['Spot', '#ff0000'], SECOND); out.renamed = state(3);"
    )
    assert out["typedBack"] == {"name": "Lead", "color": "#ff0000", "unsaved": False, "outlined": []}
    assert out["renamed"]["name"] == "Spot"


def test_another_station_saving_the_same_name_makes_the_edit_clean() -> None:
    out = _run_edit(
        "pollCatalog(LEAD, SECOND); typeInto(nameOf(3), 'Lead Vocal'); nameOf(3).blur();"
        " pollCatalog(['Lead Vocal', '#ff0000'], SECOND); out.lead = state(3);"
    )
    assert out["lead"] == {"name": "Lead Vocal", "color": "#ff0000", "unsaved": False, "outlined": []}


def test_a_save_sends_the_held_values_and_clears_the_unsaved_state() -> None:
    """A poll begun before the save carries the old values; it must not undo what was just saved."""
    out = _run_edit(
        "pollCatalog(LEAD, SECOND); typeInto(nameOf(3), 'Lead Vocal'); swatchOf(3)._pick('#0000ff');"
        " row(3).querySelector('[data-action=\"save\"]').click(); await settle();"
        " out.saved = state(3); out.puts = puts();"
        " pollCatalog(LEAD, SECOND); out.stalePoll = state(3);"
        " later(5000); pollCatalog(['Lead Vocal', '#0000ff'], SECOND); out.synced = state(3);"
        " pollCatalog(['Spot', '#0000ff'], SECOND); out.renamed = state(3).name;"
    )
    clean = {"name": "Lead Vocal", "color": "#0000ff", "unsaved": False, "outlined": []}
    assert out["puts"] == [{"name": "Lead Vocal", "color": "#0000ff"}]
    assert out["saved"] == clean
    assert out["stalePoll"] == clean
    assert out["synced"] == clean
    assert out["renamed"] == "Spot"


def test_a_failed_save_keeps_the_edit_unsaved_and_held() -> None:
    out = _run_edit(
        "station = function () { return {status: 500, body: {error: 'x'}}; };"
        " pollCatalog(LEAD, SECOND); typeInto(nameOf(3), 'Lead Vocal');"
        " row(3).querySelector('[data-action=\"save\"]').click(); await settle();"
        " later(5000); pollCatalog(LEAD, SECOND); out.lead = state(3);"
    )
    assert out["lead"] == {"name": "Lead Vocal", "color": "#ff0000", "unsaved": True, "outlined": ["name"]}


_PREDICTION_STEPS = """
function pollPrediction(profiles, controlled) {
    document.body.dispatchEvent(makeEvent('htmx:afterRequest', {detail: {elt: root, xhr: {responseText: JSON.stringify({
        entries: [{id: 3, name: 'Prediction', color: '#ff0000'}, {id: 4, name: 'Second', color: '#00ff00'}],
        peer_selections: [],
        this_station: {
            station_id: 'me', station_name: 'FOH', controlled_ids: controlled || [3], viewer_ids: [3, 4],
            parked_ids: [], prediction_profiles: profiles,
        },
        next_free_id: 5,
    })}}}));
}
function pred(id) { return root.querySelector('tr[data-marker-id="' + id + '"] select[data-prediction]'); }
function choose(el, value) { el.value = value; el.dispatchEvent(makeEvent('change')); }
function predictionLater(ms) { var base = Date.now(); Date.now = function () { return base + ms; }; }
function predictionPuts() {
    return requests.filter(function (r) { return r.url.indexOf('/api/markers/prediction/') === 0; })
        .map(function (r) { return [r.method, r.url, r.body]; });
}
"""


def test_the_prediction_column_is_feature_gated_and_lines_up_with_every_row() -> None:
    out = _run_async(
        _PREDICTION_STEPS + "pollPrediction({});"
        " out.head = root.querySelectorAll('th[data-feature=\"output_prediction\"]').length;"
        " out.cells = root.querySelectorAll('td[data-feature=\"output_prediction\"]').length;"
        " out.rows = root.querySelectorAll('tbody tr').length;"
    )
    assert out == {"head": 1, "cells": 3, "rows": 3}


def test_the_dropdown_offers_the_four_profiles_in_order() -> None:
    out = _run_async(
        _PREDICTION_STEPS + "pollPrediction({});"
        " out.options = pred(3).querySelectorAll('option').map(function (o) { return [o.value, o.textContent]; });"
    )
    assert out == {"options": [["off", "Off"], ["slow", "Slow"], ["medium", "Medium"], ["fast", "Fast"]]}


def test_the_profile_shows_and_only_a_controlled_row_can_change_it() -> None:
    out = _run_async(
        _PREDICTION_STEPS + "pollPrediction({'3': 'medium'});"
        " out.prediction = [pred(3).value, pred(3).disabled]; out.second = [pred(4).value, pred(4).disabled];"
    )
    assert out == {"prediction": ["medium", False], "second": ["off", True]}


@pytest.mark.parametrize("profile", ["off", "slow", "fast"])
def test_a_chosen_profile_saves_that_rows_value(profile: str) -> None:
    out = _run_async(
        _PREDICTION_STEPS + f"pollPrediction({{'3': 'medium'}}); choose(pred(3), {profile!r}); await settle();"
        " out.puts = predictionPuts();"
    )
    assert out["puts"] == [["PUT", "/api/markers/prediction/3", {"profile": profile}]]


def test_the_poll_never_overwrites_a_profile_just_saved() -> None:
    out = _run_async(
        _PREDICTION_STEPS + "pollPrediction({'3': 'slow'}); choose(pred(3), 'fast'); await settle();"
        " pollPrediction({'3': 'slow'}); out.stale = pred(3).value;"
        " predictionLater(5000); pollPrediction({'3': 'fast'}); out.synced = pred(3).value;"
    )
    assert out == {"stale": "fast", "synced": "fast"}


def test_a_profile_set_elsewhere_shows_at_the_next_poll() -> None:
    """OSC, a key or another browser changes it too."""
    out = _run_async(
        _PREDICTION_STEPS + "pollPrediction({'3': 'slow'}); pollPrediction({'3': 'fast'}); out.value = pred(3).value;"
        " pollPrediction({}); out.off = pred(3).value;"
    )
    assert out == {"value": "fast", "off": "off"}


@pytest.mark.parametrize("refusal", ["{status: 400, body: {error: 'x'}}", "'unreachable'"])
def test_a_refused_profile_gives_way_to_the_station_s_at_the_next_poll(refusal: str) -> None:
    out = _run_async(
        _PREDICTION_STEPS + "var shown = []; window.OpenFollow.saveError.show = function () { shown.push(1); };"
        " window.OpenFollow.saveError.fromResponse = function (r) { return r.json(); };"
        f" station = function () {{ return {refusal}; }};"
        " pollPrediction({'3': 'slow'}); choose(pred(3), 'fast'); await settle();"
        " pollPrediction({'3': 'slow'}); out.value = pred(3).value; out.shown = shown.length;"
    )
    assert out == {"value": "slow", "shown": 1}


def test_a_refused_change_reports_outside_what_scrolls_sideways() -> None:
    out = _run_async(
        "var at = null; window.OpenFollow.saveError.show = function (box, info, what, near) { at = near; };"
        " window.OpenFollow.saveError.fromResponse = function (r) { return r.json(); };"
        " station = function () { return {status: 400, body: {error: 'x'}}; };"
        " pollPark([]); park(3).click(); await settle(); out.at = at && at.className;"
    )
    assert out == {"at": "table-scroll"}


def test_a_slow_save_holds_the_chosen_profile_until_it_answers() -> None:
    """The hold starts when the save answers, so a poll during a long save never shows the old profile."""
    out = _run_async(
        _PREDICTION_STEPS + "holdWhen = function (r) { return r.url.indexOf('/api/markers/prediction/') === 0; };"
        " pollPrediction({'3': 'slow'}); choose(pred(3), 'fast'); await settle();"
        " predictionLater(5000); pollPrediction({'3': 'slow'}); out.during = pred(3).value;"
        " release(); await settle(); pollPrediction({'3': 'slow'}); out.after = pred(3).value;"
    )
    assert out == {"during": "fast", "after": "fast"}


def test_the_answer_to_an_earlier_save_leaves_a_later_choice_alone() -> None:
    out = _run_async(
        _PREDICTION_STEPS + "holdWhen = function (r) { return r.method === 'PUT'; };"
        " pollPrediction({'3': 'off'}); choose(pred(3), 'slow'); await settle();"
        " holdWhen = function () { return false; }; choose(pred(3), 'fast'); await settle();"
        " release(); await settle(); out.value = pred(3).value; out.puts = predictionPuts().length;"
    )
    assert out == {"value": "fast", "puts": 2}


def test_a_row_leaving_view_and_control_can_no_longer_change_its_profile() -> None:
    out = _run_async(
        _PREDICTION_STEPS
        + "pollPrediction({'3': 'fast'}); pollPrediction({}, []); out.prediction = [pred(3).value, pred(3).disabled];"
    )
    assert out == {"prediction": ["off", True]}
