---
name: pre-push-ci
description: >-
  Use before pushing, committing, or opening a PR on OpenFollow, or when asked
  "is this ready", "run CI", "run make ci", "pre-push check". Encodes the
  project's pre-push gate and the rules around it: `make check` before every
  push, `make ci-remote` on the testing Pi (falling back to the Mac) before a
  release and for changes that behave differently on a Pi, format
  fixes go through make format (not by hand), no -k / --no-verify / red-branch
  pushes, the offline runtime contract, branch hygiene, and the docs gate.
---

# Pre-push gate

| Run | When | What |
|---|---|---|
| `make check` | before every `git push` | lint, mypy, bandit, the tests of the change, every changed line of `openfollow/` run by them |
| GitHub `test` job | on every pull request and on `main` | the full suite with the coverage gate, mypy, e2e smoke test, build |
| `make ci-remote` | before a release or release candidate, and before the push of a change that behaves differently on a Pi | `make ci`, the full suite on the real target (aarch64 / Python 3.13 / trixie), and the comparison of the drawing cost |

There are no exceptions for "trivial" changes. The one exception is a
Markdown-only (docs-only) push: when every changed file is Markdown, help and
What's new `.md` under `openfollow/` included, skip both. Adding, removing or
renaming a `.md` under `openfollow/` still runs `make check
TESTS="tests/test_web_help.py"`: tests pair every help id in a template with its
file.

## `make check`

```bash
make check TESTS="tests/test_configuration.py tests/test_web_helpers.py"
```

It runs the test files the change touches and the ones named in `TESTS`. Name
every file that covers the changed code: find them with `git grep` for the
changed function, route or template, not by file name alone. A test that breaks
elsewhere shows on the pull request, so a wide change (`services.py`,
`configuration.py`, `web/routes.py`) names more files rather than fewer.

It fails when a changed line or branch of `openfollow/` is not run by these
tests, with the place. Then a test is missing, or not named. A branch for
another base than `main` sets `CHECK_BASE`.

At the end it names the files that need `make ci-remote`. The list is `NEEDS_PI`
in `scripts/check_changes.py`; run `make ci-remote` as well when a change
depends on the Pi in a way the list does not show.

## `make ci-remote`

```bash
make ci-remote   # Pi if reachable, else local; one green run is enough
```

It rsyncs the working tree onto the Pi, syncs the Pi's poetry env to the
branch's `poetry.lock` (`poetry sync -E detection`, as GitHub CI does, so any
other group or extra installed there is removed), runs `make ci` there, then
restores the Pi to its pre-run commit; the venv keeps the branch's packages. Device-local files (`config.toml`,
detection `models/`) are excluded from the sync. An interrupted gate (Ctrl-C, a
dropped connection) stops its own run on the Pi before restoring, and a gate
refuses to start while an earlier one is still running there ("an earlier gate
is still running"). It marks the Pi as busy meanwhile (`scripts/station_busy.py`)
and takes the next host when another gate or a station check holds one; with none
free it names the holders and ends with exit 2. Hold a Pi yourself for work a gate
would disturb: `ssh <pi> python3 -I - take <id> <minutes> "'<who>'" <
scripts/station_busy.py`, then `release <id>`. Overrides in
`scripts/ci-remote.sh`: `OPENFOLLOW_CI_HOSTS` (default
`192.168.178.66 192.168.178.59`), `OPENFOLLOW_CI_USER`, `OPENFOLLOW_CI_DIR`,
`OPENFOLLOW_CI_FORCE=1` (overwrite a dirty Pi), `OPENFOLLOW_CI_LOCAL=1` (force
local), `OPENFOLLOW_CI_PERF`, `OPENFOLLOW_CI_PERF_BASE` (below). The Pi path needs passwordless SSH; without it the probe fails and the
gate runs locally instead. `make ci` remains the underlying job – what runs on
the Pi, or locally as the fallback.

When the change (uncommitted files included) touches the Operator Screen
drawing paths (`video/overlay.py`, `video/hud_render.py`, `runtime/overlay_*.py`,
`scene/solver.py` / `camera.py`, `zones/geometry.py`,
`window.py`, the bench scenes or the bench itself), `ci-remote` follows a green
`make ci` with a comparison of its own (`make perf-ab PERF_BASE=<dir>` is the
same step by hand): the bench scenes drawn with this tree's renderer and with
the merge-base's (against `origin/main`), each with its own tree's scenes (the
merge-base's package and `tests/_hud_scenes.py` are archived together), rounds alternating, about a
minute on a Pi 5. It fails the gate when a scene is more than 15 % slower
("Operator Screen drawing is more than 15 % slower") or when the comparison
cannot run. `OPENFOLLOW_CI_PERF=0` / `=1` turns it off / on whatever changed;
`OPENFOLLOW_CI_PERF_BASE` names another ref than `origin/main`. A slower scene
is a real result, not a flake: find what got slower with
`scripts/hw_validation/hud_bench.py --split`.

## Interpreting failures

- **Formatting failure (`ruff format --check`)** → fix with `make format`. Never
  hand-edit code to satisfy the formatter.
- **Lint / type / test failure** → fix the root cause. Do NOT:
  - narrow the run with `pytest -k` and call it green,
  - bypass the hook with `--no-verify`,
  - push a red branch "to fix on the next commit".
- A test that's flaky once is flaky forever – fix the flake or delete it, don't
  re-run until it passes.

## Offline runtime contract (re-check on any web/asset change)

OpenFollow runs on isolated show LANs with no WAN. The app – including the web UI
– must work end-to-end offline:

- No CDN-loaded JS/CSS/fonts. Bundle assets under `openfollow/web/static/` and
  reference via the `/assets/<filename:path>` route.
- No outbound HTTP from server-side code at runtime, except the four exceptions
  listed in `CLAUDE.md` "Offline runtime".
- No silent "online fallback". Ask: *does this still work after I unplug the WAN
  cable?* If no, it's broken.

## Branch + docs hygiene

- If you're on `main` and about to commit feature work, branch first (unless the
  user explicitly directed otherwise).
- **Docs gate:** if the change touched a control, config field, route, keybind,
  or documented behaviour, update the matching docs in the same change –
  `openfollow/web/help/<section>.md`, the matching `docs/architecture/` guide,
  and/or another `docs/` file. A behaviour change with stale docs is incomplete.

**Done when:** `make check` exits 0, `make ci-remote` too where the change needs
it, and the docs reflect the change.
