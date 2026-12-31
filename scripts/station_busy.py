# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Mark a Pi as busy, so that a gate and a station check do not disturb each other.

    station_busy.py take <id> <minutes> <who>   exit 3 while another id holds the Pi; the same id extends
    station_busy.py release <id>                leaves another id's entry alone
    station_busy.py show                        exit 3 while the Pi is busy

Runs on the Pi, standard library only. From another machine:

    ssh <pi> python3 -I - show < scripts/station_busy.py

An entry ends by itself after its minutes, so a holder that died blocks nothing for good.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import IO, Any

# In the home directory: an entry outlives the reboots and power cuts of a station check.
BUSY_FILE = Path.home() / ".openfollow-busy"
BUSY = 3
MAX_MINUTES = 24 * 60


def _holder(file: IO[str], now: float) -> dict[str, Any] | None:
    file.seek(0)
    try:
        entry = json.load(file)
        # An end no take could have set comes from a clock that was wrong.
        current = 0 < entry["until"] - now <= MAX_MINUTES * 60 and entry["since"] >= 0
        return entry if current and isinstance(entry["id"], str) and isinstance(entry["who"], str) else None
    except (ValueError, TypeError, KeyError):
        return None


def _write(file: IO[str], entry: dict[str, Any] | None) -> None:
    file.seek(0)
    file.truncate()
    if entry is not None:
        json.dump(entry, file)
    file.flush()
    os.fsync(file.fileno())  # a power cut right after must not lose it


def _describe(entry: dict[str, Any], now: float) -> str:
    since, left = max(0, int(now - entry["since"]) // 60), math.ceil((entry["until"] - now) / 60)
    return f"{entry['who']}, since {since} min, for {left} min at most"


def main(args: list[str]) -> int:
    match args:
        case ["take", holder, minutes, who] if minutes.isdecimal() and 0 < int(minutes) <= MAX_MINUTES:
            pass
        case ["release", holder]:
            pass
        case ["show"]:
            holder = ""
        case _:
            print(__doc__, file=sys.stderr)
            return 2
    # The file is emptied, never deleted: the lock belongs to the file, not to its name.
    with BUSY_FILE.open("a+", encoding="utf-8") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        now = time.time()
        entry = _holder(file, now)
        if args[0] == "release":
            if entry is not None and entry["id"] == holder:
                _write(file, None)
            return 0
        if entry is not None and entry["id"] != holder:
            print(_describe(entry, now))
            return BUSY
        if args[0] == "take":
            since = now if entry is None else min(entry["since"], now)
            _write(file, {"id": holder, "who": who, "since": since, "until": now + int(minutes) * 60})
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
