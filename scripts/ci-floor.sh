#!/usr/bin/env bash
# MCP SDK floor leg (ADR-0055 W1) — the declared floor mcp>=2.0,<3.0 is a
# lie unless the targeted MCP surface actually passes ON the floor itself.
#
# One throwaway venv (.venv-floor, py3.12): the locked dependency set from
# uv.lock, then a HARD downgrade to mcp==2.0.0 (the floor itself). A future
# core dependency requiring mcp>=2.1 fails HERE — the resolver refusal is
# the contract's "floor became a lie" signal. Then the AST-targeted MCP
# surface (test_mcp_sdk2_port + test_mcp_core_isolation +
# test_mcp_http_endpoint; AST-targeted = the full equivalent while the
# isolation guard is green) and a pip-audit of the floor profile.
#
# Synchronous Makefile entry: `make ci-floor`. CI runs exactly this target
# (.github/workflows/ci.yml, job mcp-floor).
#
# The pip-audit ignore list MUST stay in sync with the Makefile `security`
# target and the ci.yml verify job for the shared ignores; the floor-only
# ignores are annotated per entry.
set -euo pipefail

cd "$(dirname "$0")/.."

FLOOR_VENV="${FLOOR_VENV:-.venv-floor}"
FLOOR_PY="$FLOOR_VENV/bin/python"
FLOOR_MCP_VERSION="2.0.0"
PYTEST_TARGETS=(
  tests/test_mcp_sdk2_port.py
  tests/test_mcp_core_isolation.py
  tests/test_mcp_http_endpoint.py
)
# Keep the two shared ignores in sync with the Makefile `security` target
# and the ci.yml verify job. Floor-only ignores are annotated per entry.
PIP_AUDIT_IGNORES=(
  --ignore-vuln CVE-2026-45829  # chromadb left the runtime (NM-1c); kept for list sync
  --ignore-vuln PYSEC-2026-4146  # pyjwt: no fixed release yet — #476
  # The five CVEs published against mcp 2.0.0 itself (fixed in 2.2.0): the
  # floor pin is a compatibility sentinel, production ships the lock 2.3.x
  # where they are fixed. Drop these five ignores if the floor ever moves.
  --ignore-vuln CVE-2026-59951
  --ignore-vuln CVE-2026-116684
  --ignore-vuln CVE-2026-116685
  --ignore-vuln CVE-2026-116686
  --ignore-vuln CVE-2026-115563
)

command -v uv >/dev/null 2>&1 || { echo "ci-floor: uv is required" >&2; exit 2; }

# Fresh venv in CI (no .venv-floor in a fresh checkout); locally the venv is
# reused — `uv sync` is incremental over the wheel cache.
if [ ! -x "$FLOOR_PY" ]; then
  echo "ci-floor: (re)creating $FLOOR_VENV"
  uv venv "$FLOOR_VENV" --python 3.12
fi

echo "ci-floor: syncing the locked dependency set into $FLOOR_VENV"
UV_PROJECT_ENVIRONMENT="$PWD/$FLOOR_VENV" uv sync --no-install-project --extra dev
PYTHON="$FLOOR_PY" bash scripts/gen-proto.sh
UV_PROJECT_ENVIRONMENT="$PWD/$FLOOR_VENV" uv sync --extra dev

echo "ci-floor: pinning the floor itself (mcp==$FLOOR_MCP_VERSION)"
# A resolver refusal on this line is the CONTRACTED signal that the floor
# became a lie (a core dependency now requires mcp>=2.1) — fail the leg loudly.
uv pip install --python "$FLOOR_PY" "mcp==$FLOOR_MCP_VERSION"

# Fail-loud version guard: the leg only proves anything ON the floor.
installed="$("$FLOOR_PY" -c 'from importlib.metadata import version; print(version("mcp"))')"
if [ "$installed" != "$FLOOR_MCP_VERSION" ]; then
  echo "ci-floor: FLOOR GUARD — expected mcp==$FLOOR_MCP_VERSION, environment has mcp==$installed" >&2
  exit 1
fi
echo "ci-floor: mcp==$installed confirmed"

echo "ci-floor: targeted MCP suite on the floor"
"$FLOOR_PY" -m pytest "${PYTEST_TARGETS[@]}" -q --tb=short

echo "ci-floor: pip-audit on the full floor profile"
"$FLOOR_VENV/bin/pip-audit" "${PIP_AUDIT_IGNORES[@]}"

echo "ci-floor: GREEN (mcp==$FLOOR_MCP_VERSION, targeted suite + audit)"
