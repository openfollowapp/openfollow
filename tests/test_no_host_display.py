# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The suite never connects to the display of the machine it runs on.

PyGObject opens the default display when GTK is imported. Without ``WAYLAND_DISPLAY``
that is still ``wayland-0`` in ``XDG_RUNTIME_DIR``, the Operator Screen's socket on a Pi.
"""

import os
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_IMPORT_GTK = """\
import gi
gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gtk
print(Gdk.Display.get_default())
"""


def _gdk() -> Any:
    try:
        import gi

        gi.require_version("Gdk", "3.0")
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gdk, Gtk  # noqa: F401
    except (ImportError, ValueError):
        pytest.skip("PyGObject / GTK 3 is not importable")
    return Gdk


def test_the_test_process_has_no_display() -> None:
    assert _gdk().Display.get_default() is None


def test_gtk_leaves_a_running_wayland_session_alone() -> None:
    """GTK imported with the environment the suite runs in, beside a session it could join."""
    _gdk()
    connections: list[bool] = []
    child_ended = threading.Event()

    def hang_up(listener: socket.socket) -> None:
        # A session that ends at once, so a client does not wait for its answer.
        while True:
            try:
                client, _ = listener.accept()
            except TimeoutError:
                if child_ended.is_set():
                    return
                continue
            client.close()
            connections.append(True)

    # Not tmp_path: a socket path holds about 100 bytes.
    with (
        tempfile.TemporaryDirectory(prefix="of-", dir="/tmp") as runtime_dir,
        socket.socket(socket.AF_UNIX) as listener,
    ):
        listener.bind(str(Path(runtime_dir) / "wayland-0"))
        listener.settimeout(0.05)
        listener.listen()
        session = threading.Thread(target=hang_up, args=(listener,), daemon=True)
        session.start()
        try:
            run = subprocess.run(
                [sys.executable, "-c", _IMPORT_GTK],
                env={**os.environ, "XDG_RUNTIME_DIR": runtime_dir},
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            child_ended.set()
            session.join(5.0)

    assert connections == []
    assert (run.returncode, run.stdout) == (0, "None\n"), run.stderr
