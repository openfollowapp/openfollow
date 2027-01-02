# What is tested, and how

OpenFollow is tested on three levels. This page lists for every function which
level covers it, and what is left for a person to check before a release.

| Level | Runs | Proves |
|---|---|---|
| **Gate** | `make ci`: on GitHub for every pull request, on a Raspberry Pi before a release and for changes that behave differently there | The code does what its tests say: every line and branch of `openfollow/` except the lines listed in [`COVERAGE.md`](COVERAGE.md#pragma-audit). Devices, displays and the network are simulated. |
| **Script** | On a station with the release candidate installed, before a release | The installed package works on the real system: systemd, the display session, GStreamer with the station's decoders, real sockets, real files. Nobody has to be at the station. |
| **By hand** | A person at the station, before a release | What needs hands, eyes, or equipment that no script can operate. |

A dash in a table means that the level does not cover the function. The Gate
covers the logic of every function below, so the tables name only what it
cannot reach.

## The gate

`make ci` runs these steps, all without a network connection:

- lint, formatting, type checks and the security scan
- unit and integration tests, with a coverage gate
- the browser code, run in Node (skipped where Node is not installed, which
  includes the testing Pis; GitHub runs it)
- the drawing cost of the Operator Screen (with `make ci-remote` only)
- the end-to-end smoke test: a real GStreamer pipeline, and a PSN packet that
  comes out of the OTP and RTTrPM sockets
- the package build

It cannot see: a real display or GPU, a real input device, a real camera, the
systemd units, an installed `.deb`, an image, or another station.

## Station functions

### Installation and updates

| Function | Script | By hand, and why |
|---|---|---|
| Image boots, grows its file system, starts the Operator Screen | State of the units, the file system and the time of each step after the first boot | Writing the card or eMMC, putting it in, and looking at the first boot: a script cannot change the card, and the setup picture is gone before the station can be reached |
| Package installs and upgrades | `dpkg` state, units, owners and permissions, settings kept | – |
| Update from the web UI, online and from a file | Upload or download, install, restart, new version, settings kept | Update from a USB storage device: plugging it in |
| Restart of OpenFollow and of the station | Both, from the web UI and OSC, and the state after them | – |
| Shut down | The shutdown itself, from the web UI | Switching the station on again: the network cannot do it |
| Power loss | The bundle and the settings after a forced restart | Pulling the plug: a forced restart does not cut the power to the disk |
| Settings backup, restore, export, import, Restore Defaults | All of them, compared field by field | – |
| Slow storage | Saves, locking and parking on a slow USB stick that another program keeps busy, while the frame clock is watched | – |

### Video

| Function | Script | By hand, and why |
|---|---|---|
| RTSP, SRT, RTP | A generated stream: picture, reconnect, return in another size, login, wrong address | A real camera of each make in use: every encoder has its own habits |
| 4:3 video and video with pixels that are not square | The Testbench sends a circle and measures it, the black bars and the markers on HDMI, and the snapshot the Setup Wizard is given | The preview on the Video Source page: its size does not say whether the picture in it has the right shape |
| Media Gallery | Upload, selection, loop, delete | – |
| NDI | The source list and the missing-library message | A real NDI source: there is no NDI sender on a station |
| Pi Camera, USB camera | The setup page and the message without a camera | The camera itself has to be connected |
| Last picture held on a loss, return of the picture | The stream is stopped and started | Pulling the camera's cable once: it fails in another way than a stopped stream |
| Picture orientation | A snapshot before and after, compared pixel by pixel | – |
| Recording | Start, stop, a full disk, a busy disk, the files and the marker track | Playing one recording in the software it is meant for |
| Delay from camera to screen | The station's own share, measured in the pipeline | The whole delay: it takes a camera pointed at the screen |

### Operator Screen

| Function | Script | By hand, and why |
|---|---|---|
| Markers, grid, zones, chips, cards, menus | Screenshots of the composed picture, menus operated with a virtual keyboard | Whether it is readable and looks right on a real monitor |
| Frame rate, CPU, dropped frames | Measured on the station, compared with the last release | Tearing or stutter that the counters do not see |
| Monitor missing at boot, unplugged, replaced, second monitor | The connector is switched off in software, while running and before a start | A real monitor: each one answers differently when it is plugged in |

### Input

| Function | Script | By hand, and why |
|---|---|---|
| Keyboard, mouse | Virtual devices: movement, hotkeys, menus, grabbing a marker | – |
| Gamepads | A virtual pad beside a real one: recognised, a slot of its own, stick, buttons, unlocking the surface lock, unplugged while the stick is held | Rumble, the light, pairing and the layout of each make of pad |
| 3D Mouse | A virtual HID device (`uhid`): recognised, slot, movement along each floor axis, surface lock, unplugged while pushed | Height, turning, the buttons and the light of a real device, and its place on a USB port: a virtual device has none |
| MIDI | A virtual port: messages, faders, loss and return of the port | A real controller, for its own message layout |
| OSC input | Every address, bundles, wrong types, bursts | The show's own console or remote app |
| Touch remote | Open, hold, drive, lost connection, all through its API | Feel and multi-touch on a real phone |
| Surface lock | Locking and unlocking with a virtual keyboard, mouse and gamepad, after a restart | Unlocking with a 3D Mouse |
| Person detection | A looped clip: start, stop, held picture, load | Real people under stage light, haze and costume |

### Markers, zones and calibration

| Function | Script | By hand, and why |
|---|---|---|
| Marker catalog, rename, conflicts, parking, speed | Two stations against each other | – |
| Prediction and smoothing | A marker on a known path, the lead measured on every output | Whether a moving light follows a person better |
| Trigger zones | Entry, exit, hysteresis, Z offset, unreachable destinations | – |
| Setup Wizard | The solver with calculated points and known answers | A calibration on a real stage: only there does the picture have to match the tape measure |
| Lens profiles and line suggestions | Synthetic pictures and stored snapshots | A real lens |

### Outputs and network

| Function | Script | By hand, and why |
|---|---|---|
| PSN, OTP, RTTrPM, OSC | Received and decoded on a second device: position, axes, rate, size of the datagrams, timestamps, names, priority and context, what OTP advertises and what it answers a receiver that asks | A console or media server that follows: each reads the protocols in its own way |
| PSN input | Packets of the PSN reference implementation sent from a second device: position, axes, the picture on HDMI, switched off | A tracking system or console that sends, and several of them at once |
| OSC input | Packets made by `liblo` sent from a second device: position, parking, prediction, wrong and damaged packets, bursts, allowed senders, a multicast group | A console or show control system that sends |
| ETC Eos templates | `eos_console_probe.py` reads the values back from Eos | – |
| Interfaces, VLAN, addresses | Created, assigned and removed on the station, traffic captured per interface | Pulling and replacing a cable or an adapter: a link that is switched off in software is not the same as a missing plug |
| No DHCP, no internet | Routes removed on the station | A start on a network without DHCP |
| Station Network, settings push, clock | Two stations | More than a handful of stations at once |

### Web UI and diagnostics

| Function | Script | By hand, and why |
|---|---|---|
| Every page, help drawer and API route | Loaded on the station: answer, time, leftovers of templates, no address outside the station | – |
| Forms and saving | Values in and back, wrong values, both units | – |
| Pages in a browser | Chromium, desktop and phone width | Safari and Firefox, and a real phone or tablet |
| PIN | Login, logout, change, throttle | – |
| Diagnostics bundle | Contents of the ZIP, no password and no PIN in it, after a stop, a crash and a video loss | Saving to a USB storage device: plugging it in |

## By hand before a release

The short list, in an order that takes one visit to the station:

1. Write the image to a card, start the station from it, look at the first boot.
2. Look at the Operator Screen: picture, markers, texts, one menu.
3. Move a marker with a gamepad and with a 3D Mouse, unlock the surface lock with each.
4. Pull and replace: the gamepad, the camera's network cable, the monitor.
5. Show an NDI source, a USB camera and a Pi Camera.
6. Calibrate one real camera with the Setup Wizard.
7. Follow a marker on a console or a media server.
8. Save a diagnostics bundle to a USB storage device, update from one.
9. Open the web UI in Safari and the touch remote on a phone.
10. Shut the station down from the web UI and switch it on again.

## Scripts

The scripts for the network, the outputs and the Operator Screen are in
[`scripts/hw_validation`](../scripts/hw_validation/README.md). The other script
checks have no script in the repository yet. Runs on Debian
without a Raspberry Pi are described in [`VM_TESTING.md`](VM_TESTING.md).
