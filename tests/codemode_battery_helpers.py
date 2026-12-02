"""Shared battery helpers — bridge factory + event fetch (test-local).

Deliberately a test-module (not part of the package): these wire the
PRODUCTION bridge with battery-specific dispatchers and a temporary
sidecar. Nothing here loosens the production enforcement — the caps,
allowlist, scan and journal behavior under test is the shipped code.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from vesma.codemode_bridge import BridgeCaps, CodeModeBridge
from vesma.codemode_sandbox import DENO_298_SHA256, SandboxLaunch


def make_battery_bridge(
    runtime: Path,
    tmp_path: Path,
    *,
    dispatch: Any,
    scanner: Any = None,
    store: Any = None,
    caps: dict[str, float | int] | None = None,
    launch: SandboxLaunch | None = None,
    v8_max_old_space_mb: int = 256,
) -> CodeModeBridge:
    """A production bridge wired for ONE battery case (throwaway tmp)."""
    resolved = launch or SandboxLaunch(
        runtime_path=runtime,
        expected_sha256=DENO_298_SHA256,
        v8_max_old_space_mb=v8_max_old_space_mb,
    )
    cap_values = {
        "wall_time_sec": 20.0,
        "per_call_timeout_sec": 5.0,
        "max_steps": 200,
        "max_output_chars": 1_048_576,
    }
    cap_values.update(caps or {})
    return CodeModeBridge(
        caps=BridgeCaps(
            wall_time_sec=float(cap_values["wall_time_sec"]),
            per_call_timeout_sec=float(cap_values["per_call_timeout_sec"]),
            max_steps=int(cap_values["max_steps"]),
            max_output_chars=int(cap_values["max_output_chars"]),
        ),
        launch=resolved,
        dispatch=dispatch,
        events=store.record_codemode_event if store is not None else None,
        verbs=None,
        scanner=scanner,
        scratch_base=tmp_path,
    )


def _fetch_codemode_events(db: Path) -> list[tuple[Any, ...]]:
    """All (kind, run_id, verb, output_chars) rows of the case sidecar."""
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT kind, run_id, verb, output_chars_post_cap FROM codemode_events"
        ).fetchall()
    finally:
        conn.close()
