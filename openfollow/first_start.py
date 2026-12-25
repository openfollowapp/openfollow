# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The slow parts of a new image's first start, done while the boot splash says the station is being set up.

The image's ``openfollow-first-start.service`` runs this before the session, as the user the app runs as.
Everything here the session would do itself, behind a black screen: from a slow card, loading the graphics
driver, the app's modules and GStreamer's plugins and copying the bundled detection models takes a minute or
more. A step that fails is left to the session.
"""

from __future__ import annotations

import ctypes
import importlib
import logging
import os
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

_EGL_PLATFORM_SURFACELESS_MESA = 0x31DD


def load_the_app() -> None:
    """Read the app's modules once, so the app finds them in memory."""
    for name in ("openfollow.app", "openfollow.services", "openfollow.video.inputs", "openfollow.web.server"):
        importlib.import_module(name)


def load_the_graphics_driver() -> None:
    """Read Mesa's driver once, without a display: the splash still owns it, and the session needs the driver first."""
    egl = ctypes.CDLL("libEGL.so.1")
    egl.eglGetPlatformDisplay.restype = ctypes.c_void_p
    egl.eglGetPlatformDisplay.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    egl.eglInitialize.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    if not egl.eglInitialize(egl.eglGetPlatformDisplay(_EGL_PLATFORM_SURFACELESS_MESA, None, None), None, None):
        raise RuntimeError("EGL did not start")


def load_the_toolkit() -> None:
    """Read GTK and the picture library, which open no window by being imported."""
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Rsvg", "2.0")
    from gi.repository import Gtk, Rsvg  # noqa: F401


def scan_the_plugins() -> None:
    """Have GStreamer look through its plugins and write its registry."""
    import gi

    gi.require_version("Gst", "1.0")
    from gi.repository import Gst

    Gst.init(None)


def copy_the_models() -> None:
    """Copy the bundled detection models to where a station without a config keeps them."""
    from openfollow.configuration import DetectionConfig
    from openfollow.model_seed import bundled_models_dir, seed_bundled_models
    from openfollow.video.detection import resolve_detection_storage_path

    source = bundled_models_dir()
    if source is not None:
        seed_bundled_models(source, Path(resolve_detection_storage_path(DetectionConfig().storage_path)) / "models")


def write_it_out() -> None:
    """Put everything written so far on the card, which the app's first saved file would wait for otherwise."""
    os.sync()


STEPS: tuple[Callable[[], None], ...] = (
    load_the_graphics_driver,
    load_the_app,
    load_the_toolkit,
    scan_the_plugins,
    copy_the_models,
    write_it_out,
)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for step in STEPS:
        try:
            step()
        except Exception:
            logger.warning("%s failed; the app does it when it starts.", step.__name__, exc_info=True)


if __name__ == "__main__":
    main()
