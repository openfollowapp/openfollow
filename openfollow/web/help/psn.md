# PSN Output

Sends live marker positions as a PosiStageNet (PSN) multicast stream to consoles and media servers: data packets at 60 fps and info packets at 1 fps, on UDP port 56565.

## Network Identity

- **PSN System Name** – the name advertised to receivers. Read-only; change it under **General → Station Settings**.
- **PSN Multicast IP** – the group the stream is sent to, and the only one PSN from other stations is received on. Stations that share markers need the same group. Standard is `236.10.10.10`; change it only for a non-standard group.
- **Network Interface** – read-only; shows the interface PSN is bound to. Set it under **General → Network Interface Assignment** (Advanced network mode). PSN follows the *Station default* row. Not shown in Simple mode.

On managed switches, PSN multicast needs IGMP snooping with a querier on the VLAN. If a console cannot see the stream, check that the switch is not dropping the group.

**Save** applies the multicast IP and the axes immediately; no restart needed.

## Viewer Stream

For OpenFollow stations only, each station also sends a second PSN stream to group `239.255.50.51`, port `50507`, named after the station with ` Viewer` appended (`Stage Left Viewer`). Per controlled marker it carries the output position and, as target position, where the operator steers it, in the stage frame. A station that only views the marker draws it at either or both, as its **Remote Markers** settings under Marker Visuals choose. It shows the output position alone when the stream has said nothing for a second, when more than one station controls the marker, or when the controlling station does not send the stream. Consoles see it only when pointed at its group and port.

## Axes (Advanced)

The PSN specification describes X right, Y up and Z depth; receivers differ in the frame they expect.

- **Up Axis** – which axis carries height. **Z up (default)** sends the stage frame unchanged: X stage left, Y upstage, Z up.
- **Axis Swap**, **Axis Flip** – then change the order and direction of the axes.
- **Sent As** – read-only: the stage direction each PSN axis carries.

A receiver's own remap adds to this one. Received PSN is read back through these settings, so every station sharing a PSN group needs the same; one set differently raises a caution.

## Tracker Status

Each tracker carries a **status** from `0.0` to `1.0`:

- **Tracking off and AI Assisted** – `1.0`.
- **Fully Automatic** – how much detection vouches for the position. A sighting at the **Detection sensitivity** threshold reads `0.5`, a perfect score `1.0`. If the person is lost or video stops, it fades to `0.0` across the **Grace period** and stays there.
- **Stale** – `0.0` when this station has not updated the marker for one second.

The **timestamp** stops advancing when the marker stops being updated. grandMA3 colours a tracker by packet arrival, not by status.
