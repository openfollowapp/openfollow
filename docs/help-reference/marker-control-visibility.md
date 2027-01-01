# Marker Control & Visibility

Defines which markers exist in the show and what this station does with each. The **catalog** is shared across every OpenFollow station on the LAN; the **This Station** column is local to this station.

## Shared catalog

A live table of every marker, synced to all stations within a few seconds of saving. Very large catalogs (roughly 55 markers and up) sync in batches, so the last of them can take a few heartbeats longer to appear on every station. Each row:

- **ID** – numeric identifier (1 to 65535) that receivers see on PSN, OSC, OTP, and RTTrPM. Match your console's numbering.
- **Name** – a human-readable label, up to 64 characters; longer names are shortened when saved. It is also the tracker name receivers see on PSN (info packets, once a second), OTP (name advertisement, every 10 seconds) and RTTrPM (every packet); a saved rename, on this station or another, reaches them within those intervals without a restart.
- **Color** – the marker's swatch on the Operator Screen and web UI; click it to open the picker. The add-row suggests the first unused palette colour.
- **Controlled by** – read-only: which stations currently claim control. A red row with a **Conflict** chip flags a control conflict (more than one station controlling the same marker): each of them sends the marker on every output, so receivers see it jump between their positions. A station in the conflict also shows it on its Operator Screen: a red **Control conflict** status row names the marker, or lists the markers when several are in conflict, and each of their cards turns red. A marker drops out of both once only one station still has it on View & Control. A marker no station controls reads **Not controlled**.
- **This Station** – what this station does with the marker. A click saves it: **Saved** appears beside the column header and the row flashes green (red if the save failed).
  - **View & Control** – inputs routed to this station (gamepad, keyboard, mouse, OSC) drive the marker, it's in this station's PSN broadcast, and its card shows on the Operator Screen. A controlled marker is always shown. It starts where it was last sent, by another station or by this one, so taking over a performer does not move the light; a marker nobody sent within the last minute starts at the Default Position.
  - **View** – the marker's card shows on the Operator Screen and it counts in the trigger zones, whichever station controls it.
  - **Hide** – this station neither drives nor shows the marker.
  - **P** (park) – only on a View & Control row. A parked marker stays on every output at its position and keeps counting in the trigger zones, but the keyboard, gamepads and 3D mice skip it: next/previous marker steps over it, and a controller whose slot holds it idles. The 2D mouse, OSC and the touch remote still move a parked marker; the mouse grabs it without changing the selected marker. Parking the selected marker selects the next unparked one; Fully Automatic detection set to follow the selected marker does not follow that move and waits until the operator selects a marker. Person detection leaves a parked marker where it is. On the Operator Screen its card carries a blue **P**. Setting the row to View or Hide unparks it. A parked marker stays parked after a restart, and OSC can park and unpark it too (see the OSC help).
- **Prediction** – the marker's prediction profile: **Off**, **Slow**, **Medium** or **Fast**. Shown while **Output prediction** is on under Features (General tab), and only on a View & Control row. A change saves at once. See *Output prediction* below.
- **Save** / **Delete** (per row) – commit a row's name/colour, or remove the marker from all stations (after a confirmation prompt).

Add a marker via the bottom row (**ID**, **Name**, **Color**, **This Station** → **Add**); the ID pre-fills with the next free integer, and This Station starts at Hide.

Controllers follow the order markers were set to View & Control: **C1** drives the first, **C2** the second. A newly controlled marker takes the next slot, so no controller changes marker; setting one back to View or Hide moves the ones after it up a slot.

> Deleting a marker another station still has selected removes it from that station on the next sync – coordinate before removing catalog entries during a show.

A station that joins a running show with a catalog of its own, such as a rental unit, does not rename, recolour or delete a marker that a running station controls: it takes over that station's entry. The running station is the one that has been on for longer, by at least 30 seconds. Markers no station controls take the entry that was edited more often. So enter names on the running stations, and start a station that joins after them.

## Output prediction

Each controlled marker can be sent ahead of where it is, so a moving light with slow pan / tilt or a long fade lands on the performer instead of behind them. The marker's profile picks how far ahead, how the sent point comes back after a stop or a reversal, and how much it is smoothed; the profiles' values are set under Marker Movement. As a start: **Slow** for a performer who walks slowly or stands a lot, **Medium** for normal walking, **Fast** for running. **Off** sends the real position.

- The chosen profile is this station's setting, like its marker selection: it travels with export and import, not with a push to other stations, and a marker that leaves View & Control goes back to Off. The Operator Screen card names the profile after the speed. OSC (`/marker/{id}/prediction`), the Prediction Profile Up / Down keys and gamepad buttons choose it too.
- Only X and Y are predicted; Z is sent as it is.
- Every output carries the predicted position: PSN, OTP, RTTrPM and OSC. Other OpenFollow stations that receive this station's PSN see it too. The PSN speed field stays the real speed, unless the profile smooths it.
- On this station the Operator Screen, zones, paths and person detection keep working on the real position. **Sent position** under Marker Visuals draws where it is sent. Another OpenFollow station only has the predicted position it receives, so its Operator Screen and its zones use that.
- The prediction builds up and turns over about half a second, so a short nudge or a turn barely moves the sent point. With a gamepad, a 3D Mouse or the touch remote's stick it takes about 0.2 s, so the light follows a start, a turn and a wobbling stick more closely. When the marker stops or clearly slows down it comes back over the profile's **Return time**.
- Below 0.2 m/s there is no prediction; it fades in up to full at 0.5 m/s, so a marker standing still is sent where it is. With a gamepad, a 3D Mouse or the touch remote's stick it fades in from 0.05 to 0.15 m/s.
- When a performer stops abruptly after a steady move, the sent point overshoots by up to speed × prediction, halts there and eases back over the **Return time**, unless the profile jumps at a reversal. It is not clipped to the grid.
- The speed used is capped at 5 m/s. A jump faster than 15 m/s (reset, OSC snap to a preset) sends no prediction for half a second, so lights go straight to the new position, and a jump after the marker has stood still for a third of a second sends none at all. A shorter snap while the marker moves still throws the point briefly past its target.
- Noisy positions (person detection, an external tracker over OSC) are multiplied by the prediction too: a marker that jitters faster than a slow walk swings its lights at long predictions, and a short one keeps that small.
