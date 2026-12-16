# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Check that the suite tests this checkout's code against ``poetry.lock``'s versions.

Only packages the lock names are compared; one it does not name is left alone.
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
    not installed from this lock. pip, setuptools and wheel are left alone, as is
    the ``~`` copy pip keeps of a package it is uninstalling. A locked package
    that is not installed is left to the import that needs it.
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
        if not raw_name or Path(str(getattr(dist, "_path", ""))).name.startswith("~"):
            continue
        name = canonicalize_name(raw_name)
        if name not in locked or name in _INSTALLERS or prefix not in Path(str(dist.locate_file(""))).resolve().parents:
            continue
        versions, groups = locked[name]
        installed = dist.metadata.get("Version") or "(no version)"
        if not any(_same_version(installed, v) for v in versions):
            mismatches.append(Mismatch(name, installed, tuple(versions), tuple(sorted(groups))))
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


def foreign_code_report(package_init: Path, repo_root: Path) -> str | None:
    """Why ``openfollow`` imported from ``package_init`` is not ``repo_root``'s, or None."""
    imported = package_init.resolve().parent
    if imported == repo_root.resolve() / "openfollow":
        return None
    return "\n".join(
        [
            f"The suite would test {imported}, not {repo_root}/openfollow.",
            "The active environment installs another checkout. In a git worktree, give it its own",
            "environment: unset VIRTUAL_ENV, then poetry install -E detection.",
        ]
    )
