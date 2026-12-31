# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The checks by name, and the profiles that say which of them run how often."""

from __future__ import annotations

import importlib
import pkgutil
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .runner import Context

PROFILES = Path(__file__).with_name("profiles.toml")
MAX_REPEAT = 1000


@dataclass(frozen=True)
class Check:
    name: str
    area: str
    title: str
    run: Callable[[Context], None]
    picos: Mapping[int, str] = field(default_factory=dict)  # what each Pico the check needs is
    seconds: int = 10
    needs: tuple[str, ...] = ()  # the parts of the ``Rig`` it cannot do without
    data: str = ""  # a data set of ``testdata.toml`` it cannot do without
    own_video: bool = False  # with the station's own video source instead of the still picture


CHECKS: dict[str, Check] = {}


def check(
    name: str,
    title: str,
    *,
    picos: Mapping[int, str] | None = None,
    seconds: int = 10,
    needs: tuple[str, ...] = (),
    data: str = "",
    own_video: bool = False,
) -> Callable[[Callable[[Context], None]], Callable[[Context], None]]:
    """Register a check. ``name`` starts with its area, a commit scope or ``base``: ``input.midi_fader``."""

    def register(run: Callable[[Context], None]) -> Callable[[Context], None]:
        if name in CHECKS:
            raise ValueError(f"two checks are named {name}")
        CHECKS[name] = Check(name, name.partition(".")[0], title, run, picos or {}, seconds, needs, data, own_video)
        return run

    return register


def load_checks() -> dict[str, Check]:
    """Import every module in ``checks``, in the order of their names."""
    from . import checks

    for module in sorted(info.name for info in pkgutil.iter_modules(checks.__path__)):
        importlib.import_module(f"{checks.__name__}.{module}")
    return CHECKS


def load_profiles(path: Path = PROFILES) -> dict[str, dict[str, int]]:
    """Per profile, how often each check name, area or ``*`` runs."""
    profiles: dict[str, dict[str, int]] = {}
    for name, entries in tomllib.loads(path.read_text(encoding="utf-8")).items():
        if not isinstance(entries, dict) or not all(
            type(count) is int and 0 <= count <= MAX_REPEAT for count in entries.values()
        ):
            raise ValueError(f"profile {name}: each entry is a check, an area or * with its number of runs")
        profiles[name] = entries
    return profiles


LAST = "power"  # the area whose checks run after all others: the station loses its power in them


def select(checks: Mapping[str, Check], wanted: Mapping[str, int]) -> list[tuple[Check, int]]:
    """The checks ``wanted`` names, with their number of runs; a name outranks its area, an area ``*``."""
    areas = {check.area for check in checks.values()}
    unknown = [key for key in wanted if key != "*" and key not in checks and key not in areas]
    if unknown:
        raise ValueError(f"no such check or area: {', '.join(unknown)}")
    picked = []
    for item in checks.values():
        count = next((wanted[key] for key in (item.name, item.area, "*") if key in wanted), 0)
        if count:
            picked.append((item, count))
    return sorted(picked, key=lambda pick: pick[0].area == LAST)


def duration(picked: Iterable[tuple[Check, int]]) -> int:
    """About how many seconds the checks take, without loading and restoring the settings."""
    return sum(item.seconds * count for item, count in picked)
