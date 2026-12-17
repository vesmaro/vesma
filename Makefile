.PHONY: help install bootstrap check-venv test lint lint-shell format typecheck security ci-floor coverage clean verify doctor security-reminder update-deps build-dist build-image push-image check-version pypi-publish audit-tools audit-tools-verdict bench-s1 bench-s1-record bench-s4 bench-s4-record bench-s2-smoke bench-s2-nightly bench-s3 bench-s3-record bench-report

# Read version from pyproject.toml — keeps local build targets in sync with the package version.
VERSION := $(shell grep -m1 '^version' pyproject.toml | cut -d'"' -f2)

# Interpreter for benchmark stand targets. Defaults to the repo venv so the
# verify chain is self-contained (#337 review: bare python3 resolves a
# foreign interpreter when the venv is not activated — #335 class).
# Override stays available: make bench-s1 PYTHON=/usr/bin/python3.12
PYTHON ?= $(VENV)/python

help:
	@echo "Vesma development commands"
	@echo "  make bootstrap  - [DEV] Create .venv and install project (editable) + dev extras"
	@echo "  make check-venv - [DEV] Verify .venv editable install resolves to ./src"
	@echo "  make install    - Install with dev dependencies"
	@echo "  make test       - Run pytest suite"
	@echo "  make lint       - Run ruff linter"
	@echo "  make lint-shell - Run shellcheck on shell scripts"
	@echo "  make format     - Run ruff formatter"
	@echo "  make typecheck  - Run mypy"
	@echo "  make security   - Run bandit + pip-audit"
	@echo "  make ci-floor   - MCP SDK floor leg: targeted MCP suite + clean pip-audit on mcp==2.2.0 (ADR-0055)"
	@echo "  make security-reminder - Show the weekly security-review reminder"
	@echo "  make update-deps - Upgrade all deps and re-run audit"
	@echo "  make coverage   - Run pytest with coverage"
	@echo "  make bench-s1   - Run the S1 benchmark stand (gate mode, ADR-0020)"
	@echo "  make bench-s1-record - Re-record the S1 baseline + regenerate BASELINE.md"
	@echo "  make bench-s4   - Run the S4 availability stand (BF-2, nightly contour)"
	@echo "  make bench-s4-record - Write the S4 baseline (first record / re-baseline)"
	@echo "  make bench-s2-smoke - Run the S2 timing smoke (informational, never blocks)"
	@echo "  make bench-s2-nightly - Full S2 nightly: R repeats + S1 gate with S1m required (ADR-0020 §5)"
	@echo "  make audit-tools - Run the tools-effectiveness audit, window 21d (ADR-0056): metrics.json to tmp, summary to stdout"
	@echo "  make audit-tools-verdict - Audit in gate mode (exit 1 on threshold breach; wire into CI only after R13)"
	@echo "  make bench-s3   - Run the S3 session stand (BF-3, nightly contour)"
	@echo "  make bench-s3-record - Write the S3 baseline (first record / re-baseline)"
	@echo "  make verify     - Run all checks (lint + typecheck + security + test + bench-s1 + doctor)"
	@echo "  make doctor     - Run vesma doctor health checks (config, storage, MCP, integration)"
	@echo "  make clean      - Remove build artifacts"
	@echo "  make build-dist - Build wheel + sdist into dist/ (requires: pip install build)"
	@echo "  make build-image - Build container image locally with podman"
	@echo "  make push-image - Tag and push local image to ghcr.io/vesmaro/vesma (requires: podman login ghcr.io)"
	@echo "  make pypi-publish - PyPI pipeline: gates, build, twine check, smoke, BOTH channels (vesma + vesma-memory-server); upload needs scripts/pypi-publish.sh --publish"

# Gate targets invoke the repo venv EXPLICITLY (.venv/bin/*), never bare
# tool names through PATH (#337 / #335): a bare `pytest`/`ruff` resolves a
# foreign interpreter when the venv is not activated — green locally, wrong
# build. tests/test_repo_hygiene.py::test_pytest_runs_from_repo_venv is the
# runtime tripwire for the same invariant.
VENV := .venv/bin

install:
	uv pip install -e ".[dev]"

test:
	$(VENV)/pytest tests/ -v --tb=short

lint:
	$(VENV)/ruff check .

lint-shell:  ## Run shellcheck on all shell scripts
	shellcheck scripts/*.sh

format:
	$(VENV)/ruff format .

format-check:
	$(VENV)/ruff format --check .

typecheck:
	$(VENV)/mypy --strict src/vesma/

security:
	$(VENV)/bandit -r src/ -f json -o bandit-report.json
	$(VENV)/pip-audit
# Cascade S2-4 (2026-12-14): the stale ignores were dropped — the advisory DB
# does not return PYSEC-2026-4146 for the locked pyjwt 2.15.1 (probed) and
# chromadb left the runtime in NM-1c (0 hits in uv.lock). Per the standing
# "drop when fixed" rule both flags are gone; if an advisory re-fires here,
# re-add a TRACKED ignore only for the no-fix class (#476 pattern), never for
# one with an available fix — that moves the dependency instead.

# MCP SDK floor leg (ADR-0055 W1, floor amended to 2.2 by the owner's
# directive 2026-12-14) — one entry for local and CI (ci.yml job mcp-floor):
# a throwaway py3.12 venv pinned to the floor itself, the AST-targeted MCP
# surface + a pip-audit that must be CLEAN. The contracted "the floor became
# a lie" signal is the `uv pip check` environment-consistency guard inside
# scripts/ci-floor.sh (a bare resolver would silently accept a downgrade).
ci-floor:
	bash scripts/ci-floor.sh

security-reminder:
	@echo "⚠️  SECURITY REMINDER: review the pip-audit output weekly (make security / make update-deps)."

update-deps:
	pip install --upgrade -e ".[dev]"
	pip-audit

coverage:
	$(VENV)/pytest --cov=src/vesma --cov-report=term-missing --cov-fail-under=80 tests/ -q

check-version:
	@$(VENV)/python scripts/check_version.py

# ── Tools-effectiveness audit (ADR-0056; archcom 149def1f W5) ────────────────
# Read-only; window 21 days, UTC. Run artifacts stay in tmp (ADR-0056 §5) —
# only the quarterly archive lands in docs/project/audit/. The verdict leg is
# NOT wired into CI yet: it needs telemetry R13 first (read-after-write trace
# and project/agent columns in assemble_metrics); today several verdict
# thresholds would read blind zones. Override the window-end to reproduce the
# stored baseline: make audit-tools AUDIT_WINDOW_END=2026-12-14
AUDIT_TMP ?= /tmp/vesma-audit
AUDIT_WINDOW_END ?=

audit-tools:
	mkdir -p $(AUDIT_TMP)
	$(VENV)/python scripts/audit/tools_effectiveness_audit.py --window 21 \
		$(if $(AUDIT_WINDOW_END),--window-end $(AUDIT_WINDOW_END),) \
		--json $(AUDIT_TMP)/metrics.json

audit-tools-verdict:
	$(VENV)/python scripts/audit/tools_effectiveness_audit.py --window 21 \
		$(if $(AUDIT_WINDOW_END),--window-end $(AUDIT_WINDOW_END),) \
		--verdict

# ── Benchmark stands (ADR-0020) ──────────────────────────────────────────────
# S1 stays in the local merge gate (deterministic corridors + invariants
# vs benchmarks/baselines/s1.json). Re-record only on an event-driven
# trigger (corpus ×2, embedder/model change, issuance-path change) — never
# to make a red gate green.

bench-s1:
	$(PYTHON) benchmarks/stands/s1_quality/run.py

bench-s1-record:
	$(PYTHON) benchmarks/stands/s1_quality/run.py --record

# BF-2 stands — NOT in the local merge gate (ADR-0020: S4 rides the
# nightly contour while within budget; S2 never blocks locally). The
# VESMA_BENCH_S1M_REQUIRED=1 flag for CI nightlies is documented in
# benchmarks/README.md (S1m skip semantics); full CI wiring is BF-4.
bench-s4:
	$(PYTHON) benchmarks/stands/s4_availability/run.py

bench-s4-record:
	$(PYTHON) benchmarks/stands/s4_availability/run.py --record

bench-s2-smoke:
	$(PYTHON) benchmarks/stands/s2_timing/run.py

# BF-4 — full S2 NIGHTLY (ADR-0020 §5, epic #169). Runs on the quiet
# nightly machine ONLY: R full-workload repeats, the between-repeat
# spread is the measured noise band. A band wider than the corridor →
# status NOISE (de-escalated to report + ticket, exit 0); a tight-band
# median breach → REGRESSION (exit 1). The S2 baseline
# (benchmarks/baselines/s2.json) is born HERE ONLY (--record-nightly,
# ≥3 repeats; overwrite needs --force — event-driven re-baseline).
#
# VESMA_BENCH_S1M_REQUIRED=1 is preset for the WHOLE target (review
# N4 on #206): the nightly contour is the only place where the
# required-S1m semantics is mandatory — the S1 gate leg below fails
# red when the production embedder cannot be verified, while the local
# `make verify` posture stays soft (skip tolerated). The env var is
# exported per-invocation, never globally.
S2_REPEATS ?= 5
S2_NIGHTLY_FLAGS ?=

bench-s2-nightly:
	VESMA_BENCH_S1M_REQUIRED=1 $(PYTHON) benchmarks/stands/s1_quality/run.py --quiet
	VESMA_BENCH_S1M_REQUIRED=1 $(PYTHON) benchmarks/stands/s2_timing/run.py --repeats $(S2_REPEATS) $(S2_NIGHTLY_FLAGS)

# BF-4 — the one-page owner report (ADR-0020 §5 gate policy 5): traffic
# light per family F1–F7 from ALL baselines/*.json (bytes, not memory),
# invariants as separate lines, trend arrows vs the previous snapshot.
bench-report:
	$(PYTHON) benchmarks/report_page.py

# BF-3 stand — NOT in the local merge gate (ADR-0020: S3 is nightly
# class, 100–500 turns; the suite carries only a 20-turn determinism
# smoke). Prerequisite of the ADR-0021 nano-refiner gate (NM-2 → NM-3).
bench-s3:
	$(PYTHON) benchmarks/stands/s3_session/run.py

bench-s3-record:
	$(PYTHON) benchmarks/stands/s3_session/run.py --record

verify: format-check lint typecheck test security security-reminder bench-s1 doctor check-version
	@echo "✅ All verification checks passed"

# doctor gate: fail on actual failures (exit 1), allow warnings (exit 2).
# CI environments typically lack agent harnesses, so the integration check
# warns — that is expected and must not break the build.
# Exit codes OUTSIDE {0,1,2} (127 tool missing, 126 not executable, ...)
# are HARD failures (#337 review): the old ladder funneled them into the
# else-branch and printed "all checks passed" for a doctor that never ran.
doctor:
	@$(VENV)/vesma doctor --json > /dev/null 2>&1; \
	code=$$?; \
	if [ $$code -eq 1 ]; then \
		echo "✗ vesma doctor: one or more health checks FAILED"; \
		$(VENV)/vesma doctor; \
		exit 1; \
	elif [ $$code -eq 2 ]; then \
		echo "⚠ vesma doctor: warnings only (non-blocking)"; \
	elif [ $$code -eq 0 ]; then \
		echo "✓ vesma doctor: all checks passed"; \
	else \
		echo "✗ vesma doctor: tool did not run (exit $$code; 127=not found in .venv, 126=not executable) — run: uv sync / make bootstrap"; \
		exit 1; \
	fi

bootstrap:
	@echo "🔧 Creating .venv and installing vesma (editable) + dev extras..."
	python -m venv .venv
	.venv/bin/python -m pip install --upgrade pip
	.venv/bin/python -m pip install -e ".[dev]"
	@echo "✅ Bootstrap complete — activate with: source .venv/bin/activate"

check-venv:
	@if [ -x .venv/bin/python ]; then \
		.venv/bin/python -c "import vesma, pathlib, sys; got=pathlib.Path(vesma.__file__).resolve(); want=(pathlib.Path.cwd()/'src/vesma/__init__.py').resolve(); sys.exit(0 if got == want else 1)" \
			&& echo "✅ .venv editable install resolves to ./src" \
			|| { echo '⚠️  .venv is stale: vesma does not import from ./src (project moved or venv built elsewhere). Run: make bootstrap'; exit 1; }; \
	else \
		echo "ℹ️  No .venv found — run: make bootstrap"; \
	fi

clean:
	rm -rf .pytest_cache .mypy_cache .ruff_cache dist/ *.egg-info
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete

# --- Distribution & container -----------------------------------------------

build-dist:
	# Requires: pip install build  (not in dev extras).
	python -m build

build-image:
	podman build -t localhost/vesma:$(VERSION) -t localhost/vesma:latest -f Containerfile .

push-image:
	# Run `make build-image` first to ensure the local image exists.
	# Requires: podman login ghcr.io  (credentials are NOT embedded here).
	podman tag localhost/vesma:$(VERSION) ghcr.io/vesmaro/vesma:$(VERSION)
	podman tag localhost/vesma:latest ghcr.io/vesmaro/vesma:latest
	podman push ghcr.io/vesmaro/vesma:$(VERSION)
	podman push ghcr.io/vesmaro/vesma:latest

pypi-publish:
	# Check mode: name+version gates, wheel/sdist build, twine check, metadata smoke.
	# NO upload — first publish + final name are owner decisions.
	# Flags (--full-smoke, --publish, ...): scripts/pypi-publish.sh --help
	@bash scripts/pypi-publish.sh


# ── local CI / release (offline fallback + pre-push sanity; Actions fire ──
# again since 2026-12-14 — history: memory b9f022f8 / ef56d3b5)
# local-ci.sh replicates .github/workflows/ci.yml verify job locally.
# local-release.sh (DEPRECATED on this machine — the operative pipeline is the repo-external
# run-release-local.sh symlink; see scripts/pypi-publish.sh) mirrored release.yml (build + push image + GitHub Release).
# See scripts/local-ci.sh and scripts/local-release.sh for details.

local-ci:
	@bash scripts/local-ci.sh

local-ci-build:
	@bash scripts/local-ci.sh --build

local-release:
	@bash scripts/run-release-local.sh

local-release-dry:
	@bash scripts/run-release-local.sh --dry-run

# Abolished (owner directive 2026-10-05, card vesma-ghcr-5x-parity):
# every release train builds, smoke-tests and pushes the container image
# (scripts/image-publish.sh, ordered by scripts/pypi-publish.sh --publish).
# Kept as a loud error so old muscle memory fails visibly, never silently.
local-release-no-image:
	@echo "ERROR: image-less releases are abolished (owner directive 2026-10-05, card vesma-ghcr-5x-parity)."; \
	echo "  Every release train now builds and pushes the container image:"; \
	echo "    scripts/pypi-publish.sh --publish --full-smoke"; \
	echo "  Wheels/sdist-only PREPARATION run (publishes nothing):"; \
	echo "    scripts/pypi-publish.sh"; \
	exit 2
