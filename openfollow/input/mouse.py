# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Mouse input handler for marker control.

Left-click on a marker's ground circle takes control of that marker;
right-click releases. While held, pointer movement unprojects screen
coordinates onto the stage floor plane and steers the marker toward
them, keeping the distance it was grabbed at. The scroll wheel adjusts
the marker's Z (height) axis.

Double right-clicking resets the controlled marker to the default position
and releases it (``mouse_double_click_reset``) – right-click is the release
button, and a reset releases too.

Steering refinements (all configurable on ``ControllerConfig``):
- ``mouse_hysteresis_px`` – a pixel deadband on the cursor so hand-tremor
  doesn't wiggle the marker.
- ``mouse_smoothing`` – an EMA glide toward the cursor target, applied
  every frame by :meth:`MouseHandler.update`. ``0`` = instant (no smoothing),
  higher = smoother/laggier.
- ``mouse_max_y`` – cap the upstage (Y+) target so a move near the camera
  horizon, where the unprojected Y runs away, can't fling the marker upstage.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, NamedTuple

import numpy as np

from openfollow.configuration import effective_lens
from openfollow.input.parking import is_parked, select
from openfollow.input.touch_remote import holds
from openfollow.runtime import paths_runtime
from openfollow.runtime.services_detection_pin import (
    get_or_create_manual_marker,
    is_assist_controlled,
)
from openfollow.scene.solver import (
    CONE_RING_SEGMENTS,
    GROUND_RING_SEGMENTS,
    apply_overlay_distortion,
    camera_params,
    ground_circle_world_ring,
    invert_overlay_distortion,
    project_points,
    unproject_to_plane,
)
from openfollow.window import picture_on_screen
from openfollow.zones.geometry import point_in_polygon

if TYPE_CHECKING:
    import numpy.typing as npt

    from openfollow.app import OpenFollowApp
    from openfollow.psn.marker import Marker

logger = logging.getLogger(__name__)

# GTK button constants
_BUTTON_LEFT = 1
_BUTTON_RIGHT = 3

# Minimum grab radius (screen px) around a marker's projected ground-circle
# centre, so a small or distant circle stays clickable as a touch target.
_MIN_GRAB_PX = 14.0

# Below this world-distance the EMA glide is treated as settled and snapped to
# the target, so idle frames stop rewriting the marker position.
_SETTLE_EPS = 1e-4

# Smoothing is configured as 0 = instant, higher = smoother; the glide alpha is
# ``1 - mouse_smoothing``. This floor keeps the maximum (1.0) very-smooth but
# still converging, so the marker never freezes short of the target.
_MIN_GLIDE_ALPHA = 0.01

# Wheel-Z rate limit, in whole clicks: a burst goes through at once (a ratcheted
# flick batches up to three), then at most this many a second. A free-spinning
# wheel reports hundreds of clicks for one flick; the excess is dropped, not
# queued, so Z stops when the wheel does.
_WHEEL_BURST_CLICKS = 3.0
_WHEEL_CLICKS_PER_S = 10.0

# Double-click window: a second right-click within this many seconds and pixels
# of the first counts as a double right-click (reset to default).
_DOUBLE_CLICK_S = 0.4
_DOUBLE_CLICK_PX = 8.0


class _View(NamedTuple):
    """The camera, as the solver's 7-float buffer, and where its picture is on screen."""

    camera: npt.NDArray[np.float64]
    x: int
    y: int
    w: int
    h: int


class MouseHandler:
    """Translates mouse events into absolute marker positions.

    Control is grabbed by left-clicking a marker's ground circle and released
    with a right-click. Pointer moves record a target (after the pixel
    hysteresis deadband); :meth:`update` glides the marker toward it each frame.
    """

    def __init__(self, app: OpenFollowApp) -> None:
        self._app = app
        self._active: bool = False
        # Hysteresis baseline: last cursor point that passed the deadband.
        self._anchor_screen: tuple[float, float] | None = None
        # EMA target (world x, y) and the current smoothed world position.
        self._target_world: tuple[float, float] | None = None
        self._smooth_world: tuple[float, float] | None = None
        # The floor the grabbed marker stood on: the cursor is read on it for the whole drag.
        self._drag_floor_z: float | None = None
        # Where the marker stood from the cursor at the grab, kept for the whole drag: in screen px before
        # unprojecting, and in metres after it.
        self._grab_px: tuple[float, float] = (0.0, 0.0)
        self._grab_world: tuple[float, float] = (0.0, 0.0)
        # A parked marker the mouse grabbed: it steers that one and leaves the selection alone.
        self._parked_grab: int | None = None
        # Last right-click for double-click (reset) detection:
        # (time, x, y, released_active) – the bool records whether that click
        # released an active mouse grab, so reset only arms after real control.
        self._last_rclick: tuple[float, float, float, bool] | None = None
        # Monotonic clock, injectable so tests can drive double-click timing.
        self._clock = time.monotonic
        self._wheel_budget = _WHEEL_BURST_CLICKS
        self._wheel_refilled_at: float | None = None
        # Pre-allocated NumPy buffer (same pattern as services_detection_pin)
        self._screen_buffer = np.zeros((1, 2), dtype=np.float64)
        # Buttons held while the surface is locked, for its left + right unlock hold.
        self._locked_buttons: set[int] = set()

    @property
    def active(self) -> bool:
        return self._active

    def keep_grab(self, marker_id: int) -> None:
        """Stay on ``marker_id`` when it is the mouse's marker and the selection is about to move off it.

        Sets ``_parked_grab`` even while nothing is dragged: then only a double right-click right after
        releasing this marker reads it (and resets this marker, the one let go), and the next grab replaces it.
        """
        if self._target_id() == marker_id:
            self._parked_grab = marker_id

    def _target_id(self) -> int | None:
        """The marker the mouse steers: a grabbed parked marker, else the selection."""
        return self._parked_grab if self._parked_grab is not None else self._app._selected_id

    def deactivate(self) -> None:
        """Disarm mouse control without a right-click.

        Called when ``mouse_enabled`` is toggled off mid-session so a stale
        ``_active`` can't snap the marker to the cursor on the first pointer
        event after it's re-enabled.
        """
        if self._active:
            self._active = False
            self._reset_tracking()
            logger.info("Mouse input deactivated (mouse control disabled)")

    def release(self) -> None:
        """Let go of the grabbed marker without a right-click, as the Surface Lock does."""
        if self._active:
            logger.info("Mouse input deactivated (surface locked)")
        self._active = False
        self._reset_tracking()
        self._last_rclick = None
        self._locked_buttons.clear()

    def grabs(self, marker_id: int) -> bool:
        """Whether the mouse holds ``marker_id``."""
        return self._active and self._target_id() == marker_id

    def yield_marker(self, marker_id: int) -> None:
        """Let go of ``marker_id`` when another device moves or resets it, so the grab never holds it back."""
        if self.grabs(marker_id):
            self._active = False
            self._reset_tracking()
            logger.info("Mouse let go of marker %s: another input moves it", marker_id)

    def note_locked_button(self, button: int, down: bool) -> None:
        """A button edge while the surface is locked: tracked for the unlock, never acted on."""
        if down:
            self._locked_buttons.add(button)
        else:
            self._locked_buttons.discard(button)

    @property
    def unlock_buttons_held(self) -> int:
        """How many of left and right are held while locked."""
        return len({_BUTTON_LEFT, _BUTTON_RIGHT} & self._locked_buttons)

    def on_pointer_down(
        self,
        x: float,
        y: float,
        button: int,
    ) -> bool:
        """Handle button press. Returns True if consumed."""
        if button == _BUTTON_LEFT:
            return self._grab(x, y)
        if button == _BUTTON_RIGHT:
            return self._handle_right_click(x, y)
        return False

    def on_pointer_move(self, x: float, y: float) -> bool:
        """Record the latest cursor target. Returns True if consumed."""
        if not self._active:
            return False
        threshold = self._app._config.controller.mouse_hysteresis_px
        if self._anchor_screen is not None and threshold > 0.0:
            ax, ay = self._anchor_screen
            if math.hypot(x - ax, y - ay) < threshold:
                # Below the deadband – swallow the move so tremor can't wiggle
                # the marker, but keep the existing target.
                return True
        point = self._unproject(x + self._grab_px[0], y + self._grab_px[1])
        if point is None:
            return True
        world = (point[0] + self._grab_world[0], point[1] + self._grab_world[1])
        max_y = self._app._config.controller.mouse_max_y
        if max_y > 0.0 and world[1] > max_y:
            # Target past the upstage (Y+) limit, e.g. near the camera horizon
            # where the unprojected Y runs away – hold the last position.
            return True
        # Commit: the cursor cleared the deadband AND maps to a valid target, so
        # this is the new hysteresis baseline. Advancing the anchor on a rejected
        # or off-plane move would strand it and deadband later corrections.
        self._anchor_screen = (x, y)
        self._target_world = world
        return True

    def on_pointer_up(
        self,
        x: float,
        y: float,
        button: int,
    ) -> bool:
        """Handle button release. Returns True if consumed."""
        # No action needed on release – control persists until right-click.
        return False

    def on_wheel(self, dy: float) -> bool:
        """Adjust Z height of the controlled marker. True if consumed."""
        if not self._active:
            return False
        cfg = self._app._config.controller
        if not cfg.mouse_wheel_z_enabled:
            return False
        marker = self._get_selected_marker()
        if marker is None:
            return False
        paths = getattr(self._app, "_paths", None)
        if paths is not None and paths.is_locked(self._target_id()):
            # A locked marker's height is its path's.
            return True
        clicks = self._take_wheel_clicks(abs(dy))
        if clicks:
            x, y, z = marker.pos
            # ``dy`` is sign-normalised at the emit site so scrolling UP is
            # positive on both smooth- and discrete-scroll devices; invert flips it.
            sign = -1.0 if cfg.mouse_wheel_invert else 1.0
            marker.set_pos(x, y, z + sign * math.copysign(clicks, dy) * cfg.mouse_wheel_z_step)
        return True

    def _take_wheel_clicks(self, wanted: float) -> float:
        """Whole clicks the wheel rate limit lets through now, out of ``wanted``."""
        now = self._clock()
        if self._wheel_refilled_at is not None:
            refill = (now - self._wheel_refilled_at) * _WHEEL_CLICKS_PER_S
            self._wheel_budget = min(_WHEEL_BURST_CLICKS, self._wheel_budget + refill)
        self._wheel_refilled_at = now
        granted = float(math.floor(min(wanted, self._wheel_budget) + 1e-9))
        self._wheel_budget -= granted
        return granted

    def update(self) -> None:
        """Glide the controlled marker toward the cursor target.

        Runs every frame (the frame clock) so smoothing advances independent of
        pointer-event rate and settles on the target when the cursor stops.
        ``mouse_smoothing`` is the per-frame smoothing amount (0 = instant,
        higher = smoother); the glide alpha is ``1 - mouse_smoothing``.
        """
        if not self._active:
            return
        app = self._app
        if not app._config.controller.mouse_enabled:
            return
        paths = getattr(app, "_paths", None)
        target = self._target_id()
        if paths is not None and paths.is_locked(target):
            # Locked onto a path while held: the path has the marker now, so let go of it.
            self._active = False
            logger.info("Mouse let go of marker %s: it is locked onto a path", target)
            return
        if holds(app, target):
            # The touch remote took the marker: drop the drag so it never glides back on release.
            self._active = False
            self._reset_tracking()
            logger.info("Mouse let go of marker %s: the touch remote holds it", target)
            return
        marker = self._get_selected_marker()
        if marker is None or self._target_world is None:
            return
        tx, ty = self._target_world
        alpha = max(1.0 - app._config.controller.mouse_smoothing, _MIN_GLIDE_ALPHA)
        if self._smooth_world is None:
            mx, my, _ = marker.pos
            self._smooth_world = (mx, my)
        sx, sy = self._smooth_world
        nx = sx + alpha * (tx - sx)
        ny = sy + alpha * (ty - sy)
        if alpha >= 1.0 or (abs(nx - tx) < _SETTLE_EPS and abs(ny - ty) < _SETTLE_EPS):
            nx, ny = tx, ty
        self._smooth_world = (nx, ny)
        cur_x, cur_y, cur_z = marker.pos
        if abs(nx - cur_x) > 1e-9 or abs(ny - cur_y) > 1e-9:
            # Marker positions are PSN-absolute – same frame as the
            # unproject output, the renderer, the zone engine, and outbound
            # PSN packets. Keep existing Z – the scroll wheel owns it.
            marker.set_pos(nx, ny, cur_z)

    # ------------------------------------------------------------------

    def _reset_tracking(self) -> None:
        self._anchor_screen = None
        self._target_world = None
        self._smooth_world = None

    def _grab(self, x: float, y: float) -> bool:
        """Take control of the marker whose ground circle is under the cursor.

        Returns True (consumed) only when a marker is grabbed; a click on empty
        space is a no-op so it can't snap a marker to the cursor.
        """
        found = self._hit_test(x, y)
        if found is None or holds(self._app, found[0]):
            return False
        marker_id, marker_xy, centre = found
        # The mouse moves markers freely: a grab takes the marker off its path where it stands.
        paths_runtime.release(self._app, marker_id)
        if is_parked(self._app, marker_id):
            self._parked_grab = marker_id
        else:
            self._parked_grab = None
            select(self._app, marker_id)
        self._active = True
        grabbed = self._app._server.get_marker(marker_id) if self._app._server is not None else None
        # On its ring's plane: the stage plane raised by a zone's lift, as drawn.
        self._drag_floor_z = self._app._config.grid.z_offset + grabbed.lift if grabbed is not None else None
        self._anchor_screen = (x, y)
        self._keep_distance(x, y, marker_xy, centre)
        # No target until the first move, so the grab itself never yanks the
        # marker to the click. ``update`` seeds the glide from the marker's
        # current position the first time a move sets a target.
        self._target_world = None
        self._smooth_world = None
        # A fresh grab disarms any pending double-right-click: the reset window
        # must not straddle two separate grab/release cycles.
        self._last_rclick = None
        logger.info("Mouse grabbed marker %s", marker_id)
        return True

    def _keep_distance(self, x: float, y: float, marker_xy: tuple[float, float], centre: tuple[float, float]) -> None:
        """Note how far a marker, its floor point drawn at ``centre``, stands from a grab at ``(x, y)``.

        A grab inside the ring keeps that spot of the ring under the cursor. One that only hit the minimum
        grab area keeps its few pixels instead: far upstage they span metres of floor, which would part the
        marker from the cursor on the way downstage.
        """
        self._grab_px = self._grab_world = (0.0, 0.0)
        mx, my = marker_xy
        point = self._unproject(x, y)
        on, radius, _segments = self._drawn_ring()
        if point is None or not on or math.hypot(point[0] - mx, point[1] - my) > radius:
            cx, cy = centre
            self._grab_px = (cx - x, cy - y)
            point = self._unproject(cx, cy) or marker_xy
        self._grab_world = (mx - point[0], my - point[1])

    def _handle_right_click(self, x: float, y: float) -> bool:
        """Right-click releases control; a double right-click also resets.

        Right-click is the release button, and a reset releases too, so a second
        right-click within the double-click window resets the controlled marker
        to its default position (when ``mouse_double_click_reset`` is set). The
        reset only arms when the first click of the pair released an active mouse
        grab, so two stray right-clicks (e.g. while steering by keyboard) can't
        reset a marker the mouse wasn't controlling.
        """
        prior_released = self._last_rclick is not None and self._last_rclick[3]
        if (
            self._is_double_right_click(x, y)
            and prior_released
            and self._app._config.controller.mouse_double_click_reset
        ):
            self._reset_to_default()
            self._active = False
            self._reset_tracking()
            self._last_rclick = None  # consume the sequence; no triple-trigger
            return True
        was_active = self._active
        self._last_rclick = (self._clock(), x, y, was_active)
        if was_active:
            self._active = False
            self._reset_tracking()
            logger.info("Mouse input deactivated")
            return True
        return False

    def _is_double_right_click(self, x: float, y: float) -> bool:
        last = self._last_rclick
        if last is None:
            return False
        t0, x0, y0, _released = last
        return (self._clock() - t0) <= _DOUBLE_CLICK_S and math.hypot(x - x0, y - y0) <= _DOUBLE_CLICK_PX

    def _reset_to_default(self) -> None:
        """Reset the controlled marker to the configured default position."""
        marker = self._get_selected_marker()
        if marker is None:
            return
        target = self._target_id()
        paths_runtime.release(self._app, target)
        marker.set_pos(*self._app._get_default_marker_position())
        # Drop any pending glide so ``update`` doesn't drag it back.
        self._target_world = None
        self._smooth_world = None
        logger.info("Mouse double-click reset marker %s to default", target)

    def _get_selected_marker(self) -> Marker | None:
        """Return the marker mouse control should steer, or None.

        In detection assist mode the selected marker's input is redirected to
        its manual ghost anchor (the detection pin owns the registered marker
        as the AI-corrected output), so mouse drag + wheel-Z move the anchor.
        """
        app = self._app
        target = self._target_id()
        if target is None or holds(app, target):
            return None
        if is_assist_controlled(app, target):
            return get_or_create_manual_marker(app, target)
        if app._server is None:
            return None
        return app._server.get_marker(target)

    def _view_inputs(self) -> _View | None:
        """The camera and where its picture is on screen, or None if unusable."""
        app = self._app
        if app._camera is None:  # pragma: no cover
            # Mouse events only flow once the canvas (and camera) are wired up;
            # the None arm is unreachable at runtime but keeps the type checker
            # honest – treat it as a defensive no-op rather than ``assert``.
            return None
        # In the coordinate space of pointer events (window client pixels),
        # not the video's native resolution.
        x, y, w, h = picture_on_screen(app)
        if w <= 0 or h <= 0:
            return None
        return _View(camera_params(app._camera.to_config()), x, y, w, h)

    def _drawn_ring(self) -> tuple[bool, float, int]:
        """Whether a ring is drawn around a marker's floor point, its radius in metres and its segments."""
        cfg = self._app._config.marker
        if cfg.marker_style == "cone":
            return True, cfg.cone_base_diameter / 2.0, CONE_RING_SEGMENTS
        return cfg.ground_circle, cfg.ground_circle_size, GROUND_RING_SEGMENTS

    def _to_screen(self, view: _View, world: Sequence[Sequence[float]]) -> npt.NDArray[np.float64]:
        """Stage points as the overlay draws them: projected, then bowed by the lens (identity without one)."""
        w, h = float(view.w), float(view.h)
        points = project_points(view.camera, np.array(world, dtype=np.float64), w, h)
        return apply_overlay_distortion(points, w, h, *effective_lens(self._app._config)) + (view.x, view.y)

    def _unproject(self, x: float, y: float) -> tuple[float, float] | None:
        """Unproject a screen point onto the stage plane; None if off-plane."""
        view = self._view_inputs()
        if view is None:
            return None
        w, h = float(view.w), float(view.h)
        self._screen_buffer[0, 0] = x - view.x
        self._screen_buffer[0, 1] = y - view.y
        # The cursor lands on the (lens-distorted) video, so undistort it back to
        # the pinhole frame before unprojecting. Identity when no lens distortion
        # is configured. The lens lives on the config (the Camera object is pinhole).
        lens = effective_lens(self._app._config)
        screen = invert_overlay_distortion(self._screen_buffer, w, h, *lens)
        plane_z = self._app._config.grid.z_offset if self._drag_floor_z is None else self._drag_floor_z
        world = unproject_to_plane(view.camera, screen, w, h, plane_z)
        if not np.all(np.isfinite(world[0])):
            return None
        return float(world[0, 0]), float(world[0, 1])

    def _hit_test(self, x: float, y: float) -> tuple[int, tuple[float, float], tuple[float, float]] | None:
        """The controlled marker whose ground circle is under (x, y), where it stands and where that is drawn.

        Tests the click against each marker's projected ground-circle polygon
        (falling back to a fixed pixel radius when the circle is too small or
        rendered off), and picks the marker whose centre is nearest the click.
        """
        app = self._app
        if app._server is None:
            return None
        view = self._view_inputs()
        # Nothing of the stage is drawn on the black bars beside the picture.
        if view is None or not (0 <= x - view.x <= view.w and 0 <= y - view.y <= view.h):
            return None
        cfg = app._config
        # The grab area is the ring that is drawn, on the floor it is drawn on:
        # the cone's base ring in cone style, else the ground circle.
        gc_on, gc_size, ring_segments = self._drawn_ring()
        best: tuple[int, tuple[float, float], tuple[float, float]] | None = None
        best_dist = float("inf")
        for marker_id in app._controlled_ids:
            marker = app._server.get_marker(marker_id)
            if marker is None:
                continue
            # Under assist the solid marker is drawn at the anchor, on the output's floor.
            anchor = app._assist_manual.get(marker_id) if is_assist_controlled(app, marker_id) else None
            mx, my, _ = (anchor or marker).pos
            z_off = cfg.grid.z_offset + marker.lift
            center = self._to_screen(view, [(mx, my, z_off)])[0]
            if not np.all(np.isfinite(center)):
                continue
            cx, cy = float(center[0]), float(center[1])
            dist = math.hypot(x - cx, y - cy)
            hit = False
            if gc_on and gc_size > 0.0:
                ring = ground_circle_world_ring(mx, my, z_off, gc_size, segments=ring_segments)
                ring_scr = self._to_screen(view, ring)
                finite = ring_scr[np.all(np.isfinite(ring_scr), axis=1)]
                if len(finite) >= 3:
                    polygon = [(float(px), float(py)) for px, py in finite]
                    hit = point_in_polygon(x, y, polygon)
            if not hit and dist <= _MIN_GRAB_PX:
                hit = True
            if hit and dist < best_dist:
                best_dist = dist
                best = (marker_id, (mx, my), (cx, cy))
        return best
