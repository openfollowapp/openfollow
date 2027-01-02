# Project Structure

```
openfollow/              # Single unified package
├── __init__.py          # Exports OpenFollowApp
├── main.py              # CLI entry point
├── app.py               # Main application class + event loop
├── configuration.py     # Config model, TOML I/O, hot-reload logic
├── config_restore.py    # Lists and reads back the station's own settings backups for a web restore
├── restore_hold.py      # What a restore holds until its restart: no write lands over a restored part
├── services.py          # Runtime service orchestration
├── system_stats.py      # Runtime system stats collector
├── runtime_metrics.py   # Frame metrics
├── net_utils.py         # Local IP/network helpers
├── auto_interface.py    # The interface an Automatic station interface stays on
├── packet_chunking.py   # MTU-budgeted datagram split shared by every output
├── paths/               # Paths (the experimental `paths` feature)
│   ├── geometry.py      # A path's curve: straight runs, rounded corners
│   ├── network.py       # Junctions between active paths, walking a locked marker
│   └── engine.py        # Locked markers: pull, slide, switch, record
├── picture_area.py      # Where the video's picture sits on the Operator Screen (overlay, mouse and control frame read it)
├── lens_model.py        # The division lens model's validity rule and pull-back (stdlib-only; config, web and solver read it)
├── kiosk_display.py     # What the kiosk session fell back to without a usable display
├── marker_limits.py     # Highest marker id and furthest position a marker may have (config, web, OSC and catalog read it)
├── keyboard_layout.py   # Kiosk session keyboard layout resolver (stdlib-only; also the .deb helper)
├── first_start.py       # What a new image does behind the splash on its first start
├── button_names.py      # Gamepad button names and symbols per pad family (stdlib-only; HUD and web read it)
├── send_health.py       # Whether each sender's datagrams are leaving; refused-send status rows
├── runtime/clock_sync.py # The station clock's source: NTP, a browser or another station
├── diagnostics_archive.py # Logs, settings copies and bundles kept across restarts, and the ZIP that hands them over
├── runtime/auto_diagnostics.py # Bundles the station takes by itself on a fault and at a stop
├── runtime/free_memory.py # Returns freed memory to the system after a closed video pipeline or a bundle
├── retry_backoff.py     # 2 s doubling to 60 s retry for failed network opens and rebinds
├── window.py            # GTK native sink window wrapper
├── recording/           # Video recording: the branch on the record tee, the session, its folders and marker track
├── psn/                 # PSN protocol subpackage
│   ├── clock.py         # Shared microsecond time base (headers + trackers)
│   ├── marker.py       # Marker state
│   ├── server.py        # PSN sender
│   └── receiver.py      # PSN listener
├── scene/               # Camera model + calibration math
│   ├── camera.py
│   ├── solver.py        # Projection, homography, DLT camera solve + the division-model overlay warp about the lens centre, both ways
│   ├── calibration_points.py # The Setup Wizard's camera solve from known and triangulated marks
│   ├── lens_fit.py      # k1 / k2 from traced straight lines (the Setup Wizard's Lens step)
│   ├── opencv_lens.py   # An OpenCV calibration file read and the lens model fitted to it
│   ├── edge_snap.py     # Snap a traced line's points onto a brightness edge
│   └── edge_chains.py   # Edge suggestions: line-like edges found in a scaled snapshot
├── video/               # Video pipeline + overlay
│   ├── receiver.py      # Generic GStreamer orchestrator
│   ├── overlay.py       # Cairo HUD renderer
│   ├── hud_render.py    # HUD drawn on its own thread, paced by the display
│   ├── gl_display.py    # GL Operator Screen: video and HUD in one GL area, the checks it runs behind
│   ├── gl_cadence.py    # When GL video frames meet the refresh, and what that did to them
│   ├── detection.py     # Optional person detection
│   ├── tracking.py      # ByteTrack tracker (Kalman + two-stage association)
│   ├── media_store.py   # Media Gallery library (images/clips, storage, validation)
│   ├── connection_status.py
│   └── inputs/          # Pluggable input protocols (ndi/srt/rtsp/rtp/picam/testpattern)
├── input/               # Keyboard/gamepad/OSC input handling
│   ├── keyboard.py
│   ├── gamepad.py
│   ├── osc.py
│   └── input_manager.py
└── web/                 # Bottle web UI + APIs + peer discovery
    ├── server.py
    ├── routes.py
    ├── discovery.py
    ├── peer_auth.py     # HMAC-signed peer request auth (no PIN on the wire)
    ├── lens_calibrations.py # Lens calibrations saved on this station, one JSON file each
    ├── static/js/       # polygon-plan.js (top-down plan), picture-view.js (camera picture), camera-model.js (projection), picture-polygon.js (corners on the picture), ...
    └── templates/
```

## Quick Reference

**Run:** `poetry run openfollow`

**Imports:**
```python
from openfollow.psn import Marker, PsnServer, PsnReceiver
from openfollow.configuration import load_config, AppConfig
from openfollow.services import AppRuntimeServices
```

**Common changes:**
- Overlay/HUD rendering → `video/overlay.py`
- Config → `configuration.py`, `config.toml`
- PSN protocol → `psn/server.py`, `psn/receiver.py`, the viewer stream `psn/viewer.py`
- Web API → `web/routes.py`
- Camera/calibration → `scene/camera.py`, `scene/solver.py`, `scene/calibration_points.py` (calibration is the web `/wizard`)
- Paths → `paths/`, `runtime/paths_runtime.py`, `osc/paths.py`, `runtime/overlay_draw_paths.py`

**Coordinates (PSN):** X=stage left, Y=upstage, Z=up

**Code quality:** PEP8 enforced via `ruff check` (line-length=120; bundles bugbear/isort/pyupgrade/comprehensions); style locked by `ruff format` (`make format` to apply, `ruff format --check` gates `make ci`)
