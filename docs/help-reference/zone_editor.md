# Zone Editor

A canvas for editing zone polygons that drive OSC cue messages. Each zone watches for tracked markers (and optionally person-detection results) crossing its boundary, then fires OSC messages to your show-control software – e.g. triggering a QLab cue when a performer enters an area of stage.

Zone coordinates use the same stage plane as the Grid: **metres**, relative to the **Reference Point** – the (0, 0, 0) of your show (see Core Concepts). The top-down view has upstage towards the top; the camera view shows the zones on the camera picture.

## Canvas

Interactive top-down stage view; the grid and any placed markers stay visible as context.

- **Zones** are coloured polygons, names centred inside. When occupied, the fill brightens and the occupant count appears next to the name.
- **Click a zone** to select it. Its vertices show as labelled handles (V1, V2, …) you can drag to reshape it.
- **Drag a vertex** to move it. The Area tab's coordinate fields update live.
- **Click an edge** of the selected zone to add a vertex there; keep the button down to drag it.

## Camera view

**Top-down / Camera** above the canvas switches to the camera picture, with every zone drawn on the stage floor as the saved camera and lens see it. Use it to check that a zone sits where it should on the real stage, and to place its corners on marks you can see. This browser remembers the choice.

- **Click a zone** to choose it; its corners show as named handles (V1, V2, …), as in the top-down view.
- **Drag a corner** to move it. The loupe magnifies the spot under it and shows the corner's stage position; it stays open on the chosen corner, however it was chosen, until you let go of it. The corner lands on the stage floor under the pointer and is saved when you let go. A press that does not move only chooses the corner.
- **Drag from an edge** of the chosen zone to add a corner between the edge's two corners. With a mouse, a dashed dot on the edge shows where it starts. A press on an edge that does not move adds nothing.
- A corner outside the picture, or behind the camera, has no handle. Move it in the top-down view.
- The **full screen** button at the top right of the picture opens it over the page, with the zone's name and corner count, **Refresh Image** and **Exit full screen**. **Esc** leaves it.
- **Refresh Image** takes a new snapshot.

With the picture focused (click it, or Tab to it): **Tab** and **Shift+Tab** go round the chosen zone's corners, skipping those the camera does not see; the **arrow keys** move the corner one picture pixel, ten with **Shift**; **Delete** or **Backspace** removes it (a zone keeps at least three); **Esc** lets go of it, and a second **Esc** leaves full screen. **Esc** during a drag puts the corner back where the drag started. A corner moved by keys is saved a moment after the last step.

Without a video picture the view says so. The zones follow the saved camera position: after changing the camera, save it before checking zones here.

## Zone controls

- **+ New Zone** – add a triangle pointing upstage, a sixth of the grid across, and choose it. In the top-down view it sits in the middle of the grid; in the Camera view, in the middle of the picture (in the middle of the grid where the picture's middle is above the horizon).
- In the top-down view, **click an edge** of the chosen zone to add a corner there; keep the button down to drag it on. With a mouse, a dashed ring on the edge shows where it lands.
- **Delete zone** – permanently remove the chosen zone after confirmation. Selection only.

## Zone details

Selecting a zone opens a tabbed detail panel below the canvas.

### Basic tab

- **Name** – label shown on the canvas and in diagnostics.
- **Color** – zone outline and label colour. Click the swatch for the colour picker.
- **Zone** – what the zone is for, two ticks that work independently:
  - **Send OSC** – the zone fires the messages set on the OSC Settings tab.
  - **Add the Z offset inside this zone** – shown while *Zone heights* is on. A marker this station controls is sent and drawn with the zone's Z offset added to its Z while it is inside; its own Z stays as set.

  A zone can be used for its height alone, without OSC. A zone with neither ticked keeps its shape and settings but does nothing: it isn't evaluated for occupancy, the canvas draws it dashed and labelled **Not used**, and the Operator Screen doesn't draw it.

#### Zone faults

When a ticked use is not set up, the zone's label shows the first fault in red, every fault is listed above the tabs, and the field to fix carries a line saying what to do. Save stays available.

- **No destination** / **Destination missing** – Send OSC is ticked with no destination, or with one that was deleted.
- **No OSC addresses set** – Send OSC is ticked and all four addresses are blank.
- **Unclosed quote in …** – an address has an opening quote without its closing one.
- **No Z offset set** – Add the Z offset is ticked and the Z offset is 0.

A zone that sends OSC while **Trigger zones** is off is labelled **OSC off** in grey: its Z offset still works.

### Area tab

One editable row per polygon vertex, labelled V1, V2, … to match the canvas handles.

- **Vertex X / Y** – stage-plane coordinates of that vertex. Edit for precise placement; the canvas updates live.
- **× button** – remove that vertex. Available only above three vertices (a triangle is the minimum).

> Tip: vertex row labels (V1, V2, …) match the canvas handle labels, so you can always tell which row is which corner.

### OSC Settings tab

Who triggers the zone and the four OSC messages it fires on occupancy transitions. Leave any address blank to suppress that event; a zone that sends OSC needs at least one.

- **OSC Destination** – the shared connection (host, port, transport) this zone's messages go to, picked from the list you maintain under **OSC Destinations**. A zone that sends OSC needs one. Edit the destination's IP once and every referencing zone and transmitter repoints live.
- **Trigger Source** – what feeds the occupancy engine:
  - `Markers (PSN)` – tracked markers drive events (default).
  - `Detection (AI)` – person-detection bounding boxes drive events. Requires Person Detection enabled.
  - `Both` – either source fires events.
- **Triggered By** – comma-separated marker IDs this zone responds to (e.g. `1, 2, 5`). Blank = any marker. Ignored when Trigger Source is Detection only.
- **First Entry Address** – sent on empty → occupied (0 → 1 occupant). E.g. trigger a cue or raise an audio bus.
- **Additional Entry Address** – sent when another occupant enters an already-occupied zone (n → n+1). E.g. increment a counter or layer an effect.
- **Partial Exit Address** – sent when one occupant leaves but the zone stays occupied (n+1 → n, n ≥ 1). E.g. decrement a counter.
- **Final Exit Address** – sent when the last occupant leaves (1 → 0). E.g. restore default state or kill an effect.

Each address field accepts a full OSC message: the first token is the address path, the rest are arguments. Quotes group multi-word arguments. Arguments are typed at the wire boundary – integers stay integers, floats stay floats, everything else is a string.

### Diagnostics tab

Live status for the selected zone – nothing here changes configuration.

- **Live state panel** – current occupant count and the most recently fired event address (with how long ago).
- **Test send panel** – force a single OSC packet on one of the four event addresses without a live occupancy transition. **First Entry**, **Additional Entry**, **Partial Exit**, and **Final Exit** each fire their address immediately. Pending edits are saved first, so the packet reflects the address shown in the Settings tab. The raw server response appears beneath the buttons.

## Zone actions

At the bottom of the detail panel, for the selected zone.

- **Save Zone** – persist all Basic, Area, and Settings changes to disk. The canvas and live engine update immediately.
- **Duplicate** – copy the selected zone with the same shape and settings. Edit the copy instead of redrawing when zones share a boundary or configuration.

## Saving & sharing

- **Save as template…** – write the complete zones configuration (all polygons plus settings) as a `.oftemplate` file in your user templates folder. Use it for per-show or per-venue presets.
- **Load template…** – replace the entire current zones configuration from a saved template. You'll confirm before the current zones are overwritten; the page reloads automatically afterwards.
- **Export / Import** – in the template chooser, each row has an **Export** button that downloads it as a single `.oftemplate` file you can email or version-control, and **Import…** loads a `.oftemplate` from another machine into your user templates. A file authored by a newer OpenFollow that this build can't read is rejected with an explanation, never applied half-way.
