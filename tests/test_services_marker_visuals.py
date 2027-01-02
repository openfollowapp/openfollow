# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for the overlay-state sync helpers in
``runtime/services_marker_visuals``: ``sync_marker_config`` /
``sync_grid_config`` / ``sync_ui_config`` / ``build_initial_overlay_state`` /
``_populate_zone_overlay`` / ``_populate_pi_network_overlay``, plus the
``_soft_float`` / ``_soft_bool`` / ``_resolve_marker_color`` /
``_resolve_marker_name`` defensive helpers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from conftest import PsnStepClock

import openfollow.system_stats as stats_module
from openfollow.configuration import Mouse3DConfig
from openfollow.power_health import WARNING_HOLD_S, PowerMonitor
from openfollow.psn.marker import Marker, marker_age_s
from openfollow.runtime.overlay_draw_style import COLOR_WARNING_FILL
from openfollow.runtime.overlay_state import OverlayState
from openfollow.runtime.overlay_status_badge import draw_status_badge
from openfollow.runtime.services_marker_visuals import (
    _populate_pi_network_overlay,
    _populate_zone_overlay,
    build_initial_overlay_state,
    build_marker_visual_state,
    sync_grid_config,
    sync_marker_config,
    sync_ui_config,
)
from openfollow.system_stats import SystemStats, SystemStatsCollector
from openfollow.units import UnitSystem
from openfollow.video.failure import VideoFailure
from openfollow.video.source_limits import OverLimit, SourceReading
from tests._fake_cairo import FakeCairo, FakeRenderer

pytestmark = pytest.mark.unit


def _make_marker_config() -> SimpleNamespace:
    return SimpleNamespace(
        marker_style="cone",
        cone_base_diameter=0.45,
        cone_top_diameter=0.1,
        cone_thickness=4.0,
        cone_filled=False,
        cone_opacity=0.65,
        cone_shaded=False,
        ball_visible=False,
        crosshair_visible=False,
        crosshair_size=0.5,
        crosshair_color="#ff0000",
        crosshair_thickness=3.0,
        transparency=0.8,
        z_line=False,
        z_line_thickness=2.0,
        ground_circle=True,
        ground_circle_size=0.6,
        ground_circle_filled=False,
        z_display_from_stage=True,
        predicted_position_visible=False,
        remote_input_visible=True,
        remote_output_visible=False,
        min_speed=0.2,
        max_speed=5.0,
    )


def _make_grid_config() -> SimpleNamespace:
    return SimpleNamespace(
        visible=True,
        width=30.0,
        depth=20.0,
        spacing=2.0,
        x_offset=1.0,
        y_offset=2.0,
        z_offset=0.5,
        color="#abcdef",
        thickness=2,
        transparency=0.25,
        origin_visible=True,
        origin_length=2.0,
        origin_thickness=4.0,
    )


class TestSyncMarkerConfig:
    def test_copies_all_fields(self) -> None:
        state = OverlayState()
        tc = _make_marker_config()
        cfg = SimpleNamespace(marker=tc)

        sync_marker_config(state, cfg)

        assert state.marker_style == "cone"
        assert state.cone_base_diameter == 0.45
        assert state.cone_top_diameter == 0.1
        assert state.cone_thickness == 4
        assert state.cone_filled is False
        assert state.cone_opacity == 0.65
        assert state.cone_shaded is False
        assert state.show_ball is False
        assert state.show_crosshair is False
        assert state.crosshair_size == 0.5
        assert state.crosshair_color == "#ff0000"
        assert state.crosshair_thickness == 3
        assert state.transparency == 0.8
        assert state.show_z_line is False
        assert state.z_line_thickness == 2
        assert state.show_ground_circle is True
        assert state.ground_circle_size == 0.6
        assert state.ground_circle_filled is False
        assert state.z_display_from_stage is True
        assert state.min_speed == 0.2
        assert state.max_speed == 5.0


class TestSyncUiConfig:
    def test_metric_and_imperial_map_to_enum(self) -> None:
        state = OverlayState()
        sync_ui_config(state, SimpleNamespace(ui=SimpleNamespace(unit_system="imperial")))
        assert state.unit_system is UnitSystem.IMPERIAL
        sync_ui_config(state, SimpleNamespace(ui=SimpleNamespace(unit_system="metric")))
        assert state.unit_system is UnitSystem.METRIC

    def test_missing_ui_section_falls_back_to_metric(self) -> None:
        # Duck-typed cfg with no ``ui`` (test shims / early runtime stubs).
        state = OverlayState()
        state.unit_system = UnitSystem.IMPERIAL
        sync_ui_config(state, SimpleNamespace())
        assert state.unit_system is UnitSystem.METRIC

    def test_invalid_value_falls_back_to_metric(self) -> None:
        # A real UiConfig normalises bad input, but a shim can smuggle an
        # out-of-range string straight through – fail soft, don't raise.
        state = OverlayState()
        state.unit_system = UnitSystem.IMPERIAL
        sync_ui_config(state, SimpleNamespace(ui=SimpleNamespace(unit_system="furlongs")))
        assert state.unit_system is UnitSystem.METRIC

    def test_non_string_value_falls_back_to_metric(self) -> None:
        # Unhashable values (dict/list) must fail soft without freezing the HUD.
        # UnitSystem(raw) raises TypeError, not ValueError for bad inputs.
        state = OverlayState()
        state.unit_system = UnitSystem.IMPERIAL
        sync_ui_config(state, SimpleNamespace(ui=SimpleNamespace(unit_system=["imperial"])))
        assert state.unit_system is UnitSystem.METRIC


class TestSyncGridConfig:
    def test_copies_all_fields(self) -> None:
        state = OverlayState()
        gc = _make_grid_config()
        cfg = SimpleNamespace(grid=gc)

        sync_grid_config(state, cfg)

        assert state.grid_config == (30.0, 20.0, 2.0, 1.0, 2.0, 0.5)
        assert state.grid_visible is True
        assert state.grid_color == "#abcdef"
        assert state.grid_thickness == 2
        assert state.grid_transparency == 0.25
        assert state.show_origin is True

    def test_copies_visible_false(self) -> None:
        state = OverlayState()
        gc = _make_grid_config()
        gc.visible = False
        sync_grid_config(state, SimpleNamespace(grid=gc))
        assert state.grid_visible is False

    def test_grid_visible_defaults_true_for_partial_object(self) -> None:
        # A grid object predating the field must not crash the per-tick path
        # and falls back to visible (the default).
        state = OverlayState()
        gc = _make_grid_config()
        del gc.visible
        sync_grid_config(state, SimpleNamespace(grid=gc))
        assert state.grid_visible is True
        assert state.origin_length == 2.0
        assert state.origin_thickness == 4

    def test_tolerates_bad_appearance_from_shim_object(self) -> None:
        # A SimpleNamespace stand-in skips GridConfig.__post_init__, so bad
        # field types land straight in sync_grid_config. The overlay update
        # path must not raise – it runs every animation tick.
        state = OverlayState()
        gc = SimpleNamespace(
            width=30.0,
            depth=20.0,
            spacing=2.0,
            x_offset=1.0,
            y_offset=2.0,
            z_offset=0.5,
            color=42,  # not a string
            thickness="abc",  # not coercible to int
            transparency="way too high",  # not coercible to float
            origin_visible=True,
            origin_length=2.0,
            origin_thickness=None,  # not coercible to int
        )
        cfg = SimpleNamespace(grid=gc)

        sync_grid_config(state, cfg)

        assert state.grid_color == "#545454"
        assert state.grid_thickness == 1
        assert state.grid_transparency == 0.6
        assert state.origin_thickness == 3

    def test_tolerates_bad_geometry_from_shim_object(self) -> None:
        # draw_grid unpacks state.grid_config and does arithmetic on every
        # tick (gw/gs, int(gw/gs), etc.); non-numeric entries would crash
        # the animation loop the same way bad appearance fields would.
        state = OverlayState()
        gc = SimpleNamespace(
            width="wide",
            depth=None,
            spacing="two",
            x_offset="left",
            y_offset=None,
            z_offset="deep",
            color="#abcdef",
            thickness=1,
            transparency=0.6,
            origin_visible=False,
            origin_length="long",
            origin_thickness=3,
        )
        cfg = SimpleNamespace(grid=gc)

        sync_grid_config(state, cfg)

        # Tuple must be fully numeric and match GridConfig declared defaults.
        assert state.grid_config == (10.0, 6.0, 1.0, 0.0, 3.0, 0.0)
        assert state.origin_length == 1.0

    def test_rejects_non_hex_color_strings(self) -> None:
        # A stand-in supplying "red" or "#12" would otherwise pass the
        # isinstance(str) check and render as white via parse_hex fallback,
        # diverging from the documented #545454 default.
        state = OverlayState()
        for bad_color in ("red", "#12", "not-a-hex", "#gggggg", "#ABCDEFG"):
            gc = SimpleNamespace(
                width=10.0,
                depth=6.0,
                spacing=1.0,
                x_offset=0.0,
                y_offset=3.0,
                z_offset=0.0,
                color=bad_color,
                thickness=1,
                transparency=0.6,
                origin_visible=False,
                origin_length=1.0,
                origin_thickness=3,
            )
            sync_grid_config(state, SimpleNamespace(grid=gc))
            assert state.grid_color == "#545454", f"bad color {bad_color!r}"

    def test_tolerates_inf_and_huge_int_without_raising(self) -> None:
        # ``float(huge_int)`` and ``int(float('inf'))`` raise OverflowError
        # (not TypeError/ValueError). The overlay update path runs every
        # animation tick – it must survive both.
        state = OverlayState()
        gc = SimpleNamespace(
            width=10**5000,  # float(huge_int) → OverflowError
            depth=6.0,
            spacing=1.0,
            x_offset=0.0,
            y_offset=3.0,
            z_offset=0.0,
            color="#abcdef",
            thickness=float("inf"),  # int(inf) → OverflowError
            transparency=0.6,
            origin_visible=False,
            origin_length=1.0,
            origin_thickness=float("inf"),
        )
        sync_grid_config(state, SimpleNamespace(grid=gc))
        # Both fall back to GridConfig declared defaults (via _GRID_DEFAULTS).
        assert state.grid_config[0] == 10.0
        assert state.grid_thickness == 1
        assert state.origin_thickness == 3

    def test_shim_string_origin_visible_does_not_flip_to_truthy(self) -> None:
        # ``bool("false") is True`` – ``state.show_origin = bool(g.origin_visible)``
        # would render the origin glyph when the operator wanted it hidden.
        # ``_soft_bool`` must recognise the common string forms (and fall back
        # to the GridConfig default on anything unrecognised).
        state = OverlayState()
        gc = SimpleNamespace(
            width=10.0,
            depth=6.0,
            spacing=1.0,
            x_offset=0.0,
            y_offset=3.0,
            z_offset=0.0,
            color="#abcdef",
            thickness=1,
            transparency=0.6,
            origin_visible="false",  # string, not bool – the failure case
            origin_length=1.0,
            origin_thickness=3,
        )
        sync_grid_config(state, SimpleNamespace(grid=gc))
        assert state.show_origin is False

        # Symmetry check: "true" flips it on.
        gc.origin_visible = "true"
        sync_grid_config(state, SimpleNamespace(grid=gc))
        assert state.show_origin is True

        # Junk falls back to the GridConfig default (False).
        gc.origin_visible = 42
        sync_grid_config(state, SimpleNamespace(grid=gc))
        assert state.show_origin is False

    def test_rejects_inf_and_nan_without_leaking_non_finite(self) -> None:
        # ``float("inf")`` and ``float("nan")`` do NOT raise from ``float()``
        # – they slip past an OverflowError-only catch. ``draw_grid`` does
        # ``int(width / spacing)`` though, which raises on inf/nan. The
        # ``_soft_float`` non-finite guard must reject them to the default.
        state = OverlayState()
        gc = SimpleNamespace(
            width=float("inf"),
            depth=float("nan"),
            spacing=1.0,
            x_offset=float("nan"),
            y_offset=3.0,
            z_offset=0.0,
            color="#abcdef",
            thickness=1,
            transparency=0.5,
            origin_visible=False,
            origin_length=float("inf"),
            origin_thickness=3,
        )
        sync_grid_config(state, SimpleNamespace(grid=gc))
        gw, gd, gs, gx, gy, gz = state.grid_config
        assert gw == 10.0  # inf → default
        assert gd == 6.0  # nan → default
        assert gx == 0.0  # nan → default
        assert state.origin_length == 1.0  # inf → default

    def test_normalises_valid_hex_color_to_lowercase(self) -> None:
        # Matches the GridConfig.__post_init__ contract so config.toml and
        # the overlay state stay byte-for-byte consistent.
        state = OverlayState()
        gc = SimpleNamespace(
            width=10.0,
            depth=6.0,
            spacing=1.0,
            x_offset=0.0,
            y_offset=3.0,
            z_offset=0.0,
            color="#ABCDEF",
            thickness=1,
            transparency=0.6,
            origin_visible=False,
            origin_length=1.0,
            origin_thickness=3,
        )
        sync_grid_config(state, SimpleNamespace(grid=gc))
        assert state.grid_color == "#abcdef"

    def test_clamps_out_of_range_appearance_values(self) -> None:
        # Even with coercible-but-out-of-range values, the sync helper keeps
        # the overlay within renderable bounds rather than trusting callers.
        state = OverlayState()
        gc = SimpleNamespace(
            width=30.0,
            depth=20.0,
            spacing=2.0,
            x_offset=1.0,
            y_offset=2.0,
            z_offset=0.5,
            color="#abcdef",
            thickness=0,  # below min
            transparency=5.0,  # above max
            origin_visible=False,
            origin_length=1.0,
            origin_thickness=0,  # below min
        )
        cfg = SimpleNamespace(grid=gc)

        sync_grid_config(state, cfg)

        assert state.grid_thickness == 1
        assert state.grid_transparency == 1.0
        assert state.origin_thickness == 1

    def test_shim_bool_thickness_falls_back_to_default(self) -> None:
        # ``bool`` is an ``int`` subclass – without an explicit guard
        # ``int(True) == 1`` and ``int(False) == 0`` would silently
        # coerce a hand-edited ``thickness = true`` to 1 and a
        # ``origin_thickness = false`` to 0 (then clamped to 1) instead
        # of falling back to the GridConfig default. ``_GRID_DEFAULTS``
        # Has origin_thickness = 3 to disambiguate rejection from coercion.
        state = OverlayState()
        gc = SimpleNamespace(
            width=10.0,
            depth=6.0,
            spacing=1.0,
            x_offset=0.0,
            y_offset=3.0,
            z_offset=0.0,
            color="#abcdef",
            thickness=True,  # bool – must NOT silently → 1
            transparency=0.6,
            origin_visible=False,
            origin_length=1.0,
            origin_thickness=False,  # bool – must NOT silently → 0/clamp(1)
        )
        sync_grid_config(state, SimpleNamespace(grid=gc))
        # ``_GRID_DEFAULTS.thickness`` is 1; ``_GRID_DEFAULTS.origin_thickness``
        # is 3.  The first assertion is a no-regression guard (the buggy
        # silent-coerce path also yields 1); the second assertion only
        # passes if booleans truly fall back to the default.
        assert state.grid_thickness == 1
        assert state.origin_thickness == 3

        # Symmetry: ``True`` for origin_thickness must also fall back, not
        # silently → 1.
        gc.origin_thickness = True
        sync_grid_config(state, SimpleNamespace(grid=gc))
        assert state.origin_thickness == 3

    def test_shim_inf_nan_transparency_falls_back_to_default(self) -> None:
        # ``float('inf')`` and ``float('nan')`` slip past ``float()``
        # without raising. The old inline ``max(0.0, min(1.0, float(x)))``
        # silently mapped ``inf → 1.0`` (full opacity) and produced
        # ``nan`` on the clamp path (which then propagated into Cairo
        # _soft_float rejects non-finite to default for consistency.
        state = OverlayState()
        for bad in (float("inf"), float("-inf"), float("nan")):
            gc = SimpleNamespace(
                width=10.0,
                depth=6.0,
                spacing=1.0,
                x_offset=0.0,
                y_offset=3.0,
                z_offset=0.0,
                color="#abcdef",
                thickness=1,
                transparency=bad,
                origin_visible=False,
                origin_length=1.0,
                origin_thickness=3,
            )
            sync_grid_config(state, SimpleNamespace(grid=gc))
            # ``_GRID_DEFAULTS.transparency`` is 0.6.
            assert state.grid_transparency == 0.6, (
                f"transparency={bad!r} should fall back to 0.6, got {state.grid_transparency!r}"
            )


class TestBuildInitialOverlayState:
    def test_returns_disconnected_state(self) -> None:
        cfg = SimpleNamespace(
            grid=_make_grid_config(),
            marker=_make_marker_config(),
        )
        state = build_initial_overlay_state(cfg)

        assert state.video_connected is False
        assert state.source_label == ""
        assert state.reconnect_attempt == 0
        assert state.error_message == ""
        assert state.controller_connected is False
        assert state.keyboard_connected is False
        assert state.source_selection_active is False
        assert state.source_selection_title == "SELECT SOURCE"
        assert state.discovered_sources == []
        assert state.selected_source_index == 0

    def test_grid_config_is_applied(self) -> None:
        cfg = SimpleNamespace(
            grid=_make_grid_config(),
            marker=_make_marker_config(),
        )
        state = build_initial_overlay_state(cfg)
        assert state.grid_config == (30.0, 20.0, 2.0, 1.0, 2.0, 0.5)

    def test_marker_config_is_applied(self) -> None:
        cfg = SimpleNamespace(
            grid=_make_grid_config(),
            marker=_make_marker_config(),
        )
        state = build_initial_overlay_state(cfg)
        assert state.show_ball is False
        assert state.crosshair_color == "#ff0000"


def _make_zone(
    vertices: list[tuple[float, float]], *, send_osc: bool = True, raise_markers: bool = False, z_offset: float = 0.0
) -> SimpleNamespace:
    return SimpleNamespace(
        vertices=vertices,
        color="#ffcc00",
        name="Z",
        send_osc=send_osc,
        raise_markers=raise_markers,
        z_offset=z_offset,
    )


def _make_cfg(
    *,
    enabled: bool,
    show_overlay: bool,
    zones: list[SimpleNamespace] | None = None,
    highlight_occupied: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        grid=_make_grid_config(),
        trigger_zones=SimpleNamespace(
            enabled=enabled,
            show_overlay=show_overlay,
            highlight_occupied=highlight_occupied,
            zones=zones or [],
        ),
    )


class _StubZoneEngine:
    def __init__(self, states: list[tuple[int, bool, int]]) -> None:
        self._states = states

    def get_zone_states(self) -> list[tuple[int, bool, int]]:
        return self._states


class TestPopulateZoneOverlay:
    def test_show_overlay_alone_renders_polygons_when_triggers_disabled(self) -> None:
        """Overlay hotkey must still work when ``enabled=False``."""
        square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
        cfg = _make_cfg(enabled=False, show_overlay=True, zones=[_make_zone(square)])
        app = SimpleNamespace(_runtime_services=SimpleNamespace(_zone_engine=None))
        state = OverlayState()

        _populate_zone_overlay(state, cfg, app)

        assert state.show_zones is True
        assert len(state.zone_polygons) == 1
        # Unoccupied when the engine is not consulted.
        _, _, is_occupied, _height = state.zone_polygons[0]
        assert is_occupied is False

    def test_zones_are_not_drawn_while_their_feature_is_off(self) -> None:
        from openfollow.configuration import UiConfig

        square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
        cfg = _make_cfg(enabled=True, show_overlay=True, zones=[_make_zone(square)])
        cfg.ui = UiConfig(shown_features=[])
        app = SimpleNamespace(_runtime_services=SimpleNamespace(_zone_engine=None))
        state = OverlayState()

        _populate_zone_overlay(state, cfg, app)

        assert state.show_zones is False
        assert state.zone_polygons == []

    @pytest.mark.parametrize(
        ("features", "height"),
        [(["zones", "zone_heights"], 0.75), (["zones"], 0.0)],
        ids=["zone heights on", "zone heights off"],
    )
    def test_each_zone_carries_its_height_while_zone_heights_is_on(self, features: list[str], height: float) -> None:
        from openfollow.configuration import UiConfig

        square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
        cfg = _make_cfg(enabled=False, show_overlay=True, zones=[_make_zone(square, z_offset=0.75)])
        cfg.ui = UiConfig(shown_features=features)
        state = OverlayState()

        _populate_zone_overlay(state, cfg, SimpleNamespace(_runtime_services=SimpleNamespace(_zone_engine=None)))

        assert state.zone_polygons[0][3] == height
        assert state.zone_z_offset == cfg.grid.z_offset

    def test_hides_overlay_only_when_show_overlay_is_false(self) -> None:
        square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
        cfg = _make_cfg(enabled=True, show_overlay=False, zones=[_make_zone(square)])
        app = SimpleNamespace(_runtime_services=SimpleNamespace(_zone_engine=None))
        state = OverlayState()

        _populate_zone_overlay(state, cfg, app)

        assert state.show_zones is False
        assert state.zone_polygons == []

    def test_engine_occupancy_is_used_when_enabled(self) -> None:
        square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
        cfg = _make_cfg(enabled=True, show_overlay=True, zones=[_make_zone(square)])
        engine = _StubZoneEngine([(0, True, 3)])
        app = SimpleNamespace(_runtime_services=SimpleNamespace(_zone_engine=engine))
        state = OverlayState()

        _populate_zone_overlay(state, cfg, app)

        assert state.show_zones is True
        _, _, is_occupied, _height = state.zone_polygons[0]
        assert is_occupied is True

    def test_occupancy_is_not_shown_while_the_highlight_is_off(self) -> None:
        square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
        cfg = _make_cfg(enabled=True, show_overlay=True, zones=[_make_zone(square)], highlight_occupied=False)
        engine = _StubZoneEngine([(0, True, 3)])
        state = OverlayState()

        _populate_zone_overlay(state, cfg, SimpleNamespace(_runtime_services=SimpleNamespace(_zone_engine=engine)))

        assert state.show_zones is True
        _, _, is_occupied, _height = state.zone_polygons[0]
        assert is_occupied is False

    def test_engine_occupancy_is_ignored_when_disabled(self) -> None:
        """When triggers are off, occupancy must not be read from the engine."""
        square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
        cfg = _make_cfg(enabled=False, show_overlay=True, zones=[_make_zone(square)])
        engine = _StubZoneEngine([(0, True, 5)])
        app = SimpleNamespace(_runtime_services=SimpleNamespace(_zone_engine=engine))
        state = OverlayState()

        _populate_zone_overlay(state, cfg, app)

        _, _, is_occupied, _height = state.zone_polygons[0]
        assert is_occupied is False

    def test_enabled_but_engine_is_none_skips_occupancy_lookup(self) -> None:
        square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
        cfg = _make_cfg(enabled=True, show_overlay=True, zones=[_make_zone(square)])
        app = SimpleNamespace(_runtime_services=SimpleNamespace(_zone_engine=None))
        state = OverlayState()

        _populate_zone_overlay(state, cfg, app)

        assert state.show_zones is True
        assert len(state.zone_polygons) == 1
        _, _, is_occupied, _height = state.zone_polygons[0]
        assert is_occupied is False

    def test_disabled_and_degenerate_zones_are_skipped(self) -> None:
        """Cover the ``continue`` at ``services_marker_visuals.py:167``.

        The per-zone filter drops zones that are either:

        * individually disabled (the hotkey doesn't arm them) – saves
          the draw pass a render cycle on hidden polygons.
        * degenerate (< 3 vertices) – the fill-preserve path in
          ``draw_zones`` assumes a closeable path; a 2-vertex polygon
          would stroke into a stray line segment.
        """
        square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
        disabled_zone = _make_zone(square, send_osc=False)
        degenerate_zone = _make_zone([(0.0, 0.0), (1.0, 0.0)])  # 2 vertices
        live_zone = _make_zone(square)
        cfg = _make_cfg(
            enabled=True,
            show_overlay=True,
            zones=[disabled_zone, degenerate_zone, live_zone],
        )
        app = SimpleNamespace(_runtime_services=SimpleNamespace(_zone_engine=None))
        state = OverlayState()

        _populate_zone_overlay(state, cfg, app)

        # Only the one live zone survives the filter.
        assert len(state.zone_polygons) == 1
        verts, _color, _is_occupied, _height = state.zone_polygons[0]
        assert verts == [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]

    @pytest.mark.parametrize(("features", "drawn"), [(("zones", "zone_heights"), 1), (("zones",), 0)])
    def test_a_zone_used_only_for_its_z_offset_is_drawn_while_zone_heights_is_on(
        self, features: tuple[str, ...], drawn: int
    ) -> None:
        square = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
        cfg = _make_cfg(
            enabled=False, show_overlay=True, zones=[_make_zone(square, send_osc=False, raise_markers=True)]
        )
        cfg.ui = SimpleNamespace(shown_features=list(features))
        state = OverlayState()
        _populate_zone_overlay(state, cfg, SimpleNamespace(_runtime_services=SimpleNamespace(_zone_engine=None)))
        assert len(state.zone_polygons) == drawn


# --------------------------------------------------------------------------- #
# _soft_float / _soft_bool – defensive helpers for shim configs
# --------------------------------------------------------------------------- #


class TestSoftHelpersResidualBranches:
    """Cover residual branches in ``_soft_float`` and ``_soft_bool``."""

    def test_soft_float_clamps_finite_value_below_lo(self) -> None:
        """Cover ``services_marker_visuals.py:52`` – the lo-clamp.

        A shim that skipped ``GridConfig.__post_init__`` can smuggle a
        sub-0.1 spacing value past the dataclass guard. ``sync_grid_config``
        calls ``_soft_float(..., lo=0.1)`` so the overlay pass doesn't
        hit ``int(width / spacing)`` with a near-zero divisor.
        """
        state = OverlayState()
        gc = SimpleNamespace(
            width=0.05,  # below lo=0.1 – hits the clamp
            depth=0.02,  # below lo=0.1 – hits the clamp
            spacing=0.01,  # below lo=0.1 – hits the clamp
            x_offset=0.0,
            y_offset=3.0,
            z_offset=0.0,
            color="#abcdef",
            thickness=1,
            transparency=0.5,
            origin_visible=False,
            origin_length=0.0,  # below lo=0.1 – hits the clamp
            origin_thickness=3,
        )
        sync_grid_config(state, SimpleNamespace(grid=gc))
        gw, gd, gs, _gx, _gy, _gz = state.grid_config
        assert gw == 0.1
        assert gd == 0.1
        assert gs == 0.1
        assert state.origin_length == 0.1

    def test_soft_bool_unrecognised_string_falls_back_to_default(self) -> None:
        state = OverlayState()
        gc = SimpleNamespace(
            width=10.0,
            depth=6.0,
            spacing=1.0,
            x_offset=0.0,
            y_offset=3.0,
            z_offset=0.0,
            color="#abcdef",
            thickness=1,
            transparency=0.6,
            origin_visible="maybe",  # string, neither truthy nor falsy
            origin_length=1.0,
            origin_thickness=3,
        )
        sync_grid_config(state, SimpleNamespace(grid=gc))
        # Unrecognised string must fall back to the GridConfig default
        # (``origin_visible`` defaults to False).
        assert state.show_origin is False


class TestResolveMarkerColor:
    """Covers _resolve_marker_color: catalog hit vs fallback.
    New colors use catalog editor's JS or Python fallback."""

    def test_catalog_entry_color_takes_priority(self) -> None:
        """Catalog has the marker → return its color."""
        from openfollow.runtime.services_marker_visuals import _resolve_marker_color

        class _Catalog:
            def get(self, mid: int):
                if mid == 3:
                    return SimpleNamespace(color="#abcdef")
                return None

        app = SimpleNamespace(_marker_catalog=_Catalog())
        assert _resolve_marker_color(app, 3) == "#abcdef"

    def test_palette_fallback_when_catalog_missing_entry(self) -> None:
        """No catalog entry → indexed pick from ``AUTO_PICK_ORDER``,
        lowercased to match the catalog-stored form (so a caller
        comparing colours across catalog-hit and catalog-miss never
        sees a case mismatch)."""
        from openfollow.palette import AUTO_PICK_ORDER
        from openfollow.runtime.services_marker_visuals import _resolve_marker_color

        class _Catalog:
            def get(self, _mid: int):
                return None

        app = SimpleNamespace(_marker_catalog=_Catalog())
        assert _resolve_marker_color(app, 4) == AUTO_PICK_ORDER[4 % len(AUTO_PICK_ORDER)].lower()

    def test_palette_used_when_catalog_attr_absent(self) -> None:
        """No ``_marker_catalog`` attr on the app → same fallback."""
        from openfollow.palette import AUTO_PICK_ORDER
        from openfollow.runtime.services_marker_visuals import _resolve_marker_color

        app = SimpleNamespace()  # no _marker_catalog
        assert _resolve_marker_color(app, 5) == AUTO_PICK_ORDER[5 % len(AUTO_PICK_ORDER)].lower()


class TestResolveMarkerName:
    """``_resolve_marker_name`` mirrors the colour helper: catalog hit
    returns the entry's ``name``, everything else returns ``""`` so
    the HUD's ``t.name or f"M{id}"`` branch renders the fallback
    label."""

    def test_catalog_entry_name_returned(self) -> None:
        from openfollow.runtime.services_marker_visuals import _resolve_marker_name

        class _Catalog:
            def get(self, mid: int):
                if mid == 3:
                    return SimpleNamespace(name="House Left")
                return None

        app = SimpleNamespace(_marker_catalog=_Catalog())
        assert _resolve_marker_name(app, 3) == "House Left"

    def test_no_catalog_entry_returns_empty(self) -> None:
        from openfollow.runtime.services_marker_visuals import _resolve_marker_name

        class _Catalog:
            def get(self, _mid: int):
                return None

        app = SimpleNamespace(_marker_catalog=_Catalog())
        assert _resolve_marker_name(app, 4) == ""

    def test_no_catalog_attr_returns_empty(self) -> None:
        from openfollow.runtime.services_marker_visuals import _resolve_marker_name

        assert _resolve_marker_name(SimpleNamespace(), 5) == ""


class TestPopulatePiNetworkOverlay:
    """Copies Network screen state into OverlayState for draw pass."""

    def _bare_app(self) -> SimpleNamespace:
        return SimpleNamespace()

    def test_all_inactive_leaves_the_screens_closed(self) -> None:
        state = OverlayState()
        _populate_pi_network_overlay(self._bare_app(), state)
        assert state.pi_network.screen_active is False
        assert state.pi_network.field_edit_active is False

    def test_screen_active_copies_rows_and_metadata(self, monkeypatch) -> None:
        from openfollow.runtime import app_modes_network as anm

        sentinel_rows = [{"kind": "header", "label": "Interface"}]
        monkeypatch.setattr(anm, "build_pi_network_rows", lambda _app: sentinel_rows)
        app = SimpleNamespace(
            _pi_network_active=True,
            _pi_network_index=3,
            _pi_network_active_iface="eth0",
            _pi_network_banner="Apply ok.",
            _pi_network_banner_level="success",
        )
        state = OverlayState()
        _populate_pi_network_overlay(app, state)
        assert state.pi_network.screen_active is True
        assert state.pi_network.rows == sentinel_rows
        assert state.pi_network.selected_index == 3
        assert state.pi_network.active_iface == "eth0"
        assert (state.pi_network.banner, state.pi_network.banner_level) == ("Apply ok.", "success")
        assert state.pi_network.busy is False

    def test_a_running_action_marks_the_screen_busy(self, monkeypatch) -> None:
        from openfollow.runtime import app_modes_network as anm

        monkeypatch.setattr(anm, "build_pi_network_rows", lambda _app: [])
        app = SimpleNamespace(_pi_network_active=True, _pi_network_busy=True, _pi_network_banner="Apply in progress…")
        state = OverlayState()
        _populate_pi_network_overlay(app, state)
        assert state.pi_network.busy is True

    def test_field_edit_active_humanises_label(self) -> None:
        """``dns_1`` → "Dns 1"; ``ip_address`` → "Ip Address"."""
        app = SimpleNamespace(
            _pi_network_field_edit_active=True,
            _pi_network_field_name="dns_1",
            _pi_network_field_value="8.8.8.8",
        )
        state = OverlayState()
        _populate_pi_network_overlay(app, state)
        assert state.pi_network.field_edit_active is True
        assert state.pi_network.field_label == "Dns 1"
        assert state.pi_network.field_value == "8.8.8.8"

    def test_a_grid_edited_value_publishes_the_cursor_position(self) -> None:
        """The renderer draws the cursor by character offset, so the slot the
        d-pad is on has to be translated across the dots on the way out - the
        drift is one character per octet crossed, worst on the octets an
        operator edits most."""
        app = SimpleNamespace(
            _pi_network_field_edit_active=True,
            _pi_network_field_name="address",
            _pi_network_field_value="192.168.001.005",
            _pi_network_field_digit_index=9,
        )
        state = OverlayState()
        _populate_pi_network_overlay(app, state)
        offset = state.pi_network.field_caret_offset
        assert state.pi_network.field_value[offset] == "0"
        assert offset == 12

    def test_a_typed_value_publishes_no_cursor(self) -> None:
        """Without the padding a slot and a character are not in fixed
        correspondence, so an underline would sit under an arbitrary digit."""
        app = SimpleNamespace(
            _pi_network_field_edit_active=True,
            _pi_network_field_name="address",
            _pi_network_field_value="192.168.1.5",
            _pi_network_field_digit_index=9,
        )
        state = OverlayState()
        _populate_pi_network_overlay(app, state)
        assert state.pi_network.field_caret_offset == -1

    def test_a_closed_editor_publishes_no_cursor(self) -> None:
        app = SimpleNamespace(_pi_network_field_edit_active=False)
        state = OverlayState()
        _populate_pi_network_overlay(app, state)
        assert state.pi_network.field_caret_offset == -1


class _TornMarker:
    """Marker stub whose ``pos`` property returns a *different* whole-tuple
    snapshot on every access – simulating the PSN receiver thread calling
    ``set_pos`` between two reads. A correct consumer reads ``pos`` once, so
    its card's x/y/z come from a single packet; a torn consumer reading
    ``pos[0]``/``pos[1]``/``pos[2]`` separately mixes two packets.
    """

    def __init__(self, packets: list[tuple[float, float, float]]) -> None:
        self._packets = packets
        self._idx = 0

    @property
    def pos(self) -> tuple[float, float, float]:
        packet = self._packets[min(self._idx, len(self._packets) - 1)]
        self._idx += 1
        return packet

    @property
    def speed(self) -> tuple[float, float, float]:
        return (0.0, 0.0, 0.0)

    lift = 0.0


def _make_full_marker_config() -> SimpleNamespace:
    tc = _make_marker_config()
    tc.ball_size = 0.15
    return tc


def _make_visual_app(marker: object, *, controlled: bool) -> SimpleNamespace:
    """Minimal app shim driving ``build_marker_visual_state`` down the
    viewer-marker card-build path with everything else inert.
    """
    cfg = SimpleNamespace(
        video_source_type="ndi",
        web_port=80,
        station_fqdn="",
        psn_system_name="OF",
        marker=_make_full_marker_config(),
        marker_prediction_profiles={},
        grid=_make_grid_config(),
        camera=SimpleNamespace(lens_k1=0.0, lens_k2=0.0, lens_cx=0.0, lens_cy=0.0),
        ui=SimpleNamespace(unit_system="metric"),
        controller=SimpleNamespace(
            enabled=False,
            keyboard_enabled=False,
            mouse_enabled=False,
            mouse_double_click_reset=True,
            mouse_wheel_z_enabled=True,
            btn_reset="",
            btn_toggle_help="",
            btn_toggle_zones="",
            btn_speed_down="",
            btn_speed_up="",
            btn_move_z_down="",
            btn_move_z_up="",
            btn_next_marker="",
            btn_prev_marker="",
            btn_settings="",
            btn_menu_confirm="",
            btn_menu_cancel="",
            button_name_style="standard",
            move_xy_stick="",
            key_move_layout="",
            key_move_z_up="",
            key_move_z_down="",
            key_reset="",
            key_toggle_help="",
            key_toggle_zones="",
            key_speed_down="",
            key_speed_up="",
            key_next_marker="",
            key_prev_marker="",
            key_settings="",
            btn_prediction_up="",
            btn_prediction_down="",
            key_prediction_up="",
            key_prediction_down="",
        ),
        trigger_zones=SimpleNamespace(enabled=False, show_overlay=False, zones=[]),
        operator_messages=SimpleNamespace(enabled=False),
        detection=SimpleNamespace(enabled=False, pin_mode="replace", pin_marker_id=-1),
        mouse3d=Mouse3DConfig(),
    )
    video_receiver = SimpleNamespace(
        status_marker=SimpleNamespace(
            snapshot=lambda: SimpleNamespace(
                is_connected=False,
                reconnect_attempt=0,
                error_message="",
                failure=VideoFailure.NONE,
                source_name="",
            )
        ),
        source_name="",
        source_selection_active=False,
        showing_last_frame=False,
        awaiting_new_source=False,
        connected=False,
        discovered_sources=[],
        selected_source_index=0,
        source_selection_title="",
    )
    camera = SimpleNamespace(
        to_config=lambda: SimpleNamespace(pos_x=0.0, pos_y=0.0, pos_z=0.0, pitch=0.0, yaw=0.0, roll=0.0, fov=60.0)
    )
    receiver = SimpleNamespace(
        get_marker=lambda _tid: marker,
        is_marker_online=lambda _tid: False,
    )
    server = SimpleNamespace(get_marker=lambda _tid: marker)
    return SimpleNamespace(
        _config=cfg,
        _controlled_ids=[1] if controlled else [],
        _viewer_ids=[1],
        _input_manager=None,
        _video_receiver=video_receiver,
        _source_type_selection_active=False,
        _available_source_types=[],
        _selected_source_type_index=0,
        _url_editor_active=False,
        _field_choice_active=False,
        _settings_menu_active=False,
        _selected_id=None,
        _server=server,
        _psn_receiver=receiver,
        _marker_catalog=None,
        _camera=camera,
        _video_aspect=None,
        _button_detection=None,
        _show_hud_help=False,
        _runtime_services=None,
        _assist_manual={},
        _detection_pin_states={},
        _marker_velocity_states={},
    )


class TestBuildMarkerVisualStateTornRead:
    def test_viewer_marker_card_uses_single_pos_snapshot(self) -> None:
        # Two distinct packets: a correct single read yields one of them
        # verbatim; a torn three-read mixes (10,21,32).
        marker = _TornMarker([(10.0, 20.0, 30.0), (11.0, 21.0, 31.0), (12.0, 22.0, 32.0)])
        app = _make_visual_app(marker, controlled=False)

        state = build_marker_visual_state(
            app,
            system_stats=None,
            person_detector=None,
            cam_params_buffer=np.zeros(7),
            dt=1.0 / 60.0,
        )

        assert len(state.markers) == 1
        card = state.markers[0]
        # All three components must come from the same packet – the first one,
        # since a correct consumer reads ``pos`` exactly once.
        assert (card.x, card.y, card.z) == (10.0, 20.0, 30.0)

    def test_the_lens_is_copied_from_config(self) -> None:
        # The overlay warp reads the lens off the live config (the Camera object is
        # pinhole), so an edit must land on the state for the renderer.
        marker = _TornMarker([(0.0, 0.0, 0.0)])
        app = _make_visual_app(marker, controlled=False)
        app._config.camera.lens_k1 = -0.15
        app._config.camera.lens_k2 = 0.04
        app._config.camera.lens_cx = 0.03
        app._config.camera.lens_cy = -0.02
        app._video_aspect = (1024, 768)

        state = build_marker_visual_state(
            app,
            system_stats=None,
            person_detector=None,
            cam_params_buffer=np.zeros(7),
            dt=1.0 / 60.0,
        )

        assert state.lens == (-0.15, 0.04, 0.03, -0.02)
        assert state.video_shape == (1024, 768)

    @pytest.mark.parametrize(
        ("offered", "items", "action"),
        [
            (frozenset(), ["Restart OpenFollow", "Cancel"], ""),
            (frozenset({"restart"}), ["Restart OpenFollow", "Restart Station", "Cancel"], ""),
            (
                frozenset({"restart", "shutdown"}),
                ["Restart OpenFollow", "Restart Station", "Shut Down Station", "Cancel"],
                "After Shut Down Station, restore power to start the station again.",
            ),
        ],
    )
    def test_restart_shut_down_reaches_the_overlay_state(
        self, offered: frozenset[str], items: list[str], action: str
    ) -> None:
        from openfollow.runtime import app_modes_power

        app = _make_visual_app(_TornMarker([(0.0, 0.0, 0.0)]), controlled=False)
        app._settings_menu_active = True
        app._settings_menu_index = 0
        app._settings_menu_banner = app._settings_menu_banner_action = ""
        app._settings_power_offered = offered
        app_modes_power.open_menu(app)
        app_modes_power.move(app, -1)

        def build() -> object:
            return build_marker_visual_state(
                app, system_stats=None, person_detector=None, cam_params_buffer=np.zeros(7), dt=1.0 / 60.0
            )

        state = build()
        assert state.power_menu_items == items
        assert state.power_menu_index == len(items) - 2
        assert state.power_menu_message.endswith("Video, tracking and every output stop.")
        assert state.power_menu_action == action

        app_modes_power.close_menu(app)
        assert build().power_menu_items == []
        app_modes_power.open_menu(app)
        app._settings_menu_active = False
        assert build().power_menu_items == []

    def test_the_surface_lock_and_its_hold_reach_the_overlay_state(self) -> None:
        from openfollow.surface_lock import UNLOCK_HOLD_S, SurfaceLock

        now = [10.0]
        app = _make_visual_app(_TornMarker([(0.0, 0.0, 0.0)]), controlled=False)

        def _state() -> OverlayState:
            return build_marker_visual_state(
                app, system_stats=None, person_detector=None, cam_params_buffer=np.zeros(7), dt=1.0 / 60.0
            )

        assert (_state().surface_locked, _state().surface_unlock_progress) == (False, None)
        app._surface_lock = SurfaceLock(True, clock=lambda: now[0])
        assert (_state().surface_locked, _state().surface_unlock_progress) == (True, None)
        app._surface_lock.watch.step(pads={}, keyboard=None, mouse=0, pucks={})
        app._surface_lock.watch.step(pads={}, keyboard=None, mouse=2, pucks={})
        now[0] += UNLOCK_HOLD_S / 4
        app._surface_lock.watch.step(pads={}, keyboard=None, mouse=2, pucks={})
        assert _state().surface_unlock_progress == pytest.approx(0.25)
        app._surface_lock.apply(False)
        assert (_state().surface_locked, _state().surface_unlock_progress) == (False, None)

    @pytest.mark.parametrize("level", [None, 0.0, 1.0])
    def test_the_latency_probe_s_level_reaches_the_overlay_state(self, level: float | None) -> None:
        app = _make_visual_app(_TornMarker([(0.0, 0.0, 0.0)]), controlled=False)

        state = build_marker_visual_state(
            app,
            system_stats=None,
            person_detector=None,
            cam_params_buffer=np.zeros(7),
            dt=1.0 / 60.0,
            latency_flash=level,
        )

        assert state.latency_flash == level

    @pytest.mark.parametrize("enabled", [True, False])
    def test_wheel_z_setting_reaches_the_help_overlay_state(self, enabled: bool) -> None:
        # The HUD help shows the scroll-wheel hint only while wheel-Z is on.
        app = _make_visual_app(_TornMarker([(0.0, 0.0, 0.0)]), controlled=False)
        app._config.controller.mouse_wheel_z_enabled = enabled

        state = build_marker_visual_state(
            app,
            system_stats=None,
            person_detector=None,
            cam_params_buffer=np.zeros(7),
            dt=1.0 / 60.0,
        )

        assert state.mouse_wheel_z_enabled is enabled


class TestParkedMarker:
    """A parked marker keeps transmitting: its frame stamp is fresh and its card says it is parked."""

    def _build(self, app: SimpleNamespace):  # noqa: ANN202
        app.get_marker_move_speed = lambda _mid: 1.0
        return build_marker_visual_state(
            app, system_stats=None, person_detector=None, cam_params_buffer=np.zeros(7), dt=1.0 / 60.0
        )

    def test_a_parked_marker_is_stamped_every_frame_and_its_card_is_parked(self) -> None:
        clock = PsnStepClock(1_000_000)
        marker = Marker(marker_id=1, name="M1", clock=clock)
        marker.set_pos(1.0, 2.0, 0.0)
        app = _make_visual_app(marker, controlled=True)
        app._parked_ids = frozenset({1})
        clock.now = 9_000_000
        state = self._build(app)
        assert marker_age_s(marker) == pytest.approx(0.0)
        assert state.markers[0].parked is True

    @pytest.mark.parametrize(("controlled", "parked"), [(True, frozenset()), (False, frozenset({1}))])
    def test_only_a_parked_controlled_marker_has_a_parked_card(self, controlled: bool, parked: frozenset) -> None:
        marker = Marker(marker_id=1, name="M1")
        marker.set_pos(1.0, 2.0, 0.0)
        app = _make_visual_app(marker, controlled=controlled)
        app._parked_ids = parked
        assert self._build(app).markers[0].parked is False


class TestVideoFailureReachesTheTopRightBadge:
    """An operator glancing at the projected HUD gets the verdict without
    opening a menu. The badge row holds ~40 characters, so it carries the chip;
    the sentence and the element's wording stay on the surfaces with room."""

    def _flags_after(self, failure: VideoFailure) -> dict:
        app = _make_visual_app(_TornMarker([(0.0, 0.0, 0.0)]), controlled=False)
        app._video_receiver.status_marker = SimpleNamespace(
            snapshot=lambda: SimpleNamespace(
                is_connected=failure is VideoFailure.NONE,
                reconnect_attempt=0,
                error_message="",
                failure=failure,
                source_name="CAM1",
            )
        )
        flags: dict = {}
        app._runtime_services = SimpleNamespace(_status_flags=flags)
        build_marker_visual_state(
            app,
            system_stats=None,
            person_detector=None,
            cam_params_buffer=np.zeros(7),
            dt=1.0 / 60.0,
        )
        return flags

    def test_a_failure_raises_a_badge_row(self) -> None:
        assert self._flags_after(VideoFailure.UNREACHABLE)["video_failure"] == ("error", "Video: Unreachable")

    def test_the_row_names_the_failure_not_just_that_there_is_one(self) -> None:
        assert self._flags_after(VideoFailure.UNAUTHORIZED)["video_failure"] == ("error", "Video: Login rejected")

    def test_a_healthy_feed_clears_the_row(self) -> None:
        assert self._flags_after(VideoFailure.NONE)["video_failure"] is None

    def test_an_unconfigured_source_is_not_alarmed_about(self) -> None:
        """Nothing is broken; the operator has not finished setting up."""
        assert self._flags_after(VideoFailure.NOT_CONFIGURED)["video_failure"] is None


class TestASourceOverTheLimitsReachesTheTopRightBadge:
    """A feed past Full HD or 30 fps is an error row naming what is over."""

    def _build(self, reading: SourceReading | None) -> OverlayState:
        app = _make_visual_app(_TornMarker([(0.0, 0.0, 0.0)]), controlled=False)
        app._video_receiver.source_limits = reading
        app._runtime_services = SimpleNamespace(_status_flags={})
        return build_marker_visual_state(
            app,
            system_stats=None,
            person_detector=None,
            cam_params_buffer=np.zeros(7),
            dt=1.0 / 60.0,
        )

    def _rows(self, reading: SourceReading | None) -> list[tuple[str, str, str]]:
        return [row for row in self._build(reading).status_flags if row[0] == "video_limits"]

    def test_both_causes_share_one_row(self) -> None:
        reading = SourceReading(3840, 2160, 60.0, (OverLimit.RESOLUTION, OverLimit.FRAME_RATE))
        assert self._rows(reading) == [("video_limits", "Video 3840×2160 > Full HD, 60 fps > 30 fps", "error")]

    def test_a_rate_alone_is_named(self) -> None:
        reading = SourceReading(1920, 1080, 50.0, (OverLimit.FRAME_RATE,))
        assert self._rows(reading) == [("video_limits", "Video 50 fps > 30 fps", "error")]

    @pytest.mark.parametrize(
        "reading", [None, SourceReading(1920, 1080, 30.0, ()), SourceReading(0, 0, None, ())], ids=str
    )
    def test_a_source_within_the_limits_raises_no_row(self, reading: SourceReading | None) -> None:
        assert self._rows(reading) == []

    def test_the_row_clears_when_the_source_comes_within(self) -> None:
        app = _make_visual_app(_TornMarker([(0.0, 0.0, 0.0)]), controlled=False)
        flags: dict = {}
        app._runtime_services = SimpleNamespace(_status_flags=flags)

        def build() -> None:
            build_marker_visual_state(
                app, system_stats=None, person_detector=None, cam_params_buffer=np.zeros(7), dt=1.0 / 60.0
            )

        app._video_receiver.source_limits = SourceReading(3840, 2160, None, (OverLimit.RESOLUTION,))
        build()
        assert flags["video_limits"] == ("error", "Video 3840×2160 > Full HD")
        app._video_receiver.source_limits = None
        build()
        assert flags["video_limits"] is None

    def test_the_row_is_drawn_as_an_error_box(self) -> None:
        state = self._build(SourceReading(3840, 2160, None, (OverLimit.RESOLUTION,)))
        cr = FakeCairo()
        draw_status_badge(FakeRenderer(state=state), cr, state, 1920, 1080)
        assert "Video 3840×2160 > Full HD" in cr.show_text_strings()
        assert ("rgba", *COLOR_WARNING_FILL) in cr.calls


class TestPowerWarningReachesTheTopRightBadge:
    """A dip in the supply or a throttled CPU is an error row in the top right,
    held past the last active reading so a single dip is still seen."""

    def _collector(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, now: list[float]) -> SystemStatsCollector:
        monkeypatch.setattr(stats_module.psutil, "cpu_percent", lambda interval=None: 0.0)
        monkeypatch.setattr(stats_module.psutil, "virtual_memory", lambda: SimpleNamespace(percent=0.0))
        monkeypatch.setattr(stats_module, "get_local_ipv4_addresses", lambda: set())
        monkeypatch.setattr(stats_module, "get_primary_local_ipv4", lambda default="N/A": "N/A")
        monkeypatch.setattr(stats_module, "get_iface_for_ip", lambda _ip: "")
        hwmon = tmp_path / "hwmon0"
        hwmon.mkdir()
        (hwmon / "name").write_text("rpi_volt\n")
        (hwmon / "in0_lcrit_alarm").write_text("1\n")
        return SystemStatsCollector(power=PowerMonitor(hwmon_root=tmp_path), clock=lambda: now[0])

    def _build(self, collector: object) -> OverlayState:
        app = _make_visual_app(_TornMarker([(0.0, 0.0, 0.0)]), controlled=False)
        app._runtime_services = SimpleNamespace(_status_flags={})
        return build_marker_visual_state(
            app,
            system_stats=collector,
            person_detector=None,
            cam_params_buffer=np.zeros(7),
            dt=1.0 / 60.0,
        )

    def test_the_row_shows_while_active_and_goes_after_the_hold(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        now = [10.0]
        collector = self._collector(monkeypatch, tmp_path, now)
        row = ("power", "Power supply under voltage", "error")
        assert row in self._build(collector).status_flags

        (tmp_path / "hwmon0" / "in0_lcrit_alarm").write_text("0\n")
        now[0] = 10.0 + WARNING_HOLD_S - 1.0
        assert row in self._build(collector).status_flags

        now[0] = 10.0 + WARNING_HOLD_S
        assert [r for r in self._build(collector).status_flags if r[0] == "power"] == []

    def test_the_row_is_drawn_as_an_error_box(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        state = self._build(self._collector(monkeypatch, tmp_path, [10.0]))
        cr = FakeCairo()
        draw_status_badge(FakeRenderer(state=state), cr, state, 1920, 1080)
        assert "Power supply under voltage" in cr.show_text_strings()
        assert ("rgba", *COLOR_WARNING_FILL) in cr.calls

    @pytest.mark.parametrize(
        "collector",
        [None, SimpleNamespace(update=lambda: SystemStats())],
        ids=["no-collector", "not-a-pi"],
    )
    def test_a_host_without_a_reading_shows_nothing(self, collector: object) -> None:
        assert [r for r in self._build(collector).status_flags if r[0] == "power"] == []


class TestNetworkScreenHeadline:
    def test_an_open_interface_is_headlined_by_label_then_name(self, monkeypatch) -> None:
        from openfollow.runtime import app_modes_network as anm

        monkeypatch.setattr(anm, "build_pi_network_rows", lambda _app: [])
        app = SimpleNamespace(
            _pi_network_active=True,
            _pi_network_open_iface="enx9c69d3ac16ab",
            _config=SimpleNamespace(interface_labels={"enx9c69d3ac16ab": "Lighting"}),
        )
        state = OverlayState()
        _populate_pi_network_overlay(app, state)
        assert state.pi_network.title == "Network Interface: Lighting (enx9c69d3ac16ab)"

    def test_an_unlabelled_interface_is_headlined_by_name(self, monkeypatch) -> None:
        from openfollow.runtime import app_modes_network as anm

        monkeypatch.setattr(anm, "build_pi_network_rows", lambda _app: [])
        app = SimpleNamespace(_pi_network_active=True, _pi_network_open_iface="eth0")
        state = OverlayState()
        _populate_pi_network_overlay(app, state)
        assert state.pi_network.title == "Network Interface: eth0"

    def test_the_list_has_no_interface_headline(self, monkeypatch) -> None:
        from openfollow.runtime import app_modes_network as anm

        monkeypatch.setattr(anm, "build_pi_network_rows", lambda _app: [])
        state = OverlayState()
        _populate_pi_network_overlay(SimpleNamespace(_pi_network_active=True), state)
        assert state.pi_network.title == ""


class TestPredictionBindingsInTheHelp:
    """The help names the Prediction Profile keys and buttons only while output prediction runs."""

    @staticmethod
    def _labels(*, feature: bool) -> tuple[dict[str, str], dict[str, str]]:
        app = _make_visual_app(_TornMarker([(0.0, 0.0, 0.0)]), controlled=False)
        cc = app._config.controller
        cc.key_prediction_up, cc.key_prediction_down = "u", "j"
        cc.btn_prediction_up, cc.btn_prediction_down = "A", "B"
        if not feature:
            app._config.ui.shown_features = []
        state = build_marker_visual_state(
            app, system_stats=None, person_detector=None, cam_params_buffer=np.zeros(7), dt=1.0 / 60.0
        )
        return state.keyboard_labels, state.button_labels

    def test_the_bindings_reach_the_help_while_the_feature_runs(self) -> None:
        keys, buttons = self._labels(feature=True)
        assert (keys["prediction_up"], keys["prediction_down"]) == ("u", "j")
        assert (buttons["prediction_up"], buttons["prediction_down"]) == ("A", "B")

    def test_no_binding_reaches_the_help_while_the_feature_is_off(self) -> None:
        keys, buttons = self._labels(feature=False)
        assert (keys["prediction_up"], keys["prediction_down"]) == ("", "")
        assert (buttons["prediction_up"], buttons["prediction_down"]) == ("", "")


class TestPathsOnTheOperatorScreen:
    """Paths reach the overlay, the status corner and the help only while paths run."""

    @staticmethod
    def _app(*, enabled: bool = True, show: bool = True, mouse3d: bool = False):  # noqa: ANN205
        from openfollow.configuration import PathConfig, PathPointConfig, PathsConfig
        from openfollow.paths.engine import PathEngine

        app = _make_visual_app(_TornMarker([(0.0, 0.0, 0.0)]), controlled=False)
        app._config.paths = PathsConfig(
            show_paths=show,
            paths=[PathConfig(name="cross", active=True, points=[PathPointConfig(0, 0, 0), PathPointConfig(1, 0, 0)])],
        )
        cc = app._config.controller
        cc.key_pathfinder, cc.key_toggle_paths = "p", "o"
        cc.btn_pathfinder, cc.btn_toggle_paths = "A", "Y"
        app._config.mouse3d.btn_pathfinder = 2
        app._config.mouse3d.enabled = mouse3d
        app._paths = PathEngine()
        app._paths.reload(app._config.paths, enabled=enabled)
        app._runtime_services = SimpleNamespace(_status_flags={})
        return app

    @staticmethod
    def _state(app):  # noqa: ANN001, ANN205
        return build_marker_visual_state(
            app,
            system_stats=None,
            person_detector=None,
            cam_params_buffer=np.zeros(7),
            dt=1.0 / 60.0,
        )

    def test_the_ways_a_marker_can_turn_reach_the_overlay(self) -> None:
        app = self._app()
        arrow = ((0.25, 0.0, 0.0), (0.55, 0.0, 0.0))
        app._paths.switch_arrows = lambda: [arrow]
        assert self._state(app).path_arrows == [arrow]

    @pytest.mark.parametrize("change", [{"show": False}, {"enabled": False}], ids=["hidden", "experimental-off"])
    def test_hidden_paths_show_no_turns(self, change: dict) -> None:
        app = self._app(**change)
        app._paths.switch_arrows = lambda: [((0.0, 0.0, 0.0), (0.3, 0.0, 0.0))]
        assert self._state(app).path_arrows == []

    def test_active_paths_reach_the_overlay(self) -> None:
        app = self._app()
        app._paths.press(1, (0.5, 0.5, 0.0))
        state = self._state(app)
        assert state.show_paths is True
        [(curve, ends, locked)] = state.path_lines
        assert (curve[0], curve[-1], locked) == ((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), True)
        assert ends == [((0.0, 0.0, 0.0), (0.5, 0.0, 0.0), False), ((1.0, 0.0, 0.0), (0.5, 0.0, 0.0), False)]

    @pytest.mark.parametrize(("enabled", "show"), [(False, True), (True, False)])
    def test_nothing_is_drawn_while_paths_are_off_or_hidden(self, enabled: bool, show: bool) -> None:
        state = self._state(self._app(enabled=enabled, show=show))
        assert state.show_paths is False
        assert state.path_lines == []

    def test_an_app_without_paths_draws_none(self) -> None:
        app = self._app()
        del app._paths
        state = self._state(app)
        assert (state.show_paths, state.path_lines) == (False, [])
        assert state.keyboard_labels["pathfinder"] == ""

    def test_recording_shows_a_blue_row_in_the_status_corner(self) -> None:
        app = self._app()
        app._paths.record("cross", app._config.paths)
        self._state(app)
        assert app._runtime_services._status_flags["path_recording"] == ("info", "Recording path cross: 2 points")

    def test_the_row_is_cleared_while_paths_are_off(self) -> None:
        app = self._app(enabled=False)
        app._runtime_services._status_flags["path_recording"] = ("info", "stale")
        self._state(app)
        assert app._runtime_services._status_flags["path_recording"] is None

    def test_help_names_the_path_bindings_only_while_paths_run(self) -> None:
        on = self._state(self._app())
        assert (on.keyboard_labels["pathfinder"], on.keyboard_labels["toggle_paths"]) == ("p", "o")
        assert (on.button_labels["pathfinder"], on.button_labels["toggle_paths"]) == ("A", "Y")
        off = self._state(self._app(enabled=False))
        assert (off.keyboard_labels["pathfinder"], off.button_labels["toggle_paths"]) == ("", "")

    def test_3d_mouse_help_names_the_path_buttons_only_while_paths_run(self) -> None:
        on_app = self._app(mouse3d=True)
        on_app._input_manager = SimpleNamespace(
            get_marker_gamepad_speeds=dict,
            get_controller_info=list,
            identify_flash_marker=lambda: None,
            take_stick_moves=lambda: {},
            marker_cycle_active=lambda: True,
            is_keyboard_connected=lambda: False,
            mouse3d_manager=SimpleNamespace(connected=True),
        )
        off_app = self._app(enabled=False, mouse3d=True)
        off_app._input_manager = on_app._input_manager
        assert self._state(on_app).mouse3d_buttons["pathfinder"] == 2
        assert "pathfinder" not in self._state(off_app).mouse3d_buttons


# --------------------------------------------------------------------------- #
# Floor height: config -> overlay state
# --------------------------------------------------------------------------- #


def test_a_marker_stands_on_the_main_grid_s_height() -> None:
    from openfollow.configuration import AppConfig
    from openfollow.runtime.overlay_draw_scene import floor_z

    cfg = AppConfig()
    cfg.grid.z_offset = -0.9
    assert floor_z(build_initial_overlay_state(cfg)) == -0.9


def test_without_a_grid_a_marker_stands_at_zero() -> None:
    from openfollow.runtime.overlay_draw_scene import floor_z
    from openfollow.runtime.overlay_state import OverlayState

    assert floor_z(OverlayState(grid_config=None)) == 0.0
