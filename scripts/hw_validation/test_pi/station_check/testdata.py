# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The data sets named in ``testdata.toml``, which lie on the test Pi and nowhere in the repository."""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path

LIST = Path(__file__).with_name("testdata.toml")
FOLDER = Path.home() / "test-data"
CLASSES = ("free", "anonymised", "internal")


def _sets(path: Path) -> dict[str, dict[str, str]]:
    sets: dict[str, dict[str, str]] = tomllib.loads(path.read_text(encoding="utf-8"))
    for name, files in sets.items():
        if files.get("class") not in CLASSES:
            raise ValueError(f"{path.name}: {name} needs a class: {', '.join(CLASSES)}")
        if files["class"] == "anonymised" and not all(file.endswith(".csv.gz") for file in files if file != "class"):
            raise ValueError(f"{path.name}: {name} is more than movements, so it is free or internal")
    return sets


def load_list(path: Path = LIST) -> dict[str, dict[str, str]]:
    """Per data set the sums of its files."""
    return {
        name: {file: wanted for file, wanted in files.items() if file != "class"} for name, files in _sets(path).items()
    }


def class_of(name: str, path: Path = LIST) -> str:
    return _sets(path)[name]["class"]


def missing(name: str, folder: Path = FOLDER, path: Path = LIST) -> str:
    """Why the data set cannot be used; empty when it is there and unchanged."""
    for file, wanted in load_list(path)[name].items():
        try:
            data = (folder / name / file).read_bytes()
        except OSError:
            return f"the test data {name}"
        if hashlib.sha256(data).hexdigest() != wanted:
            return f"the test data {name} as it was, but {file} changed"
    return ""
