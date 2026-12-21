"""The per-agent execution-stage policy (task:codemode enablement slice).

The policy seam under ``vesma_code`` (A-8 (b); owner directive
2026-12-03 — enablement on live traffic, the A/B prep-reg stage
cancelled): the stage executes ONLY for an agent whose W3 request
identity (``vesma.mcp_namespace.current_agent``) is listed in
``codemode.enabled_agents`` while the master switch
``codemode.execution_stage`` is ``"on"`` and the plane flag
``codemode.enabled`` is true. The acceptance matrix:

* ``enabled=False``                      → fallback (codemode_disabled);
* stage ``off`` (listed or not)          → fallback (execution_stage_off);
* stage ``on``, agent listed             → the EXECUTION branch runs;
* stage ``on``, agent NOT listed         → fallback (fail-closed);
* stage ``on``, identity absent/unknown  → fallback (fail-closed);
* the kill switch governs the bridge AFTER the policy — enabling the
  policy never bypasses a tripped switch.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import ValidationError

from vesma.mcp_namespace import (
    McpIdentity,
    reset_request_identity,
    set_request_identity,
)

# ── shared harness ────────────────────────────────────────────────────────────


@contextmanager
def as_agent(agent: str | None) -> Iterator[str | None]:
    """Publish the W3 request identity for the block (gate twin).

    The production source of the identity is the ``/mcp`` gate
    (``api/mcp_endpoint.py``); tests publish it directly through the
    same contextvar pair the gate uses.
    """
    token = None
    if agent is not None:
        token = set_request_identity(McpIdentity(agent_id=agent, jti="stage-policy-test"))
    try:
        yield agent
    finally:
        if token is not None:
            reset_request_identity(token)


class _PolicySettings:
    """Just enough Settings for the handler seam (the policy matrix).

    Mirrors the config defaults the bridge wiring reads — the handler
    builds the bridge before the policy branch decides.
    """

    class _Cfg:
        enabled = True
        execution_stage = "off"
        enabled_agents: ClassVar[list[str]] = []
        sandbox_deno_path = ""
        sandbox_deno_sha256 = "0" * 64
        wall_time_sec = 30
        per_call_timeout_sec = 10
        max_steps = 200
        v8_max_old_space_mb = 256
        cache_ttl_sec = 120
        cache_max_entries = 256
        max_batch_ops = 50
        m6_zombie_max_per_window = 10
        m6_cap_overrun_max_per_window = 20
        m6_window_sec = 300

    class _Hooks:
        max_output_chars = 1_048_576

    def __init__(
        self,
        *,
        enabled: bool = True,
        stage: str = "off",
        agents: list[str] | None = None,
    ) -> None:
        self.codemode = self._Cfg()
        self.codemode.enabled = enabled
        self.codemode.execution_stage = stage
        self.codemode.enabled_agents = list(agents or [])
        self.hooks = self._Hooks()


class _EventRecorder:
    """A MetricsStore.record_codemode_event twin that remembers rows."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> int:
        self.rows.append(kwargs)
        return len(self.rows)

    def kinds(self) -> list[str]:
        return [row.get("kind", "") for row in self.rows]


class _RunStub:
    """Replaces the bridge run paths — records whether they were REACHED."""

    def __init__(self) -> None:
        self.run_calls: list[str] = []
        self.batch_calls: list[list[Any]] = []

    async def run(self, code: str, *, wall_time_sec: float | None = None) -> Any:
        from vesma.codemode import ok_run
        from vesma.codemode_bridge import RunOutcome

        self.run_calls.append(code)
        return RunOutcome(envelope=ok_run("stub-run-id", "stubbed"), output={"stub": True})

    async def run_batch(self, operations: Any, *, wall_time_sec: float | None = None) -> Any:
        from vesma.codemode import ok_run
        from vesma.codemode_bridge import BatchOpResult, BatchOutcome

        self.batch_calls.append(list(operations))
        return BatchOutcome(
            envelope=ok_run("stub-batch-id", "stubbed"),
            results=[BatchOpResult(verb="vesma_stats", ok=True, value={"ok": 1})],
            summary={"total": 1, "ok": 1, "failed": 0, "cached": 0},
        )


class _Seam:
    """The wired handler seam: manager mock + journal recorder + stub."""

    def __init__(self, recorder: _EventRecorder, stub: _RunStub) -> None:
        self.recorder = recorder
        self.stub = stub


@pytest.fixture
def seam_factory(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Wire the handler seam for ONE settings variant (fresh bridge).

    ``stub=True`` replaces the bridge run paths with the recorder stub
    (the matrix: did the policy admit the call into the EXECUTION
    branch?); ``stub=False`` keeps the REAL bridge so the preflight
    order (kill switch BEFORE the launch check) is under test.
    """

    def _make(settings: _PolicySettings, *, stub: bool = True) -> _Seam:
        from unittest.mock import MagicMock

        from vesma.mcp_server import _get_codemode_bridge

        mgr = MagicMock()
        mgr.settings = settings
        recorder = _EventRecorder()
        mgr.record_codemode_event = recorder
        monkeypatch.setattr("vesma.mcp_server.get_manager", lambda: mgr)
        # Force a fresh bridge per seam (the module cache is keyed by
        # id(mgr); MagicMock ids may recycle across tests).
        monkeypatch.setattr("vesma.mcp_server._CODEMODE_BRIDGE", None)
        bridge = _get_codemode_bridge()
        run_stub = _RunStub()
        if stub:
            monkeypatch.setattr(bridge, "run", run_stub.run)
            monkeypatch.setattr(bridge, "run_batch", run_stub.run_batch)
        return _Seam(recorder, run_stub)

    return _make


async def _call_code(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    from vesma.mcp_server import call_tool

    result = await call_tool("vesma_code", arguments or {"code": "return 1"})
    return json.loads(result[0].text)


# ── the acceptance matrix ─────────────────────────────────────────────────────


class TestPolicyMatrix:
    async def test_off_listed_agent_falls_back(self, seam_factory: Any) -> None:
        seam = seam_factory(_PolicySettings(stage="off", agents=["zcode"]))
        with as_agent("zcode"):
            envelope = await _call_code()
        assert envelope["status"] == "error"
        assert envelope["reason"] == "sandbox_missing"
        assert envelope["detail"] == "execution_stage_off"
        assert envelope["run_id"]
        assert set(envelope) == {"status", "reason", "run_id", "detail"}
        assert seam.stub.run_calls == []
        # the cheap fallback journal row survives the policy rewrite
        assert seam.recorder.kinds() == ["fallback"]
        assert seam.recorder.rows[0]["meta"] == {"reason": "sandbox_missing"}

    async def test_off_unlisted_agent_falls_back(self, seam_factory: Any) -> None:
        seam = seam_factory(_PolicySettings(stage="off", agents=[]))
        with as_agent("some-other-agent"):
            envelope = await _call_code()
        assert envelope["detail"] == "execution_stage_off"
        assert seam.stub.run_calls == []

    async def test_on_listed_agent_executes(self, seam_factory: Any) -> None:
        seam = seam_factory(_PolicySettings(stage="on", agents=["zcode"]))
        with as_agent("zcode"):
            envelope = await _call_code({"code": "return {answer: 6 * 7}"})
        assert envelope["status"] == "ok"
        assert envelope["run_id"] == "stub-run-id"
        assert envelope["output"] == {"stub": True}
        assert seam.stub.run_calls == ["return {answer: 6 * 7}"]
        # an executed call writes NO fallback row
        assert seam.recorder.kinds() == []

    async def test_on_unlisted_agent_falls_back(self, seam_factory: Any) -> None:
        seam = seam_factory(_PolicySettings(stage="on", agents=["zcode"]))
        with as_agent("another-agent"):
            envelope = await _call_code()
        assert envelope["detail"] == "execution_stage_off"
        assert seam.stub.run_calls == []
        assert seam.recorder.kinds() == ["fallback"]

    async def test_identity_absent_fails_closed(self, seam_factory: Any) -> None:
        """The identity-less planes (stdio/CLI/REST) NEVER execute —
        the policy gate is fail-closed on an unknown/absent agent even
        when the config would admit the (nonexistent) caller."""
        seam = seam_factory(_PolicySettings(stage="on", agents=["zcode"]))
        envelope = await _call_code()
        assert envelope["detail"] == "execution_stage_off"
        assert seam.stub.run_calls == []

    async def test_disabled_flag_beats_policy(self, seam_factory: Any) -> None:
        """``enabled=False`` is the plane kill switch — it governs the
        policy, not the other way round (even on + listed refuses)."""
        seam = seam_factory(_PolicySettings(enabled=False, stage="on", agents=["zcode"]))
        with as_agent("zcode"):
            envelope = await _call_code()
        assert envelope["detail"] == "codemode_disabled"
        assert seam.stub.run_calls == []

    async def test_batch_path_runs_for_permitted_agent(self, seam_factory: Any) -> None:
        seam = seam_factory(_PolicySettings(stage="on", agents=["zcode"]))
        with as_agent("zcode"):
            envelope = await _call_code({"operations": [{"verb": "vesma_stats", "args": {}}]})
        assert envelope["status"] == "ok"
        assert envelope["run_id"] == "stub-batch-id"
        assert envelope["summary"] == {"total": 1, "ok": 1, "failed": 0, "cached": 0}
        assert len(seam.stub.batch_calls) == 1

    async def test_batch_refused_for_unlisted_agent(self, seam_factory: Any) -> None:
        seam = seam_factory(_PolicySettings(stage="on", agents=["zcode"]))
        with as_agent("another-agent"):
            envelope = await _call_code({"operations": [{"verb": "vesma_stats", "args": {}}]})
        assert envelope["detail"] == "execution_stage_off"
        assert seam.stub.batch_calls == []

    async def test_missing_code_is_protocol_error_for_permitted_agent(
        self, seam_factory: Any
    ) -> None:
        seam = seam_factory(_PolicySettings(stage="on", agents=["zcode"]))
        with as_agent("zcode"):
            envelope = await _call_code({"code": "   "})
        assert envelope["reason"] == "protocol_error"
        assert envelope["detail"] == "missing_code"
        assert seam.stub.run_calls == []

    async def test_empty_call_is_protocol_error_for_permitted_agent(
        self, seam_factory: Any
    ) -> None:
        """Neither code nor operations — schema-VALID since board 76ec02b3
        (no top-level required: the client SENDS it) — still fails closed
        at the handler with the structured protocol_error envelope; the
        sandbox is never entered. Direct ``call_tool`` (NOT the
        ``_call_code`` helper, whose ``or``-default would replace the
        falsy empty args)."""
        seam = seam_factory(_PolicySettings(stage="on", agents=["zcode"]))
        from vesma.mcp_server import call_tool

        with as_agent("zcode"):
            result = await call_tool("vesma_code", {})
        envelope = json.loads(result[0].text)
        assert envelope["reason"] == "protocol_error"
        assert envelope["detail"] == "missing_code"
        assert seam.stub.run_calls == []
        assert seam.stub.batch_calls == []


class TestKillSwitchIndependence:
    async def test_tripped_switch_beats_policy(self, seam_factory: Any) -> None:
        """Policy permission does NOT bypass the latch: a tripped kill
        switch still refuses the admitted agent (and the refusal is the
        kill_switch envelope, not the sandbox_missing fallback). The
        REAL bridge runs here (no stub) — the preflight refuses BEFORE
        any launch check, so the no-runtime bridge still proves the
        order: policy admit → kill-switch refusal."""
        seam = seam_factory(_PolicySettings(stage="on", agents=["zcode"]), stub=False)
        from vesma.mcp_server import _get_codemode_bridge

        bridge = _get_codemode_bridge()
        bridge.kill_switch.trip("egress_attempt")
        with as_agent("zcode"):
            envelope = await _call_code()
        assert envelope["status"] == "error"
        assert envelope["reason"] == "kill_switch"
        assert envelope["detail"] == "switch_tripped_earlier"
        assert envelope["run_id"]
        # the latch trips directly here (no bridge _trip path), so the
        # only assertion that matters: NO policy-fallback row — the
        # admitted call was refused by the switch, not by the policy
        assert "fallback" not in seam.recorder.kinds()


# ── live execution on the real sandbox (battery-fixture runtime) ──────────────


class TestLiveExecution:
    async def test_permitted_agent_executes_real_sandbox(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        codemode_runtime: Path,
    ) -> None:
        """End-to-end through the policy: identity → allowlist → master
        switch → REAL bridge → bwrap+deno child → ok envelope + output."""
        from vesma.config import Settings
        from vesma.manager import MemoryManager
        from vesma.mcp_server import call_tool

        settings = Settings(
            **{
                "vesma": {
                    "vault_path": str(tmp_path / "vault"),
                    "data_dir": str(tmp_path / "data"),
                    "db_name": "test.db",
                },
                "scanner": {"enabled": False},
                "codemode": {
                    "execution_stage": "on",
                    "enabled_agents": ["policy-live"],
                    "sandbox_deno_path": str(codemode_runtime),
                },
            }
        )
        settings.resolve_paths()
        mgr = MemoryManager(settings)
        monkeypatch.setattr("vesma.mcp_server.get_manager", lambda: mgr)
        monkeypatch.setattr("vesma.mcp_server._CODEMODE_BRIDGE", None)

        with as_agent("policy-live"):
            result = await call_tool("vesma_code", {"code": "return {answer: 6 * 7}"})
        envelope = json.loads(result[0].text)
        assert envelope["status"] == "ok", envelope
        assert envelope["reason"] is None
        assert envelope["output"] == {"answer": 42}
        # the same admission path under a foreign identity refuses:
        monkeypatch.setattr("vesma.mcp_server._CODEMODE_BRIDGE", None)
        with as_agent("not-on-the-list"):
            result = await call_tool("vesma_code", {"code": "return 1"})
        envelope = json.loads(result[0].text)
        assert envelope["status"] == "error"
        assert envelope["detail"] == "execution_stage_off"


# ── config boundary: the literal and the allowlist load fail-closed ───────────


class TestConfigValidation:
    def _load(self, codemode: dict[str, Any]) -> Any:
        from vesma.config import Settings

        return Settings(
            **{
                "vesma": {
                    "vault_path": "/tmp/stage-policy-test-vault",
                    "data_dir": "/tmp/stage-policy-test-data",
                    "db_name": "test.db",
                },
                "codemode": codemode,
            }
        )

    def test_defaults_are_off_with_empty_allowlist(self) -> None:
        cfg = self._load({}).codemode
        assert cfg.execution_stage == "off"
        assert cfg.enabled_agents == []

    def test_on_with_allowlist_loads(self) -> None:
        cfg = self._load({"execution_stage": "on", "enabled_agents": ["zcode"]}).codemode
        assert cfg.execution_stage == "on"
        assert cfg.enabled_agents == ["zcode"]

    def test_bogus_stage_value_refused(self) -> None:
        with pytest.raises(ValidationError):
            self._load({"execution_stage": "maybe"})

    @pytest.mark.parametrize("bad", [[""], [" spaced "], ["inner space"], ["a", "a"]])
    def test_dirty_allowlist_entries_refused(self, bad: list[str]) -> None:
        with pytest.raises(ValidationError):
            self._load({"enabled_agents": bad})
