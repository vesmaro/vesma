"""VESMA-R14.7 — the sector template (C4) tests (archcom 2026-12-21,
verdict 7343829e; owner ratification 0148ef78).

Acceptance map (ratified contract invariant → test):

* sectors are VIEWS over the lanes, ZERO new SQL (the C1 discipline) →
  ``TestZeroNewSql`` (trace-callback statement count, sectors-on vs
  lanes-only on the same corpus)
* ASC append-only presentation of the deterministic lanes + byte-stable
  prefix on the add-a-rule-mid-session fixture → ``TestAppendOnlyPrefix``
  (the DESC knob-off control documents the flip is knob-gated)
* sector budgets 15/≥60/25 — S1/S3 hard caps, S2 the ≥60% residual →
  ``TestSectorBudgets`` (pure budget-stage partition, the
  ``TestBudgetOrderingUnit`` pattern of ``test_lanes.py``)
* KNOB-OFF identity — default off, zero new keys on the default path.
  The BYTE-for-BYTE pre-R14.7 output is pinned by the FROZEN fixtures of
  ``test_lanes.py::TestFlagOffEquivalence`` (captured from the pristine
  pre-lanes tree, re-captured only on registered acts) which must stay
  green with the sectors code present → ``TestKnobOffIdentity`` pins the
  shape half locally
* sectors require lanes → ``TestConfigGuard``
* SHA chain: pure unit vectors + the vitals sidecar projection, written
  ONLY via the existing ``record_assemble_vitals`` boundary (the M10a
  no-sidecar-write rule) → ``TestSectorChain``
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from vesma.assemble import _budget_stage, _Candidate
from vesma.config import SectorsConfig, Settings
from vesma.lanes import (
    SECTOR_ORDER,
    SECTOR_S1_SHARE,
    SECTOR_S3_SHARE,
    Lane,
    Sector,
    compute_sector_chain,
    deterministic_lane_results,
    lane_sort_key,
    sector_of,
    sector_sort_key,
)
from vesma.manager import MemoryManager
from vesma.metrics.schema import SIDECAR_FILENAME
from vesma.metrics.sink import _project_stage_stats
from vesma.models import Memory, MemoryCreate, MemorySource, MemoryStatus

PROJECT = "sec-proj"
AGENT = "sec-agent"
SESSION = "sess-r147"

RULE_1 = "House rule: always validate inputs at the boundary before use."
RULE_2 = "House rule: errors are typed and explicit, never bare except."
RULE_3 = "House rule: one observability hook per success and failure path."
DECISION_1 = (
    "Decision: the queue consumer is idempotent by (topic, key, window); "
    "retries are safe to replay."
)
KNOWLEDGE_A = (
    "Deployment notes for the ingest service: the manifest is read at "
    "boot, the workers scale horizontally, retries back off exponentially."
)


# ── Shared helpers (the test_lanes.py pattern) ────────────────────────────────


def _settings(tmp: Path, *, lanes_enabled: bool = False, sectors_enabled: bool = False) -> Settings:
    settings = Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        scanner={"enabled": False},
        lanes={"enabled": lanes_enabled},
        sectors={"enabled": sectors_enabled},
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
def sectors_manager() -> Iterator[MemoryManager]:
    """Lanes ON + sectors ON — the R14.7 treatment path."""
    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = _manager(_settings(Path(tmpdir), lanes_enabled=True, sectors_enabled=True))
        yield mgr
        mgr.close()


def _add(mgr: MemoryManager, content: str, tags: list[str]) -> Memory:
    memory = mgr.add(
        MemoryCreate(
            content=content,
            tags=tags,
            source=MemorySource.MCP,
            status=MemoryStatus.PUBLISHED,
        ),
        project=PROJECT,
        agent=AGENT,
    )
    # Distinct created_at stamps: the ASC/DESC presentation tests depend
    # on insertion order being observable (microsecond stamps can alias
    # on fast loops — space the adds out).
    time.sleep(0.002)
    return memory


def _governance_corpus(mgr: MemoryManager) -> dict[str, Memory]:
    """Two rules + one decision + one knowledge row, in that order."""
    rule_1 = _add(mgr, RULE_1, [f"project:{PROJECT}", "mnemos:rule"])
    decision = _add(mgr, DECISION_1, [f"project:{PROJECT}", "mnemos:decision"])
    rule_2 = _add(mgr, RULE_2, [f"project:{PROJECT}", "mnemos:rule"])
    knowledge = _add(mgr, KNOWLEDGE_A, [f"project:{PROJECT}", f"agent:{AGENT}", "mnemos:learning"])
    return {
        "rule_1": rule_1,
        "decision": decision,
        "rule_2": rule_2,
        "knowledge": knowledge,
    }


def _block_ids(result: dict[str, Any]) -> list[str]:
    return [str(b["memory_id"]) for b in result["blocks"]]


def _block_text(block: dict[str, Any]) -> str:
    """The exact bytes the budget stage joined into the assembled text."""
    return f"{block['provenance']}\n{block['content']}"


# ── Invariant 1: sectors are views, ZERO new SQL (C1) ─────────────────────────


class TestZeroNewSql:
    def test_sectors_add_zero_sql_statements(self) -> None:
        """The SQL statement count of a sectors-on assembly equals the
        lanes-only count on the same corpus: the sector view may re-sort
        and re-partition already-fetched rows, never query again."""

        def _count(*, sectors: bool) -> int:
            with tempfile.TemporaryDirectory() as tmpdir:
                mgr = _manager(_settings(Path(tmpdir), lanes_enabled=True, sectors_enabled=sectors))
                try:
                    _governance_corpus(mgr)
                    conn = mgr.sqlite._get_conn()
                    statements: list[str] = []

                    def _trace(sql: str) -> None:
                        statements.append(sql)

                    conn.set_trace_callback(_trace)
                    try:
                        mgr.assemble_context(session=SESSION, project=PROJECT)
                    finally:
                        conn.set_trace_callback(None)
                    return len(statements)
                finally:
                    mgr.close()

        lanes_only = _count(sectors=False)
        sectors_on = _count(sectors=True)
        assert sectors_on == lanes_only


# ── Invariant 2: ASC append-only lanes + byte-stable prefix ──────────────────


class TestAppendOnlyPrefix:
    def test_deterministic_lane_asc_view(self, sectors_manager: MemoryManager) -> None:
        """The ascending presentation re-sorts the FETCHED rows
        oldest-first — a stable view over the same DESC SQL."""
        added = [
            _add(sectors_manager, RULE_1, [f"project:{PROJECT}", "mnemos:rule"]),
            _add(sectors_manager, RULE_2, [f"project:{PROJECT}", "mnemos:rule"]),
            _add(sectors_manager, RULE_3, [f"project:{PROJECT}", "mnemos:rule"]),
        ]
        desc = deterministic_lane_results(sectors_manager, lane=Lane.RULES, project=PROJECT)
        asc = deterministic_lane_results(
            sectors_manager, lane=Lane.RULES, project=PROJECT, ascending=True
        )
        assert [m.id for m in desc] == [m.id for m in reversed(asc)]
        stamps = [m.created_at for m in asc]
        assert stamps == sorted(stamps)
        # oldest seeded row first — the append-only direction
        assert asc[0].id == added[0].id and asc[-1].id == added[-1].id

    def test_mid_session_rule_appends_prefix_stable(self, sectors_manager: MemoryManager) -> None:
        """THE acceptance fixture: a governance row added MID-SESSION
        lands at the END of its S1 lane segment; every byte before the
        insertion point survives (invalidation invariant: the suffix ≥
        the insertion point is what rebuilds, never the head)."""
        corpus = _governance_corpus(sectors_manager)
        before = sectors_manager.assemble_context(
            session=SESSION, project=PROJECT, query="deployment"
        )
        ids_before = _block_ids(before)
        # ASC baseline: rules render oldest-first (R1 before R2 — DESC
        # would flip them), then the decision, then knowledge.
        assert ids_before == [
            corpus["rule_1"].id,
            corpus["rule_2"].id,
            corpus["decision"].id,
            corpus["knowledge"].id,
        ]
        sectors_before = before["stats"]["sectors"]
        assert sectors_before["blocks_s1"] == 3

        # Same-session reassembly is byte-identical (cache discipline
        # intact: #282 session-stamp + stable sort, sectors composed).
        again = sectors_manager.assemble_context(
            session=SESSION, project=PROJECT, query="deployment"
        )
        assert again["text"] == before["text"]
        assert again["stats"]["sectors"]["chain_s1"] == sectors_before["chain_s1"]

        # A new rule arrives mid-session.
        new_rule = _add(sectors_manager, RULE_3, [f"project:{PROJECT}", "mnemos:rule"])
        after = sectors_manager.assemble_context(
            session=SESSION, project=PROJECT, query="deployment"
        )
        ids_after = _block_ids(after)
        assert ids_after == [
            corpus["rule_1"].id,
            corpus["rule_2"].id,
            new_rule.id,
            corpus["decision"].id,
            corpus["knowledge"].id,
        ]
        # Byte prefix: everything through the last pre-add S1 block is
        # untouched; the suffix from the insertion point rebuilt.
        prefix = "\n\n".join(_block_text(b) for b in before["blocks"][:2])
        assert after["text"].startswith(prefix)
        assert after["text"] != before["text"]
        # The chain moved at S1 (honest break at the insertion sector)
        assert after["stats"]["sectors"]["chain_s1"] != sectors_before["chain_s1"]

    def test_knob_off_desc_control_head_insertion(self) -> None:
        """The flip is KNOB-GATED: sectors-off keeps the exact pre-R14.7
        DESC presentation — the new rule lands at the lane's HEAD."""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = _manager(_settings(Path(tmpdir), lanes_enabled=True))
            try:
                corpus = _governance_corpus(mgr)
                before = mgr.assemble_context(session=SESSION, project=PROJECT, query="deployment")
                ids_before = _block_ids(before)
                assert ids_before[0] == corpus["rule_2"].id  # newest rule first
                new_rule = _add(mgr, RULE_3, [f"project:{PROJECT}", "mnemos:rule"])
                after = mgr.assemble_context(session=SESSION, project=PROJECT, query="deployment")
                assert _block_ids(after) == [new_rule.id, *ids_before]
            finally:
                mgr.close()


# ── Invariant 3: sector budgets 15/≥60/25 ─────────────────────────────────────


def _cand(lane: str, score: float, content: str) -> _Candidate:
    return _Candidate(
        memory=Memory(content=content, status=MemoryStatus.PUBLISHED, project=PROJECT),
        score=score,
        search_type="lane",
        content_type="prose",
        content=content,
        lane=lane,
    )


def _interleaved_sector_candidates() -> list[_Candidate]:
    """Deterministically interleaved mixed-lane candidates: heavy rules
    and session blocks (demand ≫ their caps), tiny knowledge blocks
    (pack tightly under the S2 residual), one future-lane block."""
    big = "stable candidate payload " * 10
    tiny_prefix = "know-"
    rules = [_cand("rules", 1.0, f"{big} rule-{i}") for i in range(30)]
    knowledge = [_cand("knowledge", 0.01, f"{tiny_prefix}{i}") for i in range(30)]
    session = [_cand("session", 1.0, f"{big} sess-{i}") for i in range(10)]
    peer = [_cand("peer", 1.0, f"{big} peer")]  # unknown future lane → S3
    interleaved: list[_Candidate] = []
    for i in range(30):
        interleaved.append(rules[i])
        interleaved.append(knowledge[i])
        if i < 10:
            interleaved.append(session[i])
    interleaved.extend(peer)
    return interleaved


class TestSectorBudgets:
    def test_caps_and_residual_floor(self) -> None:
        """S1 ≤ 15% and S3 ≤ 25% are HARD caps; S2 spends the residual
        (S3's share held back) — at least the 60% floor when demand
        exists; the global budget is never oversubscribed; the sector
        sequence is S1 → S2 → S3 regardless of recall interleaving."""
        blocks, _texts, stats = _budget_stage(
            _interleaved_sector_candidates(),
            budget=1000,
            project=PROJECT,
            retrieved_iso="2026-12-27T00:00:00+00:00",
            lanes_enabled=True,
            sectors_enabled=True,
        )
        s = stats["sectors"]
        assert s["tokens_s1"] <= int(1000 * SECTOR_S1_SHARE)
        assert s["tokens_s3"] <= int(1000 * SECTOR_S3_SHARE)
        # demand ≫ cap in every sector → the caps actually bind
        assert s["skipped_s1"] > 0 and s["skipped_s3"] > 0
        # S2 floor: ≥60% of the budget spent (tiny blocks pack the cap)
        assert s["tokens_s2"] >= int(1000 * 0.60) - 100
        assert s["tokens_s1"] + s["tokens_s2"] + s["tokens_s3"] <= 1000
        order = [str(b["sector"]) for b in blocks]
        sector_rank = {"s1": 0, "s2": 1, "s3": 2}
        ranks = [sector_rank[value] for value in order]
        assert ranks == sorted(ranks)
        assert order[0] == "s1" and order[-1] == "s3"
        # chain keys ride the same stats dict
        for key in ("chain_s1", "chain_s2", "chain_s3"):
            assert len(s[key]) == 16

    def test_sector_view_is_monotone_over_lanes(self) -> None:
        """(sector, lane, score) composes WITHOUT reshuffling: the
        sector-sorted order equals the lanes-only order (the sector view
        partitions the sequence, it never reorders it); unknown lanes
        land in S3."""
        lanes = ["session", "knowledge", "peer", "rules", "decisions", "synthesized"]
        by_lane = sorted(lanes, key=lane_sort_key)
        sector_indices = [SECTOR_ORDER.index(sector_of(lane)) for lane in by_lane]
        assert sector_indices == sorted(sector_indices)
        assert sector_of("peer") == Sector.S3_PER_TURN
        candidates = [_cand(lane, 1.0, f"c-{lane}-{i}") for i, lane in enumerate(lanes)]
        lane_ordered = sorted(candidates, key=lambda c: (*lane_sort_key(c.lane), -c.score))
        sector_ordered = sorted(candidates, key=lambda c: (*sector_sort_key(c.lane), -c.score))
        assert [c.content for c in sector_ordered] == [c.content for c in lane_ordered]


# ── Invariant 6/7: knob-off identity + default off ────────────────────────────


class TestKnobOffIdentity:
    def test_sectors_knob_defaults_off(self) -> None:
        assert SectorsConfig().enabled is False

    def test_settings_default_carries_sectors_off(self, tmp_path: Path) -> None:
        assert _settings(tmp_path).sectors.enabled is False

    def test_knob_off_keeps_pre_r147_shape(self) -> None:
        """Sectors-off: no ``sectors`` stats key, no ``sector`` block
        field, no budget-stage sector bookkeeping — the pre-R14.7 result
        shape (byte identity itself rides the frozen fixtures of
        ``test_lanes.py::TestFlagOffEquivalence``)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = _manager(_settings(Path(tmpdir), lanes_enabled=True))
            try:
                _governance_corpus(mgr)
                result = mgr.assemble_context(session=SESSION, project=PROJECT)
                assert "sectors" not in result["stats"]
                assert "sectors" not in result["stats"]["budget"]
                assert all("sector" not in b for b in result["blocks"])
            finally:
                mgr.close()


# ── sectors require lanes ─────────────────────────────────────────────────────


class TestConfigGuard:
    def test_sectors_without_lanes_is_refused(self) -> None:
        """A sector is a VIEW over the lane structure — without lanes
        there are no S1/S2 legs to compose; refused at the point of use
        (the lanes/type_boost mutex discipline)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = _manager(_settings(Path(tmpdir), lanes_enabled=False, sectors_enabled=True))
            try:
                with pytest.raises(AssertionError, match="requires"):
                    mgr.assemble_context(session=SESSION, project=PROJECT)
            finally:
                mgr.close()


# ── Invariant 5: the keyed chain (pure unit + boundary-only write) ────────────


class TestSectorChain:
    def test_chain_unit_vectors_keyed_fold(self) -> None:
        """The fold is HMAC-SHA256 keyed with the per-install hkey (the
        fingerprint precedent): chain_sN = HMAC(key, prev || segment)."""
        key = bytes(range(32))
        chain = compute_sector_chain(["a", "b", "c"], ["s1", "s2", "s3"], key=key)
        d1 = hmac.new(key, b"a", hashlib.sha256).digest()
        assert chain["s1"] == d1.hex()[:16]
        d2 = hmac.new(key, d1 + b"b", hashlib.sha256).digest()
        assert chain["s2"] == d2.hex()[:16]
        d3 = hmac.new(key, d2 + b"c", hashlib.sha256).digest()
        assert chain["s3"] == d3.hex()[:16]

    def test_chain_is_keyed_not_a_plain_digest(self) -> None:
        """SecEng P3#1: a different key yields a different chain, and the
        first link is NOT the unkeyed sha256 of the segment — the
        offline oracle of the stable prefix bytes is closed."""
        content = ["prefix-bytes-a", "prefix-bytes-b"]
        chain_a = compute_sector_chain(content, ["s1", "s2"], key=bytes(32))
        chain_b = compute_sector_chain(content, ["s1", "s2"], key=b"k" * 32)
        assert chain_a["s1"] != chain_b["s1"]
        assert chain_a["s1"] != hashlib.sha256(content[0].encode()).hexdigest()[:16]
        # same key → same chain (deterministic for one install)
        assert chain_a == compute_sector_chain(content, ["s1", "s2"], key=bytes(32))

    def test_chain_requires_non_empty_key(self) -> None:
        with pytest.raises(ValueError, match="non-empty bytes"):
            compute_sector_chain(["a"], ["s1"], key=b"")

    def test_chain_s3_change_preserves_upstream(self) -> None:
        base = compute_sector_chain(["a", "b", "c"], ["s1", "s2", "s3"], key=b"k" * 32)
        other = compute_sector_chain(["a", "b", "X"], ["s1", "s2", "s3"], key=b"k" * 32)
        assert base["s1"] == other["s1"] and base["s2"] == other["s2"]
        assert base["s3"] != other["s3"]

    def test_sink_gate_drops_drifted_chain_format(self) -> None:
        """SecEng P3#2: the sink projection admits chain values ONLY in
        the produced format (16 lowercase hex) — a hypothetical future
        producer drift is refused at the gate, not just by a test."""
        good = "a" * 16
        projected = _project_stage_stats({"sectors": {"chain_s1": good}})
        assert projected["sectors.chain_s1"] == good
        for drifted in ("Z" * 16, "a" * 17, "a" * 15, "0x1234567890abcdef", "a" * 16 + " "):
            projected = _project_stage_stats({"sectors": {"chain_s1": drifted}})
            assert "sectors.chain_s1" not in projected

    def test_chain_recorded_only_at_the_boundary(self, tmp_path: Path) -> None:
        """M10a: the pipeline computes the chain into stats and writes
        NOTHING; the sidecar row appears only after the boundary call
        (``record_assemble_vitals``), projected through the sink
        allowlist."""
        settings = _settings(tmp_path, lanes_enabled=True, sectors_enabled=True)
        mgr = _manager(settings)
        try:
            _governance_corpus(mgr)
            result = mgr.assemble_context(session=SESSION, project=PROJECT)
            db = settings.vesma.data_dir / SIDECAR_FILENAME
            assert not db.exists()  # the pipeline wrote no sidecar
            metrics_id = mgr.record_assemble_vitals(result)
            assert metrics_id is not None
            assert db.exists()
            conn = sqlite3.connect(db)
            try:
                rows = conn.execute(
                    "SELECT stage_stats_json FROM assemble_metrics WHERE id=?",
                    (metrics_id,),
                ).fetchall()
            finally:
                conn.close()
            assert len(rows) == 1
            projected = json.loads(rows[0][0])
            for key in (
                "sectors.blocks_s1",
                "sectors.tokens_s1",
                "sectors.skipped_s1",
                "sectors.chain_s1",
                "sectors.chain_s3",
            ):
                assert key in projected
            hex_chain = projected["sectors.chain_s1"]
            assert len(hex_chain) == 16
            assert all(c in "0123456789abcdef" for c in hex_chain)
            # the sidecar chain IS the pipeline's chain (same value,
            # carried through the allowlisted projection)
            assert hex_chain == result["stats"]["sectors"]["chain_s1"]
            # raw text never leaves: every string in the projection is a
            # capped enum/digest (≤32 chars) — no query, no block content
            assert all(
                not isinstance(value, str) or len(value) <= 32 for value in projected.values()
            )
        finally:
            mgr.close()
