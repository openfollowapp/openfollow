# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The switched sockets the station and its camera are plugged into: Shelly plugs, over their HTTP interface.

``~/station-check.toml`` on the test Pi says where they are::

    [plugs]
    station = "192.0.2.10"
    camera = "192.0.2.11"
"""

from __future__ import annotations

import json
import time
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .station import RigError

SETTINGS = Path.home() / "station-check.toml"
TIMEOUT_S = 5.0
NAMES = ("station", "camera")


class Plug:
    def __init__(self, name: str, host: str) -> None:
        self.name, self._host = name, host
        self._cut_ends = 0.0

    def _ask(self, method: str, **values: str) -> dict[str, Any]:
        query = urllib.parse.urlencode({"id": "0", **values})
        for left in (1, 0):  # one lost answer must not end a check that has just switched something off
            try:
                with urllib.request.urlopen(f"http://{self._host}/rpc/{method}?{query}", timeout=TIMEOUT_S) as answer:
                    said: dict[str, Any] = json.load(answer)
                    return said
            except (OSError, ValueError) as exc:
                if not left:
                    raise RigError(f"the plug of the {self.name} does not answer") from exc
        raise AssertionError

    def watts(self) -> float:
        return float(self._ask("Switch.GetStatus")["apower"])

    def is_on(self) -> bool:
        return bool(self._ask("Switch.GetStatus")["output"])

    def cut(self, seconds: float) -> None:
        """Switch off now. The plug itself switches on again after ``seconds``, whatever becomes of this program."""
        self._ask("Switch.Set", on="false", toggle_after=f"{seconds:g}")
        self._cut_ends = time.monotonic() + seconds
        if self.is_on():
            raise RigError(f"the plug of the {self.name} did not switch off")

    def finish_cut(self) -> None:
        """Let a cut last as long as it was meant to: a Pi that was shut down starts only after a real one."""
        time.sleep(max(0.0, self._cut_ends - time.monotonic()))
        self.restore()

    def restore(self) -> None:
        self._ask("Switch.Set", on="true")

    def wait_below(self, watts: float, wait_s: float) -> float:
        """Wait until less than ``watts`` flows; how many seconds that took."""
        begun = time.monotonic()
        while (now := self.watts()) >= watts:
            if time.monotonic() - begun > wait_s:
                raise RigError(f"the {self.name} still draws {now:.1f} W after {wait_s:.0f} s")
            time.sleep(0.5)
        return time.monotonic() - begun


def load_plugs(path: Path = SETTINGS) -> dict[str, Plug]:
    """The plugs named in ``path``, none without the file."""
    try:
        hosts = tomllib.loads(path.read_text(encoding="utf-8")).get("plugs", {})
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{path} cannot be read: {exc}") from exc
    if unknown := set(hosts) - set(NAMES):
        raise ValueError(f"{path}: no such plug: {', '.join(sorted(unknown))}; there are {', '.join(NAMES)}")
    return {name: Plug(name, host) for name, host in hosts.items()}
