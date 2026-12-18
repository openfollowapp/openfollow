# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
"""Restart or shut down the station's computer."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

from openfollow.privilege.capabilities import SYSTEM_POWEROFF, SYSTEM_REBOOT, Capability, CapabilityState

if TYPE_CHECKING:
    from openfollow.privilege.broker import PrivilegeBroker

RESTART = "restart"
SHUTDOWN = "shutdown"

# systemctl queues the job and returns; systemd then stops OpenFollow like any orderly stop.
_COMMANDS: dict[str, tuple[Capability, str, str]] = {
    RESTART: (SYSTEM_REBOOT, "reboot", "Restart the station"),
    SHUTDOWN: (SYSTEM_POWEROFF, "poweroff", "Shut down the station"),
}
_TIMEOUT_S = 15.0


@dataclass(frozen=True)
class Refusal:
    """Why a restart or shutdown did not start, and the next step."""

    error: str
    action: str = ""


NOT_OFFERED = Refusal("This station cannot do that.")
UPDATE_RUNNING = Refusal("An update is running.", "Try again once it has finished.")
# What a second action says while one has started.
STARTED = {RESTART: Refusal("The station is restarting."), SHUTDOWN: Refusal("The station is shutting down.")}
# What a refused or failed command says, beside "Details in Logs.".
FAILED = {RESTART: "The station could not be restarted.", SHUTDOWN: "The station could not be shut down."}


class StationPower:
    """Which of the two actions this station offers, and running one.

    ``offered`` is what the last ``refresh`` found and never probes, so the frame
    clock can read it; ``refresh`` runs sudo and belongs off the main loop.
    """

    def __init__(self, broker: PrivilegeBroker | None, *, platform: str = sys.platform) -> None:
        self._broker = broker
        # A Mac's computer is not the station's to restart or shut down.
        self._linux = platform.startswith("linux")
        self._offered: frozenset[str] = frozenset()

    @property
    def offered(self) -> frozenset[str]:
        return self._offered

    def refresh(self) -> frozenset[str]:
        """Probe which actions run without a password; only those are offered."""
        broker = self._broker
        if not self._linux or broker is None:
            return self._offered
        self._offered = frozenset(
            action
            for action, (capability, _, _) in _COMMANDS.items()
            if broker.state(capability) is CapabilityState.PASSWORDLESS
        )
        return self._offered

    def run(self, action: str) -> None:
        """Start ``action``; raises ``PrivilegeError`` when the system refuses it."""
        assert self._broker is not None
        capability, verb, reason = _COMMANDS[action]
        self._broker.run(
            capability, ["/usr/bin/systemctl", verb], reason=reason, timeout=_TIMEOUT_S, allow_prompt=False
        )
