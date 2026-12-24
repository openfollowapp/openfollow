/*
 * OpenFollow OSC lists: unsaved rows and the shared destinations.
 *
 * Every change to a transmitter or destination answers with its whole list. A
 * row the operator edited and has not saved keeps its element, with what was
 * typed, across that swap; the row the swap saved, and one that is gone, do not.
 *
 * A new, renamed or deleted destination shows in every transmitter's
 * Destination list at once: each destination row carries its label
 * (``data-option``) and its short form for a collapsed row (``data-target``).
 *
 * A change sent while another's answer is due swaps the list that answer drew.
 *
 *   heldRows(section, saved)   take the unsaved rows out; -> putBack(newSection)
 */
(function () {
    'use strict';
    var LISTS = '#osc-bindings-section, #osc-destinations-section';
    var ROW = '.osc-binding-row, .osc-destination-row';
    var FORM = '.osc-binding-form, .osc-destination-form';
    var held = null;
    var asked = [];  // htmx's requests for a list, each swapping the element its ``target`` names

    function list(root, sel) { return Array.prototype.slice.call(root.querySelectorAll(sel)); }

    function edited(evt) {
        var form = evt.target && evt.target.closest ? evt.target.closest(FORM) : null;
        if (form) form.dataset.edited = '1';
    }

    // A chosen destination that is gone stays chosen, as the server draws it.
    function fillDestinations(select, options) {
        var chosen = select.value;
        list(select, 'option').forEach(function (option) { if (option.value) option.remove(); });
        if (chosen && !options.some(function (o) { return o.value === chosen; })) {
            options = [{ value: chosen, label: '(missing destination)', missing: true }].concat(options);
        }
        options.forEach(function (o) {
            var option = document.createElement('option');
            option.value = o.value;
            option.textContent = o.label;
            option.disabled = !!o.missing;
            select.appendChild(option);
        });
        select.value = chosen;
    }

    function showDestinations(section) {
        var targets = {};
        var options = list(section, '.osc-destination-row').map(function (row) {
            targets[row.dataset.rowId] = row.dataset.target;
            return { value: row.dataset.rowId, label: row.dataset.option };
        });
        list(document, '.osc-binding-form select[name="destination_id"]').forEach(function (select) {
            fillDestinations(select, options);
        });
        list(document, '.osc-binding-target[data-destination-id]').forEach(function (el) {
            el.textContent = targets[el.dataset.destinationId] || '(no destination)';
        });
    }

    // The message editor's caret, in characters: it draws its content anew as it leaves the page.
    function caretIn(editor) {
        var sel = editor && editor.isContentEditable ? window.getSelection() : null;
        if (!sel || !editor.contains(sel.focusNode)) return null;
        var before = document.createRange();
        before.selectNodeContents(editor);
        before.setEnd(sel.focusNode, sel.focusOffset);
        return before.toString().length;
    }

    // Beside a placeholder, never inside: it is no text to edit.
    function putCaret(editor, at) {
        var sel = window.getSelection(), nodes = editor.childNodes;
        for (var i = 0; i < nodes.length; i++) {
            var length = nodes[i].textContent.length;
            if (at <= length) {
                if (nodes[i].nodeType === 3) sel.collapse(nodes[i], at);
                else sel.collapse(editor, at ? i + 1 : i);
                return;
            }
            at -= length;
        }
        sel.collapse(editor, nodes.length);
    }

    function heldRows(section, saved) {
        var focused = document.activeElement, caret = caretIn(focused);
        var rows = list(section, ROW).filter(function (row) {
            return row.querySelector(FORM).dataset.edited === '1' && !row.contains(saved || null);
        });
        rows.forEach(function (row) { row.remove(); });
        return function putBack(fresh) {
            list(fresh, ROW).forEach(function (row) {
                var kept = rows.filter(function (r) { return r.dataset.rowId === row.dataset.rowId; })[0];
                if (!kept) return;
                var now = row.querySelector('select[name="destination_id"]');
                if (now) {
                    fillDestinations(kept.querySelector('select[name="destination_id"]'), list(now, 'option')
                        .filter(function (o) { return o.value && !o.disabled; })
                        .map(function (o) { return { value: o.value, label: o.textContent }; }));
                }
                row.replaceWith(kept);
                if (kept.contains(focused)) {
                    focused.focus();
                    if (caret !== null) putCaret(focused, caret);
                }
            });
        };
    }

    document.addEventListener('input', edited);
    document.addEventListener('change', edited);

    document.addEventListener('htmx:beforeRequest', function (evt) {
        asked = asked.filter(function (r) { return r.xhr.readyState !== 4; });
        var target = evt.detail.target;
        if (target && target.matches && target.matches(LISTS)) asked.push(evt.detail);
    });
    document.addEventListener('htmx:beforeSwap', function (evt) {
        var section = evt.detail.target;
        if (!evt.detail.shouldSwap || !section || !section.matches || !section.matches(LISTS)) return;
        // A row's own form is the row being saved; its Duplicate and the drag handle leave it unsaved.
        var elt = (evt.detail.requestConfig || {}).elt;
        var saved = elt && elt.matches && elt.matches(FORM) ? elt : null;
        held = { id: section.id, putBack: heldRows(section, saved) };
    });
    document.addEventListener('htmx:afterSwap', function (evt) {
        var section = evt.target;
        if (!section || !section.matches || !section.matches(LISTS)) return;
        asked.forEach(function (r) { if (r.target.id === section.id) r.target = section; });
        if (section.id === 'osc-destinations-section') showDestinations(section);
        if (held && held.id === section.id) {
            held.putBack(section);
            held = null;
        }
    });

    window.OpenFollow = window.OpenFollow || {};
    window.OpenFollow.heldRows = heldRows;
})();
