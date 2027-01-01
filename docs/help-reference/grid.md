# Grid

A reference plane drawn over the live video showing where stage coordinates
land in the image. It doesn't change tracking; only calibration sets the maths.
Of the outputs, only the OSC `.frac` placeholders and the ADM-OSC templates are
measured on it: its centre is sent as 0 and its edges as −1 and 1, so its size
and offsets decide what they send.

Easiest to set with the **Setup Wizard** (Open Setup Wizard on the General or
Camera & Grid tab): its Simple Camera Calibration saves the measured rectangle
as the grid, keeping the spacing. All distances are in **metres**, relative to the
**Reference Point** – the (0, 0, 0) of your show (see Core Concepts).

## Display

- **Grid** – draw or hide the whole grid overlay on the Operator Screen.
  The Origin Marker below has its own toggle, so the origin cross can still show
  when the grid lines are hidden. Display only – it never affects tracking,
  calibration, or any output protocol.

## Dimensions

- **Width** – grid size along X (stage left–right).
- **Depth** – grid size along Y (downstage–upstage).
- **Maximum Height** – vertical extent of the tracking volume above the grid
  plane, used as the denominator for the fractional-height OSC placeholders
  (`[z.frac]` / `[z.frac.inv]`): they divide a marker's height by this value to
  emit a normalised −1…1 fraction. Leave at `0` / empty otherwise – bindings
  that reference those placeholders are skipped while it's unset.
- **Spacing** – distance between grid lines. Visual only; doesn't affect
  calibration.

## Appearance

- **Line Color** – colour of the grid lines.
- **Line Thickness** – line weight in pixels (1–20).
- **Opacity** – `0` fully transparent, `1` fully opaque.

## Offset Position

Use when the Reference Point isn't at the grid centre.

- **X Offset** – shift along X. `0` centres the grid on stage.
- **Y Offset** – shift along Y. Half the depth puts the Reference Point at the
  front (downstage) edge.
- **Z Offset** – height of the grid plane above the Reference Point. `0` sits it
  on the floor; raise it for a stage deck or riser.

With a Simple calibration from the Setup Wizard, the grid is its rectangle:
saving a new width, depth or offset moves the rectangle's corners with it and
unpins them, since they were pinned on the old grid; the next run of the Setup
Wizard pins them again. An Advanced calibration's points stay as they are.

## Origin Marker

A small cross at the Reference Point to confirm it lines up with your physical
mark.

- **Origin** – turn the cross on or off.
- **Length** – arm length of the cross, in metres.
- **Thickness** – line weight in pixels (1–20).

## Saving & sharing

- **Save** – make the current values durable (Grid applies live but reverts on
  reload until saved).
- **Apply to all stations** – copy this grid to every OpenFollow station on the
  network. To send the camera too, apply the grid first, then the camera on its
  own page: a Simple calibration's corners follow the grid they arrive on.
- **Save as template… / Load template…** – store Camera and Grid together as a
  portable file. The Load chooser also lets you **Export** a template as a single
  `.oftemplate` file and **Import** one from another machine.
