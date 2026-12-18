# Station Settings

This station's name, web access and display units, plus the settings you set once and leave alone.

**Station name displayed on the network** – up to 64 characters, shown in the web UI header and the Station Network list, and sent as the PSN system name. A cleared field reverts to `OpenFollow`.

**Web access PIN (leave empty to disable)** – a numeric PIN (1–32 digits) that protects every configuration route in the web UI. While unset, the interface is open to anyone on the network. Once set, browsers must supply the PIN to reach any non-asset page, and peer-to-peer configuration exchanges between OpenFollow stations are authenticated with it (the PIN itself never travels on the wire).

> Set a PIN on any station that is connected to a shared production network. Leaving it unset is acceptable only on isolated bench or point-to-point networks.

**Displayed unit system** – choose **Metric (m, m/s)** or **Imperial (ft / in, ft/s)**. This controls what the web UI and the Operator Screen show and parse across Camera, Grid, Markers, Movement, Trigger Zones, and the Setup Wizard. Stored configuration and every wire protocol – OSC, PSN, RTTrPM, OTP – always stay metric regardless of this setting. The selection takes effect as soon as you change it; no Save is needed. The Setup Wizard's **Switch units** in Camera Calibration changes the same setting.

**Advanced Settings** – opens closed on every page load.

**mDNS address** – the station's `.local` name, which computers on the same network open it by. Read only; it follows the station name.

**Custom domain name (FQDN)** – this station's name on a venue network with its own DNS, such as `of-1.stage.example.com`. The name has to resolve to this station in the venue's DNS. The web UI then accepts changes made through it, and the Operator Screen shows it in place of the `.local` name, which keeps working. On Linux it is also listed in `/etc/hosts`. Where OpenFollow manages the network settings it is sent to the DHCP server too (some register it in DNS, others ignore it), and **saving a changed name reconnects every network interface**: each link drops for a few seconds. A caution under the field lists any interface that does not send the name. **Remove FQDN** on the Operator Screen's Network screen clears it; where saving reconnects, it reads **Remove FQDN (interrupts network traffic)**.

**Autostart** – whether OpenFollow starts when the station powers on. Switching it off leaves the running station untouched.

> Off, this web UI is gone after the next reboot too, and switching it back on takes SSH or a keyboard on the station. Absent on macOS and where OpenFollow is not a system service.

**Save** – saves the station name, PIN, custom domain name and features. No restart is needed.

## Restart and shut down

**Restart OpenFollow** restarts the OpenFollow application, not the computer.

**Restart Station** restarts the computer and **Shut Down Station** turns it off. Both run `systemctl` through the station's own sudoers grants, so they are listed only where those grants allow them without a password: a Linux station installed from the OpenFollow package (the `.deb` or the Raspberry Pi image). On macOS, and on a station where the grant is missing, they are not shown at all.

Each action asks first. Video, tracking and every output stop until the station is back, and a recording in progress is ended and kept: its list shows **Station restarted** or **Station shut down**. After **Restart OpenFollow** or **Restart Station**, the page reloads once the station answers again; a station restart allows three minutes for the computer to boot before saying the station has not come back. After **Shut Down Station**, the dialog waits until the station has missed three answers in a row, so one slow answer does not count, waits ten seconds more for the computer to finish, and then says it is safe to remove power. A station that is still answering after three minutes is reported as still on. On a Raspberry Pi, wait until the green light is off.

None of the three runs while a software update is queued or running, and once a station action has started, no update and no second station action can start. If the system refuses the command after the recording was ended, the recording stays ended and is listed with the action's reason.

The Operator Screen's Settings menu offers the same actions, each with its own confirmation, Cancel highlighted first.

## Features

The table at the end of **Advanced Settings** lists what this station uses: one row per feature, with its title and a short description. A change applies on **Save**, with the station name. A Save that switches a feature off first lists what stops with each one: **Turn off** saves, **Cancel** saves nothing. A feature that is off is hidden in the web UI and does not run, but its settings are kept: ticking it again brings it back as it was. Its own switch (such as **Enabled** under RTTrPM Output) still applies on top. Those marked *Experimental* are off on a new station.

- **Trigger zones** – the Trigger Zones and Zone Editor sections and the Toggle Zones bindings. Off, zones neither fire nor show on the Operator Screen.
- **MIDI** – the MIDI patches and each virtual fader's MIDI source. Off, no MIDI device is opened.
- **PSN input** – receiving other stations' markers. Off, they are neither shown nor counted by zones. Nothing is hidden.
- **Lens line suggestions** – the dashed suggested lines in the Setup Wizard's Lens step. Off, the Lens step suggests no lines, and lines are drawn by hand.
- **Person detection** – the Person Detection tab. Off, detection does not run.
- **OTP output** – the OTP Output section and its Interface Assignment row. Off, nothing is sent. On by default; a station updated from a release without this row keeps sending.
- **RTTrPM output** – the RTTrPM Output section and its Interface Assignment row. Off, nothing is sent.
- **Touch remote** – the Touch Remote section and its launcher. Off, every remote lets go of its marker.
- **Output prediction** – the Prediction (ms) column in Markers & Zones and the Prediction group under Marker Movement. Off, every output sends each marker's real position; the values are kept. On by default on a new station; a station that had it off keeps it off after an update.
