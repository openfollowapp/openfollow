# OSC Input

Lets lighting consoles, show-control software and media servers drive marker positions over the network.

## OSC Server

- **OSC server** – master toggle. When off, incoming OSC is ignored and the port is released.
- **UDP Port** – 1–65535, default `8765`. Every sender must target it. Saving restarts the receiver on the new port. OSC input is IPv4 only: send to a station IPv4 address, or `127.0.0.1` on the station itself (on macOS `localhost` can mean `::1`, which it does not hear).
- **Multicast group** – IPv4 multicast address to join (`224.0.0.0`–`239.255.255.255`), default `239.20.20.20`; clear it to disable. Unicast and subnet broadcast work regardless. The interface is set under **Network Interface Assignment**; in Simple network mode it is the station interface.
- **Allowed sender IPs** – comma-separated IPv4 addresses allowed to move markers (e.g. `192.0.2.10, 192.0.2.20`). Blank accepts any host. No CIDR ranges or IPv6.

With the server on and this list empty, any device on the LAN can move markers.

## Address format

- `/marker/{id}` with three floats `x`, `y`, `z` updates all axes.
- `/marker/{id}/x`, `/y`, `/z` with one float updates only that axis.

`{id}` is the marker ID (1 or higher). X is stage left (positive) / right (negative), Y is upstage (positive) / downstage (negative), Z is height above the floor. Values are in **metres**, relative to the Reference Point. A message with `T` or `F` in place of a number is ignored, here and for the prediction.

`/marker/{id}/park` and `/marker/{id}/unpark` park and unpark a marker this station controls; arguments are ignored. A parked marker still follows position messages; only keyboard, gamepads and 3D Mice leave it alone. Messages for markers this station does not control are ignored.

`/surface/lock` and `/surface/unlock` lock and unlock this station's own input devices (Station Settings, Surface Lock); arguments are ignored. The allowed sender IPs apply to them too.

`/marker/{id}/prediction <ms>` sets the marker's output prediction (Markers & Zones, Prediction (ms)), `0` to `1000`; `0` turns it off, a larger value is capped, and a negative one empties the field, so the marker follows the station's prediction. Ignored for markers this station does not control.

`/output/prediction <ms>` sets the station's prediction (Marker Movement, Prediction (ms)), which every marker with an empty field follows, `0` to `1000`; a value outside is moved to the nearer end.

`/prediction/return <ms>` sets how long the prediction takes to come back after a stop (Marker Movement, Return time), `0` to `2000`; a value outside is moved to the nearer end.

`/output/smoothing <ms>` sets the output smoothing (Marker Movement, Output smoothing), `0` to `1000`; a value outside is moved to the nearer end.

**Save** – applies the settings; the receiver restarts if the port or enabled state changed.
