# Zone Editor

Zone polygons that fire OSC messages when tracked markers (or detected people) enter or leave, or that add a height to a marker inside. Coordinates are in **metres** on the stage plane, relative to the Reference Point. The top-down view has upstage at the top; the camera view shows the zones on the camera picture.

## Canvas

- **Click a zone** to select it; drag its labelled handles (V1, V2, …) to reshape it.
- **Click an edge** of the selected zone to add a corner there; keep the button down to drag it.
- A zone that sends OSC brightens while occupied and shows the occupant count.
- A zone that is not set up for what it is ticked for shows the first fault on its label in red, and in the details above the tabs. A zone ticked for nothing is drawn dashed and labelled **Not used**; one that sends OSC while **Trigger zones** is off is labelled **OSC off**.
- **Top-down / Camera** switches to the camera picture, the zones on the stage floor as the saved camera sees them. **Refresh Image** takes a new snapshot.

### Camera view

Corners move on the picture.

- **Drag a corner** (V1, V2, …) – saved when let go. A press without a move only chooses it. The loupe and stage position stay on the chosen corner.
- **Drag from an edge** – adds a corner there.
- A corner off the picture has no handle; it moves in the top-down view.
- **Keys** – Tab: next corner; arrows: 1 px, 10 with Shift; Delete: remove (a zone keeps three); Esc: let go, then leave full screen.

## Zones

- **+ New Zone** – adds a triangle in the middle of the view; shape it by its corners and edges.
- **Delete zone** – permanently removes the chosen zone, after confirmation.

## Zone details

### Basic

- **Name**, **Color** – label and outline colour.
- **Zone** – what the zone is for. **Send OSC** fires the OSC Settings messages; **Add the Z offset inside this zone** (with *Zone heights* on) adds the Z offset to the Z of a marker this station controls while it is inside, sent and drawn, its own Z staying as set. Where such zones overlap, the highest counts. Either may be ticked alone. A zone ticked for nothing does nothing and is not drawn on the Operator Screen.
- **Z offset** – with *Zone heights* on, the zone's height above the stage floor; the Operator Screen and the Camera view draw it there, and its corners are dragged on that plane. A zone above the floor also shows its outline on the floor and a dotted line up each corner, fainter where the zone hides them from the camera. Entry and exit still depend on X and Y only.
- **Height transition time** – seconds the added height takes to change at the zone's edge: the zone entered sets it, otherwise the zone left. 0 changes it at once.

### Area

One row per vertex, matching the canvas labels.

- **Vertex X / Y** – edit for precise placement.
- **× button** – removes a vertex; a zone keeps at least three.

### OSC Settings

- **OSC Destination** – picked from **OSC Destinations**. A zone that sends OSC needs one.
- **Trigger Source** – `Markers (PSN)` (default), `Detection (AI)` (needs Person Detection enabled) or `Both`.
- **Triggered By** – comma-separated marker IDs (`1, 2, 5`). Blank means any marker. Ignored for Detection only.
- **First Entry Address** – empty → occupied.
- **Additional Entry Address** – another occupant enters an occupied zone.
- **Partial Exit Address** – one occupant leaves, the zone stays occupied.
- **Final Exit Address** – the last occupant leaves.

A blank address suppresses that event; a zone that sends OSC needs at least one. Each field takes a full OSC message: address path first, then arguments; quotes group multi-word arguments.

### Diagnostics

- **Live state** – occupant count and the last fired address.
- **Test send** – **First Entry**, **Additional Entry**, **Partial Exit** and **Final Exit** each send their address at once. Pending edits are saved first.

## Actions

- **Save Zone** – saves Basic, Area and OSC Settings changes; the live engine updates immediately.
- **Duplicate** – copies the zone with its shape and settings.
- **Save as template…** / **Load template…** – store or replace the whole zones configuration. Loading asks first. In the chooser, **Export** downloads a `.oftemplate` file and **Import…** loads one from another machine.
