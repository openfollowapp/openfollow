/*
 * Says when the station stopped answering.
 *
 * It sends nothing of its own: the requests the page makes anyway (every page
 * polls while its tab is shown) are watched. When nothing was answered for
 * ``SILENT_MS`` since the first request still waiting or failed, the station is
 * silent: ``#station-silent`` shows with the time of the last answer, the body
 * carries ``station-silent`` (status chips turn neutral) and every request
 * still waiting is ended, so a save reports that the station did not answer
 * and a poll can ask again. Any answer, an error included, ends it, and every
 * poll in view refreshes at once.
 *
 * A request may take as long as it likes while the station answers others.
 *
 * ``OpenFollow.stationSilent.ended(xhr)`` is true for an htmx request ended
 * here; a script's ``fetch`` rejects with an ``AbortError``, as one it timed out
 * itself. An upload is never ended: the station waits for the rest of a body far
 * longer than this, and a resumed connection carries on where it was.
 */
(function (root) {
    'use strict';

    var SILENT_MS = 6000;
    // A check this late ran on a computer that slept or a tab that was held back: the wait starts again.
    var LATE_MS = 2000;
    var doc = root.document;
    var waiting = new Set();   // functions that end a request
    var ended = new WeakSet();
    var askedAt = null, timer = null, silent = false, lastAnswer = new Date();

    function show(on) {
        silent = on;
        var box = doc.getElementById('station-silent');
        if (box) {
            var at = box.querySelector('time');
            if (on && at) at.textContent = lastAnswer.toLocaleTimeString();
            box.hidden = !on;
        }
        doc.body.classList.toggle('station-silent', on);
    }

    function wait() {
        askedAt = Date.now();
        clearTimeout(timer);
        timer = setTimeout(check, SILENT_MS);
    }

    function check() {
        timer = null;
        if (askedAt === null) return;
        // A hidden tab polls nothing, so one slow answer there says nothing about the station.
        if (doc.hidden || Date.now() - askedAt > SILENT_MS + LATE_MS) {
            wait();
            return;
        }
        if (!silent) show(true);
        askedAt = null;
        var ends = Array.from(waiting);
        waiting.clear();
        ends.forEach(function (end) { end(); });
    }

    function asked(end) {
        waiting.add(end);
        if (askedAt === null) wait();
    }

    function answered() {
        askedAt = null;
        clearTimeout(timer);
        timer = null;
        lastAnswer = new Date();
        if (!silent) return;
        show(false);
        if (root.announcePollsShown) root.announcePollsShown();
    }

    doc.addEventListener('htmx:beforeSend', function (evt) {
        var xhr = evt.detail.xhr;
        function end() {
            ended.add(xhr);
            xhr.abort();
        }
        xhr.addEventListener('loadend', function () {
            waiting.delete(end);
            if (xhr.status > 0) answered();
        });
        asked(end);
    });

    function ours(input) {
        try {
            var url = new URL(input && input.url ? input.url : String(input), root.location.href);
            // A ``blob:`` of this page has the station's origin too.
            return url.protocol === root.location.protocol && url.origin === root.location.origin;
        } catch (e) {
            return false;
        }
    }

    // What was waiting while the tab was hidden gets its whole time once the polls run again.
    doc.addEventListener('visibilitychange', function () {
        if (!doc.hidden && askedAt !== null) wait();
    });

    function isUpload(init) {
        return !!(init && init.body instanceof Blob);
    }

    var send = root.fetch;
    if (send) {
        root.fetch = function (input, init) {
            if (!ours(input) || isUpload(init)) return send.call(root, input, init);
            var ctl = new AbortController();
            var given = (init && init.signal) || (input && input.signal);
            if (given) {
                if (given.aborted) ctl.abort(given.reason);
                else given.addEventListener('abort', function () { ctl.abort(given.reason); }, { once: true });
            }
            function end() { ctl.abort(new DOMException('The station did not answer.', 'AbortError')); }
            asked(end);
            return send.call(root, input, Object.assign({}, init, { signal: ctl.signal })).then(
                function (res) { waiting.delete(end); answered(); return res; },
                function (err) { waiting.delete(end); throw err; }
            );
        };
    }

    root.OpenFollow = root.OpenFollow || {};
    root.OpenFollow.stationSilent = { ended: function (xhr) { return ended.has(xhr); } };
})(window);
