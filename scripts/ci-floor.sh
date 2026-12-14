#!/usr/bin/env bash
# MCP SDK floor leg (ADR-0055 W1, floor amended to 2.2 by the owner's
# directive 2026-12-14): the declared floor mcp>=2.2,<3.0 is a lie unless
# the targeted MCP surface actually passes ON the floor itself — in a
# CONSISTENT environment — and the floor environment must audit CLEAN.
# The floor starts at 2.2.0 because mcp 2.0.0/2.1.x carry five published
# CVEs (fixed in 2.2.0); an advisory with an available fix is never
# ignored — the floor moves.
#
# One throwaway venv (.venv-floor, py3.12 — the interpreter is re-asserted
# on every reuse): the locked dependency set from uv.lock, then a HARD
# downgrade to mcp==2.2.0 (the floor itself) followed by `uv pip check` —
# `uv pip install` alone would silently accept the downgrade even when
# another installed package requires a newer mcp, so the consistency
# check IS the contracted "floor became a lie" signal (it fails when a
# core dependency now requires mcp>=2.3). Then the AST-targeted MCP
# surface (test_mcp_sdk2_port + test_mcp_core_isolation +
# test_mcp_http_endpoint; AST-targeted = the full equivalent while the
# isolation guard is green) and a pip-audit that must come back CLEAN.
#
# Advisory policy of this audit: ZERO ignore flags, by contract. If a
# NO-FIX advisory ever fires on a floor-visible package (the PYSEC-2026-4146
# pyjwt class, #476), the sanctioned answer is the no-fix ignore WITH
# tracking — the same pattern `make security`/ci.yml verify carry for the
# lock profile — never a silently red leg. Advisories WITH a fix move the
# floor instead (owner directive 2026-12-14).
#
# Bootstrap order below MUST match the ci.yml `verify` job's install step
# (deps-first → gen-proto → project install); edit both together.
#
# Synchronous Makefile entry: `make ci-floor`. CI runs exactly this target
# (.github/workflows/ci.yml, job mcp-floor).
set -euo pipefail

cd "$(dirname "$0")/.."

FLOOR_VENV=".venv-floor"
FLOOR_PY="$FLOOR_VENV/bin/python"
FLOOR_MCP_VERSION="2.2.0"
PYTEST_TARGETS=(
  tests/test_mcp_sdk2_port.py
  tests/test_mcp_core_isolation.py
  tests/test_mcp_http_endpoint.py
)

command -v uv >/dev/null 2>&1 || { echo "ci-floor: uv is required" >&2; exit 2; }

# Fresh venv in CI (no .venv-floor in a fresh checkout); locally the venv is
# reused — but only if it is a complete venv on the contracted interpreter
# (a stale/wrong-python venv is recreated, not trusted).
if [ ! -x "$FLOOR_PY" ] || [ ! -f "$FLOOR_VENV/pyvenv.cfg" ] || \
   ! "$FLOOR_PY" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))' 2>/dev/null; then
  echo "ci-floor: (re)creating $FLOOR_VENV (py3.12)"
  rm -rf "$FLOOR_VENV"
  uv venv "$FLOOR_VENV" --python 3.12
fi

echo "ci-floor: syncing the locked dependency set into $FLOOR_VENV"
UV_PROJECT_ENVIRONMENT="$PWD/$FLOOR_VENV" uv sync --no-install-project --extra dev
PYTHON="$FLOOR_PY" bash scripts/gen-proto.sh
UV_PROJECT_ENVIRONMENT="$PWD/$FLOOR_VENV" uv sync --extra dev

echo "ci-floor: pinning the floor itself (mcp==$FLOOR_MCP_VERSION)"
uv pip install --python "$FLOOR_PY" "mcp==$FLOOR_MCP_VERSION"

# Fail-loud version guard: the leg only proves anything ON the floor.
installed="$("$FLOOR_PY" -c 'from importlib.metadata import version; print(version("mcp"))')"
if [ "$installed" != "$FLOOR_MCP_VERSION" ]; then
  echo "ci-floor: FLOOR GUARD — expected mcp==$FLOOR_MCP_VERSION, environment has mcp==$installed" >&2
  exit 1
fi

# Environment-consistency guard: `uv pip install` resolves ONLY the requested
# requirement and would silently downgrade mcp past a core dependency's own
# floor. `uv pip check` refuses exactly that inconsistency — a nonzero exit
# here is the contracted "the floor became a lie" signal.
echo "ci-floor: environment consistency check (uv pip check)"
uv pip check --python "$FLOOR_PY"

echo "ci-floor: targeted MCP suite on the floor"
"$FLOOR_PY" -m pytest "${PYTEST_TARGETS[@]}" -q --tb=short

echo "ci-floor: pip-audit on the floor profile — must be CLEAN"
"$FLOOR_VENV/bin/pip-audit"

echo "ci-floor: GREEN (mcp==$FLOOR_MCP_VERSION, targeted suite + clean audit)"
