# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""What a run found, without a verdict: ``report.json``, ``report.md`` and ``summary.md``.

``summary.md`` may be published: it holds no address, name, log line or measured text.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict

from .runner import ERROR, FAILED, PASSED, SKIPPED, UNSTABLE, Result, Run

OUTCOMES = (PASSED, UNSTABLE, FAILED, ERROR, SKIPPED)
LEGEND = (
    "unstable: failed first, passed when run again. error: the test setup did not work, which says nothing about "
    "OpenFollow. skipped: what it needs is missing or does not answer."
)


def _heading(run: Run) -> list[str]:
    overlay = f" with overlay {run.about['overlay']}" if run.about.get("overlay") else ""
    minutes = max(0.0, run.ended - run.started) / 60
    return [
        f"# Station check, {time.strftime('%Y-%m-%d %H:%M', time.localtime(run.started))}",
        "",
        f"- OpenFollow {run.about.get('openfollow') or 'unknown'}{overlay}",
        f"- kernel {run.about.get('kernel') or 'unknown'}",
        f"- {minutes:.0f} min, {_counts(run.results)}",
    ]


def _counts(results: list[Result]) -> str:
    counts = [(outcome, sum(result.outcome == outcome for result in results)) for outcome in OUTCOMES]
    return ", ".join(f"{count} {outcome}" for outcome, count in counts if count) or "no check ran"


def _seconds(*results: Result) -> str:
    return f"{sum(attempt.seconds for result in results for attempt in result.attempts):.0f} s"


def summary(run: Run) -> str:
    lines = [*_heading(run), "", "| Check | What it checks | Result | Time |", "|---|---|---|---|"]
    for name in dict.fromkeys(result.name for result in run.results):
        same = [result for result in run.results if result.name == name]
        outcome = same[0].outcome if len(same) == 1 else _counts(same)
        lines.append(f"| {name} | {same[0].title} | {outcome} | {_seconds(*same)} |")
    if run.trouble:
        lines += ["", "The run did not finish as planned."]
    return "\n".join([*lines, "", LEGEND, ""])


def report(run: Run) -> str:
    lines = [*_heading(run), f"- the station's settings: {run.settings}"]
    lines += [f"- started by {run.by}"] * bool(run.by)
    lines += [f"- the checks are {run.source}"] * bool(run.source)
    lines += [f"- **{trouble}**" for trouble in run.trouble]
    for result in run.results:
        lines += ["", f"## {result.name}: {result.outcome}", "", f"{result.title}, {_seconds(result)}"]
        for number, attempt in enumerate(result.attempts, 1):
            if len(result.attempts) > 1:
                lines += ["", f"Attempt {number}: {attempt.outcome}"]
            if attempt.reason:
                lines += ["", *(f"> {line}" for line in attempt.reason.splitlines())]
            if attempt.values:
                lines += ["", ", ".join(f"{name} {value}" for name, value in attempt.values.items())]
            if attempt.files:
                lines += ["", ", ".join(f"[{name}]({name})" for name in attempt.files)]
    return "\n".join([*lines, "", LEGEND, ""])


def write(run: Run) -> None:
    data = asdict(run)
    data["directory"] = run.directory.name
    whole = run.directory / "report.json.new"  # the service reads it while the run goes on
    whole.write_text(json.dumps(data, indent=2, default=str) + "\n", encoding="utf-8")
    whole.replace(run.directory / "report.json")
    (run.directory / "report.md").write_text(report(run), encoding="utf-8")
    (run.directory / "summary.md").write_text(summary(run), encoding="utf-8")
