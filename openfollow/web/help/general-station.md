# Station Settings

This station's name, web access and display units, plus the settings you set once and leave alone.

**Station name displayed on the network** – up to 64 characters, shown in the web UI header and the Station Network list, and sent as the PSN system name. A cleared field reverts to `OpenFollow`.

**Web access PIN (leave empty to disable)** – a numeric PIN (1–32 digits) that protects the web UI. While unset, anyone on the network can open it. Stations also use it to authenticate configuration exchanges with each other.

**Displayed unit system** – Metric (m, m/s) or Imperial (ft / in, ft/s) in the user interface. Output protocols and stored values always stay metric.

**Surface Lock** – locks this station's own input devices. Applies at once.

**mDNS address** – the station's `.local` name, which computers on the same network open it by. Read only; it follows the station name.

**Custom domain name (FQDN)** – this station's name on a venue network with its own DNS, such as `of-1.stage.example.com`. It has to resolve to this station in the venue's DNS. The Operator Screen then shows it in place of the `.local` name, which keeps working. **Saving a changed name reconnects every network interface**: each link drops for a few seconds. **Remove FQDN** on the Operator Screen's Network screen clears it.

::: linux
**Autostart** – whether OpenFollow starts when the station powers on. Switching it off leaves the running station untouched, but this web UI is gone after the next reboot, and switching it back on takes SSH or a keyboard on the station.
:::

**Save** – saves the station name, PIN, custom domain name and features. No restart is needed.

### Restart and shut down

What each one does.

**Restart OpenFollow** restarts the application, not the computer. **Restart Station** restarts the computer and **Shut Down Station** turns it off. The two station actions are listed only where this station may take them without a password, which is a Linux station installed from the OpenFollow package.

Each asks first. Video, tracking and every output stop, and a recording in progress is ended and kept. After a restart the page reloads once the station is back. After a shutdown it waits until the station has stopped answering, then says when it is safe to remove power. None of them runs while a software update is running.

The Operator Screen's Settings menu offers the same actions.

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
