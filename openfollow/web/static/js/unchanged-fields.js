/* SPDX-License-Identifier: AGPL-3.0-or-later
 * Copyright (C) 2026 OpenFollow Project
 * Copyright (C) 2026 Michel Honold and Paul Hermann
 *
 * A section save names the fields that still show what the page was loaded
 * with (``_unchanged``). The station leaves those as they are, so a page
 * opened earlier puts nothing back that another browser, the Operator Screen
 * or a push changed since.
 *
 * Loaded is what the markup says (``value``, ``checked``, ``selected``). A
 * control the markup cannot speak for carries ``data-was``: a hidden input,
 * whose value is its attribute, and a select whose options are loaded again
 * in place. ``data-changed`` marks one filled in for the operator. A field that
 * cannot be told is a changed one.
 *
 * ``data-save-together="name"`` on the element around them: fields that only
 * mean something together, so one of them changed sends them all.
 *
 *   unchangedFields(form)   the names, comma-separated
 *   fieldsSaved(form)       what the form shows is stored now, without a new form
 */
(function () {
    'use strict';
    var NAME = '_unchanged';

    function isUnchanged(el) {
        if (el.hasAttribute('data-changed')) return false;
        if (el.hasAttribute('data-was')) return el.value === el.getAttribute('data-was');
        if (el.type === 'hidden') return false;
        if (el.type === 'checkbox' || el.type === 'radio') return el.checked === el.defaultChecked;
        if (el.tagName === 'SELECT') {
            var options = Array.prototype.slice.call(el.options);
            return options.some(function (o) { return o.defaultSelected; })
                && options.every(function (o) { return o.selected === o.defaultSelected; });
        }
        return el.value === el.defaultValue;
    }

    function unchangedFields(form) {
        var state = {}, groups = {};
        Array.prototype.forEach.call(form.elements, function (el) {
            if (!el.name || el.name.charAt(0) === '_') return;
            state[el.name] = state[el.name] !== false && isUnchanged(el);
            var around = el.closest('[data-save-together]');
            if (around) {
                var group = around.getAttribute('data-save-together');
                (groups[group] = groups[group] || []).push(el.name);
            }
        });
        Object.keys(groups).forEach(function (group) {
            if (groups[group].every(function (name) { return state[name]; })) return;
            groups[group].forEach(function (name) { state[name] = false; });
        });
        return Object.keys(state).filter(function (name) { return state[name]; }).join(',');
    }

    function fieldsSaved(form) {
        Array.prototype.forEach.call(form.elements, function (el) {
            el.removeAttribute('data-changed');
            if (el.hasAttribute('data-was')) el.setAttribute('data-was', el.value);
            else if (el.type === 'checkbox' || el.type === 'radio') el.defaultChecked = el.checked;
            else if (el.tagName === 'SELECT') {
                Array.prototype.forEach.call(el.options, function (o) { o.defaultSelected = o.selected; });
            } else if (el.type !== 'hidden' && 'defaultValue' in el) el.defaultValue = el.value;
        });
    }

    function sectionForm(d) {
        var save = d && d.elt && d.elt.tagName === 'FORM' && String(d.verb).toLowerCase() === 'post';
        return save && String(d.path).indexOf('/section/') === 0 ? d.elt : null;
    }

    document.addEventListener('htmx:configRequest', function (evt) {
        var form = sectionForm(evt.detail);
        if (form) evt.detail.parameters[NAME] = unchangedFields(form);
    });

    // The answer draws the form anew, but not a control that belongs to it from elsewhere on the page.
    document.addEventListener('htmx:beforeSwap', function (evt) {
        var form = evt.detail.isError ? null : sectionForm(evt.detail.requestConfig);
        if (form) fieldsSaved(form);
    });

    window.OpenFollow = window.OpenFollow || {};
    window.OpenFollow.unchangedFields = unchangedFields;
    window.OpenFollow.fieldsSaved = fieldsSaved;
})();
