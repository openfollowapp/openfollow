# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Tests for the detection-pinning helper.

In ``replace`` mode the helper snaps the single resolved marker onto a
visually-tracked detection with velocity prediction + EMA smoothing. In
``assist`` mode it refines *every* controlled marker toward the person
nearest that marker's operator-steered ghost anchor. Per-marker smoothing
state lives on ``app._detection_pin_states``; there is no ``pin_state``
kwarg.

These tests drive the helper through a ``SimpleNamespace`` app graph (no
GTK, no GStreamer) and a deterministic stub detector so we can assert on
the exact update rule without flakiness.
"""

from __future__ import annotations

from itertools import pairwise
from types import SimpleNamespace

import numpy as np
import pytest

from openfollow.configuration import (
    CameraConfig,
    DetectionConfig,
    GridConfig,
    PathConfig,
    PathPointConfig,
    PathsConfig,
    TriggerZoneConfig,
    TriggerZonesConfig,
    UiConfig,
)
from openfollow.paths.engine import PathEngine
from openfollow.runtime.frame_timing import NOMINAL_FRAME_DT
from openfollow.runtime.services_detection_pin import (
    DetectionPinState,
    _advance_smoothing,
    _get_pin_state,
    _prune_manual_markers,
    _prune_pin_states,
    apply_detection_pin,
    assist_active,
    detection_status,
    get_or_create_manual_marker,
    is_assist_controlled,
)

pytestmark = pytest.mark.unit


class _StubDetection:
    def __init__(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        track_id: int = -1,
        confidence: float = 0.9,
        age_s: float = 0.0,
    ) -> None:
        self.x1 = x1
        self.y1 = y1
        self.x2 = x2
        self.y2 = y2
        self.track_id = track_id
        self.confidence = confidence
        self.age_s = age_s


class _StubDetector:
    def __init__(  # noqa: ANN001
        self, detection, *, confidence_threshold: float = 0.2, coast_s: float = 0.5, available: bool = True
    ) -> None:
        self.tracked_detection = detection
        self.confidence_threshold = confidence_threshold
        self.coast_s = coast_s
        self.available = available


class _StubCamera:
    def __init__(self) -> None:
        # Camera looking straight down from 10m at origin – unproject_to_plane
        # becomes linear and predictable for the grid.
        self._cfg = CameraConfig(
            pos_x=0.0,
            pos_y=0.0,
            pos_z=10.0,
            pitch=-90.0,
            yaw=0.0,
            roll=0.0,
            fov=60.0,
        )

    def to_config(self) -> CameraConfig:
        return self._cfg


class _StubMarker:
    def __init__(self, marker_id: int = 0) -> None:
        self._pos = (0.0, 0.0, 0.0)
        self.marker_id = marker_id
        self.status = 1.0
        self.lift = 0.0

    @property
    def pos(self) -> tuple[float, float, float]:
        return self._pos

    def set_pos(self, x: float, y: float, z: float, *, status: float | None = None) -> None:
        self._pos = (x, y, z)
        if status is not None:
            self.status = status

    def set_status(self, status: float) -> None:
        self.status = status


class _StubServer:
    """Returns the same marker for any id – the single-marker default."""

    def __init__(self, marker) -> None:  # noqa: ANN001
        self._marker = marker

    def get_marker(self, _tid: int):  # noqa: ANN202
        return self._marker


class _MultiMarkerServer:
    """Returns a distinct marker per id (None for unknown ids)."""

    def __init__(self, by_id: dict[int, object]) -> None:
        self._by_id = by_id

    def get_marker(self, marker_id: int):  # noqa: ANN202
        return self._by_id.get(marker_id)


class _StubVideoReceiver:
    def __init__(self, resolution: tuple[int, int]) -> None:
        self.resolution = resolution
        self.showing_last_frame = False


def _make_app(
    *,
    detection_cfg: DetectionConfig | None = None,
    resolution: tuple[int, int] = (1920, 1080),
    marker: _StubMarker | None = None,
    server: object | None = None,
    selected_id: int | None = 0,
    controlled_ids: list[int] | None = None,
) -> SimpleNamespace:
    detection_cfg = detection_cfg or DetectionConfig(
        enabled=True,
        pin_mode="replace",
        smoothing=0.5,
        prediction=0.0,
    )
    grid = GridConfig()
    if server is None:
        marker = marker or _StubMarker()
        server = _StubServer(marker)
    return SimpleNamespace(
        _config=SimpleNamespace(
            detection=detection_cfg,
            grid=grid,
            camera=CameraConfig(),
            trigger_zones=TriggerZonesConfig(),
            ui=UiConfig(shown_features=["detection"]),
        ),
        _video_receiver=_StubVideoReceiver(resolution),
        _camera=_StubCamera(),
        _server=server,
        _assist_manual={},
        _detection_pin_states={},
        _detection_pin_mode=None,
        _selected_id=selected_id,
        # ``pin_marker_id`` looks at controlled_ids when the operator picks a
        # fixed ID. Default to a single-marker list matching ``selected_id``
        # (or empty when there's no selection).
        _controlled_ids=(
            controlled_ids if controlled_ids is not None else ([selected_id] if selected_id is not None else [])
        ),
    )


def _buffers():  # noqa: ANN202
    return (
        np.zeros(7, dtype=np.float64),
        np.zeros((1, 2), dtype=np.float64),
    )


def _run(app, detector, monkeypatch=None, *, unproject=None, **buffers_kw):  # noqa: ANN001, ANN202
    """Call ``apply_detection_pin`` with fresh buffers (no ``pin_state`` kwarg)."""
    cam, pt = _buffers()
    if unproject is not None:
        import openfollow.runtime.services_detection_pin as module

        assert monkeypatch is not None
        monkeypatch.setattr(module, "unproject_to_plane", unproject)
    apply_detection_pin(
        app,
        person_detector=detector,
        unproject_cam_buffer=cam,
        screen_point_buffer=pt,
        **buffers_kw,
    )


# ---------------------------------------------------------------------------
# Gating
# ---------------------------------------------------------------------------


def test_returns_early_when_detection_disabled() -> None:
    """``enabled=False`` is detection's only off switch: no marker writes, and
    every ghost + per-marker state is pruned so a later re-engage re-seeds."""
    cfg = DetectionConfig(enabled=False)
    app = _make_app(detection_cfg=cfg)
    marker = app._server.get_marker(0)
    before = marker.pos
    # Pre-existing leftover ghost + state must be cleared by the disabled path.
    from openfollow.psn import Marker

    app._assist_manual[1] = Marker(1, "")
    app._detection_pin_states[1] = DetectionPinState()

    _run(app, _StubDetector(_StubDetection(0.4, 0.4, 0.6, 0.6)))

    assert marker.pos == before
    assert app._assist_manual == {}
    assert app._detection_pin_states == {}


def test_noop_when_detector_is_none() -> None:
    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=0.5)
    app = _make_app(detection_cfg=cfg)
    marker = app._server.get_marker(0)
    before = marker.pos

    _run(app, None)

    assert marker.pos == before


def test_noop_when_no_tracked_detection() -> None:
    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=0.5)
    app = _make_app(detection_cfg=cfg)
    marker = app._server.get_marker(0)

    _run(app, _StubDetector(None))

    assert marker.pos == (0.0, 0.0, 0.0)
    # A driven marker still gets a state, but with no smoothing seeded.
    state = app._detection_pin_states.get(0)
    assert state is not None
    assert state.smooth_x is None and state.smooth_y is None


def test_noop_when_video_resolution_zero() -> None:
    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=0.5)
    app = _make_app(detection_cfg=cfg, resolution=(0, 0))

    _run(app, _StubDetector(_StubDetection(0.4, 0.4, 0.6, 0.6)))

    assert app._server.get_marker(0).pos == (0.0, 0.0, 0.0)


def test_noop_when_no_selected_marker() -> None:
    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=0.5)
    app = _make_app(detection_cfg=cfg, selected_id=None)

    _run(app, _StubDetector(_StubDetection(0.4, 0.4, 0.6, 0.6)))

    # No marker resolves -> nothing driven, no state created.
    assert app._detection_pin_states == {}


def test_noop_when_marker_missing() -> None:
    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=0.5)
    app = _make_app(detection_cfg=cfg, server=_MultiMarkerServer({}))

    _run(app, _StubDetector(_StubDetection(0.4, 0.4, 0.6, 0.6)))

    assert app._detection_pin_states == {}


# ---------------------------------------------------------------------------
# Replace mode – pin geometry
# ---------------------------------------------------------------------------


def _replace_cfg(**overrides) -> DetectionConfig:  # noqa: ANN003
    base = {"enabled": True, "pin_mode": "replace", "smoothing": 1.0, "prediction": 0.0}
    base.update(overrides)
    return DetectionConfig(**base)  # type: ignore[arg-type]


def test_pin_point_bottom_uses_box_y2(monkeypatch) -> None:
    app = _make_app(detection_cfg=_replace_cfg(pin_point="bottom"))
    detector = _StubDetector(_StubDetection(0.4, 0.2, 0.6, 0.8))
    marker = app._server.get_marker(0)
    recorded: dict[str, float] = {}

    def _stub_unproject(_params, screen_pt, _w, _h, plane_z):  # noqa: ANN001, ANN202
        recorded["plane_z"] = plane_z
        recorded["screen_y"] = float(screen_pt[0, 1])
        return np.array([[1.0, 2.0, 0.0]], dtype=np.float64)

    _run(app, detector, monkeypatch, unproject=_stub_unproject)

    # Screen Y for pin_point=bottom is ``y2 * h`` (0.8 * 1080 = 864).
    assert recorded["screen_y"] == pytest.approx(0.8 * 1080)
    # pin_point=bottom uses the grid plane (z_offset), not marker.pos[2].
    assert recorded["plane_z"] == pytest.approx(app._config.grid.z_offset)
    # marker.pos is PSN-absolute, matching the unprojected world point.
    assert marker.pos[0] == pytest.approx(1.0)
    assert marker.pos[1] == pytest.approx(2.0)


def test_pin_point_top_uses_box_y1(monkeypatch) -> None:
    app = _make_app(detection_cfg=_replace_cfg(pin_point="top"))
    detector = _StubDetector(_StubDetection(0.4, 0.2, 0.6, 0.8))
    marker = app._server.get_marker(0)
    marker.set_pos(0.0, 0.0, 1.5)
    recorded: dict[str, float] = {}

    def _stub_unproject(_params, screen_pt, _w, _h, plane_z):  # noqa: ANN001, ANN202
        recorded["plane_z"] = plane_z
        recorded["screen_y"] = float(screen_pt[0, 1])
        return np.array([[5.0, 6.0, 0.0]], dtype=np.float64)

    _run(app, detector, monkeypatch, unproject=_stub_unproject)

    # Screen Y for pin_point=top is ``y1 * h`` (0.2 * 1080 = 216).
    assert recorded["screen_y"] == pytest.approx(0.2 * 1080)
    # pin_point=top samples at the marker's current z.
    assert recorded["plane_z"] == pytest.approx(1.5)


# -- a marker a zone lifts: the head is drawn and sent at its Z plus the lift ---------


def _person_box(
    app: SimpleNamespace, x: float, y: float, floor: float, head: float, track_id: int = 1
) -> _StubDetection:
    """The box the camera sees around a person at ``(x, y)``: feet on ``floor``, head at ``head``."""
    from openfollow.scene.solver import project_points

    w, h = app._video_receiver.resolution
    cam = app._camera.to_config()
    params = np.array([cam.pos_x, cam.pos_y, cam.pos_z, cam.pitch, cam.yaw, cam.roll, cam.fov])
    (hx, hy), (_fx, fy) = project_points(params, np.array([[x, y, head], [x, y, floor]]), float(w), float(h))
    return _StubDetection(hx / w - 0.01, hy / h, hx / w + 0.01, fy / h, track_id=track_id)


def _raise_around(app: SimpleNamespace, x: float, y: float, z: float) -> None:
    """One zone that raises markers by ``z`` around ``(x, y)``."""
    square = [[x - 1, y - 1], [x + 1, y - 1], [x + 1, y + 1], [x - 1, y + 1]]
    app._config.ui = UiConfig(shown_features=["detection", "zones", "zone_heights"])
    app._config.trigger_zones = TriggerZonesConfig(
        zones=[TriggerZoneConfig(vertices=square, z_offset=z, raise_markers=True)]
    )


@pytest.mark.parametrize(("pin_point", "plane"), [("top", 2.5), ("bottom", 1.0)])
def test_a_raised_markers_pin_unprojects_on_its_head_or_its_feet_raised_by_the_zone(
    monkeypatch, pin_point: str, plane: float
) -> None:
    app = _make_app(detection_cfg=_replace_cfg(pin_point=pin_point))
    _raise_around(app, 1.0, 2.0, 1.0)
    marker = app._server.get_marker(0)
    marker.set_pos(0.0, 0.0, 1.5)
    planes: list[float] = []

    def _stub_unproject(_params, _screen_pt, _w, _h, plane_z):  # noqa: ANN001, ANN202
        planes.append(plane_z)
        return np.array([[1.0, 2.0, 0.0]], dtype=np.float64)

    _run(app, _StubDetector(_StubDetection(0.4, 0.2, 0.6, 0.8)), monkeypatch, unproject=_stub_unproject)

    assert planes[-1] == pytest.approx(plane)
    assert marker.pos[2] == 1.5


@pytest.mark.parametrize(("pin_point", "plane"), [("top", 2.5), ("bottom", 1.0)])
def test_a_raised_markers_assist_unprojects_on_its_anchors_head_or_its_feet_raised_by_the_zone(
    monkeypatch, pin_point: str, plane: float
) -> None:
    app = _assist_app(_assist_cfg(pin_point=pin_point))
    _raise_around(app, 0.5, 0.0, 1.0)
    _seed_anchor(app, 0.0, 0.0, 1.5)
    planes: list[float] = []

    def _stub_unproject(_params, _screen_pt, _w, _h, plane_z):  # noqa: ANN001, ANN202
        planes.append(plane_z)
        return np.array([[0.5, 0.0, 0.0]], dtype=np.float64)

    _run(app, _AssistDetector([_det(0.5, 1)]), monkeypatch, unproject=_stub_unproject)

    assert planes[-1] == pytest.approx(plane)


# -- the head pin and a zone's lift at a riser's edge facing the camera ---------------
# A camera 15 m downstage and 8 m up looks at a 0.5 m riser whose downstage edge is y = 0.
# Raising the unproject plane moves a head toward the camera, out of the riser; were the
# pin to unproject on the ramped lift, the two would chase each other at the edge.

_FRONT_CAMERA = CameraConfig(pos_x=0.0, pos_y=-15.0, pos_z=8.0, pitch=-20.0, yaw=0.0, roll=0.0, fov=60.0)


def _riser_app(cfg: DetectionConfig, transition: float, marker: object) -> SimpleNamespace:
    app = _make_app(detection_cfg=cfg, marker=marker) if cfg.pin_mode == "replace" else _assist_app(cfg, marker=marker)
    app._camera = SimpleNamespace(to_config=lambda: _FRONT_CAMERA)
    app._config.ui = UiConfig(shown_features=["detection", "zones", "zone_heights"])
    app._config.trigger_zones = TriggerZonesConfig(
        zones=[
            TriggerZoneConfig(
                vertices=[[-5, 0], [5, 0], [5, 5], [-5, 5]],
                z_offset=0.5,
                raise_markers=True,
                height_transition_s=transition,
            )
        ]
    )
    return app


def _frames(app: SimpleNamespace, marker: object, box: _StubDetection, detector: object, n: int = 240) -> list:
    """Pin, then lift as the frame loop does, ``n`` times; the sent (y, z) of each frame."""
    from openfollow.zones.heights import ZoneHeights, raising_zones

    heights, sent = ZoneHeights(), []
    for _ in range(n):
        _run(app, detector, dt=1 / 60)
        x, y, z = marker.pos
        marker.lift = heights.step({1: (x, y)}, raising_zones(app._config), 1 / 60)[1]
        sent.append((y, z + marker.lift))
    return sent


def _settled(sent: list) -> None:
    ys = [y for y, _ in sent[-60:]]
    zs = [z for _, z in sent[-60:]]
    assert max(zs) - min(zs) < 1e-9, "the sent Z keeps moving"
    assert max(ys) - min(ys) < 1e-3, "the pinned Y keeps moving"
    jumps = [abs(b[0] - a[0]) for a, b in zip(sent[30:], sent[31:], strict=False)]
    assert max(jumps) < 0.05, "the pinned Y jumps"


@pytest.mark.parametrize("transition", [0.0, 0.3], ids=["step", "eased"])
def test_a_head_pinned_just_inside_a_risers_edge_settles(transition: float) -> None:
    marker = _StubMarker(1)
    marker.set_pos(0.0, 0.5, 1.7)
    app = _riser_app(_replace_cfg(pin_point="top", smoothing=0.5), transition, marker)
    box = _person_box(app, 0.0, 0.3, 0.5, 2.0)
    _settled(_frames(app, marker, box, _StubDetector(box)))


@pytest.mark.parametrize("transition", [0.0, 0.3], ids=["step", "eased"])
def test_an_assisted_head_just_inside_a_risers_edge_settles(transition: float) -> None:
    marker = _StubMarker(1)
    marker.set_pos(0.0, 0.5, 1.7)
    app = _riser_app(_assist_cfg(pin_point="top", smoothing=0.5), transition, marker)
    _seed_anchor(app, 0.0, 0.5, 1.7)
    box = _person_box(app, 0.0, 0.3, 0.5, 2.0)
    _settled(_frames(app, marker, box, _AssistDetector([box])))


@pytest.mark.parametrize(("y", "floor"), [(3.0, 0.5), (-3.0, 0.0)], ids=["deep on the riser", "off the riser"])
@pytest.mark.parametrize("pin_point", ["top", "bottom"])
@pytest.mark.parametrize("mode", ["replace", "assist"])
def test_a_person_away_from_any_edge_is_pinned_where_they_are(
    y: float, floor: float, pin_point: str, mode: str
) -> None:
    marker = _StubMarker(1)
    marker.set_pos(0.0, y, 1.7)
    cfg = _replace_cfg(pin_point=pin_point) if mode == "replace" else _assist_cfg(pin_point=pin_point)
    app = _riser_app(cfg, 0.0, marker)
    if mode == "assist":
        _seed_anchor(app, 0.0, y, 1.7)
    box = _person_box(app, 0.0, y, floor, floor + 1.7)
    detector = _StubDetector(box) if mode == "replace" else _AssistDetector([box])
    sent = _frames(app, marker, box, detector, n=5)
    assert marker.pos[:2] == (pytest.approx(0.0, abs=1e-6), pytest.approx(y, abs=1e-6))
    assert sent[-1][1] == pytest.approx(1.7 + floor)


def _walk(
    mode: str, depth: float, steps: list[tuple[float, float, bool]], stage: float = 0.0
) -> list[tuple[float, float, float]]:
    """A person walking over a ``depth`` m deep 0.5 m riser on a stage at ``stage``; the pinned X, Y and the
    sent Z above the stage of each step."""
    marker = _StubMarker(1)
    marker.set_pos(steps[0][0], steps[0][1], stage + 1.7)
    cfg = _replace_cfg(pin_point="top") if mode == "replace" else _assist_cfg(pin_point="top", assist_radius_m=3.0)
    app = _riser_app(cfg, 0.0, marker)
    app._config.grid.z_offset = stage
    app._config.trigger_zones.zones[0].vertices = [[-5, 0], [5, 0], [5, depth], [-5, depth]]
    pinned = []
    for x, y, on in steps:
        if mode == "assist":
            _seed_anchor(app, x, y, stage + 1.7)
        floor = stage + (0.5 if on else 0.0)
        box = _person_box(app, x, y, floor, floor + 1.7)
        sent = _frames(app, marker, box, _StubDetector(box) if mode == "replace" else _AssistDetector([box]), n=3)
        pinned.append((marker.pos[0], marker.pos[1], sent[-1][1] - stage))
    return pinned


@pytest.mark.parametrize("stage", [0.0, 1.0], ids=["stage at 0", "stage at 1 m"])
@pytest.mark.parametrize("mode", ["replace", "assist"])
@pytest.mark.parametrize(
    ("depth", "steps"),
    [
        (1.0, [(0.0, -2.0, False), (0.0, -0.5, False), (0.0, 0.2, True), (0.0, 0.5, True), (0.0, 0.8, True)]),
        (2.0, [(-7.0, 1.5, False), (-5.5, 1.5, False), (-4.5, 1.5, True), (-3.0, 1.5, True), (0.0, 1.5, True)]),
    ],
    ids=["a shallow riser from downstage", "a deep riser from the side"],
)
def test_a_person_stepping_onto_a_riser_is_lifted_where_they_stand(
    mode: str, depth: float, steps: list[tuple[float, float, bool]], stage: float
) -> None:
    for (x, y, on), (px, py, sent_z) in zip(steps, _walk(mode, depth, steps, stage), strict=True):
        assert (px, py) == (pytest.approx(x, abs=1e-6), pytest.approx(y, abs=1e-6))
        assert sent_z == pytest.approx(2.2 if on else 1.7)


def test_a_person_just_in_front_of_a_pit_stays_on_the_stage() -> None:
    """The stage plane is tried before a pit's lower one, which would land the same feet inside the pit."""
    marker = _StubMarker(1)
    marker.set_pos(0.0, -0.3, 1.7)
    app = _riser_app(_replace_cfg(pin_point="top"), 0.0, marker)
    app._config.trigger_zones.zones[0].z_offset = -0.5
    box = _person_box(app, 0.0, -0.3, 0.0, 1.7)
    sent = _frames(app, marker, box, _StubDetector(box), n=3)
    assert marker.pos[1] == pytest.approx(-0.3, abs=1e-6)
    assert sent[-1][1] == pytest.approx(1.7)


# Feet 5 cm inside the riser's downstage edge, seen 3 px lower: no zone height fits them.
_IN_THE_BAND = 3 / 1080


def _band_box(app: SimpleNamespace, track_id: int) -> _StubDetection:
    still = _person_box(app, 0.0, 0.05, 0.5, 2.2)
    return _StubDetection(still.x1, still.y1 + _IN_THE_BAND, still.x2, still.y2 + _IN_THE_BAND, track_id=track_id)


def _band_y_after(app: SimpleNamespace, marker: object, first: list, mode: str, track_id: int) -> float:
    """Pin ``first`` frame by frame, then a box in the band; the Y the band box is pinned at."""
    for detections in first:
        _run(
            app,
            (
                _StubDetector(detections[0] if detections else None)
                if mode == "replace"
                else _AssistDetector(detections)
            ),
        )
    box = _band_box(app, track_id)
    _run(app, _StubDetector(box) if mode == "replace" else _AssistDetector([box]))
    return marker.pos[1]


@pytest.mark.parametrize("mode", ["replace", "assist"])
def test_feet_jittering_across_a_risers_edge_keep_their_height(mode: str) -> None:
    """Feet 5 cm inside the edge, the box jumping 3 px each frame: on some frames no height fits the feet,
    and those keep the height the person had, so the head is not thrown between two planes."""
    marker = _StubMarker(1)
    marker.set_pos(0.0, 0.05, 1.7)
    cfg = _replace_cfg(pin_point="top") if mode == "replace" else _assist_cfg(pin_point="top")
    app = _riser_app(cfg, 0.0, marker)
    if mode == "assist":
        _seed_anchor(app, 0.0, 0.05, 1.7)
    still = _person_box(app, 0.0, 0.05, 0.5, 2.2)
    from openfollow.zones.heights import ZoneHeights, raising_zones

    heights, sent = ZoneHeights(), []
    for frame in range(120):
        step = (3 if frame % 2 else -3) / 1080
        box = _StubDetection(still.x1, still.y1 + step, still.x2, still.y2 + step, track_id=1)
        _run(app, _StubDetector(box) if mode == "replace" else _AssistDetector([box]), dt=1 / 60)
        x, y, z = marker.pos
        marker.lift = heights.step({1: (x, y)}, raising_zones(app._config), 1 / 60)[1]
        sent.append((y, z + marker.lift))
    ys = [y for y, _ in sent[20:]]
    assert max(ys) - min(ys) < 0.5, "the pinned Y jumps between two planes"


# Unprojected on the stage plane, the head in the band lands a metre upstage; on the riser's, by its feet.
_ON_THE_STAGE_PLANE = 1.0


def test_an_untracked_box_borrows_no_height_from_another_one() -> None:
    marker = _StubMarker(1)
    marker.set_pos(0.0, 0.05, 1.7)
    app = _riser_app(_replace_cfg(pin_point="top"), 0.0, marker)
    on_riser = _person_box(app, 0.0, 0.05, 0.5, 2.2, track_id=-1)
    assert _band_y_after(app, marker, [[on_riser]], "replace", track_id=-1) > _ON_THE_STAGE_PLANE


@pytest.mark.parametrize("mode", ["replace", "assist"])
def test_a_track_keeps_its_height_in_the_band(mode: str) -> None:
    marker = _StubMarker(1)
    marker.set_pos(0.0, 0.05, 1.7)
    cfg = _replace_cfg(pin_point="top") if mode == "replace" else _assist_cfg(pin_point="top")
    app = _riser_app(cfg, 0.0, marker)
    if mode == "assist":
        _seed_anchor(app, 0.0, 0.05, 1.7)
    on_riser = _person_box(app, 0.0, 0.05, 0.5, 2.2)
    assert _band_y_after(app, marker, [[on_riser]], mode, track_id=1) < _ON_THE_STAGE_PLANE


def test_a_track_lost_and_found_again_keeps_no_height() -> None:
    marker = _StubMarker(1)
    marker.set_pos(0.0, 0.05, 1.7)
    app = _riser_app(_replace_cfg(pin_point="top"), 0.0, marker)
    on_riser = _person_box(app, 0.0, 0.05, 0.5, 2.2)
    assert _band_y_after(app, marker, [[on_riser], []], "replace", track_id=1) > _ON_THE_STAGE_PLANE


def test_an_assist_marker_let_go_of_its_person_keeps_no_height() -> None:
    marker = _StubMarker(1)
    marker.set_pos(0.0, 0.05, 1.7)
    app = _riser_app(_assist_cfg(pin_point="top", assist_radius_m=1.0), 0.0, marker)
    on_riser = _person_box(app, 0.0, 0.05, 0.5, 2.2)
    _seed_anchor(app, 0.0, 0.05, 1.7)
    _run(app, _AssistDetector([on_riser]))
    _seed_anchor(app, 0.0, -5.0, 1.7)  # the operator steers away: nobody in range, the lock is let go
    _run(app, _AssistDetector([on_riser]))
    _seed_anchor(app, 0.0, 0.5, 1.7)
    assert _band_y_after(app, marker, [], "assist", track_id=1) > _ON_THE_STAGE_PLANE


def test_a_marker_that_joins_later_reads_the_band_on_its_own(monkeypatch) -> None:
    """Markers remember heights apart, so a newcomer's detections are not those another marker cached."""
    from openfollow.psn import Marker

    m1, m2 = Marker(1, ""), Marker(2, "")
    m1.set_pos(0.0, 0.05, 1.7)
    m2.set_pos(0.0, 0.05, 1.7)
    app = _riser_app(_assist_cfg(pin_point="top"), 0.0, _StubMarker(1))
    app._server = _MultiMarkerServer({1: m1, 2: m2})
    app._controlled_ids = [1]
    _seed_anchor(app, 0.0, 0.05, 1.7, mid=1)
    _run(app, _AssistDetector([_person_box(app, 0.0, 0.05, 0.5, 2.2)]))
    app._controlled_ids = [1, 2]
    _seed_anchor(app, 0.0, 0.05, 1.7, mid=2)
    _run(app, _AssistDetector([_band_box(app, 1)]))
    assert m1.pos[1] < _ON_THE_STAGE_PLANE < m2.pos[1]


def test_a_track_missing_from_a_frame_is_forgotten() -> None:
    """Track 1 stood on the riser, then left the frame for one; seen again in the band it keeps nothing."""
    marker = _StubMarker(1)
    marker.set_pos(0.0, 0.05, 1.7)
    app = _riser_app(_assist_cfg(pin_point="top"), 0.0, marker)
    _seed_anchor(app, 0.0, 0.05, 1.7)
    on_riser = _person_box(app, 0.0, 0.05, 0.5, 2.2, track_id=1)
    elsewhere = _person_box(app, 0.0, 0.3, 0.5, 2.2, track_id=2)
    assert _band_y_after(app, marker, [[on_riser], [elsewhere]], "assist", track_id=1) > _ON_THE_STAGE_PLANE


def test_assist_reads_another_persons_height_from_their_own_feet() -> None:
    """A lock on someone on the stage says nothing about the next person, on the riser."""
    marker = _StubMarker(1)
    marker.set_pos(0.0, -2.0, 1.7)
    app = _riser_app(_assist_cfg(pin_point="top", assist_radius_m=2.0), 0.0, marker)
    app._config.trigger_zones.zones[0].vertices = [[-5, 0], [5, 0], [5, 1], [-5, 1]]
    _seed_anchor(app, 0.0, -2.0, 1.7)
    on_stage = _person_box(app, 0.0, -2.0, 0.0, 1.7, track_id=1)
    _frames(app, marker, on_stage, _AssistDetector([on_stage]), n=3)
    _seed_anchor(app, 0.0, 0.5, 1.7)
    on_riser = _person_box(app, 0.0, 0.5, 0.5, 2.2, track_id=2)
    sent = _frames(app, marker, on_riser, _AssistDetector([on_stage, on_riser]), n=3)
    assert marker.pos[:2] == (pytest.approx(0.0, abs=1e-6), pytest.approx(0.5, abs=1e-6))
    assert sent[-1][1] == pytest.approx(2.2)


def test_non_finite_world_point_is_dropped(monkeypatch) -> None:
    app = _make_app(detection_cfg=_replace_cfg())
    detector = _StubDetector(_StubDetection(0.4, 0.4, 0.6, 0.6))
    marker = app._server.get_marker(0)

    _run(app, detector, monkeypatch, unproject=lambda *_a, **_k: np.array([[np.inf, np.nan, 0.0]]))

    assert marker.pos == (0.0, 0.0, 0.0)
    state = app._detection_pin_states.get(0)
    assert state is not None and state.smooth_x is None


def test_first_frame_initialises_smoothed_position_without_lag(monkeypatch) -> None:
    app = _make_app(detection_cfg=_replace_cfg(smoothing=0.15))  # heavy smoothing
    detector = _StubDetector(_StubDetection(0.4, 0.4, 0.6, 0.6))
    marker = app._server.get_marker(0)

    _run(app, detector, monkeypatch, unproject=lambda *_a, **_k: np.array([[10.0, 20.0, 0.0]]))

    # Smoothed state and marker position equal the raw target on the first
    # frame – zero lag regardless of the smoothing coefficient.
    state = app._detection_pin_states[0]
    assert state.smooth_x == pytest.approx(10.0)
    assert state.smooth_y == pytest.approx(20.0)
    assert marker.pos[0] == pytest.approx(10.0)


def test_second_frame_applies_ema_interpolation(monkeypatch) -> None:
    app = _make_app(detection_cfg=_replace_cfg(smoothing=0.5))
    detector = _StubDetector(_StubDetection(0.4, 0.4, 0.6, 0.6))
    marker = app._server.get_marker(0)
    world_points = iter([np.array([[10.0, 20.0, 0.0]]), np.array([[20.0, 40.0, 0.0]])])

    import openfollow.runtime.services_detection_pin as module

    monkeypatch.setattr(module, "unproject_to_plane", lambda *_a, **_k: next(world_points))

    _run(app, detector)
    assert app._detection_pin_states[0].smooth_x == pytest.approx(10.0)

    _run(app, detector)
    # alpha=0.5 → smooth_x = prev + 0.5*(new - prev) = 15.0 (PSN-absolute).
    state = app._detection_pin_states[0]
    assert state.smooth_x == pytest.approx(15.0)
    assert state.smooth_y == pytest.approx(30.0)
    assert marker.pos[0] == pytest.approx(15.0)


def test_velocity_prediction_extrapolates_target(monkeypatch) -> None:
    app = _make_app(detection_cfg=_replace_cfg(smoothing=1.0, prediction=1.0))
    detector = _StubDetector(_StubDetection(0.4, 0.4, 0.6, 0.6))
    marker = app._server.get_marker(0)
    world_points = iter(
        [
            np.array([[0.0, 0.0, 0.0]]),
            np.array([[1.0, 0.0, 0.0]]),
            np.array([[2.0, 0.0, 0.0]]),
        ]
    )

    import openfollow.runtime.services_detection_pin as module

    monkeypatch.setattr(module, "unproject_to_plane", lambda *_a, **_k: next(world_points))

    _run(app, detector)  # frame 1 seeds
    _run(app, detector)  # frame 2: velocity EMA sees first nonzero delta
    state = app._detection_pin_states[0]
    # vel_alpha = 0.3 on first nonzero delta of 1.0
    assert state.vel_x == pytest.approx(0.3)

    _run(app, detector)  # frame 3: prediction=1.0 lands marker at target + vel*1
    # vel_x <- 0.3 + 0.3 * (1.0 - 0.3) = 0.51
    assert state.vel_x == pytest.approx(0.51)
    # predicted_x = target_x + vel_x * 1.0; smoothing=1.0 snaps exactly.
    assert marker.pos[0] == pytest.approx(2.0 + 0.51)


# ---------------------------------------------------------------------------
# pin_marker_id – explicit-ID setting (replace mode)
# ---------------------------------------------------------------------------


class _RecordingServer:
    """Records every ``get_marker(marker_id)`` call so tests can verify which marker
    the pin path queried."""

    def __init__(self, by_id: dict[int, _StubMarker]) -> None:
        self._by_id = by_id
        self.lookups: list[int] = []

    def get_marker(self, marker_id: int) -> _StubMarker | None:
        self.lookups.append(marker_id)
        return self._by_id.get(marker_id)


def test_pin_marker_id_default_minus_one_follows_selected(monkeypatch) -> None:
    cfg = _replace_cfg(pin_marker_id=-1)
    marker_3 = _StubMarker(3)
    server = _RecordingServer({3: marker_3})
    app = _make_app(detection_cfg=cfg, server=server, controlled_ids=[3], selected_id=3)
    detector = _StubDetector(_StubDetection(0.4, 0.4, 0.6, 0.6))

    _run(app, detector, monkeypatch, unproject=lambda *_a, **_k: np.array([[1.0, 2.0, 0.0]]))

    # Server queried for the controller-selected marker (id 3).
    assert server.lookups == [3]
    assert marker_3.pos[0] == pytest.approx(1.0)
    assert 3 in app._detection_pin_states


def test_pin_marker_id_explicit_id_overrides_selected(monkeypatch) -> None:
    """A non-negative ``pin_marker_id`` pins to that exact marker regardless of
    which one the controller has selected."""
    cfg = _replace_cfg(pin_marker_id=5)
    marker_5 = _StubMarker(5)
    marker_3 = _StubMarker(3)
    server = _RecordingServer({3: marker_3, 5: marker_5})
    app = _make_app(detection_cfg=cfg, server=server, controlled_ids=[3, 5], selected_id=3)
    detector = _StubDetector(_StubDetection(0.4, 0.4, 0.6, 0.6))

    _run(app, detector, monkeypatch, unproject=lambda *_a, **_k: np.array([[1.0, 2.0, 0.0]]))

    # Server queried for the configured ID (5), not the selection (3).
    assert server.lookups == [5]
    assert marker_5.pos[0] == pytest.approx(1.0)
    assert marker_3.pos == (0.0, 0.0, 0.0)


def test_pin_marker_id_skips_when_id_not_in_controlled_ids() -> None:
    """When ``pin_marker_id`` points at an ID not in ``controlled_marker_ids``,
    the runtime skips the pin entirely rather than silently re-targeting."""
    cfg = _replace_cfg(pin_marker_id=99)
    marker_3 = _StubMarker(3)
    server = _RecordingServer({3: marker_3})
    app = _make_app(detection_cfg=cfg, server=server, controlled_ids=[3], selected_id=3)

    _run(app, _StubDetector(_StubDetection(0.4, 0.4, 0.6, 0.6)))

    # No marker lookup happened – the route bailed at the controlled-ids guard.
    assert server.lookups == []
    assert marker_3.pos == (0.0, 0.0, 0.0)
    assert app._detection_pin_states == {}


# ---------------------------------------------------------------------------
# Assist (hybrid) mode – operator drives, detection refines toward the nearest
# person within the gate radius. Uses a linear unproject stub so the world
# point of a box is its centre fraction × 10 (along the x axis when y1=0).
# ---------------------------------------------------------------------------


class _AssistDetector:
    """Exposes ``detections`` (the assist path's input); never tracked."""

    def __init__(self, detections: list[_StubDetection]) -> None:
        self.detections = list(detections)
        self.tracked_detection = None


def _det(center_x: float, track_id: int, *, y1: float = 0.0) -> _StubDetection:
    """A box centred at ``center_x`` (fraction) carrying ``track_id``."""
    return _StubDetection(center_x - 0.05, y1, center_x + 0.05, y1 + 0.1, track_id=track_id)


def _linear_unproject(_params, screen_pt, w, h, _plane_z):  # noqa: ANN001, ANN202
    """world_x = (screen_x / w) × 10; world_y = (screen_y / h) × 10."""
    sx = float(screen_pt[0, 0]) / float(w)
    sy = float(screen_pt[0, 1]) / float(h)
    return np.array([[sx * 10.0, sy * 10.0, 0.0]], dtype=np.float64)


def _assist_cfg(**overrides) -> DetectionConfig:  # noqa: ANN003
    base = {
        "enabled": True,
        "pin_mode": "assist",
        "assist_radius_m": 2.0,
        "assist_strength": 1.0,
        "smoothing": 1.0,
        "prediction": 0.0,
    }
    base.update(overrides)
    return DetectionConfig(**base)  # type: ignore[arg-type]


# Assist ghosts are real ``Marker`` objects (Marker requires id >= 1), so the
# assist suite pins marker id 1 rather than the id-0 default the replace suite
# uses with its lightweight ``_StubMarker``.
_PID = 1


def _assist_app(detection_cfg: DetectionConfig, **kw) -> SimpleNamespace:  # noqa: ANN003
    return _make_app(
        detection_cfg=detection_cfg,
        selected_id=_PID,
        controlled_ids=[_PID],
        resolution=(1000, 1000),
        **kw,
    )


def _seed_anchor(app: SimpleNamespace, x: float, y: float, z: float, mid: int = _PID) -> object:
    """Create + position the operator-steered manual ghost for a pinned id.

    Mirrors what the input resolver does the first time the operator nudges the
    marker in assist mode: lazily creates the ghost (seeded from the registered
    marker), then moves it. Returns the ghost so tests can assert the pin never
    writes it.
    """
    anchor = get_or_create_manual_marker(app, mid)
    anchor.set_pos(x, y, z)
    return anchor


def _run_assist(app, detector, monkeypatch) -> None:  # noqa: ANN001
    _run(app, detector, monkeypatch, unproject=_linear_unproject)


def test_assist_clips_output_to_nearest_person_within_radius(monkeypatch) -> None:
    app = _assist_app(_assist_cfg())  # smoothing 1.0, strength 1.0, radius 2.0
    out = app._server.get_marker(_PID)
    anchor = _seed_anchor(app, 4.0, 0.0, 0.0)  # operator parks the anchor at (4,0)
    # A → world (5,0) dist 1 (in radius 2); B → world (9,0) dist 5 (out).
    detector = _AssistDetector([_det(0.5, 1), _det(0.9, 2)])

    _run_assist(app, detector, monkeypatch)

    state = app._detection_pin_states[_PID]
    # Full glide lands the output exactly on the nearest in-range person.
    assert out.pos[0] == pytest.approx(5.0)
    assert out.pos[1] == pytest.approx(0.0)
    assert state.locked_track_id == 1
    # The pin must never write the operator's anchor.
    assert anchor.pos == (4.0, 0.0, 0.0)


def test_assist_clip_strength_blends_output_toward_anchor(monkeypatch) -> None:
    app = _assist_app(_assist_cfg(assist_radius_m=50.0, assist_strength=0.5))
    out = app._server.get_marker(_PID)
    anchor = _seed_anchor(app, 0.0, 0.0, 0.0)
    detector = _AssistDetector([_det(1.0, 1)])  # world (10,0)

    _run_assist(app, detector, monkeypatch)

    # In-range target = anchor + strength·(person − anchor) = 0 + 0.5·10 = 5;
    # full glide lands there this frame.
    assert out.pos[0] == pytest.approx(5.0)
    assert app._detection_pin_states[_PID].locked_track_id == 1
    assert anchor.pos == (0.0, 0.0, 0.0)


def test_assist_output_glides_onto_person_and_never_snaps(monkeypatch) -> None:
    """Strength 1 clips to the person, but the OUTPUT still glides over frames
    (never snaps), and the operator's anchor stays put."""
    app = _assist_app(_assist_cfg(assist_radius_m=50.0, smoothing=0.5))
    out = app._server.get_marker(_PID)
    anchor = _seed_anchor(app, 0.0, 0.0, 0.0)
    detector = _AssistDetector([_det(1.0, 1)])  # world (10,0), static

    def _step() -> float:
        _run_assist(app, detector, monkeypatch)
        return out.pos[0]

    # Geometric glide toward the person: 5 → 7.5 → 8.75 (each frame halves the gap).
    assert _step() == pytest.approx(5.0)
    assert _step() == pytest.approx(7.5)
    assert _step() == pytest.approx(8.75)
    for _ in range(40):
        _step()
    assert out.pos[0] == pytest.approx(10.0, abs=1e-3)  # settles onto the person
    assert anchor.pos == (0.0, 0.0, 0.0)


def test_assist_glides_home_when_no_detection_in_radius(monkeypatch) -> None:
    app = _assist_app(_assist_cfg(smoothing=0.5))  # radius 2.0
    out = app._server.get_marker(_PID)
    anchor = _seed_anchor(app, 0.0, 0.0, 0.0)  # anchor home at the origin
    out.set_pos(5.0, 0.0, 0.0)  # output currently parked away from the anchor
    # Both detections (world 5,0 and 9,0) lie outside the 2 m gate from (0,0).
    detector = _AssistDetector([_det(0.5, 1), _det(0.9, 2)])

    _run_assist(app, detector, monkeypatch)

    # Nothing in range → the output glides *toward* the anchor, not snaps:
    # 5 → 5 + 0.5·(0 − 5) = 2.5.
    assert out.pos[0] == pytest.approx(2.5)
    assert app._detection_pin_states[_PID].locked_track_id is None
    assert anchor.pos == (0.0, 0.0, 0.0)


def test_assist_glides_home_when_no_detections_at_all(monkeypatch) -> None:
    app = _assist_app(_assist_cfg(smoothing=0.5))
    out = app._server.get_marker(_PID)
    anchor = _seed_anchor(app, 2.0, 3.0, 1.0)
    out.set_pos(6.0, 3.0, 9.0)  # away from the anchor, with a stale Z

    _run_assist(app, _AssistDetector([]), monkeypatch)

    # x glides 6 → 4; y already equals the anchor; z snaps to the anchor's Z.
    assert out.pos[0] == pytest.approx(4.0)
    assert out.pos[1] == pytest.approx(3.0)
    assert out.pos[2] == pytest.approx(1.0)
    assert app._detection_pin_states[_PID].locked_track_id is None
    assert anchor.pos == (2.0, 3.0, 1.0)


def test_assist_is_a_noop_when_no_controlled_markers(monkeypatch) -> None:
    # With no controlled markers there is nothing to refine: assist must early
    # return without touching state (and without unprojecting anything).
    app = _make_app(detection_cfg=_assist_cfg(), selected_id=None, controlled_ids=[], resolution=(1000, 1000))
    _run_assist(app, _AssistDetector([_det(0.5, 1)]), monkeypatch)
    assert app._detection_pin_states == {}
    assert app._assist_manual == {}


def test_assist_output_z_follows_anchor(monkeypatch) -> None:
    app = _assist_app(_assist_cfg(assist_radius_m=50.0))  # smoothing 1, strength 1
    out = app._server.get_marker(_PID)
    out.set_pos(0.0, 0.0, 9.9)  # stale output Z
    anchor = _seed_anchor(app, 0.0, 0.0, 1.7)
    detector = _AssistDetector([_det(0.5, 1)])  # world (5,0)

    _run_assist(app, detector, monkeypatch)

    # Output X/Y track the person; output Z is always the anchor's Z.
    assert out.pos[2] == pytest.approx(1.7)
    assert anchor.pos == (0.0, 0.0, 1.7)


def test_assist_move_anchor_away_releases_lock_and_glides_home(monkeypatch) -> None:
    """The operator can drag the anchor off a locked person and the output
    follows the anchor instead of staying trapped."""
    app = _assist_app(_assist_cfg(assist_radius_m=2.0, smoothing=0.5))
    out = app._server.get_marker(_PID)
    anchor = _seed_anchor(app, 0.0, 0.0, 0.0)
    detector = _AssistDetector([_det(0.0, 1)])  # world (0,0), static

    # Frame 1: person at (0,0) within the 2 m gate → lock, output sits on them.
    _run_assist(app, detector, monkeypatch)
    assert app._detection_pin_states[_PID].locked_track_id == 1

    # Operator drags the anchor 20 m away.
    anchor.set_pos(20.0, 0.0, 0.0)

    # Frame 2: person now far outside the gate → lock released, output glides
    # toward the anchor.
    _run_assist(app, detector, monkeypatch)
    assert app._detection_pin_states[_PID].locked_track_id is None
    assert 0.0 < out.pos[0] < 20.0
    assert anchor.pos == (20.0, 0.0, 0.0)


def test_assist_glides_to_anchor_when_detector_missing(monkeypatch) -> None:
    """Detector absent (deps missing): input is still redirected to the ghost,
    so the output must glide to the anchor – never freeze."""
    app = _assist_app(_assist_cfg(smoothing=0.5))
    out = app._server.get_marker(_PID)
    anchor = _seed_anchor(app, 0.0, 0.0, 0.0)
    out.set_pos(4.0, 0.0, 0.0)

    _run_assist(app, None, monkeypatch)  # no live detector

    assert out.pos[0] == pytest.approx(2.0)  # 4 → 4 + 0.5·(0 − 4)
    assert app._detection_pin_states[_PID].locked_track_id is None
    assert anchor.pos == (0.0, 0.0, 0.0)


def test_assist_pin_does_not_write_the_manual_anchor(monkeypatch) -> None:
    app = _assist_app(_assist_cfg(assist_radius_m=50.0))
    anchor = _seed_anchor(app, 1.0, 2.0, 0.5)
    detector = _AssistDetector([_det(0.5, 1)])  # world (5,0), in range

    _run_assist(app, detector, monkeypatch)

    # The operator owns the anchor; the pin writes only the registered output.
    assert anchor.pos == (1.0, 2.0, 0.5)


def test_assist_follows_the_closest_track_each_frame(monkeypatch) -> None:
    # strength=0 targets the anchor so proximity selection is isolated from
    # output glide; we assert only the lock. Selection is purely
    # distance-to-anchor – a previously-chosen box never wins over a closer one.
    app = _assist_app(_assist_cfg(assist_radius_m=50.0, assist_strength=0.0))
    _seed_anchor(app, 0.0, 0.0, 0.0)

    # Frame 1: A at world (0,0) is nearest → lock track 1.
    _run_assist(app, _AssistDetector([_det(0.0, 1), _det(0.5, 2)]), monkeypatch)
    assert app._detection_pin_states[_PID].locked_track_id == 1

    # Frame 2: track 1 drifts to (8,0); track 2 sits at (5,0) – now closer.
    _run_assist(app, _AssistDetector([_det(0.8, 1), _det(0.5, 2)]), monkeypatch)
    assert app._detection_pin_states[_PID].locked_track_id == 2


def test_assist_reselects_when_locked_track_leaves_radius(monkeypatch) -> None:
    app = _assist_app(_assist_cfg(assist_radius_m=3.0, assist_strength=0.0))
    _seed_anchor(app, 0.0, 0.0, 0.0)

    # Frame 1: only track 1 at world (0,0) → lock 1.
    _run_assist(app, _AssistDetector([_det(0.0, 1)]), monkeypatch)
    assert app._detection_pin_states[_PID].locked_track_id == 1

    # Frame 2: track 1 → (8,0) outside the 3 m gate; track 2 at (1,0) is inside.
    _run_assist(app, _AssistDetector([_det(0.8, 1), _det(0.1, 2)]), monkeypatch)
    assert app._detection_pin_states[_PID].locked_track_id == 2


def test_assist_locked_track_absent_from_detections_falls_through(monkeypatch) -> None:
    app = _assist_app(_assist_cfg(assist_radius_m=50.0))
    _seed_anchor(app, 5.0, 0.0, 0.0)
    # Pre-seed a stale lock so the call must re-select the in-range detection.
    state = _get_pin_state(app, _PID)
    state.locked_track_id = 99

    _run_assist(app, _AssistDetector([_det(0.5, 1)]), monkeypatch)

    # The stale lock isn't found, so the nearest in-range detection is chosen.
    assert app._detection_pin_states[_PID].locked_track_id == 1


# ---------------------------------------------------------------------------
# Assist drives every controlled marker simultaneously
# ---------------------------------------------------------------------------


def test_assist_drives_two_controlled_markers_independently(monkeypatch) -> None:
    """Assist refines *every* controlled marker. Two markers, two anchors, each
    glides onto the detection nearest its own anchor, and each keeps its own
    per-marker pin state + ghost."""
    from openfollow.psn import Marker

    m1, m2 = Marker(1, ""), Marker(2, "")
    m1.set_pos(0.0, 0.0, 0.0)
    m2.set_pos(8.0, 0.0, 0.0)
    server = _MultiMarkerServer({1: m1, 2: m2})
    app = _make_app(
        detection_cfg=_assist_cfg(assist_radius_m=2.0),  # smoothing 1, strength 1
        server=server,
        selected_id=1,
        controlled_ids=[1, 2],
        resolution=(1000, 1000),
    )
    # Anchor 1 at (1,0), anchor 2 at (8,0).
    _seed_anchor(app, 1.0, 0.0, 0.0, mid=1)
    _seed_anchor(app, 8.0, 0.0, 0.0, mid=2)
    # Detection A → world (1,0) [near anchor 1]; B → world (8,0) [near anchor 2].
    detector = _AssistDetector([_det(0.1, 11), _det(0.8, 22)])

    _run_assist(app, detector, monkeypatch)

    # Each registered marker glides onto its own nearest detection.
    assert m1.pos[0] == pytest.approx(1.0)
    assert m2.pos[0] == pytest.approx(8.0)
    # Each marker owns its own state + ghost.
    assert set(app._detection_pin_states) == {1, 2}
    assert set(app._assist_manual) == {1, 2}
    s1, s2 = app._detection_pin_states[1], app._detection_pin_states[2]
    assert s1 is not s2
    assert s1.locked_track_id == 11
    assert s2.locked_track_id == 22
    assert s1.attached_marker_id == 1
    assert s2.attached_marker_id == 2


@pytest.mark.parametrize("pin_point", ["top", "bottom"])
def test_assist_markers_on_one_plane_unproject_each_detection_once(monkeypatch, pin_point: str) -> None:
    from openfollow.psn import Marker

    m1, m2 = Marker(1, ""), Marker(2, "")
    app = _make_app(
        detection_cfg=_assist_cfg(pin_point=pin_point),
        server=_MultiMarkerServer({1: m1, 2: m2}),
        selected_id=1,
        controlled_ids=[1, 2],
        resolution=(1000, 1000),
    )
    _seed_anchor(app, 1.0, 0.0, 1.5, mid=1)
    _seed_anchor(app, 8.0, 0.0, 1.5, mid=2)
    calls: list[float] = []

    def _counting(params, screen_pt, w, h, plane_z):  # noqa: ANN001, ANN202
        calls.append(plane_z)
        return _linear_unproject(params, screen_pt, w, h, plane_z)

    _run(app, _AssistDetector([_det(0.1, 11), _det(0.8, 22)]), monkeypatch, unproject=_counting)

    assert len(calls) == 2


def test_a_second_frame_with_one_locked_and_one_free_marker_still_unprojects_each_detection_once(monkeypatch) -> None:
    from openfollow.psn import Marker

    app = _make_app(
        detection_cfg=_assist_cfg(pin_point="top", assist_radius_m=1.0),
        server=_MultiMarkerServer({1: Marker(1, ""), 2: Marker(2, "")}),
        selected_id=1,
        controlled_ids=[1, 2],
        resolution=(1000, 1000),
    )
    _seed_anchor(app, 1.0, 0.0, 1.5, mid=1)
    _seed_anchor(app, 30.0, 0.0, 1.5, mid=2)
    calls: list[float] = []

    def _counting(params, screen_pt, w, h, plane_z):  # noqa: ANN001, ANN202
        calls.append(plane_z)
        return _linear_unproject(params, screen_pt, w, h, plane_z)

    detector = _AssistDetector([_det(0.1, 11), _det(0.8, 22)])
    _run(app, detector, monkeypatch, unproject=_counting)
    calls.clear()
    _run(app, detector, monkeypatch, unproject=_counting)

    assert app._detection_pin_states[1].locked_track_id == 11
    assert app._detection_pin_states[2].locked_track_id is None
    assert len(calls) == 2


class TestUnprojectionsAreKeptBetweenResults:
    """The detector steps slower than the frame loop: a frame asking the same as the last one unprojects nothing."""

    @staticmethod
    def _setup(mode: str, monkeypatch) -> tuple[SimpleNamespace, _StubMarker, list[float], object]:
        from openfollow.runtime.services_detection_pin import UnprojectCache

        marker = _StubMarker(1)
        marker.set_pos(0.0, 2.0, 1.7)
        cfg = _replace_cfg(pin_point="top") if mode == "replace" else _assist_cfg(pin_point="top")
        app = _riser_app(cfg, 0.0, marker)
        if mode == "assist":
            _seed_anchor(app, 0.0, 2.0, 1.7)
        calls: list[float] = []
        import openfollow.runtime.services_detection_pin as module

        real = module.unproject_to_plane

        def _counting(params, screen_pt, w, h, plane_z):  # noqa: ANN001, ANN202
            calls.append(plane_z)
            return real(params, screen_pt, w, h, plane_z)

        monkeypatch.setattr(module, "unproject_to_plane", _counting)
        return app, marker, calls, UnprojectCache()

    @staticmethod
    def _frame(app: SimpleNamespace, mode: str, box: _StubDetection, cache: object) -> None:
        cam, pt = _buffers()
        apply_detection_pin(
            app,
            person_detector=_StubDetector(box) if mode == "replace" else _AssistDetector([box]),
            unproject_cam_buffer=cam,
            screen_point_buffer=pt,
            unproject_cache=cache,
        )

    @pytest.mark.parametrize("mode", ["replace", "assist"])
    def test_a_frame_without_a_new_result_unprojects_nothing(self, monkeypatch, mode: str) -> None:
        app, _marker, calls, cache = self._setup(mode, monkeypatch)
        box = _person_box(app, 0.0, 2.0, 0.5, 2.2)
        self._frame(app, mode, box, cache)
        assert calls
        calls.clear()
        self._frame(app, mode, box, cache)
        assert calls == []

    @pytest.mark.parametrize("mode", ["replace", "assist"])
    @pytest.mark.parametrize(
        "change",
        ["result", "zones", "camera", "marker z", "lens", "frame size", "stage plane", "zone off", "feature off"],
    )
    def test_anything_the_unprojection_reads_unprojects_again(self, monkeypatch, mode: str, change: str) -> None:
        app, marker, calls, cache = self._setup(mode, monkeypatch)
        box = _person_box(app, 0.0, 2.0, 0.5, 2.2)
        self._frame(app, mode, box, cache)
        calls.clear()
        if change == "result":
            box = _person_box(app, 0.0, 2.1, 0.5, 2.2)
        elif change == "zones":
            app._config.trigger_zones.zones[0].z_offset = 0.6
        elif change == "camera":
            moved = CameraConfig(pos_x=0.0, pos_y=-15.0, pos_z=8.5, pitch=-20.0, yaw=0.0, roll=0.0, fov=60.0)
            app._camera = SimpleNamespace(to_config=lambda: moved)
        elif change == "lens":
            app._config.camera.lens_k1 = 0.05
        elif change == "frame size":
            # The same pixels in a smaller frame: only the frame size differs.
            app._video_receiver.resolution = (1280, 720)
            box = _StubDetection(box.x1 * 1.5, box.y1 * 1.5, box.x2 * 1.5, box.y2 * 1.5, track_id=box.track_id)
        elif change == "stage plane":
            app._config.grid.z_offset = 0.2
        elif change == "zone off":
            app._config.trigger_zones.zones[0].raise_markers = False
        elif change == "feature off":
            app._config.ui = UiConfig(shown_features=["detection", "zones"])
        elif mode == "replace":
            marker.set_pos(0.0, 2.0, 1.8)
        else:
            _seed_anchor(app, 0.0, 2.0, 1.8)
        self._frame(app, mode, box, cache)
        assert calls

    def test_a_marker_z_change_keeps_the_feet(self, monkeypatch) -> None:
        app, marker, calls, cache = self._setup("replace", monkeypatch)
        box = _person_box(app, 0.0, 2.0, 0.5, 2.2)
        self._frame(app, "replace", box, cache)
        calls.clear()
        marker.set_pos(0.0, 2.0, 1.8)
        self._frame(app, "replace", box, cache)
        assert calls == [pytest.approx(1.8 + 0.5)]

    def test_what_no_frame_asked_for_is_let_go(self, monkeypatch) -> None:
        app, _marker, calls, cache = self._setup("replace", monkeypatch)
        first = _person_box(app, 0.0, 2.0, 0.5, 2.2)
        self._frame(app, "replace", first, cache)
        self._frame(app, "replace", _person_box(app, 0.0, 2.1, 0.5, 2.2), cache)
        self._frame(app, "replace", _person_box(app, 0.0, 2.2, 0.5, 2.2), cache)
        calls.clear()
        self._frame(app, "replace", first, cache)
        assert calls


def test_assist_two_markers_glide_home_without_detector(monkeypatch) -> None:
    """No detector / no detections: every controlled marker glides toward its
    own anchor (operator keeps control), never snaps, never freezes."""
    from openfollow.psn import Marker

    m1, m2 = Marker(1, ""), Marker(2, "")
    server = _MultiMarkerServer({1: m1, 2: m2})
    app = _make_app(
        detection_cfg=_assist_cfg(smoothing=0.5),
        server=server,
        selected_id=1,
        controlled_ids=[1, 2],
        resolution=(1000, 1000),
    )
    _seed_anchor(app, 0.0, 0.0, 0.0, mid=1)
    _seed_anchor(app, 0.0, 0.0, 0.0, mid=2)
    m1.set_pos(4.0, 0.0, 0.0)  # parked away from anchor 1
    m2.set_pos(10.0, 0.0, 0.0)  # parked away from anchor 2

    _run_assist(app, None, monkeypatch)  # no detector

    # Each output glides toward its own anchor (origin), not snaps.
    assert m1.pos[0] == pytest.approx(2.0)  # 4 → 4 + 0.5·(0 − 4)
    assert m2.pos[0] == pytest.approx(5.0)  # 10 → 10 + 0.5·(0 − 10)
    assert app._detection_pin_states[1].locked_track_id is None
    assert app._detection_pin_states[2].locked_track_id is None


# ---------------------------------------------------------------------------
# Pruning – a marker leaving the driven set sheds its ghost + state
# ---------------------------------------------------------------------------


def test_assist_prunes_ghost_and_state_when_marker_leaves_controlled_ids(monkeypatch) -> None:
    """A marker dropped from ``controlled_marker_ids`` loses its ghost + pin
    state on the next assist call, so a later re-add re-seeds fresh."""
    from openfollow.psn import Marker

    m1, m2 = Marker(1, ""), Marker(2, "")
    server = _MultiMarkerServer({1: m1, 2: m2})
    app = _make_app(
        detection_cfg=_assist_cfg(assist_radius_m=50.0),
        server=server,
        selected_id=1,
        controlled_ids=[1, 2],
        resolution=(1000, 1000),
    )
    _seed_anchor(app, 0.0, 0.0, 0.0, mid=1)
    _seed_anchor(app, 0.0, 0.0, 0.0, mid=2)

    _run_assist(app, _AssistDetector([]), monkeypatch)
    assert set(app._assist_manual) == {1, 2}
    assert set(app._detection_pin_states) == {1, 2}

    # Operator removes marker 2 from the controlled set.
    app._controlled_ids = [1]
    _run_assist(app, _AssistDetector([]), monkeypatch)

    assert set(app._assist_manual) == {1}
    assert set(app._detection_pin_states) == {1}


def test_assist_prunes_ghost_when_disengaged(monkeypatch) -> None:
    app = _assist_app(_assist_cfg(assist_radius_m=50.0))
    _seed_anchor(app, 1.0, 0.0, 0.0)
    assert app._assist_manual  # ghost exists while assist is active

    # Operator switches to replace mode – the next pin call drops the ghost so
    # a later re-engage re-seeds from the live marker, not a stale anchor.
    app._config.detection.pin_mode = "replace"
    _run_assist(app, _StubDetector(_det(0.5, 1)), monkeypatch)
    assert app._assist_manual == {}


def test_assist_prunes_stale_ghost_when_pinned_id_changes(monkeypatch) -> None:
    from openfollow.psn import Marker

    app = _assist_app(_assist_cfg(assist_radius_m=50.0))
    app._assist_manual[5] = Marker(5, "")  # leftover from a previously-pinned id
    app._detection_pin_states[5] = DetectionPinState()  # and its stale state
    _seed_anchor(app, 0.0, 0.0, 0.0)  # current pinned id is _PID

    _run_assist(app, _AssistDetector([_det(0.5, 1)]), monkeypatch)

    # The stale ghost + state are dropped; only the current id survives.
    assert set(app._assist_manual) == {_PID}
    assert set(app._detection_pin_states) == {_PID}


# ---------------------------------------------------------------------------
# assist_active / is_assist_controlled predicate truth table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("enabled", "pin_mode", "expected"),
    [
        (True, "assist", True),
        (True, "replace", False),
        (False, "assist", False),
        (False, "replace", False),
    ],
)
def test_assist_active_truth_table(enabled: bool, pin_mode: str, expected: bool) -> None:
    cfg = DetectionConfig(enabled=enabled, pin_mode=pin_mode)
    app = _make_app(detection_cfg=cfg, controlled_ids=[_PID])
    assert assist_active(app) is expected


@pytest.mark.parametrize(
    ("enabled", "pin_mode", "marker_id", "expected"),
    [
        (True, "assist", _PID, True),  # active + controlled
        (True, "assist", 99, False),  # active but uncontrolled
        (True, "assist", None, False),  # no selection
        (True, "replace", _PID, False),  # wrong mode
        (False, "assist", _PID, False),  # detection off
    ],
)
def test_is_assist_controlled_truth_table(enabled: bool, pin_mode: str, marker_id: int | None, expected: bool) -> None:
    cfg = DetectionConfig(enabled=enabled, pin_mode=pin_mode)
    app = _make_app(detection_cfg=cfg, controlled_ids=[_PID])
    assert is_assist_controlled(app, marker_id) is expected


# ---------------------------------------------------------------------------
# Replace mode does not consult the assist path
# ---------------------------------------------------------------------------


def test_replace_mode_does_not_read_detections(monkeypatch) -> None:
    """``pin_mode=replace`` must not touch the assist path – proven by a
    detector whose ``detections`` property raises if read."""
    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=1.0)
    assert cfg.pin_mode == "replace"
    app = _make_app(detection_cfg=cfg, resolution=(1000, 1000))
    marker = app._server.get_marker(0)

    class _ReplaceOnlyDetector:
        def __init__(self, tracked: _StubDetection) -> None:
            self.tracked_detection = tracked
            self.confidence_threshold = 0.2
            self.coast_s = 0.5
            self.available = True

        @property
        def detections(self):  # noqa: ANN202
            raise AssertionError("replace mode must not consult .detections")

    detector = _ReplaceOnlyDetector(_det(0.5, 7))  # world (5,0)

    _run(app, detector, monkeypatch, unproject=_linear_unproject)

    # Replace path drove the marker from tracked_detection without error.
    assert marker.pos[0] == pytest.approx(5.0)


# ---------------------------------------------------------------------------
# Attached-box highlight: the pin records which detection track drives which
# marker so the overlay can paint that one box in the marker's colour.
# ---------------------------------------------------------------------------


def test_assist_records_attached_track_and_marker(monkeypatch) -> None:
    app = _assist_app(_assist_cfg())
    _seed_anchor(app, 5.0, 0.0, 0.0)  # anchor by the in-range person at world (5,0)

    _run_assist(app, _AssistDetector([_det(0.5, 7), _det(0.9, 2)]), monkeypatch)

    state = app._detection_pin_states[_PID]
    assert state.locked_track_id == 7
    assert state.attached_track_id == 7
    assert state.attached_marker_id == _PID


def test_assist_clears_attached_track_when_gliding_home(monkeypatch) -> None:
    app = _assist_app(_assist_cfg(assist_radius_m=1.0))
    _seed_anchor(app, 0.0, 0.0, 0.0)  # nobody within 1m of the anchor

    _run_assist(app, _AssistDetector([_det(0.9, 7)]), monkeypatch)  # world (9,0)

    state = app._detection_pin_states[_PID]
    assert state.locked_track_id is None
    assert state.attached_track_id is None
    assert state.attached_marker_id == _PID


def test_replace_records_attached_track_and_marker(monkeypatch) -> None:
    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=1.0)
    app = _make_app(detection_cfg=cfg, resolution=(1000, 1000))

    _run(app, _StubDetector(_det(0.5, 4)), monkeypatch, unproject=_linear_unproject)

    state = app._detection_pin_states[0]
    assert state.attached_track_id == 4
    assert state.attached_marker_id == 0  # _StubMarker default id


def test_replace_leaves_a_marker_the_touch_remote_holds(monkeypatch) -> None:
    from openfollow.input.touch_remote import TouchRemote

    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=1.0)
    app = _make_app(detection_cfg=cfg, resolution=(1000, 1000))
    marker = app._server.get_marker(0)
    before = marker.pos
    app._touch_remote = TouchRemote()
    app._touch_remote.hold(app._touch_remote.open(), 0)

    _run(app, _StubDetector(_det(0.5, 4)), monkeypatch, unproject=_linear_unproject)

    assert marker.pos == before
    assert app._detection_pin_states == {}


def test_replace_clears_attached_track_when_detection_lost(monkeypatch) -> None:
    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=1.0)
    app = _make_app(detection_cfg=cfg, resolution=(1000, 1000))

    _run(app, _StubDetector(_det(0.5, 4)), monkeypatch, unproject=_linear_unproject)
    assert app._detection_pin_states[0].attached_track_id == 4

    # Detection lost – the attachment clears so no box stays lit.
    _run(app, _StubDetector(None))
    state = app._detection_pin_states[0]
    assert state.attached_track_id is None
    assert state.attached_marker_id is None


# ---------------------------------------------------------------------------
# Assist – edge paths
# ---------------------------------------------------------------------------


def test_get_or_create_manual_marker_unseeded_when_registered_missing() -> None:
    app = _make_app(detection_cfg=_assist_cfg(), server=_MultiMarkerServer({}))
    ghost = get_or_create_manual_marker(app, _PID)
    # No registered marker to seed from -> ghost stays at the origin default.
    assert ghost.pos == (0.0, 0.0, 0.0)
    assert app._assist_manual[_PID] is ghost


def test_assist_noop_when_out_marker_missing(monkeypatch) -> None:
    app = _make_app(
        detection_cfg=_assist_cfg(),
        server=_MultiMarkerServer({}),
        selected_id=_PID,
        controlled_ids=[_PID],
        resolution=(1000, 1000),
    )

    _run_assist(app, _AssistDetector([_det(0.5, 1)]), monkeypatch)

    # Output marker can't be resolved -> the loop skips that id before creating
    # any pin state, so nothing is driven and no glide is seeded.
    assert _PID not in app._detection_pin_states


@pytest.mark.parametrize("no_feed", ["no-caps", "last-picture"])
def test_with_no_feed_each_output_glides_to_its_anchor_past_a_stale_detection(monkeypatch, no_feed: str) -> None:
    """Nobody is placed on a picture that is not arriving: the operator's anchor leads."""
    app = _assist_app(_assist_cfg(smoothing=0.5))
    if no_feed == "no-caps":
        app._video_receiver.resolution = (0, 0)
    else:
        app._video_receiver.showing_last_frame = True
    out = app._server.get_marker(_PID)
    out.set_pos(0.0, 0.0, 0.0)
    _seed_anchor(app, 4.0, 1.0, 0.0)

    # The detector's last box (world (5, 0)) sits within reach of the anchor.
    _run_assist(app, _AssistDetector([_det(0.5, 1)]), monkeypatch)
    assert out.pos == pytest.approx((2.0, 0.5, 0.0))
    _run_assist(app, _AssistDetector([_det(0.5, 1)]), monkeypatch)
    assert out.pos == pytest.approx((3.0, 0.75, 0.0))
    assert app._detection_pin_states[_PID].attached_track_id is None


def test_assist_skips_non_finite_detection_in_nearest_search(monkeypatch) -> None:
    app = _assist_app(_assist_cfg(assist_radius_m=50.0))
    out = app._server.get_marker(_PID)
    _seed_anchor(app, 0.0, 0.0, 0.0)

    _run(
        app,
        _AssistDetector([_det(0.5, 1)]),
        monkeypatch,
        unproject=lambda *_a, **_k: np.array([[np.nan, np.nan, 0.0]]),
    )

    # The only detection unprojects to a non-finite point -> dropped; the
    # output glides home to the anchor (no lock).
    state = app._detection_pin_states[_PID]
    assert state.locked_track_id is None
    assert out.pos[0] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Pruning helpers (direct unit cover of the set-keyed signature)
# ---------------------------------------------------------------------------


def test_prune_manual_markers_keeps_set_drops_rest() -> None:
    from openfollow.psn import Marker

    app = _make_app(detection_cfg=_assist_cfg())
    app._assist_manual = {1: Marker(1, ""), 2: Marker(2, ""), 3: Marker(3, "")}
    _prune_manual_markers(app, keep={1, 3})
    assert set(app._assist_manual) == {1, 3}


def test_prune_pin_states_keeps_set_drops_rest() -> None:
    app = _make_app(detection_cfg=_assist_cfg())
    app._detection_pin_states = {1: DetectionPinState(), 2: DetectionPinState(), 3: DetectionPinState()}
    _prune_pin_states(app, keep={2})
    assert set(app._detection_pin_states) == {2}


def test_get_pin_state_is_per_marker_and_persistent() -> None:
    app = _make_app(detection_cfg=_assist_cfg())
    s1a = _get_pin_state(app, 1)
    s1b = _get_pin_state(app, 1)
    s2 = _get_pin_state(app, 2)
    assert s1a is s1b  # same id reuses the same state
    assert s1a is not s2  # different ids are independent


# --------------------------------------------------------------------------- #
# Frame-rate-independent smoothing / prediction (time-aware filter)
# --------------------------------------------------------------------------- #


def test_advance_smoothing_nominal_matches_legacy_formula() -> None:
    cfg = SimpleNamespace(detection=DetectionConfig(enabled=False, prediction=2.0, smoothing=0.5))
    st = DetectionPinState()

    # First call seeds (velocity 0 -> predicted == target).
    assert _advance_smoothing(st, 1.0, 2.0, cfg, NOMINAL_FRAME_DT) == (1.0, 2.0)

    # Second call: vel = 0.3*delta, predicted = target + vel*prediction,
    # smooth += smoothing*(predicted - smooth).
    x2, y2 = _advance_smoothing(st, 2.0, 2.0, cfg, NOMINAL_FRAME_DT)
    vel = 0.3 * (2.0 - 1.0)
    predicted = 2.0 + vel * 2.0
    assert x2 == pytest.approx(1.0 + 0.5 * (predicted - 1.0))
    assert y2 == pytest.approx(2.0)


def test_pin_velocity_is_frame_rate_independent() -> None:
    """A target moving at a constant world speed converges to the same
    per-nominal-frame velocity whether sampled at 60fps or 30fps."""
    cfg = SimpleNamespace(detection=DetectionConfig(enabled=False, prediction=8.0, smoothing=0.5))
    speed = 2.0  # world units per second
    nominal = NOMINAL_FRAME_DT

    s60 = DetectionPinState()
    x = 0.0
    for _ in range(300):
        x += speed * nominal  # one 60fps frame of travel
        _advance_smoothing(s60, x, 0.0, cfg, nominal)

    s30 = DetectionPinState()
    x = 0.0
    for _ in range(300):
        x += speed * (2 * nominal)  # one 30fps frame of travel
        _advance_smoothing(s30, x, 0.0, cfg, 2 * nominal)

    expected = speed * nominal  # per-nominal-frame velocity
    assert s60.vel_x == pytest.approx(expected, rel=1e-3)
    assert s30.vel_x == pytest.approx(expected, rel=1e-3)


def _capture_unproject_screen(monkeypatch) -> dict:  # noqa: ANN001
    """Patch unproject_to_plane to record the screen point it receives."""
    import openfollow.runtime.services_detection_pin as module

    recorded: dict[str, np.ndarray] = {}

    def _spy(_params, screen_pt, _w, _h, _plane_z):  # noqa: ANN001, ANN202
        recorded["screen"] = np.array(screen_pt, dtype=float).copy()
        return np.array([[1.0, 2.0, 0.0]], dtype=np.float64)

    monkeypatch.setattr(module, "unproject_to_plane", _spy)
    return recorded


def test_replace_pin_passes_raw_screen_when_lens_zero(monkeypatch) -> None:
    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=1.0)
    app = _make_app(detection_cfg=cfg)  # lens_k1 == lens_k2 == 0
    detector = _StubDetector(_StubDetection(0.6, 0.6, 0.8, 0.8))
    cam, pt = _buffers()
    recorded = _capture_unproject_screen(monkeypatch)

    apply_detection_pin(app, person_detector=detector, unproject_cam_buffer=cam, screen_point_buffer=pt)

    # Pin point reaches unproject unchanged: centre_x = 0.7*1920, top = 0.6*1080.
    assert recorded["screen"][0, 0] == pytest.approx(0.7 * 1920)
    assert recorded["screen"][0, 1] == pytest.approx(0.6 * 1080)


def test_replace_pin_undistorts_screen_when_lens_set(monkeypatch) -> None:
    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=1.0)
    app = _make_app(detection_cfg=cfg)
    app._config.camera.lens_k1 = -0.2  # barrel
    detector = _StubDetector(_StubDetection(0.6, 0.6, 0.8, 0.8))
    cam, pt = _buffers()
    recorded = _capture_unproject_screen(monkeypatch)

    apply_detection_pin(app, person_detector=detector, unproject_cam_buffer=cam, screen_point_buffer=pt)

    cx, cy = 960.0, 540.0  # 1920x1080 centre
    raw = np.hypot(0.7 * 1920 - cx, 0.6 * 1080 - cy)
    undist = np.hypot(recorded["screen"][0, 0] - cx, recorded["screen"][0, 1] - cy)
    # Undistorting a barrel-distorted detection pin pushes it outward.
    assert undist > raw


def test_replace_pin_takes_the_lens_centre_off_the_screen_point(monkeypatch) -> None:
    # A lens centre alone shifts the picture: the pinhole point is the pin less the centre's offset.
    cfg = DetectionConfig(enabled=True, pin_mode="replace", smoothing=1.0)
    app = _make_app(detection_cfg=cfg)
    app._config.camera.lens_cx, app._config.camera.lens_cy = 0.05, -0.02
    detector = _StubDetector(_StubDetection(0.6, 0.6, 0.8, 0.8))
    cam, pt = _buffers()
    recorded = _capture_unproject_screen(monkeypatch)

    apply_detection_pin(app, person_detector=detector, unproject_cam_buffer=cam, screen_point_buffer=pt)

    half_diag = 0.5 * np.hypot(1920.0, 1080.0)
    assert recorded["screen"][0, 0] == pytest.approx(0.7 * 1920 - 0.05 * half_diag)
    assert recorded["screen"][0, 1] == pytest.approx(0.6 * 1080 + 0.02 * half_diag)


def test_assist_pin_takes_the_lens_centre_off_the_screen_point(monkeypatch) -> None:
    cfg = _assist_cfg(assist_radius_m=50.0)
    app = _assist_app(cfg)  # 1000x1000 canvas
    app._config.camera.lens_cx, app._config.camera.lens_cy = -0.04, 0.03
    _seed_anchor(app, 1.0, 2.0, 0.0)
    detector = _AssistDetector([_det(0.7, 1, y1=0.6)])
    recorded = _capture_unproject_screen(monkeypatch)

    _run(app, detector)

    w, h = app._video_receiver.resolution
    half_diag = 0.5 * np.hypot(w, h)
    assert recorded["screen"][0, 0] == pytest.approx(0.7 * w + 0.04 * half_diag)
    assert recorded["screen"][0, 1] == pytest.approx(0.6 * h - 0.03 * half_diag)


def test_assist_pin_undistorts_screen_when_lens_set(monkeypatch) -> None:
    # The assist path unprojects detection pin points through the same lens
    # inversion as replace, so a barrel-distorted pin is pushed outward.
    cfg = _assist_cfg(assist_radius_m=50.0)
    app = _assist_app(cfg)  # 1000x1000 canvas
    app._config.camera.lens_k1 = -0.2  # barrel
    _seed_anchor(app, 1.0, 2.0, 0.0)
    detector = _AssistDetector([_det(0.7, 1, y1=0.6)])
    recorded = _capture_unproject_screen(monkeypatch)

    _run(app, detector)

    w, h = app._video_receiver.resolution
    cx, cy = w / 2.0, h / 2.0
    raw = np.hypot(0.7 * w - cx, 0.6 * h - cy)
    undist = np.hypot(recorded["screen"][0, 0] - cx, recorded["screen"][0, 1] - cy)
    # Undistorting a barrel-distorted detection pin pushes it outward.
    assert undist > raw


# ---------------------------------------------------------------------------
# PSN tracker status. Fully Automatic publishes how much detection vouches for
# the position it writes; every path that stops driving a marker hands back 1.0.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("score", "threshold", "expected"),
    [
        (0.2, 0.2, 0.5),  # at the threshold: just accepted
        (1.0, 0.2, 1.0),  # a perfect score
        (0.6, 0.2, 0.75),  # halfway up the accepted band
        (0.1, 0.2, 0.4375),  # a low-band recovery match continues the line below 0.5
        (0.0, 0.5, 0.0),  # clamped at 0
        (0.5, 1.0, 1.0),  # a threshold of 1 leaves nothing to grade by
        (0.9, 1.5, 1.0),
    ],
)
def test_detection_status_rescales_the_score_around_the_threshold(
    score: float, threshold: float, expected: float
) -> None:
    assert detection_status(score, threshold, grace_s=0.5) == pytest.approx(expected)


@pytest.mark.parametrize(("age_s", "factor"), [(0.0, 1.0), (0.25, 0.5), (0.5, 0.0), (0.75, 0.0)])
def test_detection_status_decays_linearly_across_the_grace_period(age_s: float, factor: float) -> None:
    matched = detection_status(0.6, 0.2, grace_s=0.5)
    assert detection_status(0.6, 0.2, age_s=age_s, grace_s=0.5) == pytest.approx(matched * factor)


def test_detection_status_with_no_grace_is_invalid_the_moment_the_track_is_lost() -> None:
    assert detection_status(0.9, 0.2, age_s=0.001, grace_s=0.0) == 0.0
    assert detection_status(0.9, 0.2, age_s=0.0, grace_s=0.0) == pytest.approx(detection_status(0.9, 0.2, grace_s=1.0))


def _status_cfg(**overrides) -> DetectionConfig:  # noqa: ANN003
    base = {
        "enabled": True,
        "pin_mode": "replace",
        "smoothing": 1.0,
        "prediction": 0.0,
        "confidence": 0.2,
        "grace_period_ms": 500,
    }
    base.update(overrides)
    return DetectionConfig(**base)  # type: ignore[arg-type]


def _tracked(score: float, *, age_s: float = 0.0) -> _StubDetection:
    return _StubDetection(0.45, 0.0, 0.55, 0.1, track_id=4, confidence=score, age_s=age_s)


def test_replace_writes_the_matched_detection_status(monkeypatch) -> None:
    app = _make_app(detection_cfg=_status_cfg(), resolution=(1000, 1000))
    marker = app._server.get_marker(0)

    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)

    assert marker.status == pytest.approx(0.75)
    assert app._detection_pin_states[0].status == pytest.approx(0.75)


def test_replace_writes_position_and_status_in_one_call(monkeypatch) -> None:
    """The PSN sender reads position and status under one lock; written in two
    calls, a packet could pair the new position with the previous frame's status."""

    class _RecordingMarker(_StubMarker):
        def __init__(self) -> None:
            super().__init__()
            self.writes: list[tuple[str, float | None]] = []

        def set_pos(self, x: float, y: float, z: float, *, status: float | None = None) -> None:
            super().set_pos(x, y, z, status=status)
            self.writes.append(("pos", status))

        def set_status(self, status: float) -> None:
            super().set_status(status)
            self.writes.append(("status", status))

    marker = _RecordingMarker()
    app = _make_app(detection_cfg=_status_cfg(), resolution=(1000, 1000), marker=marker)

    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)

    assert len(marker.writes) == 1
    assert marker.writes[0][0] == "pos"
    assert marker.writes[0][1] == pytest.approx(0.75)


def test_replace_decays_the_status_while_the_track_coasts(monkeypatch) -> None:
    app = _make_app(detection_cfg=_status_cfg(grace_period_ms=500), resolution=(1000, 1000))
    marker = app._server.get_marker(0)

    _run(app, _StubDetector(_tracked(0.6, age_s=0.25)), monkeypatch, unproject=_linear_unproject)

    assert marker.status == pytest.approx(0.375)


def test_replace_grades_against_the_detectors_threshold_not_the_config(monkeypatch) -> None:
    """The worker drains config changes between frames, so the threshold it
    actually runs is the detector's, not whatever the config holds this frame."""
    app = _make_app(detection_cfg=_status_cfg(confidence=0.2), resolution=(1000, 1000))
    marker = app._server.get_marker(0)

    _run(app, _StubDetector(_tracked(0.6), confidence_threshold=0.6), monkeypatch, unproject=_linear_unproject)

    assert marker.status == pytest.approx(0.5)


def test_replace_publishes_invalid_when_nobody_is_tracked(monkeypatch) -> None:
    app = _make_app(detection_cfg=_status_cfg(), resolution=(1000, 1000))
    marker = app._server.get_marker(0)
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)

    _run(app, _StubDetector(None))

    assert marker.status == 0.0
    assert app._detection_pin_states[0].status == 0.0


def test_replace_decays_against_the_detectors_grace_window_not_the_configs(monkeypatch) -> None:
    """The worker drains config on its own cadence, so the decay follows the
    grace window the tracker is actually coasting on."""
    app = _make_app(detection_cfg=_status_cfg(grace_period_ms=500), resolution=(1000, 1000))
    marker = app._server.get_marker(0)

    _run(app, _StubDetector(_tracked(0.6, age_s=0.25), coast_s=1.0), monkeypatch, unproject=_linear_unproject)

    assert marker.status == pytest.approx(0.75 * 0.75)


def test_replace_leaves_an_external_status_alone_when_the_detector_is_missing() -> None:
    app = _make_app(detection_cfg=_status_cfg(), resolution=(1000, 1000))
    marker = app._server.get_marker(0)
    marker.set_status(0.4)

    _run(app, None)

    assert marker.status == pytest.approx(0.4)
    assert app._detection_pin_states[0].status is None


def test_replace_restores_full_validity_when_the_detector_goes_missing(monkeypatch) -> None:
    app = _make_app(detection_cfg=_status_cfg(), resolution=(1000, 1000))
    marker = app._server.get_marker(0)
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert marker.status == pytest.approx(0.75)

    _run(app, None)

    assert marker.status == 1.0
    assert app._detection_pin_states[0].status is None


def test_replace_writes_invalid_when_the_resolution_is_unknown() -> None:
    app = _make_app(detection_cfg=_status_cfg(), resolution=(0, 0))
    marker = app._server.get_marker(0)
    marker.set_status(0.4)

    _run(app, _StubDetector(_tracked(0.6)))

    assert marker.status == 0.0
    assert app._detection_pin_states[0].status == 0.0


def test_replace_writes_invalid_when_the_pin_point_does_not_unproject(monkeypatch) -> None:
    app = _make_app(detection_cfg=_status_cfg(), resolution=(1000, 1000))
    marker = app._server.get_marker(0)
    marker.set_status(0.4)

    def _nan(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        return np.array([[np.nan, np.nan, 0.0]], dtype=np.float64)

    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_nan)

    assert marker.status == 0.0
    assert app._detection_pin_states[0].status == 0.0


@pytest.mark.parametrize("off", ["tracking", "feature"])
def test_turning_detection_off_restores_full_validity(monkeypatch, off: str) -> None:
    app = _make_app(detection_cfg=_status_cfg(), resolution=(1000, 1000))
    marker = app._server.get_marker(0)
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert marker.status == pytest.approx(0.75)

    if off == "tracking":
        app._config.detection = DetectionConfig(enabled=False)
    else:
        app._config.ui = UiConfig(shown_features=[])
    _run(app, _StubDetector(_tracked(0.6)))

    assert marker.status == 1.0
    assert app._detection_pin_states == {}


def test_pinning_another_marker_restores_the_one_released(monkeypatch) -> None:
    m1, m2 = _StubMarker(1), _StubMarker(2)
    app = _make_app(
        detection_cfg=_status_cfg(),
        resolution=(1000, 1000),
        server=_MultiMarkerServer({1: m1, 2: m2}),
        selected_id=1,
        controlled_ids=[1, 2],
    )
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert m1.status == pytest.approx(0.75)

    app._selected_id = 2
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)

    assert m1.status == 1.0
    assert m2.status == pytest.approx(0.75)


def test_a_detector_with_no_backend_releases_like_no_detector(monkeypatch) -> None:
    """A detector whose backend never loaded tracks nobody, ever, so it must not
    hold a hand-driven marker at 0.0 the way a live detector between sightings does."""
    app = _make_app(detection_cfg=_status_cfg(), resolution=(1000, 1000))
    marker = app._server.get_marker(0)
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert marker.status == pytest.approx(0.75)

    _run(app, _StubDetector(None, available=False))

    assert marker.status == 1.0
    assert app._detection_pin_states[0].status is None


def test_a_marker_leaving_the_controlled_set_is_restored(monkeypatch) -> None:
    m1 = _StubMarker(1)
    app = _make_app(
        detection_cfg=_status_cfg(pin_marker_id=1),
        resolution=(1000, 1000),
        server=_MultiMarkerServer({1: m1}),
        selected_id=1,
        controlled_ids=[1],
    )
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert m1.status == pytest.approx(0.75)

    app._controlled_ids = []
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)

    assert m1.status == 1.0


def test_switching_to_assist_restores_full_validity(monkeypatch) -> None:
    """The replace-driven marker stays controlled, so pruning by the controlled
    set alone would keep its state; the mode switch itself sheds it."""
    m1 = _StubMarker(1)
    app = _make_app(
        detection_cfg=_status_cfg(),
        resolution=(1000, 1000),
        server=_MultiMarkerServer({1: m1}),
        selected_id=1,
        controlled_ids=[1],
    )
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert m1.status == pytest.approx(0.75)

    app._config.detection = _assist_cfg()
    _run(app, _AssistDetector([]), monkeypatch, unproject=_linear_unproject)

    assert m1.status == 1.0
    assert app._detection_pin_states[1].status is None


def test_switching_to_assist_restores_full_validity_without_a_feed(monkeypatch) -> None:
    """With the feed down assist drives the output to its anchor; the replace status is released first."""
    m1 = _StubMarker(1)
    app = _make_app(
        detection_cfg=_status_cfg(),
        resolution=(1000, 1000),
        server=_MultiMarkerServer({1: m1}),
        selected_id=1,
        controlled_ids=[1],
    )
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert m1.status == pytest.approx(0.75)

    app._config.detection = _assist_cfg()
    app._video_receiver.resolution = (0, 0)
    _run(app, _AssistDetector([]), monkeypatch, unproject=_linear_unproject)

    assert m1.status == 1.0
    assert app._detection_pin_states[1].status is None


def test_a_mode_switch_sheds_the_other_modes_smoothing(monkeypatch) -> None:
    """Replace seeds its filter from the first target it sees. A filter assist
    left behind would make that first frame glide from assist's last person
    instead, so the switch starts replace from a clean state."""
    app = _assist_app(_assist_cfg(assist_radius_m=50.0, smoothing=0.5))
    marker = app._server.get_marker(_PID)
    _seed_anchor(app, 2.0, 0.0, 0.0)
    _run_assist(app, _AssistDetector([_det(0.2, 1)]), monkeypatch)  # inner filter now holds x = 2.0
    assert app._detection_pin_states[_PID].smooth_x == pytest.approx(2.0)

    app._config.detection = DetectionConfig(enabled=True, pin_mode="replace", smoothing=0.5, prediction=0.0)
    _run(app, _StubDetector(_det(0.8, 1)), monkeypatch, unproject=_linear_unproject)

    assert marker.pos[0] == pytest.approx(8.0)  # seeded on the new target, not eased from 2.0
    assert app._assist_manual == {}


def test_assist_never_writes_a_status(monkeypatch) -> None:
    app = _assist_app(_assist_cfg())
    out = app._server.get_marker(_PID)
    out.set_status(0.42)  # a sentinel: assist must not touch the field at all
    _seed_anchor(app, 4.0, 0.0, 0.0)

    _run_assist(app, _AssistDetector([_det(0.5, 1)]), monkeypatch)

    assert out.status == pytest.approx(0.42)
    assert app._detection_pin_states[_PID].status is None


def test_releasing_a_marker_the_server_no_longer_holds_is_tolerated(monkeypatch) -> None:
    by_id = {1: _StubMarker(1)}
    app = _make_app(
        detection_cfg=_status_cfg(),
        resolution=(1000, 1000),
        server=_MultiMarkerServer(by_id),
        selected_id=1,
        controlled_ids=[1],
    )
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)

    by_id.clear()
    app._selected_id = None
    _run(app, _StubDetector(_tracked(0.6)))

    assert app._detection_pin_states == {}


def _wire_app(marker, **kw) -> SimpleNamespace:  # noqa: ANN001, ANN003
    return _make_app(
        detection_cfg=_status_cfg(**kw),
        resolution=(1000, 1000),
        server=_MultiMarkerServer({marker.marker_id: marker}),
        selected_id=marker.marker_id,
        controlled_ids=[marker.marker_id],
    )


def test_fully_automatic_status_reaches_the_psn_tracker(monkeypatch) -> None:
    from openfollow.psn import Marker

    marker = Marker(1, "T1", clock=lambda: 1_000)
    app = _wire_app(marker)

    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)

    assert marker.to_psn_marker().status == pytest.approx(0.75)


def test_staleness_outranks_the_detection_status_on_the_wire(monkeypatch) -> None:
    from openfollow.psn import Marker

    marker = Marker(1, "T1", clock=lambda: 1_000)
    app = _wire_app(marker)
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)

    assert marker.to_psn_marker(stale=True).status == 0.0
    assert marker.to_psn_marker().status == pytest.approx(0.75)  # the stored value is untouched


def test_nobody_tracked_survives_the_per_frame_speed_write(monkeypatch) -> None:
    """``build_marker_visual_state`` rewrites every controlled marker's speed
    each frame, right after the pin. A 0.0 the pin wrote must not be promoted
    back to valid by that write."""
    from openfollow.psn import Marker

    marker = Marker(1, "T1", clock=lambda: 1_000)
    app = _wire_app(marker)
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)

    _run(app, _StubDetector(None))
    marker.set_speed(0.0, 0.0, 0.0)

    assert marker.to_psn_marker().status == 0.0


def test_release_restores_full_validity_on_the_wire(monkeypatch) -> None:
    from openfollow.psn import Marker

    marker = Marker(1, "T1", clock=lambda: 1_000)
    app = _wire_app(marker)
    _run(app, _StubDetector(None))
    assert marker.to_psn_marker().status == 0.0

    app._config.detection = DetectionConfig(enabled=False)
    _run(app, None)

    assert marker.to_psn_marker().status == 1.0


_ROW = [PathPointConfig(0, 1, 0.3, 0), PathPointConfig(10, 1, 0.3, 0)]


def _assist_on_a_row(slide_time: float = 0.0) -> tuple[SimpleNamespace, PathEngine]:
    """Assist with the anchor pressed onto a row along y = 1 at 0.3 m from (4, 1); the engine."""
    app = _assist_app(_assist_cfg())
    engine = PathEngine()
    path = PathConfig(name="row", active=True, points=_ROW)
    engine.reload(PathsConfig(slide_time=slide_time, paths=[path]), enabled=True)
    anchor = _seed_anchor(app, 4.0, 1.0, 0.3)
    engine.press(_PID, anchor.pos)
    anchor.set_pos(*engine.tick(0.0)[_PID])
    app._paths = engine
    return app, engine


def test_assist_keeps_the_output_of_a_marker_locked_on_a_path_on_it(monkeypatch) -> None:
    """The AI Assisted output stays on the anchor's path, and the anchor's place on it is left alone."""
    app, engine = _assist_on_a_row()
    # The person stands at (5, 0): within reach of the anchor, off the path along y = 1.
    _run_assist(app, _AssistDetector([_det(0.5, 1)]), monkeypatch)

    assert app._server.get_marker(_PID).pos == pytest.approx((5.0, 1.0, 0.3))
    assert app._assist_manual[_PID].pos == pytest.approx((4.0, 1.0, 0.3))
    assert engine.move(_PID, 0.0, 0.0, 0.0) == pytest.approx((4.0, 1.0, 0.3))


def test_released_from_its_path_an_output_glides_on_from_the_path(monkeypatch) -> None:
    app, engine = _assist_on_a_row()
    # The person stands at (5, 0), a metre off the path along y = 1 that holds the output.
    detector = _AssistDetector([_det(0.5, 1)])
    for _ in range(3):
        _run_assist(app, detector, monkeypatch)
    app._config.detection.smoothing = 0.1
    engine.release(_PID)
    ys = [1.0]
    for _ in range(200):
        _run_assist(app, detector, monkeypatch)
        ys.append(app._server.get_marker(_PID).pos[1])
    assert max(a - b for a, b in pairwise(ys)) < 0.2
    assert ys[-1] == pytest.approx(0.0, abs=0.01)


def test_handed_from_one_path_lock_to_another_an_output_starts_where_it_was(monkeypatch) -> None:
    app, engine = _assist_on_a_row()
    # The person stands at (5, 0), a metre off the path that holds the output.
    detector = _AssistDetector([_det(0.5, 1)])
    for _ in range(3):
        _run_assist(app, detector, monkeypatch)
    app._config.detection.smoothing = 0.1
    engine.release(_PID)
    engine.reload(PathsConfig(slide_time=1.0, paths=[PathConfig(name="row", active=True, points=_ROW)]), enabled=True)
    engine.press(_PID, app._assist_manual[_PID].pos)
    _run_assist(app, detector, monkeypatch)
    assert app._server.get_marker(_PID).pos[1] > 0.8


@pytest.mark.parametrize("off", ["tracking off", "fully automatic"])
def test_when_assist_stops_the_output_takes_the_lock_over_where_it_stands(monkeypatch, off: str) -> None:
    app, engine = _assist_on_a_row()
    _run_assist(app, _AssistDetector([_det(0.5, 1)]), monkeypatch)
    out = app._server.get_marker(_PID)
    assert out.pos == pytest.approx((5.0, 1.0, 0.3))
    if off == "tracking off":
        app._config.detection.enabled = False
    else:
        app._config.detection.pin_mode = "replace"
    # Fully Automatic tracking nobody leaves the marker where it is.
    _run(app, _StubDetector(None), monkeypatch, unproject=_linear_unproject)
    # The first push moves the marker on from the output's place, not the anchor's at x = 4.
    assert engine.move(_PID, 0.5, 0.0, 0.02) == pytest.approx((5.01, 1.0, 0.3))


def test_when_assist_stops_mid_pull_the_output_is_pulled_in_from_where_it_stands(monkeypatch) -> None:
    app, engine = _assist_on_a_row(slide_time=1.0)
    # The anchor is pressed from (4, 3); the person stands at (5, 3), the output half pulled in towards y = 1.
    anchor = _seed_anchor(app, 4.0, 3.0, 0.0)
    engine.release(_PID)
    engine.press(_PID, anchor.pos)
    anchor.set_pos(*engine.tick(0.5)[_PID])
    _run_assist(app, _AssistDetector([_det(0.5, 1, y1=0.3)]), monkeypatch)
    out = app._server.get_marker(_PID)
    assert out.pos == pytest.approx((5.0, 2.0, 0.15))
    app._config.detection.enabled = False
    _run_assist(app, _AssistDetector([]), monkeypatch)
    assert engine.tick(0.0)[_PID] == pytest.approx((5.0, 2.0, 0.15))
    assert engine.tick(1.0)[_PID] == pytest.approx((5.0, 1.0, 0.3))


@pytest.mark.parametrize("locked", [True, False])
def test_with_no_feed_an_output_glides_home_and_a_locked_one_on_its_path(monkeypatch, locked: bool) -> None:
    app, engine = _assist_on_a_row()
    app._config.detection.smoothing = 0.5
    app._video_receiver.resolution = (0, 0)
    out = app._server.get_marker(_PID)
    out.set_pos(6.0, 3.0, 0.0)
    if not locked:
        engine.release(_PID)
    _run_assist(app, _AssistDetector([]), monkeypatch)
    # Halfway from (6, 3) to the anchor at (4, 1); a locked output is put on the row along y = 1.
    assert out.pos == pytest.approx((5.0, 1.0, 0.3) if locked else (5.0, 2.0, 0.3))


def test_replace_keeps_a_marker_locked_on_a_path_on_it(monkeypatch) -> None:
    """Fully Automatic projects the person's place onto the marker's path, height included."""
    from openfollow.configuration import PathConfig, PathPointConfig, PathsConfig
    from openfollow.paths.engine import PathEngine

    app = _make_app(detection_cfg=_status_cfg(), resolution=(1000, 1000))
    engine = PathEngine()
    path = PathConfig(name="row", active=True, points=[PathPointConfig(0, 2, 0.3, 0), PathPointConfig(10, 2, 0.3, 0)])
    engine.reload(PathsConfig(slide_time=0.0, paths=[path]), enabled=True)
    engine.press(0, (5.0, 2.0, 0.0))
    engine.tick(0.0)
    app._paths = engine

    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)

    # The person stands at (5, 1); the path runs along y = 2 at 0.3 m.
    assert app._server.get_marker(0).pos == pytest.approx((5.0, 2.0, 0.3))


# ---------------------------------------------------------------------------
# Parked markers: detection leaves them where they were parked
# ---------------------------------------------------------------------------


def _two_assisted(monkeypatch) -> tuple[SimpleNamespace, object, object]:  # noqa: ANN001
    from openfollow.psn import Marker

    m1, m2 = Marker(1, ""), Marker(2, "")
    m2.set_pos(8.0, 0.0, 0.0)
    app = _make_app(
        detection_cfg=_assist_cfg(assist_radius_m=50.0),
        server=_MultiMarkerServer({1: m1, 2: m2}),
        selected_id=1,
        controlled_ids=[1, 2],
        resolution=(1000, 1000),
    )
    _seed_anchor(app, 0.0, 0.0, 0.0, mid=1)
    _seed_anchor(app, 8.0, 0.0, 0.0, mid=2)
    _run_assist(app, _AssistDetector([]), monkeypatch)
    return app, m1, m2


def test_assist_leaves_a_parked_marker_out_and_drops_its_anchor(monkeypatch) -> None:
    app, m1, m2 = _two_assisted(monkeypatch)
    app._parked_ids = frozenset({2})
    assert is_assist_controlled(app, 2) is False
    # A person right beside both markers: only the unparked one is pulled onto it.
    _run_assist(app, _AssistDetector([_det(0.5, 7)]), monkeypatch)
    assert m1.pos[0] == pytest.approx(5.0)
    assert m2.pos == (8.0, 0.0, 0.0)
    assert set(app._assist_manual) == {1}
    assert set(app._detection_pin_states) == {1}


def test_unparking_seeds_a_fresh_anchor_at_the_parked_position(monkeypatch) -> None:
    app, _m1, m2 = _two_assisted(monkeypatch)
    app._parked_ids = frozenset({2})
    _run_assist(app, _AssistDetector([]), monkeypatch)
    m2.set_pos(3.0, 4.0, 1.0)  # moved by the 2D mouse while parked
    app._parked_ids = frozenset()
    _run_assist(app, _AssistDetector([]), monkeypatch)
    assert app._assist_manual[2].pos == (3.0, 4.0, 1.0)
    assert m2.pos == pytest.approx((3.0, 4.0, 1.0))


def test_a_fully_automatic_pin_on_a_parked_marker_waits_and_releases_its_status(monkeypatch) -> None:
    marker_5 = _StubMarker(5)
    app = _make_app(
        detection_cfg=_status_cfg(pin_marker_id=5),
        server=_RecordingServer({5: marker_5}),
        controlled_ids=[3, 5],
        selected_id=3,
        resolution=(1000, 1000),
    )
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert marker_5.status == pytest.approx(0.75)
    driven = marker_5.pos

    app._parked_ids = frozenset({5})
    marker_5.set_pos(1.0, 1.0, 0.0)
    _run(app, _StubDetector(_tracked(0.9)), monkeypatch, unproject=_linear_unproject)
    assert marker_5.status == 1.0
    assert marker_5.pos == (1.0, 1.0, 0.0)
    assert app._detection_pin_states == {}

    app._parked_ids = frozenset()
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert marker_5.pos == pytest.approx(driven)


def test_a_pin_following_the_selection_waits_after_the_selected_marker_parks(monkeypatch) -> None:
    """Parking moves the selection on, but that is no choice of the operator's: the pin idles until one is made."""
    from openfollow.input.parking import select, set_parked

    marker_3, marker_5 = _StubMarker(3), _StubMarker(5)
    app = _make_app(
        detection_cfg=_status_cfg(pin_marker_id=-1),
        server=_RecordingServer({3: marker_3, 5: marker_5}),
        controlled_ids=[3, 5],
        selected_id=3,
        resolution=(1000, 1000),
    )
    app._config.ui = SimpleNamespace(shown_features=["detection"])
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert marker_3.status == pytest.approx(0.75)

    set_parked(app, [3])
    assert app._selected_id == 5
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert marker_5.pos == (0.0, 0.0, 0.0)
    assert marker_3.status == 1.0
    assert app._detection_pin_states == {}

    # Unparking is no selection either.
    set_parked(app, [])
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert app._detection_pin_states == {}

    select(app, 5)
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert marker_5.pos != (0.0, 0.0, 0.0)
    assert marker_5.status == pytest.approx(0.75)


def test_a_fixed_pin_is_not_held_back_by_a_park_driven_reselection(monkeypatch) -> None:
    from openfollow.input.parking import set_parked

    marker_3, marker_5 = _StubMarker(3), _StubMarker(5)
    app = _make_app(
        detection_cfg=_status_cfg(pin_marker_id=5),
        server=_RecordingServer({3: marker_3, 5: marker_5}),
        controlled_ids=[3, 5],
        selected_id=3,
        resolution=(1000, 1000),
    )
    set_parked(app, [3])
    _run(app, _StubDetector(_tracked(0.6)), monkeypatch, unproject=_linear_unproject)
    assert marker_5.status == pytest.approx(0.75)
