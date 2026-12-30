# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The ``test`` job checks what the push gate leaves to it, and skips only Markdown no test reads."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._gha_expr import evaluate

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_JOBS: dict[str, Any] = yaml.safe_load((_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]


def _runs(event: str, *, tests: str, changes_succeeded: bool) -> bool:
    context = {"github.event_name": event, "needs.changes.outputs.tests": tests}
    return evaluate(_JOBS["test"]["if"], context, needs_succeeded=changes_succeeded)


@pytest.mark.parametrize(
    ("event", "tests", "changes_succeeded", "expected"),
    [
        ("pull_request", "true", True, True),
        ("pull_request", "false", True, False),
        # The required check is satisfied by a skipped job, so a failed detection must not skip it.
        ("pull_request", "", False, True),
        ("push", "", False, True),
        ("workflow_dispatch", "", False, True),
        ("schedule", "", False, False),
    ],
)
def test_when_the_test_job_runs(event: str, tests: str, changes_succeeded: bool, expected: bool) -> None:
    assert _runs(event, tests=tests, changes_succeeded=changes_succeeded) is expected


def test_the_job_reads_the_detection_it_depends_on() -> None:
    assert _JOBS["test"]["needs"] == "changes"
    assert _JOBS["changes"]["outputs"]["tests"] == "${{ steps.diff.outputs.tests }}"


@pytest.mark.parametrize("event", ["pull_request", "push"])
@pytest.mark.parametrize(
    "command",
    ["make lint", "make typecheck", "make security", "make test-unit", "make test-integration", "make test-smoke-e2e"],
)
def test_every_step_of_the_gate_runs_on_a_pull_request_too(event: str, command: str) -> None:
    steps = [step for step in _JOBS["test"]["steps"] if step.get("run") == command]
    assert len(steps) == 1, f"expected one step that runs {command!r}"
    assert evaluate(steps[0].get("if", True), {"github.event_name": event})
    assert not steps[0].get("continue-on-error", False)


def _detected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *changed: str) -> str:
    """What the detection step says about a PR that changes the files *changed*."""
    (tmp_path / "git").write_text(f"#!/bin/sh\nprintf '%s' '{chr(10).join(changed)}'\n", encoding="utf-8")
    (tmp_path / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    step = next(step for step in _JOBS["changes"]["steps"] if step.get("id") == "diff")
    (tmp_path / "step.sh").write_text(step["run"], encoding="utf-8")
    subprocess.run(["bash", "-e", str(tmp_path / "step.sh")], check=True, capture_output=True)
    lines = dict(line.split("=") for line in (tmp_path / "output").read_text(encoding="utf-8").splitlines())
    return lines["tests"]


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (["README.md"], "false"),
        (["CLAUDE.md", "docs/architecture/web.md", ".claude/skills/pre-push-ci/SKILL.md"], "false"),
        (["README.md", "openfollow/app.py"], "true"),
        (["openfollow/web/help/grid.md"], "true"),
        # Served by the web UI, whose tests read them.
        (["THIRD_PARTY_NOTICES.md"], "true"),
        (["WRITTEN_OFFER.md"], "true"),
        (["README.md", "docs/STATUS_LANGUAGE.md"], "true"),
        (["docs/plan.md.txt"], "true"),
        # git quotes a name with other letters; its closing quote ends the line.
        (['"docs/gr\\303\\266sse.md"'], "true"),
        ([], "true"),
    ],
)
def test_only_markdown_no_test_reads_skips_the_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: list[str], expected: str
) -> None:
    assert _detected(tmp_path, monkeypatch, *changed) == expected


def test_a_document_a_test_names_never_skips_the_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A path spelled with "/" between string literals, as pathlib joins it; only files of this repository count.
    joined = re.compile(r'(?:"[\w.-]+"\s*/\s*)*"[\w.-]+\.md"')
    named = {
        "/".join(re.findall(r'"([\w.-]+)"', match))
        for test in _ROOT.glob("tests/*.py")
        if test != Path(__file__).resolve()
        for match in joined.findall(test.read_text(encoding="utf-8"))
    }
    read = sorted(name for name in named if (_ROOT / name).is_file() and name != "README.md")
    assert "docs/STATUS_LANGUAGE.md" in read
    for name in read:
        assert _detected(tmp_path, monkeypatch, name) == "true", (
            f"a test names {name}; add it to read_by_tests in ci.yml"
        )
        (tmp_path / "output").unlink()
