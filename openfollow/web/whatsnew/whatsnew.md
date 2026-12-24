v0.6.0
## Highlights

**Smooth, timely output for every receiver.** For consoles, media servers and fixtures that use positions as they arrive, each marker runs a prediction profile: **Slow**, **Medium** or **Fast** sends its position ahead and smooths it, so lights with slow pan and tilt keep up. Choose it per marker in **Markers & Zones**. Every marker starts on **Off**, which sends the real position.

**Axis settings per output.** PSN, OTP and RTTrPM can send Y up, or swap and flip axes, for a receiver that expects another coordinate frame. They are under **Advanced** in each output's section on the **Output** tab.

**Last picture held when live video is lost.** The Operator Screen keeps the last received picture, and the controllers keep driving their markers, while the camera is fixed.

**Surface lock.** Lock a station from the Operator Screen's Settings menu or the web UI, so nobody passing by moves a marker by accident.

**Diagnostics that remember.** The station keeps its logs, its settings history and a bundle from every fault and stop. **Download diagnostics bundle** hands them over as one ZIP, so a problem can be looked into days after the show.

**And more:** station clocks that keep in step on a LAN with no internet, **Picture orientation** under **Video Source** for a camera hung upside down or a mirrored webcam, an **OTP output** switch in the Features table, and a faster start.

## Before the next show

- A zone's **Use this zone** switch is now **Send OSC**. A zone that was off sends no OSC and adds no Z offset, so check your zones.
- A station whose name has a letter such as **ä**, **ß** or **é** gets a new host name, so its **.local** address changes once: **Bühne Links** is now reached at **buhne-links.local**.
- Stopping or restarting OpenFollow can take a few seconds longer, while the station saves a diagnostics bundle. Wait for it to finish before you remove power.
