/*
 * OpenFollow clock report.
 *
 * Every page tells the station the browser's clock, which an offline station
 * takes over while no better time source is in reach. The first requests
 * measure the round trip, and the shortest counts, so the report can add the
 * half that passes before it arrives. A report that fails is dropped: the next
 * one is a minute away.
 */
(function (root) {
    'use strict';

    var EVERY_MS = 60000;
    // Half of a slower round trip could be off by a second.
    var MAX_ROUND_TRIP_MS = 2000;
    // Quick enough to stop measuring.
    var GOOD_ROUND_TRIP_MS = 50;
    var MEASUREMENTS = 5;

    async function reportClock() {
        if (root.document.hidden) return;
        try {
            var roundTrip = Infinity;
            for (var i = 0; i < MEASUREMENTS && roundTrip > GOOD_ROUND_TRIP_MS; i += 1) {
                var asked = root.performance.now();
                var answer = await root.fetch('/api/clock', { cache: 'no-store' });
                if (!answer.ok) return;
                roundTrip = Math.min(roundTrip, root.performance.now() - asked);
            }
            if (roundTrip > MAX_ROUND_TRIP_MS) return;
            await root.fetch('/api/clock', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ now_ms: root.Date.now() + roundTrip / 2 })
            });
        } catch (err) {
            // Offline or restarting; the poll tries again.
        }
    }

    root.reportClock = reportClock;
    root.setInterval(reportClock, EVERY_MS);
    root.document.addEventListener('visibilitychange', reportClock);
    reportClock();
})(window);
