v0.6.0
## Highlights

**Smooth, timely output for every receiver.** For consoles, media servers and fixtures that use positions as they arrive, **Output smoothing** eases the position every output sends, and **Output prediction** sends it ahead so lights with slow pan and tilt keep up. Both are in **Markers & Zones → Marker Movement**; good values to start with are 200 ms prediction, 150 ms return time and 50 ms smoothing.

**Axis settings per output.** PSN, OTP and RTTrPM can send Y up, or swap and flip axes, for a receiver that expects another coordinate frame. They are under **Advanced** in each output's section on the **Output** tab.

**Last picture held when live video is lost.** The Operator Screen keeps the last received picture, and the controllers keep driving their markers, while the camera is fixed.

**Surface lock.** Lock a station from the Operator Screen's Settings menu or the web UI, so nobody passing by moves a marker by accident.

**And more:** **Picture orientation** under **Video Source** for a camera hung upside down or a mirrored webcam, an **OTP output** switch in the Features table, and a faster start.

## Before the next show

- A zone's **Use this zone** switch is now **Send OSC**. A zone that was off sends no OSC and adds no Z offset, so check your zones.
- A station whose name has a letter such as **ä**, **ß** or **é** gets a new host name, so its **.local** address changes once: **Bühne Links** is now reached at **buhne-links.local**.
