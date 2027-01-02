# Status & Diagnostics

How this station is doing right now, the file for a support report, and restarting or shutting it down. The boxes refresh every second while in view, the station list every 5 seconds, Storage every 10 seconds. Person Detection shows only while its feature is on.

### Station Network

Every OpenFollow station discovered on your LAN, this one and the others, and whether this station reaches each one's web UI.

- **Status indicator** – a green dot: its discovery beacon is heard; a red ring: it is not heard any more. This station's row is blue and labelled *(this station)*.
- **Station name** – the name set under General → Station Settings. A station on another version shows it beside the name: settings pushed between versions are not supported.
- **Address** – the IP address and web port. Other stations' rows open their web interface in a new window; one no longer heard opens at its last known address.
- **Web UI** – asked when the page loads, then every 5 seconds while the list is in view:
  - *Answers in … ms* – it answered, in that time.
  - *Checking* – a station just heard, or one whose last answer is older than 15 seconds.
  - *Web UI not answering* (orange) – its beacon is heard, its web UI did not answer; what this station saw follows.
  - *Not checked* (orange) – a public address, or a web port other than this station's or a usual one (80, 8080, 2010).
  - *Not heard* (red) – its beacon stopped that long ago. The row goes after 30 minutes.

Settings broadcast and the station links need the web UI to answer. Discovery does not cross router hops or VLAN boundaries.

### Video

The active source. When it fails, a red box says what the station saw and what to try.

- **Source** – the configured source.
- **Signal** – `Connected` with a live feed, otherwise the failure the box names.
- **Input resolution** / **Frame Rate (source)** – what the source delivers or advertises. `N/A` until it connects.
- **Pipeline** – `Connecting`, `Reconnecting`, `Connected`, or `Disconnected` once retries have run out.

A red box also appears when arriving video is over Full HD or 30 fps. It keeps playing, but the picture or markers may lag.

### This Station

The station and the OpenFollow process on it.

::: linux
On a Raspberry Pi, a red box means the Pi is short of power or slowed down now: **under voltage** (freezes, USB dropouts) or **CPU throttled** (too hot). An orange box means it happened since the last start and stays until restart.
:::

A red **Unsupported platform** box means OpenFollow is not developed for this hardware or operating system. Supported are a Raspberry Pi 5, CM5 or Pi 500, and on other hardware Debian 13 or a Debian derivative, each with a 64-bit OS and no desktop. Errors are expected anywhere else and no support is provided. The same warning shows on every page and on the Operator Screen.

A red box names each output that is not reaching the network, the same rows the Operator Screen shows top right: a function whose interface has no address or is unplugged, or a sender whose sends keep failing while its interface is up. Each OSC destination in use has a row of its own.

- **IP** – the address this station is reachable on.
- **Web port** – the port this web UI is served on, and the one other stations are told. **Fallback** means the configured port was taken and a backup port (8080 or 2010) is used.
- **Uptime** – how long the OpenFollow process has been running.
- **Controllers** – gamepads and 3D Mice connected, and how many are missing; a red box names each one.
- **CPU** / **RAM** – load in percent. CPU above roughly 80–90 % can cause frame drops or tracking lag.
::: linux
- **Temperature** – in °C. Above 80 °C may throttle a Raspberry Pi.
:::
::: macos
- **Temperature** – `N/A`: macOS gives no reading.
:::
- **Output resolution** – the canvas the overlay is drawn on. With another aspect ratio than **Input resolution** the video has black bars, and grid, zones and markers stay on the picture.
- **Overlay redraw rate** – Operator Screen pictures per second. `0.0 fps` with no screen is normal.
- **Clock** – where this station's time comes from: **NTP** (an internet time server), **Browser** (the computer a page of this web interface was opened on) or the name of the station it follows. Offline, opening the web interface of one station sets every station on the network. **Not synced** (grey) – no source yet; a browser on a station itself does not count.
::: linux
  Orange means the clock is more than 0.12 seconds off and could not be set, with the reason.
:::
::: macos
  A Mac never changes its clock. It counts as NTP and gives its time to the other stations, so keep *Set time and date automatically* on. Orange means its clock is more than 2 seconds off the station it follows.
:::
- **Frame clock** – `Running` is normal. `Stalled` (no run for over a second) freezes marker positions, input and detection; PSN, OTP, RTTrPM and OSC keep sending the last known position.

### Station network discovery

How OpenFollow stations on the network find each other: each one sends a beacon and listens for the others'.

The chip shows the worse of the two: **Running**; orange **Send errors**; red **Sender stopped** (other stations do not see this one), **Receiver stopped** (this station does not see the others) or **Stopped** (both).

- **Stations seen** – the other OpenFollow stations currently known on the local network.
- **Last sent** / **Last received** – the most recent beacon out and in.
- **Send errors** – failed sends and socket opens since beacons last kept going out; back to 0 once they have kept going out for a second.
- **Beacons sent** / **Beacons received** – since the process started.

### Person Detection

The chip: green **Running** (processing frames), blue **Idle** (enabled, waiting, e.g. for video), red **Unavailable** (packages missing, named in a red box), grey **Off** (switched off in its section).

- **Tracked People** – people currently tracked.
- **Inference (avg)** – milliseconds per detection pass. Higher means more load.
- **Inference Rate** – detection passes per second.
- **Detections (last)** – boxes from the last pass, before tracking or smoothing.

### Storage

Every storage device the station can use.
::: linux
These are the system disk (SD card, eMMC or NVMe), an NVMe, and each USB storage device.
:::
::: macos
These are the system disk and each USB storage device.
:::
A row shows free space, total size and the share free. A USB storage device that is not mounted shows its size only.

- **Stores** – what OpenFollow keeps on that device: recordings, the Media Gallery and the detection models.
- **Low space** (orange) – under 10 % free. **Almost full** (red, with a red box) – under 2 GB free. Only the system disk and a device OpenFollow stores on carry them.

### Bundle & tools

The file for a support report.

::: linux
- **Download diagnostics bundle** – one ZIP file, named `ofdiag-<station>-<UTC date and time>.zip`. At its top is a text file on the station right now: whether the platform is supported, the video signal, network, configuration, recent errors and a log tail, versions and power or USB faults. Beside it is what the station kept from before, up to 30 MB, newest first:
  - `bundles` – taken by the station itself when something went wrong (at most one per cause in ten minutes) and at every stop, restart and update.
  - `settings` – a copy of the settings after every change.
  - `logs` – the log, across restarts.

  Credentials are always removed. The station keeps these itself, up to 200 MB on an NVMe and 50 MB elsewhere; the oldest go first.
:::
::: macos
- **Download diagnostics bundle** – one ZIP file, named `ofdiag-<station>-<UTC date and time>.zip`. At its top is a text file on the station right now: whether the platform is supported, the video signal, network, configuration, recent errors and a log tail, versions and USB faults. Beside it is what the station kept from before, up to 30 MB, newest first:
  - `bundles` – taken by the station itself when something went wrong (at most one per cause in ten minutes) and at every stop, restart and update.
  - `settings` – a copy of the settings after every change.
  - `logs` – the log, across restarts.

  Credentials are always removed. The station keeps these itself, up to 200 MB on an NVMe and 50 MB elsewhere; the oldest go first.
:::
- **Save to USB storage device** – the same file, to the top level of a USB stick or SD card reader on this station. A device that can't be written stays in the list, unavailable, with the reason. A file already on the device is never overwritten. A device the station mounted itself is unmounted again before the save reports success. One save runs at a time.

### Restart and shut down

What each one does.

**Restart OpenFollow** restarts the application, not the computer. **Restart Station** restarts the computer and **Shut Down Station** turns it off. The two station actions are listed only where this station may take them without a password, which is a Linux station installed from the OpenFollow package.

On this page each asks first. Video, tracking and every output stop, and a recording in progress is ended and kept. After a restart the page reloads once the station is back. After a shutdown it waits until the station has stopped answering, then says when it is safe to remove power. None of them runs while a software update is running.

On the Operator Screen they are under **Restart / Shut Down** in the Settings menu. That screen opens on Cancel, and an action chosen there starts at once.
