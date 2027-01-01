# Trigger zones

Covers `zones/` and the zone overlay. The rules that apply everywhere are in [CLAUDE.md](../../CLAUDE.md).

Polygonal zones in world coordinates that emit OSC events as markers or detection points enter and exit.

## Layout
```
zones/
    geometry.py     – point-in-polygon (ray casting), inward polygon shrink (miter-clamped)
    engine.py       – ZoneEngine state machine: occupancy, debounce, hysteresis, transitions
    osc_sender.py   – OscOutputClient: per-(host, port) UDP client cache via python-osc
    heights.py      – ZoneHeights: each controlled marker's lift from the zones that raise markers
    faults.py       – what keeps a zone from doing what it is ticked for, and whether it is used at all
```

A zone has two uses, ticked independently: `send_osc` (evaluated by the engine, fires its OSC) and `raise_markers` (adds its `z_offset`, with `zone_heights` on). A zone ticked for neither, or only for a height while `zone_heights` is off, is **not used**: `zone_in_use` is false, the Operator Screen skips it and the editor draws it dashed. A config, import, template or `PUT` written before the two uses carries `enabled` instead; `migrate_zone_keys` maps it onto `send_osc` when that is absent, and an `enabled = false` zone also gets `raise_markers = false`, so no zone starts raising markers on upgrade. Saves, exports and templates write `send_osc` as `enabled` too (`with_former_zone_keys`): 0.5.0 takes a zone without it as on, so a downgraded station would fire the cues of a zone that is off.

## Config (`TriggerZonesConfig`)
- `enabled` (bool) – arms the engine (OSC output). Default `False`.
- `show_overlay` (bool) – renders zone polygons on the HUD. Independent of `enabled` – the overlay hotkey (`z` / `B`) flips this alone, so rendering must not be gated on `enabled`.
- `highlight_occupied` (bool) – draws an occupied zone stronger on the HUD. Default `True`. Off, every polygon renders unoccupied; OSC and the Zone Editor's occupancy are untouched.
- `eval_fps` (int, one of `1, 5, 10, 15, 30, 60`) – engine evaluation rate; marker/detection collection is skipped between ticks.
- `debounce_ms` (int) – after an event the zone sends nothing for this long. A change inside the window is held, not queued: the membership is compared again on every evaluation, so what still differs once the window ends is sent then, and what has gone back is never sent.
- `hysteresis` (float, metres) – how far past the outline an occupant must be to exit (`geometry.near_outline`), so flicker at an edge doesn't re-fire OSC.
- `zones: list[TriggerZoneConfig]` – per-zone: `vertices`, `color`, `trigger_source` (`"markers" | "detection" | "both"`), four OSC addresses (`osc_address_first_entry`, `_additional_entry`, `_partial_exit`, `_final_exit`), `destination_id` (references a shared `OscDestinationConfig`; blank/dangling = emit nothing), `send_osc` (the zone is evaluated and sends OSC), and the three [zone height](#zone-heights) fields `z_offset`, `raise_markers`, `height_transition_s`.

## Occupancy state machine (`ZoneEngine._emit_transitions`)
Per zone, tracks the set of occupants and an integer count. Transitions, in order:
- **first entry** (count 0 → 1): `osc_address_first_entry`
- **additional entry** (count ≥ 1, new occupant): `osc_address_additional_entry` – emitted in sorted occupant order for determinism.
- **partial exit** (count ≥ 2 → lower, still ≥ 1): `osc_address_partial_exit`
- **final exit** (count → 0): `osc_address_final_exit`

The frame loop hands each message to `OscService.post`, which sends in order on its own thread: a TCP destination that does not answer, or a name that does not resolve, never holds up a frame. With 256 messages waiting a new one is dropped and logged.

An entity enters at the outline. An occupant exits once it is outside **and** more than `hysteresis` from every edge. The exit limit must never lie inside the entry limit: a marker resting between the two would enter and exit on every evaluation. Two zones that share an edge overlap by the hysteresis: the entry of the next goes out before the exit of the last.

## Coordinates
Vertices, `marker.pos`, and detection-unprojected world points all share the **PSN-absolute** frame (see [the one canonical frame](outputs.md#the-one-canonical-frame)). `services._collect_marker_positions` returns `marker.pos` verbatim – no offset arithmetic on either side of the containment check. `_populate_zone_overlay` passes vertices through unchanged.

## Hot reload (`ZoneEngine.reload_config`)
Occupancy is carried across config reloads via `_zone_signature = (vertices, trigger_source, send_osc, triggered_by)`. Duplicate-signature zones match in FIFO order. A zone whose `send_osc` was turned off drops its carried occupancy so turning it back on fires `first_entry` again rather than a silent "already inside" state.

## Zone heights
`zones/heights.py`, the experimental `zone_heights` feature. A zone's `z_offset` (metres, -10 to 20) is its height above the stage plane, the main grid's `z_offset`. With the feature on, the Operator Screen draws the zone there. The trigger stays in X and Y: occupancy never reads a height.

`raise_markers` lifts a marker inside the zone: its Z plus the zone's `z_offset` goes out on every output and on the Operator Screen, while `marker.pos`, the operator's own Z, is never changed. `ZoneHeights.step` runs every frame from `update_zone_triggers(dt)`, before the throttled OSC evaluation and on the clamped motion step `dt`, never a clock of its own:
- the target is the highest `z_offset` among `raising_zones(cfg)` (`raise_markers`, three corners; none unless both the `zones` and `zone_heights` features are on) whose polygon holds the marker's X/Y, else 0; it is independent of `send_osc`, `trigger_source`, `triggered_by` and the section's `enabled`, which only arm OSC;
- a change of target eases linearly from the current lift over the `height_transition_s` of the zone entered (one holding the marker now and not on the previous step, known by its outline, so two zones with the same outline count as one; of several, the one setting the target, else the highest), or else of the zone that set the previous target (its time as it is now while it still holds the marker, as last seen once it is gone, so a deleted zone, one whose `raise_markers` was unticked, or the feature switched off, eases out over its own time); 0 s steps. Stepping out of a high zone into a lower one that already held the marker enters nothing, so the high zone's time applies;
- a marker first seen starts at 0 and eases up, unless it was taken over: its Z holds the zone's height already, so it starts lifted ([outputs](outputs.md), `ZoneHeights.begin`); a marker that leaves `controlled_marker_ids` is forgotten.

Only this station's controlled markers are lifted. A received PSN marker carries its sender's Z, already lifted where its own station raised it, so lifting it here would count the zone twice; detection boxes are not markers. The detection pin writes `marker.pos` like any other input, so a pinned marker is lifted too. Both pins unproject on their plane (the marker's Z for the head, in assist the anchor's; the stage plane for the feet) raised by the zone height the person stands at, never by the ramped lift: the pinned position moves the lift, and at an edge facing the camera a higher plane moves the head out of the zone, so pin and lift would chase each other. The height is read from the feet (the box bottom), which lie on the surface the person stands on: `services_detection_pin._feet_height` tries 0 and each raising zone's `z_offset`, highest first, and takes the first `h` whose feet, unprojected on the stage plane plus `h`, `height_at` lifts by exactly `h`. So a person stepping onto a riser is lifted where they stand, and the feet pin lands a person on a raised zone on its surface. Within a few pixels of an edge no height may fit; there the track keeps the height it had (`DetectionPinState.feet_heights`, per track id, cleared on reset and soft release), so the head is not thrown between two planes. A person just upstage of a riser's back edge can be read as standing on it: the camera sees both alike, and the highest fitting height wins. The detector steps slower than the frame loop, so feet heights and pin points are kept between frames in `UnprojectCache` (owned by `AppRuntimeServices`), keyed by everything they are worked out from (the screen point, the plane, the camera, the lens, the frame size, the stage plane and the raising zones' outlines and heights); a frame asking what the previous one did unprojects nothing, and an entry no frame asked for in the last two is let go. The lift then eases toward the zone of the pinned position as for any marker. The lift reaches the outputs through `Marker.set_lift` / `Marker.sent_pos` (see [outputs](outputs.md#zone-lift-markersent_pos)).

## Overlay rendering (`runtime/services_marker_visuals.py`)
`_populate_zone_overlay`:
- `state.show_zones = bool(tz.show_overlay)` – rendering is driven by `show_overlay` alone. A zone that is not used (`zone_in_use`) is left out.
- Engine occupancy (`is_occupied`) is only read when `tz.enabled` and `tz.highlight_occupied` are both true, and only a zone that sends OSC has any; otherwise every polygon renders unoccupied. A polygon is drawn as its fill and outline.
- Each polygon carries its height above the stage plane: the zone's `z_offset` with `zone_heights` on, else 0; `_zone_outlines` projects it at `zone_z_offset` plus that height.
- A zone with a height above 0 also draws its outline on the stage plane and a dotted line up each corner, under its fill. Each line is cut where `geometry.hidden_by_zone` finds the zone, as a solid from the stage plane to its height, between the line and the camera; a cut-off stretch is drawn at a much lower alpha. The runs are worked out per chord midpoint (24 chords per line, lens or not) and kept in an `lru_cache` keyed by the outline, both heights, the camera, the lens and the frame size, so an occupancy change repaints without redoing them. The Camera view draws the same lines with the JS twin `OpenFollow.hiddenByZone` (`polygon-plan.js`); a parity test holds the two to the same answers.
- `overlay_draw_zones.ZoneCache` keeps every zone as one picture and the renderer paints it into each HUD picture (on the GL display it goes up as its own [layer](hud.md#the-gl-display)), at most once per display refresh, with no projection on a cache hit. The picture's size comes from the ink extents of the zones drawn on a recording surface at the screen's device scale, so a miter tip at an acute corner is never cut off; where lens distortion throws an outline too far out for cairo to measure, the picture is the whole frame. It is let go while no zone is drawn, and drawn again only when a zone's vertices, colour, occupancy or height (its `z_offset`, 0 with `zone_heights` off), the grid z offset (the stage plane), the camera, the lens, the frame size or the device scale change. Anything a zone is drawn from and missing from that key freezes on screen: a new projection input (in `project()` or `_zone_outlines`) must be added to the key and to the redraw test's cases in the same change. The zones carry no text, so the screen's font options are not part of the key.

## Zone Editor (`partials/zone_editor.tpl`)
The top-down plan is the shared `static/js/polygon-plan.js` (`PolygonPlan`: the fitted view and its transforms, the main grid, live markers, dragging the selected polygon's corners with the view held still, and a press on one of its edges adding a corner and holding it); the editor keeps its zones, selection, details panel and saving. A Top-down / Camera switch (remembered per browser) swaps in the camera picture (`static/js/picture-view.js`, the snapshot with an SVG in picture pixels). **+ New Zone** posts a triangle at once: in the middle of the camera picture on the stage plane in the Camera view, else in the middle of the grid.

The Camera view:
- **Projection in the browser.** `GET /api/zones` carries the saved camera (pose, horizontal FOV, lens `k1`, `k2` and centre). `static/js/camera-model.js` maps stage points to picture points and back with the maths of `scene/solver.py`; `tests/test_camera_model_js.py` pins the two together. A drag, an arrow step and the outline need no round trip. Zones are drawn on the stage plane (the main grid's `z_offset`).
- **Corners.** `static/js/picture-polygon.js` (`PicturePolygon`) handles the chosen zone's corners as the Setup Wizard handles its points, with pins and loupe from `PictureView` (`pin`, `showLoupe`, sized in CSS pixels via `cssScale`). The wizard keeps its own copy. As in the wizard, the loupe stays on the chosen corner (by click, Tab or arrow, or during a drag) until nothing is chosen. A corner the camera does not see gets no pin or loupe, and Tab skips it.
- **Drags.** One pointer at a time, main button only. Esc, a mouse right click, **Delete zone**, leaving full screen or switching to Top-down puts the corner back and saves nothing. A touch or pen long press keeps its drag. A cancel or lost capture keeps the corner where it is and saves it. Delete waits for the drag to end.
- **Saves.** A corner saves when its drag ends, a corner is added or deleted, the picture loses focus, or 400 ms after the last arrow step. Corner saves, zone deletes and the details panel's Save, Duplicate and Test send go through one queue, one at a time in the order asked. Each finds its zone's index when it is sent, so a zone deleted meanwhile drops its writes, and a delete takes the zone off the page's list before any later write is sent. A corner save asked while its zone's is still queued joins it. A write with no answer is given up after 10 s. The server validates as for any save.
- **Poll.** The 1 s poll leaves the zones alone while a corner is held, a key edit or a write is pending, or a local edit came after it was asked.
- **Known limit.** The station addresses zones by index, so while edits keep the poll held, a zone deleted from another browser, or a delete that failed or timed out but still landed, can leave the page's list stale, and a later queued write can reach another zone. Closing it needs stable zone ids on the station.
- **Full screen** moves the picture into a shell on `<body>`, since a section's `backdrop-filter` would hold a fixed child inside it.
- **Zone heights.** With the experimental `zone_heights` feature on, each zone is drawn and its corners picked on the stage plane plus its `z_offset`, and the drag readout gives Z as well. A raised zone also shows its floor outline and corner lines, as on the Operator Screen; they take no pointer events.

The details panel's Basic tab has the two uses as ticks under one **Zone** group (the height one gated on `zone_heights`); the OSC Settings tab holds the destination, Trigger Source, Triggered By and the four addresses. The faults the station reports for the selected zone are chips above the tabs and a `field-warn-msg` line under each field to fix (`syncFaults`, on render and every poll); they never gate Save. A blur check's own message on that field replaces the line until the field is checked again. The canvas and the Camera view append the first fault (red label) or the usage (grey label) to the zone's name.

The Basic tab carries the zone height fields in a row gated on `zone_heights` (`data-feature`), so they hide with the feature off and keep their values. A height field the operator did not touch is left out of a save (`data-shown`); every refresh of the selected zone resets that to what the station holds, so a value typed back after a save is saved again.

## Web API (`web/routes.py`)
- `GET /api/zones` / `POST /api/zones` / `PUT /api/zones/<index>` / `DELETE /api/zones/<index>` – CRUD for the zones list. Each listed zone carries `faults` (`text` for the label and chip, `field`, `message` for the line under it, in the order to fix them) and `usage` (`"Not used"`, `"OSC off"` while Trigger Zones is off for a zone sending OSC, else `""`). The GET also carries the main grid (with `z_offset`), the saved camera and lens (`camera`) and the live marker positions for the editors. Every zone has an `id` (`TriggerZonesConfig` gives one, detection masks work the same); a request that carries `?id=` means that zone wherever it is by now, and answers 404 once it is gone. The editors always send it: a zone's place changes when another browser deletes one before it. `/api/zones/<index>/duplicate` deep-copies every other field of the zone. The zone height fields are validated on blur through `FIELD_RULES["zone"]`; `z_offset` is a length (`_SECTION_LENGTH_FIELDS["zone"]`), typed in feet and inches on an imperial station and sent in metres
- `GET/POST /api/config/trigger_zones` – section-level config
- `_load_json_body()` returns `Any`; callers must also `isinstance(data, dict)` check and 400 on non-object bodies.

## Keybinds
- `key_toggle_zones` (default `z`) – flips `trigger_zones.show_overlay`
- `btn_toggle_zones` (unbound by default) – gamepad equivalent; both write only `trigger_zones.show_overlay` to `config.toml` (`save_config_fields`)
