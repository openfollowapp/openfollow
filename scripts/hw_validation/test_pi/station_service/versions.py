# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The checks of ``main`` or of another branch of the repository, fetched when a run is ordered."""

from __future__ import annotations

import json
import re
import shutil
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO

from .files import read_json, write_json
from .jobs import Refused

REPOSITORY = "openfollowapp/openfollow"  # no other one: whoever may order a run must not choose the code
MAIN = "main"
BRANCH = re.compile(r"[A-Za-z0-9_][\w./+-]{0,199}", re.ASCII)
COMMIT = re.compile(r"[0-9a-f]{40}")
CHECKS = PurePosixPath("scripts/hw_validation/test_pi")
BUSY = PurePosixPath("scripts/station_busy.py")
TIMEOUT_S = 20.0
MAX_SIZE = 20_000_000  # of the files that are kept
KEPT = 10


def fetch(url: str) -> IO[bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": "station-service"})
    answer: IO[bytes] = urllib.request.urlopen(request, timeout=TIMEOUT_S)
    return answer


@dataclass(frozen=True)
class Version:
    path: Path  # to run ``station_check`` in
    source: str  # for the report


class Versions:
    def __init__(
        self,
        state: Path,
        installed: Path,
        *,
        fetch: Callable[[str], IO[bytes]] = fetch,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._kept, self._index = state / "checks", state / "branches.json"
        self._installed, self._fetch, self._clock = installed, fetch, clock
        self._lock = threading.Lock()

    def get(self, branch: str = MAIN, in_use: Collection[str] = ()) -> Version:
        """The newest checks of ``branch``, without an uplink the last ones fetched. Keeps those at ``in_use``."""
        if not BRANCH.fullmatch(branch) or ".." in branch:
            raise Refused(f"no such branch: {branch}")
        with self._lock:
            try:
                commit = self._newest(branch)
                path = self._kept / commit
                if not path.is_dir():
                    self._download(commit, path)
            except (OSError, tarfile.TarError, ValueError, KeyError, TypeError) as exc:
                return self._last(branch, exc)
            self._note(branch, commit, {*in_use, str(path)})
            return Version(path, f"{branch} at {commit[:10]}")

    def _newest(self, branch: str) -> str:
        # Asks for branches only: a commit of a fork can be had from the same repository by its hash.
        url = f"https://api.github.com/repos/{REPOSITORY}/branches/{urllib.parse.quote(branch, safe='')}"
        try:
            with self._fetch(url) as answer:
                commit = json.load(answer)["commit"]["sha"]
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise Refused(f"no such branch: {branch}") from exc
            raise
        if not COMMIT.fullmatch(commit):
            raise ValueError("that is no commit")
        return str(commit)

    def _download(self, commit: str, path: Path) -> None:
        self._kept.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self._kept, prefix="new-") as name:
            whole = Path(name) / "checks"
            left = MAX_SIZE
            url = f"https://codeload.github.com/{REPOSITORY}/tar.gz/{commit}"
            with self._fetch(url) as answer, tarfile.open(fileobj=answer, mode="r|gz") as archive:
                for member in archive:
                    file = PurePosixPath(*PurePosixPath(member.name).parts[1:])
                    if file == BUSY:
                        target = whole / BUSY.name
                    elif file.is_relative_to(CHECKS) and ".." not in file.parts:
                        target = whole / file.relative_to(CHECKS)
                    else:
                        continue
                    if not member.isfile() or (content := archive.extractfile(member)) is None:
                        continue
                    left -= member.size
                    if left < 0:
                        raise ValueError("the checks are too large")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content.read())
            if not (whole / "station_check" / "__main__.py").is_file():
                raise Refused("this branch has no station checks")
            whole.rename(path)

    def _branches(self) -> dict[str, dict[str, object]]:
        try:
            return read_json(self._index)
        except (OSError, ValueError):
            return {}

    def _note(self, branch: str, commit: str, in_use: set[str]) -> None:
        branches = self._branches() | {branch: {"commit": commit, "at": self._clock()}}
        newest = sorted(branches, key=lambda name: float(str(branches[name]["at"])), reverse=True)[:KEPT]
        write_json(self._index, {name: branches[name] for name in newest})
        wanted = in_use | {str(self._kept / str(branches[name]["commit"])) for name in newest}
        for path in self._kept.iterdir():
            if str(path) not in wanted:
                shutil.rmtree(path, ignore_errors=True)

    def _last(self, branch: str, reason: Exception) -> Version:
        why = f"GitHub was not reached ({type(reason).__name__})"
        known = self._branches().get(branch)
        path = self._kept / str(known["commit"]) if known else None
        if known and path is not None and path.is_dir():
            fetched = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(str(known["at"]))))
            return Version(path, f"{branch} at {str(known['commit'])[:10]}, fetched {fetched}: {why}")
        if branch == MAIN:
            return Version(self._installed, f"the checks installed with the service: {why}")
        raise Refused(f"the checks of {branch} cannot be had: {why}")
