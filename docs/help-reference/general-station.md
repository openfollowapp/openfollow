# Station Settings

This station's name, web access and display units, plus the settings you set once and leave alone.

**Station name displayed on the network** – up to 64 characters, shown in the web UI header and the Station Network list, and sent as the PSN system name. Cleared, the station gets its original name back.

**Web access PIN (leave empty to disable)** – a numeric PIN (1–32 digits) that protects every configuration route in the web UI. While unset, the interface is open to anyone on the network. Once set, browsers must supply the PIN to reach any non-asset page, and peer-to-peer configuration exchanges between OpenFollow stations are authenticated with it (the PIN itself never travels on the wire).

> Set a PIN on any station that is connected to a shared production network. Leaving it unset is acceptable only on isolated bench or point-to-point networks.

**Displayed unit system** – choose **Metric (m, m/s)** or **Imperial (ft / in, ft/s)**. This controls what the web UI and the Operator Screen show and parse across Camera, Grid, Markers, Movement, Trigger Zones, and the Setup Wizard. Stored configuration and every wire protocol – OSC, PSN, RTTrPM, OTP – always stay metric regardless of this setting. **Save** applies it and reloads the page. A page open in another tab keeps working in the units it shows. The Setup Wizard's **Switch units** in Camera Calibration changes the same setting.

**Advanced Settings** – opens closed on every page load.

**mDNS address** – the station's `.local` name, which computers on the same network open it by. Read only; it follows the station name.

**Custom domain name (FQDN)** – this station's name on a venue network with its own DNS, such as `of-1.stage.example.com`. The name has to resolve to this station in the venue's DNS. The web UI then accepts changes made through it, and the Operator Screen shows it in place of the `.local` name, which keeps working. On Linux it is also listed in `/etc/hosts`. Where OpenFollow manages the network settings it is sent to the DHCP server too (some register it in DNS, others ignore it), and **saving a changed name reconnects every network interface**: each link drops for a few seconds. A caution under the field lists any interface that does not send the name. **Remove FQDN** on the Operator Screen's Network screen clears it; where saving reconnects, it reads **Remove FQDN (interrupts network traffic)**.

**Autostart** – whether OpenFollow starts when the station powers on. Switching it off leaves the running station untouched.

> Off, this web UI is gone after the next reboot too, and switching it back on takes SSH or a keyboard on the station. Absent on macOS and where OpenFollow is not a system service.

**Save** – saves the station name, PIN, custom domain name and features. No restart is needed.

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
- **Output prediction** – the Prediction column in Markers & Zones, the prediction profiles under Marker Movement and the Prediction Profile keys and buttons. Off, every marker runs Off and every output sends its real position; the chosen profiles and values are kept. On by default on a new station; a station that had it off keeps it off after an update.
- **Recording** – the Recording section, and starting one over OSC or HTTP. Off, a running recording stops and none can be started; the recordings stay on the station.
