"""Lifecycle hooks (mnemos #125, Wave 3) — module, MCP surface, REST surface.

Pinned here:

* ``pre_llm_call`` — thin wrapper over ``assemble_context`` with the
  caller identity threaded and ``context_hint`` as the EXPLICIT recall
  query (``stats.recall.query_source == "explicit"``); the ADR-0018
  entry invariant runs inside the assemble pipeline, not in the hook.
* ``on_session_start`` — thin wrapper over ``recall_context``; this
  channel owns the issuance scan of the echoed checkpoints (mirroring
  ``vesma_recall_context``); refuse mode drops the checkpoint.
* ``post_tool_call`` — the autocompression entry point: default OFF,
  per-call ``auto_compress`` and the ``hooks.auto_compress`` knob both
  enable it; N2 MANDATE — the compress call ALWAYS threads
  ``(agent, session)`` onto the cache row (issuer ledger verified).
* The grouped ``vesma_hooks`` MCP tool (action:enum, #97 pattern) and
  the parametric REST ``POST /hooks/{action}`` route — both over the
  shared ``dispatch_hook``.

All secrets below are obviously fake EXAMPLE-style values built from
the detector's own pattern catalogue; real credentials never appear.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import vesma.mcp_server as mcp_mod
from vesma.api import main as api_main
from vesma.api.main import app, lifespan
from vesma.config import Settings
from vesma.hooks import HOOK_ACTIONS, dispatch_hook
from vesma.manager import MemoryManager
from vesma.mcp_server import _dispatch
from vesma.models import (
    MemoryCreate,
    MemorySource,
    MemoryStatus,
    MemoryType,
    MemoryUpdate,
)

FAKE_AWS_KEY = "AKIAEXAMPLEABCDEFGH1"

PROJECT = "hooks-proj"
AGENT = "hooks-agent"
SESSION = "hooks-session"


def _rmtree_tolerant(path: Path) -> None:
    """rmtree with a bounded retry — the teardown tolerance belt.

    A late BACKGROUND writer may create a store file WHILE the deletion
    is in flight (Errno 39, «Directory not empty»), making the deletion
    fail. The known producer in this suite is the ADR-0053 B1.2
    abandoned compress: a timeboxed-out compress MAY still land in the
    background (the accepted fail-open window, hooks.py), so its cache
    row can race the fixture's ``TemporaryDirectory`` cleanup on a slow
    runner. Retry a few times instead of masking the failure: a
    persistent OSError after the retries is a REAL leak and still
    fails loudly.
    """
    for attempt in range(5):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if attempt == 4:
                raise
            time.sleep(0.2)


def _settings(
    tmp: Path,
    *,
    hooks_auto_compress: bool = False,
    hooks_max_output_chars: int | None = None,
    **ccr: Any,
) -> Settings:
    # The no-gain guard knobs are disabled here: this suite pins the
    # PRE-B1.5 post_tool_call contracts (B1.5 pins its own legs and
    # defaults in tests/test_codemode_b15_no_gain.py).
    hooks: dict[str, Any] = {
        "auto_compress": hooks_auto_compress,
        "min_output_chars": 0,
        "min_reduction_pct": 0.0,
    }
    if hooks_max_output_chars is not None:
        hooks["max_output_chars"] = hooks_max_output_chars
    settings = Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        ccr={"min_size_chars": 100, **ccr},  # type: ignore[arg-type]
        hooks=hooks,  # type: ignore[arg-type]
        # PG-0.5: the hook now emits an auto-index hint; the hooks suite
        # tests hook contracts, not the graph — and the hint would otherwise
        # auto-register the TEST RUNNER's cwd (the mnemos repo itself, a
        # marker repo) and background-index it into the throwaway data dir.
        code_graph={"enabled": True, "auto_index": False},
    )
    settings.resolve_paths()
    return settings


@pytest.fixture
def manager() -> Iterator[MemoryManager]:
    tmpdir = tempfile.mkdtemp()
    try:
        mgr = MemoryManager(_settings(Path(tmpdir)))
        yield mgr
        mgr.close()
    finally:
        _rmtree_tolerant(Path(tmpdir))


@pytest.fixture
def auto_manager() -> Iterator[MemoryManager]:
    """Manager with the ``hooks.auto_compress`` knob ON (automation deployment).

    The compression-automation pair is mandatory since nhi-3 secure
    defaults: the knob requires ``ccr.validate_markers=true`` in the SAME
    config (pinned by tests/test_config.py), so the fixture carries the
    strict gate too. The ADR-0053 compression timebox is raised at the
    CONFIG level (10 s) — the knob test must measure the knob's
    semantics, not the runner's speed: on a cold CI runner the first
    compress legitimately exceeded the 300 ms default and the timebox
    skip (a correct behavior) flipped the assertion (CI finding
    2026-12-22; the timebox itself is pinned deterministically by
    ``test_over_budget_deadline_skips_loudly`` with an explicit tiny
    deadline, never by env speed).
    """
    tmpdir = tempfile.mkdtemp()
    try:
        settings = _settings(Path(tmpdir), hooks_auto_compress=True, validate_markers=True)
        settings.hooks.post_tool_call_deadline_ms = 10_000
        mgr = MemoryManager(settings)
        yield mgr
        mgr.close()
    finally:
        _rmtree_tolerant(Path(tmpdir))


@pytest.fixture
def tight_manager() -> Iterator[MemoryManager]:
    """Manager with a 1-row/min ledger budget (the session_start anti-spam legs)."""
    tmpdir = tempfile.mkdtemp()
    try:
        settings = _settings(Path(tmpdir))
        settings.session_ledger.writes_per_minute_per_session = 1
        settings.session_ledger.writes_per_minute_per_project = 2
        mgr = MemoryManager(settings)
        yield mgr
        mgr.close()
    finally:
        _rmtree_tolerant(Path(tmpdir))


def _add_published(mgr: MemoryManager, content: str) -> str:
    data = MemoryCreate(
        content=content,
        tags=[f"project:{PROJECT}", f"agent:{AGENT}", "mnemos:learning"],
        source=MemorySource.MCP,
        status=MemoryStatus.PUBLISHED,
    )
    return str(mgr.add(data, project=PROJECT, agent=AGENT).id)


# ── pre_llm_call ──────────────────────────────────────────────────────────────


class TestPreLlmCall:
    def test_returns_assemble_result_with_hook_envelope(self, manager: MemoryManager) -> None:
        _add_published(manager, "pre call body mentioning quokka-hook token")
        result = dispatch_hook(
            manager,
            action="pre_llm_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
        )

        assert result["hook"] == "pre_llm_call"
        assert result["session"] == SESSION
        assert result["mode"] == "sync", "hook delivery is pinned to sync"
        assert "text" in result and "blocks" in result
        assert "injection" in result
        # Entry invariant inside the pipeline: every injected block is
        # provenance-wrapped.
        for block in result["blocks"]:
            assert block["provenance"].startswith("[mnemos:")

    def test_context_hint_is_the_explicit_recall_query(self, manager: MemoryManager) -> None:
        _add_published(manager, "deployment note about quokka-hint rotation")
        result = dispatch_hook(
            manager,
            action="pre_llm_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            context_hint="quokka-hint",
        )

        assert result["stats"]["recall"]["query"] == "quokka-hint"
        assert result["stats"]["recall"]["query_source"] == "explicit"

    def test_identity_required(self, manager: MemoryManager) -> None:
        with pytest.raises(ValueError, match="agent is required"):
            dispatch_hook(
                manager,
                action="pre_llm_call",
                session=SESSION,
                project=PROJECT,
                agent="  ",
            )

    def test_blank_context_hint_rejected(self, manager: MemoryManager) -> None:
        with pytest.raises(ValueError, match="context_hint"):
            dispatch_hook(
                manager,
                action="pre_llm_call",
                session=SESSION,
                project=PROJECT,
                agent=AGENT,
                context_hint="   ",
            )


# ── on_session_start ─────────────────────────────────────────────────────────


class TestOnSessionStart:
    def _checkpoint(self, mgr: MemoryManager, content: str) -> str:
        data = MemoryCreate(
            content=content,
            tags=[f"project:{PROJECT}", f"agent:{AGENT}", "mnemos:checkpoint"],
            source=MemorySource.MCP,
            memory_type=MemoryType.SESSION_CONTEXT,
            status=MemoryStatus.PUBLISHED,
        )
        return str(mgr.add(data, project=PROJECT, agent=AGENT).id)

    def test_recalls_and_scans_checkpoints(self, manager: MemoryManager) -> None:
        self._checkpoint(manager, "# checkpoint goals quokka-boot start")
        result = dispatch_hook(
            manager,
            action="on_session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
        )

        assert result["hook"] == "on_session_start"
        assert result["checkpoints"], "checkpoint must be recalled"
        item = result["checkpoints"][0]
        assert "quokka-boot" in item["content"]
        assert item["redactions"] == 0
        assert result["redactions"] == 0
        # #456 shape policy: the pattern-name field is ABSENT on a clean
        # issuance (never an empty dict), same as every other surface.
        assert "redacted_patterns" not in result
        assert "redacted_patterns" not in item

    def test_secret_in_checkpoint_redacted_on_this_channel(self, manager: MemoryManager) -> None:
        self._checkpoint(manager, f"# checkpoint\napi key {FAKE_AWS_KEY} for the deploy")
        result = dispatch_hook(
            manager,
            action="on_session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
        )

        assert result["checkpoints"], "redact-and-issue keeps the checkpoint"
        content = result["checkpoints"][0]["content"]
        assert FAKE_AWS_KEY not in content
        assert "<REDACTED:aws-key>" in content
        assert result["redactions"] >= 1
        assert result["checkpoints"][0]["redacted_patterns"] == {"aws-key": 1}
        # #456: the TOP-LEVEL total carries the merged pattern names too.
        assert result["redacted_patterns"] == {"aws-key": 1}

    def test_no_checkpoints_is_empty_list(self, manager: MemoryManager) -> None:
        result = dispatch_hook(
            manager,
            action="on_session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
        )
        assert result["checkpoints"] == []

    def test_identity_required(self, manager: MemoryManager) -> None:
        with pytest.raises(ValueError, match="session is required"):
            dispatch_hook(
                manager,
                action="on_session_start",
                session="",
                project=PROJECT,
                agent=AGENT,
            )


# ── recall_context — archived checkpoint regression ──────────────────────────


class TestRecallContextArchivedFilter:
    """Archived checkpoints must not surface as fresh context.

    ``on_session_start`` is a thin wrapper over ``recall_context``, so this
    pins the manager-level invariant directly: the no-query freshness leg
    filters ARCHIVED after ``list_all`` and before the limit trim.
    """

    def _checkpoint(self, mgr: MemoryManager, content: str) -> str:
        data = MemoryCreate(
            content=content,
            tags=[f"project:{PROJECT}", f"agent:{AGENT}", "mnemos:checkpoint"],
            source=MemorySource.MCP,
            memory_type=MemoryType.SESSION_CONTEXT,
            status=MemoryStatus.PUBLISHED,
        )
        return str(mgr.add(data, project=PROJECT, agent=AGENT).id)

    def test_freshness_leg_skips_archived_checkpoint(self, manager: MemoryManager) -> None:
        active_a = self._checkpoint(manager, "# checkpoint active quokka-live goals")
        active_b = self._checkpoint(manager, "# checkpoint active quokka-second goals")
        archived = self._checkpoint(manager, "# checkpoint archived quokka-stale goals")
        manager.update(archived, MemoryUpdate(status=MemoryStatus.ARCHIVED))

        # No-query leg: freshness recall returns active checkpoints only.
        recalled_ids = [str(m.id) for m in manager.recall_context(project=PROJECT, limit=10)]
        assert active_a in recalled_ids
        assert active_b in recalled_ids
        assert archived not in recalled_ids

        # Search over the same project keeps the archived checkpoint hidden too.
        found_ids = [str(r.memory.id) for r in manager.search("quokka", project=PROJECT, limit=10)]
        assert archived not in found_ids


# ── post_tool_call ───────────────────────────────────────────────────────────


TOOL_OUTPUT = "build log quokka-tool start\n" + "\n".join(
    f"step {i} compiled module {i} ok" for i in range(60)
)


class TestPostToolCall:
    def _issuer_row(self, mgr: MemoryManager, marker_hash: str) -> dict[str, Any]:
        row = (
            mgr.sqlite._get_conn()
            .execute(
                "SELECT issuer_agent, issuer_session FROM ccr_cache WHERE hash=?",
                (marker_hash,),
            )
            .fetchone()
        )
        return dict(row) if row else {}

    def test_default_off_returns_noop_envelope(self, manager: MemoryManager) -> None:
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
        )

        assert result["auto_compress"] is False
        assert result["compressed"] is False
        assert "compressed_text" not in result
        cached = (
            manager.sqlite._get_conn()
            .execute("SELECT COUNT(*) AS n FROM ccr_cache")
            .fetchone()["n"]
        )
        assert cached == 0, "off hook must not write the cache"

    def test_per_call_auto_compress_threads_identity_n2(self, manager: MemoryManager) -> None:
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
            auto_compress=True,
            deadline_ms=10_000,
        )

        assert result["auto_compress"] is True
        assert result["compressed"] is True
        assert result["marker"].startswith("[compressed: ")
        assert result["compressed_text"].startswith(result["marker"])
        assert "substitute" in result["action"]
        # N2 MANDATE: the cache row carries the caller's issuer identity —
        # identity-less compress would mint an unverifiable NULL-issuer row.
        row = self._issuer_row(manager, result["ccr"]["hash"])
        assert row["issuer_agent"] == AGENT
        assert row["issuer_session"] == SESSION

    def test_config_knob_enables_without_per_call_arg(self, auto_manager: MemoryManager) -> None:
        result = dispatch_hook(
            auto_manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
        )

        assert result["auto_compress"] is True
        assert result["compressed"] is True

    def test_over_budget_deadline_skips_loudly(self, manager: MemoryManager) -> None:
        """The ADR-0053 B1.2 timebox pin — DETERMINISTIC (env-speed-free).

        An explicit 0.001 ms deadline cannot be met by any real
        compress, so the timeout skip fires on every runner: the raw
        passthrough carries the ``unscanned`` mark, the typed
        ``skip_reason='timeout'`` and NO content — the §Контролы B
        «молчаливый fail-open не акцептируем» contract. (The knob test
        above deliberately does NOT depend on this path: its deadline
        is a config-level 10 s so runner speed never flips it.)
        """
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
            auto_compress=True,
            deadline_ms=0.001,
        )
        assert result["compressed"] is False
        assert result["skip_reason"] == "timeout"
        assert result["unscanned"] is True
        assert "compressed_text" not in result

        # ADR-0053 B1.2: the ABANDONED compress MAY still land in the
        # background (the accepted fail-open window — the hook returns
        # while the worker thread keeps running). DRAIN it before the
        # fixture teardown: a background store write racing the tmp-dir
        # deletion is the Errno-39 teardown flake (CI py3.11 finding
        # 2026-12-23). The landing is a "may", not a "must" — no assert
        # on the row; the poll only keeps the worker from being active
        # during the fixture's rmtree (and terminates on its own once
        # the row lands or the compress errors out).
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            rows = (
                manager.sqlite._get_conn()
                .execute("SELECT COUNT(*) AS n FROM ccr_cache")
                .fetchone()["n"]
            )
            if rows:
                break
            time.sleep(0.05)

    def test_identity_required(self, manager: MemoryManager) -> None:
        with pytest.raises(ValueError, match="agent is required"):
            dispatch_hook(
                manager,
                action="post_tool_call",
                session=SESSION,
                project=PROJECT,
                agent=None,  # type: ignore[arg-type]
                tool_name="bash",
                output_text=TOOL_OUTPUT,
                auto_compress=True,
                deadline_ms=10_000,
            )

    def test_tool_name_required(self, manager: MemoryManager) -> None:
        with pytest.raises(ValueError, match="tool_name"):
            dispatch_hook(
                manager,
                action="post_tool_call",
                session=SESSION,
                project=PROJECT,
                agent=AGENT,
                tool_name=" ",
                output_text=TOOL_OUTPUT,
                auto_compress=True,
                deadline_ms=10_000,
            )

    def test_over_cap_output_skips_compression_not_scan(self, manager: MemoryManager) -> None:
        """F3 (W3 review), re-ratified by ADR-0053 §Контролы B п.2
        (challenge SE↔Sec): hooks.max_output_chars is a COMPRESSION cap —
        an oversized output_text skips the compression (nothing reaches
        ccr_store/FTS) but STILL takes the secret scan; the scanned text
        returns in the response and the call does NOT fail."""
        manager.settings.hooks.max_output_chars = 500
        oversized = TOOL_OUTPUT + "x" * 5_000

        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=oversized,
            auto_compress=True,
            deadline_ms=10_000,
        )
        assert result["compressed"] is False
        assert result["skip_reason"] == "over_cap"
        assert result["auto_compress"] is True
        # the output WAS scanned — the unscanned mark is deliberately absent
        assert "unscanned" not in result
        assert "refused" not in result
        # clean text: the scan echoes it unchanged
        assert result["output_text"] == oversized
        cached = (
            manager.sqlite._get_conn()
            .execute("SELECT COUNT(*) AS n FROM ccr_cache")
            .fetchone()["n"]
        )
        assert cached == 0, "over-cap output must never reach the cache/FTS"

        # The off-hook leg never consults the cap: compression is already
        # off, the ratified raw passthrough envelope applies.
        off = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=oversized,
        )
        assert off["skip_reason"] == "compress_off"
        assert off["unscanned"] is True

    def test_default_cap_allows_normal_output(self, manager: MemoryManager) -> None:
        """The default cap (1,048,576) does not trip on realistic output."""
        assert manager.settings.hooks.max_output_chars == 1_048_576
        result = dispatch_hook(
            manager,
            action="post_tool_call",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            tool_name="bash",
            output_text=TOOL_OUTPUT,
            auto_compress=True,
            deadline_ms=10_000,
        )
        assert result["compressed"] is True


# ── dispatch ─────────────────────────────────────────────────────────────────


class TestDispatch:
    def test_unknown_action(self, manager: MemoryManager) -> None:
        with pytest.raises(ValueError, match="unknown hook action"):
            dispatch_hook(
                manager,
                action="bogus",
                session=SESSION,
                project=PROJECT,
                agent=AGENT,
            )

    def test_post_tool_call_requires_payload_args(self, manager: MemoryManager) -> None:
        with pytest.raises(ValueError, match="tool_name' and 'output_text'"):
            dispatch_hook(
                manager,
                action="post_tool_call",
                session=SESSION,
                project=PROJECT,
                agent=AGENT,
            )


# ── MCP surface: vesma_hooks (grouped action:enum) ──────────────────────────


class TestMcpHooksTool:
    def _call(self, mgr: MemoryManager, args: dict[str, Any]) -> Any:
        monkeypatch_manager = mgr
        mcp_mod._manager = monkeypatch_manager
        try:
            return asyncio.new_event_loop().run_until_complete(_dispatch("vesma_hooks", args))
        finally:
            mcp_mod._manager = None

    def test_pre_llm_call(self, manager: MemoryManager) -> None:
        _add_published(manager, "mcp hook body quokka-mcp token")
        result = self._call(
            manager,
            {
                "action": "pre_llm_call",
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "context_hint": "quokka-mcp",
            },
        )
        assert result["hook"] == "pre_llm_call"
        assert result["stats"]["recall"]["query"] == "quokka-mcp"

    def test_unknown_action_is_clean_error(self, manager: MemoryManager) -> None:
        result = self._call(
            manager,
            {"action": "nope", "session": SESSION, "project": PROJECT, "agent": AGENT},
        )
        assert "error" in result
        assert result["error"] == (
            "action must be one of: pre_llm_call, on_session_start, session_start, post_tool_call"
        )

    def test_action_enum_matches_hook_actions(self, manager: MemoryManager) -> None:
        """Drift pin: the MCP tool schema enum is DERIVED from HOOK_ACTIONS."""
        tools = asyncio.new_event_loop().run_until_complete(mcp_mod.list_tools())
        hooks_tool = next(t for t in tools if t.name == "vesma_hooks")
        assert hooks_tool.input_schema["properties"]["action"]["enum"] == list(HOOK_ACTIONS)

    def test_missing_identity_is_clean_error(self, manager: MemoryManager) -> None:
        result = self._call(
            manager, {"action": "pre_llm_call", "session": SESSION, "project": PROJECT}
        )
        assert result == {"error": "agent is required and must be a non-empty string"}

    def test_auto_compress_string_not_coerced(self, manager: MemoryManager) -> None:
        result = self._call(
            manager,
            {
                "action": "post_tool_call",
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "tool_name": "bash",
                "output_text": TOOL_OUTPUT,
                "auto_compress": "true",
            },
        )
        assert result == {"error": "auto_compress must be a boolean when provided"}

    def test_post_tool_call_roundtrip(self, manager: MemoryManager) -> None:
        result = self._call(
            manager,
            {
                "action": "post_tool_call",
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "tool_name": "bash",
                "output_text": TOOL_OUTPUT,
                "auto_compress": True,
            },
        )
        assert result["compressed"] is True


# ── REST surface: POST /hooks/{action} ───────────────────────────────────────


class TestRestHooksRoute:
    @pytest.fixture
    def rest_client(self, manager: MemoryManager) -> Iterator[TestClient]:
        api_main._manager = manager
        test_app = FastAPI(title="Mnemos-Hooks-Test", version="0.1.0", lifespan=lifespan)
        for route in app.routes:
            test_app.routes.append(route)
        with TestClient(test_app) as tc:
            yield tc
        api_main._manager = None

    def test_on_session_start(self, rest_client: TestClient) -> None:
        resp = rest_client.post(
            "/hooks/on_session_start",
            json={"session": SESSION, "project": PROJECT, "agent": AGENT},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["hook"] == "on_session_start"
        assert body["checkpoints"] == []

    def test_unknown_action_is_404(self, rest_client: TestClient) -> None:
        resp = rest_client.post(
            "/hooks/bogus",
            json={"session": SESSION, "project": PROJECT, "agent": AGENT},
        )
        assert resp.status_code == 404
        assert "unknown hook action" in resp.json()["detail"]

    def test_missing_payload_args_is_422_hook_boundary(self, rest_client: TestClient) -> None:
        resp = rest_client.post(
            "/hooks/post_tool_call",
            json={"session": SESSION, "project": PROJECT, "agent": AGENT},
        )
        assert resp.status_code == 422
        assert "tool_name" in resp.json()["detail"]

    def test_over_cap_output_is_scanned_not_rejected(
        self, rest_client: TestClient, manager: MemoryManager
    ) -> None:
        """F3 re-ratified (ADR-0053 §Контролы B п.2): the cap no longer
        maps to 422 at the REST surface — the oversized payload is
        scanned and answered (compression skipped), nothing is written."""
        manager.settings.hooks.max_output_chars = 500
        resp = rest_client.post(
            "/hooks/post_tool_call",
            json={
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "tool_name": "bash",
                "output_text": TOOL_OUTPUT + "x" * 5_000,
                "auto_compress": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["skip_reason"] == "over_cap"
        assert body["compressed"] is False
        assert "unscanned" not in body
        cached = (
            manager.sqlite._get_conn()
            .execute("SELECT COUNT(*) AS n FROM ccr_cache")
            .fetchone()["n"]
        )
        assert cached == 0

    def test_pre_llm_call(self, rest_client: TestClient, manager: MemoryManager) -> None:
        _add_published(manager, "rest hook body quokka-rest token")
        resp = rest_client.post(
            "/hooks/pre_llm_call",
            json={
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "context_hint": "quokka-rest",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["hook"] == "pre_llm_call"
        assert resp.json()["stats"]["recall"]["query"] == "quokka-rest"


# ── session_start (R14.3 compact bridge — the SessionStart INGEST twin) ──────


EVENT_TS = "2026-12-22T00:00:00Z"


def _event(**overrides: Any) -> dict[str, Any]:
    """A canonical harness SessionStart envelope (probe verdict 854cb469 shape)."""
    event: dict[str, Any] = {
        "hook_event_name": "SessionStart",
        "source": "startup",
        "session_id": SESSION,
        "cwd": "/work/dir",
        "model": "GLM-Test",
        "timestamp": EVENT_TS,
    }
    event.update(overrides)
    return {key: value for key, value in event.items() if value is not None}


class TestSessionStartIngest:
    def test_startup_writes_anchor_seq0(self, manager: MemoryManager) -> None:
        result = dispatch_hook(
            manager,
            action="session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            event=_event(),
        )
        assert result["hook"] == "session_start"
        assert result["source"] == "startup"
        assert result["role"] == "anchor"
        assert result["ledger"]["stored"] == 1
        rows = manager.sqlite.ledger_rows(PROJECT, SESSION)
        assert len(rows) == 1
        envelope = rows[0].metadata["ledger"]
        assert envelope["role"] == "anchor"
        assert envelope["seq"] == 0
        assert envelope["session"] == SESSION
        # Canonical identity rendering — every enumerated field lands.
        content = rows[0].content
        assert "source=startup" in content
        assert f"session: {SESSION}" in content
        assert f"agent: {AGENT}" in content
        assert "cwd: /work/dir" in content
        assert "model: GLM-Test" in content
        assert f"timestamp: {EVENT_TS}" in content

    def test_refire_identical_startup_dedups(self, manager: MemoryManager) -> None:
        dispatch_hook(
            manager,
            action="session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            event=_event(),
        )
        again = dispatch_hook(
            manager,
            action="session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            event=_event(),
        )
        assert again["ledger"]["deduplicated"] == 1
        assert len(manager.sqlite.ledger_rows(PROJECT, SESSION)) == 1

    def test_conflicting_startup_anchor_is_refused(self, manager: MemoryManager) -> None:
        dispatch_hook(
            manager,
            action="session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            event=_event(),
        )
        with pytest.raises(ValueError, match="anchor already exists"):
            dispatch_hook(
                manager,
                action="session_start",
                session=SESSION,
                project=PROJECT,
                agent=AGENT,
                event=_event(cwd="/somewhere/else"),
            )

    def test_resume_and_compact_append_diffs(self, manager: MemoryManager) -> None:
        resumed = dispatch_hook(
            manager,
            action="session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            event=_event(source="resume"),
        )
        assert resumed["role"] == "diff"
        assert resumed["priority"] == "normal"
        compact = dispatch_hook(
            manager,
            action="session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            event=_event(source="compact"),
        )
        assert compact["role"] == "diff"
        assert compact["priority"] == "compact"
        rows = manager.sqlite.ledger_rows(PROJECT, SESSION)
        assert len(rows) == 2
        envelopes = [row.metadata["ledger"] for row in rows]
        assert all(envelope["role"] == "diff" for envelope in envelopes)
        assert any(envelope.get("priority") == "compact" for envelope in envelopes)
        assert any("source=compact" in row.content for row in rows)

    def test_transcript_path_is_never_persisted(self, manager: MemoryManager) -> None:
        """Pin (writer-probe verdict 854cb469): the ephemeral transcript
        path must never reach the ledger bytes, whatever its value."""
        result = dispatch_hook(
            manager,
            action="session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            event={**_event(), "transcript_path": "/tmp/ephemeral/transcript.jsonl"},
        )
        assert result["ledger"]["stored"] == 1
        content = manager.sqlite.ledger_rows(PROJECT, SESSION)[0].content
        assert "transcript" not in content
        assert "/tmp/ephemeral" not in content

    def test_fail_closed_validation(self, manager: MemoryManager) -> None:
        bad_events = [
            _event(source="resumed"),  # unknown source
            _event(source=""),  # empty source
            _event(session_id="sess-other"),  # cross-identity session
            _event(timestamp="not-a-date"),  # non-ISO timestamp
            _event(hook_event_name="PreCompact"),  # wrong event name
            _event(cwd=""),  # empty cwd
            {},  # empty envelope
        ]
        for bad in bad_events:
            with pytest.raises(ValueError):
                dispatch_hook(
                    manager,
                    action="session_start",
                    session=SESSION,
                    project=PROJECT,
                    agent=AGENT,
                    event=bad,
                )
        assert manager.sqlite.ledger_rows(PROJECT, SESSION) == []

    def test_event_payload_required(self, manager: MemoryManager) -> None:
        with pytest.raises(ValueError, match="event payload is required"):
            dispatch_hook(
                manager,
                action="session_start",
                session=SESSION,
                project=PROJECT,
                agent=AGENT,
                event=None,
            )

    def test_identity_required(self, manager: MemoryManager) -> None:
        with pytest.raises(ValueError, match="session is required"):
            dispatch_hook(
                manager,
                action="session_start",
                session="",
                project=PROJECT,
                agent=AGENT,
                event=_event(),
            )

    def test_rate_limit_is_backpressure_not_validation(self, tight_manager: MemoryManager) -> None:
        dispatch_hook(
            tight_manager,
            action="session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            event=_event(),  # the anchor row consumes the 1/min budget
        )
        from vesma.session_ledger import LedgerRateLimitError

        with pytest.raises(LedgerRateLimitError):
            dispatch_hook(
                tight_manager,
                action="session_start",
                session=SESSION,
                project=PROJECT,
                agent=AGENT,
                event=_event(source="resume"),  # the 2nd row/min refuses
            )

    def test_compact_class_survives_exhausted_normal_budget(
        self, tight_manager: MemoryManager
    ) -> None:
        """The anti-deadlock contract: a compact-sourced event flushes
        under the PRIORITY class even when the normal buckets are out."""
        dispatch_hook(
            tight_manager,
            action="session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            event=_event(),  # anchor: normal class
        )
        compact = dispatch_hook(
            tight_manager,
            action="session_start",
            session=SESSION,
            project=PROJECT,
            agent=AGENT,
            event=_event(source="compact"),  # priority class
        )
        assert compact["ledger"]["stored"] == 1

    def test_ledger_disabled_refuses(self, manager: MemoryManager) -> None:
        from vesma.session_ledger import LedgerDisabledError

        manager.settings.session_ledger.enabled = False
        try:
            with pytest.raises(LedgerDisabledError):
                dispatch_hook(
                    manager,
                    action="session_start",
                    session=SESSION,
                    project=PROJECT,
                    agent=AGENT,
                    event=_event(),
                )
        finally:
            manager.settings.session_ledger.enabled = True


class TestSessionStartMcpSurface:
    def _call(self, mgr: MemoryManager, args: dict[str, Any]) -> Any:
        mcp_mod._manager = mgr
        try:
            return asyncio.new_event_loop().run_until_complete(_dispatch("vesma_hooks", args))
        finally:
            mcp_mod._manager = None

    def test_roundtrip(self, manager: MemoryManager) -> None:
        result = self._call(
            manager,
            {
                "action": "session_start",
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "source": "startup",
                "session_id": SESSION,
                "cwd": "/work/dir",
                "timestamp": EVENT_TS,
            },
        )
        assert result["hook"] == "session_start"
        assert result["role"] == "anchor"

    def test_non_string_arg_is_clean_error(self, manager: MemoryManager) -> None:
        result = self._call(
            manager,
            {
                "action": "session_start",
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "source": 7,
            },
        )
        assert result == {"error": "source must be a string when provided"}

    def test_validation_error_is_clean_error(self, manager: MemoryManager) -> None:
        result = self._call(
            manager,
            {
                "action": "session_start",
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "source": "bogus-source",
            },
        )
        assert "error" in result
        assert "source must be one of" in result["error"]


class TestSessionStartRestSurface:
    @pytest.fixture
    def rest_client(self, manager: MemoryManager) -> Iterator[TestClient]:
        api_main._manager = manager
        test_app = FastAPI(title="Hooks-SessionStart-Test", version="0.1.0", lifespan=lifespan)
        for route in app.routes:
            test_app.routes.append(route)
        with TestClient(test_app) as tc:
            yield tc
        api_main._manager = None

    @pytest.fixture
    def tight_rest_client(self, tight_manager: MemoryManager) -> Iterator[TestClient]:
        api_main._manager = tight_manager
        test_app = FastAPI(title="Hooks-Tight-Test", version="0.1.0", lifespan=lifespan)
        for route in app.routes:
            test_app.routes.append(route)
        with TestClient(test_app) as tc:
            yield tc
        api_main._manager = None

    def test_snake_body_ingests_anchor(self, rest_client: TestClient) -> None:
        resp = rest_client.post(
            "/hooks/session_start",
            json={
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "hook_event_name": "SessionStart",
                "source": "startup",
                "session_id": SESSION,
                "cwd": "/work/dir",
                "timestamp": EVENT_TS,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["hook"] == "session_start"
        assert body["role"] == "anchor"
        assert body["ledger"]["stored"] == 1

    def test_camel_body_aliases_ingest(self, rest_client: TestClient) -> None:
        resp = rest_client.post(
            "/hooks/session_start",
            json={
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "hookEventName": "SessionStart",
                "source": "resume",
                "sessionId": SESSION,
            },
        )
        assert resp.status_code == 200
        assert resp.json()["role"] == "diff"

    def test_rate_limit_maps_to_429(self, tight_rest_client: TestClient) -> None:
        ok = tight_rest_client.post(
            "/hooks/session_start",
            json={
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "source": "startup",
            },
        )
        assert ok.status_code == 200
        limited = tight_rest_client.post(
            "/hooks/session_start",
            json={
                "session": SESSION,
                "project": PROJECT,
                "agent": AGENT,
                "source": "resume",
            },
        )
        assert limited.status_code == 429

    def test_kill_switch_maps_to_409(self, rest_client: TestClient) -> None:
        manager = api_main._manager
        assert manager is not None
        manager.settings.session_ledger.enabled = False
        try:
            resp = rest_client.post(
                "/hooks/session_start",
                json={
                    "session": SESSION,
                    "project": PROJECT,
                    "agent": AGENT,
                    "source": "startup",
                },
            )
        finally:
            manager.settings.session_ledger.enabled = True
        assert resp.status_code == 409

    def test_validation_maps_to_422(self, rest_client: TestClient) -> None:
        resp = rest_client.post(
            "/hooks/session_start",
            json={"session": SESSION, "project": PROJECT, "agent": AGENT},
        )
        assert resp.status_code == 422
        assert "event payload is required" in resp.json()["detail"]
