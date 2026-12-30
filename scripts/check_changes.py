# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""Run the tests of a change and check that they run every changed line of ``openfollow/``.

The test half of ``make check``. Runs the test files the change touches plus those named on the
command line, then compares their line and branch coverage with the lines the change adds since the
merge-base, uncommitted and new files included. Says at the end when the change is one that behaves
differently on a Pi, which needs ``make ci-remote`` as well.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

# A change here behaves differently on a Pi, or is timed there.
NEEDS_PI = re.compile(
    r"openfollow/(video|input|privilege)/"
    r"|openfollow/(window|runtime/overlay_\w+|scene/(solver|camera)|zones/geometry)\.py$"
    r"|packaging/"
    r"|(poetry\.lock|pyproject\.toml)$"
    r"|scripts/(ci-remote\.sh|hw_validation/hud_bench\.py)$"
    r"|tests/_hud_scenes\.py$"
)
_HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
# pytest's exit code for "no tests were collected".
_NO_TESTS = 5


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def changed_files(base: str) -> tuple[list[str], set[str]]:
    """Every file that differs from *base* and still exists, and which of them git does not track."""
    tracked = _git("diff", "-z", "--name-only", "--no-renames", "--diff-filter=d", base).split("\0")
    new = {name for name in _git("ls-files", "-z", "--others", "--exclude-standard").split("\0") if name}
    return sorted({name for name in tracked if name} | new), new


def deleted_files(base: str) -> list[str]:
    names = _git("diff", "-z", "--name-only", "--no-renames", "--diff-filter=D", base).split("\0")
    return [name for name in names if name]


def needs_tests(base: str, changed: list[str], new: set[str]) -> list[str]:
    """The files under ``openfollow/`` whose change needs a test run: all but an edit of Markdown."""
    added = {*new, *_git("diff", "-z", "--name-only", "--no-renames", "--diff-filter=A", base).split("\0")}
    touched = [name for name in changed if not name.endswith(".md") or name in added] + deleted_files(base)
    return [name for name in touched if name.startswith("openfollow/")]


def added_lines(base: str, name: str, untracked: bool) -> set[int]:
    """The line numbers *name* has that *base* does not."""
    if untracked:
        return set(range(1, len(Path(name).read_text(encoding="utf-8").splitlines()) + 1))
    lines: set[int] = set()
    for start, count in _HUNK.findall(
        _git("diff", "-U0", "--no-ext-diff", "--no-color", "--no-renames", base, "--", name)
    ):
        lines.update(range(int(start), int(start) + int(count or 1)))
    return lines


def statement_starts(source: str) -> dict[int, int]:
    """For each line of a statement that spans several, its first line, the one coverage reports."""
    starts: dict[int, int] = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.stmt):
            body = getattr(node, "body", None) or getattr(node, "cases", None)
            first = body[0] if body else None
            inner = getattr(first, "pattern", first)
            end = max(node.lineno, inner.lineno - 1) if inner else node.end_lineno or node.lineno
            starts.update(dict.fromkeys(range(node.lineno, end + 1), node.lineno))
    return starts


def gaps(report: dict[str, Any], name: str, added: set[int]) -> list[str]:
    """What the tests left out of the *added* lines of *name*, as printable places."""
    data = report["files"].get(name)
    if data is None:
        return [f"{name}: not imported by these tests"]
    lines = sorted(added.intersection(data["missing_lines"]))
    branches = [
        (start, end)
        for start, end in data.get("missing_branches", [])
        if start in added and start not in data["missing_lines"]
    ]
    return [f"{name}:{line}: not run" for line in lines] + [
        f"{name}:{start}: never goes on to {f'line {end}' if end > 0 else 'the end'}" for start, end in branches
    ]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/main", help="branch the change goes to (default: origin/main)")
    parser.add_argument("--pytest-args", default="", help="further pytest options, in one string")
    parser.add_argument("tests", nargs="*", help="test files, beside those the change touches")
    options = parser.parse_args(argv)

    base = _git("merge-base", options.base, "HEAD").strip()
    changed, untracked = changed_files(base)
    code = [name for name in changed if name.startswith("openfollow/") and name.endswith(".py")]
    tests = sorted({*options.tests, *(n for n in changed if re.fullmatch(r"tests/(.*/)?test_\w+\.py", n))})
    left_out: list[str] = []
    if tests:
        with tempfile.TemporaryDirectory() as folder:
            report_file = Path(folder) / "coverage.json"
            command = [sys.executable, "-m", "pytest", "-q", *options.pytest_args.split(), *tests]
            command += ["--cov=openfollow", f"--cov-report=json:{report_file}"]
            status = subprocess.run(command, env={**os.environ, "COVERAGE_FILE": str(Path(folder) / "data")}).returncode
            if status:
                print("No test ran." if status == _NO_TESTS else "The tests failed.", file=sys.stderr)
                return 1
            report = json.loads(report_file.read_text(encoding="utf-8"))
        for name in code:
            starts = statement_starts(Path(name).read_text(encoding="utf-8"))
            added = added_lines(base, name, name in untracked)
            left_out += gaps(report, name, added | {starts.get(line, line) for line in added})
    elif needs_tests(base, changed, untracked):
        print('The change has no test of its own. Name the ones that cover it: make check TESTS="tests/test_x.py"')
        return 1
    if left_out:
        print("These tests do not cover the whole change. Add tests, or name more with TESTS=:", file=sys.stderr)
        print("\n".join(f"  {place}" for place in left_out), file=sys.stderr)
        return 1
    print(f"{len(tests)} test files passed and run every changed line of {len(code)} Python files of openfollow/.")
    if on_pi := [name for name in sorted({*changed, *deleted_files(base)}) if NEEDS_PI.match(name)]:
        print("Run make ci-remote before the push, this change behaves differently on a Pi:")
        print("\n".join(f"  {name}" for name in on_pi))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
