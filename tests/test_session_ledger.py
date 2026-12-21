"""VESMA-R14.1 — Session Context Ledger pin tests (archcom 2026-12-21).

The blocking pin contract (contract §2 REQUIRED invariant — five points,
SecE conditions 1-5, hygiene P0 set). Each test names the pin it holds:

* **Routing-exclusion x4+1** — processor queue (raw ledger never claimed,
  pin «не клеймится за N циклов»), vector leg (the ``surface`` marker +
  the ``exclude_surfaces`` store filter + the resolve-time mirror),
  knowledge legs (FTS post-filter + the ``include_raw`` widening + the
  graph edge leg), stats/``queue_depth``, and the promotion ban (raw is
  terminal; the only door is consolidation, R14.4).
* **Mint-strip** (SecE condition 2) — the server-minted
  ``metadata.ledger`` envelope is stripped on every client surface
  (generic create / update with merge-back / JSON import) and a ledger
  row is immutable through the generic update.
* **Redact-at-rest** (SecE condition 1) — a scan-hit persists the
  REDACTED form; the receipt hash — and ``ledger verify`` — are over
  the redacted bytes at rest.
* **Identity gate** (SecE condition 4) — strict ``(project, session)``:
  another session and another project both stay silent.
* **Audit** (SecE condition 5) — flush/serve journalling carries
  counters only.
* **Hygiene P0** — global byte backpressure (429-class), per-project
  opt-out, knob-off byte-identity, two-class rate limits (priority
  compact flush never deadlocks on the normal anti-spam), purge cascade
  (``purge → re-assemble → byte-clean``), lane budget share + block cap
  + anti-stickiness floor, provenance envelope shape.

All secrets below are obviously fake EXAMPLE-style values built from the
detector's own pattern catalogue (src/vesma/secrets_detector.py); real
credentials never appear in this file.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vesma.api import main as api_main
from vesma.api.main import app, lifespan
from vesma.assemble import build_session_ledger_provenance
from vesma.cli.import_ import _strip_imported_canon_line_keys
from vesma.config import Settings
from vesma.manager import MemoryManager
from vesma.models import MemoryCreate, MemoryStatus, MemoryUpdate
from vesma.session_ledger import (
    SOURCE_SESSION_LEDGER,
    LedgerBackpressureError,
    LedgerDisabledError,
    LedgerRateLimitError,
    content_hash,
    is_session_ledger_row,
    session_lane_recall,
)

# ── Fake (EXAMPLE-style) secret from the detector's own regexes ───────────────

FAKE_AWS_KEY = "AKIAEXAMPLEABCDEFGH1"

PROJECT = "led-proj"
OTHER_PROJECT = "led-other"
AGENT = "led-agent"
SESSION = "sess-led-1"
OTHER_SESSION = "sess-led-2"

ANCHOR = (
    "Opening snapshot of the unobtanium gateway deployment session. "
    "The service is configured through the deployment manifest and the "
    "access policies rotate quarterly per the security baseline."
)
DIFF_ONE = (
    "Diff one: deployed the gateway manifest to staging and rotated the "
    "access policy for the unobtanium gateway deployment."
)
DIFF_TWO = (
    "Diff two: the canary stage is green; the unobtanium gateway latency "
    "budget holds at p95 under the load profile."
)
SECRET_DIFF = f"Diff three: rotation material {FAKE_AWS_KEY} embedded in the log excerpt."


# ── Fixtures (the test_context_rewrite pattern) ───────────────────────────────


def _settings(
    tmp: Path,
    *,
    ledger_extra: dict[str, object] | None = None,
    vesma_extra: dict[str, object] | None = None,
) -> Settings:
    vesma_cfg: dict[str, object] = {
        "vault_path": str(tmp / "vault"),
        "data_dir": str(tmp / "data"),
        "db_name": "test.db",
    }
    vesma_cfg.update(vesma_extra or {})
    settings = Settings(
        vesma=vesma_cfg,
        scanner={"enabled": False},
        session_ledger=dict(ledger_extra or {}),
    )
    settings.resolve_paths()
    return settings


def _manager(settings: Settings) -> MemoryManager:
    mgr = MemoryManager(settings)
    mock_embedder = MagicMock()
    mock_embedder.embed.return_value = [0.1] * 384
    mgr._embedder = mock_embedder
    return mgr


@pytest.fixture
def manager() -> Iterator[MemoryManager]:
    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = _manager(_settings(Path(tmpdir)))
        yield mgr
        mgr.close()


@pytest.fixture
def tight_manager() -> Iterator[MemoryManager]:
    """Small hygiene knobs: 2 normal writes/min, tiny byte ceiling."""
    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = _manager(
            _settings(
                Path(tmpdir),
                ledger_extra={
                    "writes_per_minute_per_session": 2,
                    "writes_per_minute_per_project": 3,
                    "max_total_bytes": 2048,
                },
            )
        )
        yield mgr
        mgr.close()


@pytest.fixture
def rest_client(manager: MemoryManager) -> Iterator[TestClient]:
    """TestClient wired to the shared ``manager`` fixture."""
    api_main._manager = manager
    test_app = FastAPI(title="Ledger-Test", version="0.1.0", lifespan=lifespan)
    for route in app.routes:
        test_app.routes.append(route)
    with TestClient(test_app) as tc:
        yield tc
    api_main._manager = None


@pytest.fixture
def tight_rest_client(tight_manager: MemoryManager) -> Iterator[TestClient]:
    api_main._manager = tight_manager
    test_app = FastAPI(title="Ledger-Tight-Test", version="0.1.0", lifespan=lifespan)
    for route in app.routes:
        test_app.routes.append(route)
    with TestClient(test_app) as tc:
        yield tc
    api_main._manager = None


def _flush_session(
    mgr: MemoryManager, *, session: str = SESSION, project: str = PROJECT
) -> dict[str, Any]:
    receipt: dict[str, Any] = mgr.ledger_flush(
        project=project,
        agent=AGENT,
        session=session,
        anchor=ANCHOR,
        diffs=[DIFF_ONE, DIFF_TWO],
    )
    return receipt


# ── Flush basics: receipt, dedup, byte-verify over the redacted bytes ─────────


class TestFlushReceipt:
    def test_flush_stores_anchor_and_diffs_with_monotonic_seqs(
        self, manager: MemoryManager
    ) -> None:
        receipt = _flush_session(manager)
        assert receipt["status"] == "stored"
        assert receipt["stored"] == 3
        assert receipt["verified"] is True
        seqs = [(item["role"], item["seq"]) for item in receipt["items"]]
        assert seqs == [("anchor", 0), ("diff", 1), ("diff", 2)]

    def test_receipt_hash_is_over_the_stored_bytes(self, manager: MemoryManager) -> None:
        """Byte-verify receipt (contract §2): the hash is over the AT-REST bytes."""
        receipt = _flush_session(manager)
        for item in receipt["items"]:
            row = manager.sqlite.get(item["memory_id"])
            assert row is not None
            assert content_hash(row.content) == item["content_hash"]

    def test_dedup_re_delivery_writes_no_second_row(self, manager: MemoryManager) -> None:
        first = _flush_session(manager)
        redelivery = manager.ledger_flush(
            project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_ONE]
        )
        assert redelivery["status"] == "deduplicated"
        assert redelivery["deduplicated"] == 1
        assert redelivery["stored"] == 0
        assert first["stored"] == 3
        rows = manager.sqlite.ledger_rows(PROJECT, SESSION)
        assert len(rows) == 3

    def test_anchor_conflict_refused_loudly(self, manager: MemoryManager) -> None:
        _flush_session(manager)
        with pytest.raises(ValueError, match="anchor already exists"):
            manager.ledger_flush(
                project=PROJECT, agent=AGENT, session=SESSION, anchor="Another opening"
            )

    def test_redact_at_rest_persists_the_masked_form(self, manager: MemoryManager) -> None:
        """SecE condition 1: scan-hit → REDACTED form at rest, counters in metadata."""
        receipt = manager.ledger_flush(
            project=PROJECT, agent=AGENT, session=SESSION, diffs=[SECRET_DIFF]
        )
        item = receipt["items"][0]
        assert item["redactions"] == 1
        assert item["redacted_patterns"] == {"aws-key": 1}
        row = manager.sqlite.get(item["memory_id"])
        assert row is not None
        assert FAKE_AWS_KEY not in row.content
        assert "<REDACTED:aws-key>" in row.content
        envelope = row.metadata["ledger"]
        assert envelope["redactions"] == 1
        # The receipt hash verifies the REDACTED bytes, not the raw input.
        assert envelope["content_hash"] == content_hash(row.content)

    def test_no_federate_tag_on_every_row(self, manager: MemoryManager) -> None:
        receipt = _flush_session(manager)
        for item in receipt["items"]:
            row = manager.sqlite.get(item["memory_id"])
            assert row is not None
            assert "mnemos:no-federate" in row.tags
            assert "vesma:session" in row.tags

    def test_rows_enter_raw(self, manager: MemoryManager) -> None:
        receipt = _flush_session(manager)
        for item in receipt["items"]:
            row = manager.sqlite.get(item["memory_id"])
            assert row is not None
            assert row.status == MemoryStatus.RAW


# ── Routing-exclusion point 1: processor queue («не клеймится за N циклов») ───


class TestProcessorQueueExclusion:
    def test_run_pipeline_never_claims_a_ledger_row(self, manager: MemoryManager) -> None:
        """Pin: run_pipeline cycles never advance a ledger row out of raw."""
        receipt = _flush_session(manager)
        ledger_ids = [item["memory_id"] for item in receipt["items"]]
        # A normal raw row the pipeline CAN legitimately promote.
        normal = manager.add(
            MemoryCreate(content="A plain knowledge row about the gateway manifest."),
            project=PROJECT,
            agent=AGENT,
        )
        for _ in range(3):
            manager.run_pipeline(project=PROJECT, agent=AGENT, limit=50)
        for memory_id in ledger_ids:
            row = manager.sqlite.get(memory_id)
            assert row is not None
            assert row.status == MemoryStatus.RAW, (
                f"ledger row {memory_id[:8]} was claimed by run_pipeline (pin contract)"
            )
        # The normal row is untouched by the pin claim — it may advance.
        normal_row = manager.sqlite.get(normal.id)
        assert normal_row is not None

    def test_cluster_intake_excludes_ledger_rows(self, manager: MemoryManager) -> None:
        from vesma.pipeline.cluster import cluster_raw_memories

        receipt = _flush_session(manager)
        clusters = cluster_raw_memories(manager, project=PROJECT, agent=AGENT, limit=50)
        ledger_ids = {item["memory_id"] for item in receipt["items"]}
        for cluster in clusters:
            assert not ledger_ids.intersection(cluster.memory_ids)

    def test_publish_refuses_a_ledger_row(self, manager: MemoryManager) -> None:
        """Pin 5 — promotion ban: raw is terminal; the door is consolidation."""
        receipt = _flush_session(manager)
        memory_id = receipt["items"][1]["memory_id"]
        result = manager.publish(memory_id, skip_quality_check=True)
        assert result.published is False
        row = manager.sqlite.get(memory_id)
        assert row is not None
        assert row.status == MemoryStatus.RAW


# ── Routing-exclusion point 2: vector leg ─────────────────────────────────────


class TestVectorLegExclusion:
    def test_vector_metadata_stamps_the_surface_marker(self, manager: MemoryManager) -> None:
        receipt = _flush_session(manager)
        row = manager.sqlite.get(receipt["items"][0]["memory_id"])
        assert row is not None
        manager.upsert_embedding(row)  # defensive/manual path — normally never
        metadata = manager.vectors.get_metadata([row.id])[row.id]
        assert metadata["surface"] == SOURCE_SESSION_LEDGER

    def test_store_filter_drops_marked_vectors_pre_topk(self, manager: MemoryManager) -> None:
        receipt = _flush_session(manager)
        row = manager.sqlite.get(receipt["items"][0]["memory_id"])
        assert row is not None
        manager.upsert_embedding(row)
        embedding = manager.vectors.get_embeddings([row.id])[row.id]
        # Without the exclusion the vector participates (proves the setup).
        unfiltered = manager.vectors.search(embedding, limit=10, project=PROJECT)
        assert row.id in {mid for mid, _ in unfiltered}
        # With the ledger-surface exclusion it never enters the ranking.
        filtered = manager.vectors.search(
            embedding,
            limit=10,
            project=PROJECT,
            exclude_surfaces=frozenset({SOURCE_SESSION_LEDGER}),
        )
        assert row.id not in {mid for mid, _ in filtered}

    def test_search_vector_resolve_mirror_skips_ledger_rows(self, manager: MemoryManager) -> None:
        """Drifted vector (no marker) still cannot surface through the leg."""
        receipt = _flush_session(manager)
        row = manager.sqlite.get(receipt["items"][1]["memory_id"])
        assert row is not None
        # A stale/unmarked vector row — the resolve-time guard must drop it.
        manager.vectors.upsert(row.id, [0.2] * 384, {"project": PROJECT})
        results = manager.search("gateway manifest staging", project=PROJECT, include_raw=True)
        assert row.id not in {r.memory.id for r in results}


# ── Routing-exclusion point 3: knowledge legs (FTS + include_raw + graph) ─────


class TestKnowledgeLegExclusion:
    def test_search_never_surfaces_ledger_rows(self, manager: MemoryManager) -> None:
        _flush_session(manager)
        for kwargs in ({}, {"include_raw": True}, {"status": MemoryStatus.RAW}):
            results = manager.search("unobtanium gateway manifest", project=PROJECT, **kwargs)
            assert all(not is_session_ledger_row(r.memory) for r in results), (
                f"ledger row surfaced through search with {kwargs}"
            )

    def test_graph_edge_leg_never_routes_a_ledger_row(self, manager: MemoryManager) -> None:
        receipt = _flush_session(manager)
        ledger_id = receipt["items"][2]["memory_id"]
        anchor_row = manager.add(
            MemoryCreate(content="Unobtanium gateway manifest deployment notes, published."),
            project=PROJECT,
            agent=AGENT,
        )
        manager.publish(anchor_row.id, skip_quality_check=True)
        manager.add_memory_edge(anchor_row.id, ledger_id, kind="supersedes")
        results = manager.search("unobtanium gateway manifest", project=PROJECT)
        ids = {r.memory.id for r in results}
        assert anchor_row.id in ids  # the anchor of the edge surfaces
        assert ledger_id not in ids  # the ledger neighbour never does


# ── Routing-exclusion point 4: stats / queue_depth ────────────────────────────


class TestStatsExclusion:
    def test_ledger_rows_do_not_count_into_queue_depth(self, manager: MemoryManager) -> None:
        baseline = manager.stats()["processor"]["queue_depth"]
        _flush_session(manager)
        stats = manager.stats()
        assert stats["processor"]["queue_depth"] == baseline
        ledger = stats["session_ledger"]
        assert ledger["rows"] == 3
        assert ledger["bytes"] > 0
        assert ledger["enabled"] is True

    def test_health_redactions_count_without_content(self, manager: MemoryManager) -> None:
        manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, diffs=[SECRET_DIFF])
        ledger = manager.stats()["session_ledger"]
        assert ledger["redactions_total"] == 1


# ── Mint-strip (SecE condition 2) ─────────────────────────────────────────────


class TestMintStrip:
    def test_generic_create_strips_the_ledger_envelope(self, manager: MemoryManager) -> None:
        memory = manager.add(
            MemoryCreate(
                content="A forged-envelope row.",
                metadata={"source": SOURCE_SESSION_LEDGER, "ledger": {"session": "forged"}},
            ),
            project=PROJECT,
            agent=AGENT,
        )
        row = manager.sqlite.get(memory.id)
        assert row is not None
        assert "ledger" not in row.metadata
        assert not is_session_ledger_row(row)

    def test_generic_update_strips_and_merges_back(self, manager: MemoryManager) -> None:
        receipt = _flush_session(manager)
        memory_id = receipt["items"][0]["memory_id"]
        minted_row = manager.sqlite.get(memory_id)
        assert minted_row is not None
        minted_envelope = minted_row.metadata["ledger"]
        updated = manager.update(
            memory_id,
            MemoryUpdate(metadata={"attacker": "controlled", "ledger": {"session": "forged"}}),
        )
        assert updated is not None
        assert "attacker" in updated.metadata
        # The minted envelope survives (merge-back), the forged copy is gone.
        assert updated.metadata["ledger"] == minted_envelope

    def test_generic_update_cannot_edit_ledger_content(self, manager: MemoryManager) -> None:
        receipt = _flush_session(manager)
        memory_id = receipt["items"][0]["memory_id"]
        with pytest.raises(ValueError, match="immutable"):
            manager.update(memory_id, MemoryUpdate(content="rewritten by a client"))

    def test_import_strips_the_ledger_envelope(self) -> None:
        from vesma.models import Memory

        row = Memory(
            content="imported",
            tags=[],
            metadata={"ledger": {"session": "forged", "seq": 0, "role": "diff"}},
        )
        stripped = _strip_imported_canon_line_keys(row)
        assert "ledger" in stripped
        assert "ledger" not in row.metadata

    def test_trusted_flush_is_the_only_minter(self, manager: MemoryManager) -> None:
        receipt = _flush_session(manager)
        for item in receipt["items"]:
            row = manager.sqlite.get(item["memory_id"])
            assert row is not None
            assert isinstance(row.metadata.get("ledger"), dict)
            assert row.metadata["ledger"]["session"] == SESSION


# ── Session-lane: identity gate, provenance, budget, floor ───────────────────


class TestSessionLane:
    def test_identity_gate_same_project_other_session_is_silent(
        self, manager: MemoryManager
    ) -> None:
        _flush_session(manager)
        hits, meta = session_lane_recall(
            manager, project=PROJECT, session=OTHER_SESSION, query="unobtanium gateway"
        )
        assert hits == []
        assert meta["candidates"] == 0

    def test_identity_gate_other_project_is_silent(self, manager: MemoryManager) -> None:
        _flush_session(manager)
        hits, _meta = session_lane_recall(
            manager, project=OTHER_PROJECT, session=SESSION, query="unobtanium gateway"
        )
        assert hits == []

    def test_same_session_serves_hits_deterministically(self, manager: MemoryManager) -> None:
        _flush_session(manager)
        hits, meta = session_lane_recall(
            manager, project=PROJECT, session=SESSION, query="unobtanium gateway"
        )
        assert meta["served"] == len(hits)
        assert meta["candidates"] == 3
        # bm25 ranks by match strength (the anchor carries both terms);
        # the served order is DETERMINISTIC across calls (the H2 tail):
        # score desc, ties by seq desc (freshest first).
        scores = [score for _, score in hits]
        assert scores == sorted(scores, reverse=True)
        again, meta2 = session_lane_recall(
            manager, project=PROJECT, session=SESSION, query="unobtanium gateway"
        )
        assert [row.id for row, _ in again] == [row.id for row, _ in hits]
        assert meta2 == meta

    def test_assemble_serves_lane_blocks_with_the_contract_envelope(
        self, manager: MemoryManager
    ) -> None:
        _flush_session(manager)
        out = manager.assemble_context(
            session=SESSION, project=PROJECT, query="unobtanium gateway", budget=2048
        )
        lane_blocks = [b for b in out["blocks"] if b.get("lane") == "session"]
        assert lane_blocks, "same-session assemble served no lane blocks"
        provenance = lane_blocks[0]["provenance"]
        assert provenance.startswith("[mnemos:")
        assert "status=raw" in provenance
        assert f"origin={SOURCE_SESSION_LEDGER}" in provenance
        assert "seq=" in provenance
        assert "role=" in provenance
        # Tail-only: a session block never precedes a knowledge block.
        lane_positions = [i for i, b in enumerate(out["blocks"]) if b.get("lane") == "session"]
        non_lane = [i for i, b in enumerate(out["blocks"]) if b.get("lane") != "session"]
        assert max(lane_positions) > min(non_lane) if non_lane else True

    def test_assemble_other_session_serves_zero_lane_blocks(self, manager: MemoryManager) -> None:
        _flush_session(manager)
        out = manager.assemble_context(
            session=OTHER_SESSION, project=PROJECT, query="unobtanium gateway", budget=2048
        )
        assert not [b for b in out["blocks"] if b.get("lane") == "session"]
        assert "session_lane" not in out["stats"]

    def test_lane_budget_share_and_block_cap(self, manager: MemoryManager) -> None:
        """≤20% of the budget, ≤6 blocks, whole-block skipping."""
        manager.ledger_flush(
            project=PROJECT,
            agent=AGENT,
            session=SESSION,
            anchor=ANCHOR,
            diffs=[DIFF_ONE, DIFF_TWO, ANCHOR + " padded " * 20],
        )
        budget = 300
        out = manager.assemble_context(
            session=SESSION, project=PROJECT, query="unobtanium gateway", budget=budget
        )
        lane_blocks = [b for b in out["blocks"] if b.get("lane") == "session"]
        assert len(lane_blocks) <= 6
        lane_tokens = sum(b["tokens"] for b in lane_blocks)
        assert lane_tokens <= int(budget * 0.2) or not lane_blocks
        lane_stats = out["stats"].get("session_lane", {})
        if lane_stats.get("skipped_budget") or lane_stats.get("skipped_blocks"):
            assert lane_stats["budget_tokens"] == int(budget * 0.2)

    def test_no_explicit_query_stays_this_session_only(self, manager: MemoryManager) -> None:
        """No explicit query → the derived project-slug term matches through
        the indexed tag text (pre-existing store-wide FTS behavior); the
        lane then serves the session's own freshest rows — LEGAL (the
        strict identity gate bounds scope) — and NEVER another session's.
        """
        _flush_session(manager)
        _flush_session(manager, session=OTHER_SESSION)
        hits, meta = session_lane_recall(manager, project=PROJECT, session=SESSION, query=None)
        assert all(row.metadata["ledger"]["session"] == SESSION for row, _ in hits)
        assert meta["candidates"] <= 6

    def test_empty_store_lane_is_silent(self, manager: MemoryManager) -> None:
        out = manager.assemble_context(session=SESSION, project=PROJECT, budget=2048)
        assert not [b for b in out["blocks"] if b.get("lane") == "session"]
        assert "session_lane" not in out["stats"]

    def test_provenance_builder_shape(self, manager: MemoryManager) -> None:
        receipt = _flush_session(manager)
        row = manager.sqlite.get(receipt["items"][1]["memory_id"])
        assert row is not None
        line = build_session_ledger_provenance(row, "2026-12-21T00:00:00Z", project=PROJECT)
        assert line.startswith(f"[mnemos:{row.id}")
        assert "status=raw" in line
        assert "origin=session-ledger" in line
        assert "seq=1" in line
        assert "role=diff" in line
        assert line.endswith("retrieved=2026-12-21T00:00:00Z]")


# ── Hygiene P0: knob, opt-out, backpressure, rate limits, purge ──────────────


class TestKnobOffIdentity:
    def test_knob_off_refuses_flush(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = _manager(_settings(Path(tmpdir), ledger_extra={"enabled": False}))
            try:
                with pytest.raises(LedgerDisabledError):
                    mgr.ledger_flush(
                        project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_ONE]
                    )
            finally:
                mgr.close()

    def test_knob_off_assemble_is_byte_identical(self, manager: MemoryManager) -> None:
        """Pin: knob-off output == the ledger-absent pipeline, byte for byte."""
        baseline = manager.assemble_context(
            session=SESSION, project=PROJECT, query="unobtanium gateway", budget=2048
        )
        _flush_session(manager)
        manager.settings.session_ledger.enabled = False
        try:
            out = manager.assemble_context(
                session=SESSION, project=PROJECT, query="unobtanium gateway", budget=2048
            )
        finally:
            manager.settings.session_ledger.enabled = True
        assert out["text"] == baseline["text"]
        assert out["blocks"] == baseline["blocks"]
        assert out["stats"] == baseline["stats"]

    def test_per_project_opt_out(self, manager: MemoryManager) -> None:
        manager.ledger_set_project_enabled(project=PROJECT, enabled=False)
        with pytest.raises(LedgerDisabledError, match="per-project"):
            manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_ONE])
        # Other projects stay enabled.
        receipt = manager.ledger_flush(
            project=OTHER_PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_ONE]
        )
        assert receipt["status"] == "stored"
        manager.ledger_set_project_enabled(project=PROJECT, enabled=True)
        receipt = manager.ledger_flush(
            project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_TWO]
        )
        assert receipt["status"] == "stored"


class TestBackpressure:
    def test_global_byte_ceiling_is_429_class(self, tight_manager: MemoryManager) -> None:
        big = "x" * 3000
        with pytest.raises(LedgerBackpressureError, match="max_total_bytes"):
            tight_manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, diffs=[big])
        # Nothing was written by the refused batch.
        assert tight_manager.sqlite.ledger_rows(PROJECT, SESSION) == []

    def test_ceiling_recompute_on_purge(self, tight_manager: MemoryManager) -> None:
        receipt = tight_manager.ledger_flush(
            project=PROJECT, agent=AGENT, session=SESSION, anchor=ANCHOR
        )
        stored_bytes = receipt["bytes_stored"]
        assert 0 < stored_bytes < 2048
        tight_manager.ledger_purge(project=PROJECT, session=SESSION)
        assert int(tight_manager.sqlite.get_meta("ledger:bytes_total") or 0) == 0


class TestRateLimits:
    def test_normal_limit_refuses_batch_atomically(self, tight_manager: MemoryManager) -> None:
        # Session normal limit = 2 rows/min: anchor (1) then a 2-diff batch (2 > 1 left).
        tight_manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, anchor=ANCHOR)
        with pytest.raises(LedgerRateLimitError, match="normal"):
            tight_manager.ledger_flush(
                project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_ONE, DIFF_TWO]
            )
        # One-diff batch still fits the remaining budget.
        receipt = tight_manager.ledger_flush(
            project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_ONE]
        )
        assert receipt["status"] == "stored"

    def test_priority_class_has_its_own_buckets(self, tight_manager: MemoryManager) -> None:
        """The compact class never deadlocks on the normal anti-spam."""
        tight_manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, anchor=ANCHOR)
        with pytest.raises(LedgerRateLimitError):
            tight_manager.ledger_flush(
                project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_ONE, DIFF_TWO]
            )
        # Normal per-session bucket exhausted (1 written + 2 attempted) —
        # the compact class is checked ONLY against its own buckets.
        receipt = tight_manager.ledger_flush(
            project=PROJECT,
            agent=AGENT,
            session=SESSION,
            diffs=[DIFF_ONE],
            priority="compact",
        )
        assert receipt["status"] == "stored"
        row = tight_manager.sqlite.get(receipt["items"][0]["memory_id"])
        assert row is not None
        assert row.metadata["ledger"]["priority"] == "compact"

    def test_dedup_consumes_no_quota(self, tight_manager: MemoryManager) -> None:
        tight_manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, anchor=ANCHOR)
        # Redelivery writes nothing and burns no quota — repeat freely.
        for _ in range(5):
            receipt = tight_manager.ledger_flush(
                project=PROJECT, agent=AGENT, session=SESSION, anchor=ANCHOR
            )
            assert receipt["status"] == "deduplicated"


class TestVerify:
    def test_verify_ok_on_fresh_flush(self, manager: MemoryManager) -> None:
        _flush_session(manager)
        result = manager.ledger_verify(project=PROJECT, session=SESSION)
        assert result["ok"] is True
        assert result["rows"] == 3
        assert result["mismatches"] == []
        assert result["has_anchor"] is True
        assert result["seqs_unique"] is True

    def test_verify_detects_a_tampered_row(self, manager: MemoryManager) -> None:
        receipt = _flush_session(manager)
        memory_id = receipt["items"][1]["memory_id"]
        row = manager.sqlite.get(memory_id)
        assert row is not None
        row.content = row.content + " tampered tail"
        manager.sqlite.save(row)
        result = manager.ledger_verify(project=PROJECT, session=SESSION)
        assert result["ok"] is False
        assert any(m["memory_id"] == memory_id for m in result["mismatches"])


class TestPurgeCascade:
    def test_purge_then_reassemble_is_byte_clean(self, manager: MemoryManager) -> None:
        """Pin: purge rows → re-assemble → byte-clean (no lane traces)."""
        clean = manager.assemble_context(
            session=SESSION, project=PROJECT, query="unobtanium gateway", budget=2048
        )
        _flush_session(manager)
        served = manager.assemble_context(
            session=SESSION, project=PROJECT, query="unobtanium gateway", budget=2048
        )
        assert [b for b in served["blocks"] if b.get("lane") == "session"]
        receipt = manager.ledger_flush(
            project=PROJECT, agent=AGENT, session=SESSION, diffs=[SECRET_DIFF]
        )
        secret_row_id = receipt["items"][0]["memory_id"]
        secret_row = manager.sqlite.get(secret_row_id)
        assert secret_row is not None
        manager.upsert_embedding(secret_row)
        assert manager.vectors.has(secret_row_id)

        result = manager.ledger_purge(project=PROJECT, session=SESSION)
        assert result["rows_deleted"] == 4
        assert result["vectors_deleted"] == 1

        after = manager.assemble_context(
            session=SESSION, project=PROJECT, query="unobtanium gateway", budget=2048
        )
        # Byte-clean: identical to the ledger-absent baseline, no stats key.
        assert after["text"] == clean["text"]
        assert after["blocks"] == clean["blocks"]
        assert "session_lane" not in after["stats"]
        # Storage cascade: rows, FTS, vectors, counters.
        assert manager.sqlite.ledger_rows(PROJECT, SESSION) == []
        assert not manager.vectors.has(secret_row_id)
        survivors = manager.search("unobtanium gateway", project=PROJECT, include_raw=True)
        assert all(not is_session_ledger_row(r.memory) for r in survivors)
        assert manager.stats()["session_ledger"]["rows"] == 0

    def test_purge_is_idempotent(self, manager: MemoryManager) -> None:
        _flush_session(manager)
        first = manager.ledger_purge(project=PROJECT, session=SESSION)
        assert first["rows_deleted"] == 3
        second = manager.ledger_purge(project=PROJECT, session=SESSION)
        assert second["rows_deleted"] == 0
        assert second["status"] == "ok"


# ── Surfaces: REST flush + audit shape ────────────────────────────────────────


class TestRestSurface:
    def test_flush_endpoint_stored(self, rest_client: TestClient) -> None:
        response = rest_client.post(
            "/context/ledger/flush",
            json={
                "project": PROJECT,
                "agent": AGENT,
                "session": SESSION,
                "anchor": ANCHOR,
                "diffs": [DIFF_ONE],
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "stored"
        assert body["verified"] is True
        assert len(body["items"]) == 2

    def test_flush_endpoint_validation_422(self, rest_client: TestClient) -> None:
        response = rest_client.post(
            "/context/ledger/flush",
            json={"project": PROJECT, "agent": AGENT, "session": SESSION},
        )
        assert response.status_code == 422

    def test_flush_endpoint_rate_limit_429(self, tight_rest_client: TestClient) -> None:
        # The per-SESSION normal limit = 2 rows/min trips first (the
        # tight fixture sets session=2 < project=3). Content must
        # differ across calls — identical re-deliveries DEDUP and
        # consume no quota by design.
        for i in range(2):
            ok = tight_rest_client.post(
                "/context/ledger/flush",
                json={
                    "project": PROJECT,
                    "agent": AGENT,
                    "session": SESSION,
                    "diffs": [f"Unique flush row number {i} about the gateway staging."],
                },
            )
            assert ok.status_code == 200
        limited = tight_rest_client.post(
            "/context/ledger/flush",
            json={
                "project": PROJECT,
                "agent": AGENT,
                "session": SESSION,
                "diffs": ["Unique flush row number 3 about the gateway staging."],
            },
        )
        assert limited.status_code == 429

    def test_flush_endpoint_disabled_409(self, rest_client: TestClient) -> None:
        manager = api_main._manager
        assert manager is not None
        manager.settings.session_ledger.enabled = False
        try:
            response = rest_client.post(
                "/context/ledger/flush",
                json={"project": PROJECT, "agent": AGENT, "session": SESSION, "anchor": ANCHOR},
            )
        finally:
            manager.settings.session_ledger.enabled = True
        assert response.status_code == 409

    def test_flush_endpoint_priority_class(self, tight_rest_client: TestClient) -> None:
        tight_rest_client.post(
            "/context/ledger/flush",
            json={"project": PROJECT, "agent": AGENT, "session": SESSION, "anchor": ANCHOR},
        )
        normal = tight_rest_client.post(
            "/context/ledger/flush",
            json={
                "project": PROJECT,
                "agent": AGENT,
                "session": SESSION,
                "diffs": [DIFF_ONE, DIFF_TWO],
            },
        )
        assert normal.status_code == 429
        priority = tight_rest_client.post(
            "/context/ledger/flush",
            json={
                "project": PROJECT,
                "agent": AGENT,
                "session": SESSION,
                "diffs": [DIFF_ONE],
                "priority": "compact",
            },
        )
        assert priority.status_code == 200


class TestAuditShape:
    def test_flush_journal_carries_counters_only(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[dict[str, object]] = []
        import vesma.audit as audit_mod

        monkeypatch.setattr(audit_mod, "log_ledger_audit", lambda entry: captured.append(entry))
        manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, diffs=[SECRET_DIFF])
        assert captured, "flush did not journal"
        entry = captured[-1]
        assert entry["action"] == "ledger.flush"
        assert entry["redactions"] == 1
        blob = str(entry)
        assert FAKE_AWS_KEY not in blob
        assert DIFF_ONE not in blob


# ── Config plane ──────────────────────────────────────────────────────────────


class TestConfigPlane:
    def test_defaults_match_the_contract(self) -> None:
        from vesma.config import SessionLedgerConfig

        cfg = SessionLedgerConfig()
        assert cfg.enabled is True
        assert cfg.ttl_days == 30
        assert cfg.lane_budget_share == 0.2
        assert cfg.lane_max_blocks == 6
        assert cfg.writes_per_minute_per_session == 60
        assert cfg.writes_per_minute_per_project == 600
        assert cfg.max_total_bytes > 0

    def test_ttl_config_plane_exists_without_a_worker(self, manager: MemoryManager) -> None:
        """R14.1 ships the TTL config plane; the cleanup worker is R14.4."""
        assert manager.settings.session_ledger.ttl_days == 30
