"""VESMA-R17.1 — pair accumulator pins (design note:
docs/project/design-vesma-r17-1-pair-accumulator.md).

Two halves:

  SINK (mint side): ``record_assemble`` adds the KEYED query identity
  (whole-query fingerprint, distinct-term fingerprints, term count) to
  the allowlisted ``stage_stats_json`` projection — digests only, the
  raw recall query stays structurally absent (privacy by structure);
  a degraded key store, an absent/empty query, or a drifted producer
  value changes nothing / is refused at the projection gate;

  PAIRS (read side): ``vesma.metrics.pairs.pair_rows`` joins the
  existing assemble family into the closed triple corpus
  (query x block x touched + retention-as-data) with the honest class
  vocabulary — ``touched`` / ``assembled-not-touched`` / ``unclosed``
  (NO-DATA is not zero: an unclosed loop is never a negative) — and
  degrades to a loud NO-DATA dict, never an exception.

The MCP tool surface is exercised end-to-end at the usage_report point
itself (assemble → metrics_id → report → corpus), mirroring
``test_usage_mcp.py`` driving style; the deep sink/validation contracts
of that point stay pinned in ``test_usage_phase_c.py``.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from vesma.metrics.pairs import (
    PAIR_ASSEMBLED_NOT_TOUCHED,
    PAIR_TOUCHED,
    PAIR_UNCLOSED,
    pair_rows,
)
from vesma.metrics.schema import RETENTION_DAYS, SIDECAR_FILENAME
from vesma.metrics.sink import MetricsStore, _project_stage_stats

KEY = b"0" * 32
QUERY = "release train demo"


def _store(tmp_path: Path, *, key: bytes | None = KEY) -> MetricsStore:
    store = MetricsStore(
        tmp_path / SIDECAR_FILENAME,
        hmac_key=key if key is not None else b"",
    )
    return store


def _assemble_result(*, query: str | None = QUERY, n_blocks: int = 2, **extra: object) -> dict:
    stats: dict = {
        "recall": {"query_source": "explicit" if query else "derived", "candidates": 4},
        "scan": {"blocks_refused": 0},
    }
    if query is not None:
        stats["recall"]["query"] = query
    blocks = [
        {
            "memory_id": f"mem-{i}",
            "content_type": "note",
            "score": 0.5,
            "tokens": 40,
            "redactions": 0,
            "ccr_expanded": False,
            "ccr_hashes": [],
        }
        for i in range(n_blocks)
    ]
    result = {
        "session": "sess-p17",
        "project": "demo",
        "agent": "user",
        "mode": "sync",
        "text": "assembled text",
        "tokens": {"budget": 2048, "estimated": 100},
        "blocks": blocks,
        "stats": stats,
    }
    result.update(extra)
    return result


def _stage_stats(store: MetricsStore, metrics_id: int) -> dict:
    conn = sqlite3.connect(store.db_path)
    try:
        row = conn.execute(
            "SELECT stage_stats_json FROM assemble_metrics WHERE id = ?", (metrics_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    return json.loads(row[0])


class TestQueryIdentityMint:
    def test_identity_recorded_as_keyed_digests(self, tmp_path: Path):
        """The triple's query side lands: fp == HMAC[:16], digests only,
        the raw query text never enters the stored projection."""
        store = _store(tmp_path)
        try:
            mid = store.record_assemble(_assemble_result())
            assert mid is not None
            stage = _stage_stats(store, mid)
            assert stage["recall.query_fingerprint"] == store.fingerprint(QUERY)[:16]
            assert stage["recall.query_terms"] == 3
            fps = stage["recall.query_term_fingerprints"]
            assert fps == [store.fingerprint(t)[:16] for t in ("release", "train", "demo")]
            assert all(len(v) == 16 for v in fps)
            raw = json.dumps(stage)
            for leak in ("release", "train", "demo"):
                assert leak not in raw
        finally:
            store.close()

    def test_degraded_key_omits_identity(self, tmp_path: Path):
        """No HMAC key → the three keys are ABSENT (no null placeholders,
        no shape hint); the rest of the projection is untouched."""
        store = _store(tmp_path, key=None)
        try:
            mid = store.record_assemble(_assemble_result())
            assert mid is not None
            stage = _stage_stats(store, mid)
            for key in (
                "recall.query_fingerprint",
                "recall.query_term_fingerprints",
                "recall.query_terms",
            ):
                assert key not in stage
            assert stage["recall.query_source"] == "explicit"
            assert "release" not in json.dumps(stage)
        finally:
            store.close()

    def test_absent_or_empty_query_omits_identity(self, tmp_path: Path):
        for query, folder in ((None, "noquery"), ("", "emptyquery")):
            store = _store(tmp_path / folder)
            try:
                mid = store.record_assemble(_assemble_result(query=query))
                assert mid is not None
                stage = _stage_stats(store, mid)
                assert "recall.query_fingerprint" not in stage
                assert "recall.query_term_fingerprints" not in stage
            finally:
                store.close()

    def test_caller_stats_never_mutated(self, tmp_path: Path):
        """The identity rides a COPY — the host result object is the
        harness's; the recording boundary writes nothing back."""
        store = _store(tmp_path)
        try:
            result = _assemble_result()
            snapshot = json.dumps(result, sort_keys=True)
            store.record_assemble(result)
            assert json.dumps(result, sort_keys=True) == snapshot
        finally:
            store.close()

    def test_terms_fold_case_and_dedup(self, tmp_path: Path):
        store = _store(tmp_path)
        try:
            mid = store.record_assemble(_assemble_result(query="Deploy deploy DEPLOY x"))
            stage = _stage_stats(store, mid)
            assert stage["recall.query_terms"] == 2
            fps = stage["recall.query_term_fingerprints"]
            assert fps == [store.fingerprint("deploy")[:16], store.fingerprint("x")[:16]]
        finally:
            store.close()

    def test_term_list_capped_count_honest(self, tmp_path: Path):
        query = " ".join(f"t{i}" for i in range(20))
        store = _store(tmp_path)
        try:
            mid = store.record_assemble(_assemble_result(query=query))
            stage = _stage_stats(store, mid)
            assert stage["recall.query_terms"] == 20  # true size behind the cap
            assert len(stage["recall.query_term_fingerprints"]) == 16
        finally:
            store.close()

    def test_projection_gate_refuses_drifted_digests(self):
        """The allowlist gate refuses producer drift on the new paths —
        the same posture as the R14.7 chain gate (SecEng 2026-12-27)."""
        good = "a" * 16
        assert _project_stage_stats({"recall": {"query_fingerprint": good}}) == {
            "recall.query_fingerprint": good
        }
        for drifted in ("Z" * 16, "a" * 17, "a" * 15, "0x1234567890abcdef", "release train"):
            assert "recall.query_fingerprint" not in _project_stage_stats(
                {"recall": {"query_fingerprint": drifted}}
            )
        projected = _project_stage_stats(
            {"recall": {"query_term_fingerprints": [good, "nope", 5, "b" * 16] + ["c" * 16] * 30}}
        )
        assert projected["recall.query_term_fingerprints"] == [good, "b" * 16] + ["c" * 16] * 14


class TestPairCorpus:
    def _closed_store(self, tmp_path: Path, *, touched: list[str] | None = None):
        store = _store(tmp_path)
        mid = store.record_assemble(_assemble_result(n_blocks=2))
        assert mid is not None
        usage = store.record_usage(
            mid,
            block_ids_touched=touched if touched is not None else [f"{mid}:0"],
        )
        assert usage is not None
        return store, mid

    def test_classes_touched_and_not_touched(self, tmp_path: Path):
        store, mid = self._closed_store(tmp_path)
        try:
            out = pair_rows(store)
            assert out["status"] == "OK"
            rows = out["rows"]
            assert len(rows) == 2
            by_class = {r["pair_class"] for r in rows}
            assert by_class == {PAIR_TOUCHED, PAIR_ASSEMBLED_NOT_TOUCHED}
            touched_row = next(r for r in rows if r["touched"])
            assert touched_row["block_id"] == f"{mid}:0"
            assert touched_row["query_fingerprint"] == store.fingerprint(QUERY)[:16]
            assert touched_row["has_report"] is True and touched_row["reports"] == 1
            assert out["counts"]["touched"] == 1
            assert out["counts"]["assembled_not_touched"] == 1
        finally:
            store.close()

    def test_unclosed_is_not_negative(self, tmp_path: Path):
        store = _store(tmp_path)
        mid = store.record_assemble(_assemble_result(n_blocks=1))
        try:
            out = pair_rows(store)
            row = out["rows"][0]
            assert row["pair_class"] == PAIR_UNCLOSED
            assert row["has_report"] is False and row["touched"] is False
            assert out["counts"]["unclosed"] == 1
            assert out["counts"]["assembled_not_touched"] == 0
            assert mid > 0
        finally:
            store.close()

    def test_phantom_claim_never_becomes_a_pair(self, tmp_path: Path):
        """A client-claimed ordinal with no injected block is hygiene
        data (counter), never a pair and never a touched flag — the
        client cannot mint corpus facts (mint rule)."""
        store, _mid = self._closed_store(tmp_path, touched=["999:5", "1:77"])
        try:
            out = pair_rows(store)
            assert all(r["touched"] is False for r in out["rows"])
            assert {r["pair_class"] for r in out["rows"]} == {PAIR_ASSEMBLED_NOT_TOUCHED}
            assert out["counts"]["phantom_touched"] == 2
        finally:
            store.close()

    def test_legacy_row_without_identity_reads(self, tmp_path: Path):
        """Back-compat: a pre-R17.1 row (no query keys in the projection)
        still yields pairs; the query side is honestly None/empty."""
        store = _store(tmp_path)
        # simulate a legacy write: keyless store records, closed by a
        # report through the keyed store (same sidecar file).
        legacy = MetricsStore(store.db_path, hmac_key=b"")
        mid = legacy.record_assemble(_assemble_result(n_blocks=1))
        legacy.close()
        assert mid is not None
        store.record_usage(mid, block_ids_touched=[f"{mid}:0"])
        try:
            out = pair_rows(store)
            row = out["rows"][0]
            assert row["query_fingerprint"] is None
            assert row["query_term_fingerprints"] == []
            assert row["query_terms"] is None
            assert row["pair_class"] == PAIR_TOUCHED
        finally:
            store.close()

    def test_filters_and_limit(self, tmp_path: Path):
        store = _store(tmp_path)
        try:
            mid = store.record_assemble(_assemble_result(n_blocks=3))
            store.record_usage(mid, block_ids_touched=[f"{mid}:0"])
            store.record_assemble(_assemble_result(project="other", n_blocks=1))
            out_all = pair_rows(store)
            assert len(out_all["rows"]) == 4
            out_p = pair_rows(store, project="other")
            assert [r["project"] for r in out_p["rows"]] == ["other"]
            out_s = pair_rows(store, session="sess-p17", project="demo")
            assert len(out_s["rows"]) == 3
            out_l = pair_rows(store, limit=1)
            assert out_l["truncated"] is True and len(out_l["rows"]) == 1
            assert out_l["counts"]["rows_before_cap"] == 2
        finally:
            store.close()

    def test_empty_and_broken_store_degrade_not_raise(self, tmp_path: Path):
        store = _store(tmp_path)
        try:
            out = pair_rows(store)
            assert out["status"] == "NO-DATA"
            assert out["rows"] == [] and out["reasons"]
        finally:
            store.close()
        # a sidecar that cannot connect degrades too (guest contract)

        class DeadStore:
            def _conn(self) -> None:
                return None

        out = pair_rows(DeadStore())
        assert out["status"] == "NO-DATA"
        assert "sidecar unavailable" not in json.dumps(out["rows"])

    def test_retention_rides_the_parent(self, tmp_path: Path):
        """Retention as DATA on every row, and as CASCADE on the corpus:
        an expired parent (90d) removes its children — pairs disappear."""
        store = _store(tmp_path)
        mid = store.record_assemble(_assemble_result(n_blocks=1))
        store.record_usage(mid, block_ids_touched=[f"{mid}:0"])
        try:
            row = pair_rows(store)["rows"][0]
            horizon = RETENTION_DAYS["assemble_metrics"]
            assert row["retention_days"] == horizon
            expected = datetime.fromtimestamp(row["assemble_ts"] + horizon * 86_400, tz=UTC)
            assert row["expires_at"] == expected.isoformat()
            # age the parent past the horizon and run the nightly job
            conn = sqlite3.connect(store.db_path)
            conn.execute(
                "UPDATE assemble_metrics SET ts = ?",
                ((datetime.now(UTC) - timedelta(days=horizon + 1)).timestamp(),),
            )
            conn.commit()
            conn.close()
            deleted = store.run_retention()
            assert deleted["assemble_metrics"] == 1
            assert pair_rows(store)["status"] == "NO-DATA"
        finally:
            store.close()

    def test_read_only_never_writes(self, tmp_path: Path):
        store = _store(tmp_path)
        mid = store.record_assemble(_assemble_result(n_blocks=2))
        store.record_usage(mid, block_ids_touched=[f"{mid}:0"])
        before = json.dumps([dict(r) for r in pair_rows(store)["rows"]], sort_keys=True)
        try:
            after = json.dumps([dict(r) for r in pair_rows(store)["rows"]], sort_keys=True)
            assert before == after
            conn = sqlite3.connect(store.db_path)
            try:
                assert conn.execute("SELECT COUNT(*) FROM usage_reports").fetchone()[0] == 1
            finally:
                conn.close()
        finally:
            store.close()


class TestUsageReportPointEndToEnd:
    """The accumulator at the point itself: the MCP assemble/usage_report
    pair (G0a→G0b) lands in the corpus with the response shapes the
    harness already relies on — additive keys only, no surface change."""

    async def test_mcp_loop_closes_into_corpus(self, tmp_path: Path):
        import vesma.mcp_server as mcp_mod
        from vesma.config import Settings
        from vesma.manager import MemoryManager
        from vesma.mcp_server import call_tool
        from vesma.models import MemoryCreate, MemorySource

        settings = Settings(
            vesma={
                "vault_path": str(tmp_path / "vault"),
                "data_dir": str(tmp_path / "data"),
                "db_name": "test.db",
            },
            scanner={"enabled": False},
        )
        settings.resolve_paths()
        mgr = MemoryManager(settings)
        try:
            mcp_mod._checkpoint_tracker["calls_since_save"] = 0
            mcp_mod._checkpoint_tracker["last_save_ts"] = 0.0
            mgr.add(
                MemoryCreate(
                    content="demo release notes for the train",
                    tags=["project:demo", "agent:user", "vesma:learning"],
                    source=MemorySource.CLI,
                ),
                project="demo",
                agent="user",
            )
            mcp_mod._manager = mgr
            try:
                asm = await call_tool(
                    "vesma_assemble_context", {"session": "s-e2e", "project": "demo"}
                )
                data = json.loads(asm[0].text)
                mid = (data.get("usage_report") or {}).get("metrics_id")
                assert isinstance(mid, int) and mid > 0
                touched = [f"{mid}:0"]
                rep = await call_tool(
                    "vesma_usage_report",
                    {"metrics_id": mid, "block_ids_touched": touched},
                )
                rep_data = json.loads(rep[0].text)
                assert rep_data.get("status") == "recorded"
            finally:
                mcp_mod._manager = None
            store = mgr._vitals_store
            assert store is not None
            out = pair_rows(store, session="s-e2e")
            assert out["status"] == "OK"
            assert [r["pair_class"] for r in out["rows"]] == [PAIR_TOUCHED]
            row = out["rows"][0]
            assert row["query_fingerprint"] and len(row["query_fingerprint"]) == 16
            assert row["query_source"] == "derived"  # project-slug recall term
            assert row["memory_id"] != "" and row["tokens"] >= 0
            # the raw derived query word ("demo") never reaches the row
            assert "demo release notes" not in json.dumps(row)
        finally:
            mgr.close()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
