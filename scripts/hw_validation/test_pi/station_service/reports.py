# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The reports of all runs, also of those from the command line."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .files import read_json

NAME = re.compile(r"\d{8}-\d{6}")
PNG = b"\x89PNG\r\n\x1a\n"
RELEASED, ROOM, INTERNAL = CLASSES = ("released", "room camera", "internal")  # as in station_check/shown.py
MAX_LOG = 200_000  # characters, the end of a longer one


class Reports:
    def __init__(self, runs: Path) -> None:
        self._runs = runs

    def names(self) -> list[str]:
        """The newest first."""
        found = self._runs.glob("*/report.json")
        return sorted((path.parent.name for path in found if NAME.fullmatch(path.parent.name)), reverse=True)

    def load(self, name: str) -> dict[str, Any] | None:
        if not NAME.fullmatch(name):
            return None
        try:
            return read_json(self._runs / name / "report.json")
        except (OSError, ValueError):
            return None

    def shown(self, name: str) -> dict[str, Any] | None:
        """A report for the outside, with the logs of each attempt apart from its pictures."""
        run = self.load(name)
        if run is None:
            return None
        del run["directory"]
        for result in run["results"]:
            for attempt in result["attempts"]:
                shows = attempt.get("pictures")
                pictures = [file for file in attempt["files"] if file.endswith(".png")]
                attempt["pictures"] = dict.fromkeys(pictures, shows if shows in CLASSES else INTERNAL)
                attempt["files"] = [file for file in attempt["files"] if file.endswith(".log")]
        return {"name": name} | run

    def log(self, name: str, file: str) -> str | None:
        run = self.shown(name)
        if run is None:
            return None
        known = {kept for result in run["results"] for attempt in result["attempts"] for kept in attempt["files"]}
        if file not in known:
            return None
        try:
            text = (self._runs / name / file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        # Whole lines only: what is left of a cut one could not be told from harmless text.
        return text if len(text) <= MAX_LOG else text[-MAX_LOG:].partition("\n")[2]

    def picture(self, name: str, file: str) -> bytes | None:
        """One that ``shown`` lists."""
        if Path(file).name != file:
            return None
        try:
            data = (self._runs / name / file).read_bytes()
        except OSError:
            return None
        return data if data.startswith(PNG) else None


def outcomes(run: dict[str, Any]) -> dict[str, list[str]]:
    """Per check, how each of its runs ended."""
    found: dict[str, list[str]] = {}
    for result in run["results"]:
        found.setdefault(result["name"], []).append(result["outcome"])
    return found


def _values(run: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Per check, what its last attempt measured."""
    return {result["name"]: result["attempts"][-1]["values"] for result in run["results"] if result["attempts"]}


def compare(run: dict[str, Any], earlier: dict[str, Any]) -> dict[str, Any]:
    now, before = outcomes(run), outcomes(earlier)
    values, old_values = _values(run), _values(earlier)
    measured = {
        name: {
            title: [old_values[name][title], value]
            for title, value in values[name].items()
            if title in old_values.get(name, {}) and old_values[name][title] != value
        }
        for name in values
    }
    return {
        "earlier": earlier["name"],
        "versions": [earlier["about"].get("openfollow"), run["about"].get("openfollow")],
        "different_outcome": {
            name: [before[name], now[name]] for name in now if name in before and before[name] != now[name]
        },
        "only_now": [name for name in now if name not in before],
        "only_earlier": [name for name in before if name not in now],
        "different_values": {name: changed for name, changed in measured.items() if changed},
    }
