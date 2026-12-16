# Marker Movement

Speed limits, the default operating speed, the home position markers snap back to on a reset, the direction relative controllers steer in, output prediction and its return, and output smoothing. Speeds affect every input method – gamepad, keyboard, mouse, and OSC – since all draw from the same speed range.

## Speed

Values are in metres per second (m/s); on a station set to imperial units, enter feet per second and the stored metric value is shown under each field.

- **Min Speed** – the slowest the marker can travel; the bottom of the range operators step through with the Speed up / down controls. Must be ≥ 0. Default `0.1` m/s.
- **Max Speed** – the fastest the marker can travel. Must be ≥ 0 and not lower than Min Speed. Default `3.0` m/s.
- **Default Speed** – the speed applied to any marker when the station starts, and to any marker whose speed the operator hasn't adjusted. Must fall within the Min–Max range. Default `2.0` m/s.

> Each marker keeps its own live speed during a show; two operators on two gamepads adjust independently. Changing Min Speed or Max Speed takes effect the next time an operator adjusts speed – it does not snap the current live speed.

## Default Position (on reset)

The position a marker jumps to when the operator presses the Reset key or button (default **X** on keyboard, **X** on gamepad). Coordinates are in metres relative to the **Reference Point** – the (0, 0, 0) of your show.

- **Default X** – stage left is positive, stage right negative. `0` is on the centre line.
- **Default Y** – upstage is positive, downstage (towards the audience) negative.
- **Default Z** – the marker's Z in world coordinates, the frame the Reference Point defines. The stage floor sits at the grid's **Z Offset**, so `0` puts the marker on the floor only when that offset is `0`.

X and Y default to `0.0` (the Reference Point itself); Z defaults to `1.6`.

## Control frame

**Control frame** – which way the gamepad, keyboard and 3D Mouse move a marker. Pick the one that matches how your operators think:

- **Stage axes** (default) – stick right moves stage left, stick up moves upstage, whatever the camera sees. Right for a camera at front of house looking straight upstage, or for operators who think in stage directions.
- **Fixed heading** – stage axes turned to the bearing in **Heading (°)**, measured like the camera's **Yaw**: `0` is a camera looking upstage, `180` one hung upstage looking back at the audience, `90` / `270` box-boom positions looking across the stage. Needs no calibration; set it by hand. A value outside one turn is stored as the same bearing within it (`-90` becomes `270`).
- **Camera heading** – stick up moves away from the camera, stick right to the camera's right, both along the floor, like a third-person game. Worked out from the calibrated camera, so it follows a recalibration. On the default camera it is the same as Stage axes. A camera hung upside down without flipping its picture steers as its picture shows, so stick up moves towards it.
- **Screen** – stick up moves the marker ball up the picture, wherever it is, at its current height. Closest to "the marker moves as I see it", and the most different from Camera heading near the picture edges. Where the picture gives no answer (the ball is off the picture, behind the camera, at the horizon, or higher than the camera, where up the picture would run back towards it) that move uses Camera heading.

**While the stick is held** each controller keeps the direction it started with until its stick (or keys, or puck) returns to centre. Recalibrating the camera or changing this setting never bends a move in progress.

The setting only picks the direction: a full push still moves at the marker's speed, and height is never affected – up is up in every frame.

Two things this does **not** change, because they already follow the picture:

- **Mouse control** – clicking and dragging a marker positions it where the cursor is, so it is correct from any camera angle by construction.
- **OSC** – position messages set an absolute stage coordinate rather than a direction of travel.

> The gamepad's own **Stick Y axis** (Input → Gamepad) and the 3D Mouse's per-axis **Direction** are device feel and apply on top of the control frame.

## Prediction

Shown while **Output prediction** is on under Features.

**Prediction (ms)** – how far ahead every controlled marker is sent while its own **Prediction (ms)** under Markers & Zones is empty, `0` to `1000`. Default `0`, which sends the real position. A marker's own value outranks it, `0` included, so one marker can send its real position while the rest are predicted. Like the per-marker values it belongs to this station: it travels with export and import and is never pushed to other stations. OSC sets it too: `/output/prediction <ms>`.

**Return time (ms)** – how long the sent point takes to come back onto a marker that stops or clearly slows down, `0` to `2000`. Default `400`. After a stop the sent point halts where it is and eases back, starting slowly, so lights do not snap back from their overshoot; a return time well under the marker's prediction still pulls them back quickly. Longer is calmer, but the lights stay past the stop for longer before they come back; how far they run past it does not change. Below `200` it comes back as at `200`; `0` takes the prediction back at once. Applies to every marker. Kept by export and import, never pushed to other stations. OSC sets it too: `/prediction/return <ms>`.

## Smoothing

**Output smoothing (ms)** – how long the position every output sends (PSN, OTP, RTTrPM and the OSC transmitter) takes to come within a tenth of a move, `0` to `1000`. Default `0` sends the position as it is.

The sent point follows the marker critically damped: it starts moving without a jump in speed, slows down onto a marker that stops without a jump either, and never runs past it (switched on while the marker moves, a stop within the first moments can carry it a little past). The PSN speed field carries the sent point's own speed, so a receiver dead-reckoning from it stays on the smoothed path.

At a steady speed the sent point trails the marker by about half the setting's worth of travel: about 25 cm at 1 m/s and 500 ms. An output prediction of about half the smoothing (about 250 ms for 500 ms) makes that lag up while the marker moves; after a stop the prediction's own overshoot then shows, eased by the smoothing.

A reset, a double-click reset or an OSC snap that moves the marker more than 2.5 m across the floor in one step is sent at once, whether the marker was moving or not, and lands with no speed; a shorter one is smoothed like any other move, however fast. An OSC sender that moves a marker in long steps at its own steady pace is smoothed as well. Z is smoothed too, and a change of height alone is always smoothed, so a zone height easing in is sent smoothed.

Switching smoothing off (`0`, from the form, OSC or a push) does not jump the sent point onto the marker: the lag it trailed by fades out at the last setting's pace while the marker keeps moving.

Zones, paths and this station's Operator Screen use the real position; **Sent position** under Marker Visuals draws the point that is sent. Another OpenFollow station only has the smoothed position it receives. Applies to every marker this station controls, and travels with export, import and a push to other stations. OSC sets it too: `/output/smoothing <ms>`; a value outside `0` to `1000` is moved to the nearer end.

**Save** – write the current values to this station's configuration. Settings apply immediately but are not stored until you save.
