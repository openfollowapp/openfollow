# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""GUI entry point for OpenFollow with GStreamer video overlay."""

from __future__ import annotations

import logging
import subprocess  # nosec B404
import sys
import time
from pathlib import Path
from typing import IO

from openfollow import OpenFollowApp
from openfollow.instance_lock import AlreadyRunningError, InstanceLockUnavailableError, acquire_instance_lock
from openfollow.logging_setup import setup_logging

logger = logging.getLogger(__name__)

# Circuit breaker: max 5 restarts within 5 minutes
_MAX_RESTARTS = 5
_RESTART_WINDOW = 300  # seconds

_ALREADY_RUNNING_ALERT = (
    'display alert "OpenFollow is already running" '
    'message "Quit the open copy of OpenFollow before starting another one." '
    "as critical giving up after 60"
)


def _alert_already_running() -> None:
    """Tell a Finder-launched second copy's operator why nothing opens."""
    if sys.platform != "darwin":
        return
    try:
        subprocess.run(["osascript", "-e", _ALREADY_RUNNING_ALERT], check=False, timeout=90)  # nosec B603 B607
    except (OSError, subprocess.SubprocessError):
        logger.debug("Could not show the already-running alert.", exc_info=True)


def main(*, log_file: Path | None = None) -> None:
    """Run the app, restarting it after a crash. ``log_file`` replaces stderr for the log."""
    config_path = sys.argv[1] if len(sys.argv) > 1 else "config.toml"

    # Before logging: the running copy owns the log file, and a rollover here would move it away from it.
    lock_problem: InstanceLockUnavailableError | None = None
    instance_lock: IO[str] | None
    try:
        instance_lock = acquire_instance_lock(config_path)
    except AlreadyRunningError as exc:
        setup_logging(level=logging.INFO)
        logger.error("%s Not starting a second copy.", exc)
        _alert_already_running()
        sys.exit(1)
    except InstanceLockUnavailableError as exc:
        instance_lock, lock_problem = None, exc

    # Configure logging with in-memory ring fallback for diagnostics.
    log_ring = setup_logging(level=logging.INFO, log_file=log_file)
    if lock_problem is not None:
        logger.warning("%s", lock_problem)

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

    del instance_lock  # held until here, across every restart


if __name__ == "__main__":
    main()
