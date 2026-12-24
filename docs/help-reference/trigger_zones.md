# Trigger Zones

Polygon regions on the stage plane that fire OSC messages whenever a marker or detection crosses in or out. Use them to drive cue-style automation the moment a performer enters or leaves an area – without a continuous positional stream.

## Global

These settings govern the zone engine as a whole and apply to every zone.

- **Trigger zones** – master on/off for the entire zone engine. Off by default; turn it on before configuring individual zones in the Zone Editor.
- **Overlay** – draw the zones on the Operator Screen as filled outlines. Has no effect on OSC output.
- **Occupied zones** – on the Operator Screen, a zone is drawn stronger (fill, outline) while a marker or detection is inside it. On by default. Switched off, every zone looks the same whatever is inside, which keeps the picture calm where performers stand in zones all show long. Occupancy is only known while **Trigger zones** is on.
- **Eval Rate (FPS)** – how many times per second the engine checks each marker against every zone. Lower values reduce CPU load; higher values give more responsive detection. Options: 1, 5, 10, 15, 30, 60 FPS. Default `10`.
- **Debounce (ms)** – suppresses rapid in/out flicker at a boundary; after an event, the zone sends its next one no sooner than this. Range 0–60 000 ms; default `200`.
- **Hysteresis** – a buffer band just outside each zone boundary; a marker enters at the edge and leaves only once it is this distance past it, preventing repeated events when a performer stands on a border. Range 0–10 m; default `0.05 m`. Where two zones share an edge, the entry of the next one is sent before the exit of the last. On a station set to imperial units, enter a value in feet and inches – it is stored internally in metres.

> If zones flicker with rapid in/out events, increase **Hysteresis** first; use **Debounce** as the secondary safety net.

Each zone picks where its OSC messages go by selecting an **OSC Destination** in the zone editor – the same shared connections used by OSC Transmitters. Manage them under **OSC Destinations**; editing a destination's IP repoints every referencing zone and transmitter live.

**Save** – write the global settings to disk. The zone engine reloads immediately; no restart is needed.
