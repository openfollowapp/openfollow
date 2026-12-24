# Trigger Zones

Polygon regions on the stage plane that send OSC messages when a marker or detection moves in or out. Draw the zones in the Zone Editor.

## Global

These settings apply to every zone.

- **Trigger zones** – master on/off for every zone's OSC. Off by default. A zone's Z offset is added either way.
- **Overlay** – draw the zones on the Operator Screen as filled outlines. Does not affect OSC output.
- **Occupied zones** – on the Operator Screen, a zone is drawn stronger while a marker or detection is inside it. On by default; off, every zone looks the same whatever is inside. Needs **Trigger zones** on.
- **Eval Rate (FPS)** – how often each marker is checked against every zone: 1, 5, 10, 15, 30 or 60. Default `10`. Lower saves CPU, higher reacts sooner.
- **Debounce (ms)** – after an event, the zone sends its next one no sooner than this. 0–60 000 ms, default `200`.
- **Hysteresis** – a marker inside leaves the zone only once it is this far past the edge. It enters at the edge itself. 0–10 m, default `0.05 m`. Where two zones share an edge, the entry of the next one is sent before the exit of the last.

If zones flicker, raise **Hysteresis** first, then **Debounce**.

Each zone that sends OSC sends to an **OSC Destination** chosen in the zone editor. **Save** applies at once.
