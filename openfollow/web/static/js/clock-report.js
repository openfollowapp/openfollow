/*
 * OpenFollow clock report.
 *
 * Every page tells the station the browser's clock, which an offline station
 * takes over while no better time source is in reach. The first request
 * measures the round trip, so the second can add the half that passes before
 * it arrives. A report that fails is dropped: the next one is a minute away.
 */
(function (root) {
    'use strict';

    var EVERY_MS = 60000;
    // Half of a slower round trip could be off by more than the station tolerates.
    var MAX_ROUND_TRIP_MS = 2000;

    async function reportClock() {
        if (root.document.hidden) return;
        try {
            var asked = root.performance.now();
            var answer = await root.fetch('/api/clock', { cache: 'no-store' });
            var roundTrip = root.performance.now() - asked;
            if (!answer.ok || roundTrip > MAX_ROUND_TRIP_MS) return;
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
