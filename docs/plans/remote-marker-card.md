# Plan: a remote marker's move speed and profile on its card

The marker catalog beacon carries, for each marker the sending station controls,
the move speed its card shows, the station's minimum and maximum speed, and the
marker's prediction profile. A station that only views that marker draws its
card like the controlling station does, at the viewer card's 60 % opacity.
Built on the prediction profiles branch.

## Decisions

| Topic | Decision |
|---|---|
| Wire | One new beacon key, `control_values`: `{"<id>": {"speed": 1.2, "min": 0.1, "max": 3.0, "profile": "fast"}}`, only for ids in the same beacon's `controlled_ids`. Speeds rounded to 3 decimals. Nothing removed or renamed; older stations ignore the key. |
| Speed sent | The speed the controlling card shows: the controller's effective speed when a pad drives the marker, else the marker's move speed. |
| Profile sent | The effective profile: `off` while the Output prediction feature is off. |
| Validation | Per marker, all four fields or none: each speed a real number (`bool` refused), finite, `0 ≤ v ≤ 1000`; `min < max`; profile exactly one of the four names. A key that is not a decimal id, or an id not in the sender's `controlled_ids`, is ignored. A bad entry drops that marker only. |
| Size budget | `_fit_envelope` counts the values. Trimming order: viewer ids while they outnumber the controlled ids (as today), then values, then controlled ids, then the station name. Controlled ids feed the conflict check, so they outlast the display-only values. |
| Who decides the card | `control_conflicts.remote_control_values`, at each runtime-stats publish (4 Hz) beside `find_control_conflicts`, from one `get_peer_selections()` read: a marker exactly one peer controls, this station does not, with valid values. A peer silent for 15 s is already pruned (`PEER_TIMEOUT`). |
| Card | `MarkerOverlayData.speed_range` (`(min, max)` or `None`). A viewer card with values shows their speed and profile (Off left out) and draws the bar from `speed_range`; the existing group alpha keeps it at 60 %. |
| Immediate beacon | A housekeeping check (10 Hz, GTK thread) hands the sync the current values (`set_control_values`, one slot, latest wins). A change, controlled set included, queues a selection beacon: an entry-less `delta`, at most one per `DELTA_DEBOUNCE`, never pushed back by later changes, so a held bumper cannot starve it. Covers keys, bumpers, OSC, API and web saves without hooking each writer. |

## Work items

- [ ] `sync.py`: `ControlValues`, `control_values` in `_build_beacon` / `_fit_envelope`, `PeerSelection.control_values`, `_coerce_control_values`, `set_control_values` + selection beacon in the send loop.
- [ ] `control_conflicts.remote_control_values`.
- [ ] Sender: `services_marker_visuals.control_values(app)` sharing the card's speed expression; housekeeping check `publish_control_values`.
- [ ] Receiver: `services.publish_runtime_stats` keeps the remote values; `build_marker_visual_state(remote_values=...)` fills speed, profile and `speed_range`.
- [ ] `draw_marker_card` draws the bar for a viewer card with `speed_range`.
- [ ] Tests: wire round trip; every malformed case (wrong type, `bool`, `None`, `"abc"`, negative, over the cap, NaN / inf, `min >= max`, unknown profile, missing field, bad key, id not controlled); a beacon without the key; every fallback (no values, peer silent 15 s, two peers, this station controls it); size budget trimming order; immediate beacon on a change and its throttle; card build; card draw with and without a bar.
- [ ] Docs: `hud.md`, `outputs.md` (profiles paragraph), `web.md` or `network.md` where the beacon is described, help `marker-control-visibility.md`.
