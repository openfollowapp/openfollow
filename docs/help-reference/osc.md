# OSC Input

OpenFollow's built-in OSC receiver lets external systems – lighting consoles, show-control software, media servers – drive marker positions over the network. When enabled, the station listens for incoming OSC messages and updates the named markers in real time.

## OSC Server

- **OSC server** – master toggle for the OSC receiver. When off, the station ignores all incoming OSC traffic and the port is released.
- **UDP Port** – the UDP port the station listens on, 1–65535. Default: `8765`. Every sender must target this port. After changing it, click **Save**; the receiver restarts and listens on the new port immediately. OSC input is IPv4 only: send to one of the station's IPv4 addresses, or to `127.0.0.1` from software on the station itself. On macOS `localhost` can resolve to the IPv6 address `::1`, which the receiver does not hear.
- **Multicast group** – an IPv4 multicast address (`224.0.0.0`–`239.255.255.255`) to join, so a single sender reaches every station at once – the same model PSN uses. Defaults to `239.20.20.20`; clear it to disable. Unicast (sending straight to a station's IP) and subnet broadcast work regardless of this setting. Which interface takes the subscription is set under **Network Interface Assignment**, in the OSC input row; in Simple network mode it is the station interface.
- **Allowed sender IPs** – a comma-separated list of the IPv4 addresses permitted to inject marker positions (e.g. `192.0.2.10, 192.0.2.20`). Leave blank to accept any host. Individual IPv4 addresses only – CIDR ranges and IPv6 addresses are not supported.

> If the **OSC server** is on and the allowlist is empty, any device on the LAN can update marker positions. Add at least one IP if your show network is shared with other equipment.

## OSC address format

The receiver accepts two message shapes:

- **Full triple** – `/marker/{id}` with three float arguments: `x`, `y`, `z`. All three axes update in one message.
- **Per-axis** – `/marker/{id}/x`, `/marker/{id}/y`, `/marker/{id}/z`, each carrying a single float. Only the addressed axis updates; the others keep their values, allowing partial updates from systems that work axis-by-axis.

In both shapes `{id}` is the integer marker ID (1 or higher). Coordinates follow OpenFollow's stage convention: X is stage left (positive) / stage right (negative); Y is upstage (positive) / downstage (negative); Z is height above the stage floor. All values are in **metres**, relative to the **Reference Point**.

Two more addresses park and unpark a marker this station controls: `/marker/{id}/park` and `/marker/{id}/unpark`. Their arguments are ignored: a console button that sends `/marker/{id}/park` with 1 on press and 0 on release leaves the marker parked. A parked marker still follows the position messages above; only the keyboard, gamepads and 3D mice leave it alone. Messages for a marker this station does not control are ignored.

`/marker/{id}/prediction` with one number sets the marker's output prediction in milliseconds, as the Prediction (ms) column in Markers & Zones does: `0` turns it off, a value above `1000` is capped at `1000`, and a negative value empties the field, so the marker follows the station's prediction. It is ignored for a marker this station does not control.

`/output/prediction` with one number sets the station's prediction in milliseconds, as Prediction (ms) under Marker Movement does: every controlled marker whose own field is empty is sent that far ahead. A value outside `0` to `1000` is moved to the nearer end.

`/prediction/return` with one number sets how long every marker's prediction takes to come back after a stop, in milliseconds, as Return time under Marker Movement does: `0` returns at once, a value outside `0` to `2000` is moved to the nearer end, and a value that is not a number is ignored.

`/output/smoothing` with one number sets the output smoothing in milliseconds, as Output smoothing under Marker Movement does: `0` sends the position as it is, a value outside `0` to `1000` is moved to the nearer end, and a value that is not a number is ignored.

## Saving

- **Save** – writes the current settings and restarts the OSC receiver if the port or enabled state changed. Changes take effect immediately after saving.
