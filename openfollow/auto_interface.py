# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Keeps an Automatic station interface on the network it settled on.

``net_utils.pick_primary_ipv4`` picks an interface from the routes and addresses
of the moment. On a show LAN without a router that pick moves as soon as a
second network appears, such as a camera adapter with a lower address or a
Wi-Fi with a router, while the first one is still up. So the running app
remembers the interface the pick settled on, the *home* interface, and Automatic
stays there while it has an address.

The home is kept beside the config file: a station that starts before its
switch does uses what is there and returns once the switch is up. A network that
appears later is no evidence against the home, so only ``_replaces`` lets go of it.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

from openfollow import net_utils
from openfollow.net_adapters import describe, valid_iface_name

logger = logging.getLogger(__name__)

STATE_FILE = "automatic-interface.txt"

# How long the pick has to rest on one interface: at a start, the adapters come up one after the other.
SETTLE_S = 60.0
# How long after the app's start a home without an address may still come up.
REPLACE_S = 600.0

_VIRTUAL, _WIFI, _WIRED = range(3)


def _kind(name: str) -> int:
    adapter = describe(name)
    if not adapter.physical:
        return _VIRTUAL
    return _WIFI if adapter.wireless else _WIRED


class AutomaticInterface:
    """Learns the home interface and keeps it in *path*. Used from one thread."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._path = path
        self._clock = clock
        self._started = clock()
        # Whether the home had an address since then.
        self._used = False
        # Where the pick of the moment rests, and since when.
        self._pick = ""
        self._pick_since = 0.0
        # When it was last found to be no physical adapter: a failed read looks the same, so it is read again.
        self._virtual_at: float | None = None
        self._write_lock = threading.Lock()

    def load(self) -> None:
        try:
            name = self._path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            name = ""
        except (OSError, ValueError):
            logger.warning("Reading %s failed; Automatic picks an interface afresh.", self._path, exc_info=True)
            name = ""
        net_utils.set_home_interface(name if valid_iface_name(name) else "")

    def observe(self, station_iface: str) -> None:
        """Once per network poll, with the configured station interface ("" for Automatic)."""
        now = self._clock()
        home = net_utils.home_interface()
        if station_iface:
            # Choosing Automatic again is a fresh pick.
            self._pick = ""
            if home:
                self._remember("")
            return
        self._used = self._used or bool(net_utils.get_iface_ipv4(home))
        address = net_utils.pick_primary_ipv4()
        pick = "" if net_utils.is_link_local(address) else net_utils.get_iface_for_ip(address)
        if pick != self._pick:
            self._pick, self._pick_since, self._virtual_at = pick, now, None
        if not pick or pick == home or now - self._pick_since < SETTLE_S:
            return
        if self._virtual_at is not None and now - self._virtual_at < SETTLE_S:
            return
        kind = _kind(pick)
        if kind == _VIRTUAL:
            # A bridge or tunnel always has an address, and would never let go.
            self._virtual_at = now
        elif not home or self._replaces(home, kind, address == net_utils.default_route_ipv4()):
            logger.info("Automatic stays on interface %s from now on, while it has an address.", pick)
            self._remember(pick)

    def _replaces(self, home: str, kind: int, routed: bool) -> bool:
        """Whether a pick of this *kind*, *routed* when it has the default route, takes the home's place."""
        late = not self._used and self._clock() - self._started >= REPLACE_S
        if not net_utils.interface_present(home):
            return late
        # A present home whose kind cannot be read was physical when it was learned.
        home_is_wifi = _kind(home) == _WIFI
        if home_is_wifi and kind == _WIRED:
            # Without a router it may be a camera's adapter, beside a Wi-Fi that is out for a moment.
            return routed or late
        return late and routed and (home_is_wifi or kind == _WIRED)

    def _remember(self, name: str) -> None:
        self._used = bool(name)
        net_utils.set_home_interface(name)
        # Off the main loop, which a slow card would hold up.
        threading.Thread(target=self._store, name="AutomaticInterface", daemon=True).start()

    def _store(self) -> None:
        with self._write_lock:
            name = net_utils.home_interface()
            try:
                if name:
                    temporary = self._path.with_suffix(".tmp")
                    temporary.write_text(f"{name}\n", encoding="utf-8")
                    temporary.replace(self._path)
                else:
                    self._path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Keeping the Automatic interface in %s failed.", self._path, exc_info=True)
