# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""GUI entry point for OpenFollow with GStreamer video overlay."""

from __future__ import annotations

import logging
import signal
import sys
import time
from pathlib import Path
from typing import NoReturn

from openfollow import OpenFollowApp
from openfollow.diagnostics_archive import DiagnosticsArchive
from openfollow.logging_setup import RingBufferLogHandler, setup_logging
from openfollow.privilege.readiness import PACKAGED_PREFIX

logger = logging.getLogger(__name__)

# Circuit breaker: max 5 restarts within 5 minutes
_MAX_RESTARTS = 5
_RESTART_WINDOW = 300  # seconds


def _exit_in_order(_signum: int, _frame: object) -> NoReturn:
    # Once: a second signal must not cut the teardown short. No SIG_IGN, which child processes would inherit.
    signal.signal(signal.SIGTERM, lambda *_a: None)
    sys.exit(0)


def _loose_bundle_folders() -> tuple[Path, ...]:
    """Where a packaged station keeps bundles outside the archive; another install may share its home folder."""
    if sys.prefix != PACKAGED_PREFIX:
        return ()
    return (Path("/var/log/openfollow"), Path.home() / ".openfollow" / "diagnostics")


def main() -> None:
    config_path = sys.argv[1] if len(sys.argv) > 1 else "config.toml"

    archive = DiagnosticsArchive(config_path)
    # The in-memory ring is the bundle's log where there is no journal.
    log_ring = setup_logging(level=logging.INFO, extra_handlers=[archive.handler])
    archive.start(adopt=_loose_bundle_folders())
    # Until the GTK loop takes SIGTERM over, a stop during startup ends in order too.
    signal.signal(signal.SIGTERM, _exit_in_order)
    in_order = False
    try:
        _supervise(config_path, log_ring, archive)
        in_order = True
    except SystemExit as exc:
        in_order = not exc.code
        raise
    finally:
        archive.close(clean=in_order)


def _supervise(config_path: str, log_ring: RingBufferLogHandler, archive: DiagnosticsArchive) -> None:
    """Run the app, and again after a crash, until it ends in order or crashes too often."""
    restart_times: list[float] = []

    while True:
        # Monotonic clock: a wall-clock jump (late NTP sync, manual set) must
        # not widen or reset the breaker window on offline show LANs.
        current_time = time.monotonic()

        # Prune old restart times outside the window.
        restart_times = [t for t in restart_times if current_time - t < _RESTART_WINDOW]

        # Check if too many restarts in the window.
        if len(restart_times) >= _MAX_RESTARTS:
            logger.critical(
                "Circuit breaker triggered: %d restarts in %d seconds. Exiting.",
                len(restart_times),
                _RESTART_WINDOW,
            )
            sys.exit(1)

        app: OpenFollowApp | None = None
        try:
            app = OpenFollowApp(
                config_path=config_path,
                log_ring=log_ring,
                crash_restarts=len(restart_times),
                diagnostics_archive=archive,
            )
            app.run()
            break  # Clean exit
        except KeyboardInterrupt:
            logger.info("Interrupted by user.")
            break
        except SystemExit:
            raise
        except Exception:
            restart_times.append(time.monotonic())
            if app is not None:
                app._runtime_services.stop_kind = ""
            logger.exception(
                "Application crashed. Restarting in 2s... (%d/%d recent restarts)",
                len(restart_times),
                _MAX_RESTARTS,
            )
            time.sleep(2)
        finally:
            # Tear down the just-exited instance's started subsystems (web
            # serve + beacon threads/sockets, PSN/OTP/RTTrPM servers, video
            # receiver, MIDI) before the next generation. The native loop's own
            # finally only fires once Gtk.main() is entered, so a crash during
            # post-init setup (or before the loop) would otherwise leak them
            # into the respawn (port-bind fallback, multicast collisions).
            # shutdown() is idempotent, so a clean exit is a no-op; best-effort
            # so a teardown error can't mask the crash.
            if app is not None:
                try:
                    app._runtime_services.shutdown()
                except Exception:
                    logger.exception("Error tearing down the exited instance.")


if __name__ == "__main__":
    main()
