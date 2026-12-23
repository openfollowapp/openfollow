# Plan: station clocks in step on an offline show LAN

A Pi without an RTC battery keeps the time it booted with, and an offline show
LAN has no NTP server to correct it. Log lines and diagnostics bundles of
several stations then cannot be lined up. The stations agree on one reference
(NTP, else a web browser, else another station) and follow it to within 0.12 s.

How it works is in the [network guide](../architecture/network.md#station-clock-runtimeclock_syncpy).

## Decisions

| Question | Decision |
|---|---|
| When is a Mac an NTP source? | Always. macOS has no unprivileged way to ask. It counts as freshly confirmed at each look, so a station with an older NTP answer of its own leads it |
| A browser running on a station | Ignored: it shows that station's own clock |
| An equal source that yields to an older one | Kept but not offered; it takes over once the older one is no longer heard |
| The time in the beacon | The reference's time, not the station's clock, so a follower stays within 0.12 s of the browser |
| How close? | 0.12 s to the reference, so 0.25 s between two stations, to line up log lines. Closer needs a clock that is slewed, not set (chrony) |

## Checklist

- [x] `ClockSync`: sources, ranking, expiry, boot id, setting the clock, status
- [x] Online sync hands the NTP answer over; `auto_time_sync` removed
- [x] Beacon time fields, validated; peer ages on the monotonic clock
- [x] `/api/clock` and `clock-report.js`
- [x] Clock row, `/api/stats`, bundle section A7
- [x] Help, guides, tests
- [x] Hardware check: two wired Pis without internet, one browser; a reboot; a revoked grant
- [x] Hardware check: a Mac on the same LAN; a browser running on a station; the grant from the `.deb`
- [ ] Hardware check: stations on Wi-Fi
