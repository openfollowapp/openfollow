# Status & Diagnostics

How this station is doing right now, the information needed for a support report, and restarting or shutting it down. It is the Overview tab's one section: the Station Network list at the top refreshes every 5 seconds, the boxes below it every second, while the section is in view. Each box shows only what applies: Person Detection appears only while its feature is on.

On a wide screen Station Network runs full width, and the boxes below it keep their own height: This Station fills the right column and the others stack beside it. With Person Detection shown, Station network discovery runs full width beneath, its rows in three columns. On a phone they stack in one column.

## Station Network

A live view of every OpenFollow station discovered on your LAN, and whether this station reaches each one's web interface. A row that is not green names what stands between the two stations.

Each row is one station – this one or another discovered by multicast.

- **Status indicator** – a green dot = its discovery beacon is heard; a red ring = its beacon is not heard any more. This station's row is blue.
- **Station name** – the name set under General → Station Settings. This station's row is labelled *(this station)*. A station running another OpenFollow version shows it beside its name (for example *Version 0.5.0*): pushing settings between stations on different versions is not supported.
- **Address** – the IP address and web port the station serves on (e.g. `192.0.2.42:80`). Every other station's row opens its web interface in a new window, one no longer heard at its last known address; the mark after the name says so.
- **Web interface** – when the page loads, then every 5 seconds while the list is in view, this station asks each other station's web interface for one small file, waiting at most 2 seconds, and the right of the row says what came back:
  - *Answers in … ms* (green row) – it answered, in that round-trip time. A station with a web PIN answers too: every station serves that file without a login.
  - *Checking* (green row) – a station just heard, or one whose last answer is older than 15 seconds; its answer is on its way.
  - *Web UI not answering* (orange row) – its beacon is heard, but its web interface did not answer, followed by what this station saw: *Connection refused*, *No answer in 2 s*, an HTTP error, or the network's own reason.
  - *Not checked* (orange row) – the station advertises a public address, or a web port other than this station's or a usual one (80, 8080, 2010). Settings broadcast refuses such a station too, so it is never asked.
  - *Not heard* (red row) – its beacon stopped, followed by how long ago. The row stays for 30 minutes, then goes; a station heard again, at the same or a new address, takes its row back.

  The checks stay on the show LAN: no proxy, no redirect followed, and only the addresses and ports a settings broadcast accepts.

Settings broadcast and the station links both need the web interface to answer.

> If no other stations appear, check that the other OpenFollow instances are running and on the same network segment. Multicast discovery does not cross router hops or VLAN boundaries.

The list refreshes on its own every 5 seconds, so a station brought online appears within a few seconds.

## Video

State of the active camera source.

When the source fails, a red box at the top of the box gives two lines: what the station saw, then the one thing to try. Passwords are stripped from both. The pipeline's own wording (`Could not open resource for reading and writing.`) is not shown - it names the same fault in terms nothing can be done with. It is in the diagnostics bundle, which is what to attach to a report.

The first line is the station's reading of how far the connection got before it stopped, which is what separates faults that look identical from here:

- **Unreachable** – nothing answered. The address, the route or the cabling.
- **Refused** – something answered and said no. The host is there; the port is not open.
- **Login rejected** – the source answered and refused the credentials.
- **Not found** – nothing was there under that path, name or device.
- **No video** – it answered, and no video reached this station. Typically a blocked media path, or a format nothing here can decode.
- **Unsupported** / **Decode error** – video is arriving; this station cannot turn it into pictures.
- **Stalled** – video was arriving and stopped.
- **Device busy** – a local capture device another program is holding.
- **Unsupported mode** – the source could not deliver the format, size or frame rate asked of it, so no video started.
- **Not configured** – no source has been set.
- **Failed** – the pipeline reported something this station has no reading for. Here, and only here, its own wording is shown instead, because it is the whole story. **Signal** reads `Disconnected` for this case rather than inventing a label.

- **Source** – the configured source name or type (for example the RTSP URL label or NDI source name). Confirms which input the pipeline is reading from.
- **Signal** – `Connected` with a live feed. Otherwise it carries the reading above rather than a bare `Disconnected`, so the state names which piece of equipment is involved; an unrecognised failure stays `Disconnected`. The box's header chip mirrors this.
- **Input resolution** – pixel dimensions (width × height) of the frames arriving from the source. `N/A` until one actually connects; the *No Signal* picture is generated here and reports no geometry of its own.
- **Frame Rate (source)** – frame rate the source advertises. `N/A` while nothing is connected, for the same reason.
- **Pipeline** – the connection attempt in more detail: `Connecting`, `Reconnecting`, `Connected`, or `Disconnected` once the retries have run out. It is where retry state lives: the banner deliberately carries no attempt counter, because a figure that changes every few seconds moves the box without telling you anything.

A red box also appears while the video arriving is more than the station is sized for: over Full HD (the longer side over 1920 or the shorter over 1080 pixels) or over 30 fps. It names what arrives beside the limit, then the one thing to change. The video keeps playing; the box says why the picture or the markers may lag. Its frame rate is counted from the frames that arrive, so it can differ from **Frame Rate (source)**, which is what the source advertises. **Video Source** explains the limits.

## This Station

The station hardware and the OpenFollow process running on it.

A red box above the list means the Raspberry Pi is short of power or slowed down right now: **under voltage** when the power supply cannot hold 5 V, which leads to freezes and USB devices dropping out, or **CPU throttled** when the Pi has slowed its processor because it is too hot. An under voltage slows the processor too, so while one lasts only the power supply is named. The second line is the usual fix.

Once it passes, an orange box says it was reported since the station last started. It stays until the Pi restarts, because that is how long the Pi itself keeps the record, so an intermittent fault is still visible after the moment has gone. The Operator Screen shows the live state only, as a red row in the top right that stays 10 s after the state passes, so a run of short dips reads as one warning.

A station that is not a Raspberry Pi, or cannot read these, shows neither box; `/api/stats` reports them as not available.

A red box also names each output that is not reaching the network, the same rows the Operator Screen shows in its top-right corner, with the next step under it: a function whose interface has no address or whose adapter is unplugged (see Network Interface Assignment), or a sender whose sends keep failing while its interface is up. Each OSC destination an enabled transmitter or trigger zone sends to has a row of its own, named after the destination, so one that cannot be reached shows while the others keep going. A send failure is shown once it repeats a second or more after the first, and it clears only after sends have kept going out for a second; one send that goes through is not enough. An OSC destination is the exception, because it may send only when a zone or a hotkey fires: it clears a second after one send goes through, unless another fails within that second. Every send PSN, OTP or RTTrPM has to skip because its socket is not open counts as a failure too, and so does every peer-discovery beacon and marker sync message that cannot go out for that reason. Within a failure a send error began, the row keeps naming that send error; otherwise it names what keeps the socket from opening. An output whose socket will not open therefore shows about a second after it starts sending markers (OTP with no marker: ten seconds, at its next announcement), while the station keeps trying: PSN and OTP try again after two seconds, then wait twice as long after each failure, up to a minute, until the socket opens. PSN and OTP also wait two seconds before reopening a socket a send error closed, so a failure that makes them reopen shows for a moment even when it does not repeat. PSN and RTTrPM show no row while they have no marker to send.

On macOS, when OpenFollow is not allowed on the local network, the system refuses what it sends, and the box reads **macOS refuses this station's network sends**, with the permission to turn on under it; the Operator Screen, which shows no next step, reads **macOS refuses network sends – check Local Network**. Nothing this station sends reaches the network – PSN, OTP, RTTrPM, OSC, discovery and marker sync – and other stations drop out of its list, because what they send is blocked on the way in too. Turn OpenFollow on under System Settings → Privacy & Security → Local Network. Output resumes by itself within about ten seconds, without a restart. A copy started from Terminal is not subject to the setting, so it never shows this.

- **IP** – the network address this station is reachable on. Useful for pointing another tool or station at it.
- **Web port** – the port this web UI is served on, and the one other stations are told. If the configured port was unavailable, or another program already used it, OpenFollow falls back to a backup port (8080 or 2010): the row shows that port with an orange **Fallback** chip. The configured port is in the configuration, and in the diagnostics bundle.
- **Uptime** – how long the OpenFollow process has been running.
- **Controllers** – gamepads and 3D mice connected, and how many are missing. A red warning above the list names each missing controller, the marker its slot drives and the port it was in; the Controller Slots section on the Input tab shows the rest.
- **CPU** – processor load as a percentage. Sustained values above roughly 80–90 % can cause frame drops or tracking lag.
- **RAM** – memory usage as a percentage. Approaching 100 % on a Raspberry Pi typically causes slowdowns.
- **Temperature** – processor temperature in degrees Celsius; `N/A` on platforms without a thermal sensor. On a Raspberry Pi, sustained values above 80 °C may trigger thermal throttling, visible as CPU spikes paired with frame-rate drops.
- **Output resolution** – the canvas the overlay is drawn on: the real window or full screen, not the size requested under Display. If its aspect ratio differs from **Input resolution**, the overlay sits off the video – that mismatch is the only on-screen explanation for it. `N/A (no display)` with no screen attached.
- **Overlay redraw rate** – how many Operator Screen pictures this station draws a second. It follows the screen, not the feed: at most the display's refresh rate, or a steady half, third and so on of it once pictures take longer than one, two or more refreshes; `0.0 fps` with no screen attached is normal and says nothing about the video. Check **Signal** for that.
- **Frame clock** – the loop that reads your input and updates marker positions. `Running` is normal, and it stays running with no display attached. `Stalled` means the loop has not run for over a second: marker positions, input, and detection are frozen, while PSN, OTP, RTTrPM, and OSC keep transmitting the last known position at full rate.

## Station network discovery

How OpenFollow stations on the local network find each other: each one sends a beacon and listens for the others'. If the sender is unhealthy, other stations won't see this one; if the receiver is unhealthy, this station won't see the others.

The header chip shows the worse of the two:

| Chip colour | Meaning |
|-------------|---------|
| Green – **Running** | Sender and receiver both running, the last beacon sent. |
| Orange – **Send errors** | The sender runs, but its latest beacons could not be sent. |
| Red – **Sender stopped** | Other stations do not see this one. |
| Red – **Receiver stopped** | This station does not see the others. |
| Red – **Stopped** | Neither runs. |

- **Stations seen** – number of other OpenFollow stations currently known on the local network; this station is not counted.
- **Last sent** – age of the most recent outgoing beacon.
- **Last received** – age of the most recent received beacon.
- **Send errors** – failed sends and socket opens since beacons last kept going out. It returns to 0 only once sends have kept succeeding for a second, so a socket that takes one beacon and then fails again does not read as healthy.
- **Beacons sent** – total beacons sent since the process started.
- **Beacons received** – total packets the receiver has consumed since the process started.

## Person Detection

State of the optional AI-based person detection engine. The box is shown only while the Person Detection feature is on (Station Settings › Advanced Settings › Features); with the feature off, its missing-packages alert is not spoken either. The header chip summarises the state at a glance.

| Chip colour | Meaning |
|-------------|---------|
| Green – **Running** | Detection is enabled and the engine is actively processing frames. |
| Blue – **Idle** | Detection is enabled but not yet running (for example, waiting for a video signal). |
| Red – **Unavailable** | Detection is enabled but required packages are missing; a banner lists them. |
| Grey – **Off** | The feature is on, but detection is switched off in its section. |

- **Tracked People** – number of people the engine is currently tracking in the frame.
- **Inference (avg)** – average time in milliseconds for one detection pass. Higher means the engine is under load; if it climbs past the inter-frame interval, the inference rate falls.
- **Inference Rate** – detection passes per second completing. Compare to the video frame rate to see how well the engine keeps up.
- **Detections (last)** – raw count of bounding boxes from the last inference pass, before tracking or smoothing.

## Bundle & tools

Two actions sit under Bundle & tools.

- **Download diagnostics bundle** – produces one ZIP file and saves it in your browser, named `ofdiag-<station>-<UTC date and time>.zip` (for example `ofdiag-Stage_Left-20260928T101500Z.zip`). The text file at its top captures what the station is doing: the video signal and its last error, the frame clock, person detection and connected controllers; network interfaces and routes, where each interface's address came from, and which interface each network function is set to use beside the one it is using now; whether the station has internet, and when that was last checked; the configuration, with any values changed from the defaults listed separately; recent errors and a log tail, in the station's local time (the file's first lines name its zone), with repeated blocks folded to one copy and a count; which video inputs this station can offer and why any are missing; the detection models present on disk; the installed package version against the running one; and OS, hardware and dependency versions, including any power or USB faults the kernel has recorded. It also reports whether the camera's address is one this station can reach, which includes one brief connection attempt to it; no stream data is sent. Credentials are always redacted: the web PIN, camera login and SRT passphrase become `***` (or `(empty)` where none is set), and any login inside a stream URL is stripped from the config and every log line.

  Beside the text file, the ZIP holds what the station kept from before, so a problem can be looked into days after the show:

  - `bundles` – the same text file, taken by the station itself: after a crash or a power loss, when the video feed drops or gives no signal, when the frame clock stalls, when an output or its network interface fails, on an error in the log, and at every stop, restart and update. The file name and its second line say what for. At most one per cause is taken in ten minutes. Bundles you downloaded or saved before are there too.
  - `settings` – a copy of the settings after every change, with the time in its name.
  - `logs` – the station's log, across restarts.

  `contents.txt` explains the folders. The ZIP takes the newest files first until it reaches 30 MB, and `contents.txt` then says how many older ones were left out. The station keeps up to 200 MB on an NVMe and 50 MB elsewhere, and the oldest go first. Nothing has to be switched on, and none of it is part of a settings export, a settings broadcast or a backup.

- **Save to USB storage device** – opens a dialog that saves the same file to the top level of a USB stick or SD card reader attached to this station. It lists the attached devices, read again about once a second while it is open, so a device plugged in now appears. One that can't be written stays in the list, unavailable, with the reason: a format the station can't write (APFS or HFS+ on a Raspberry Pi), a device mounted read-only, `missing a system permission` where the station lacks the permission to mount it (reinstall the OpenFollow package as root), or `sudo is not installed` on a host with no sudo (install it as root with `apt install sudo`). A file already on the device is never overwritten: a name that is taken gets `-1`, `-2`. A device the station mounted itself is unmounted again before the save reports success, so it can be pulled straight away; one that something else mounted stays mounted. After **Save** the dialog shows what the save is doing, then what happened and one next step, as the Operator Screen does; closed while it runs, the save carries on, and the button shows it again. Only one save runs at a time, from here or from **Export Diagnostics File for Support** in the Operator Screen's Settings menu.

## Restart and shut down

**Restart OpenFollow** restarts the OpenFollow application, not the computer.

**Restart Station** restarts the computer and **Shut Down Station** turns it off. Both run `systemctl` through the station's own sudoers grants, so they are listed only where those grants allow them without a password: a Linux station installed from the OpenFollow package (the `.deb` or the Raspberry Pi image). On macOS, and on a station where the grant is missing, they are not shown at all.

On this page each action asks first. Video, tracking and every output stop until the station is back, and a recording in progress is ended and kept: its list shows **Station restarted** or **Station shut down**. After **Restart OpenFollow** or **Restart Station**, the page reloads once the station answers again; a station restart allows three minutes for the computer to boot before saying the station has not come back. After **Shut Down Station**, the dialog waits until the station has missed three answers in a row, so one slow answer does not count, waits ten seconds more for the computer to finish, and then says it is safe to remove power. A station that is still answering after three minutes is reported as still on. On a Raspberry Pi, wait until the green light is off.

None of the three runs while a software update is queued or running, and once a station action has started, no update and no second station action can start. If the system refuses the command after the recording was ended, the recording stays ended and is listed with the action's reason.

On the Operator Screen they are under **Restart / Shut Down** in the Settings menu. It lists the same actions this station can take, plus Cancel, and opens with Cancel highlighted; an action chosen there starts at once, with no second question.
