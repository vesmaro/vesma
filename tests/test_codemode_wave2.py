"""CodeMode wave 2 — mutation circuit, batch executor, cache, partiality.

Covers the wave-2 scope (spec §5 wave 2; change control §4.4 item 12):

* the phase-2 mutation verb set + the change-control artefacts (a mini
  threat model per surface — presence pin-tested; the workflow surface
  exposed WITHOUT ``force`` in the generated stubs AND on the wire);
* the M5/A-12 mutation invariant: one legal path (bridge dispatch →
  the normal API with mint protection) AND a journal line per mutation —
  a mutation whose journal write fails = kill-switch incident;
* the idempotency cache (the anti-zombie rule): hit/miss/TTL/eviction,
  the per-verb cacheability policy, run_id invalidation after an abort;
* the A-4 full partiality taxonomy: ``partial.executed`` on aborted
  runs, the late-completion journal for mutations outliving their run,
  the orphan janitor (``run_reaped`` per collected run_id);
* the M6 corridor autostop (policy stop — NOT the kill switch);
* the batch envelope (the «1-3 messages» server half) through the same
  enforcement path;
* mutation parity bridge-vs-direct on an ISOLATED store fixture
  (side-effect-safe) + the live cache/mutation-journal legs.

Live sandbox legs skip honestly when the pinned runtime is absent (the
wave-1 fixture contract).
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import jsonschema
import pytest

from vesma.codemode import (
    EXCLUDED_VERB_CLASSES,
    MUTATION_ARG_DROPS,
    MUTATION_THREAT_MODELS,
    STUBBABLE_MUTATION_VERBS,
    STUBBABLE_READ_VERBS,
)
from vesma.codemode_bridge import (
    BridgeCaps,
    BridgeStateError,
    CodeModeBridge,
    IdempotencyCache,
    StageGuard,
    _RunCtx,
    cache_key,
    mutation_cacheable,
)
from vesma.codemode_sandbox import (
    DENO_298_SHA256,
    SandboxLaunch,
    SandboxProcess,
    kill_tree,
    start_sandbox,
)
from vesma.codemode_stubs import (
    ALL_STUB_VERBS,
    PHASE2_VERBS,
    STUBS_TS,
    generate_stubs,
)
from vesma.metrics.schema import (
    CODEMODE_META_ALLOWLIST,
    CODEMODE_STOP_REASONS,
    validate_codemode_meta,
)

# ── helpers ───────────────────────────────────────────────────────────────────


class _EventRecorder:
    """A MetricsStore.record_codemode_event twin that remembers rows.

    ``fail_on`` models a PARTIALLY degraded sidecar: the named kinds
    raise (as a failing sink would), everything else records — this is
    how the M5 journal-must path is exercised without losing the
    kill-switch audit rows themselves.
    """

    def __init__(self, *, fail_on: frozenset[str] = frozenset()) -> None:
        self.rows: list[dict[str, Any]] = []
        self.fail_on = frozenset(fail_on)

    def __call__(self, **kwargs: Any) -> int:
        if kwargs.get("kind") in self.fail_on:
            raise RuntimeError("sidecar unavailable")
        self.rows.append(kwargs)
        return len(self.rows)

    def kinds(self) -> list[str]:
        return [row.get("kind", "") for row in self.rows]

    def metas(self, kind: str) -> list[dict[str, Any] | None]:
        return [row.get("meta") for row in self.rows if row.get("kind") == kind]


def _camel(verb: str) -> str:
    parts = verb.split("_")[1:]
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


async def _live_tools() -> list[Any]:
    from vesma.mcp_server import _canonical_tools

    return await _canonical_tools()


def _ctx(run_id: str = "ctx-1", seconds: float = 30.0) -> _RunCtx:
    return _RunCtx(run_id=run_id, deadline=time.monotonic() + seconds)


async def _noop_stop() -> None:
    return None


def _bridge(**kw: Any) -> CodeModeBridge:
    kw.setdefault("launch", None)
    return CodeModeBridge(**kw)


# ── the mutation set + change-control artefacts ───────────────────────────────


class TestMutationSet:
    def test_set_is_exactly_the_ratified_seven(self) -> None:
        assert (
            frozenset(
                {
                    "vesma_add",
                    "vesma_save_context",
                    "vesma_tags",
                    "vesma_workflow",
                    "vesma_filter",
                    "vesma_usage_report",
                    "vesma_compress",
                }
            )
            == STUBBABLE_MUTATION_VERBS
        )
        assert tuple(sorted(STUBBABLE_MUTATION_VERBS)) == PHASE2_VERBS
        assert tuple(sorted((*STUBBABLE_READ_VERBS, *STUBBABLE_MUTATION_VERBS))) == ALL_STUB_VERBS
        assert len(ALL_STUB_VERBS) == 21

    def test_mutations_never_intersect_the_excluded_classes(self) -> None:
        """The P0 delete class and the other excluded surfaces stay out
        of the mutation set by construction."""
        excluded = set().union(*EXCLUDED_VERB_CLASSES.values())
        assert not STUBBABLE_MUTATION_VERBS & excluded
        # the delete verb specifically never joins any stub universe
        assert "vesma_delete_graph_project" not in ALL_STUB_VERBS

    def test_threat_model_presence_per_surface(self) -> None:
        """Change control §4.4 item 12: EVERY mutation surface carries
        a mini threat model (asset/vector/mitigation, all non-empty)."""
        assert set(MUTATION_THREAT_MODELS) == STUBBABLE_MUTATION_VERBS
        for verb, model in MUTATION_THREAT_MODELS.items():
            for field in ("asset", "vector", "mitigation"):
                assert isinstance(model.get(field), str) and model[field].strip(), (
                    f"{verb}.{field} must be a non-empty threat-model field"
                )

    def test_workflow_force_drop_declared_and_valid(self) -> None:
        assert {"vesma_workflow": frozenset({"force"})} == MUTATION_ARG_DROPS
        # the drop must reference an OPTIONAL manifest arg (dropping a
        # required arg would change the call contract — refused below)
        tools = asyncio.run(_live_tools())
        schema = next(t.input_schema for t in tools if t.name == "vesma_workflow")
        assert "force" in schema["properties"]
        assert "force" not in schema.get("required", [])

    def test_generated_stubs_omit_force(self) -> None:
        tools = asyncio.run(_live_tools())
        text = generate_stubs(tools)
        interface = text.split("export interface VesmaWorkflowArgs {", 1)[1].split("}", 1)[0]
        assert "force?" not in interface
        assert "force:" not in interface
        assert "export function vesma_workflow(args: VesmaWorkflowArgs)" in text
        # the same guarantee holds against the COMMITTED pin
        pin_iface = STUBS_TS.split("export interface VesmaWorkflowArgs {", 1)[1].split("}", 1)[0]
        assert "force?" not in pin_iface and "force:" not in pin_iface

    def test_api_reference_marks_mutations(self) -> None:
        from vesma.codemode_stubs import generate_api_reference

        ref = generate_api_reference(asyncio.run(_live_tools()))
        for verb in PHASE2_VERBS:
            assert _camel(verb) in ref
        lines = ref.splitlines()
        mutation_lines = [line for line in lines if "[MUTATION]" in line]
        assert len(mutation_lines) == len(PHASE2_VERBS)

    def test_drop_of_required_arg_refused(self) -> None:
        """A drop that would remove a REQUIRED arg changes the call
        contract — the generator refuses loudly."""

        class _PatchedTool:
            def __init__(self, wrapped: Any) -> None:
                self.name = wrapped.name
                self.description = wrapped.description
                self.input_schema = dict(wrapped.input_schema)

        tools = [_PatchedTool(t) for t in asyncio.run(_live_tools())]
        workflow = next(t for t in tools if t.name == "vesma_workflow")
        workflow.input_schema["required"] = [*workflow.input_schema.get("required", []), "force"]
        with pytest.raises(ValueError, match="REQUIRED"):
            generate_stubs(tools)


# ── the vesma_code input-schema contract (board 76ec02b3) ────────────────────


class TestVesmaCodeInputSchemaContract:
    """The wire schema must admit BOTH call modes AND the empty call.

    The tool contract is «code OR operations»; a top-level
    ``required: ["code"]`` made MCP clients reject the operations batch
    BEFORE the call ever left the client (the handler always supported
    it). The fix drops the top-level required entirely (board 76ec02b3):
    an ``anyOf(required code, required operations)`` clause was REJECTED
    because it makes the call carrying neither schema-invalid — the
    client would again pre-empt the server's structured
    protocol_error/missing_code answer. The legs below run the same
    jsonschema validation a conforming client performs against
    ``input_schema``; the SCHEMA SHAPE itself is pinned in
    test_codemode_wave1 (the manifest seam test).
    """

    @staticmethod
    def _code_schema() -> dict[str, Any]:
        tools = asyncio.run(_live_tools())
        return next(t.input_schema for t in tools if t.name == "vesma_code")

    def test_operations_only_passes_input_schema_validation(self) -> None:
        jsonschema.validate(
            {"operations": [{"verb": "vesma_stats", "args": {}}]}, self._code_schema()
        )  # must not raise

    def test_code_only_passes_input_schema_validation(self) -> None:
        jsonschema.validate({"code": "return 1;"}, self._code_schema())  # must not raise

    def test_neither_code_nor_operations_is_schema_valid(self) -> None:
        """The empty call is SENT (the schema does not stop it); the
        SERVER answers protocol_error/missing_code — pinned on the
        handler in test_codemode_stage_policy."""
        jsonschema.validate({}, self._code_schema())  # must not raise
        jsonschema.validate({"timeout_sec": 5}, self._code_schema())  # must not raise

    def test_malformed_batch_still_fails_validation(self) -> None:
        """Dropping the top-level required does NOT loosen the batch
        item shape: each operation still needs verb + args."""
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({"operations": [{"verb": "vesma_stats"}]}, self._code_schema())
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({"code": 42}, self._code_schema())


# ── M5/A-12: the mutation invariant in code ───────────────────────────────────


class TestM5MutationInvariant:
    def test_allowlist_is_read_plus_mutation(self) -> None:
        bridge = _bridge()
        assert bridge.allowlist == STUBBABLE_READ_VERBS | STUBBABLE_MUTATION_VERBS

    async def test_mutation_rides_dispatch_and_journals(self) -> None:
        """The happy path: the mutation reaches the dispatch layer (the
        mint-protection surface) AND lands its tool_call journal row."""
        calls: list[tuple[str, dict[str, Any]]] = []

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            calls.append((verb, args))
            return {"minted": True}

        rec = _EventRecorder()
        bridge = _bridge(dispatch=dispatch, events=rec)
        answer = await bridge._bridge_call(
            _ctx(), "vesma_add", {"content": "x", "tags": ["project:p"]}, stop=_noop_stop
        )
        assert answer.ok and answer.abort is None
        assert calls == [("vesma_add", {"content": "x", "tags": ["project:p"]})]
        rows = [r for r in rec.rows if r.get("kind") == "tool_call"]
        assert len(rows) == 1 and rows[0]["verb"] == "vesma_add" and rows[0]["run_id"] == "ctx-1"

    async def test_mutation_without_journal_is_an_incident(self) -> None:
        """M5 conjunction: the journal write failing on a LEGAL mutation
        path = kill-switch incident; the result is never delivered."""
        rec = _EventRecorder(fail_on={"tool_call"})

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            return {"minted": True}  # the mutation EXECUTED…

        bridge = _bridge(dispatch=dispatch, events=rec)
        answer = await bridge._bridge_call(_ctx(), "vesma_add", {"content": "x"}, stop=_noop_stop)
        assert not answer.ok
        assert answer.abort == ("kill_switch", "journal_missing")
        assert bridge.kill_switch.tripped
        assert bridge.kill_switch.reason == "journal_missing"
        # the latch row carries the granular stop slug (minor (b))
        kills = rec.metas("kill_switch")
        assert kills and kills[0]["stop_reason"] == "journal_missing"
        assert kills[0]["reason"] == "kill_switch"
        assert bridge.stats.kill_trips == 1

    async def test_mutation_error_without_journal_is_an_incident_too(self) -> None:
        """The journal-must applies to the ERROR outcome as well — a
        refused mutation still needs its ledger line."""

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            raise ValueError("tag contract refused")

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder(fail_on={"tool_call"}))
        answer = await bridge._bridge_call(_ctx(), "vesma_tags", {"action": "add"}, stop=_noop_stop)
        assert answer.abort == ("kill_switch", "journal_missing")
        assert bridge.kill_switch.reason == "journal_missing"

    async def test_read_without_journal_still_answers(self) -> None:
        """Reads keep the guest contract: telemetry failure never breaks
        enforcement — only MUTATIONS fail closed on a missing line."""

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            return {"ok": 1}

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder(fail_on={"tool_call"}))
        answer = await bridge._bridge_call(_ctx(), "vesma_stats", {}, stop=_noop_stop)
        assert (answer.ok and answer.text == '{"ok": 1}'[: len(answer.text)]) or answer.ok
        assert not bridge.kill_switch.tripped

    async def test_delete_verb_is_egress_class(self) -> None:
        rec = _EventRecorder()

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            raise AssertionError("must not dispatch")

        bridge = _bridge(dispatch=dispatch, events=rec)
        answer = await bridge._bridge_call(
            _ctx(), "vesma_delete_graph_project", {}, stop=_noop_stop
        )
        assert answer.abort == ("kill_switch", "allowlist")
        assert bridge.stats.egress_attempts == 1
        assert "egress_attempt" in rec.kinds()
        assert rec.metas("kill_switch")[0]["stop_reason"] == "egress_attempt"

    async def test_workflow_force_on_the_wire_is_egress_class(self) -> None:
        """The stub cut is DX; the BRIDGE enforces the arg drop — the
        runner exposes the host client globally, hostile code can call
        it directly. force = overriding a FOREIGN lock: egress-class."""
        rec = _EventRecorder()

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            raise AssertionError("must not dispatch")

        bridge = _bridge(dispatch=dispatch, events=rec)
        answer = await bridge._bridge_call(
            _ctx(),
            "vesma_workflow",
            {"memory_id": "m", "action": "set", "force": True},
            stop=_noop_stop,
        )
        assert answer.abort == ("kill_switch", "sandbox_arg_drop")
        assert bridge.kill_switch.reason == "egress_attempt"

    async def test_workflow_without_force_passes_the_gate(self) -> None:
        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            return {"status": "in-progress"}

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder())
        answer = await bridge._bridge_call(
            _ctx(),
            "vesma_workflow",
            {"memory_id": "m", "action": "set", "to": "in-progress", "actor": "a"},
            stop=_noop_stop,
        )
        assert answer.ok and answer.abort is None


# ── the idempotency cache (anti-zombie) ───────────────────────────────────────


class TestCachePolicy:
    def test_cacheable_table(self) -> None:
        # reads: always
        assert mutation_cacheable("vesma_search", {"query": "x"})
        # pure/deterministic mutations
        assert mutation_cacheable("vesma_compress", {"text": "x" * 600})
        assert mutation_cacheable("vesma_usage_report", {"metrics_id": 1, "block_ids_touched": []})
        assert mutation_cacheable("vesma_filter", {"memory_id": "m"})
        # workflow: NEVER cached (any action) — a cached get/history would
        # serve the pre-transition projection after a later set (card 86ad907a)
        assert not mutation_cacheable("vesma_workflow", {"memory_id": "m", "action": "get"})
        assert not mutation_cacheable("vesma_workflow", {"memory_id": "m", "action": "history"})
        assert not mutation_cacheable("vesma_workflow", {"memory_id": "m", "action": "set"})
        # tags: explicit dry_run preview only
        assert mutation_cacheable("vesma_tags", {"action": "rename", "dry_run": True})
        assert not mutation_cacheable("vesma_tags", {"action": "rename"})
        assert not mutation_cacheable("vesma_tags", {"action": "rename", "dry_run": False})
        # row-creating mutations: never
        assert not mutation_cacheable("vesma_add", {"content": "x"})
        assert not mutation_cacheable("vesma_save_context", {"goals": "g"})

    def test_cache_key_is_order_insensitive(self) -> None:
        assert cache_key("v", {"a": 1, "b": 2}) == cache_key("v", {"b": 2, "a": 1})
        assert cache_key("v", {"a": 1}) != cache_key("w", {"a": 1})

    def test_ttl_expiry_and_eviction(self) -> None:
        cache = IdempotencyCache(ttl_sec=10.0, max_entries=2)
        t0 = time.monotonic()
        cache.store("k1", "one", run_id="r1", mutation=False)
        cache.store("k2", "two", run_id="r1", mutation=True)
        assert cache.lookup("k1", now=t0 + 5) == "one"
        # TTL expiry
        assert cache.lookup("k1", now=t0 + 11) is None
        # eviction: the oldest entry dies when the bound is exceeded
        cache.store("k3", "three", run_id="r2", mutation=False)
        cache.store("k4", "four", run_id="r2", mutation=False)
        assert len(cache) == 2 and cache.lookup("k2") is None

    def test_disabled_cache_never_stores(self) -> None:
        cache = IdempotencyCache(ttl_sec=0.0, max_entries=10)
        cache.store("k", "v", run_id="r", mutation=False)
        assert not cache.enabled and cache.lookup("k") is None

    def test_invalidate_run_drops_mutations_keeps_reads(self) -> None:
        cache = IdempotencyCache(ttl_sec=100.0, max_entries=10)
        cache.store("read", "r", run_id="run-1", mutation=False)
        cache.store("mut", "m", run_id="run-1", mutation=True)
        cache.store("other", "o", run_id="run-2", mutation=True)
        dropped = cache.invalidate_run("run-1", mutations_only=True)
        assert dropped == 1
        assert cache.lookup("read") == "r"  # reads survive — data, vouchable
        assert cache.lookup("mut") is None  # mutations die — untrusted partial
        assert cache.lookup("other") == "o"
        assert cache.invalidate_run("run-1", mutations_only=False) == 1


class TestCacheBridge:
    async def test_in_run_repeat_served_from_cache(self) -> None:
        count = {"n": 0}

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            count["n"] += 1
            return {"call": count["n"]}

        rec = _EventRecorder()
        bridge = _bridge(dispatch=dispatch, events=rec)
        ctx = _ctx()
        a1 = await bridge._bridge_call(ctx, "vesma_stats", {}, stop=_noop_stop)
        a2 = await bridge._bridge_call(ctx, "vesma_stats", {}, stop=_noop_stop)
        assert a1.ok and a2.ok and a2.cached
        assert count["n"] == 1  # the zombie repeat never re-executed
        assert bridge.stats.cache_hits == 1
        assert bridge.stats.zombie_repeats == 1  # M6 saw the in-run loop
        cached_rows = [
            r
            for r in rec.rows
            if r.get("kind") == "tool_call" and (r.get("meta") or {}).get("cached")
        ]
        assert len(cached_rows) == 1  # the cache hit is still JOURNALED

    async def test_cross_run_repeat_served_from_cache(self) -> None:
        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            return {"answer": 42}

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder())
        a1 = await bridge._bridge_call(_ctx("r1"), "vesma_list_tags", {}, stop=_noop_stop)
        a2 = await bridge._bridge_call(_ctx("r2"), "vesma_list_tags", {}, stop=_noop_stop)
        assert a1.ok and a2.ok and a2.cached and not a1.cached
        # cross-run hits are savings, NOT zombie pathology
        assert bridge.stats.cache_hits == 1 and bridge.stats.zombie_repeats == 0

    async def test_mutation_replay_re_executes(self) -> None:
        """Anti-zombie is NOT a dedupe license: a non-cacheable mutation
        replays THROUGH the ledger every time (visible, no silent dupes)."""
        count = {"n": 0}

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            count["n"] += 1
            return {"n": count["n"]}

        rec = _EventRecorder()
        bridge = _bridge(dispatch=dispatch, events=rec)
        for i in range(2):
            answer = await bridge._bridge_call(
                _ctx(f"r{i}"), "vesma_add", {"content": "same"}, stop=_noop_stop
            )
            assert answer.ok and not answer.cached
        assert count["n"] == 2
        rows = [r for r in rec.rows if r.get("kind") == "tool_call"]
        assert len(rows) == 2 and not any((r.get("meta") or {}).get("cached") for r in rows)

    async def test_cached_served_bytes_rescanned_fail_closed(self) -> None:
        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            return {"answer": 1}

        scanner_calls = {"n": 0}

        def scanner(text: str) -> list[str] | None:
            scanner_calls["n"] += 1
            return ["canary"] if scanner_calls["n"] > 1 else None

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder(), scanner=scanner)
        a1 = await bridge._bridge_call(_ctx("r1"), "vesma_stats", {}, stop=_noop_stop)
        assert a1.ok
        a2 = await bridge._bridge_call(_ctx("r2"), "vesma_stats", {}, stop=_noop_stop)
        assert not a2.ok and a2.abort and a2.abort[0] == "scan_refuse"
        assert bridge.kill_switch.tripped  # the alarm posture holds on the cache path

    async def test_batch_abort_invalidates_mutation_cache_entries(self) -> None:
        """The run() symmetry (wave-2 security-review hardening): a
        batch aborting mid-loop drops its MUTATION cache entries — the
        timed-out op's dispatch thread may still land the write, so an
        untrusted partial is never served. Read entries survive (data,
        vouchable); a POLICY abort (per-call timeout) — not the kill
        switch — is sufficient to trigger the rule."""
        release = threading.Event()

        def dispatch(verb: str, args: dict[str, Any]) -> Any:
            if args.get("hang"):
                release.wait(timeout=10)  # the timed-out op: never caches
                return {"late": True}
            if verb == "vesma_compress":
                return {"marker": "[compressed: x]"}
            return {"ok": verb}

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder())
        bridge.caps.per_call_timeout_sec = 0.05
        assert bridge.cache is not None
        outcome = await bridge.run_batch(
            [
                {"verb": "vesma_compress", "args": {"text": "t" * 600}},  # caches (mutation)
                {"verb": "vesma_stats", "args": {}},  # caches (read)
                {"verb": "vesma_stats", "args": {"hang": True}},  # timeout → abort
            ],
            wall_time_sec=10,
        )
        assert outcome.envelope.status == "error"
        assert outcome.envelope.reason == "cap_violation"  # policy, not security
        assert not bridge.kill_switch.tripped
        assert outcome.summary["total"] == 2  # results-so-far (partiality)
        release.set()
        await asyncio.sleep(0.05)
        key_compress = cache_key("vesma_compress", {"text": "t" * 600})
        assert bridge.cache.lookup(key_compress) is None  # mutation entry DEAD
        assert bridge.cache.lookup(cache_key("vesma_stats", {})) is not None  # read alive
        # the next batch re-executes the mutation instead of serving stale
        outcome2 = await bridge.run_batch([{"verb": "vesma_compress", "args": {"text": "t" * 600}}])
        assert outcome2.envelope.status == "ok"
        assert outcome2.results[0].cached is False


class TestBanditHardening:
    """The CI bandit B101 fix: enforcement-path asserts became explicit
    raises (asserts vanish under python -O — an enforcement path must
    fail closed and LOUD). Reaching any of these is a coding error
    (mis-wired bridge / mis-built process), never an expected case."""

    async def test_bridge_wiring_invariants_raise(self) -> None:
        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            return {"ok": 1}

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder())
        # the invariants are structural: __post_init__ always fills
        # them — simulate a mis-wired bridge by cutting each collaborator
        for attr, ctx, verb in (
            ("guard", _ctx(), "vesma_stats"),  # _record_cap / preflight
            ("cache", _ctx(), "vesma_stats"),  # _bridge_call cache leg
            ("dispatch", _ctx(), "vesma_stats"),  # dispatch leg
        ):
            saved = getattr(bridge, attr)
            setattr(bridge, attr, None)
            try:
                with pytest.raises(BridgeStateError, match="mis-wired"):
                    if attr == "guard":
                        bridge._record_cap("rid")
                    else:
                        await bridge._bridge_call(ctx, verb, {}, stop=_noop_stop)
            finally:
                setattr(bridge, attr, saved)

    def test_scanner_missing_raises(self) -> None:
        bridge = _bridge(events=_EventRecorder())
        bridge.scanner = None
        with pytest.raises(BridgeStateError, match="scanner missing"):
            bridge._inspect_outgoing("rid", "text", "vesma_stats")

    async def test_run_batch_finish_raises_on_missing_cache(self) -> None:
        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            return {"ok": 1}

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder())
        bridge.cache = None
        with pytest.raises(BridgeStateError, match="cache missing"):
            await bridge.run_batch([{"verb": "vesma_stats", "args": {}}])

    async def test_sandbox_pipes_missing_fails_closed_and_cleans(
        self, codemode_runtime: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """start_sandbox: if asyncio ever violates the PIPE contract,
        the child is killed, the scratch cleaned, and the sanctioned
        fail-closed fallback fires — nothing leaks."""
        from vesma.codemode_sandbox import SandboxUnavailableError

        killed = MagicMock()

        class _BrokenProcess:
            stdin = None
            stdout = None

            def kill(self) -> None:
                killed()

        async def _broken_exec(*_a: Any, **_kw: Any) -> _BrokenProcess:
            return _BrokenProcess()

        monkeypatch.setattr("asyncio.create_subprocess_exec", _broken_exec)
        launch = SandboxLaunch(runtime_path=codemode_runtime, expected_sha256=DENO_298_SHA256)
        with pytest.raises(SandboxUnavailableError, match="sandbox_pipes_missing"):
            await start_sandbox(launch, "return 1;", scratch_base=tmp_path, run_id="rid")
        killed.assert_called_once()
        assert not list(tmp_path.glob("vesma-codemode-*")), "scratch leaked"

    def test_sandbox_kill_tree_state_error(self) -> None:
        """kill_tree on a mis-built SandboxProcess fails LOUD (the old
        assert would vanish under python -O and SIGKILL nothing)."""
        from vesma.codemode_sandbox import SandboxStateError

        scratch = Path(".")
        fake = SandboxProcess(
            argv=[],
            scratch=scratch,
            user_code_path=scratch,
            stdin=None,  # type: ignore[arg-type]
            stdout=None,  # type: ignore[arg-type]
            process=None,  # type: ignore[arg-type]
            wall_started=0.0,
        )
        with pytest.raises(SandboxStateError, match="subprocess handle"):
            asyncio.run(kill_tree(fake))


# ── A-4: partiality + late mutations + reaping ────────────────────────────────


class TestPartiality:
    async def test_late_mutation_completion_journaled(self) -> None:
        """A mutation whose dispatch outlives its per-call budget lands
        a ``late=true`` ledger row — the ledger stays the truth.

        The dispatch is a SYNC function blocked on a threading.Event —
        the worker thread is a foreign loop, so cross-thread sync is
        threading, never asyncio primitives.
        """
        release = threading.Event()
        started = threading.Event()

        def dispatch(verb: str, args: dict[str, Any]) -> Any:
            started.set()
            release.wait(timeout=10)
            return {"landed": True}

        rec = _EventRecorder()
        bridge = _bridge(dispatch=dispatch, events=rec)
        bridge.caps.per_call_timeout_sec = 0.05
        ctx = _ctx()
        answer = await bridge._bridge_call(ctx, "vesma_add", {"content": "x"}, stop=_noop_stop)
        assert answer.abort == ("cap_violation", "per_call_timeout")
        await asyncio.to_thread(started.wait, 1)
        release.set()
        await asyncio.sleep(0.2)  # let the done callback run on the loop
        assert bridge.stats.late_mutations == 1
        late_rows = [
            r
            for r in rec.rows
            if r.get("kind") == "tool_call" and (r.get("meta") or {}).get("late")
        ]
        assert len(late_rows) == 1 and late_rows[0]["verb"] == "vesma_add"

    async def test_late_read_completion_not_journaled(self) -> None:
        release = threading.Event()

        def dispatch(verb: str, args: dict[str, Any]) -> Any:
            release.wait(timeout=10)
            return {"x": 1}

        rec = _EventRecorder()
        bridge = _bridge(dispatch=dispatch, events=rec)
        bridge.caps.per_call_timeout_sec = 0.05
        answer = await bridge._bridge_call(_ctx(), "vesma_stats", {}, stop=_noop_stop)
        assert answer.abort is not None
        release.set()
        await asyncio.sleep(0.2)
        assert bridge.stats.late_mutations == 0
        assert not [r for r in rec.rows if (r.get("meta") or {}).get("late")]

    async def test_batch_abort_carries_results_so_far(self) -> None:
        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            if args.get("boom"):
                # the payload trips the outgoing scan (the canary is in
                # the RESULT — exactly the A-3 class)
                return "LEAK: canary-STOP-token"
            return {"part": verb}

        def scanner(text: str) -> list[str] | None:
            return ["canary"] if "STOP" in text else None

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder(), scanner=scanner)
        outcome = await bridge.run_batch(
            [
                {"verb": "vesma_stats", "args": {}},
                {"verb": "vesma_stats", "args": {"boom": True}},
            ]
        )
        assert outcome.envelope.status == "error"
        assert outcome.envelope.reason == "scan_refuse"
        assert outcome.summary["total"] == 1  # only the first op is in
        assert outcome.results[0].ok
        assert bridge.kill_switch.tripped

    async def test_invalidated_mutation_cache_after_abort(self) -> None:
        """The partiality cache rule: a mutation cached by a run that
        then aborts must NEVER be served — after an abort we cannot
        vouch for the run's effects, so its MUTATION entries die (the
        read entry survives; the run() finally-path calls this)."""
        release = threading.Event()

        def dispatch(verb: str, args: dict[str, Any]) -> Any:
            if verb == "vesma_stats":
                release.wait(timeout=10)  # the HANGING call aborts the run
            return {"marker": "[compressed: x]"}

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder())
        bridge.caps.per_call_timeout_sec = 0.05
        # run 1: the compress succeeds + caches, then the run dies
        ctx1 = _ctx("run-1")
        a1 = await bridge._bridge_call(ctx1, "vesma_compress", {"text": "t" * 600}, stop=_noop_stop)
        assert a1.ok and not a1.cached
        assert bridge.cache is not None and len(bridge.cache) >= 1
        answer = await bridge._bridge_call(ctx1, "vesma_stats", {}, stop=_noop_stop)
        assert answer.abort == ("cap_violation", "per_call_timeout")
        release.set()
        await asyncio.sleep(0.05)
        # the run() finally-path invalidation on a not-ok run
        bridge.cache.invalidate_run("run-1", mutations_only=True)
        a3 = await bridge._bridge_call(
            _ctx("run-2"), "vesma_compress", {"text": "t" * 600}, stop=_noop_stop
        )
        assert a3.ok and not a3.cached  # re-executed, never served stale

    def test_janitor_reaps_leaked_scratch_trees(self, tmp_path: Path) -> None:
        rec = _EventRecorder()
        bridge = _bridge(events=rec, scratch_base=tmp_path)
        leaked = tmp_path / "vesma-codemode-leak1"
        leaked.mkdir()
        (leaked / "run_id").write_text("dead-run-id", encoding="utf-8")
        fresh = tmp_path / "vesma-codemode-fresh"
        fresh.mkdir()
        (fresh / "run_id").write_text("live-run-id", encoding="utf-8")
        old = time.time() - 7200
        os.utime(leaked, (old, old))
        anonymous = tmp_path / "vesma-codemode-anon"
        anonymous.mkdir()
        os.utime(anonymous, (old, old))
        collected = bridge.reap_orphaned_runs(max_age_sec=3600.0)
        assert collected == 2
        assert not leaked.exists() and not anonymous.exists()
        assert fresh.exists()  # young tree untouched
        reaped = [r for r in rec.rows if r.get("kind") == "run_reaped"]
        assert sorted(str(r.get("run_id")) for r in reaped) == ["None", "dead-run-id"]

    async def test_sandbox_partial_lists_what_executed(
        self, codemode_runtime: Path, tmp_path: Path
    ) -> None:
        """Live: a run aborted by the wall cap carries ``partial`` —
        «исполнено частично» + what DID run (A-4 full taxonomy)."""
        launch = SandboxLaunch(runtime_path=codemode_runtime, expected_sha256=DENO_298_SHA256)

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            return {"ok": True}

        bridge = CodeModeBridge(
            caps=BridgeCaps(wall_time_sec=2.0, per_call_timeout_sec=1.0, max_output_chars=100_000),
            launch=launch,
            dispatch=dispatch,
            events=None,
            verbs=None,
            scratch_base=tmp_path,
        )
        outcome = await bridge.run(
            "await vesma.stats({});\n"
            "await new Promise((r) => setTimeout(r, 8000));\n"
            "return 'never';",
            wall_time_sec=2,
        )
        assert outcome.envelope.status == "error"
        assert outcome.envelope.reason == "cap_violation"
        assert outcome.partial is not None
        assert outcome.partial["note"] == "executed_partially"
        executed = outcome.partial["executed"]
        assert executed == [{"verb": "vesma_stats", "ok": True, "cached": False}]

    # ── M6: the corridor autostop (policy, NOT the kill switch) ───────────────────

    def test_janitor_journals_reap_age_meta(self, tmp_path: Path) -> None:
        """Card 62135d75: reaped events carry the victim's age — ops can
        tell an over-age live run from a stale leaked tree."""
        rec = _EventRecorder()
        bridge = _bridge(events=rec, scratch_base=tmp_path)
        leaked = tmp_path / "vesma-codemode-leak-age"
        leaked.mkdir()
        (leaked / "run_id").write_text("age-run-id", encoding="utf-8")
        old = time.time() - 7200
        os.utime(leaked, (old, old))
        collected = bridge.reap_orphaned_runs(max_age_sec=3600.0)
        assert collected == 1
        reaped = [r for r in rec.rows if r.get("kind") == "run_reaped"]
        assert len(reaped) == 1
        meta = reaped[0].get("meta")
        assert isinstance(meta, dict) and isinstance(meta.get("age_sec"), int)
        assert meta["age_sec"] >= 3600


class TestM6StageGuard:
    def test_guard_thresholds_and_window_prune(self) -> None:
        # the zombie leg stops first (max 1)
        zombie_guard = StageGuard(
            cap_overrun_max_per_window=99, zombie_max_per_window=1, window_sec=100.0
        )
        assert zombie_guard.record("zombie", now=1.0) is False  # 1 <= max
        assert zombie_guard.record("zombie", now=2.0) is True  # 2 > 1 → STOP
        assert zombie_guard.stopped
        # the latch is one-shot: further breaches report False
        assert zombie_guard.record("cap", now=3.0) is False
        assert zombie_guard.record("cap", now=4.0) is False
        assert zombie_guard.record("cap", now=5.0) is False  # already stopped
        # the cap leg on a FRESH guard (max 2)
        cap_guard = StageGuard(
            cap_overrun_max_per_window=2, zombie_max_per_window=99, window_sec=100.0
        )
        assert cap_guard.record("cap", now=3.0) is False
        assert cap_guard.record("cap", now=4.0) is False
        assert cap_guard.record("cap", now=5.0) is True
        # the window slides: ancient events prune away (no reset latch
        # on counters — the STOP latch itself is the sticky part)
        fresh = StageGuard(cap_overrun_max_per_window=1, zombie_max_per_window=1, window_sec=10.0)
        fresh.record("cap", now=0.0)
        assert fresh.record("cap", now=1000.0) is False  # the old event pruned

    def test_m6_stop_is_not_the_kill_switch(self) -> None:
        """The M6 stop refuses runs with the fallback envelope and the
        ``m6_stage_stop`` stop reason; the A-13 latch stays CLEAN — a
        policy corridor, not a security alarm."""
        rec = _EventRecorder()
        bridge = _bridge(events=rec)
        bridge.guard = StageGuard(
            cap_overrun_max_per_window=0, zombie_max_per_window=10, window_sec=300.0
        )
        bridge.guard.record("cap")  # 1 > 0 → stop
        assert bridge.guard.stopped
        assert not bridge.kill_switch.tripped
        outcome = asyncio.run(bridge.run("return 1;"))
        assert outcome.envelope.status == "error"
        assert outcome.envelope.reason == "sandbox_missing"
        assert outcome.envelope.detail == "m6_stage_stop"
        fallbacks = rec.metas("fallback")
        assert fallbacks and fallbacks[0]["stop_reason"] == "m6_stage_stop"
        assert "kill_switch" not in rec.kinds()

    async def test_zombie_repeats_counted_per_run(self) -> None:
        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            return {"n": 1}

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder())
        ctx = _ctx()
        for _ in range(3):  # the same call three times in ONE run
            await bridge._bridge_call(ctx, "vesma_stats", {}, stop=_noop_stop)
        # repeats beyond the first = 2 zombies (the cache serves them,
        # but the PATHOLOGY is still counted)
        assert bridge.stats.zombie_repeats == 2


# ── the batch envelope (the «1-3 messages» server half) ───────────────────────


class TestBatchExecutor:
    async def test_batch_happy_path_with_cache(self) -> None:
        count = {"n": 0}

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            count["n"] += 1
            return {"verb": verb, "n": count["n"]}

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder())
        outcome = await bridge.run_batch(
            [
                {"verb": "vesma_stats", "args": {}},
                {"verb": "vesma_list_tags", "args": {}},
                {"verb": "vesma_stats", "args": {}},  # duplicate → cache
            ]
        )
        assert outcome.envelope.status == "ok"
        assert outcome.envelope.run_id
        assert outcome.summary == {"total": 3, "ok": 3, "failed": 0, "cached": 1}
        assert [r.verb for r in outcome.results] == [
            "vesma_stats",
            "vesma_list_tags",
            "vesma_stats",
        ]
        assert outcome.results[2].cached
        assert count["n"] == 2  # the duplicate never re-executed

    async def test_batch_op_failure_does_not_abort(self) -> None:
        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            if verb == "vesma_retrieve":
                raise ValueError("unknown hash")
            return {"ok": True}

        bridge = _bridge(dispatch=dispatch, events=_EventRecorder())
        outcome = await bridge.run_batch(
            [
                {"verb": "vesma_stats", "args": {}},
                {"verb": "vesma_retrieve", "args": {"hash": "x"}},
                {"verb": "vesma_list_tags", "args": {}},
            ]
        )
        assert outcome.envelope.status == "ok"
        assert outcome.summary["failed"] == 1
        assert outcome.results[1].ok is False
        assert outcome.results[1].error == "ValueError"  # bounded class slug
        assert outcome.results[2].ok is True

    async def test_batch_mutation_journals(self) -> None:
        rec = _EventRecorder()

        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            return {"id": "mem-1"}

        bridge = _bridge(dispatch=dispatch, events=rec)
        outcome = await bridge.run_batch(
            [{"verb": "vesma_add", "args": {"content": "x", "tags": ["project:p"]}}]
        )
        assert outcome.envelope.status == "ok"
        rows = [r for r in rec.rows if r.get("kind") == "tool_call"]
        assert len(rows) == 1 and rows[0]["verb"] == "vesma_add"
        assert outcome.results[0].ok

    async def test_batch_shape_and_cap_refusals(self) -> None:
        bridge = _bridge(events=_EventRecorder())
        bad = await bridge.run_batch([{"verb": 1, "args": {}}])
        assert bad.envelope.reason == "protocol_error"
        assert bad.envelope.detail == "batch_op_shape"
        notlist = await bridge.run_batch({"verb": "vesma_stats"})  # type: ignore[arg-type]
        assert notlist.envelope.detail == "batch_not_list"
        bridge.caps.max_batch_ops = 2
        over = await bridge.run_batch([{"verb": "vesma_stats", "args": {}} for _ in range(3)])
        assert over.envelope.reason == "cap_violation" and over.envelope.detail == "batch_ops"
        assert over.summary["total"] == 0

    async def test_batch_egress_op_aborts_with_partial(self) -> None:
        async def dispatch(verb: str, args: dict[str, Any]) -> Any:
            return {"ok": True}

        rec = _EventRecorder()
        bridge = _bridge(dispatch=dispatch, events=rec)
        outcome = await bridge.run_batch(
            [
                {"verb": "vesma_stats", "args": {}},
                {"verb": "vesma_ingest_url", "args": {"url": "https://x"}},  # excluded class
            ]
        )
        assert outcome.envelope.status == "error"
        assert outcome.envelope.reason == "kill_switch"
        assert outcome.summary["total"] == 1  # the ops before the abort
        assert bridge.kill_switch.tripped

    async def test_batch_refused_when_guard_stopped(self) -> None:
        bridge = _bridge(events=_EventRecorder())
        bridge.guard = StageGuard(
            cap_overrun_max_per_window=0, zombie_max_per_window=0, window_sec=300.0
        )
        bridge.guard.record("zombie")
        outcome = await bridge.run_batch([{"verb": "vesma_stats", "args": {}}])
        assert outcome.envelope.reason == "sandbox_missing"
        assert outcome.envelope.detail == "m6_stage_stop"

    async def test_batch_refused_when_switch_tripped(self) -> None:
        bridge = _bridge(events=_EventRecorder())
        bridge.kill_switch.trip("scan_refuse")
        outcome = await bridge.run_batch([{"verb": "vesma_stats", "args": {}}])
        assert outcome.envelope.reason == "kill_switch"


# ── the tool seam: operations mode + the partial key ──────────────────────────


class TestHandlerSeam:
    async def test_operations_mode_returns_batch_envelope(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.mcp_server import call_tool

        mgr = MagicMock()
        settings = MagicMock()
        settings.codemode.enabled = True
        settings.codemode.execution_stage = "on"  # the FAKE unlocks the live branch
        settings.codemode.enabled_agents = ["seam-agent"]  # the per-agent policy gate
        mgr.settings = settings
        mgr.record_codemode_event = _EventRecorder()
        monkeypatch.setattr("vesma.mcp_server.get_manager", lambda: mgr)

        class _FakeBridge:
            async def run_batch(self, operations, *, wall_time_sec=None):
                from vesma.codemode import ok_run
                from vesma.codemode_bridge import BatchOpResult, BatchOutcome

                return BatchOutcome(
                    envelope=ok_run("batch-run-1"),
                    results=[BatchOpResult(verb="vesma_stats", ok=True, value={"ok": 1})],
                    summary={"total": 1, "ok": 1, "failed": 0, "cached": 0},
                )

        monkeypatch.setattr("vesma.mcp_server._get_codemode_bridge", lambda: _FakeBridge())
        from tests.test_codemode_stage_policy import as_agent

        with as_agent("seam-agent"):
            result = await call_tool(
                "vesma_code", {"operations": [{"verb": "vesma_stats", "args": {}}]}
            )
        envelope = json.loads(result[0].text)
        assert envelope["status"] == "ok"
        assert envelope["run_id"] == "batch-run-1"
        assert envelope["summary"] == {"total": 1, "ok": 1, "failed": 0, "cached": 0}
        assert envelope["results"][0]["verb"] == "vesma_stats"
        assert "partial" not in envelope

    async def test_sandbox_partial_key_is_additive(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The four-key envelope shape stays fixed; ``partial`` is an
        ADDITIVE key on error envelopes (the harness reads it only when
        present)."""
        from vesma.mcp_server import call_tool

        mgr = MagicMock()
        settings = MagicMock()
        settings.codemode.enabled = True
        settings.codemode.execution_stage = "on"
        settings.codemode.enabled_agents = ["seam-agent"]  # the per-agent policy gate
        mgr.settings = settings
        mgr.record_codemode_event = _EventRecorder()
        monkeypatch.setattr("vesma.mcp_server.get_manager", lambda: mgr)

        class _FakeBridge:
            async def run(self, code, *, wall_time_sec=None):
                from vesma.codemode import error_run
                from vesma.codemode_bridge import RunOutcome

                return RunOutcome(
                    envelope=error_run("run-9", "cap_violation", "wall_time"),
                    partial={"note": "executed_partially", "executed": []},
                )

        monkeypatch.setattr("vesma.mcp_server._get_codemode_bridge", lambda: _FakeBridge())
        from tests.test_codemode_stage_policy import as_agent

        with as_agent("seam-agent"):
            result = await call_tool("vesma_code", {"code": "return 1"})
        envelope = json.loads(result[0].text)
        assert set(envelope) == {"status", "reason", "run_id", "detail", "partial"}
        assert envelope["partial"]["note"] == "executed_partially"

    async def test_manifest_documents_operations_mode(self) -> None:
        from vesma.mcp_server import list_tools

        tools = await list_tools()
        tool = next(t for t in tools if t.name == "vesma_code")
        assert "operations" in tool.input_schema["properties"]
        assert "required" not in tool.input_schema
        for marker in ("operations", "partial", "[MUTATION]"):
            assert marker in tool.description
        ops_schema = tool.input_schema["properties"]["operations"]
        assert ops_schema["items"]["required"] == ["verb", "args"]


# ── schema: the wave-2 meta keys + stop reasons ───────────────────────────────


class TestSchemaExtensions:
    def test_meta_allowlist_carries_wave2_keys(self) -> None:
        assert {"cached", "late", "stop_reason"} <= CODEMODE_META_ALLOWLIST

    def test_validate_meta_wave2_values(self) -> None:
        ok = validate_codemode_meta({"cached": True, "late": False})
        assert ok == {"cached": True, "late": False}
        assert validate_codemode_meta({"stop_reason": "egress_attempt"}) == {
            "stop_reason": "egress_attempt"
        }
        assert validate_codemode_meta({"stop_reason": "m6_stage_stop"})
        # non-bool on a bool key refused
        assert validate_codemode_meta({"cached": 1}) is None
        assert validate_codemode_meta({"late": "yes"}) is None
        # unknown stop slug refused
        assert validate_codemode_meta({"stop_reason": "because"}) is None

    def test_stop_reasons_closed_set(self) -> None:
        assert set(CODEMODE_STOP_REASONS) == {
            "egress_attempt",
            "scan_refuse",
            "native_crash",
            "journal_missing",
            "m6_stage_stop",
        }


# ── config defaults (additive, born-final) ────────────────────────────────────


def test_config_wave2_defaults() -> None:
    from vesma.config import CodeModeConfig

    cfg = CodeModeConfig()
    assert cfg.cache_ttl_sec == 120
    assert cfg.cache_max_entries == 256
    assert cfg.max_batch_ops == 50
    assert cfg.m6_zombie_max_per_window == 10
    assert cfg.m6_cap_overrun_max_per_window == 20
    assert cfg.m6_window_sec == 300
    cache = IdempotencyCache(ttl_sec=float(cfg.cache_ttl_sec), max_entries=cfg.cache_max_entries)
    assert cache.enabled


# ── live legs: mutation parity + journal coverage + cache (isolated store) ────


@pytest.fixture
def mutation_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    codemode_runtime: Path,
) -> CodeModeBridge:
    """A REAL isolated manager + the REAL _dispatch behind the bridge.

    ISOLATION (the side-effect rule): the manager's vault/db/data live
    in tmp_path — sandbox mutations land NOWHERE near the prod store.
    """
    from vesma.config import Settings
    from vesma.manager import MemoryManager
    from vesma.mcp_server import _dispatch

    settings = Settings(
        **{
            "vesma": {
                "vault_path": str(tmp_path / "vault"),
                "data_dir": str(tmp_path / "data"),
                "db_name": "test.db",
            },
            "scanner": {"enabled": False},
        }
    )
    settings.resolve_paths()
    mgr = MemoryManager(settings)
    mock_embedder = MagicMock()
    mock_embedder.embed.return_value = [0.1] * 384
    mgr._embedder = mock_embedder
    monkeypatch.setattr("vesma.mcp_server.get_manager", lambda: mgr)

    launch = SandboxLaunch(
        runtime_path=codemode_runtime,
        expected_sha256=DENO_298_SHA256,
        v8_max_old_space_mb=256,
    )
    return CodeModeBridge(
        caps=BridgeCaps(wall_time_sec=30.0, per_call_timeout_sec=10.0, max_output_chars=200_000),
        launch=launch,
        dispatch=_dispatch,
        events=lambda **_kw: None,
        verbs=lambda **_kw: None,
        scratch_base=tmp_path,
    )


def _norm_ids(value: Any) -> Any:
    """Drop identity fields — mutation parity compares SHAPE + values,
    not generated ids (ids AND wall-clock stamps are generated)."""
    if isinstance(value, dict):
        return {
            k: (
                "<id>"
                if k in ("id", "memory_id", "usage_id", "checkpoint_id", "locked_at")
                else _norm_ids(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_norm_ids(v) for v in value]
    return value


async def _sandbox_call(bridge: CodeModeBridge, verb: str, args: dict[str, Any]) -> Any:
    """One sandboxed mutation call (the real deno child)."""
    outcome = await bridge.run(
        f"return await vesma.{_camel(verb)}({json.dumps(args, ensure_ascii=False)});",
        wall_time_sec=25,
    )
    assert outcome.envelope.status == "ok", outcome.envelope.to_dict()
    return outcome.output


class TestMutationParity:
    """Bridge vs direct dispatch — the §4.1 parity invariant extended to
    the mutation surfaces (shape parity; the ids are generated)."""

    async def test_parity_vesma_add(
        self, mutation_env: CodeModeBridge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.mcp_server import _dispatch

        args = {
            "content": "parity probe add — wave 2",
            "tags": ["project:parity", "agent:parity-agent", "vesma:learning"],
            "title": "parity-add",
        }
        direct = await _dispatch("vesma_add", dict(args))
        sandboxed = await _sandbox_call(mutation_env, "vesma_add", args)
        assert isinstance(direct, (str, dict)) and isinstance(sandboxed, (str, dict))
        if isinstance(direct, str):
            assert sandboxed == direct
            return
        assert isinstance(sandboxed, dict)
        assert set(_norm_ids(direct)) == set(_norm_ids(sandboxed))
        assert _norm_ids(direct) == _norm_ids(sandboxed)

    async def test_parity_vesma_save_context(
        self, mutation_env: CodeModeBridge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.mcp_server import _dispatch

        # DIFFERENT payloads per leg: the server DEDUPES an identical
        # checkpoint («Duplicate checkpoint…» is state evolution, not a
        # bridge artifact) — parity compares the same STATE (a fresh
        # save) on both sides.
        direct = await _dispatch(
            "vesma_save_context", {"project": "parity", "goals": "wave-2 parity direct leg"}
        )
        sandboxed = await _sandbox_call(
            mutation_env,
            "vesma_save_context",
            {"project": "parity", "goals": "wave-2 parity sandbox leg"},
        )
        prefix = "✅ Context saved (id="
        assert isinstance(direct, str) and direct.startswith(prefix)
        assert isinstance(sandboxed, str) and sandboxed.startswith(prefix)

    async def test_parity_vesma_tags_dry_run(
        self, mutation_env: CodeModeBridge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.mcp_server import _dispatch

        args = {"action": "rename", "from_prefix": "gcw:", "to_prefix": "vesma:", "dry_run": True}
        direct = await _dispatch("vesma_tags", dict(args))
        sandboxed = await _sandbox_call(mutation_env, "vesma_tags", args)
        d = json.loads(direct) if isinstance(direct, str) else direct
        s = json.loads(sandboxed) if isinstance(sandboxed, str) else sandboxed
        assert _norm_ids(d) == _norm_ids(s)

    async def test_parity_vesma_workflow_set_get(
        self, mutation_env: CodeModeBridge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.mcp_server import _dispatch

        # a FRESH target memory per leg: workflow set is STATEFUL
        # (recorded/from_status/idempotent reflect the transition) —
        # parity compares the SAME transition from the same initial
        # state, not the second+ application of one transition.
        async def _fresh_row(content: str) -> str:
            added = await _dispatch(
                "vesma_add",
                {
                    "content": content,
                    "tags": ["project:parity", "agent:parity-agent", "vesma:decision"],
                },
            )
            added_d = json.loads(added) if isinstance(added, str) else added
            mem_id = added_d["id"] if isinstance(added_d, dict) else None
            assert mem_id, f"add returned no id: {added_d!r}"
            return str(mem_id)

        direct_target = await _fresh_row("workflow parity direct row")
        sandbox_target = await _fresh_row("workflow parity sandbox row")
        set_args = {
            "memory_id": direct_target,
            "action": "set",
            "to": "in-progress",
            "actor": "parity-agent",
            "reason": "parity probe",
        }
        direct_set = await _dispatch("vesma_workflow", dict(set_args))
        sandbox_set = await _sandbox_call(
            mutation_env, "vesma_workflow", {**set_args, "memory_id": sandbox_target}
        )
        ds = json.loads(direct_set) if isinstance(direct_set, str) else direct_set
        ss = json.loads(sandbox_set) if isinstance(sandbox_set, str) else sandbox_set
        assert _norm_ids(ds) == _norm_ids(ss)
        direct_get = await _dispatch(
            "vesma_workflow", {"memory_id": direct_target, "action": "get"}
        )
        sandbox_get = await _sandbox_call(
            mutation_env, "vesma_workflow", {"memory_id": sandbox_target, "action": "get"}
        )
        dg = json.loads(direct_get) if isinstance(direct_get, str) else direct_get
        sg = json.loads(sandbox_get) if isinstance(sandbox_get, str) else sandbox_get
        assert _norm_ids(dg) == _norm_ids(sg)
        assert sg.get("workflow_status") == "in-progress"

    async def test_parity_vesma_compress(
        self, mutation_env: CodeModeBridge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vesma.mcp_server import _dispatch

        args = {"text": "compress me — " + ("parity payload " * 60)}
        direct = await _dispatch("vesma_compress", dict(args))
        sandboxed = await _sandbox_call(mutation_env, "vesma_compress", args)
        d = json.loads(direct) if isinstance(direct, str) else direct
        s = json.loads(sandboxed) if isinstance(sandboxed, str) else sandboxed
        assert _norm_ids(d) == _norm_ids(s)

    async def test_parity_vesma_usage_report(
        self, mutation_env: CodeModeBridge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The report ledger: fresh assemble rows on both sides, the
        responses compared with generated ids normalised (metrics_id,
        usage_id)."""
        from vesma.mcp_server import _dispatch, get_manager

        mgr = get_manager()
        # the vitals boundary records an ASSEMBLY-shaped result: the
        # project/session identity plus the stats block (without
        # "stats" it refuses — the async handle anti-poisoning rule)
        result = {
            "project": "parity",
            "session": "parity-sess",
            "stats": {"budget": {"candidates_tokens": 10}},
            "tokens_est": 42,
        }
        mid_direct = mgr.record_assemble_vitals(dict(result))
        mid_sandbox = mgr.record_assemble_vitals(dict(result))
        if not mid_direct or not mid_sandbox:
            pytest.skip("assemble vitals rows not creatable in this fixture")

        def _norm(value: Any) -> Any:
            if isinstance(value, dict):
                return {
                    k: ("<id>" if k in ("id", "memory_id", "usage_id", "metrics_id") else _norm(v))
                    for k, v in value.items()
                }
            if isinstance(value, list):
                return [_norm(v) for v in value]
            return value

        direct = await _dispatch(
            "vesma_usage_report", {"metrics_id": mid_direct, "block_ids_touched": []}
        )
        sandboxed = await _sandbox_call(
            mutation_env, "vesma_usage_report", {"metrics_id": mid_sandbox, "block_ids_touched": []}
        )
        d = json.loads(direct) if isinstance(direct, str) else direct
        s = json.loads(sandboxed) if isinstance(sandboxed, str) else sandboxed
        assert _norm(d) == _norm(s)

    async def test_parity_vesma_filter_error_class(
        self, mutation_env: CodeModeBridge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unknown memory id fails on BOTH sides with the same
        exception class (the wave-1 failure-parity rule)."""
        from vesma.mcp_server import _dispatch

        args = {"memory_id": "00000000-0000-0000-0000-000000000000"}
        try:
            direct = await _dispatch("vesma_filter", dict(args))
        except Exception as exc:
            outcome = await mutation_env.run(
                "try { return await vesma.filter(\n"
                "                 {memory_id: '00000000-0000-0000-0000-000000000000'}); }"
                " catch (e) { return { thrown: String(e.message) }; }",
                wall_time_sec=25,
            )
            assert outcome.envelope.status == "ok"
            assert outcome.output == {"thrown": type(exc).__name__}
            return
        sandboxed = await _sandbox_call(mutation_env, "vesma_filter", args)
        d = json.loads(direct) if isinstance(direct, str) else direct
        s = json.loads(sandboxed) if isinstance(sandboxed, str) else sandboxed
        assert _norm_ids(d) == _norm_ids(s)


class TestLiveJournalAndCache:
    async def test_mutation_journal_coverage_100_percent(
        self, mutation_env: CodeModeBridge, tmp_path: Path
    ) -> None:
        """The paired M5 invariant: EVERY mutation a sandbox run issues
        lands exactly one tool_call row with the run's run_id."""
        from vesma.metrics.sink import MetricsStore

        db = tmp_path / "sidecar.sqlite"
        store = MetricsStore(db)
        mutation_env.events = store.record_codemode_event
        run_id_holder: list[str] = []

        original_run = mutation_env.run

        async def run_and_capture(code: str, *, wall_time_sec: float | None = None):
            outcome = await original_run(code, wall_time_sec=wall_time_sec)
            run_id_holder.append(outcome.envelope.run_id)
            return outcome

        mutation_env.run = run_and_capture  # type: ignore[method-assign]
        outcome = await mutation_env.run(
            "await vesma.compress({text: '" + "x" * 600 + "'});\n"
            "await vesma.usageReport({metrics_id: 1, block_ids_touched: []});\n"
            "return 'done';",
            wall_time_sec=25,
        )
        assert outcome.envelope.status == "ok", outcome.envelope.to_dict()
        run_id = run_id_holder[0]
        import sqlite3

        c = sqlite3.connect(db)
        try:
            rows = c.execute(
                "SELECT kind, run_id, verb FROM codemode_events ORDER BY id"
            ).fetchall()
        finally:
            c.close()
        mutation_rows = [
            r for r in rows if r[0] == "tool_call" and r[2] in STUBBABLE_MUTATION_VERBS
        ]
        assert len(mutation_rows) == 2
        assert all(r[1] == run_id for r in mutation_rows)

    async def test_live_cache_hit_across_runs(self, mutation_env: CodeModeBridge) -> None:
        first = await mutation_env.run("return await vesma.stats({});", wall_time_sec=25)
        assert first.envelope.status == "ok"
        assert first.output is not None
        second = await mutation_env.run("return await vesma.stats({});", wall_time_sec=25)
        assert second.envelope.status == "ok"
        assert second.output == first.output
        assert mutation_env.stats.cache_hits >= 1

    async def test_live_workflow_force_trips_the_switch(self, mutation_env: CodeModeBridge) -> None:
        """The wire-level force drop, live: hostile code calls the host
        client directly (the stubs cannot be trusted as enforcement)."""
        outcome = await mutation_env.run(
            "return await __vesmaHost.call('vesma_workflow', "
            "{memory_id: 'm', action: 'set', force: true});",
            wall_time_sec=25,
        )
        assert outcome.envelope.status == "error"
        assert outcome.envelope.reason == "kill_switch"
        assert mutation_env.kill_switch.tripped
        assert mutation_env.kill_switch.reason == "egress_attempt"
