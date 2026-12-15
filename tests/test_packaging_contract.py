# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""Packaging contract for the 3D Mouse input.

The feature must work on an offline show Pi installed from the ``.deb`` with no
operator setup, so its dependency stack has to ship with the package: the
Python side (``pyspacemouse``) bundled in the venv as a base runtime dependency,
at a release whose ``hidapi`` wheels carry the HID library itself. These tests
lock that in ``make ci`` so a regression (moving the dep to an optional extra,
a floor that admits a release needing a system library) is caught long before
the tag-time ``.deb`` build's own bundled-in-venv assertion.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from packaging.requirements import Requirement

import openfollow

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(openfollow.__file__).resolve().parent.parent


def _pyproject() -> dict[str, Any]:
    path = openfollow._PYPROJECT
    if path is None or not path.is_file():
        pytest.skip("no checkout pyproject.toml (wheel install)")
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_pyspacemouse_is_a_base_runtime_dependency() -> None:
    deps = _pyproject()["project"]["dependencies"]
    assert any("pyspacemouse" in req for req in deps), (
        "pyspacemouse must be a base [project.dependencies] entry so the .deb "
        "build bundles it into the venv (the feature can't fall back online)"
    )


def test_pyspacemouse_is_not_hidden_behind_an_optional_extra() -> None:
    extras = _pyproject()["project"].get("optional-dependencies", {})
    for name, reqs in extras.items():
        assert not any("pyspacemouse" in req for req in reqs), (
            f"pyspacemouse must not live in the optional extra '{name}' – an extra "
            "is not installed by the .deb build, so the feature would silently no-op"
        )


def test_pyspacemouse_floor_brings_its_own_hid_library() -> None:
    (req,) = (Requirement(r) for r in _pyproject()["project"]["dependencies"] if r.startswith("pyspacemouse"))
    # 2.1 loaded a system libhidapi, which no Depends provides; 2.2 reads through the hidapi wheels.
    assert not req.specifier.contains("2.1.0")
    assert req.specifier.contains("2.2.0")


def test_pyopengl_is_a_base_runtime_dependency() -> None:
    deps = _pyproject()["project"]["dependencies"]
    # The .deb bundles only base dependencies, so the GL Operator Screen reaches stations through an update.
    assert any(req.lower().startswith("pyopengl") for req in deps)


def test_the_gl_libraries_are_deb_runtime_dependencies() -> None:
    control = _REPO_ROOT / "packaging" / "debian" / "control.in"
    if not control.is_file():
        pytest.skip("no debian/control.in in this tree")
    text = control.read_text(encoding="utf-8")
    # PyOpenGL loads them at runtime: they must be present on an offline target.
    assert "libegl1" in text and "libgles2" in text


def test_sudo_is_a_deb_runtime_dependency() -> None:
    control = _REPO_ROOT / "packaging" / "debian" / "control.in"
    if not control.is_file():
        pytest.skip("no debian/control.in in this tree")
    # The package ships a sudoers drop-in and every privileged action runs through sudo;
    # a Debian install set up with a root password has none.
    depends = control.read_text(encoding="utf-8").split("Depends:", 1)[1].split("Recommends:", 1)[0]
    assert re.search(r"(^|[\s,])sudo([\s,]|$)", depends), "sudo must be a Depends in debian/control.in"
