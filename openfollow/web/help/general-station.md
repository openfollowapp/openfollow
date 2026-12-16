# Station Settings

This station's name, web access and display units, plus the settings you set once and leave alone.

**Station name displayed on the network** – up to 64 characters, shown in the web UI header and the Station Network list, and sent as the PSN system name. A cleared field reverts to `OpenFollow`.

**Web access PIN (leave empty to disable)** – a numeric PIN (1–32 digits) that protects the web UI. While unset, anyone on the network can open it. Stations also use it to authenticate configuration exchanges with each other.

**Displayed unit system** – Metric (m, m/s) or Imperial (ft / in, ft/s) in the user interface. Output protocols and stored values always stay metric.

**Surface Lock** – locks this station's own input devices. Applies at once.

**mDNS address** – the station's `.local` name, which computers on the same network open it by. Read only. On a Raspberry Pi it follows the station name.

**Custom domain name (FQDN)** – this station's name on a venue network with its own DNS, such as `of-1.stage.example.com`. It has to resolve to this station in the venue's DNS. The Operator Screen then shows it in place of the `.local` name, which keeps working. On Linux, **saving a changed name reconnects every network interface** (each link drops for a few seconds), and **Remove FQDN** on the Operator Screen's Network screen clears it. On a Mac it is read only.

**Autostart** – whether OpenFollow starts when the station powers on. Switching it off leaves the running station untouched, but this web UI is gone after the next reboot, and switching it back on takes SSH or a keyboard on the station. Absent on macOS.

**Save** – saves the station name, PIN, custom domain name and features. No restart is needed.

### On a Mac

What comes from macOS.

The mDNS address is the Local hostname set under System Settings → General → Sharing.

The custom domain name is the Mac's own name: the one set in Terminal with `sudo scutil --set HostName of-1.stage.example.com`, else the one the network gives the Mac, which changes with the network. It shows only when that is a full name outside `.local`. A Mac does not send it by DHCP, so it has to be in the venue's DNS.

### Surface Lock

What it locks, what keeps working, and every way in and out.

Locked: the keyboard, the mouse, gamepads, 3D Mice and MIDI devices plugged into this station, and OSC Output rows a key, a button or a MIDI event triggers. A marker held with the mouse is let go, and the Operator Screen's menus close.

Still working: OSC input, the Touch Remote, person detection, every output and this web UI.

It locks from **Locked** here, from **Lock Surface** at the top of the Operator Screen's Settings menu, from OSC `/surface/lock`, and from `POST /api/surface-lock` with `{"locked": true}`. It unlocks from **Unlocked** here, **Unlock** on the banner, OSC `/surface/unlock`, `{"locked": false}`, or at the station:

- a gamepad: A and B together
- the keyboard: A and B together
- the mouse: both buttons held for 3 seconds
- a 3D Mouse: both buttons held for 3 seconds

A device switched off in its own section cannot unlock. The presses that unlock do nothing else.

The lock belongs to this station: it stays on through a restart, is left out of exported and pushed settings, is kept by an import and cleared by Restore defaults.

## Features

The table at the end of **Advanced Settings** has one row per feature. A change applies on **Save**. A Save that switches a feature off first lists what stops: **Turn off** saves, **Cancel** saves nothing. A feature that is off is hidden in the web UI and does not run, but its settings are kept. *Experimental* features are off on a new station.

- **Trigger zones** – the Trigger Zones and Zone Editor sections and the Toggle Zones bindings. Off, zones neither fire nor show.
- **MIDI** – the MIDI patches and each virtual fader's MIDI source. Off, no MIDI device is opened.
- **PSN input** – receiving other stations' markers. Off, they are neither shown nor counted by zones.
- **OTP output** – the OTP Output section. Off, nothing is sent.
- **Lens line suggestions** – the suggested lines in the Setup Wizard's Lens step. Off, lines are drawn by hand.
- **Person detection** – the Person Detection tab. Off, detection does not run.
- **RTTrPM output** – the RTTrPM Output section. Off, nothing is sent.
- **Touch remote** – the Touch Remote section. Off, every remote lets go of its marker.
- **Zone heights** – the height fields of each zone in the Zone Editor. Off, zones are drawn on the stage floor and markers keep their own height.
- **Output prediction** – the Prediction fields. Off, outputs send the real position.
