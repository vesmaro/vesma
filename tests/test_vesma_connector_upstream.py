"""Upstream contract pins for canonical ``integrations/mcp/vesma-connector.sh``.

The sync-on-connect connector shim originates in the ``vesmaro/agent-plugins``
hub (``plugins/vesma/<flavor>/mcp/vesma-connector.sh``) and is ported upstream
byte-identically into ``integrations/mcp/vesma-connector.sh``.

These pins enforce:
- executable mode (0755), LF-only line endings, valid bash syntax (``bash -n``),
  and exact SHA-256 parity with the hub v0.6.0 source of truth;
- presence and ordering of the cross-platform and security hardening invariants
  (pure-bash C2 loopback guard, python3 presence guard, 6h self-update TTL
  cache, bounded 15s injector readiness wait loop, Darwin systemd skip, macOS
  pip-user bin discovery, no-downgrade guard, ``exec ... mcp-bridge``);
- behavioral refusal of non-loopback ``VESMA_URL`` values before any token or
  python3 invocation;
- placement outside hub ``auto_train.py`` ``UPSTREAM_SURFACE_ROOTS``
  (``integrations/{skills,agents,instructions}``) so surface mirroring never
  collides with the connector shim, plus wheel inclusion via ``integrations``.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CONNECTOR_PATH = REPO_ROOT / "integrations" / "mcp" / "vesma-connector.sh"

#: Exact SHA-256 of vesmaro/agent-plugins v0.6.0 plugins/vesma/zcode/mcp/vesma-connector.sh
#: (git blob 5870df8ed46a44c41dc2316cba3dff65c6f73cfb).
HUB_V060_CONNECTOR_SHA256 = "5456c99cdbcbc6efce7c284825de8a660d1763943ea7b4c837d41465923b7924"

#: Upstream roots audited by hub tools/auto_train.py UPSTREAM_SURFACE_ROOTS.
HUB_DELTA_AUDIT_ROOTS = (
    "integrations/skills",
    "integrations/agents",
    "integrations/instructions",
)


def test_connector_exists_executable_lf_only_and_valid_bash() -> None:
    """Canonical file exists with mode 0755, LF line endings, and clean bash -n."""
    assert CONNECTOR_PATH.is_file(), f"missing canonical connector: {CONNECTOR_PATH}"
    mode = stat.S_IMODE(CONNECTOR_PATH.stat().st_mode)
    assert mode == 0o755, f"expected mode 0755 on {CONNECTOR_PATH.name}, got {oct(mode)}"

    raw = CONNECTOR_PATH.read_bytes()
    assert b"\r" not in raw, f"{CONNECTOR_PATH.name} must be LF-only (found CR bytes)"
    assert raw.endswith(b"\n"), f"{CONNECTOR_PATH.name} must end with a trailing newline"

    proc = subprocess.run(
        ["bash", "-n", str(CONNECTOR_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"bash -n failed: {proc.stderr}"


def test_connector_byte_parity_with_hub_v060() -> None:
    """Upstream copy matches hub v0.6.0 vesma-connector.sh byte-for-byte."""
    digest = hashlib.sha256(CONNECTOR_PATH.read_bytes()).hexdigest()
    assert digest == HUB_V060_CONNECTOR_SHA256, (
        f"vesma-connector.sh sha256 drifted from hub v0.6.0 parity: "
        f"got {digest}, expected {HUB_V060_CONNECTOR_SHA256}"
    )


def test_connector_hardening_invariants_present() -> None:
    """Every cross-platform and security hardening invariant is present in order."""
    text = CONNECTOR_PATH.read_text(encoding="utf-8")

    # Pure-bash C2 loopback guard runs BEFORE python3 check.
    loopback_marker = "127.0.0.1|localhost|::1)"
    non_loopback_msg = "refusing non-loopback VESMA_URL"
    py3_guard = "command -v python3"
    assert loopback_marker in text
    assert non_loopback_msg in text
    assert py3_guard in text
    assert text.index(loopback_marker) < text.index(py3_guard), (
        "pure-bash C2 loopback guard must execute before python3 presence check"
    )

    # macOS pip-user bin discovery.
    assert "$HOME/Library/Python/" in text

    # 6h TTL self-update cache without downgrades.
    assert ".connector-selfupdate.stamp" in text
    assert "-mmin +360" in text
    assert "TTL 6h" in text
    assert "older()" in text
    assert "no downgrade" in text

    # Darwin systemd skip with macOS operator hint.
    assert '[ "$_OS" = "Darwin" ]' in text
    assert "macOS: skipping service bootstrap (no systemd)" in text

    # Bounded 15s readiness wait loop (0.5s poll interval).
    assert "_deadline=$(( $(date +%s) + 15 ))" in text
    assert "sleep 0.5" in text

    # Final stdio<->HTTP bridge handoff via exec.
    assert 'exec "$CLI_BIN" mcp-bridge' in text


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://10.0.0.1:8789/mcp/",
        "https://example.com/mcp/",
        "http://192.168.1.42/mcp/",
    ],
)
def test_connector_refuses_non_loopback_url_before_python3(bad_url: str, tmp_path: Path) -> None:
    """Behavioral C2 guard: off-box URLs fail with exit 2 even without python3."""
    bash_bin = shutil.which("bash") or "/bin/bash"
    tr_bin = shutil.which("tr")
    assert tr_bin is not None, "tr binary required for pure-bash C2 host normalization"

    # Build a PATH directory containing ONLY `tr` (no `python3`) to prove the
    # pure-bash C2 guard rejects off-box URLs before `command -v python3`.
    no_py_bin = tmp_path / "bin-no-python"
    no_py_bin.mkdir()
    (no_py_bin / "tr").symlink_to(tr_bin)

    env_no_py = {
        "PATH": str(no_py_bin),
        "HOME": str(tmp_path),
        "VESMA_URL": bad_url,
    }
    proc_no_py = subprocess.run(
        [bash_bin, str(CONNECTOR_PATH)],
        env=env_no_py,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc_no_py.returncode == 2, f"expected exit 2 for {bad_url}, got {proc_no_py.returncode}"
    assert "refusing non-loopback VESMA_URL" in proc_no_py.stderr
    assert "python3 not found" not in proc_no_py.stderr


def test_connector_outside_hub_delta_audit_surfaces_and_in_wheel() -> None:
    """Connector stays outside hub UPSTREAM_SURFACE_ROOTS and ships in the wheel."""
    rel = CONNECTOR_PATH.relative_to(REPO_ROOT).as_posix()
    for root in HUB_DELTA_AUDIT_ROOTS:
        assert not rel.startswith(f"{root}/"), (
            f"{rel} collides with hub delta_audit surface root {root!r}"
        )

    # Presets doc references the canonical upstream connector path.
    presets = (REPO_ROOT / "integrations" / "mcp-presets.md").read_text(encoding="utf-8")
    assert "integrations/mcp/vesma-connector.sh" in presets

    # Wheel force-include ships integrations/ -> vesma/integrations/.
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force_include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force_include.get("integrations") == "vesma/integrations"
    assert os.access(CONNECTOR_PATH, os.X_OK)
