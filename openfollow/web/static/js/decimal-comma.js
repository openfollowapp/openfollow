/*
 * A decimal comma in a number field.
 *
 * A browser set to a language with a decimal point drops a comma typed into an
 * ``<input type="number">`` ("3,5" becomes 35) or refuses the whole number; one
 * set to a language with a decimal comma takes both. So a comma goes in as a
 * point, in every number field of the page, whenever it was added. Text that
 * has a point as well ("1,234.5") keeps its commas to the browser.
 */
(function () {
    'use strict';

    document.addEventListener('beforeinput', function (evt) {
        var field = evt.target, text = evt.data;
        if (!field || field.tagName !== 'INPUT' || field.type !== 'number') return;
        if (!evt.cancelable || !text || text.indexOf(',') < 0 || text.indexOf('.') >= 0) return;
        evt.preventDefault();
        // Typed in rather than set, so the cursor, undo and the field's input event stay the browser's.
        document.execCommand('insertText', false, text.replace(/,/g, '.'));
    });
})();
