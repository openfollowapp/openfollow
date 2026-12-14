# Plan: keep each Setup Wizard calibration in the Media Gallery

Each time the Setup Wizard's **Save and finish** succeeds, the picture the
operator calibrated on is stored as a new Media Gallery image, and the camera
and grid the wizard just saved are written beside it. The station keeps a
record of every calibration, picture and numbers together, ready to be played
back through the Media Gallery source. **The UI does not change**: no new
control, message or step in the wizard or the gallery.

## Decisions

| Question | Decision |
|---|---|
| Which picture | The wizard's own snapshot, the one the points were pinned on (the browser holds it and uploads it after the saves succeeded), not a fresh frame at finish time |
| Which settings | The saved `[camera]` and `[grid]` sections in `config.toml` form, read back from the config after the save, like the bundled `stage_default.toml` / `concert_default.toml` / `festival_default.toml` |
| Gallery full | Delete the **oldest wizard entry** (an item with a calibration file beside it), never an upload or capture, and store the new one. With no wizard entry to replace, or on any other failure (no snapshot, unreadable picture, write error): skip, log a warning, the wizard finishes as before |
| Video source is the Media Gallery | Skip: no copy of a gallery picture is stored |

The wizard's own save (grid, camera, floor height) is never affected: the
gallery entry is written only after it succeeded, and its failure never keeps
the operator from leaving the wizard.

## Storage

- A wizard entry is an ordinary user image `<id>.jpg` with its thumbnail
  `<id>.thumb.jpg`, plus `<id>.toml` beside it. The `.toml` is what marks an
  entry as the wizard's; nothing else is recorded.
- `<id>.toml`: a one-line header comment (`# The camera and grid the Setup
  Wizard saved with the picture of the same name.`), then `[camera]` and `[grid]` exactly as
  `save_config` writes those sections, so the file loads with the config's own
  reader and `apply_section_data` turns it back into the same camera and grid.
- `_USER_FILE_RE` stays `jpg|webm`: the `.toml` is never listed, never a
  gallery item, never downloadable through `/download/<id>`.
- The `.toml` bytes are not counted against `MAX_TOTAL_BYTES` (a few kB);
  the image is, as for every capture.
- Write order, under `_store_lock`: capacity check (with eviction), `.toml`
  (atomic `.part` + `os.replace`), then the image. A listed wizard image
  therefore always has its settings; a failed image write removes the `.toml`.
- `media_store.delete()` also removes `<id>.toml`, so deleting a wizard entry
  in the gallery leaves nothing behind.
- The gallery directory stays device-local: nothing here is exported, pushed
  or broadcast.

## Trust boundary

The uploaded body comes from a browser, so it is untrusted even though it is
the station's own snapshot. It is checked for the JPEG magic bytes and the
`MAX_IMAGE_UPLOAD_BYTES` cap, then **re-encoded** through `_render_jpeg`
(the `save_uploaded_image` path: a JPEG round-trip that drops trailing or
polyglot data), never stored verbatim. Snapshots are within the source limits
(at most 1920 px on the long side), so the round-trip does not downscale them.

`calibration_source` in the `[camera]` section is `_shown_source_text`, the
input name and its credential-free label; the sidecar adds no URL of its own.

## Flow

1. `applyAndFinish` (`web/templates/wizard.tpl`) saves grid, camera and floor
   height as today.
2. On success, before the redirect, it reads the current snapshot blob
   (`snapshotUrl`) and posts it as `image/jpeg` to
   `POST /api/wizard/gallery-snapshot`, with the `calibration_time` the
   camera was just saved with.
3. The redirect waits for that answer, capped by a short timeout (a few
   seconds), and happens whatever the answer is. Nothing is shown. `keepalive`
   cannot carry a full-size JPEG, so the request is awaited, not fired and
   forgotten.
4. The route:
   - answers a missing, empty, oversized or non-JPEG body, or a missing
     `calibration_time`, with **400** JSON, never 500 (wizard API rule);
   - with `video_source_type` the Media Gallery: logs at info, answers
     `{"saved": false, "reason": "gallery_source"}`;
   - when the saved camera's `calibration_time` is no longer the one sent
     (another browser or a peer saved a camera since): logs at info, answers
     `{"saved": false, "reason": "superseded"}`;
   - reads the saved `camera` and `grid` sections from the config on disk
     under `_config_write_lock`, so the sidecar holds what was saved, after
     normalisation;
   - calls `media_store.save_wizard_snapshot(jpeg, settings_toml)`;
   - answers `{"saved": true, "media_id": ...}`, or on `MediaStoreError`
     logs a warning and answers `{"saved": false, "error": <message>}`.

## Eviction

In `save_wizard_snapshot`, under `_store_lock`: when the capacity check
refuses, replace the oldest wizard entries (oldest image mtime among user
images with a `.toml`) until the new one fits. When even replacing all of
them would not make room, replace none and the `MediaStoreError` stands. The
replaced entries are deleted only after the new one is written, so a refused
or failed snapshot never costs an earlier calibration. The Media Gallery's
selection (`testpattern_selected_media`) is never replaced: it is read when
the room is planned and again under the config write lock before anything
is deleted, the lock every writer of the selection holds; when the room
cannot be freed after all, the new entry is deleted again and refused, so the
gallery stays within its caps. An
entry a gallery request deleted meanwhile counts as freed. Uploads and plain captures
are never deleted. The bundled defaults (Stage, Concert, Festival, Grey) are
never candidates: they and their `.toml` live in the package's
`video/inputs/assets/`, not in the gallery directory; candidates come only
from `_stat_user_files` (16-hex ids in the gallery directory); and eviction
goes through `delete()`, which refuses every read-only id. `_new_user_id`
avoids an id whose `.toml` is left from an interrupted save.

A second press of Save and finish while a save is under way does nothing,
so the picture is never kept twice.

## Tasks

- [x] Issue from `.github/ISSUE_TEMPLATE/`:
  `feat(wizard): keep each calibration snapshot and its settings in the media gallery`, label `enhancement`
- [x] `video/media_store.py`: `save_wizard_snapshot(jpeg, settings_toml)` with
  re-encode, sidecar write order and eviction; `delete()` removes the `.toml`
- [x] Serialise `[camera]` and `[grid]` with the same code `save_config` uses
  (no second serialiser), header comment as above
- [x] `web/routes.py`: `POST /api/wizard/gallery-snapshot` as in Flow step 4
- [x] `wizard.tpl` `applyAndFinish`: upload after the saves, capped wait, redirect regardless
- [x] Tests, `tests/test_media_store.py`:
  - [x] sidecar written, entry listed once, `.toml` never listed or downloadable
  - [x] `delete()` removes image, thumbnail and `.toml`
  - [x] full gallery (`MAX_ITEMS` and `MAX_TOTAL_BYTES` monkeypatched small):
    oldest wizard entry evicted, newest kept; uploads and captures untouched
  - [x] full gallery: every bundled default and its `.toml` still resolves
    and exists afterwards, also with a `<id>.toml`-shaped file placed beside
    a default asset
  - [x] full gallery with no wizard entry: `MediaStoreError`, nothing written
  - [x] image write failure removes the `.toml`
  - [x] non-JPEG and oversized input refused before any write
- [x] Tests, route (`tests/test_web_server.py`, beside the gallery route tests):
  - [x] valid JPEG: item stored, sidecar loads and `apply_section_data` gives
    back the saved camera and grid
  - [x] Media Gallery source: skipped, nothing written
  - [x] parametrized 400s: no body, empty, not JPEG, oversized, wrong content type
  - [x] store failure answers JSON with `saved: false`, no 500, config untouched
- [x] Tests, wizard script (`tests/_wizard_js.py` harness): the upload is sent
  only after a successful camera save, the redirect follows a failed or
  timed-out upload, a refused camera save sends no upload
- [x] Docs: `docs/architecture/video.md` (Media Gallery: wizard entries and
  their `.toml`), `docs/architecture/web.md` (wizard Save and finish),
  help drawer `openfollow/web/help/wizard-review.md` (one sentence: Save and
  finish also keeps the picture and its settings in the Media Gallery)
- [ ] `make ci-remote` green, `/code-review` until no major finding, PR from the template

## Out of scope

- Any UI: a badge for wizard entries, a "load this calibration" action, a
  setting to turn the feature off. The `.toml` makes all of them possible later.
- Writing a sidecar for uploads or captures.
- Video source settings in the sidecar.
