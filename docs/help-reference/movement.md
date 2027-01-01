# Marker Movement

Speed limits, the default operating speed, the home position markers snap back to on a reset, the direction relative controllers steer in, and the prediction profiles. Speeds affect every input method – gamepad, keyboard, mouse, and OSC – since all draw from the same speed range.

## Speed

Values are in metres per second (m/s); on a station set to imperial units, enter feet per second and the stored metric value is shown under each field.

- **Min Speed** – the slowest the marker can travel; the bottom of the range operators step through with the Speed up / down controls. Must be ≥ 0. Default `0.1` m/s.
- **Max Speed** – the fastest a marker travels by keyboard, gamepad, 3D Mouse or Touch Remote, whatever the sensitivity. Height has the same limit but counts on its own, so raising a marker does not slow it down across the stage. Dragging with the mouse, Reset and OSC positions set a position and are not limited. Must be ≥ 0 and not lower than Min Speed. Default `10.0` m/s.
- **Default Speed** – the speed applied to any marker when the station starts, and to any marker whose speed the operator hasn't adjusted. Must fall within the Min–Max range. Default `5.0` m/s.

> Each marker keeps its own live speed during a show; two operators on two gamepads adjust independently. Lowering Max Speed applies at once: a faster marker moves at the new maximum, and at its own live speed again once the maximum allows it. Changing Min Speed takes effect the next time an operator adjusts speed.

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

## Prediction profiles

Shown while **Output prediction** is on under Features. Each marker this station controls runs one of four profiles, chosen per marker under Markers & Zones (or by OSC, a key or a gamepad button): **Off**, **Slow**, **Medium** and **Fast**. This table sets what each profile does; every marker on a profile follows its values. The values belong to the rig rather than the station, so they travel with export, import and a push to other stations.

- **Prediction (ms)** – how far ahead the marker is sent along its current speed, `0` to `1000`.
- **Return time (ms)** – how long the sent point takes to come back onto a marker that stops or clearly slows down, `0` to `2000`. After a stop the sent point halts where it is and eases back, starting slowly, so lights do not snap back from their overshoot. Longer is calmer, but the lights stay past the stop for longer; how far they run past it does not change. Below `200` it comes back as at `200`, with a gamepad, a 3D Mouse or the touch remote's stick below `100` as at `100`; `0` takes the prediction back at once.
- **Output smoothing (ms)** – how long the position every output sends (PSN, OTP, RTTrPM and the OSC transmitter) takes to come within a tenth of a move, `0` to `1000`; `0` sends the position as it is.
- **On reversal** – what the sent point does when the marker turns back against its prediction:
  - **Glide back** – returns over the return time, like after a stop. Calm, but the light runs on past the turn first.
  - **Jump to marker** – jumps onto the marker at once, then builds the new direction's prediction.
  - **Jump ahead** – jumps to where the new direction's prediction puts the marker, so a light that is slow to turn starts towards the new side at once.

**Off** sends the real position, with no prediction and no smoothing; its row is text only. **Restore suggested values** fills the table with the suggestions; Save keeps them.

| Profile | Prediction | Return time | Output smoothing | On reversal | Meant for |
|---|---|---|---|---|---|
| Slow | 200 ms | 250 ms | 50 ms | Glide back | a performer who walks slowly or stands a lot |
| Medium | 300 ms | 150 ms | 0 ms | Jump to marker | normal walking with a lot of movement |
| Fast | 300 ms | 150 ms | 0 ms | Jump ahead | running |

The suggestions do not know the lights: OpenFollow has no fixture model. A prediction a little under the time the lights need to catch up suits them; at or above it they overshoot every stop. The suggested 300 ms fits lights that catch up in 0.3 s or more. Faster lights need a lower value: for lights that take 0.15 s, 150 ms follows the marker much more closely than 300 ms. Tune the values to the rig.

### How the sent point moves

The prediction builds up and turns over about half a second, so a short nudge or a gentle turn barely moves the sent point. A marker steered by a gamepad, a 3D Mouse or the touch remote's stick gets it in about 0.2 s, and already at a slow walk: these change speed gradually, so the sent point needs less protection. While another input moves the marker too, the slower build-up applies.

A reversal counts once the marker heads more than 120° against the prediction for 50 ms, at 0.2 m/s or more, with the sent point at least 5 cm ahead of the marker. A corner of less than 120° is a turn, not a reversal. **Jump ahead** also counts a turn back that takes up to 250 ms, at 0.5 m/s or more before and after, even when the sent point is already back on the marker.

The smoothing follows the marker critically damped: it starts moving without a jump in speed, slows down onto a marker that stops without a jump either, and never runs past it. The PSN speed field carries the sent point's own speed, so a receiver dead-reckoning from it stays on the smoothed path. At a steady speed the sent point trails the marker by about half the smoothing's worth of travel: about 25 cm at 1 m/s and 500 ms.

A reset, a double-click reset or an OSC snap that moves the marker more than 2.5 m across the floor in one step is sent at once and lands with no speed; a shorter one is smoothed like any other move. Z is smoothed too, and a change of height alone is always smoothed.

Changing a marker's profile mid-move never jumps the sent point: it glides to the new prediction, and to Off over the return time the marker last had.

Zones, paths and this station's Operator Screen use the real position; **Sent position** under Marker Visuals draws the point that is sent. Another OpenFollow station only has the position it receives.

**Save** – write the current values to this station's configuration. Settings apply immediately but are not stored until you save.
