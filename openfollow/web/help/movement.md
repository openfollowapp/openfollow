# Marker Movement

Speed limits, reset position, control direction and the prediction profiles. Speeds apply to every input.

## Speed

In metres per second, or feet per second on a station set to imperial units.

- **Min Speed** – the slowest the marker can travel; the bottom of the range the Speed controls step through. Default `0.1` m/s.
- **Max Speed** – the fastest the marker can travel; not lower than Min Speed. Default `10.0` m/s.
- **Default Speed** – the speed of every marker at start, and of any marker whose speed was not adjusted. Must lie within Min–Max. Default `5.0` m/s.

Each marker keeps its own live speed during a show. Changing Min or Max Speed takes effect the next time an operator adjusts speed.

## Default Position (on reset)

Where a marker jumps when the operator presses Reset. Relative to the **Reference Point**, the (0, 0, 0) of your show.

- **Default X** – stage left is positive, stage right negative. `0` is the centre line.
- **Default Y** – upstage is positive, downstage negative.
- **Default Z** – the marker's Z in world coordinates. The floor sits at the grid's **Z Offset**, so `0` is the floor only when that offset is `0`.

X and Y default to `0.0`, Z to `1.6`.

## Control frame

**Control frame** – which way the gamepad, keyboard and 3D Mouse move a marker:

- **Stage axes** (default) – stick up moves upstage, stick right moves stage left, whatever the camera sees.
- **Fixed heading** – stage axes turned to the bearing in **Heading (°)**, measured like the camera's **Yaw**: `0` looks upstage, `180` at the audience, `90` / `270` across the stage. Set by hand; needs no calibration.
- **Camera heading** – stick up moves away from the camera, stick right to its right, along the floor. Follows the calibrated camera, so it follows a recalibration.
- **Screen** – stick up moves the marker up the picture, at its current height. Where the picture gives no answer (marker off it, behind the camera, at the horizon or above the camera), Camera heading is used.

Each controller keeps the direction it started with until its stick returns to centre. The setting picks only the direction: speed and height are not affected. Mouse control and OSC position messages are not affected either.

## Prediction profiles

Shown while **Output prediction** is on under Features. Each controlled marker runs the profile chosen under Markers & Zones. The values travel with export, import and push.

- **Prediction (ms)** – how far ahead the marker is sent along its speed, `0` to `1000`. Fast lights need less than `300`.
- **Return time (ms)** – how long the sent point takes to come back after a stop, `0` to `2000`.
- **Output smoothing (ms)** – time to come within a tenth of a move, `0` to `1000`.
- **On reversal** – when the marker turns back: **Glide back** over the return time, **Jump to marker**, or **Jump ahead** to where the new direction's prediction puts it.

**Off** sends the real position. **Restore suggested values** fills in the suggestions; Save keeps them.

### How the sent point moves

Builds, returns, reversals, and what keeps the real position.

A prediction a little under the time the lights need to catch up suits them: `300` fits lights that take 0.3 s or more, `150` those that take 0.15 s.

The prediction builds up over about half a second, so a short nudge barely moves the sent point. Steered by a gamepad, a 3D Mouse or the touch remote it builds up in about 0.2 s. After a stop it halts and eases back, starting slowly; the shortest return time that acts is `200`, or `100` with these three. A reversal counts once the marker heads more than 120° against the prediction for 50 ms, at 0.2 m/s or more, with the sent point at least 5 cm ahead. **Jump ahead** also counts a turn back within 250 ms, at 0.5 m/s or more before and after. Smoothing trails by about half its time's worth of travel; a reset or snap of more than 2.5 m is sent at once. A profile changed mid-move glides to the new one. Zones and this station's Operator Screen use the real position.

## Saving

**Save** – write the values to this station's configuration.
