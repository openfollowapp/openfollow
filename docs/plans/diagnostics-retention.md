# Plan: logs, settings and diagnostics bundles kept across restarts

Operators often report a problem days after the show. By then the settings have
changed and the log may have rolled out of what the bundle reads. The station
keeps its own log, every version of its settings and complete bundles taken when
something went wrong, within a size limit. The normal bundle hands them over.

## Layout

`/mnt/nvme/openfollow/diagnostics` when the NVMe is mounted, else `diagnostics`
beside `config.toml`:

- `logs/` – rotated log files, gzipped once closed
- `settings/` – redacted, time-stamped copies of the config
- `bundles/` – saved bundles, gzipped, the trigger in the name
- `running` – the marker of a run that has not ended in order

## Decisions

| Question | Decision |
|---|---|
| Size limit | One for all three folders, oldest file first: 200 MB on an NVMe, 50 MB elsewhere. The open log file and the newest settings copy are never dropped |
| Log writes | A queue and one writer thread. Synced every 10 s when there is something new, within 3 s of an error. A full or read-only disk never blocks the caller |
| Redaction | Before anything is written: `redact_log_line` for the log, `redact_config_dict` on the parsed file for the settings, so a password written by hand in any form is caught |
| Settings history | The writer compares the config file once a second and keeps a copy when its content changed. This covers every writer, a hand edit and a restore included |
| Unclean restart | The marker carries the boot id, which tells a crash of the app from a power loss. The bundle is taken once the web server is up |
| Throttle | One bundle per trigger in 10 min. For error lines, also one per distinct error and run, so one that repeats all day cannot push the logs out |
| Slot | One collection at a time. A manual export takes its slot at once and collects after an automatic one that is already running (up to ~20 s). The bundle of a stop waits for neither |
| Manual bundles | Kept in `bundles/` too, in place of the separate folder of 50. Copies already in that folder are moved over |
| ZIP | `ofdiag-<station>-<UTC>.zip`: the bundle as text at the top, then `bundles/`, `settings/`, `logs/`. Newest first until 30 MB, and a note names what was left out. Download and USB save are the same file, inside the USB helper's 32 MB cap |
| A recording's bundle | Stays the text file, without the archive |
| Video source probe (A5) in automatic bundles | Runs, at most once per automatic bundle and so throttled with it; the offline contract in CLAUDE.md names it |
| Bundle on an orderly stop | Complete. It starts with the stop request and runs beside the teardown; the live state is read before anything is stopped. `TimeoutStopSec` is 40 s |

## Checklist

- [x] `diagnostics_archive`: folder, size limit, log handler, settings history, run marker
- [x] Wire it into `main` and the crash restart
- [x] `auto_diagnostics`: one collection at a time, throttle
- [x] Triggers: unclean restart, video drop and No Signal, frame stall, output failing, interface lost, error lines
- [x] Bundle on stop, restart and update, with the stop timeout in every unit template
- [x] ZIP for download, USB save and Operator Screen; `.zip` in the shared name rule
- [x] Kept out of settings export, push and backup; pinned by tests
- [x] Help, architecture guides, packaging docs
- [x] Station check on two Pi 5 class stations (SD card with a display, NVMe without): crash, power loss (hard reset), stop, stop during the start, restart, reboot, package update, feed drop, full disk, download
- [x] Station check: saving the ZIP to a USB storage device from the Operator Screen (FAT32)
