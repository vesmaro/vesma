"""VESMA-R14.2 — Session Context Ledger vectorization (archcom 2026-12-21,
contract phases-table row R14.2 + §2 async line + ADR-0059 §3 exclusion
point 2/§4 hybrid ranking; owner-ratified 2026-12-21).

One test minimum per contract requirement:

* token-gated chunking — chunks NEVER exceed the nano embedder's 256-token
  input cap (exact with the bundled tokenizer; conservative char fallback),
  blocking condition 4 measurement-backed;
* live vectorization on the diff write — flush ENQUEUES (zero embedding
  work on the ≤10 ms sync path), the catch-up processor-loop drain
  vectorizes, dedup by content-hash skips unchanged rows, an embedder
  vintage swap re-embeds, the queue cap drops-oldest with a counter;
* heal backstop — same sweeper pattern, the exclusion-point-3 quota
  (≤ 50 % of the heal batch);
* exclusion point 2 — every chunk vector carries ``surface=session-ledger``
  (store-level filter pre-top-k), and a KNOWLEDGE search still never
  surfaces a ledger row once rows ARE vectorized (the R14.2 regression
  the pin exists for); purge removes bare + chunk vectors;
* session-lane vector leg — RRF fusion of the FTS and vector legs, seq-desc
  tie-break, per-leg relevance floor (silence beats noise), identity gate
  by construction, vector-leg failure degrades to FTS-only;
* degradation contract — a bounded queue-drain budget keeps the ≤120 s
  FTS-only window; a flushed diff is FTS-servable before its vectors exist.

Real credentials never appear in this file.
"""

from __future__ import annotations

import inspect
import math
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from vesma.config import SessionLedgerConfig, Settings
from vesma.embeddings import MNEMA_MAX_SEQ
from vesma.manager import MemoryManager
from vesma.session_ledger import (
    LEDGER_CHUNK_FALLBACK_CHARS_PER_TOKEN,
    LEDGER_CHUNK_MAX_TOKENS,
    LEDGER_HEAL_SHARE,
    SOURCE_SESSION_LEDGER,
    _embed_input_hash,
    ledger_chunk_key,
    ledger_chunk_parent,
    ledger_chunks,
    session_lane_recall,
    vectorize_ledger_rows,
)

PROJECT = "led-vec-proj"
AGENT = "led-vec-agent"
SESSION = "sess-vec-1"
OTHER_SESSION = "sess-vec-2"

DIFF_GATEWAY = (
    "Diff gateway: deployed the unobtanium gateway deployment manifest to staging "
    "and rotated the access policy for the gateway deployment."
)
DIFF_CANARY = (
    "Diff canary: the canary stage is green; the latency budget holds at p95 "
    "under the load profile."
)

#: The golden-set synonym classes: RU/EN synonyms share one orthogonal
#: axis, so a query matches through MEANING — exactly the recall the
#: vector leg adds over exact-term FTS.
SYNONYMS: dict[str, int] = {
    "gateway": 0,
    "шлюз": 0,
    "deployment": 1,
    "развёртывание": 1,
    "canary": 2,
    "канарейка": 2,
}


class _SynonymEmbedder:
    """Deterministic offline embedder for the golden-set tests.

    Every keyword of a synonym class maps to one orthogonal axis;
    queries and chunks match through the synonym axes. No ONNX session,
    no randomness — ranking is fully controllable.
    """

    def __init__(
        self, synonyms: dict[str, int], *, dim: int = 64, fingerprint: str = "test:synonym-v1"
    ) -> None:
        self._axes = dict(synonyms)
        self._dim = max(dim, max(synonyms.values(), default=0) + 1)
        self.fingerprint = fingerprint
        self.embed_calls = 0

    def embed(self, text: str) -> list[float]:
        self.embed_calls += 1
        vec = [0.0] * self._dim
        lowered = text.lower()
        for keyword, axis in self._axes.items():
            if keyword in lowered:
                vec[axis] = 1.0
        return vec

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(text) for text in texts]


def _settings(tmp: Path, *, ledger_extra: dict[str, object] | None = None) -> Settings:
    settings = Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        scanner={"enabled": False},
        session_ledger=dict(ledger_extra or {}),
    )
    settings.resolve_paths()
    return settings


@pytest.fixture
def manager() -> Iterator[MemoryManager]:
    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = MemoryManager(_settings(Path(tmpdir)))
        yield mgr
        mgr.close()


def _flush_session(
    mgr: MemoryManager,
    *,
    session: str = SESSION,
    diffs: list[str] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return mgr.ledger_flush(
        project=PROJECT,
        agent=AGENT,
        session=session,
        diffs=diffs if diffs is not None else [DIFF_GATEWAY, DIFF_CANARY],
        **kwargs,
    )


def _session_ids(mgr: MemoryManager, session: str = SESSION) -> list[str]:
    return mgr.sqlite.ledger_row_ids(PROJECT, session)


def _row_vector_counts(mgr: MemoryManager, session: str = SESSION) -> dict[str, int]:
    """Vector count per ledger row (bare + chunk keys), without deleting."""
    out: dict[str, int] = {}
    for memory_id in _session_ids(mgr, session):
        count = 0
        if mgr.vectors.has(memory_id):
            count += 1
        index = 0
        while mgr.vectors.has(ledger_chunk_key(memory_id, index)):
            count += 1
            index += 1
        out[memory_id] = count
    return out


@pytest.fixture
def synonym_manager(manager: MemoryManager) -> MemoryManager:
    """The shared manager wired to the deterministic synonym embedder."""
    manager._embedder = _SynonymEmbedder(SYNONYMS)
    return manager


def _long_diffs(rows: int, paragraphs: int) -> list[str]:
    """`rows` diffs of `paragraphs` ~140-token RU paragraphs each."""
    paragraph = (
        "Развёртывание шлюза на стейджинге прошло по плану, канареечный этап "
        "остаётся зелёным, бюджет задержки на девяносто пятом перцентиле "
        "держится в пределах профиля нагрузки, политики доступа ротированы. "
    ) * 4
    return [
        "\n\n".join(f"Абзац {row_index}-{p}: {paragraph}" for p in range(paragraphs))
        for row_index in range(rows)
    ]


# ── Token gate (blocking condition 4; phases row R14.2 "чанкование") ─────────


class TestTokenGate:
    GOLDEN_RU = (
        "Открыли сессию развёртывания шлюза unobtanium на стейджинг. Манифест деплоя "
        "обновлён: лимиты подов подняты до четырёх реплик, политики доступа ротированы "
        "ежеквартально согласно базовой линии безопасности. Канареечный этап зелёный.\n\n"
        "run_pipeline drains ledger_rows(10_000) через json_extract; backpressure_429, "
        "rewrite_source='session-ledger', seq=123; второй технический абзац с плотным "  # noqa: RUF001
        "смешанным текстом и идентификаторами.\n\n"
    ) * 6

    def test_bundled_tokenizer_chunks_never_exceed_the_input_cap(self) -> None:
        """The token gate: every chunk ≤ the nano input cap BY TOKENS (the
        real bundled tokenizer; golden RU+tech text, blocking condition 4)."""
        from importlib.resources import files as resource_files

        from tokenizers import Tokenizer

        assert LEDGER_CHUNK_MAX_TOKENS == MNEMA_MAX_SEQ == 256
        artifact = resource_files("vesma") / "models" / "vesma-embed-v1"
        # The artifact ships training-time truncation config — disable both
        # for honest token counts (the module loader does the same).
        tok = Tokenizer.from_file(str(artifact / "tokenizer.json"))
        tok.no_truncation()
        tok.no_padding()
        chunks = ledger_chunks(self.GOLDEN_RU)
        assert len(chunks) > 1  # the golden text must actually split
        for chunk in chunks:
            assert len(tok.encode(chunk.text).ids) <= MNEMA_MAX_SEQ

    def test_chunk_cap_config_cannot_exceed_the_embedder_input(self) -> None:
        cfg = SessionLedgerConfig()
        assert cfg.chunk_max_tokens == MNEMA_MAX_SEQ
        with pytest.raises(ValueError, match="chunk_max_tokens"):
            SessionLedgerConfig(chunk_max_tokens=MNEMA_MAX_SEQ + 1)

    def test_char_fallback_never_exceeds_the_conservative_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No tokenizer (the fail-open path): chunks stay within the
        conservative 2.0 chars/token budget — the measured worst RU density
        is 2.13 chars/token, so a fallback chunk can never be truncated."""
        import vesma.session_ledger as sl

        monkeypatch.setattr(sl, "_bundled_tokenizer", lambda: None)
        chunks = ledger_chunks(self.GOLDEN_RU)
        assert len(chunks) > 1
        budget_chars = int(LEDGER_CHUNK_MAX_TOKENS * LEDGER_CHUNK_FALLBACK_CHARS_PER_TOKEN)
        for chunk in chunks:
            assert len(chunk.text) <= budget_chars

    def test_hard_cut_covers_a_terminator_free_monster_line(self) -> None:
        """A single 10k-char sentence without natural boundaries still
        splits into ≤-cap pieces and loses no WORD (zero-loss gate)."""
        monster = "слово " * 2000
        chunks = ledger_chunks(monster)
        assert len(chunks) >= 2
        covered = " ".join(chunk.text for chunk in chunks)
        for word in set(monster.split()):
            assert word in covered

    def test_chunks_cover_every_word_of_the_content(self) -> None:
        content = self.GOLDEN_RU + "хвостовой абзац без завершающего перевода строки"
        chunks = ledger_chunks(content)
        assert chunks
        covered = " ".join(chunk.text for chunk in chunks)
        for word in set(content.split()):
            assert word in covered


# ── Live vectorization ("на записи диффа, не ретро-батчем") ───────────────────


class TestLiveVectorization:
    def test_flush_enqueues_written_rows_only(self, manager: MemoryManager) -> None:
        receipt = _flush_session(manager)
        written = [i["memory_id"] for i in receipt["items"] if not i["deduplicated"]]
        assert len(written) == 2
        stats = manager.stats()["session_ledger"]
        assert stats["vector_queue_depth"] == 2
        # A deduplicated re-delivery adds nothing to the queue.
        manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_GATEWAY])
        assert manager.stats()["session_ledger"]["vector_queue_depth"] == 2

    def test_flush_embeds_nothing_synchronously(self, manager: MemoryManager) -> None:
        """The ≤10 ms sync-write contract: ZERO embedding work at flush time
        (the hook-budget pin — the async queue is the only embed path)."""
        embedder = _SynonymEmbedder(SYNONYMS)
        manager._embedder = embedder
        _flush_session(manager)
        assert embedder.embed_calls == 0
        manager.drain_ledger_vector_queue()
        assert embedder.embed_calls > 0

    def test_drain_writes_chunk_vectors_with_expected_keys(self, manager: MemoryManager) -> None:
        manager._embedder = _SynonymEmbedder(SYNONYMS)
        _flush_session(manager)
        manager.drain_ledger_vector_queue()
        counts = _row_vector_counts(manager)
        assert sum(counts.values()) >= 2  # at least one chunk per row
        for memory_id, count in counts.items():
            row = manager.sqlite.get(memory_id)
            assert row is not None
            assert count == len(ledger_chunks(row.content))

    def test_content_hash_dedup_skips_unchanged_rows(self, manager: MemoryManager) -> None:
        embedder = _SynonymEmbedder(SYNONYMS)
        manager._embedder = embedder
        _flush_session(manager)
        first = manager.drain_ledger_vector_queue()
        assert first["chunks_embedded"] > 0
        calls_after_first = embedder.embed_calls
        second = manager.drain_ledger_vector_queue()
        assert second["enqueued"] == 0
        assert second["chunks_embedded"] == 0
        assert embedder.embed_calls == calls_after_first
        # The direct primitive is dedup-idempotent too (the heal path).
        rows = manager.sqlite.ledger_rows(PROJECT, SESSION)
        heal = vectorize_ledger_rows(manager, rows, chunk_budget=100)
        assert heal["rows_fresh"] == len(rows)
        assert heal["chunks_embedded"] == 0

    def test_embedder_swap_reembeds_via_fingerprint(self, manager: MemoryManager) -> None:
        manager._embedder = _SynonymEmbedder(SYNONYMS, fingerprint="v1")
        _flush_session(manager)
        manager.drain_ledger_vector_queue()
        rows = manager.sqlite.ledger_rows(PROJECT, SESSION)
        heal = vectorize_ledger_rows(manager, rows, chunk_budget=100)
        assert heal["rows_fresh"] == len(rows)
        manager._embedder = _SynonymEmbedder(SYNONYMS, fingerprint="v2")
        swapped = vectorize_ledger_rows(manager, rows, chunk_budget=100)
        assert swapped["rows_fresh"] == 0
        assert swapped["chunks_embedded"] > 0

    def test_queue_cap_drops_oldest_with_a_counter(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import vesma.manager as manager_mod

        monkeypatch.setattr(manager_mod, "LEDGER_VECTOR_QUEUE_CAP", 2)
        mgr = MemoryManager(_settings(tmp_path))
        try:
            _flush_session(mgr)
            mgr.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, diffs=["d3 " * 50])
            stats = mgr.stats()["session_ledger"]
            assert stats["vector_queue_depth"] == 2
            assert stats["vector_queue_dropped_total"] == 1
        finally:
            mgr.close()

    def test_vectors_disabled_pins_the_fts_only_lane(self, tmp_path: Path) -> None:
        mgr = MemoryManager(_settings(tmp_path, ledger_extra={"vectors_enabled": False}))
        try:
            _flush_session(mgr)
            assert mgr.stats()["session_ledger"]["vector_queue_depth"] == 0
            drain = mgr.drain_ledger_vector_queue()
            assert drain["enqueued"] == 0
            assert all(count == 0 for count in _row_vector_counts(mgr).values())
        finally:
            mgr.close()


# ── Heal backstop + exclusion point 3 (heal quota ≤ 50 % of the batch) ────────


class TestHealBackstop:
    def test_heal_recovers_rows_the_queue_never_saw(self, manager: MemoryManager) -> None:
        """A flush that never reached the queue (restart loss / CLI-side
        flush) is healed by the backstop sweep — the durable net."""
        manager._embedder = _SynonymEmbedder(SYNONYMS)
        _flush_session(manager)
        manager._ledger_vector_queue.clear()  # simulate the restart loss
        heal = manager.heal_session_ledger_embeddings(limit=200)
        assert heal["rows_embedded"] >= 2
        assert heal["chunks_embedded"] > 0

    def test_ledger_heal_quota_is_half_the_batch(self, manager: MemoryManager) -> None:
        """Exclusion point 3 pin: ledger chunk-embed attempts ≤ 50 % of the
        heal batch — session material never starves the refined sweeper."""
        manager._embedder = _SynonymEmbedder(SYNONYMS)
        _flush_session(manager, diffs=_long_diffs(rows=10, paragraphs=12))
        rows = manager.sqlite.ledger_rows(PROJECT, SESSION)
        potential_chunks = sum(len(ledger_chunks(row.content)) for row in rows)
        assert potential_chunks > 100  # the quota must actually bite
        heal = manager.heal_session_ledger_embeddings(limit=200)
        assert heal["budget"] == int(200 * LEDGER_HEAL_SHARE) == 100
        assert heal["chunks_embedded"] == heal["budget"]  # the quota bit exactly

    def test_processor_loop_wires_both_catchup_legs(self) -> None:
        """The wiring pin: the background loop calls the queue drain AND
        the heal backstop every cycle (the ≤1-cycle degradation relies on
        both being in the loop)."""
        source = inspect.getsource(MemoryManager._processor_loop)
        assert "drain_ledger_vector_queue" in source
        assert "heal_session_ledger_embeddings" in source


# ── Exclusion point 2 (vector-leg marker + knowledge-leg regression) ─────────


class TestVectorLegExclusion:
    def test_chunk_vectors_carry_the_surface_marker(self, manager: MemoryManager) -> None:
        manager._embedder = _SynonymEmbedder(SYNONYMS)
        _flush_session(manager)
        manager.drain_ledger_vector_queue()
        keys: list[str] = []
        for memory_id in _session_ids(manager):
            row = manager.sqlite.get(memory_id)
            assert row is not None
            for index in range(len(ledger_chunks(row.content))):
                keys.append(ledger_chunk_key(memory_id, index))
        metas = manager.vectors.get_metadata(keys)
        assert metas
        for meta in metas.values():
            assert meta["surface"] == SOURCE_SESSION_LEDGER
            assert meta["project"] == PROJECT
            assert meta["content_hash"] and meta["model_fingerprint"]

    def test_store_filter_drops_chunk_vectors_pre_topk(self, manager: MemoryManager) -> None:
        embedder = _SynonymEmbedder(SYNONYMS)
        manager._embedder = embedder
        _flush_session(manager)
        manager.drain_ledger_vector_queue()
        query = embedder.embed("gateway")
        filtered = manager.vectors.search(
            query, limit=50, exclude_surfaces=frozenset({SOURCE_SESSION_LEDGER})
        )
        assert filtered == []
        # Without the filter the chunk vectors ARE reachable (that is
        # exactly why every knowledge-leg call must pass the exclusion).
        assert manager.vectors.search(query, limit=50)

    def test_knowledge_search_never_surfaces_vectorized_ledger_rows(
        self, manager: MemoryManager
    ) -> None:
        """THE R14.2 regression: once ledger rows ARE vectorized, the
        hybrid knowledge search (vector leg included) still never returns
        a ledger row (the routing-exclusion REQUIRED invariant)."""
        manager._embedder = _SynonymEmbedder(SYNONYMS)
        _flush_session(manager)
        _flush_session(manager, session=OTHER_SESSION)
        manager.drain_ledger_vector_queue()
        assert any(count > 0 for count in _row_vector_counts(manager).values())
        for query in ("unobtanium", "gateway deployment", "canary stage green"):
            for memory, _score in manager.search(query, project=PROJECT):
                row = manager.sqlite.get(memory.id)
                assert row is not None
                assert not isinstance(row.metadata.get("ledger"), dict)

    def test_purge_cascade_removes_bare_and_chunk_vectors(self, manager: MemoryManager) -> None:
        manager._embedder = _SynonymEmbedder(SYNONYMS)
        _flush_session(manager)
        manager.drain_ledger_vector_queue()
        assert any(count > 0 for count in _row_vector_counts(manager).values())
        receipt = manager.ledger_purge(project=PROJECT, session=SESSION)
        assert receipt["vectors_deleted"] > 0
        assert all(count == 0 for count in _row_vector_counts(manager).values())
        assert manager.vectors.count() == 0


# ── Session-lane vector leg (§4 hybrid ranking + identity gate) ───────────────


class TestSessionLaneVectorLeg:
    def test_vector_leg_recalls_an_fts_miss(self, synonym_manager: MemoryManager) -> None:
        """Golden-set recall: the RU synonym query finds the EN row through
        the vector leg — recall FTS structurally cannot add."""
        _flush_session(synonym_manager)
        # FTS-only: the synonym term is absent from the row texts.
        fts_only, fts_meta = session_lane_recall(
            synonym_manager, project=PROJECT, session=SESSION, query="канарейка"
        )
        assert fts_only == []
        assert fts_meta["candidates"] == 0
        # Hybrid: the vector leg recalls the canary row.
        synonym_manager.drain_ledger_vector_queue()
        hits, meta = session_lane_recall(
            synonym_manager, project=PROJECT, session=SESSION, query="канарейка"
        )
        assert len(hits) == 1
        assert "Diff canary" in hits[0][0].content
        assert meta["vector_candidates"] == 1
        assert meta["served"] == 1

    def test_vector_ranking_beats_fts_only_on_the_golden_set(
        self, synonym_manager: MemoryManager
    ) -> None:
        """The R14.2 acceptance: vector ranking ≥ FTS on the golden set —
        rows the FTS leg cannot see at all (RU synonym query over EN rows)
        enter the served window through the vector leg; ties break by the
        seq-desc freshness contract."""
        _flush_session(synonym_manager)
        query = "шлюз канарейка"  # no EN term present → the FTS leg is blind
        synonym_manager.drain_ledger_vector_queue()
        hits, meta = session_lane_recall(
            synonym_manager, project=PROJECT, session=SESSION, query=query
        )
        assert len(hits) == 2  # both rows recalled by the vector leg only
        seqs = [row.metadata["ledger"]["seq"] for row, _score in hits]
        assert seqs == sorted(seqs, reverse=True)
        assert meta["served"] == 2

    def test_identity_gate_holds_on_the_vector_leg(self, synonym_manager: MemoryManager) -> None:
        _flush_session(synonym_manager)
        _flush_session(synonym_manager, session=OTHER_SESSION, diffs=[DIFF_GATEWAY])
        synonym_manager.drain_ledger_vector_queue()
        hits, _meta = session_lane_recall(
            synonym_manager, project=PROJECT, session=SESSION, query="gateway"
        )
        assert hits
        for row, _score in hits:
            assert row.metadata["ledger"]["session"] == SESSION

    def test_relevance_floor_silences_a_garbage_query(self, synonym_manager: MemoryManager) -> None:
        _flush_session(synonym_manager)
        synonym_manager.drain_ledger_vector_queue()
        hits, meta = session_lane_recall(
            synonym_manager,
            project=PROJECT,
            session=SESSION,
            query="несуществующий термин xyzzy",
        )
        assert hits == []
        assert meta["served"] == 0

    def test_vector_leg_failure_degrades_to_fts_only(
        self, synonym_manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _flush_session(synonym_manager)

        def _boom(text: str) -> list[float]:
            raise RuntimeError("embedder down")

        embedder = synonym_manager._embedder
        assert isinstance(embedder, _SynonymEmbedder)
        monkeypatch.setattr(embedder, "embed", _boom)
        hits, meta = session_lane_recall(
            synonym_manager, project=PROJECT, session=SESSION, query="unobtanium"
        )
        assert meta["vector_leg_failed"] is True
        assert hits  # the FTS leg still serves (the ≤120 s FTS-only state)

    def test_assemble_serves_the_vector_recalled_lane_block(
        self, synonym_manager: MemoryManager
    ) -> None:
        """End-to-end: the dynamic session context pulls the right chunks
        from the persistent session ledger (the owner's C1 wording)."""
        _flush_session(synonym_manager)
        synonym_manager.drain_ledger_vector_queue()
        out = synonym_manager.assemble_context(
            session=SESSION, project=PROJECT, query="канарейка", budget=2048
        )
        lane_blocks = [b for b in out["blocks"] if b.get("lane") == "session"]
        assert lane_blocks, "the vector leg recalled a row the lane did not serve"
        provenance = lane_blocks[0]["provenance"]
        assert f"origin={SOURCE_SESSION_LEDGER}" in provenance
        assert "status=raw" in provenance


# ── Degradation contract (bounded drain; FTS serves before vectors exist) ─────


class TestDegradationContract:
    def test_bounded_drain_spreads_a_big_flush_over_cycles(self, tmp_path: Path) -> None:
        """vector_chunk_budget_per_cycle bounds the embed attempts per
        drain — a big flush drains over a few cycles while FTS serves."""
        mgr = MemoryManager(_settings(tmp_path, ledger_extra={"vector_chunk_budget_per_cycle": 2}))
        try:
            mgr._embedder = _SynonymEmbedder(SYNONYMS)
            long_diffs = ["unobtanium gateway deployment абзац. " * 80 for _ in range(3)]
            _flush_session(mgr, diffs=long_diffs)
            rows = mgr.sqlite.ledger_rows(PROJECT, SESSION)
            assert sum(len(ledger_chunks(row.content)) for row in rows) >= 6
            first = mgr.drain_ledger_vector_queue()
            assert first["chunks_embedded"] == 2  # the budget bit exactly
            assert first["budget_left"] == 0
            # FTS serves the flushed rows even with most vectors missing.
            hits, _meta = session_lane_recall(
                mgr, project=PROJECT, session=SESSION, query="unobtanium"
            )
            assert hits
            second = mgr.drain_ledger_vector_queue()
            assert second["chunks_embedded"] == 2
        finally:
            mgr.close()

    def test_flushed_diff_is_fts_servable_before_vectorization(
        self, synonym_manager: MemoryManager
    ) -> None:
        """The ≤120 s degradation window: between the flush and the next
        processor cycle the lane is FTS-only — and STILL serves."""
        _flush_session(synonym_manager)
        assert synonym_manager.stats()["session_ledger"]["vector_queue_depth"] > 0
        hits, _meta = session_lane_recall(
            synonym_manager, project=PROJECT, session=SESSION, query="unobtanium"
        )
        assert hits  # FTS-only serving while the queue waits for the cycle


# ── Convergence pins (SecE P2, PR #556 review) ────────────────────────────────


class TestConvergence:
    """The drain must CONVERGE on a row whose chunk count exceeds the
    per-cycle budget. The pre-fix shape (requeue-to-HEAD + all-or-nothing
    row freshness + restart-from-chunk-0) livelocked such a row: every
    cycle re-purchased the same first-`budget` chunks and starved every
    id behind it. The fix: per-chunk freshness (resume from the first
    stale chunk — already-vectorized chunks are free) + requeue-to-TAIL
    (round-robin, no head-of-line starvation)."""

    def test_drain_converges_on_a_row_bigger_than_the_budget(self, tmp_path: Path) -> None:
        """THE convergence pin (SecE P2): a row with chunks > budget is
        fully vectorized within ceil(chunks / budget) drain cycles."""
        mgr = MemoryManager(_settings(tmp_path, ledger_extra={"vector_chunk_budget_per_cycle": 2}))
        try:
            mgr._embedder = _SynonymEmbedder(SYNONYMS)
            _flush_session(mgr, diffs=[_long_diffs(rows=1, paragraphs=12)[0]])
            row = mgr.sqlite.ledger_rows(PROJECT, SESSION)[0]
            chunks = ledger_chunks(row.content)
            total = len(chunks)
            assert total > 2  # the livelock precondition: chunks > budget
            keys = [ledger_chunk_key(row.id, i) for i in range(total)]
            converged_at: int | None = None
            for cycle in range(1, total + 2):
                mgr.drain_ledger_vector_queue()
                metas = mgr.vectors.get_metadata(keys)
                fresh = sum(
                    1
                    for key, chunk in zip(keys, chunks, strict=True)
                    if (metas.get(key) or {}).get("content_hash") == chunk.content_hash
                )
                if fresh == total:
                    converged_at = cycle
                    break
            assert converged_at is not None, "row never converged — livelock"
            assert converged_at <= math.ceil(total / 2)  # the guarantee
            # Convergence empties the queue: a further drain is a no-op.
            final = mgr.drain_ledger_vector_queue()
            assert final["enqueued"] == 0
            assert final["chunks_embedded"] == 0
        finally:
            mgr.close()

    def test_drain_resumes_from_the_first_stale_chunk(self, tmp_path: Path) -> None:
        """Per-chunk freshness: the second cycle embeds ONLY the still-
        stale chunks — already-vectorized chunks cost zero budget and
        zero embedder calls (the restart-from-chunk-0 signature is
        embedder.calls == 2*prev after two cycles; the resumed shape is
        a strict 1x accumulation)."""
        mgr = MemoryManager(_settings(tmp_path, ledger_extra={"vector_chunk_budget_per_cycle": 2}))
        try:
            embedder = _SynonymEmbedder(SYNONYMS)
            mgr._embedder = embedder
            _flush_session(mgr, diffs=[_long_diffs(rows=1, paragraphs=6)[0]])
            row = mgr.sqlite.ledger_rows(PROJECT, SESSION)[0]
            total = len(ledger_chunks(row.content))
            assert total >= 4  # the resume arithmetic needs > 2*budget... > one cycle
            first = mgr.drain_ledger_vector_queue()
            assert first["chunks_embedded"] == 2
            assert first["rows_partial"] == 1
            calls_after_first = embedder.embed_calls
            assert calls_after_first == 2
            second = mgr.drain_ledger_vector_queue()
            assert second["chunks_embedded"] == 2
            # THE resume proof: exactly `budget` NEW embedder calls, not a
            # re-embed of the first two chunks (which would make it 4).
            assert embedder.embed_calls == calls_after_first + 2
            if total > 4:
                assert second["rows_partial"] == 1  # stale chunks remain
            else:
                assert second["rows_embedded"] == 1  # completed at the budget edge
        finally:
            mgr.close()

    def test_requeue_goes_to_the_tail_not_the_head(self, tmp_path: Path) -> None:
        """Anti head-of-line (SecE P2): a partial row re-queues at the
        TAIL — the next pending id is served before the giant row
        returns (round-robin, no starvation)."""
        mgr = MemoryManager(_settings(tmp_path, ledger_extra={"vector_chunk_budget_per_cycle": 1}))
        try:
            mgr._embedder = _SynonymEmbedder(SYNONYMS)
            _flush_session(mgr, diffs=_long_diffs(rows=2, paragraphs=4))
            ids = mgr.sqlite.ledger_row_ids(PROJECT, SESSION)
            assert len(ids) == 2
            first_row, second_row = ids  # flush order
            mgr.drain_ledger_vector_queue()  # budget 1: row1 → partial → requeue
            queue_order = list(mgr._ledger_vector_queue)
            assert queue_order == [second_row, first_row], (
                "the partial row must re-queue at the TAIL "
                "(round-robin), not starve the queue from the HEAD"
            )
        finally:
            mgr.close()


# ── Convention pins ───────────────────────────────────────────────────────────


class TestConventionPins:
    def test_embed_input_hash_matches_the_manager_convention(self) -> None:
        text = "конвенционный пин: sha256[:16] over the embed input"
        assert _embed_input_hash(text) == MemoryManager._embed_content_hash(text)

    def test_chunk_key_roundtrip(self) -> None:
        key = ledger_chunk_key("0123abcd-4e5f-6789-a1b2-c3d4e5f6a7b8", 3)
        assert key == "0123abcd-4e5f-6789-a1b2-c3d4e5f6a7b8#3"
        assert ledger_chunk_parent(key) == "0123abcd-4e5f-6789-a1b2-c3d4e5f6a7b8"


def test_synonym_embedder_axes_are_orthogonal() -> None:
    """Defence against axis collisions in the golden engine itself."""
    embedder = _SynonymEmbedder(SYNONYMS)
    vec_a = np.asarray(embedder.embed("gateway deployment"), dtype=np.float32)
    vec_c = np.asarray(embedder.embed("canary"), dtype=np.float32)
    cosine = float(np.dot(vec_a, vec_c) / (np.linalg.norm(vec_a) * np.linalg.norm(vec_c)))
    assert cosine == pytest.approx(0.0)
