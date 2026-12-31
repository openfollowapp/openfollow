# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann, Michel Honold, and Vinzenz Schultz
# Copyright (C) 2026 Paul Hermann and Michel Honold
# Local CI gate and developer task runner: mirrors the CI workflow's
# lint / typecheck / security / test / build steps plus coverage and mutation.

.PHONY: ci ci-remote check station-check station-service perf-ab lint format typecheck security audit test test-unit test-integration test-smoke-e2e build dmg coverage coverage-html coverage-xml install-hooks \
        mutation mutation-deps mutation-module mutation-results mutation-show mutation-clean

# Combined line + branch coverage floor – ratchet up with every PR.
# Path to 100% is the gate; CI invokes test-integration so the
# value never drifts between local `make test` and CI.
COVERAGE_MIN ?= 100

# The test file ``[tool.mutmut]`` runs each mutant against; echoed by
# ``mutation-module`` so the scope of a run is visible in its own output.
MUTATION_TESTS := $(shell poetry run python -c "import tomllib,pathlib; print(' '.join(tomllib.loads(pathlib.Path('pyproject.toml').read_text())['tool']['mutmut']['pytest_add_cli_args_test_selection']))" 2>/dev/null)

# Match the workflow's Hypothesis profile (.github/workflows/ci.yml). Without
# this the pre-push gate fuzzes randomized while CI is derandomized, so a
# generated-example line can decide the 100% gate and fail on a branch that
# never touched it. ``?=`` keeps ``HYPOTHESIS_PROFILE=dev make test`` for
# deliberately randomized exploration.
export HYPOTHESIS_PROFILE ?= ci

# Parallelize the suite with pytest-xdist, and cap each worker's native thread
# pools so the two don't multiply.
#
# Worker count is headroom-aware (not ``-n logical``/``-n auto``): small
# CI/Pi runners (≤4 logical CPUs) use every core, but a fat interactive dev
# workstation reserves ~1/3 of its cores so the OS/UI stays responsive – a
# 10-core Mac runs 6 workers and keeps 4 cores free. ``getconf`` is portable
# across macOS/Linux; the ``|| echo 2`` keeps the 2-vCPU CI default if it's
# absent.
#
# Worker count alone is not enough: OpenCV and numpy-BLAS each grow a pool sized
# to the full core count inside every worker, so N workers fan out to N x cores
# threads and freeze an interactive workstation regardless of ``-n``.
# ``PYTEST_THREAD_CAPS`` pins the BLAS/OpenMP pools per worker (Linux/Pi target);
# the OpenCV pool ignores those env vars on macOS and is capped in conftest.py.
#
# ``--dist load`` distributes individual tests across workers; ``loadscope``
# would pin each large module to one worker and bottleneck on the slowest. Safe
# because the suite has no cross-test shared state (function-scoped fixtures,
# ephemeral ports, ``tmp_path`` I/O). pytest-cov combines per-worker coverage, so
# the gate is unaffected. Override with ``PYTEST_PARALLEL=`` for a sequential run,
# or ``PYTEST_WORKERS=N`` to pin the worker count.
PYTEST_WORKERS ?= $(shell n=$$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2); \
                          if [ "$$n" -gt 4 ]; then echo $$((2 * n / 3)); else echo "$$n"; fi)
PYTEST_PARALLEL ?= -n $(PYTEST_WORKERS) --dist load

# One thread per worker for the BLAS/OpenMP pools (see the note above). Prefixed
# onto every pytest invocation so the xdist workers inherit it from the shell.
PYTEST_THREAD_CAPS ?= OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
                      NUMEXPR_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1

# The e2e smoke test is part of the gate: it is the only step that wires the
# real receivers to the real outputs, and a regression there passed twice
# through a green `test` target before it was noticed on main. It skips itself
# where the GStreamer runtime is absent.
ci: lint typecheck security test test-smoke-e2e build

# Before every `git push`, a few minutes: the static checks, the tests the change
# touches plus the ones named in TESTS, and whether they run every changed line of
# openfollow/. GitHub runs the full suite on the pull request.
#   make check TESTS="tests/test_configuration.py tests/test_web_helpers.py"
# CHECK_BASE is the branch the change goes to.
CHECK_BASE ?= origin/main
TESTS ?=
check: lint typecheck security
	@$(PYTEST_THREAD_CAPS) poetry run python scripts/check_changes.py --base "$(CHECK_BASE)" --pytest-args="$(PYTEST_PARALLEL)" $(TESTS)

# The full gate on the target. Runs `make ci` on a reachable testing Pi (the real
# aarch64 / py3.13 / trixie target – catches wheel/typecheck gaps the Mac
# masks), falling back to a local `make ci` when no Pi is reachable. Host
# list + behaviour are env-overridable; see scripts/ci-remote.sh header.
# Before a release or release candidate, and before pushing a change `make check`
# names as one that behaves differently on a Pi.
ci-remote:
	@bash scripts/ci-remote.sh

# The OpenFollow version installed on a station, checked by the test Pi that simulates its
# USB devices. Runs this checkout's checks; see scripts/station-check.sh.
#   make station-check ARGS="run --scope mouse3d"
ARGS ?=
station-check:
	@bash scripts/station-check.sh $(ARGS)

# The service on the test Pi that runs station checks on request, installed or updated
# with this checkout's checks.
station-service:
	@bash scripts/station-service.sh

# Operator Screen drawing against the renderer in PERF_BASE (a directory holding
# openfollow/); fails when a bench scene is more than 15 % slower.
perf-ab:
	@test -n "$(PERF_BASE)" || { echo "perf-ab needs PERF_BASE=<dir holding openfollow/>" >&2; exit 2; }
	poetry run python scripts/hw_validation/hud_bench.py --compare "$(PERF_BASE)"

# Lint. `ruff check` replaces `flake8`; `ruff format --check` replaces
# autopep8/black. Config in `[tool.ruff]` block of pyproject.toml.
# Run `make format` to fix formatting failures.
lint:
	poetry run ruff check openfollow tests
	poetry run ruff format --check openfollow tests

# Auto-format the tree with `ruff format`. Run this to fix a `make lint`
# failure. NOT part of `make ci`, which only checks (gates never rewrite).
format:
	poetry run ruff format openfollow tests

# Static security scanning. bandit scans the whole `openfollow` package
# (privilege broker + network adapters are highest-value targets); skip-list
# in `[tool.bandit]` block of pyproject.toml. Fast, offline, deterministic.
security:
	poetry run bandit -c pyproject.toml -r openfollow

# Supply-chain audit. pip-audit fails on known CVE (local `openfollow` +
# git-sourced `pypsn` are un-auditable skips, not failures).
#
# NOT part of `make ci` (queries live PyPI DB); newly-disclosed CVE in
# transitive dep would otherwise block all PRs. CI runs separately on
# weekly schedule + main pushes. When no fix exists yet, ignore with:
#   make audit PIP_AUDIT_IGNORE="--ignore-vuln GHSA-xxxx-yyyy-zzzz"
PIP_AUDIT_IGNORE ?=
audit:
	poetry run pip-audit $(PIP_AUDIT_IGNORE)

# Static type checking. `mypy --strict` enforced on curated batch in
# pyproject.toml (`[[tool.mypy.overrides]]`). Adding a module to the
# strict batch is opt-in and requires zero new errors.
typecheck:
	poetry run mypy

test: test-unit test-integration

test-unit:
	$(PYTEST_THREAD_CAPS) poetry run pytest -m unit -q $(PYTEST_PARALLEL) --cov=openfollow --cov-report=term-missing

test-integration:
	$(PYTEST_THREAD_CAPS) poetry run pytest -m "integration or smoke" -q $(PYTEST_PARALLEL) --cov=openfollow --cov-append --cov-report=term-missing --cov-fail-under=$(COVERAGE_MIN)

# End-to-end smoke test. Spins a real GStreamer pipeline and PSN packet
# through OTP/RTTrPM output sockets, and skips itself if GStreamer isn't
# installed. Part of `make ci` – it is the only step that wires the real
# receivers to the real outputs, so nothing else can catch a regression in
# that seam.
test-smoke-e2e:
	$(PYTEST_THREAD_CAPS) poetry run pytest -m smoke_e2e -q

coverage:
	$(PYTEST_THREAD_CAPS) poetry run pytest -q $(PYTEST_PARALLEL) --cov=openfollow --cov-report=term-missing

coverage-html:
	$(PYTEST_THREAD_CAPS) poetry run pytest -q $(PYTEST_PARALLEL) --cov=openfollow --cov-report=html:htmlcov --cov-report=term

coverage-xml:
	$(PYTEST_THREAD_CAPS) poetry run pytest -q $(PYTEST_PARALLEL) --cov=openfollow --cov-report=xml:coverage.xml --cov-report=term

build:
	poetry build --no-interaction

# Build the self-contained macOS .app and wrap it in a .dmg
# (dist/OpenFollow-<version>-<arch>.dmg). macOS-only, NOT part of `make ci`
# (heavy: bundles the detection + export toolchains incl. torch, ~2 GB output).
# One-time host setup: `brew install librsvg create-dmg`. The pipeline and the
# Gatekeeper caveat live in packaging/macos/build-dmg.sh + docs/PACKAGING.md.
dmg:
	@[ "$$(uname -s)" = "Darwin" ] || { echo "make dmg must run on macOS"; exit 1; }
	poetry install --no-interaction --with package-macos -E detection -E export
	bash packaging/macos/build-dmg.sh

install-hooks:
	poetry run pre-commit install

# ---------------------------------------------------------------------------
# Mutation testing.
#
# `make mutation` runs `mutmut run` with `[tool.mutmut]` block from
# pyproject.toml. By default targets `openfollow/zones/engine.py` against
# `tests/test_zone_engine.py`. To audit a different module, edit
# `paths_to_mutate` / `tests_dir` keys and re-run (mutmut 3.x has no CLI
# override). Critical-module shortlist in comment above same block.
#
# Runs are NOT wired into `make ci` – they are too slow (minutes per
# module) and the survivor set is a per-PR sampling tool, not a gate.
# See docs/COVERAGE.md for the policy and how to interpret survivors.
# ---------------------------------------------------------------------------

# mutmut is in the optional ``mutation`` Poetry group. Only checked here:
# ``poetry install`` removes every extra it is not given.
MUTMUT_CHECK = poetry run python -c "import mutmut" || { echo "mutmut could not be imported; if it is not installed, run: poetry install --with mutation -E detection (plus any other extras you use)"; exit 2; }

mutation-deps:
	@$(MUTMUT_CHECK)

MUTATION_CLEAN = rm -rf mutants .mutmut-cache

mutation-clean:
	$(MUTATION_CLEAN)

# mutmut's macOS proxy lookup leaves it multi-threaded before it forks, so the ObjC runtime
# aborts a child that loads a framework (pygame's SDL). Read at exec; no effect off macOS.
MUTMUT_RUN = OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES poetry run mutmut run

mutation: mutation-deps
	$(MUTATION_CLEAN)
	$(MUTMUT_RUN)

# Mutate one module by mutant-name pattern, which mutmut derives from the dotted
# module path:
#   make mutation-module MODULE=openfollow.zones.engine
#
# This selects which mutants run, NOT which tests they run against. Pointing it
# at a module whose tests are not in ``pytest_add_cli_args_test_selection``
# reports every mutant as survived - for want of a test, not for want of an
# assertion - which reads like a damning result and means nothing. mutmut takes
# no command-line override for that, so a different module still needs both it
# and ``do_not_mutate`` edited in pyproject.toml first. The default example is
# the one the committed config already covers.
mutation-module:
	@test -n "$(MODULE)" || { echo "usage: make mutation-module MODULE=openfollow.<module>"; exit 2; }
	@$(MUTMUT_CHECK)
	@echo "note: mutants run against $(MUTATION_TESTS) - a module outside that reports every mutant survived"
	$(MUTMUT_RUN) "$(MODULE).*"

mutation-results: mutation-deps
	poetry run mutmut results

mutation-show:
	@# Pass MUTANT=<full-name> e.g. `make mutation-show MUTANT=openfollow.zones.engine.xǁZoneEngineǁupdate__mutmut_13`
	@test -n "$(MUTANT)" || { echo "usage: make mutation-show MUTANT=<mutant-name>"; exit 2; }
	@$(MUTMUT_CHECK)
	poetry run mutmut show "$(MUTANT)"
