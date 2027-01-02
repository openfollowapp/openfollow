# Diagnostics and drives

Covers `uri_redaction.py`, `power_health.py`, `web/diagnostics.py`, `runtime/removable_media.py`, `runtime/diagnostics_export.py`, `diagnostics_archive.py`, `runtime/auto_diagnostics.py`, `privilege/media_writer.py`. The rules that apply everywhere are in [CLAUDE.md](../../CLAUDE.md).

## Credential redaction (`uri_redaction.py`)
Stream URLs carry credentials inline (RTSP userinfo, the SRT `?passphrase=`, a camera login as `user=` / `password=` in the query or the path), so [`openfollow/uri_redaction.py`](../../openfollow/uri_redaction.py) is the one home for stripping them. It sits outside both the video and web packages because both reach for it, and it depends on nothing but the stdlib.

- `redact_uri(uri)` – a whole URI, for labels and our own log formatting. `strip_uri_userinfo` and `strip_uri_query_key` take a credential out of a URI; the second also makes room for the SRT passphrase typed into the form. Both operate on the query **textually**: a round trip through `urlencode` would percent-escape an SRT `?streamid=r=0,m=request` purely because an unrelated field was filled in, and would render the `***` mask as `%2A%2A%2A`.
- `redact_uris_in_text(text)` – for free text where a URI is one token among many. It matches `scheme://userinfo@` rather than extracting a whole URI, so two URIs adjacent on one line are each redacted instead of being swallowed as a single run.

Three surfaces consume it, and **a new one that displays, logs, or exports a stream URL must too**:

- **The status marker** ([`video/connection_status.py`](../../openfollow/video/connection_status.py)) redacts in `set_disconnected` / `set_reconnecting`, the two writers that take free text. They are handed GStreamer's raw error/debug string, which for an `rtspsrc` auth failure carries the full `location`; `error_message` is rendered on the projected HUD, served from `/api/stats`, and shown **verbatim** in the Video panel's failure banner, so redacting at the writer is what makes rendering it safe. A reader that redacted at the render site instead would publish the camera password on the next surface someone added.
- **The diagnostics config dump** – `redact_config_secrets` collapses `_SECRET_CONFIG_KEYS` (`web_pin`, `rtsp_user`, `rtsp_password`, `srt_passphrase`) to `"***"` / `"(empty)"`, whether a login is *set* being the whole useful content, and runs `_URI_CONFIG_KEYS` (`rtsp_url`, `srt_host`, `rtp_url`) through `redact_uri`, every other value through `redact_uris_in_text`. A URL key's value in an unparsed shape **fails closed** to `"***"`. Add a new credential or URL-valued field to the matching set. `format_bundle` runs the whole text through `redact_uris_in_text` once more, since an address can be typed into any name or host; the file name drops one from the station's name, and `build_zip` from the bundles and settings files an older version kept.
- **`redact_log_line`** is the single redactor for log content: the bundle's log tail, its failure extract, worker-thread tracebacks, and every line of the archive's log. **Do not add a log path that bypasses it.**

## Removable drives (`runtime/removable_media.py`)
The diagnostics bundle (and later settings / templates) can be saved to the top level of a USB drive or card reader, from Status & Diagnostics → Bundle & tools and from Settings → **Export Diagnostics File for Support** on the Operator Screen.

- **Listing** (`list_media`): `lsblk` on Linux, `diskutil` on macOS (an APFS stick's partition is only its container's store, so its volumes are read from the container); every removable partition with a label an operator recognises, writable or not, the reason when not. **Never the station's own disks**: a disk carrying `/`, `/boot/firmware` or `/mnt/nvme` is left out whatever its bus – the boot SD reports `hotplug: true`, so hotplug alone is not "removable". `list_media` (the pickers) logs a failed listing and lists nothing; `scan_media` raises `MediaError` instead, and the diagnostics USB table reads that one (`media_scan_provider`), so a failed listing reads as not checked, never as no device.
- **Writing** (`write_file`) enumerates afresh and accepts only an id from that list, never a path. A drive something else mounted (desktop automount, macOS `/Volumes`) is written directly, without overwriting, synced and left mounted – only what the station mounted does it unmount. One nothing mounted goes through the `media.write` grant: `/usr/share/openfollow/write-to-media write <device>`, a stdlib-only copy of `privilege/media_writer.py` run by `python3 -I` (**keep it stdlib-only**), name + bytes on stdin (`<name>\n<bytes>`), never prompting (`broker.run(..., stdin=bytes, allow_prompt=False)` – bytes are refused on a prompting run, since the password shares the pipe). The helper re-checks the device (USB, not a system disk, unmounted, FAT32 / exFAT / NTFS via `ntfs3` / ext4), the name rule it shares with the app (safe charset + `.zip` / `.txt` / `.ofsettings` / `.oftemplate`), a 32 MB cap, mounts `nosuid,nodev,noexec` under `/run/openfollow-media`, never overwrites (`-1`, `-2`), and unmounts on every path. One exit code + one sentence per failure; `WriteResult` carries the result and the next step separately.
- **The export** (`runtime/diagnostics_export.py`) holds **one slot across HUD and web**: both start it on its worker (`start`, busy → `False`) – the ~20 s collection must never run on the GTK main loop or a web request. The HUD reads `status()` each frame; the web dialog (`openfollowSaveToDrive` in `base.tpl`, over `GET /api/diagnostics/drives` and `GET`/`POST /api/diagnostics/export`) polls it, asking for its own export by number (`?generation=N`, answered from `last_done(WEB)`) because a newer export may already hold the slot. Both word it with `status_lines`, so the two screens say the same thing. `build_diagnostics_bundle(server, cfg)` in `web/routes.py` is the one builder the download, the drive save and the HUD share. It returns a ZIP: the bundle as text, then what the station kept (next section). It is built in memory (a ZIP of up to 30 MB), which goes back to the system afterwards (`runtime/free_memory.py`, asked for in `build_diagnostics_text`, so also for a bundle the station takes by itself and the one of a recording; see [video](video.md#connection-lifecycle)). `collecting` lets one collection run at a time: an export that starts while the station takes a bundle by itself shows *Collecting* at once and collects after it.
- **HUD** (`runtime/app_modes_media.py`): the picker lists drives through `MediaWatch` (a worker re-listing ~1 Hz while open), the highlight follows the drive id, rows that can't be written are skipped. A HUD export the operator left before it finished posts to the status corner (`_status_flags["diagnostics_export"]`): success green, cleared after 15 s; failure red until the export is reopened (where its reason shows) or a later export succeeds. Web exports never post there.

## What the station keeps (`diagnostics_archive.py`)

A report often comes days after the show, when the settings have changed and the log has rolled out. `DiagnosticsArchive`, opened by `main` around the app and its crash restarts, keeps three folders under `/mnt/nvme/openfollow/diagnostics` when the NVMe is mounted, else `diagnostics/` beside `config.toml`:

| Folder | Content |
|---|---|
| `logs/` | the app's log from INFO up, 2 MB per file, gzipped once closed |
| `settings/` | a redacted copy of the config, whenever its content changed |
| `bundles/` | the bundles the station took by itself and every one an operator downloaded or saved, the kind in the name |

- **Names:** `<number>-<UTC>[-<kind>].<ext>`. The number only grows and is the only order: a station without a clock battery can start in the past, so neither the stamp nor an mtime says which file is older.
- **Size limit:** one for all three, oldest first: 200 MB on the NVMe, 50 MB elsewhere, less when the disk has under 100 MB left for everything else. The open log, the newest settings copy and the newest bundle are never dropped.
- **It costs the show nothing.** The log handler only queues; one thread writes once a second and syncs every 10 s, within 3 s of an error. A full or read-only disk is said once and tried again every 30 s, while the queue keeps the newest 2000 lines, those of the refused write included (what the disk took of it is cut off again).
- **Redaction comes before the write:** `redact_log_line` for each line, `redact_config_dict` on the parsed config. The config is parsed, never matched line by line: a hand-edited file can write a password in ways no pattern expects. A file that doesn't parse leaves no copy.
- **The settings are read from the file,** compared once a second, so a hand edit or a restore leaves a copy like a save does.
- **How the last run ended:** `running` holds the boot id while a run lasts and is removed when it ends in order (a stop, a restart, Ctrl-C). Found at a start, it means a crash or kill in the same boot, a power loss or reset in another, and `unclean` where the system names no boot (macOS).
- **Device-local:** never in the settings export, a push or the pre-update backup.
- **The ZIP** (`build_zip`): the bundle as text, then `bundles/`, `settings/` and `logs/`, unpacked, newest first until 30 MB (the USB helper writes 32 MB), then `contents.txt`, which explains the folders and says how many older files were left out and where they are. A recording keeps the bundle as text, without the archive.
- **Section E5d** of the bundle says where the archive is, how full, how the last run ended, and lists the newest 50 saved bundles.
- A packaged station takes over bundles found loose in `/var/log/openfollow` and `~/.openfollow/diagnostics`.

## Automatic bundles (`runtime/auto_diagnostics.py`)

`AutoDiagnostics` looks at the runtime stats and the interface states once a second, on a thread of its own so a hung main loop is seen too. It takes a complete bundle for:

| Kind | When |
|---|---|
| `crash`, `power-loss`, `unclean` | the start after a run that did not end in order, also a crash `main` restarts from |
| `video-lost`, `no-signal` | a feed that was connected dropped; the retries ran out |
| `frame-stall` | the frame clock is older than `playback.stale_after_s`; until it first ran after the start, 15 s, since building the services holds it on a cold boot |
| `output-failing`, `interface-lost` | a sender starts to fail; an interface outage outlasts its grace period |
| `error` | an ERROR line, once per message and run |
| `stop`, `restart`, `update` | an orderly end |

- **Faults that belong together share a bundle:** it is taken 3 s after the first one, named by it, and its second line names them all.
- **One per kind in 10 min,** counted across restarts by the saved bundles, so a crash loop does not push the logs out.
- **A stop** (`StopBundle`): `AppRuntimeServices.shutdown` starts the bundle first and waits up to 6 s until the running services have been read (`_LIVE_SECTIONS` in `web/diagnostics.py`), stops them while the rest is collected, and ends by waiting for it, at most 28 s after the stop request. **Keep `TimeoutStopSec` (40 s, every unit template) and the shutdown page's `SHUTDOWN_SETTLE_MS` above that.** A crash's own teardown takes none: the next run does.
- **The app ends before Cage** (`ExecStop`, `packaging/debian/session.sh stopping`, every unit template): systemd would signal both at once, and GTK ends the process, or hangs in it, as soon as its display goes, so no orderly stop would run. The script signals the app, waits for it, and kills it after 34 s (15 s when Cage has died). A stop before the app runs kills Cage, which would otherwise wait for it. The app also keeps its SIGTERM handler for the whole teardown.

## Runtime state (A3)

Section A3 reads the live `/api/stats` snapshot. Under the video block, `camera latency` is the last successful **Measure latency** run (see [video](video.md#camera-latency-probe-runtimelatency_probepy)): its median, spread, sample count, how long ago it finished and the source type it measured, or `not measured`. A run that failed never replaces it, and nothing is kept across a restart.

## Video-source reachability probe (A5)

Section A5 of the bundle ([`web/diagnostics.py`](../../openfollow/web/diagnostics.py)) makes a single bounded TCP connect to the host the *operator's own* video input is configured to dial, plus a bounded DNS lookup for it. It answers the most common support question there is, whether the station can reach its camera at all, which no amount of local state can. It is one of the four outbound exceptions to the offline runtime contract: at most one per bundle, sends no stream data and reads nothing back, and is capped at ~2.5 s total. A bundle is one an operator asked for (a download, a save to a drive from the web UI or the Operator Screen, or **Start Recording**, which keeps a bundle in the recording's folder) or one the station takes by itself ([below](#automatic-bundles-runtimeauto_diagnosticspy)), throttled to one per kind in 10 min. It never runs on a timer or on the render path. When the resolved address is public rather than LAN, the section says so in the output.

## Clock (A7)

Section A7 reads the `clock` block of `/api/stats` (`ClockSync.status()`): the source or the station followed, when it was last confirmed, how far the clock is from it, why it was not set, the last correction, and every source of the same rank that disagrees by more than 2 s. The last correction explains a jump in the log's timestamps (see [Station clock](network.md#station-clock-runtimeclock_syncpy)).

## Network interfaces (E7)

Section E7 lists each interface's addresses with their origin and its DNS servers, both from the backend's strict read (`NetworkAdapter.read_address_sources`), then the default routes and the name servers in `/etc/resolv.conf`, which is where a lookup really goes on Linux (on macOS the row says that lookups do not use the file). The two DNS readings differ on purpose: behind a local stub the resolver's file names only the stub, and the interface rows name the servers behind it. An interface without a DNS server reads `none`; a reading that failed, a device NetworkManager does not configure, or an interface dhcpcd shows no lease for reads `[unavailable: <why>]` (`dns=None` with `dns_reason`), never `none`. On NetworkManager the servers of both address families are listed, on dhcpcd the IPv4 ones of the managed block or the lease, not those of a hand-written section. Servers that came with an address the interface no longer has (a stored lease) say so. The section only reads: it sends no DNS query.

## USB table (E8)

Section E8 lists every USB device and, in its OpenFollow column, what OpenFollow picks up on it. Exact evidence decides first: a gamepad by the USB ids in its SDL GUID, a 3D mouse by the USB ids its status reports, storage by the disks under it, a camera by the V4L2 devices under it (`/sys/class/video4linux/*` resolved up to the USB device, Linux only) when the USB Camera input lists that name. Only then does a name decide: MIDI ports, gamepads without USB ids, and cameras found under no USB device (every camera on macOS). A shared word is weak evidence, so a camera placed through sysfs is never offered to the name match, and another device sharing its vendor or model word stays unclaimed.

## Displays (E11)

Section E11 ([`web/diagnostics_display.py`](../../openfollow/web/diagnostics_display.py), Linux only) sets three readings of the displays side by side, so a display Cage dropped, one kanshi left extended and a desktop holding the screen read differently:

- **Kernel:** each `/sys/class/drm/cardN` with its driver and PCI ids (`boot display` marks the firmware's), and every connector with `status`, `enabled`, `dpms` and its modes.
- **Compositor:** every head Cage announces through wlr-output-management, enabled or not, with mode, position, scale and transform; then whether the enabled ones are mirrored (one position) or extended, and which connected connectors are not shown. [`wayland_outputs.py`](../../openfollow/wayland_outputs.py) is a read-only stdlib client: it binds `zwlr_output_manager_v1` at version 2, reads to the manager's `done` and disconnects without creating a configuration. Cage logs nothing when an output's first commit fails, so this reading is the only evidence of it.
- **Session:** this boot's unit journal, read once: kanshi's last verdict (applied, failed, no profile matched) with the modes its last profile could not set, and the wlroots / Cage lines (told apart from the app's by the `[file.c:line]` tag) that mention outputs, modes, swapchains, connectors, backends or renderers, and `session.sh`'s own line about a fallback, collapsed, capped and through `redact_log_line`. Then the default boot target and the display manager, running or not.

Each part says why when it could not be read, so a missing reading never reads as no display. A session that fell back (next section) has a `Kiosk session` row.

## Kiosk display fallback (`kiosk_display.py`)

The app and its web UI run inside Cage, so a display Cage cannot open would take the web UI with it. `packaging/debian/session.sh` therefore tries, one per start of the unit (systemd restarts it 5 s after a failure):

| Try | Cage | `OPENFOLLOW_KIOSK_DISPLAY` |
|---|---|---|
| 1, 2 | the unit's own settings (`drm`, `gles2`) | unset |
| 3 | `drm` with the `pixman` renderer: the CPU draws | `software` |
| 4 | `headless`: a virtual display nobody sees | `unusable` |
| 2, with no `/dev/dri/card*` | `headless` | `no-device` |

- **What counts as failed:** `$XDG_RUNTIME_DIR/openfollow-kiosk-attempts` is written before Cage starts and removed by the session's own command, which runs only once Cage has a display. A crash of the app later is therefore not a failed try, and every restart and boot begins with the normal one. A failed fourth try also starts over. `ExecStopPost` (`session.sh stopped`) drops the count while the unit has a job, which only a stop or restart gives it (Cage exits 1 on a signal too, so the result cannot tell), so a stop or restart during Cage's start is no failure.
- **Two normal tries**, because a graphics device still held by the splash or still appearing is over by the second.
- **Tries 3 and 4 leave each output its preferred mode** (`kanshi-fallback.config`): a virtual graphics card often has 16 MB, too little for the buffers of the 1920x1080 `kanshi.config` pins, and every frame would fail while the app looks healthy.
- **One line in the journal** names the cause; Cage's own errors stand above it.
- **The app runs unchanged** on the virtual display, outputs included. It has a window and a HUD rate there, so `output_resolution` and the latency run ask the fallback whether anybody can see it (`KioskFallback.screen`).

`kiosk_display.current()` reads the variable once. Surfaces: a box on every page (`partials/kiosk_warning.tpl`, red without a screen, orange with software rendering, `?` opens the `kiosk-display` help), the This Station box and its announcer from `system.kiosk_display` in `/api/stats` (`null` on a normal display), a corner row on the Operator Screen, section E11, and one warning in the log. Developer mode does not hide it. The Ansible, self-installed and development launchers have no fallback.

## Platform support (`platform_support.py`)

OpenFollow is developed for one platform, and a station on any other warns loudly on every surface. `detect` decides once per process (`current()` caches it): hardware and OS never change while the app runs.

- **Supported:** a Raspberry Pi of generation 5 or later (Pi 5, CM5, Pi 500, by the number in `/proc/device-tree/model`; the keyboard models carry it in the hundreds), or, on hardware that is not a Pi, `/etc/os-release` naming `ID=debian` with `VERSION_ID` 13 or later (none: testing or unstable) or `debian` in `ID_LIKE` (any version of a derivative). Either needs a 64-bit OS (the running Python's pointer size: a 32-bit OS on a Pi 5 boots a 64-bit kernel, so `uname` cannot tell) and no desktop: a desktop is the link every display manager is enabled through (`/etc/systemd/system/display-manager.service`, not masked to `/dev/null`) on a station that boots to `graphical.target` (through any alias, `runlevel5.target`), which is what starts it. A dangling link, or a display manager unit masked on its own, is none: systemd would not start it, and the package's install says nothing either. Neither tells alone, since a station is often `graphical.target` too and `set-default multi-user.target` leaves the link. An older Pi is unsupported whatever OS it runs.
- **Unsupported:** an older Pi or a Zero, macOS, Windows, any other OS, a Linux that is neither, or one with no readable `os-release`; supported hardware with a 32-bit OS or a desktop. The name the warning shows is the model without its revision, `macOS`, `Windows`, or the OS's `PRETTY_NAME`, followed by `with a 32-bit OS` or `with a desktop` where that is the reason.
- **One wording:** `PlatformSupport.title` ("Unsupported platform: Windows") and `PlatformSupport.step`, which is `STEP` except for a desktop; the Operator Screen's corner row, two lines high, carries `SHORT_STEP` instead.
- **A desktop names its display manager:** `display_manager` is read from the link's target (`gdm3.service` is GDM, `lightdm.service` LightDM, `sddm.service` SDDM, any other unit its own name, `""` when the target can't be read), and the step says it starts a desktop at boot and to boot to the console over SSH, the `set-default multi-user.target` the package's install prints too. That works for every display manager, `disable` does not (GDM's unit has no `[Install]` section), and a display manager's package upgrade, which recreates the link, leaves it in force. The Operator Screen keeps `STEP` and `SHORT_STEP`: wherever it draws, it already has a display.
- **Developer mode hides it:** `warning_shown(config)` is false while `ui.developer_mode` is on, read per frame and per request, so it applies without a restart. The bundle still says it.

Surfaces, all from `warning_shown`:

- **Web UI:** an error box (`partials/platform_warning.tpl`) on every page between its navigation and its panels: under the tab bar on the main page and About, under the step bar in the Setup Wizard, under the header on pages without navigation (`base.tpl`; a page that places it itself rebases with `platform_warning_inline=True`). For a desktop it carries a `?` that opens the `desktop` help: the SSH command.
- **Operator Screen:** a top-right error row (`platform`), appended after the live faults so a video, network or controller fault ranks above it, and an ERROR box in the Settings menu under the live fault's (`settings_platform_warning`). It never turns the bottom-left panel red: a condition that never clears would mask a live fault there.
- **Status & Diagnostics:** an error box first in the This Station box, from `system.platform` in `/api/stats` (`supported`, `name`, `step`, `warning`), spoken by the announcer.
- **Bundle:** a `support:` line in the header after `platform:`, with ` (warning hidden: developer mode)` when the stats say so.
- **Log:** one warning at startup.

## System permissions (`privilege/readiness.py`)

Every system action (updates, USB export, network and clock changes, the Pi camera setup) runs through `sudo` with the rules the `.deb` ships in `/etc/sudoers.d/openfollow-privileged`. `current(broker)` names the one thing that stops them, or `None`:

- **`NO_SUDO`:** no `sudo` binary on `PATH`, on any install. Read on every call, never cached, so the box goes once sudo is installed.
- **`RULES_MISSING`:** on the `.deb` only (`sys.prefix` is `/opt/openfollow/venv`), the self-update rule is not passwordless. A source checkout or the macOS bundle asks for the device password instead, so it never warns about rules.

Each carries its next step (`INSTALL_SUDO_REMEDY` / `REINSTALL_REMEDY` in `privilege/broker.py`), the same sentence the updater and the USB write give when they are refused. The web UI shows it as an error box (`partials/privilege_warning.tpl`) beside the unsupported-platform box on every page, with a `?` that opens the `system-permissions` help: the SSH steps for both cases. Tests never read the host's sudo (`_sudo_installed` in `tests/conftest.py`).

## Power supply and throttling (`power_health.py`)

A Raspberry Pi on a weak supply freezes and drops USB devices; one that runs hot slows its CPU. Both are read by `PowerMonitor`, owned by the `SystemStatsCollector` and read with the other system stats once a second:

- **Live under voltage:** the `in0_lcrit_alarm` of the hwmon whose `name` is `rpi_volt` (1 = under voltage now), a sysfs read in the collector's update on the frame loop. The hwmon is looked up on the first read.
- **Throttling and the since-boot flags:** `vcgencmd get_throttled` only; a Pi 5 has no sysfs file for them. `ThrottlePoller` runs it every 5 s with a 2 s timeout on its own daemon thread, started on the first read and only where `vcgencmd` is on the path, so no subprocess runs on the GTK thread. `AppRuntimeServices.shutdown` stops it through `SystemStatsCollector.stop`; a stopped poller never runs `vcgencmd` again. Bits 1 to 3 (frequency capped, throttled, soft temperature limit) all count as throttled; bits 16 to 19 are the same since boot. A failed or malformed reading is unknown, not zero. A since-boot flag, once read or once its live state was seen, stays set through every later reading, unknown ones too: only a reboot clears it. `parse_throttled` and `THROTTLE_BIT_LABELS` are also what the bundle's throttling row decodes.
- **Not available is never healthy:** a flag this host cannot read is `None`. macOS and other boards report every flag `None`; a Pi whose service user cannot run `vcgencmd` still reports the live under voltage, and a dip it has seen as since boot.
- **Logs:** one warning when under voltage or throttling starts, one info line when it ends, `WARNING_HOLD_S` after the last active reading as on the Operator Screen, so a burst of dips is one pair; never per poll, and an unknown reading neither starts nor ends one.

`/api/stats` publishes the reading as `system.power` (a wire interface): `available` (any flag readable), `under_voltage` and `throttled` (now), `under_voltage_since_boot` and `throttled_since_boot` (the firmware's latched flags, cleared only by a reboot), each `true`, `false` or `null` for not available.

Two surfaces show it, and neither shows anything without a reading:

- **Status & Diagnostics** (`web/live_alerts.py`): in the This Station box, an error box while under voltage or throttled now, a caution box once only the since-boot flag is left. While under voltage, throttling is not named: an under voltage caps the CPU too.
- **Operator Screen:** live only, a top-right error row (`_status_flags["power"]`), "Power supply under voltage" or "CPU throttled (too hot)", held `WARNING_HOLD_S` (10 s) after the last active reading by `PowerWarningHold`, on the collector's injectable clock.
