# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Marker and overlay state helpers for runtime services."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any

import numpy.typing as npt

from openfollow import kiosk_display, platform_support
from openfollow.button_names import name_style
from openfollow.configuration import (
    MOUSE3D_AXES,
    MOUSE3D_BUTTON_FIELDS,
    PREDICTION_OFF,
    GridConfig,
    effective_lens,
    feature_on,
    is_simple_mode,
)
from openfollow.input.parking import is_parked
from openfollow.input.touch_remote import STATUS_FLAG as REMOTE_FLAG
from openfollow.input.touch_remote import status_row as remote_row
from openfollow.marker_catalog.control_conflicts import ControlConflict
from openfollow.marker_catalog.sync import ControlValues
from openfollow.network.validate import is_link_local
from openfollow.palette import AUTO_PICK_ORDER as _PALETTE_AUTO_PICK_ORDER
from openfollow.runtime.latency_warning import HEADLINE as LATENCY_WARNING_HEADLINE
from openfollow.runtime.latency_warning import INFO as LATENCY_WARNING_INFO
from openfollow.runtime.latency_warning import MESSAGE as LATENCY_WARNING_MESSAGE
from openfollow.runtime.latency_warning import card_showing as latency_card_showing
from openfollow.runtime.marker_prediction import note_stick, prediction_offset, turn_at_reversal
from openfollow.runtime.marker_smoothing import land_sent_point, smoothed_sent_point
from openfollow.runtime.marker_velocity import MarkerVelocityState, estimate_marker_velocity
from openfollow.runtime.overlay_draw_style import STATUS_LEVELS, status_level
from openfollow.runtime.overlay_state import (
    MarkerOverlayData,
    OperatorMessageView,
    OverlayState,
    VirtualFaderDisplayData,
)
from openfollow.runtime.paths_runtime import RECORDING_FLAG, recording_row
from openfollow.runtime.services_detection_pin import is_assist_controlled
from openfollow.runtime.state_maps import get_or_create, prune_to_keep
from openfollow.runtime.still_image import RECOVERED_FLAG, settings_keys
from openfollow.station_fqdn import web_ui_host
from openfollow.units import UnitSystem
from openfollow.video.failure import SourceKind, VideoFailure, failure_action, failure_chip, failure_sentence
from openfollow.video.source_limits import limits_row
from openfollow.zones.faults import zone_in_use


def _receiver_kind(video_receiver: Any) -> SourceKind:
    """The active input's source kind, tolerant of a boot-window receiver."""
    kind = getattr(video_receiver, "source_kind", None)
    return kind if isinstance(kind, SourceKind) else SourceKind.REMOTE


def _port_suffix(port: int) -> str:
    """``":8080"``, or ``""`` for port 80.

    80 is the HTTP default and implicit in a typed URL, so showing it is noise
    - but on a fallback bind the port is load-bearing and must be displayed.
    """
    return "" if port == 80 else f":{port}"


# Same pattern ``GridConfig.__post_init__`` enforces. Duplicated here rather
# than imported from configuration.py so this module doesn't reach into the
# dataclass module's private helpers – the pattern itself is the contract.
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

# A shorter lead would draw a second crosshair over the marker itself.
_SENT_GHOST_MIN_M = 0.01

# Single source of truth for sync_grid_config fallbacks. Instantiated once at
# module load so shim objects / in-place mutations that skip
# ``GridConfig.__post_init__`` still fall back to whatever the dataclass
# currently declares – no silent desync if GridConfig defaults change later.
_GRID_DEFAULTS = GridConfig()

# One status row for all the markers this station and another one both control.
CONTROL_CONFLICT_ROW = "Control conflict: Marker {marker}"
CONTROL_CONFLICT_NAMED_ROW = "Control conflict: Marker {marker} ({name})"
CONTROL_CONFLICT_LIST_ROW = "Control conflict: Markers {markers}"
# Characters of an id list row that fit one line of the badge in its bold UI font; more ids end in "…".
CONTROL_CONFLICT_ROW_MAX_CHARS = 42


def _soft_int(value: Any, default: int, *, lo: int | None = None) -> int:
    """Coerce to int, clamp to at least ``lo`` if given; fall back to ``default``.

    Two-stage behaviour:

    1. Convert ``value`` to ``int`` via ``int(value)``, which truncates
       toward zero for floats (e.g. ``int(1.9) == 1``, ``int(-1.9) == -1``).
       Bad input (``bool``, ``TypeError``/``ValueError``/``OverflowError``)
       falls back to ``default`` unclamped.
    2. If ``lo`` is given, the converted result is then lower-bounded:
       ``out = max(lo, out)``. This is a one-sided clamp – there is no
       upper bound. The ``default`` fallback path skips this step.

    Mirrors ``configuration._coerce_int`` for the shim path:

    - Rejects ``bool`` explicitly. ``bool`` is an ``int`` subclass in Python,
      so a shim object that smuggles ``thickness=True`` past
      ``GridConfig.__post_init__`` would otherwise silently coerce to ``1``
      instead of falling back to the dataclass default.
    - Catches ``OverflowError`` because ``int(float('inf'))`` raises overflow
      rather than ``ValueError``, and shim objects can carry non-finite floats.

    Duplicated rather than imported from configuration.py so this module
    keeps its local "pattern is the contract" independence – see the same
    note on ``_soft_float`` / ``_soft_bool`` above.
    """
    if isinstance(value, bool):
        return default
    try:
        out = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    # pragma: no branch – every current caller passes ``lo=1``; the
    # signature keeps ``lo`` optional for symmetry with the
    # configuration-module helper, so the False arm is structurally
    # reachable but unused at every present call site.
    if lo is not None:  # pragma: no branch
        out = max(lo, out)
    return out


def _soft_float(value: Any, default: float, *, lo: float | None = None) -> float:
    """Coerce to float, floor-clamp to ``lo`` if given; fall back to ``default``.

    Belt-and-suspenders for the overlay update path. ``GridConfig.__post_init__``
    normalises first; this only kicks in for shim objects or in-place mutations
    that skip the dataclass.

    Catches ``OverflowError`` alongside ``TypeError``/``ValueError`` –
    ``float(huge_int)`` raises overflow (TOML ints are arbitrary-precision
    Python ints), and the whole point of this helper is to never raise on
    the overlay update path.

    Also rejects non-finite results (``inf``/``-inf``/``nan``): ``float(value)``
    happily returns those, but ``draw_grid`` downstream does
    ``int(width / spacing)`` which then raises. Falling back to ``default``
    here keeps the "never raise on the overlay update path" guarantee even
    when a shim object smuggles ``inf``/``nan`` past the dataclass.
    """
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(out):
        return default
    if lo is not None and out < lo:
        return lo
    return out


# Mirror of ``_coerce_bool`` in configuration.py, duplicated so this module
# keeps its local "pattern is the contract" independence.
_TRUTHY_STRINGS = frozenset({"1", "true", "yes", "on"})
_FALSY_STRINGS = frozenset({"0", "false", "no", "off"})


def _soft_bool(value: Any, default: bool) -> bool:
    """Accept real bools or recognised string forms; fall back to ``default``.

    ``bool("false") is True`` – shim objects that skip
    ``GridConfig.__post_init__`` must not flip a disabled flag to enabled
    just because the operator wrote the word out.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUTHY_STRINGS:
            return True
        if lowered in _FALSY_STRINGS:
            return False
    return default


def _resolve_marker_color(app: Any, marker_id: int) -> str:
    """Resolve a marker's display color: catalog first, palette fallback.

    The fallback covers a transient race where a ``controlled_id``
    exists without a catalog entry yet (e.g. a peer's delete arrived
    a tick before our seed re-created it). Falls through to the
    canonical ``openfollow.palette.AUTO_PICK_ORDER`` since the
    user-editable palette field was removed – new-marker colour
    assignment happens in the web UI's catalog editor (first-unused
    pick over the same sequence).

    Lowercased to match catalog-stored colours (``_coerce_hex_color``
    in ``configuration.py`` normalizes everything written to the
    catalog) – without this, two consecutive calls returning the same
    semantic colour could differ in case depending on whether the
    catalog had the entry yet.
    """
    catalog = getattr(app, "_marker_catalog", None)
    if catalog is not None:
        entry = catalog.get(marker_id)
        if entry is not None:
            return str(entry.color)
    return _PALETTE_AUTO_PICK_ORDER[marker_id % len(_PALETTE_AUTO_PICK_ORDER)].lower()


def _resolve_marker_name(app: Any, marker_id: int) -> str:
    """Resolve a marker's display name from the catalog, or empty
    string if no entry. The HUD turns the empty string into a
    ``M<id>`` fallback label so the operator still sees *something*
    during the transient races covered by ``_resolve_marker_color``.
    """
    catalog = getattr(app, "_marker_catalog", None)
    if catalog is None:
        return ""
    entry = catalog.get(marker_id)
    if entry is None:
        return ""
    return str(entry.name)


def _control_conflict_row(app: Any, marker_ids: Sequence[int]) -> str:
    """The row for *marker_ids*, ascending: one marker with its catalog name, or the ids cut to fit."""
    if len(marker_ids) == 1:
        name = _resolve_marker_name(app, marker_ids[0]).strip()
        if name:
            return CONTROL_CONFLICT_NAMED_ROW.format(marker=marker_ids[0], name=name)
        return CONTROL_CONFLICT_ROW.format(marker=marker_ids[0])
    shown = [str(marker_ids[0])]
    for index, marker_id in enumerate(marker_ids[1:], start=2):
        tail = ", …" if index < len(marker_ids) else ""
        row = CONTROL_CONFLICT_LIST_ROW.format(markers=", ".join([*shown, str(marker_id)]) + tail)
        if len(row) > CONTROL_CONFLICT_ROW_MAX_CHARS:
            return CONTROL_CONFLICT_LIST_ROW.format(markers=", ".join(shown) + ", …")
        shown.append(str(marker_id))
    return CONTROL_CONFLICT_LIST_ROW.format(markers=", ".join(shown))


def sync_marker_config(state: OverlayState, cfg: Any) -> None:
    """Copy marker visual config fields into the overlay state."""
    tc = cfg.marker
    state.marker_style = tc.marker_style
    state.cone_base_diameter = tc.cone_base_diameter
    state.cone_top_diameter = tc.cone_top_diameter
    state.cone_thickness = int(tc.cone_thickness)
    state.cone_filled = tc.cone_filled
    state.cone_opacity = tc.cone_opacity
    state.cone_shaded = tc.cone_shaded
    state.show_ball = tc.ball_visible
    state.show_crosshair = tc.crosshair_visible
    state.crosshair_size = tc.crosshair_size
    state.crosshair_color = tc.crosshair_color
    state.crosshair_thickness = int(tc.crosshair_thickness)
    state.transparency = tc.transparency
    state.show_z_line = tc.z_line
    state.z_line_thickness = int(tc.z_line_thickness)
    state.show_ground_circle = tc.ground_circle
    state.ground_circle_size = tc.ground_circle_size
    state.ground_circle_filled = tc.ground_circle_filled
    state.z_display_from_stage = tc.z_display_from_stage
    state.min_speed = tc.min_speed
    state.max_speed = tc.max_speed


def sync_grid_config(state: OverlayState, cfg: Any) -> None:
    """Copy grid config fields into the overlay state."""
    g = cfg.grid
    # ``GridConfig.__post_init__`` is the primary line of defence and already
    # normalises every field here. These tolerant copies are belt-and-
    # suspenders for two cases the dataclass doesn't cover: (1) tests and
    # runtime shims that pass a ``SimpleNamespace`` / duck-typed object
    # instead of a real ``GridConfig`` (skipping ``__post_init__`` entirely),
    # and (2) code paths that mutate ``cfg.grid`` attributes in place without
    # calling ``__post_init__`` again. A raise on the overlay update path
    # would freeze the HUD, so fail soft to ``_GRID_DEFAULTS`` – that is a
    # live ``GridConfig()`` instance, so changing field defaults in the
    # dataclass automatically updates this fallback path.
    d = _GRID_DEFAULTS
    state.grid_config = (
        _soft_float(g.width, d.width, lo=0.1),
        _soft_float(g.depth, d.depth, lo=0.1),
        _soft_float(g.spacing, d.spacing, lo=0.1),
        _soft_float(g.x_offset, d.x_offset),
        _soft_float(g.y_offset, d.y_offset),
        _soft_float(g.z_offset, d.z_offset),
    )
    # getattr keeps the per-tick path safe if a shim/partial grid object
    # predates this field; a real GridConfig always carries it.
    state.grid_visible = _soft_bool(getattr(g, "visible", d.visible), d.visible)
    state.grid_color = g.color.lower() if isinstance(g.color, str) and _HEX_COLOR_RE.match(g.color) else d.color
    state.grid_thickness = _soft_int(g.thickness, d.thickness, lo=1)
    # ``_soft_float`` rejects non-finite (inf/nan) to ``default``; the
    # ``max/min`` then clamps any merely out-of-range valid float to
    # [0, 1]. Replaces an inline ``float()`` + clamp that silently
    # mapped ``inf → 1.0`` and let ``nan`` propagate into draw calls.
    state.grid_transparency = max(0.0, min(1.0, _soft_float(g.transparency, d.transparency)))
    state.show_origin = _soft_bool(g.origin_visible, d.origin_visible)
    # lo=0.1 matches ``GridConfig.__post_init__``'s clamp so the dataclass
    # and the shim fallback agree on the invariant (origin_length >= 0.1).
    state.origin_length = _soft_float(g.origin_length, d.origin_length, lo=0.1)
    state.origin_thickness = _soft_int(g.origin_thickness, d.origin_thickness, lo=1)


def sync_ui_config(state: OverlayState, cfg: Any) -> None:
    """Copy the UI display unit system into the overlay state.

    Called on the per-frame overlay update path, so flipping
    ``[ui] unit_system`` in config.toml live-reloads the HUD without a
    restart. Fails soft to metric: ``cfg`` may be a duck-typed shim with
    no ``ui`` section (tests, runtime stubs), and a bad value should
    degrade rather than freeze the draw pass. ``UiConfig`` already
    normalises the string, so the ``except`` only guards the shim path –
    which can also smuggle a non-string (an unhashable dict/list makes
    ``UnitSystem(raw)`` raise ``TypeError``, not ``ValueError``).
    """
    ui = getattr(cfg, "ui", None)
    raw = getattr(ui, "unit_system", "metric") if ui is not None else "metric"
    try:
        state.unit_system = UnitSystem(raw)
    except (ValueError, TypeError):
        state.unit_system = UnitSystem.METRIC


def _populate_media_overlay(app: Any, state: OverlayState) -> None:
    """The drive picker's rows and the export screen's lines, from the refresher and the shared export."""
    from openfollow.runtime import app_modes_media as media_modes
    from openfollow.runtime.diagnostics_export import status_lines

    state.media_picker_active = bool(getattr(app, "_media_picker_active", False))
    if state.media_picker_active:
        media, listed = media_modes.picker_rows(app)
        state.media_picker_title = app._media_picker_title
        state.media_picker_items = [m.label if m.writable else f"{m.label} ({m.reason})" for m in media]
        state.media_picker_enabled = [m.writable for m in media]
        state.media_picker_index = media_modes.picker_index(app, media)
        state.media_picker_empty = (
            "No USB storage device found. Plug one in." if listed else "Looking for USB storage devices"
        )
    else:
        state.media_picker_title = ""
        state.media_picker_items = []
        state.media_picker_enabled = []
        state.media_picker_index = -1
        state.media_picker_empty = ""
    export = media_modes.diagnostics_export(app)
    state.media_export_active = bool(getattr(app, "_media_export_active", False)) and export is not None
    state.media_export_lines = (
        status_lines(export.status()) if export is not None and state.media_export_active else ("", "", None)
    )


# Simple network mode's screens, by which picker is open: (title, subtitle).
_SIMPLE_NETWORK_TITLES = {
    "": ("Network", "The interface that carries this station's traffic."),
    "interface": ("Interface", "Every function moves to the one chosen."),
    "method": ("Configure IPv4", "How the interface gets its address."),
}


def _populate_pi_network_overlay(app: Any, state: OverlayState) -> None:
    """Snapshot the Network screens for draw-pass consumption."""
    target = state.pi_network
    target.screen_active = bool(getattr(app, "_pi_network_active", False))
    if target.screen_active:
        from openfollow.runtime.app_modes_network import build_pi_network_rows

        target.rows = build_pi_network_rows(app)
        target.selected_index = int(getattr(app, "_pi_network_index", 0))
        target.active_iface = str(getattr(app, "_pi_network_active_iface", ""))
        target.open_iface = str(getattr(app, "_pi_network_open_iface", ""))
        simple_title = _SIMPLE_NETWORK_TITLES.get(str(getattr(app, "_pi_network_picker", "") or ""))
        if is_simple_mode(getattr(app, "_config", None)) and simple_title:
            target.title, target.subtitle = simple_title
        elif target.open_iface:
            from openfollow.net_adapters import display_name

            labels = getattr(getattr(app, "_config", None), "interface_labels", None) or {}
            target.title = f"Network Interface: {display_name(target.open_iface, labels)}"
        target.banner = str(getattr(app, "_pi_network_banner", ""))
        target.banner_level = str(getattr(app, "_pi_network_banner_level", "") or "")
        target.busy = bool(getattr(app, "_pi_network_busy", False))
    target.field_edit_active = bool(getattr(app, "_pi_network_field_edit_active", False))
    if target.field_edit_active:
        from openfollow.runtime import ipv4_digit_grid

        # The row already names the field the way the operator reads it ("IP
        # Address"); the key behind it ("address") is an internal name and
        # titles badly.
        field_key = str(getattr(app, "_pi_network_field_name", ""))
        target.field_label = next(
            (str(row.get("label") or "") for row in target.rows if row.get("key") == field_key and row.get("label")),
            field_key.replace("_", " ").title(),
        )
        target.field_value = str(getattr(app, "_pi_network_field_value", ""))
        # The caret only tracks a digit slot once the d-pad has padded the
        # buffer; a freely typed value has no fixed slot-to-character mapping,
        # so it keeps the end-of-string caret a typist expects.
        target.field_caret_offset = (
            ipv4_digit_grid.caret_offset(int(getattr(app, "_pi_network_field_digit_index", 0)))
            if ipv4_digit_grid.is_grid_form(target.field_value)
            else -1
        )


def _populate_path_overlay(state: OverlayState, cfg: Any, app: Any) -> None:
    """Copy the paths to draw into the overlay state; nothing while paths are off or hidden."""
    engine = getattr(app, "_paths", None)
    state.show_paths = engine is not None and engine.enabled and bool(cfg.paths.show_paths)
    if engine is None or not state.show_paths:
        state.path_lines = []
        state.path_arrows = []
        return
    state.path_arrows = engine.switch_arrows()
    state.path_lines = [
        (d.curve, [(e.at, e.inside, e.releases) for e in d.ends], d.locked) for d in engine.drawings(cfg.paths)
    ]


def _populate_zone_overlay(state: OverlayState, cfg: Any, app: Any) -> None:
    """Copy zone polygons + occupancy into the overlay state."""
    tz = cfg.trigger_zones
    # ``enabled`` and ``show_overlay`` are independent UI toggles: the former
    # arms the trigger engine, the latter controls visualisation. The overlay
    # hotkey only flips ``show_overlay``, so gating rendering on ``enabled``
    # would make the hotkey a silent no-op whenever triggers are off.
    state.show_zones = bool(tz.show_overlay) and feature_on(cfg, "zones")
    state.zone_z_offset = float(cfg.grid.z_offset)
    if not state.show_zones:
        state.zone_polygons = []
        return

    occupied: set[int] = set()
    if tz.enabled and tz.highlight_occupied:
        zone_engine = getattr(app._runtime_services, "_zone_engine", None)
        if zone_engine is not None:
            occupied = {idx for idx, is_occupied, _count in zone_engine.get_zone_states() if is_occupied}

    heights = feature_on(cfg, "zone_heights")
    polygons: list[tuple[list[tuple[float, float]], str, bool, float]] = []
    for idx, zone in enumerate(tz.zones):
        if not zone_in_use(zone, heights_on=heights) or len(zone.vertices) < 3:
            continue
        # Vertices, marker.pos, and detection world coords all share the
        # PSN-absolute frame – no translation needed on any side of the
        # zone-membership comparison.
        verts_world = [(float(v[0]), float(v[1])) for v in zone.vertices]
        height = float(zone.z_offset) if heights else 0.0
        polygons.append((verts_world, zone.color, idx in occupied, height))
    state.zone_polygons = polygons


def build_initial_overlay_state(cfg: Any) -> OverlayState:
    """Create the initial disconnected overlay state from config."""
    state = OverlayState()
    sync_grid_config(state, cfg)
    sync_marker_config(state, cfg)
    sync_ui_config(state, cfg)

    state.video_connected = False
    state.source_label = ""
    state.reconnect_attempt = 0
    state.error_message = ""
    state.controller_connected = False
    state.keyboard_connected = False
    state.source_selection_active = False
    state.source_selection_title = "SELECT SOURCE"
    state.discovered_sources = []
    state.selected_source_index = 0
    state.settings_menu_active = False
    state.settings_items = []
    state.settings_items_enabled = []
    state.settings_items_disabled_reasons = []
    state.settings_selected_index = 0

    return state


def _effective_profiles(cfg: Any) -> dict[int, str]:
    # With the feature off every marker runs on Off.
    return cfg.marker_prediction_profiles if feature_on(cfg, "output_prediction") else {}


def _controlled_card_speed(app: Any, gamepad_speeds: Mapping[int, float], marker_id: int) -> float:
    """The speed a controlled marker's card shows: its pad's effective speed, else its move speed."""
    speed = gamepad_speeds.get(marker_id)
    return app.get_marker_move_speed(marker_id) if speed is None else speed


def control_values(app: Any) -> dict[int, ControlValues]:
    """What the catalog beacon tells viewing stations about each controlled marker, as its own card shows it."""
    cfg = app._config
    gamepad_speeds = app._input_manager.get_marker_gamepad_speeds() if app._input_manager is not None else {}
    profiles = _effective_profiles(cfg)
    return {
        marker_id: ControlValues(
            speed=float(_controlled_card_speed(app, gamepad_speeds, marker_id)),
            min_speed=float(cfg.marker.min_speed),
            max_speed=float(cfg.marker.max_speed),
            profile=profiles.get(marker_id, "off"),
        )
        for marker_id in app._controlled_ids
    }


def build_marker_visual_state(
    app: Any,
    *,
    system_stats: Any,
    person_detector: Any,
    cam_params_buffer: npt.NDArray[Any],
    dt: float,
    network_alerts: list[str] | None = None,
    control_conflicts: Sequence[ControlConflict] = (),
    remote_controllers: Mapping[int, str] | None = None,
    remote_values: Mapping[int, ControlValues] | None = None,
    latency_flash: float | None = None,
) -> OverlayState:
    """Build a new OverlayState for the renderer; it is never changed once handed over.

    ``remote_controllers`` maps each viewed marker exactly one peer controls to that
    peer's address: with remote input viewed, its card sits at the operator position that
    peer's viewer stream sends.

    ``dt`` is the real seconds elapsed since the previous animate frame - not
    the clamped motion step - because it divides a displacement into a rate for
    the velocity each controlled marker broadcasts.
    """
    controlled_set = set(app._controlled_ids)
    conflict_ids = sorted({conflict.marker_id for conflict in control_conflicts if conflict.this_station})
    marker_speeds = app._input_manager.get_marker_gamepad_speeds() if app._input_manager is not None else {}

    # Every controlled marker is broadcast on PSN, so every controlled marker
    # gets the outbound speed write - not only the ones this station also views
    # - and it happens every frame: the write is what stamps the marker's PSN
    # timestamp, so a still marker writes (0, 0, 0) rather than skipping. The
    # estimator state is pruned to the controlled set, so a marker that leaves
    # and returns restarts from its new position instead of a stale reference.
    velocity_states: dict[int, MarkerVelocityState] = app._marker_velocity_states
    prune_to_keep(velocity_states, controlled_set)
    # With the feature off every marker runs on Off: the real position, unpredicted and unsmoothed.
    chosen = _effective_profiles(app._config)
    profiles = {name: app._config.marker.prediction_profile(name) for name in set(chosen.values())}
    stick_moves = app._input_manager.take_stick_moves() if app._input_manager is not None else {}
    for marker_id in controlled_set:
        marker = app._server.get_marker(marker_id)
        if marker is None:
            continue
        vstate: MarkerVelocityState = get_or_create(velocity_states, marker_id, MarkerVelocityState)
        profile = profiles.get(chosen.get(marker_id, "off"), PREDICTION_OFF)
        # A zone's lift easing in moves the sent Z, so it is in the velocity; the prediction
        # is not, or it would feed back into the velocity it is built from.
        lx, ly, lz = marker.lifted_pos
        note_stick(vstate, (lx, ly), stick_moves.get(marker_id))
        velocity = estimate_marker_velocity(vstate, (lx, ly, lz), dt)
        jumped = turn_at_reversal(vstate, profile.reversal, profile.prediction_ms, dt)
        dx, dy = prediction_offset(vstate, profile.prediction_ms, dt, profile.return_ms)
        target = (lx + dx, ly + dy, lz)
        if jumped:
            land_sent_point(vstate, target, velocity)
        smoothed = smoothed_sent_point(vstate, target, profile.smoothing_ms, dt, velocity)
        # The viewer stream's operator position: the AI Assisted anchor, else the position itself.
        anchor = app._assist_manual.get(marker_id) if is_assist_controlled(app, marker_id) else None
        operator = None if anchor is None else anchor.pos
        if smoothed is None:
            marker.set_motion(velocity, (dx, dy), None, operator=operator)
        else:
            marker.set_motion(smoothed[1], (dx, dy), smoothed[0], operator=operator)

    # Fetch controller info once and build a reverse map so the per-marker
    # loop can stamp each marker card with its bound controller without an
    # O(n) scan per marker. ``controller_info`` is also used below for the
    # connected/unbound-list state stamps so the same call powers all three
    # consumers.
    controller_info: list[dict[str, Any]] = (
        app._input_manager.get_controller_info() if app._input_manager is not None else []
    )
    controller_by_marker: dict[int, tuple[int, bool]] = {
        info["marker_id"]: (
            int(info["controller_index"]),
            bool(info["connected"]),
        )
        for info in controller_info
        if info["marker_id"] is not None
    }
    # The card an Identify has lit this frame, if any.
    flash_marker = app._input_manager.identify_flash_marker() if app._input_manager is not None else None

    state = OverlayState(latency_flash=latency_flash)
    lock = getattr(app, "_surface_lock", None)
    if lock is not None and lock.locked:
        state.surface_locked = True
        state.surface_unlock_progress = lock.watch.progress

    # The actually-bound port from the running web server so the HUD reflects
    # reachability, not just configuration. Falls back to the configured port
    # when the server is not yet wired (early-startup snapshots, stubbed apps).
    web_server = getattr(app, "_web_server", None)
    web_port = web_server.display_port if web_server is not None else app._config.web_port

    power_warning = ""
    if system_stats is not None:
        stats = system_stats.update()
        power_warning = stats.power_warning
        state.cpu_percent = stats.cpu_percent
        state.ram_percent = stats.ram_percent
        state.temperature = stats.temperature
        ip = stats.ip_address
        if ip and ip != "N/A":
            base = ip + _port_suffix(web_port)
            # Append the iface name in parens so the operator on a
            # multi-homed host can tell at a glance which NIC the IP belongs
            # to (``"192.168.178.61 (eth0)"``). Empty iface (offline /
            # loopback fallback / IP not bound to any NIC) is left bare.
            state.ip_text = f"{base} ({stats.iface_name})" if stats.iface_name else base
        else:
            state.ip_text = ip
        state.ip_is_fallback = is_link_local(ip)

    state.network_alerts = list(network_alerts or ())

    # Carries the port for the same reason the IP row does: on a fallback bind
    # the UI is not on 80, and a name pointing at a dead port is worse than no
    # name at all.
    hostname = web_ui_host(app._config.station_fqdn)
    state.hostname_text = hostname + _port_suffix(web_port) if hostname else ""

    # The station name is the operator-set ``psn_system_name`` (the
    # same value the discovery beacon and PSN info packets advertise).
    # Bottom-left HUD + Settings card both surface it so a fleet of
    # near-identical Pis stays distinguishable at a glance.
    state.station_name = app._config.psn_system_name

    video_receiver = app._video_receiver
    status_marker = video_receiver.status_marker
    # Read the status fields as one consistent unit – separate property
    # reads could each catch a different _update generation and render a mixed
    # HUD line (e.g. connected=True with a stale reconnect error).
    status = status_marker.snapshot()
    state.video_source_type = app._config.video_source_type
    state.video_connected = status.is_connected
    state.source_label = video_receiver.source_name
    state.reconnect_attempt = status.reconnect_attempt
    state.error_message = status.error_message
    simple = is_simple_mode(app._config)
    # UNKNOWN contributes no sentence anywhere: it would sit beside the
    # element's own wording and contradict it.
    state.video_failure_action = (
        ""
        if status.failure is VideoFailure.NONE
        else failure_action(status.failure, kind=_receiver_kind(video_receiver), simple=simple)
    )
    state.video_failure_text = (
        ""
        if status.failure in (VideoFailure.NONE, VideoFailure.UNKNOWN)
        else failure_sentence(
            # The snapshot's name, not the live one: falling back to the source
            # picker clears the selection, and a live read would degrade the
            # sentence to "the video source" at the moment it matters most.
            status.failure,
            where=status.source_name,
            kind=_receiver_kind(video_receiver),
            simple=simple,
        )
    )
    state.video_still = bool(video_receiver.showing_last_frame)
    state.video_still_waiting = bool(video_receiver.awaiting_new_source)
    if state.video_still and not state.surface_locked:
        controller = app._config.controller
        state.video_still_keys = settings_keys(controller, name_style(controller.button_name_style))
    state.source_selection_active = video_receiver.source_selection_active
    state.discovered_sources = video_receiver.discovered_sources
    state.selected_source_index = video_receiver.selected_source_index
    state.source_selection_title = video_receiver.source_selection_title
    state.source_type_selection_active = app._source_type_selection_active
    state.available_source_types = list(app._available_source_types)
    state.selected_source_type_index = app._selected_source_type_index
    state.url_editor_active = app._url_editor_active
    if app._url_editor_active:
        state.url_editor_field_label = app._url_editor_field_label
        state.url_editor_value = app._url_editor_value
        state.url_editor_banner = app._url_editor_banner
    else:
        state.url_editor_field_label = ""
        state.url_editor_value = ""
        state.url_editor_banner = ""
    state.field_choice_active = app._field_choice_active
    if app._field_choice_active:
        state.field_choice_title = app._field_choice_field_label
        state.field_choice_items = list(app._field_choice_items)
        state.field_choice_selected_index = app._field_choice_selected_index
    else:
        state.field_choice_title = ""
        state.field_choice_items = []
        state.field_choice_selected_index = 0
    state.settings_menu_active = app._settings_menu_active
    if app._settings_menu_active:
        from openfollow.runtime.app_modes import build_settings_menu_items

        labels, enabled, reasons, submenu = build_settings_menu_items(app)
        state.settings_items = labels
        state.settings_items_enabled = enabled
        state.settings_items_disabled_reasons = reasons
        state.settings_items_submenu = submenu
        state.settings_selected_index = app._settings_menu_index
        state.settings_menu_banner = app._settings_menu_banner
        state.settings_menu_banner_action = app._settings_menu_banner_action
        if platform_support.warning_shown(app._config):
            state.settings_platform_warning = platform_support.current().title
        _populate_power_menu(app, state)
    else:
        state.settings_items = []
        state.settings_items_enabled = []
        state.settings_items_disabled_reasons = []
        state.settings_items_submenu = []
        state.settings_selected_index = 0
        state.settings_menu_banner = ""
        state.settings_menu_banner_action = ""

    state.about_active = getattr(app, "_about_active", False)
    _populate_media_overlay(app, state)

    _populate_pi_network_overlay(app, state)

    cfg = app._config
    # Marker-fader bus for the per-marker fader value shown on each card.
    # Same ``getattr`` boot / mid-restart guard as the fader-stack build
    # below; ``None`` → no marker-fader value on any card this frame.
    _runtime_services = getattr(app, "_runtime_services", None)
    _fader_bus = getattr(_runtime_services, "_virtual_faders", None) if _runtime_services is not None else None
    # A ghost marks where the outputs send a marker drawn elsewhere: assist mode's
    # AI-corrected output beside the operator-steered anchor, and, when shown, the
    # sent position. Built while iterating, appended after the loop.
    ghost_entries: list[MarkerOverlayData] = []
    show_sent = cfg.marker.predicted_position_visible
    view_input = cfg.marker.remote_input_visible
    view_output = cfg.marker.remote_output_visible
    remote_values = remote_values or {}
    for marker_id in app._viewer_ids:
        if marker_id in controlled_set:
            marker = app._server.get_marker(marker_id)
        elif view_input or view_output:
            marker = app._psn_receiver.get_marker(marker_id)
        else:
            continue
        if marker is None:
            continue

        # Per-marker fallback. ``marker_speeds`` is populated only for
        # markers that have a connected controller; everything else
        # (controlled markers without a pad, or with a stale stored
        # override) reads the per-marker value via the accessor so the
        # speed card stays consistent with what bumper / R / T edits
        # actually wrote.
        # A marker another station controls shows that station's values when it sent them, else its PSN speed.
        control = None
        if marker_id in controlled_set:
            speed = _controlled_card_speed(app, marker_speeds, marker_id)
            card_profile = chosen.get(marker_id, "")
            online = True
        else:
            control = remote_values.get(marker_id)
            if control is not None:
                speed = control.speed
                card_profile = "" if control.profile == "off" else control.profile
            else:
                vx, vy, vz = marker.speed
                speed = (vx * vx + vy * vy + vz * vz) ** 0.5
                card_profile = ""
            online = app._psn_receiver.is_marker_online(marker_id)

        color = _resolve_marker_color(app, marker_id)
        name = _resolve_marker_name(app, marker_id)
        ctrl_binding = controller_by_marker.get(marker_id)
        ctrl_idx = ctrl_binding[0] if ctrl_binding is not None else None
        ctrl_conn = ctrl_binding[1] if ctrl_binding is not None else False
        is_controlled = marker_id in controlled_set
        marker_fader = _fader_bus.marker_fader_value(marker_id) if _fader_bus is not None else None

        # Read the position tuple once so x/y/z come from a single locked
        # snapshot. The receiver thread can call ``apply_remote`` between separate
        # ``marker.pos`` accesses, which would tear X/Y/Z across two packets.
        px, py, pz = marker.pos
        # A zone's lift: the floor and Z are drawn where they are sent.
        lift = marker.lift

        # Prediction and smoothing; zero with both off or while not shown. A received marker has neither,
        # and its position can move between two reads.
        dx, dy, dz = (0.0, 0.0, 0.0)
        if show_sent and is_controlled:
            sx, sy, sz = marker.sent_pos
            dx, dy, dz = sx - px, sy - py, sz - pz - lift
        # Without its operator position a remote marker is drawn at its output, whatever is viewed.
        source = None
        if view_input and not is_controlled and remote_controllers is not None:
            source = remote_controllers.get(marker_id)
        remote = app._psn_receiver.viewer_positions(marker_id, source) if source else None
        if remote is not None:
            # Its one controller's operator position and output, both from one of that station's frames.
            px, py, pz = remote.operator
            lift = 0.0
            if view_output:
                sx, sy, sz = remote.output
                dx, dy, dz = sx - px, sy - py, sz - pz

        # An assist marker's card moves to its anchor; until it is seeded the two coincide.
        assist = is_assist_controlled(app, marker_id)
        if assist or math.hypot(dx, dy, dz) >= _SENT_GHOST_MIN_M:
            ghost_entries.append(
                MarkerOverlayData(
                    marker_id=marker_id,
                    x=px + dx,
                    y=py + dy,
                    z=pz + lift + dz,
                    lift=lift,
                    color=color,
                    radius=cfg.marker.ball_size,
                    speed=None,
                    online=True,
                    is_controlled=False,
                    name=name,
                    is_ghost=True,
                )
            )
        if assist:
            anchor = app._assist_manual.get(marker_id)
            if anchor is not None:
                px, py, pz = anchor.pos

        state.markers.append(
            MarkerOverlayData(
                marker_id=marker_id,
                x=px,
                y=py,
                z=pz + lift,
                lift=lift,
                color=color,
                radius=cfg.marker.ball_size,
                speed=speed,
                online=online,
                controller_idx=ctrl_idx,
                controller_connected=ctrl_conn,
                identify_flash=marker_id == flash_marker,
                is_controlled=is_controlled,
                parked=is_controlled and is_parked(app, marker_id),
                control_conflict=marker_id in conflict_ids,
                name=name,
                marker_fader=marker_fader,
                prediction_profile=card_profile,
                speed_range=(control.min_speed, control.max_speed) if control is not None else None,
            )
        )

    # Ghosts are scene-only: no card, filtered in the HUD loop.
    state.markers.extend(ghost_entries)

    cam_cfg = app._camera.to_config()
    cam_params_buffer[0] = cam_cfg.pos_x
    cam_params_buffer[1] = cam_cfg.pos_y
    cam_params_buffer[2] = cam_cfg.pos_z
    cam_params_buffer[3] = cam_cfg.pitch
    cam_params_buffer[4] = cam_cfg.yaw
    cam_params_buffer[5] = cam_cfg.roll
    cam_params_buffer[6] = cam_cfg.fov
    state.camera_params = cam_params_buffer.copy()
    state.video_shape = app._video_aspect
    # The lens lives on the app config (the Camera object is pinhole and doesn't
    # carry it); read it straight from the live config so edits hot-reload onto the HUD.
    state.lens_k1, state.lens_k2, state.lens_cx, state.lens_cy = effective_lens(cfg)

    state.selected_id = app._selected_id

    sync_marker_config(state, cfg)
    sync_grid_config(state, cfg)
    sync_ui_config(state, cfg)

    if person_detector is not None:
        # The still picture has nobody on it to box.
        state.detections = [] if state.video_still else person_detector.detections
        dc = cfg.detection
        state.detection_show_boxes = dc.show_boxes
        state.detection_show_labels = dc.show_labels
        state.detection_box_color = dc.box_color
        state.detection_box_thickness = dc.box_thickness
        # Highlight each box attached to a marker in that marker's colour so the
        # operator can see which detection is driving each followspot. Assist
        # drives every controlled marker, so several boxes can be attached.
        attached_colors: dict[int, str] = {}
        for st in app._detection_pin_states.values():
            if st.attached_track_id is not None and st.attached_marker_id is not None:
                attached_colors[st.attached_track_id] = _resolve_marker_color(app, st.attached_marker_id)
        state.detection_attached_colors = attached_colors

    if app._button_detection is not None:
        state.button_detection = app._button_detection.get_state()
    else:
        state.button_detection = None

    cc = cfg.controller
    # Marker next/prev cycling rotates the shared ``_selected_id``. With ≥2
    # controllers connected (gamepads + 3D mice, the unified slot space), the
    # InputManager suppresses the cycling action so operators don't fight over
    # the selection; mirror that by hiding the next/prev rows from the gamepad
    # and 3D mouse help so neither promises a no-op control. Read the same
    # predicate the action gate uses so the help and the action can't drift.
    state.marker_cycle_enabled = app._input_manager is None or app._input_manager.marker_cycle_active()
    # While paths are off their bindings do nothing, so help names none.
    paths_engine = getattr(app, "_paths", None)
    paths_on = paths_engine is not None and paths_engine.enabled
    prediction_on = feature_on(cfg, "output_prediction")
    state.button_name_style = name_style(cc.button_name_style)
    state.button_labels = {
        "reset": cc.btn_reset,
        "toggle_help": cc.btn_toggle_help,
        "toggle_zones": cc.btn_toggle_zones,
        "speed_down": cc.btn_speed_down,
        "speed_up": cc.btn_speed_up,
        "move_z_down": cc.btn_move_z_down,
        "move_z_up": cc.btn_move_z_up,
        "next_marker": cc.btn_next_marker,
        "prev_marker": cc.btn_prev_marker,
        "settings": cc.btn_settings,
        "menu_confirm": cc.btn_menu_confirm,
        "menu_cancel": cc.btn_menu_cancel,
        "move_xy_stick": cc.move_xy_stick,
        "pathfinder": cc.btn_pathfinder if paths_on else "",
        "toggle_paths": cc.btn_toggle_paths if paths_on else "",
        "prediction_up": cc.btn_prediction_up if prediction_on else "",
        "prediction_down": cc.btn_prediction_down if prediction_on else "",
    }
    state.keyboard_labels = {
        "move_layout": cc.key_move_layout,
        "move_z_up": cc.key_move_z_up,
        "move_z_down": cc.key_move_z_down,
        "reset": cc.key_reset,
        "toggle_help": cc.key_toggle_help,
        "toggle_zones": cc.key_toggle_zones,
        "speed_down": cc.key_speed_down,
        "speed_up": cc.key_speed_up,
        "next_marker": cc.key_next_marker,
        "prev_marker": cc.key_prev_marker,
        "settings": cc.key_settings,
        "pathfinder": cc.key_pathfinder if paths_on else "",
        "toggle_paths": cc.key_toggle_paths if paths_on else "",
        "prediction_up": cc.key_prediction_up if prediction_on else "",
        "prediction_down": cc.key_prediction_down if prediction_on else "",
    }

    _populate_zone_overlay(state, cfg, app)
    _populate_path_overlay(state, cfg, app)

    # Only a gamepad lights the gamepad help section / status: a 3D mouse is a
    # unified controller (it gets a card badge) but has its own help section, so
    # its presence must not advertise gamepad-only controls.
    state.controller_connected = cfg.controller.enabled and any(
        bool(info["connected"]) for info in controller_info if info.get("backend") != "mouse3d"
    )
    # Connected controllers that map to no marker (more than
    # ``controlled_marker_ids``) go to the Settings menu's info box by slot
    # kind; any kind but a 3D mouse is a gamepad, the two the HUD names.
    state.unbound_controllers = [
        (int(info["controller_index"]), "mouse3d" if info.get("kind") == "mouse3d" else "gamepad")
        for info in controller_info
        if info["marker_id"] is None and bool(info["connected"])
    ]
    state.keyboard_connected = (
        cfg.controller.keyboard_enabled
        and app._input_manager is not None
        and app._input_manager.is_keyboard_connected()
    )
    state.mouse_enabled = cfg.controller.mouse_enabled
    state.mouse_double_click_reset = cfg.controller.mouse_double_click_reset
    state.mouse_wheel_z_enabled = cfg.controller.mouse_wheel_z_enabled
    # 3D Mouse help: show its axis / button bindings when the feature is enabled
    # and a device is actually connected (mirrors the gamepad-connected gate).
    # The maps are only read by the help overlay (gated on mouse3d_connected), so
    # skip building them every frame on the common feature-off path.
    m3d_cfg = cfg.mouse3d
    state.mouse3d_connected = bool(
        m3d_cfg.enabled and app._input_manager is not None and app._input_manager.mouse3d_manager.connected
    )
    if state.mouse3d_connected:
        state.mouse3d_axis_map = {axis: getattr(m3d_cfg, f"map_{axis}") for axis in MOUSE3D_AXES}
        state.mouse3d_buttons = {
            name[4:]: getattr(m3d_cfg, name)
            for name in MOUSE3D_BUTTON_FIELDS
            if paths_on or name not in ("btn_pathfinder", "btn_toggle_paths")
        }
    else:
        state.mouse3d_axis_map = {}
        state.mouse3d_buttons = {}
    state.show_hud_help = app._show_hud_help

    # Virtual fader stack. Read from the running bus and surface only the
    # faders the operator opted into ``show_on_display``. ``getattr`` guard
    # covers boot / mid-restart windows where the runtime services haven't
    # yet constructed the bus; the empty default keeps the renderer's path
    # identical to "no fader configured to show".
    runtime_services = getattr(app, "_runtime_services", None)
    bus = getattr(runtime_services, "_virtual_faders", None) if runtime_services is not None else None
    if bus is not None:
        for index in range(1, bus.fader_count + 1):
            if not bus.show_on_display(index):
                continue
            state.virtual_faders_display.append(
                VirtualFaderDisplayData(
                    index=index,
                    name=bus.name(index),
                    value=bus.value(index),
                    picked_up=bus.is_picked_up(index),
                )
            )

    # Top-right status badge. Snapshot every truthy entry in the runtime's
    # shared status-flags dict; the renderer iterates the list and skips
    # painting entirely on an empty list. ``getattr`` guard mirrors the
    # fader-bus path: boot / mid-restart windows have no flags dict yet,
    # which we surface as "no warnings" rather than crashing the overlay.
    flags_dict = getattr(runtime_services, "_status_flags", None) if runtime_services is not None else None
    if flags_dict is not None:
        # The chip alone: a badge row holds ~40 characters, and the sentence
        # plus the element's wording are already on the Settings box and the
        # web UI. NOT_CONFIGURED is a setup state, not a fault to alarm on.
        flags_dict["video_failure"] = (
            ("error", f"Video: {failure_chip(status.failure)}")
            if status.failure not in (VideoFailure.NONE, VideoFailure.NOT_CONFIGURED)
            else None
        )
        recovery = getattr(runtime_services, "video_recovery", None)
        if recovery is not None:
            flags_dict[RECOVERED_FLAG] = recovery.row(
                held=state.video_still,
                live=bool(video_receiver.connected),
                cleared=status.failure is VideoFailure.NOT_CONFIGURED,
                now=time.monotonic(),
            )
        limits = limits_row(getattr(video_receiver, "source_limits", None))
        flags_dict["video_limits"] = ("error", limits) if limits else None
        flags_dict[RECORDING_FLAG] = recording_row(app) if paths_on else None
        flags_dict[REMOTE_FLAG] = remote_row(app)
        flags_dict["power"] = ("error", power_warning) if power_warning else None
    if flags_dict:
        # ``dict`` insertion order preserves the order subsystems
        # registered their slots; surface flags in that order so
        # the badge stack reads consistently across frames. Filter
        # to truthy values inline – a key with a ``None`` /
        # empty-string value means the condition cleared.
        # Snapshot the items via ``tuple`` so a concurrent write
        # from a subsystem callback (MIDI hot-reload, peer
        # discovery) can't trigger ``RuntimeError: dictionary
        # changed size during iteration`` mid-frame. Cheap copy
        # – handful of entries.
        for key, raw in tuple(flags_dict.items()):
            if not raw:
                continue
            # A subsystem writes either a plain message string (the
            # back-compat form, styled as an "error") or a
            # ``(level, message)`` tuple naming one of the status levels
            # (error, caution, info, success). Be defensive about the tuple's
            # arity – this runs on the per-frame overlay-build path, so a
            # malformed writer (wrong-length tuple) must degrade rather than
            # raise ValueError and abort the frame. An empty tuple was
            # already dropped by the ``if not raw`` guard above, so the
            # first element is always present; a missing message coerces to
            # "" and is filtered out below like a cleared condition, and any
            # other value is drawn as its text.
            if isinstance(raw, tuple):
                severity = raw[0]
                message = raw[1] if len(raw) > 1 else ""
            else:
                severity, message = "error", raw
            if message:
                state.status_flags.append((key, str(message), severity))

    # Ahead of missing controllers: an output without its interface loses stage
    # data, and the rows past the badge's visible few collapse into "+N more".
    for i, alert in enumerate(state.network_alerts):
        state.status_flags.append((f"network_down_{i}", alert, "error"))

    # Every output carries a controlled marker, so another station's sends make it jump at every receiver.
    if conflict_ids:
        state.status_flags.append(("control_conflict", _control_conflict_row(app, conflict_ids), "error"))

    # One row per missing controller, so it is seen even for a marker with no card.
    for info in controller_info:
        if info.get("state") != "missing":
            continue
        parts = [f"C{int(info['controller_index']) + 1} missing"]
        if info["marker_id"] is not None:
            parts.append(f"marker {info['marker_id']}")
        if info.get("name"):
            parts.append(str(info["name"]))
        state.status_flags.append((f"controller_missing_{info['controller_index']}", " · ".join(parts), "error"))

    # Last of the errors: a live fault outranks a condition that never clears.
    if platform_support.warning_shown(app._config):
        state.status_flags.append(
            ("platform", f"{platform_support.current().title}. {platform_support.SHORT_STEP}", "error")
        )

    fallback = kiosk_display.current()
    if fallback is not None:
        state.status_flags.append(("kiosk_display", fallback.title, fallback.level))

    # Gravest first, each level in the order above: the badge shows a few rows
    # and folds the rest into "+N more", which must never hide a fault behind a notice.
    state.status_flags.sort(key=lambda row: STATUS_LEVELS.index(status_level(row[2])))

    # Snapshot the store (newest-first), resolve marker name/color for keyed
    # cards, compute each countdown against one frame clock, and cap to
    # ``max_visible`` with the remainder surfaced as ``+N more``. ``getattr``
    # guards windows where services or the store aren't wired yet.
    op_store = getattr(runtime_services, "_operator_message_store", None) if runtime_services is not None else None
    op_cfg = app._config.operator_messages
    latency_warning = latency_card_showing(app)
    if latency_warning or op_store is not None:
        state.operator_message_position = op_cfg.position
        state.operator_message_scale = op_cfg.scale
    # The latency test's warning: one card of its own, whether OSC messages are on or not.
    if latency_warning:
        state.operator_messages.append(
            OperatorMessageView(
                message=LATENCY_WARNING_MESSAGE,
                info=LATENCY_WARNING_INFO,
                marker_id=0,
                marker_name="",
                marker_color="",
                is_forever=True,
                remaining_fraction=1.0,
                headline=LATENCY_WARNING_HEADLINE,
                headline_level="caution",
            )
        )
    if op_store is not None:
        now = time.monotonic()
        # Switching operator messages off gates OSC ingest, not the app's own prompts.
        messages = [m for m in op_store.snapshot(now) if op_cfg.enabled or m.from_app]
        max_visible = op_cfg.max_visible
        state.operator_message_overflow = max(0, len(messages) - max_visible)
        for msg in messages[:max_visible]:
            keyed = msg.marker_id >= 1
            state.operator_messages.append(
                OperatorMessageView(
                    message=msg.message,
                    info=msg.info,
                    marker_id=msg.marker_id,
                    marker_name=_resolve_marker_name(app, msg.marker_id) if keyed else "",
                    marker_color=_resolve_marker_color(app, msg.marker_id) if keyed else "",
                    is_forever=msg.duration_s <= 0.0,
                    remaining_fraction=msg.remaining_fraction(now),
                )
            )

    return state


def _populate_power_menu(app: Any, state: OverlayState) -> None:
    from openfollow.runtime import app_modes_power

    if app_modes_power.is_open(app):
        state.power_menu_items = [label for label, _action in app_modes_power.rows(app)]
        state.power_menu_index = app._power_menu_index
        state.power_menu_message, state.power_menu_action = app_modes_power.notice(app)
