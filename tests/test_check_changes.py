# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""``scripts/check_changes.py`` run for real on a small repository of its own."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_changes.py"
_CODE = "def half(x):\n    return x / 2\n"
_TEST = "from openfollow.calc import half\n\n\ndef test_half():\n    assert half(4) == 2\n"
_BRANCH = "def half(x):\n    if x is None:\n        x = 0\n    return x / 2\n"


class _Repo:
    def __init__(self, root: Path) -> None:
        self.root = root

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def write(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")

    def check(self, *args: str) -> subprocess.CompletedProcess[str]:
        # The suite's own coverage and xdist settings must not reach the run inside.
        env = {k: v for k, v in os.environ.items() if not k.startswith(("COV_", "COVERAGE_", "PYTEST_"))}
        env["PYTHONPATH"] = str(self.root)
        return subprocess.run(
            [sys.executable, str(_SCRIPT), "--base", "main", *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
        )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Repo:
    for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        monkeypatch.setenv(key, os.devnull)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.invalid")
    made = _Repo(tmp_path / "repo")
    made.write("openfollow/__init__.py", "")
    made.write("openfollow/calc.py", _CODE)
    made.write("openfollow/video/feed.py", "RATE = 25\n")
    made.write("tests/test_calc.py", _TEST)
    made.write("pyproject.toml", "[tool.coverage.run]\nbranch = true\n")
    made.write(".gitignore", "__pycache__/\n.pytest_cache/\n")
    made.git("init", "-q", "-b", "main")
    made.commit()
    made.git("switch", "-q", "-c", "work")
    return made


def test_a_covered_change_passes(repo: _Repo) -> None:
    repo.write("openfollow/calc.py", _CODE + "\n\ndef twice(x):\n    return 2 * x\n")
    repo.write(
        "tests/test_calc.py",
        _TEST.replace("import half", "import half, twice") + "\n\ndef test_twice():\n    assert twice(2) == 4\n",
    )
    repo.commit()
    result = repo.check()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run every changed line of 1 Python files" in result.stdout
    assert "ci-remote" not in result.stdout


def test_a_changed_line_no_test_runs_fails_and_is_named(repo: _Repo) -> None:
    repo.write("openfollow/calc.py", _BRANCH)
    result = repo.check("tests/test_calc.py")
    assert result.returncode == 1
    assert "openfollow/calc.py:3: not run" in result.stderr


def test_a_way_past_a_changed_line_no_test_takes_fails(repo: _Repo) -> None:
    repo.write("openfollow/calc.py", _BRANCH)
    repo.write("tests/test_calc.py", _TEST.replace("half(4) == 2", "half(None) == 0"))
    result = repo.check()
    assert result.returncode == 1
    assert "openfollow/calc.py:2: never goes on to line 4" in result.stderr


@pytest.mark.parametrize(
    ("before", "after", "line"),
    [
        ("    return max(\n        x,\n        1,\n    )\n", "        2,", 9),
        ("    if (\n        x\n        or 1\n    ):\n        return 1\n    return 2\n", "        or 2", 9),
        ("    match (\n        x,\n        1,\n    ):\n        case _:\n            return 1\n", "        2,", 9),
    ],
    ids=["call", "condition", "match"],
)
def test_a_later_line_of_a_statement_counts_as_the_statement(repo: _Repo, before: str, after: str, line: int) -> None:
    text = _CODE + "\n\ndef old(x):\n\n" + before
    repo.write("openfollow/calc.py", text)
    repo.commit()
    repo.git("branch", "-f", "main")
    lines = text.splitlines()
    lines[line - 1] = after
    repo.write("openfollow/calc.py", "\n".join(lines) + "\n")
    result = repo.check("tests/test_calc.py")
    assert result.returncode == 1
    assert "openfollow/calc.py:7: not run" in result.stderr


def test_a_line_that_was_uncovered_before_is_not_the_changes_fault(repo: _Repo) -> None:
    repo.write("openfollow/calc.py", _CODE + "\n\ndef old():\n    return 1\n")
    repo.commit()
    repo.git("branch", "-f", "main")
    repo.write("openfollow/calc.py", "# Halves.\n" + _CODE + "\n\ndef old():\n    return 1\n")
    assert repo.check("tests/test_calc.py").returncode == 0


def test_a_new_file_no_test_imports_fails(repo: _Repo) -> None:
    repo.write("openfollow/fresh.py", "VALUE = 1\n")
    result = repo.check("tests/test_calc.py")
    assert result.returncode == 1
    assert "openfollow/fresh.py" in result.stderr


def test_code_without_a_test_asks_for_one(repo: _Repo) -> None:
    repo.write("openfollow/calc.py", _BRANCH)
    result = repo.check()
    assert result.returncode == 1
    assert "make check TESTS=" in result.stdout


@pytest.mark.parametrize("body", ["def test_half():\n    assert False\n", "VALUE = 1\n"], ids=["fails", "no-test"])
def test_a_red_or_empty_test_file_fails(repo: _Repo, body: str) -> None:
    repo.write("tests/test_calc.py", body)
    assert repo.check().returncode == 1


@pytest.mark.parametrize("change", ["template", "deleted module", "new help page"])
def test_a_change_of_the_app_that_is_not_python_needs_a_test_named(repo: _Repo, change: str) -> None:
    if change == "deleted module":
        (repo.root / "openfollow/video/feed.py").unlink()
    else:
        repo.write("openfollow/web/" + {"template": "grid.tpl", "new help page": "help/grid.md"}[change], "text\n")
    result = repo.check()
    assert result.returncode == 1
    assert "make check TESTS=" in result.stdout
    assert repo.check("tests/test_calc.py").returncode == 0


def test_an_edited_help_page_needs_no_test(repo: _Repo) -> None:
    repo.write("openfollow/web/help/grid.md", "text\n")
    repo.commit()
    repo.git("branch", "-f", "main")
    repo.write("openfollow/web/help/grid.md", "other text\n")
    assert repo.check().returncode == 0


def test_a_change_without_code_or_tests_passes(repo: _Repo) -> None:
    repo.write("README.md", "text\n")
    assert repo.check().returncode == 0


@pytest.mark.parametrize("change", ["edit", "delete", "packaging"])
def test_a_change_that_differs_on_a_pi_says_so(repo: _Repo, change: str) -> None:
    if change == "edit":
        repo.write("openfollow/video/feed.py", "RATE = 30\n")
        repo.write(
            "tests/test_feed.py",
            "from openfollow.video.feed import RATE\n\n\ndef test_rate():\n    assert RATE == 30\n",
        )
    elif change == "delete":
        (repo.root / "openfollow/video/feed.py").unlink()
    else:
        repo.write("packaging/build.sh", "true\n")
    result = repo.check("tests/test_calc.py")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Run make ci-remote before the push" in result.stdout
