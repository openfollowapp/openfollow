# OSC Input

OpenFollow's built-in OSC receiver lets external systems – lighting consoles, show-control software, media servers – drive marker positions over the network. When enabled, the station listens for incoming OSC messages and updates the named markers in real time.

## OSC Server

- **OSC server** – master toggle for the OSC receiver. When off, the station ignores all incoming OSC traffic and the port is released.
- **UDP Port** – the UDP port the station listens on, 1–65535. Default: `8765`. Every sender must target this port. After changing it, click **Save**; the receiver restarts and listens on the new port immediately.
- **Multicast group** – an IPv4 multicast address (`224.0.0.0`–`239.255.255.255`) to join, so a single sender reaches every station at once – the same model PSN uses. Defaults to `239.20.20.20`; clear it to disable. The station joins the group again by itself when its network comes up late or an adapter is replugged. Unicast (sending straight to a station's IP) and subnet broadcast work regardless of this setting. Which interface takes the subscription is set under **Network Interface Assignment**, in the OSC input row; in Simple network mode it is the station interface.
- **Allowed sender IPs** – a comma-separated list of the IPv4 addresses permitted to inject marker positions (e.g. `192.0.2.10, 192.0.2.20`). Leave blank to accept any host. Individual IPv4 addresses only – CIDR ranges and IPv6 addresses are not supported.

> If the **OSC server** is on and the allowlist is empty, any device on the LAN can update marker positions. Add at least one IP if your show network is shared with other equipment.

## OSC address format

The receiver accepts two message shapes:

- **Full triple** – `/marker/{id}` with three float arguments: `x`, `y`, `z`. All three axes update in one message.
- **Per-axis** – `/marker/{id}/x`, `/marker/{id}/y`, `/marker/{id}/z`, each carrying a single float. Only the addressed axis updates; the others keep their values, allowing partial updates from systems that work axis-by-axis.

In both shapes `{id}` is the integer marker ID (1 to 65535). Coordinates follow OpenFollow's stage convention: X is stage left (positive) / stage right (negative); Y is upstage (positive) / downstage (negative); Z is height above the stage floor. All values are in **metres**, relative to the **Reference Point**; a message with a value beyond ±10,000 m is ignored.

Two more addresses park and unpark a marker this station controls: `/marker/{id}/park` and `/marker/{id}/unpark`. Their arguments are ignored: a console button that sends `/marker/{id}/park` with 1 on press and 0 on release leaves the marker parked. A parked marker still follows the position messages above; only the keyboard, gamepads and 3D mice leave it alone. Messages for a marker this station does not control are ignored.

`/recording/start` and `/recording/stop` start and stop a recording, named after the station's own clock. Their arguments are ignored. A start while a recording runs and a stop while none does change nothing, so a repeated message never splits or ends one. The allowed sender IPs apply to them as to markers. OSC sends no answer: `GET /api/recording` gives the state (see Recording). Both are ignored while the **Recording** feature is off.

`/marker/{id}/prediction` chooses the marker's prediction profile, as the Prediction column in Markers & Zones does. The argument is the profile's name, `off`, `slow`, `medium` or `fast` in any case, or its number, `0` to `3` in that order (`2.0` counts as `2`). A value that names no profile (`1.5`, `4`, `turbo`, `T`) and a marker this station does not control are ignored. The choice is saved at once. The profiles' values are set under Marker Movement; a console only chooses between them.

`/marker/{id}/path` with a path name locks the marker onto that active path, as the Pathfinder does; with no name, or an empty one, it releases the marker. Path names match in any case. See Paths.

`all` in place of `{id}` addresses every marker this station controls at the moment the message arrives: `/marker/all/park`, `/marker/all/unpark`, `/marker/all/path` and `/marker/all/prediction`. Each takes the same arguments as its single-marker form, follows the same rules and is ignored where that form would be; the allowed sender IPs apply. It acts on each controlled marker as that marker's own message would, all in one frame: a marker the command cannot act on is left as it is. A marker this station only views, or one another station controls, is never touched. `all` is lower case; any other word in the id's place is ignored. Positions have no `all` form: `/marker/all` with x, y, z and `/marker/all/x`, `/y`, `/z` are ignored, so one mistyped macro cannot stack every marker on one point or one line.

## Saving

- **Save** – writes the current settings and restarts the OSC receiver if the port or enabled state changed. Changes take effect immediately after saving.
