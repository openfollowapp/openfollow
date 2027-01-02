/*
 * A decimal comma in a number field.
 *
 * A browser set to a language with a decimal point drops a comma typed into an
 * ``<input type="number">`` ("3,5" becomes 35) or refuses the whole number; one
 * set to a language with a decimal comma takes both. So a comma goes in as a
 * point, in every number field of the page, whenever it was added. Text with a
 * point or more commas ("1,234.5", "1,234,567") is left to the browser.
 */
(function () {
    'use strict';

    document.addEventListener('beforeinput', function (evt) {
        var field = evt.target, text = evt.data;
        if (!field || field.tagName !== 'INPUT' || field.type !== 'number') return;
        if (!evt.cancelable || !/^[^.,]*,[^.,]*$/.test(text || '')) return;
        evt.preventDefault();
        // Typed in rather than set, so the cursor, undo and the field's input event stay the browser's.
        document.execCommand('insertText', false, text.replace(',', '.'));
    });
})();
