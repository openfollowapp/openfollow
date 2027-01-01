# Marker Control & Visibility

Defines which markers exist in the show and what this station does with each. The catalog is shared by every OpenFollow station on the LAN; the **This Station** column is local to this station.

## Shared catalog

Synced to all stations within a few seconds of saving.

- **ID** – the number receivers see on PSN, OSC, OTP and RTTrPM. Match your console's numbering.
- **Name** – up to 64 characters. The label in the interface and the tracker name receivers see on PSN, OTP and RTTrPM; a saved rename reaches them within seconds.
- **Color** – the marker's swatch on the Operator Screen and web UI.
- **Controlled by** – which stations currently claim control. A red row with a **Conflict** chip means more than one station controls the marker: each sends it on every output, so receivers see it jump. The Operator Screen shows a red **Control conflict** status row and turns the marker's card red. **Not controlled** means no station has it.
- **This Station** – what this station does with the marker. A click saves it.
  - **View & Control** – inputs routed to this station drive the marker, it is in this station's PSN broadcast, and its card shows on the Operator Screen. It starts where it was last sent.
  - **View** – the card shows on the Operator Screen and the marker counts in the trigger zones, whichever station controls it.
    The card is dimmed. With exactly one other station controlling the marker, heard within 15 seconds, it shows that station's move speed, profile (none for Off) and speed bar; otherwise the PSN speed, no bar.
  - **Hide** – neither drives nor shows the marker.
  - **P** (park) – only on a View & Control row. A parked marker stays on every output at its position and keeps counting in the trigger zones, but keyboard, gamepads and 3D mice skip it. The 2D mouse, OSC and the touch remote still move it; person detection leaves it where it is. Its card carries a blue **P**. Setting the row to View or Hide unparks it. It stays parked after a restart.
- **Prediction** – the marker's prediction profile: **Off**, **Slow**, **Medium** or **Fast**. Shown while **Output prediction** is on under Features. Only on a View & Control row; a change saves at once. See *Output prediction* below.
- **Save** / **Delete** – commit a row's name and colour, or remove the marker from all stations after a confirmation. A changed name or colour is outlined in blue, with an **Unsaved** chip, until Save; synced values never replace it.

Add a marker in the bottom row (**ID**, **Name**, **Color**, **This Station**, **Add**). The ID, 1 to 65535, pre-fills with the next free one; This Station starts at Hide.

Controllers follow the order markers were set to View & Control: **C1** drives the first, **C2** the second. A newly controlled marker takes the next slot; setting one back to View or Hide moves the ones after it up a slot.

> Deleting a marker another station has selected removes it from that station on the next sync. Coordinate first during a show.

### Joining stations

What a new station may change.

A station that joins with a catalog of its own never renames, recolours or deletes a marker that a running station controls. It takes over that station's entry. The running station is the one that has been on for longer, by at least 30 seconds.

A marker no station controls gets the entry that was edited more often, whichever station it comes from.

### Output prediction

How the prediction moves what every output sends.

Each controlled marker can be sent ahead of where it is, so a moving light with slow pan / tilt or a long fade lands on the performer instead of behind them. The profile picks how far ahead, how it comes back and how much it is smoothed; the values are set under Marker Movement. As a start: Slow for a performer who walks slowly or stands a lot, Medium for normal walking, Fast for running. A prediction at or above the time the lights need to catch up overshoots every stop.

- The chosen profile is this station's setting, like its marker selection: it travels with export and import, not with a push to other stations, and a marker that leaves View & Control goes back to Off. The Operator Screen card names it. OSC, keys and gamepad buttons choose it too.
- Only X and Y are predicted; Z is sent as it is.
- Every output carries the predicted position: PSN, OTP, RTTrPM and OSC. Other OpenFollow stations that receive this station's PSN see it too. The PSN speed field stays the real speed, unless the profile smooths it.
- On this station the Operator Screen, zones, paths and person detection keep working on the real position. **Sent position** under Marker Visuals draws where it is sent. Another OpenFollow station only has the predicted position it receives, so its Operator Screen and its zones use that.
- The prediction builds up and turns over about half a second, so a short nudge or a turn barely moves the sent point. With a gamepad, a 3D Mouse or the touch remote it takes about 0.2 s. When the marker stops or clearly slows down it comes back over the profile's **Return** time.
- Below 0.2 m/s there is no prediction; it fades in up to full at 0.5 m/s, so a marker standing still is sent where it is. With a gamepad, a 3D Mouse or the touch remote it fades in from 0.05 to 0.15 m/s.
- When a performer stops abruptly after a steady move, the sent point overshoots by up to speed × prediction, halts there and eases back over the **Return** time. It is not clipped to the grid.
- The speed used is capped at 5 m/s. A jump faster than 15 m/s (reset, OSC snap to a preset) sends no prediction for half a second, so lights go straight to the new position, and a jump after the marker has stood still for a third of a second sends none at all. A shorter snap while the marker moves still throws the point briefly past its target.
- Noisy positions (person detection, an external tracker over OSC) are multiplied by the prediction too: a marker that jitters faster than a slow walk swings its lights at long predictions, and a short one keeps that small.
