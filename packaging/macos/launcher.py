# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Entry point baked into the macOS .app bundle.

A single frozen binary serves four roles, dispatched on argv / env so the GUI,
the in-app model export, and the build-time self-check all run from one bundle:

- ``--export <args>``: re-exec target for the web UI's model download. The
  frozen ``sys.executable`` is the app (not python), so the export route
  (``web/routes.py``) re-invokes the app with a leading ``--export``; we forward
  the rest to ``export_onnx`` in-process.
- ``--coreml-compile <model> <cache-root>``: re-exec target that compiles a
  detection model for CoreML outside the app process
  (``openfollow/video/coreml_compile.py``).
- ``OPENFOLLOW_SELFCHECK=1``: import the native stack (gi/Gst + detection deps)
  and verify every typelib, GStreamer element and typefinder the app needs
  resolves from the bundle, then exit. Used by the DMG build's post-bundle
  verifier without opening a window.
- default: seed a per-user config + the bundled default model on first run, then
  launch the GUI, logging to ``~/Library/Logs/OpenFollow/openfollow.log``.

Imports are lazy so the module loads (and its seed logic stays unit-testable)
without GTK / GStreamer / torch present.
"""

from __future__ import annotations

import faulthandler
import os
import shutil
import sys
from pathlib import Path
from typing import Any

APP_NAME = "OpenFollow"
LOG_FILE_NAME = "openfollow.log"
SEED_CONFIG_NAME = "config.seed.toml"
STORAGE_PLACEHOLDER = "@STORAGE_PATH@"

# Every typelib the app pins; the spec freezes each as a hidden import.
REQUIRED_TYPELIBS = (
    ("Gtk", "3.0"),
    ("Gdk", "3.0"),
    ("Gst", "1.0"),
    ("GstApp", "1.0"),
    ("GstPbutils", "1.0"),
    ("GstVideo", "1.0"),
    ("Rsvg", "2.0"),
)

# Every element the app builds on macOS, each from a plugin the spec's allowlist
# could drop. tests/test_macos_bundle_contract.py checks this against the sources.
REQUIRED_GST_ELEMENTS = (
    # built by name
    "appsink",
    "avfvideosrc",
    "capsfilter",
    "decodebin",
    "fakesink",
    "filesrc",
    "gtksink",
    "imagefreeze",
    "jpegdec",
    "jpegenc",
    "queue",
    "rtpjitterbuffer",
    "rtspsrc",
    "srtsrc",
    "tee",
    "udpsrc",
    "valve",
    "videoconvert",
    "videoflip",
    "videoscale",
    "videotestsrc",
    # plugged by decodebin: PNG / WebP uploads and WebM / VP8 clips
    "pngdec",
    "webpdec",
    "matroskademux",
    "avdec_vp8",
    # plugged by decodebin: H.264 / H.265 over RTP and RTSP, MPEG-TS over RTP and SRT
    "rtph264depay",
    "rtph265depay",
    "rtpmp2tdepay",
    "h264parse",
    "h265parse",
    "tsdemux",
    # software H.264 / H.265 decoders; VideoToolbox takes a stream first where it can
    "avdec_h264",
    "avdec_h265",
)


def default_config_dir() -> Path:
    """Per-user, writable config home for the bundled app."""
    return Path.home() / "Library" / "Application Support" / APP_NAME


def default_log_file() -> Path:
    """Per-user log file, where macOS keeps an app's own logs (listed by Console)."""
    return Path.home() / "Library" / "Logs" / APP_NAME / LOG_FILE_NAME


def resource_root() -> Path:
    """Directory holding bundled data (seed config, default model).

    PyInstaller unpacks ``datas`` under ``sys._MEIPASS``; from a source tree it
    is this file's directory.
    """
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base)
    return Path(__file__).resolve().parent


def seed_user_data(config_dir: Path, resources: Path) -> Path:
    """Create the config dir and, on first run only, seed config + default model.

    Returns the config.toml path. Existing files are never overwritten, so an
    operator's edits survive across launches and reinstalls.
    """
    config_dir.mkdir(parents=True, exist_ok=True)
    storage_dir = config_dir / "yolo"
    config_path = config_dir / "config.toml"

    from openfollow.configuration import restore_empty_config

    # An empty config is restored from its backup, else removed: then it is seeded like a missing one.
    restore_empty_config(str(config_path))
    seed = resources / SEED_CONFIG_NAME
    if not config_path.exists() and seed.is_file():
        text = seed.read_text(encoding="utf-8").replace(STORAGE_PLACEHOLDER, str(storage_dir))
        config_path.write_text(text, encoding="utf-8")

    # Seed every bundled quality-tier model (never overwrite an existing file).
    models_src = resources / "models"
    if models_src.is_dir():
        models_dir = storage_dir / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        for model_src in sorted(models_src.glob("*.onnx")):
            model_dst = models_dir / model_src.name
            if not model_dst.exists():
                shutil.copyfile(model_src, model_dst)

    return config_path


def _export_workdir(export_args: list[str]) -> Path:
    """A writable working directory for the export.

    A Finder-launched .app runs with cwd ``/`` (read-only), and ultralytics
    downloads the .pt weights into cwd, so the export must run somewhere
    writable. Reuse the ``--output-dir`` the export route already passes (the
    writable ``<storage>/models`` dir) and return its parent (the storage root);
    fall back to the per-user storage dir when the flag is absent.
    """
    if "--output-dir" in export_args:
        idx = export_args.index("--output-dir")
        if idx + 1 < len(export_args):
            return Path(export_args[idx + 1]).expanduser().parent
    return default_config_dir() / "yolo"


def run_export(export_args: list[str]) -> int:
    """Run a YOLO->ONNX export in-process (the frozen re-exec target).

    Auto-install is disabled so a frozen ultralytics never shells out to pip;
    the bundle already carries onnx / onnxslim. The export runs from a writable
    storage dir because a Finder-launched .app's cwd is read-only.
    """
    os.environ.setdefault("YOLO_AUTOINSTALL", "false")

    workdir = _export_workdir(export_args)
    cache = workdir / "cache"
    for directory in (workdir, cache / "ultralytics", cache / "matplotlib"):
        directory.mkdir(parents=True, exist_ok=True)
    os.chdir(workdir)
    # ultralytics' settings file + matplotlib's font cache otherwise write to
    # paths that can be unwritable under a sandboxed launch; pin them in storage.
    os.environ.setdefault("YOLO_CONFIG_DIR", str(cache / "ultralytics"))
    os.environ.setdefault("MPLCONFIGDIR", str(cache / "matplotlib"))
    os.environ.setdefault("XDG_CACHE_HOME", str(cache))

    import export_onnx  # bundled as a hidden module (scripts/export_onnx.py)

    sys.argv = [export_onnx.__name__, *export_args]
    try:
        export_onnx.main()
    except SystemExit as exc:  # argparse / explicit exits
        return int(exc.code or 0)
    except Exception:  # noqa: BLE001 - surface a non-zero code to the caller
        import traceback

        traceback.print_exc()
        return 1
    return 0


def _typelibs_outside(repository: Any, root: str) -> list[str]:
    """Typelib files of every loaded namespace that lie outside ``root``.

    libgirepository falls back to its build-time prefix, so on the build host a
    typelib the freeze dropped still loads, from Homebrew. Paths are normalised
    without resolving links: PyInstaller links the typelib directory into
    ``sys._MEIPASS``.
    """
    root = os.path.normpath(root)
    paths = [repository.get_typelib_path(name) for name in sorted(repository.get_loaded_namespaces())]
    return [path for path in paths if os.path.commonpath((root, os.path.normpath(path))) != root]


def run_selfcheck() -> int:
    """Verify the bundled native stack resolves; print OK / FAIL, return 0 / 1."""
    try:
        import importlib

        import gi

        repository = gi.Repository.get_default()
        for namespace, version in REQUIRED_TYPELIBS:
            gi.require_version(namespace, version)
            # Loads Gtk / Gdk too, whose import would initialise the display a headless build has none of.
            repository.require(namespace, version)
            if namespace not in ("Gtk", "Gdk"):
                importlib.import_module(f"gi.repository.{namespace}")
        # Their overrides load GLibUnix / GioUnix, which no typelib depends on; GLib.unix_signal_add lives there.
        for namespace in ("GLib", "Gio"):
            importlib.import_module(f"gi.repository.{namespace}")
        bundle = getattr(sys, "_MEIPASS", None)
        if bundle and (outside := _typelibs_outside(repository, bundle)):
            print(f"FAIL: typelibs from outside the bundle: {', '.join(outside)}")
            return 1
        from gi.repository import Gst, GstPbutils

        Gst.init(None)
        missing = [name for name in REQUIRED_GST_ELEMENTS if Gst.ElementFactory.find(name) is None]
        if missing:
            print(f"FAIL: missing GStreamer elements: {', '.join(missing)}")
            return 1
        # decodebin identifies streams and uploads through its typefinders, not by element name.
        if Gst.Registry.get().find_plugin("typefindfunctions") is None:
            print("FAIL: missing GStreamer plugin: typefindfunctions")
            return 1
        # The camera list probes this provider alone (openfollow/video/inputs/avf.py).
        if Gst.DeviceProviderFactory.find("avfdeviceprovider") is None:
            print("FAIL: missing GStreamer device provider: avfdeviceprovider")
            return 1
        # The Media Gallery reads clip metadata through it; building one loads libgstpbutils.
        GstPbutils.Discoverer.new(Gst.SECOND)

        # Video input plugins are discovered by walking the package at runtime;
        # PyInstaller can miss the dynamically imported ones (see openfollow.spec).
        # Assert the registry resolves the full set, or the GUI crash-loops on the
        # first init_video with "Unknown video input type".
        from openfollow.video.inputs import get_registry

        registry = get_registry()
        expected_inputs = {"testpattern", "ndi", "srt", "rtsp", "rtp", "picam", "v4l2", "avf"}
        missing_inputs = expected_inputs - registry.keys()
        if missing_inputs:
            print(f"FAIL: missing video input plugins: {', '.join(sorted(missing_inputs))}")
            return 1

        for mod in ("onnxruntime", "cv2", "ultralytics"):
            importlib.import_module(mod)

        # Bottle templates import these openfollow submodules at render time
        # (`% from openfollow.<mod> import ...`); a missing one is invisible until
        # the first web request 500s. Import them here so the build catches it.
        template_mods = (
            "openfollow.web.labels",
            "openfollow.web.routes",
            "openfollow.palette",
            "openfollow.units",
            "openfollow.osc.parser",
            "openfollow.osc.template",
        )
        for mod in template_mods:
            importlib.import_module(mod)
    except Exception as exc:  # noqa: BLE001 - the self-check reports, never raises
        print(f"FAIL: {exc}")
        return 1
    print("OK")
    return 0


def run_gui() -> int:
    """Seed per-user data, then hand off to the normal GUI entry point.

    A Finder launch has no terminal, so the log goes to the log file, which takes
    stderr over: faulthandler writes a native crash's traceback there.
    """
    config_path = seed_user_data(default_config_dir(), resource_root())
    sys.argv = [sys.argv[0], str(config_path)]
    faulthandler.enable(file=2, all_threads=True)
    from openfollow.main import main

    main(log_file=default_log_file())
    return 0


def main(argv: list[str] | None = None) -> int:
    """Dispatch on argv / env. Returns a process exit code."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--export":
        return run_export(args[1:])
    if args and args[0] == "--coreml-compile":
        from openfollow.video.coreml_compile import main as compile_main

        return compile_main(args[1:])
    if os.environ.get("OPENFOLLOW_SELFCHECK") == "1":
        return run_selfcheck()
    return run_gui()


if __name__ == "__main__":
    raise SystemExit(main())
