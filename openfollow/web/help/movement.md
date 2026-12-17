# Marker Movement

Speed limits, reset position, control direction, output prediction and smoothing. Speeds apply to every input.

## Speed

In metres per second, or feet per second on a station set to imperial units.

- **Min Speed** – the slowest the marker can travel; the bottom of the range the Speed controls step through. Default `0.1` m/s.
- **Max Speed** – the fastest the marker can travel; not lower than Min Speed. Default `3.0` m/s.
- **Default Speed** – the speed of every marker at start, and of any marker whose speed was not adjusted. Must lie within Min–Max. Default `2.0` m/s.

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

## Prediction

Shown while **Output prediction** is on under Features.

**Prediction (ms)** – how far ahead a controlled marker is sent while its own **Prediction (ms)** under Markers & Zones is empty, `0` to `1000`. Default `0` (off); a marker's own `0` still wins. Never pushed. OSC: `/output/prediction <ms>`.

**Return time (ms)** – how long the sent point takes to come back onto a marker that stops or clearly slows down, `0` to `2000`. Default `400`. OSC: `/prediction/return <ms>`.

### How the return eases

After a stop, and what the value changes.

After a stop the sent point halts where it is and eases back, starting slowly, so lights do not snap back from their overshoot; a return time well under the marker's prediction still pulls them back quickly. Longer is calmer, but the lights stay past the stop for longer before they come back; how far they run past it does not change. Below `200` it comes back as at `200`; `0` takes the prediction back at once. Applies to every marker. Kept by export and import, never pushed.

## Smoothing

**Output smoothing (ms)** – how long the position every output sends takes to come within a tenth of a move, `0` to `1000`. Default `0` sends the position as it is. OSC: `/output/smoothing <ms>`.

### How the sent point moves

Lag, resets, and what keeps the real position.

The sent point starts and stops without a jump in speed and, unless switched on mid-move, never runs past a marker that stops. At a steady speed it trails by about half the setting's worth of travel (about 25 cm at 1 m/s and 500 ms). Good values to start with are 200 ms prediction, 150 ms return time and 50 ms smoothing. A reset or snap of more than 2.5 m across the floor is sent at once; a shorter one is smoothed. Z is smoothed too, and a change of height alone always is. Switched off, the lag fades out instead of jumping. Zones and this station's Operator Screen use the real position. Applies to every marker, and travels with export, import and push.

## Saving

**Save** – write the values to this station's configuration.
