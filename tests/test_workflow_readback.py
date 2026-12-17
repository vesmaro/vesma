"""Workflow set/get readback consistency (vesma #96, card 86ad907a).

The production incident: ``workflow set to=done`` transitioned AND released
the lock in its response, but an IMMEDIATE ``workflow get`` on the same
card returned the stale pre-transition status/lock — the SET path read the
memories row while the GET path (on the CodeMode sandbox surface) read the
bridge's IdempotencyCache, which cached ``vesma_workflow`` get/history by
verb+args with a 120s TTL and NO invalidation when a later ``set`` landed.
Two sources of truth for the same columns.

These tests pin the fixed contract:

  1. **Immediate readback** (manager level) — a ``get`` after a ``set``
     never serves a stale window: status AND both lock columns agree.
  2. **Idempotent re-set** — the no-op branch's response fields agree with
     a fresh ``get`` of the same row.
  3. **Lock lifecycle** — acquired on in-progress, kept through
     blocked/resolved, released on every terminal transition; the set
     response and the readback agree at every step.
  4. **Audit trail** — every recorded transition writes exactly one
     history row; the idempotent no-op writes none.
  5. **Bridge freshness** (the actual regression) — through
     ``CodeModeBridge._bridge_call``, a ``vesma_workflow`` get AFTER a set
     dispatches FRESH (never served from the idempotency cache), so the
     readback reflects the transition.

Fixtures mirror ``test_workflow.py`` / ``test_codemode_wave2.py``.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from vesma.codemode_bridge import (
    CodeModeBridge,
    IdempotencyCache,
    _RunCtx,
    mutation_cacheable,
)
from vesma.config import Settings
from vesma.manager import MemoryManager
from vesma.models import MemoryCreate, MemorySource, MemoryStatus

# ---------------------------------------------------------------------------
# Fixtures (mirrors test_workflow.py)
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_settings():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        settings = Settings(
            vesma={
                "vault_path": str(tmp / "vault"),
                "data_dir": str(tmp / "data"),
                "db_name": "test.db",
                "workflow_rate_limit_per_minute": 50,
                "workflow_stale_lock_threshold_hours": 24,
            },
            embedding={"provider": "onnx"},
        )
        settings.resolve_paths()
        yield settings


@pytest.fixture
def tmp_manager(tmp_settings):
    mgr = MemoryManager(tmp_settings)
    mock_embedder = MagicMock()
    mock_embedder.embed.return_value = [0.1] * 384
    mgr._embedder = mock_embedder
    yield mgr
    mgr.close()


def _add_memory(
    mgr: MemoryManager, *, project: str = "wf-readback", agent: str = "wf-agent"
) -> str:
    data = MemoryCreate(
        content="workflow readback card",
        tags=[f"project:{project}", f"agent:{agent}", "vesma:note"],
        source=MemorySource.MANUAL,
        status=MemoryStatus.PUBLISHED,
    )
    return mgr.add(data, project=project, agent=agent).id


# ---------------------------------------------------------------------------
# 1. Immediate readback — no staleness window between set and get
# ---------------------------------------------------------------------------


class TestImmediateReadback:
    def test_full_walk_readback_is_never_stale(self, tmp_manager: MemoryManager) -> None:
        """create → set in-progress → get → set done → get=done, lock gone.

        The incident shape: the get AFTER the terminal set still reported
        the in-progress state with the ORIGINAL locked_at. Pin: every get
        immediately after a set reflects that set — status, locked_by and
        locked_at all three.
        """
        mgr = tmp_manager
        mid = _add_memory(mgr)

        before = mgr.workflow_get(mid)
        assert before is not None
        assert before["workflow_status"] == "open"
        assert before["locked_by"] is None and before["locked_at"] is None

        r1 = mgr.workflow_set(mid, "in-progress", actor="actorA")
        g1 = mgr.workflow_get(mid)
        assert g1 is not None
        assert g1["workflow_status"] == "in-progress"
        assert g1["locked_by"] == r1["locked_by"] == "actorA"
        assert g1["locked_at"] == r1["locked_at"] is not None

        r2 = mgr.workflow_set(mid, "done", actor="actorA")
        assert r2["from_status"] == "in-progress"
        assert r2["to_status"] == "done"
        assert r2["terminal"] is True
        assert r2["recorded"] is True
        # THE incident assertion: the set released the lock in its view —
        # the very next get must see exactly that, not the old state.
        g2 = mgr.workflow_get(mid)
        assert g2 is not None
        assert g2["workflow_status"] == "done", f"stale readback after terminal set: {g2}"
        assert g2["locked_by"] is None, f"stale lock after terminal set: {g2}"
        assert g2["locked_at"] is None, f"stale locked_at after terminal set: {g2}"

    def test_readback_survives_repeated_sets(self, tmp_manager: MemoryManager) -> None:
        """Alternating live transitions: get tracks the LAST set every time."""
        mgr = tmp_manager
        mid = _add_memory(mgr)
        for status, actor in (
            ("in-progress", "actorA"),
            ("blocked", "actorA"),
            ("resolved", "actorA"),
            ("done", "actorA"),
        ):
            result = mgr.workflow_set(mid, status, actor=actor)
            got = mgr.workflow_get(mid)
            assert got is not None
            assert got["workflow_status"] == result["to_status"]
            assert got["locked_by"] == result["locked_by"]
            assert got["locked_at"] == result["locked_at"]


# ---------------------------------------------------------------------------
# 2. Idempotent re-set — the no-op branch agrees with the readback
# ---------------------------------------------------------------------------


class TestIdempotentResetConsistency:
    def test_terminal_idempotent_reset_agrees_with_get(self, tmp_manager: MemoryManager) -> None:
        """The second ``set to=done`` reports idempotent AND its lock/status
        fields equal what get returns — the incident's «idempotent while
        get still shows in-progress» must stay impossible."""
        mgr = tmp_manager
        mid = _add_memory(mgr)
        mgr.workflow_set(mid, "in-progress", actor="actorA")
        first = mgr.workflow_set(mid, "done", actor="actorA")
        assert first["recorded"] is True

        second = mgr.workflow_set(mid, "done", actor="actorA")
        assert second["idempotent"] is True
        assert second["recorded"] is False
        assert second["from_status"] == second["to_status"] == "done"

        got = mgr.workflow_get(mid)
        assert got is not None
        assert second["locked_by"] == got["locked_by"] is None
        assert second["locked_at"] == got["locked_at"] is None
        assert got["workflow_status"] == "done"

    def test_non_terminal_idempotent_reset_keeps_lock_visible(
        self, tmp_manager: MemoryManager
    ) -> None:
        mgr = tmp_manager
        mid = _add_memory(mgr)
        first = mgr.workflow_set(mid, "in-progress", actor="actorA")
        second = mgr.workflow_set(mid, "in-progress", actor="actorA")
        assert second["idempotent"] is True and second["recorded"] is False
        got = mgr.workflow_get(mid)
        assert got is not None
        assert second["locked_by"] == got["locked_by"] == "actorA"
        assert second["locked_at"] == got["locked_at"] == first["locked_at"]


# ---------------------------------------------------------------------------
# 3. Lock lifecycle — acquire / keep / release, set and get agree throughout
# ---------------------------------------------------------------------------


class TestLockLifecycle:
    def test_lock_acquired_kept_released(self, tmp_manager: MemoryManager) -> None:
        """in-progress acquires for the actor; blocked/resolved keep it;
        done (terminal) releases it — the get agrees with the set response
        at EVERY step."""
        mgr = tmp_manager
        mid = _add_memory(mgr)

        r = mgr.workflow_set(mid, "in-progress", actor="actorA")
        got = mgr.workflow_get(mid)
        assert got is not None
        assert r["locked_by"] == got["locked_by"] == "actorA"
        locked_at = got["locked_at"]
        assert locked_at is not None

        r = mgr.workflow_set(mid, "blocked", actor="actorA")
        got = mgr.workflow_get(mid)
        assert got is not None
        assert r["locked_by"] == got["locked_by"] == "actorA"
        assert got["locked_at"] == locked_at  # kept, not refreshed

        r = mgr.workflow_set(mid, "resolved", actor="actorA")
        got = mgr.workflow_get(mid)
        assert got is not None
        assert r["locked_by"] == got["locked_by"] == "actorA"
        assert got["locked_at"] == locked_at

        r = mgr.workflow_set(mid, "done", actor="actorA")
        assert r["terminal"] is True
        got = mgr.workflow_get(mid)
        assert got is not None
        assert r["locked_by"] == got["locked_by"] is None
        assert r["locked_at"] == got["locked_at"] is None

    def test_withdrawn_also_releases_the_lock(self, tmp_manager: MemoryManager) -> None:
        """The other terminal (withdrawn — the cancel path) releases too."""
        mgr = tmp_manager
        mid = _add_memory(mgr)
        mgr.workflow_set(mid, "in-progress", actor="actorA")
        r = mgr.workflow_set(mid, "withdrawn", actor="actorA")
        assert r["terminal"] is True
        got = mgr.workflow_get(mid)
        assert got is not None
        assert got["workflow_status"] == "withdrawn"
        assert got["locked_by"] is None and got["locked_at"] is None


# ---------------------------------------------------------------------------
# 4. Audit trail — readback fix must not regress history
# ---------------------------------------------------------------------------


class TestHistoryNotRegressed:
    def test_every_recorded_transition_writes_exactly_one_row(
        self, tmp_manager: MemoryManager
    ) -> None:
        mgr = tmp_manager
        mid = _add_memory(mgr)
        mgr.workflow_set(mid, "in-progress", actor="actorA", reason="start")
        mgr.workflow_set(mid, "done", actor="actorA", reason="finish")
        mgr.workflow_set(mid, "done", actor="actorA")  # idempotent — NO row

        history = mgr.workflow_history(mid)
        assert len(history) == 2
        # newest first
        assert (history[0]["from_status"], history[0]["to_status"]) == ("in-progress", "done")
        assert history[0]["actor"] == "actorA" and history[0]["reason"] == "finish"
        assert (history[1]["from_status"], history[1]["to_status"]) == (None, "in-progress")
        assert history[1]["reason"] == "start"

    def test_history_and_get_share_one_source(self, tmp_manager: MemoryManager) -> None:
        """The history's newest to_status equals the live get — one store."""
        mgr = tmp_manager
        mid = _add_memory(mgr)
        mgr.workflow_set(mid, "in-progress", actor="actorA")
        mgr.workflow_set(mid, "done", actor="actorA")
        history = mgr.workflow_history(mid)
        got = mgr.workflow_get(mid)
        assert got is not None
        assert history[0]["to_status"] == got["workflow_status"] == "done"


# ---------------------------------------------------------------------------
# 5. Bridge freshness — the actual regression surface (card 86ad907a)
# ---------------------------------------------------------------------------


class _EventRecorder:
    """A MetricsStore.record_codemode_event twin that remembers rows."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> int:
        self.rows.append(kwargs)
        return len(self.rows)

    def metas(self, kind: str) -> list[dict[str, Any] | None]:
        return [row.get("meta") for row in self.rows if row.get("kind") == kind]


def _ctx(run_id: str = "ctx-wf", seconds: float = 30.0) -> _RunCtx:
    return _RunCtx(run_id=run_id, deadline=time.monotonic() + seconds)


async def _noop_stop() -> None:
    return None


def _bridge(**kw: Any) -> CodeModeBridge:
    kw.setdefault("launch", None)
    return CodeModeBridge(**kw)


class TestBridgeWorkflowReadFreshness:
    """Through CodeModeBridge._bridge_call — the sandbox/batch surface the
    incident actually rode. The idempotency cache must NEVER serve a
    workflow read that predates a later transition."""

    async def test_get_after_set_dispatches_fresh(self) -> None:
        state: dict[str, Any] = {"workflow_status": "in-progress", "locked_by": "actorA"}

        calls: list[tuple[str, dict[str, Any]]] = []

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            calls.append((verb, dict(args)))
            if verb == "vesma_workflow" and args.get("action") == "set":
                state["workflow_status"] = args["to"]
                terminal = args["to"] in ("done", "withdrawn", "open")
                state["locked_by"] = None if terminal else args["actor"]
                return {"from_status": "in-progress", "to_status": args["to"], "recorded": True}
            return dict(state)

        rec = _EventRecorder()
        bridge = _bridge(dispatch=dispatch, events=rec)

        get_args = {"memory_id": "m", "action": "get"}
        r1 = await bridge._bridge_call(_ctx(), "vesma_workflow", dict(get_args), stop=_noop_stop)
        assert r1.ok and r1.cached is False
        assert r1.text is not None and "in-progress" in r1.text

        r2 = await bridge._bridge_call(
            _ctx(),
            "vesma_workflow",
            {"memory_id": "m", "action": "set", "to": "done", "actor": "actorA"},
            stop=_noop_stop,
        )
        assert r2.ok and r2.cached is False

        # THE regression pin: the identical get AFTER the set must be a
        # FRESH dispatch reflecting the transition — never a cache hit of
        # the pre-set answer.
        r3 = await bridge._bridge_call(_ctx(), "vesma_workflow", dict(get_args), stop=_noop_stop)
        assert r3.ok
        assert r3.cached is False, "workflow get was served from the idempotency cache"
        assert r3.text is not None and "done" in r3.text, (
            f"stale readback through the bridge: {r3.text}"
        )
        assert len(calls) == 3, f"expected 3 dispatches, got {len(calls)}: {calls}"
        assert bridge.stats.cache_hits == 0
        # the set still journaled (M5 untouched)
        assert any(
            row.get("kind") == "tool_call" and row.get("meta") != {"cached": True}
            for row in rec.rows
        )

    async def test_workflow_get_repeats_re_dispatch_within_ttl(self) -> None:
        """Even a repeated get with NO interleaved set is a fresh dispatch:
        workflow state is live state, not a deterministic projection."""
        count = {"n": 0}

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            count["n"] += 1
            return {"workflow_status": "in-progress", "n": count["n"]}

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder())
        args = {"memory_id": "m", "action": "get"}
        await bridge._bridge_call(_ctx(), "vesma_workflow", dict(args), stop=_noop_stop)
        await bridge._bridge_call(_ctx(), "vesma_workflow", dict(args), stop=_noop_stop)
        assert count["n"] == 2
        assert bridge.stats.cache_hits == 0

    def test_policy_pins_workflow_never_cacheable(self) -> None:
        """The policy function itself, spelled out for the incident card:
        every vesma_workflow action is outside the idempotency cache."""
        for action in ("get", "history", "set"):
            assert not mutation_cacheable("vesma_workflow", {"memory_id": "m", "action": action})

    def test_cache_policy_table_shape_unchanged_for_other_verbs(self) -> None:
        """The fix narrows ONLY the workflow branch — the rest of the
        wave-2 policy keeps its shape (spot pins)."""
        assert mutation_cacheable("vesma_search", {"query": "x"})
        assert mutation_cacheable("vesma_compress", {"text": "x" * 600})
        assert mutation_cacheable("vesma_tags", {"action": "rename", "dry_run": True})
        assert not mutation_cacheable("vesma_tags", {"action": "rename"})
        assert not mutation_cacheable("vesma_add", {"content": "x"})

    def test_idempotency_cache_rejects_disabled_and_expired_for_workflow_keys(
        self,
    ) -> None:
        """Sanity on the cache primitive the fix bypasses: workflow keys
        would still expire normally — the fix simply never stores them."""
        cache = IdempotencyCache(ttl_sec=120.0, max_entries=10)
        t0 = time.monotonic()
        cache.store("wf-key", "stale", run_id="r", mutation=False)
        assert cache.lookup("wf-key", now=t0 + 119) == "stale"
        assert cache.lookup("wf-key", now=t0 + 121) is None
