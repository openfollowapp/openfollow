# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The first start of a new image: the work done behind the splash, and the pictures the splash shows meanwhile."""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import cairo
import pytest

from openfollow import first_start, model_seed

pytestmark = pytest.mark.unit

_RENDERER = Path(__file__).resolve().parent.parent / "packaging" / "debian" / "render_first_start.py"


def test_every_module_of_the_first_step_exists() -> None:
    first_start.load_the_app()

    assert "openfollow.app" in sys.modules


class _Egl:
    """libEGL as far as the step calls it; *started* is what ``eglInitialize`` answers."""

    def __init__(self, started: int) -> None:
        self.calls: list[tuple[Any, ...]] = []

        def get(*args: Any) -> int:
            self.calls.append(args)
            return 7

        def initialize(*args: Any) -> int:
            self.calls.append(args)
            return started

        self.eglGetPlatformDisplay = get
        self.eglInitialize = initialize


def test_the_graphics_driver_is_loaded_without_a_display(monkeypatch: pytest.MonkeyPatch) -> None:
    egl = _Egl(started=1)
    monkeypatch.setattr(first_start.ctypes, "CDLL", lambda _name: egl)

    first_start.load_the_graphics_driver()

    assert egl.calls == [(0x31DD, None, None), (7, None, None)]


def test_a_graphics_driver_that_does_not_start_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(first_start.ctypes, "CDLL", lambda _name: _Egl(started=0))

    with pytest.raises(RuntimeError):
        first_start.load_the_graphics_driver()


def _gi(monkeypatch: pytest.MonkeyPatch, **libraries: Any) -> list[tuple[str, str]]:
    """Stand in for PyGObject with *libraries* only; returns the versions asked for."""
    asked: list[tuple[str, str]] = []
    repository = ModuleType("gi.repository")
    vars(repository).update(libraries)
    gi = ModuleType("gi")
    gi.require_version = lambda *args: asked.append(args)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    return asked


def test_the_toolkit_is_the_one_the_app_uses(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _gi(monkeypatch, Gtk=object(), Rsvg=object())

    first_start.load_the_toolkit()

    assert asked == [("Gtk", "3.0"), ("Rsvg", "2.0")]


def test_gstreamer_writes_its_plugin_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[Any] = []
    _gi(monkeypatch, Gst=SimpleNamespace(init=started.append))

    first_start.scan_the_plugins()

    assert started == [None]


def test_the_models_go_where_a_station_without_a_config_looks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from openfollow.video import detection

    bundled = tmp_path / "bundled"
    bundled.mkdir()
    (bundled / "yolo.onnx").write_bytes(b"model")
    asked: list[str] = []
    monkeypatch.setattr(model_seed, "bundled_models_dir", lambda: bundled)
    monkeypatch.setattr(
        detection, "resolve_detection_storage_path", lambda path: asked.append(path) or str(tmp_path / "yolo")
    )

    first_start.copy_the_models()

    assert (tmp_path / "yolo" / "models" / "yolo.onnx").read_bytes() == b"model"
    assert asked == [""]


def test_an_install_without_bundled_models_copies_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_seed, "bundled_models_dir", lambda: None)
    monkeypatch.setattr(model_seed, "seed_bundled_models", lambda *_a: pytest.fail("copied"))

    first_start.copy_the_models()


def test_the_card_is_written_after_every_other_step(monkeypatch: pytest.MonkeyPatch) -> None:
    done: list[str] = []
    monkeypatch.setattr(first_start.os, "sync", lambda: done.append("sync"))

    first_start.STEPS[-1]()

    assert done == ["sync"]


def test_a_step_that_fails_does_not_stop_the_next(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    done: list[str] = []

    def broken() -> None:
        raise OSError("no space left")

    monkeypatch.setattr(first_start, "STEPS", (broken, lambda: done.append("next")))

    with caplog.at_level(logging.WARNING):
        first_start.main()

    assert done == ["next"]
    assert "broken failed" in caplog.text


@pytest.fixture(scope="module")
def renderer() -> Any:
    spec = importlib.util.spec_from_file_location("render_first_start", _RENDERER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Logo:
    def get_dimensions(self) -> SimpleNamespace:
        return SimpleNamespace(width=694, height=190)

    def render_cairo(self, ctx: Any) -> None:
        ctx.set_source_rgb(1.0, 1.0, 1.0)
        ctx.rectangle(0, 0, 694, 190)
        ctx.fill()


def _rows(surface: Any, top: float, bottom: float) -> bytes:
    data, stride = bytes(surface.get_data()), surface.get_stride()
    return data[int(top * 1080) * stride : int(bottom * 1080) * stride]


def test_only_the_spinner_moves_between_the_pictures(renderer: Any) -> None:
    first, later = (renderer.picture(_Logo(), 1920, 1080, turn) for turn in (0.0, 0.5))

    assert (first.get_format(), first.get_width(), first.get_height()) == (cairo.FORMAT_RGB24, 1920, 1080)
    assert _rows(first, 0.60, 0.66) != _rows(later, 0.60, 0.66)
    assert _rows(first, 0.0, 0.60) == _rows(later, 0.0, 0.60)
    assert _rows(first, 0.66, 1.0) == _rows(later, 0.66, 1.0)


def test_the_picture_names_the_first_starts_page(renderer: Any) -> None:
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    surface = renderer.picture(_Logo(), 1920, 1080, 0.0)
    pixels = np.frombuffer(bytes(surface.get_data()), np.uint8).reshape(1080, surface.get_stride() // 4, 4)

    decoded, _, _ = cv2.QRCodeDetector().detectAndDecode(np.ascontiguousarray(pixels[:, :1920, :3]))

    assert decoded == "https://openfollow.app/docs/first-start"
