# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Compare the versions installed in the running environment with ``poetry.lock``.

A suite run against versions the lock does not list tests code nobody ships: a
test then fails for a reason that has nothing to do with the change, or passes
against an API the locked version no longer has. A package the lock does not
name at all is not this check's concern.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable
from importlib.metadata import Distribution
from pathlib import Path
from typing import NamedTuple

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

SKIP_ENV = "OPENFOLLOW_SKIP_LOCK_CHECK"
# Upgraded on pip's own prompt, and never imported by the code under test.
_INSTALLERS = frozenset({"pip", "setuptools", "wheel"})
_LISTED = 10


class Mismatch(NamedTuple):
    name: str
    installed: str
    locked: tuple[str, ...]
    groups: tuple[str, ...]


def _same_version(a: str, b: str) -> bool:
    try:
        return Version(a) == Version(b)
    except InvalidVersion:
        return a == b


def lock_mismatches(lock_text: str, distributions: Iterable[Distribution], prefix: Path) -> list[Mismatch]:
    """Packages installed under ``prefix`` at a version the lock does not list.

    One outside ``prefix`` (the base interpreter's, under an active venv) was
    not installed from this lock, and pip, setuptools and wheel are left alone. A locked package that is
    not installed is left to the import that needs it.
    """
    locked: dict[str, tuple[list[str], set[str]]] = {}
    for package in tomllib.loads(lock_text).get("package", []):
        versions, groups = locked.setdefault(canonicalize_name(package["name"]), ([], set()))
        versions.append(package["version"])
        groups.update(package.get("groups", []))

    prefix = prefix.resolve()
    mismatches = []
    for dist in distributions:
        raw_name = dist.metadata.get("Name")
        if not raw_name:
            continue
        name = canonicalize_name(raw_name)
        if name not in locked or name in _INSTALLERS or prefix not in Path(str(dist.locate_file(""))).resolve().parents:
            continue
        versions, groups = locked[name]
        if not any(_same_version(dist.version, v) for v in versions):
            mismatches.append(Mismatch(name, dist.version, tuple(versions), tuple(sorted(groups))))
    return sorted(mismatches)


def mismatch_report(mismatches: list[Mismatch], lock_path: Path) -> str:
    lines = [f"The installed packages do not match {lock_path}:"]
    for m in mismatches[:_LISTED]:
        lines.append(
            f"  {m.name} {m.installed} installed, the lock has {' or '.join(m.locked)} ({', '.join(m.groups)})"
        )
    if len(mismatches) > _LISTED:
        lines.append(f"  and {len(mismatches) - _LISTED} more")
    lines += [
        "Install the lock into this environment with every extra and group it uses, e.g.",
        "poetry install -E detection (add -E export, --with mutation, ... as installed here).",
        "In a git worktree, give it its own environment first: unset VIRTUAL_ENV.",
        f"To run against these packages anyway, set {SKIP_ENV}=1.",
    ]
    return "\n".join(lines)
