"""VESMA-R14.4 — Session Context Ledger hygiene pin tests (archcom contract
§4 row R14.4: closure rotation, TTL cleanup, serving-cursor/decay; ADR-0059 §9).

Pins in this file (behavioural, no content ever enters a log or metric):

* **Closure rotation** — flushing the ``close`` role stamps ``closed_at``
  on every row of the session (content untouched, ``ledger verify`` stays
  ok), retires the session's serving cursor, rotates the active serving
  pointers (in-memory ``retrieval_iso`` + pending async assemble handles),
  and the closed session stops being a live serving target (the lane
  recalls zero hits, ``meta["closed"]``). Data rows and vectors are NEVER
  deleted by closing; late writes are accepted with the closure stamp;
  a deduplicated re-close is idempotent; the journal carries counters only.
* **TTL cleanup** — expiry is anchored at row creation (strictly older
  than ``now - ttl_days``: the exact cutoff row is retained); the purge
  cascade removes memories + FTS + bare/chunk vectors + serving-cursor
  records + recomputes the byte counter; a run is bounded by
  ``ttl_cleanup_max_rows`` and idempotent; the knob-off / kill-switch is
  a byte-identical no-op; the processor loop drives it on its own
  interval and records the ``ledger.ttl`` verb vitals; health counters
  surface without content.
* **Serving cursor / decay** — per-row-id records (``led:serve:<id>``);
  a repeated block's fused rank decays by ``serving_decay ** count``; a
  block served ``serving_max_consecutive`` times in a row is skipped
  (the contract gate: sticky chunks are NOT served a 3rd time in a row)
  and the skip resets the streak (serve, serve, skip, serve); the lane
  budget ≤ 20 % / ≤ 6 blocks is unchanged; the identity gate is strict
  even on the cursor write; recall stays a pure read (the R14.1
  deterministic-recall pin stays green); knob-off is byte-identical to
  R14.3 (no cursor state, no new stats keys); purge cascades cursors.
* **Chunk-plan cache** — the R14.2 checkpoint cost (re-tokenizing the
  session's rows on every assemble) is removed: the second assembly of
  the same rows invokes the tokenizer zero times.
* **Metrics** — health ``stats()["session_ledger"]["serving"/"ttl"]``
  and the vitals stage-stats allowlist (served/decayed/cursor position)
  carry counters only.

Real credentials never appear in this file.
"""

from __future__ import annotations

import inspect
import io
import json
import sqlite3
import tarfile
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from vesma.api import main as api_main
from vesma.api.main import app as rest_app
from vesma.api.main import lifespan as rest_lifespan
from vesma.cli.import_ import ImportMode, _strip_imported_canon_line_keys, run_import
from vesma.cli.main import app as cli_app
from vesma.config import Settings
from vesma.manager import MemoryManager
from vesma.models import Memory, MemoryCreate, MemoryUpdate
from vesma.session_ledger import (
    NO_FEDERATE_TAG,
    SERVE_CURSOR_PREFIX,
    SOURCE_SESSION_LEDGER,
    TTL_LAST_RUN_META_KEY,
    LedgerCloseForbiddenError,
    ledger_serving_stats,
    ledger_ttl_cleanup,
    ledger_ttl_stats,
    record_lane_serves,
    session_lane_recall,
)

PROJECT = "led-hyg-proj"
OTHER_PROJECT = "led-hyg-other"
AGENT = "led-hyg-agent"
PEER_AGENT = "led-hyg-peer"
SESSION = "sess-hyg-1"
OTHER_SESSION = "sess-hyg-2"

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
CLOSE_NOTE = "Session closed: gateway deployment wrapped up; checkpoint G3 persisted."
LATE_DIFF = "Late diff after close: the gateway rollout note arrived from the tail."
QUERY = "unobtanium gateway"


class _ConstantEmbedder:
    """Deterministic offline embedder (no ONNX session, no randomness)."""

    fingerprint = "test:hygiene-v1"

    def embed(self, text: str) -> list[float]:
        return [0.1] * 384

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


def _manager(settings: Settings) -> MemoryManager:
    mgr = MemoryManager(settings)
    mgr._embedder = _ConstantEmbedder()
    return mgr


@pytest.fixture
def manager() -> Iterator[MemoryManager]:
    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = _manager(_settings(Path(tmpdir)))
        yield mgr
        mgr.close()


@pytest.fixture
def fts_manager(manager: MemoryManager) -> MemoryManager:
    """FTS-only lane (deterministic bm25 ranking, no vector leg)."""
    manager.settings.session_ledger.vectors_enabled = False
    return manager


def _flush(
    mgr: MemoryManager,
    *,
    session: str = SESSION,
    project: str = PROJECT,
    anchor: str | None = ANCHOR,
    diffs: list[str] | None = None,
    close_note: str | None = None,
) -> dict[str, Any]:
    if diffs is None:
        diffs = [DIFF_ONE, DIFF_TWO]
    return mgr.ledger_flush(
        project=project,
        agent=AGENT,
        session=session,
        anchor=anchor,
        diffs=diffs,
        close_note=close_note,
    )


def _backdate(mgr: MemoryManager, memory_ids: list[str], created_at_iso: str) -> None:
    conn = mgr.sqlite._get_conn()
    for memory_id in memory_ids:
        conn.execute("UPDATE memories SET created_at=? WHERE id=?", (created_at_iso, memory_id))
    conn.commit()


def _cursor_record_raw(mgr: MemoryManager, memory_id: str) -> str | None:
    return mgr.sqlite.get_meta(f"{SERVE_CURSOR_PREFIX}{memory_id}")


# ── Closure rotation (contract §4 row: «рокировка при закрытии») ─────────────


class TestClosureRotation:
    def test_close_stamps_closed_at_and_preserves_data(self, manager: MemoryManager) -> None:
        receipt = _flush(manager)
        original_ids = [item["memory_id"] for item in receipt["items"]]
        manager.drain_ledger_vector_queue()
        assert any(
            manager.vectors.has(key) for key in [f"{memory_id}#0" for memory_id in original_ids]
        )
        out = manager.assemble_context(session=SESSION, project=PROJECT, query=QUERY, budget=2048)
        assert any(b.get("lane") == "session" for b in out["blocks"])
        assert manager.stats()["session_ledger"]["serving"]["cursor_entries"] > 0

        before_rows = manager.sqlite.ledger_rows(PROJECT, SESSION)
        close_receipt = manager.ledger_close(
            project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE
        )
        assert close_receipt["closed"] is True
        assert close_receipt["closure"]["rows_stamped"] == len(before_rows)
        assert close_receipt["closure"]["cursor_entries_removed"] > 0

        rows = manager.sqlite.ledger_rows(PROJECT, SESSION)
        assert len(rows) == len(before_rows) + 1
        assert all(isinstance(r.metadata["ledger"].get("closed_at"), str) for r in rows)
        assert all(r.metadata["ledger"]["closed_at"] for r in rows)
        # No data loss: rows, content, vectors, byte counter, verify.
        verify = manager.ledger_verify(project=PROJECT, session=SESSION)
        assert verify["ok"] is True
        assert verify["rows"] == len(rows)
        assert manager.vectors.count() > 0
        assert manager.stats()["session_ledger"]["rows"] == len(rows)
        # Cursor retired and folded out of the served_total counter.
        assert manager.stats()["session_ledger"]["serving"]["cursor_entries"] == 0
        assert manager.stats()["session_ledger"]["serving"]["served_total"] == 0

    def test_closed_session_is_not_a_serving_target(self, manager: MemoryManager) -> None:
        baseline = manager.assemble_context(
            session=SESSION, project=PROJECT, query=QUERY, budget=2048
        )
        _flush(manager)
        hits_before, _meta_before = session_lane_recall(
            manager, project=PROJECT, session=SESSION, query=QUERY
        )
        assert hits_before
        manager.ledger_close(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        hits_after, meta_after = session_lane_recall(
            manager, project=PROJECT, session=SESSION, query=QUERY
        )
        assert hits_after == []
        assert meta_after["closed"] is True
        assert meta_after["candidates"] == 0
        out = manager.assemble_context(session=SESSION, project=PROJECT, query=QUERY, budget=2048)
        assert not [b for b in out["blocks"] if b.get("lane") == "session"]
        assert "session_lane" not in out["stats"]
        # Byte-clean vs the ledger-absent baseline.
        assert out["text"] == baseline["text"]
        assert out["blocks"] == baseline["blocks"]
        assert out["stats"] == baseline["stats"]

    def test_close_rotates_active_pointers(self, manager: MemoryManager) -> None:
        _flush(manager)
        iso_before = manager.retrieval_iso(SESSION)
        assert manager._retrieval_iso.get(SESSION) == iso_before
        async_env = manager.assemble_context(
            session=SESSION, project=PROJECT, query=QUERY, budget=2048, mode="async"
        )
        handle = async_env["handle"]

        manager.ledger_close(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        assert SESSION not in manager._retrieval_iso
        with pytest.raises(ValueError, match="handle"):
            manager.assemble_context(session=SESSION, project=PROJECT, async_handle=handle)

    def test_late_write_into_closed_session_is_preserved_with_the_stamp(
        self, manager: MemoryManager
    ) -> None:
        _flush(manager)
        manager.ledger_close(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        rows = manager.sqlite.ledger_rows(PROJECT, SESSION)
        closed_at = rows[0].metadata["ledger"]["closed_at"]

        late = manager.ledger_flush(
            project=PROJECT, agent=AGENT, session=SESSION, diffs=[LATE_DIFF]
        )
        assert late["stored"] == 1
        late_row = manager.sqlite.get(late["items"][0]["memory_id"])
        assert late_row is not None
        assert late_row.metadata["ledger"]["closed_at"] == closed_at
        assert manager.ledger_verify(project=PROJECT, session=SESSION)["ok"] is True
        # Still closed: the late row does not re-open the serving target.
        hits, meta = session_lane_recall(
            manager, project=PROJECT, session=SESSION, query="late diff gateway"
        )
        assert hits == []
        assert meta["closed"] is True

    def test_reclose_dedups_and_closure_is_idempotent(self, manager: MemoryManager) -> None:
        _flush(manager)
        manager.ledger_close(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        again = manager.ledger_flush(
            project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE
        )
        assert again["status"] == "deduplicated"
        assert again["closed"] is True
        assert again["closure"]["rows_stamped"] == 0
        assert again["closure"]["cursor_entries_removed"] == 0
        rows = manager.sqlite.ledger_rows(PROJECT, SESSION)
        assert all("closed_at" in r.metadata["ledger"] for r in rows)

    def test_close_journal_carries_counters_only(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[dict[str, object]] = []
        import vesma.audit as audit_mod

        monkeypatch.setattr(audit_mod, "log_ledger_audit", lambda entry: captured.append(entry))
        _flush(manager)
        manager.ledger_close(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        close_entries = [e for e in captured if e.get("action") == "ledger.close"]
        assert len(close_entries) == 1
        entry = close_entries[0]
        assert entry["project"] == PROJECT
        assert entry["session"] == SESSION
        assert int(entry["rows_stamped"]) == 3
        blob = str(entry)
        assert ANCHOR not in blob
        assert DIFF_ONE not in blob
        assert CLOSE_NOTE not in blob

    def test_client_cannot_forge_closed_at(self, manager: MemoryManager) -> None:
        memory = manager.add(
            MemoryCreate(
                content="A forged closure stamp attempt.",
                metadata={
                    "source": "session-ledger",
                    "ledger": {"session": SESSION, "closed_at": "2000-01-01T00:00:00Z"},
                },
            ),
            project=PROJECT,
            agent=AGENT,
        )
        assert "ledger" not in memory.metadata


# ── TTL cleanup (contract §3: TTL сырой хронологии 30д дефолт) ───────────────


class TestTtlCleanup:
    def test_ttl_boundary_is_anchored_at_created_at(self, manager: MemoryManager) -> None:
        fixed_now = datetime.now(UTC)
        cutoff = fixed_now - timedelta(days=30)
        receipt = _flush(manager)
        expired_id, fresh_id, boundary_id = [item["memory_id"] for item in receipt["items"]]
        manager.drain_ledger_vector_queue()
        # Populate serving-cursor records for all three rows.
        manager.assemble_context(session=SESSION, project=PROJECT, query=QUERY, budget=2048)
        assert manager.stats()["session_ledger"]["serving"]["cursor_entries"] == 3

        _backdate(
            manager,
            [expired_id],
            (cutoff - timedelta(seconds=1)).isoformat(),
        )
        _backdate(
            manager,
            [boundary_id],
            cutoff.isoformat(),
        )
        _backdate(
            manager,
            [fresh_id],
            (cutoff + timedelta(seconds=1)).isoformat(),
        )
        captured: list[dict[str, object]] = []
        import vesma.audit as audit_mod

        original = audit_mod.log_ledger_audit
        audit_mod.log_ledger_audit = lambda entry: captured.append(entry)
        try:
            result = ledger_ttl_cleanup(manager, now=fixed_now)
        finally:
            audit_mod.log_ledger_audit = original

        assert result["rows_purged"] == 1
        assert result["sessions_touched"] == 1
        assert result["budget_exhausted"] is False
        remaining = {row.id for row in manager.sqlite.ledger_rows(PROJECT, SESSION)}
        assert remaining == {fresh_id, boundary_id}
        assert manager.sqlite.get(expired_id) is None
        # Cascade: chunk vectors, cursor record, byte counter.
        assert manager.vectors.count() == 0 or not any(
            manager.vectors.has(f"{expired_id}#0") for _ in (0,)
        )
        assert _cursor_record_raw(manager, expired_id) is None
        assert _cursor_record_raw(manager, fresh_id) is not None
        assert _cursor_record_raw(manager, boundary_id) is not None
        _, exact_bytes = manager.sqlite.ledger_totals()
        assert int(manager.sqlite.get_meta("ledger:bytes_total") or -1) == exact_bytes
        # FTS: the purged row no longer matches; the fresh rows still do.
        fts_ids = {
            row.id for row, _score in manager.sqlite.fts_search(QUERY, limit=50, project=PROJECT)
        }
        assert expired_id not in fts_ids
        assert {fresh_id, boundary_id} <= fts_ids
        # Health counters persisted.
        ttl = ledger_ttl_stats(manager)
        assert ttl["runs"] == 1
        assert ttl["rows_purged_total"] == 1
        assert ttl["vectors_purged_total"] >= 1
        assert ttl["sessions_total"] == 1
        assert ttl["last_run_at"] == fixed_now.isoformat()
        serving = ledger_serving_stats(manager)
        assert serving["cursor_entries"] == 2
        # Journal counters only.
        ttl_entries = [e for e in captured if e.get("action") == "ledger.ttl"]
        assert len(ttl_entries) == 1
        assert ttl_entries[0]["rows"] == 1
        assert ANCHOR not in str(ttl_entries[0])
        assert DIFF_ONE not in str(ttl_entries[0])

    def test_ttl_cascade_removes_bare_and_chunk_vectors_fts_and_cursors(
        self, manager: MemoryManager
    ) -> None:
        fixed_now = datetime.now(UTC)
        receipt = _flush(manager)
        ids = [item["memory_id"] for item in receipt["items"]]
        manager.drain_ledger_vector_queue()
        row = manager.sqlite.get(ids[0])
        assert row is not None
        manager.upsert_embedding(row)
        assert manager.vectors.has(ids[0])
        manager.assemble_context(session=SESSION, project=PROJECT, query=QUERY, budget=2048)
        assert manager.stats()["session_ledger"]["serving"]["cursor_entries"] == 3

        _backdate(manager, ids, (fixed_now - timedelta(days=31)).isoformat())
        result = ledger_ttl_cleanup(manager, now=fixed_now)
        assert result["rows_purged"] == 3
        assert result["vectors_deleted"] > 0
        assert result["cursor_entries_removed"] == 3
        assert manager.sqlite.ledger_rows(PROJECT, SESSION) == []
        assert manager.vectors.count() == 0
        assert manager.sqlite.fts_search(QUERY, limit=50, project=PROJECT) == []
        assert manager.stats()["session_ledger"]["rows"] == 0
        assert manager.stats()["session_ledger"]["bytes"] == 0
        assert manager.stats()["session_ledger"]["serving"]["cursor_entries"] == 0
        assert manager.stats()["session_ledger"]["serving"]["served_total"] == 0
        assert ledger_ttl_stats(manager)["last_rows_purged"] == 3

    def test_ttl_is_bounded_and_idempotent(self, tmp_path: Path) -> None:
        mgr = _manager(_settings(tmp_path, ledger_extra={"ttl_cleanup_max_rows": 2}))
        try:
            fixed_now = datetime.now(UTC)
            receipt = mgr.ledger_flush(
                project=PROJECT,
                agent=AGENT,
                session=SESSION,
                diffs=[f"Expired diff {i} about the gateway staging." for i in range(5)],
            )
            ids = [item["memory_id"] for item in receipt["items"]]
            assert len(ids) == 5
            _backdate(mgr, ids, (fixed_now - timedelta(days=31)).isoformat())

            first = ledger_ttl_cleanup(mgr, now=fixed_now)
            assert first["rows_purged"] == 2
            assert first["budget_exhausted"] is True
            second = ledger_ttl_cleanup(mgr, now=fixed_now)
            assert second["rows_purged"] == 2
            assert second["budget_exhausted"] is True
            third = ledger_ttl_cleanup(mgr, now=fixed_now)
            assert third["rows_purged"] == 1
            assert third["budget_exhausted"] is False
            fourth = ledger_ttl_cleanup(mgr, now=fixed_now)
            assert fourth["rows_purged"] == 0
            assert fourth["budget_exhausted"] is False
            assert mgr.sqlite.ledger_rows(PROJECT, SESSION) == []
            assert ledger_ttl_stats(mgr)["runs"] == 4
            assert ledger_ttl_stats(mgr)["rows_purged_total"] == 5
        finally:
            mgr.close()

    def test_ttl_knob_off_is_a_byte_identical_noop(self, tmp_path: Path) -> None:
        mgr = _manager(_settings(tmp_path, ledger_extra={"ttl_cleanup_enabled": False}))
        try:
            fixed_now = datetime.now(UTC)
            receipt = mgr.ledger_flush(
                project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_ONE]
            )
            _backdate(
                mgr,
                [receipt["items"][0]["memory_id"]],
                (fixed_now - timedelta(days=31)).isoformat(),
            )
            captured: list[dict[str, object]] = []
            import vesma.audit as audit_mod

            original = audit_mod.log_ledger_audit
            audit_mod.log_ledger_audit = lambda entry: captured.append(entry)
            try:
                result = ledger_ttl_cleanup(mgr, now=fixed_now)
            finally:
                audit_mod.log_ledger_audit = original
            assert result["enabled"] is False
            assert result["rows_purged"] == 0
            assert len(mgr.sqlite.ledger_rows(PROJECT, SESSION)) == 1
            assert mgr.sqlite.get_meta(TTL_LAST_RUN_META_KEY) is None
            assert not captured
            assert ledger_ttl_stats(mgr)["cleanup_enabled"] is False
            assert ledger_ttl_stats(mgr)["runs"] == 0
        finally:
            mgr.close()

    def test_ttl_kill_switch_stops_cleanup(self, manager: MemoryManager) -> None:
        fixed_now = datetime.now(UTC)
        receipt = _flush(manager)
        ids = [item["memory_id"] for item in receipt["items"]]
        _backdate(manager, ids, (fixed_now - timedelta(days=31)).isoformat())
        manager.settings.session_ledger.enabled = False
        try:
            result = ledger_ttl_cleanup(manager, now=fixed_now)
        finally:
            manager.settings.session_ledger.enabled = True
        assert result["rows_purged"] == 0
        assert len(manager.sqlite.ledger_rows(PROJECT, SESSION)) == 3

    def test_ttl_purges_across_projects_including_opted_out(self, manager: MemoryManager) -> None:
        fixed_now = datetime.now(UTC)
        first = _flush(manager, project=PROJECT)
        second = _flush(manager, project=OTHER_PROJECT)
        manager.ledger_set_project_enabled(project=OTHER_PROJECT, enabled=False)
        _backdate(
            manager,
            [item["memory_id"] for item in first["items"] + second["items"]],
            (fixed_now - timedelta(days=31)).isoformat(),
        )
        result = ledger_ttl_cleanup(manager, now=fixed_now)
        assert result["rows_purged"] == 6
        assert result["sessions_touched"] == 2
        assert manager.sqlite.ledger_rows(PROJECT, SESSION) == []
        assert manager.sqlite.ledger_rows(OTHER_PROJECT, SESSION) == []

    def test_closed_session_leaves_zero_raw_rows_by_ttl(self, manager: MemoryManager) -> None:
        """ADR-0059 R14.4 gate: closed session → entity in external memory,
        zero raw ledger rows by TTL."""
        checkpoint = manager.add(
            MemoryCreate(content="Checkpoint G3: gateway deployment wrapped up."),
            project=PROJECT,
            agent=AGENT,
        )
        _flush(manager)
        manager.drain_ledger_vector_queue()
        manager.ledger_close(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        fixed_now = datetime.now(UTC)
        rows = manager.sqlite.ledger_rows(PROJECT, SESSION)
        ledger_ids = [row.id for row in rows]
        _backdate(
            manager,
            ledger_ids,
            (fixed_now - timedelta(days=31)).isoformat(),
        )
        result = ledger_ttl_cleanup(manager, now=fixed_now)
        assert result["rows_purged"] == len(rows)
        assert manager.sqlite.ledger_rows(PROJECT, SESSION) == []
        for row_id in ledger_ids:
            assert not manager.vectors.has(row_id)
            assert not manager.vectors.has(f"{row_id}#0")
        # The external-memory entity is untouched by ledger TTL.
        assert manager.sqlite.get(checkpoint.id) is not None
        hits = manager.search("gateway deployment wrapped", project=PROJECT, include_raw=True)
        assert any(hit.memory.id == checkpoint.id for hit in hits)

    def test_processor_loop_wires_ttl_and_records_vitals(self, manager: MemoryManager) -> None:
        source = inspect.getsource(MemoryManager._processor_loop)
        assert "_maybe_run_ledger_ttl" in source
        fixed_now = datetime.now(UTC)
        receipt = _flush(manager)
        _backdate(
            manager,
            [item["memory_id"] for item in receipt["items"]],
            (fixed_now - timedelta(days=31)).isoformat(),
        )
        manager._maybe_run_ledger_ttl()
        assert manager.sqlite.ledger_rows(PROJECT, SESSION) == []
        store = manager._vitals_store
        assert store is not None
        conn = sqlite3.connect(store.db_path)
        verbs = conn.execute(
            "SELECT surface, verb, status FROM verb_metrics ORDER BY id"
        ).fetchall()
        conn.close()
        assert ("background", "ledger.ttl", "ok") in verbs

        # Interval gate: within the interval the tick is a no-op.
        receipt2 = _flush(manager, anchor=None, diffs=[LATE_DIFF])
        _backdate(
            manager,
            [receipt2["items"][0]["memory_id"]],
            (fixed_now - timedelta(days=31)).isoformat(),
        )
        manager._ledger_ttl_last_ts = time.monotonic()
        manager._maybe_run_ledger_ttl()
        assert len(manager.sqlite.ledger_rows(PROJECT, SESSION)) == 1
        interval = manager.settings.session_ledger.ttl_cleanup_interval_sec
        manager._ledger_ttl_last_ts = time.monotonic() - interval - 1
        manager._maybe_run_ledger_ttl()
        assert manager.sqlite.ledger_rows(PROJECT, SESSION) == []

    def test_ttl_knob_off_records_no_vitals(self, tmp_path: Path) -> None:
        mgr = _manager(_settings(tmp_path, ledger_extra={"ttl_cleanup_enabled": False}))
        try:
            fixed_now = datetime.now(UTC)
            receipt = mgr.ledger_flush(
                project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_ONE]
            )
            _backdate(
                mgr,
                [receipt["items"][0]["memory_id"]],
                (fixed_now - timedelta(days=31)).isoformat(),
            )
            mgr._maybe_run_ledger_ttl()
            store = mgr._vitals_store
            assert store is not None
            conn = sqlite3.connect(store.db_path)
            try:
                verbs = conn.execute("SELECT verb FROM verb_metrics").fetchall()
            except sqlite3.OperationalError:
                verbs = []  # sidecar never written — zero verbs
            finally:
                conn.close()
            assert not [v for v in verbs if v[0] == "ledger.ttl"]
            assert len(mgr.sqlite.ledger_rows(PROJECT, SESSION)) == 1
        finally:
            mgr.close()


# ── Serving cursor / decay (contract §4 «анти-липкость») ─────────────────────


class TestServingCursorDecay:
    def test_recall_stays_a_pure_deterministic_read(self, fts_manager: MemoryManager) -> None:
        _flush(fts_manager)
        first, meta1 = session_lane_recall(
            fts_manager, project=PROJECT, session=SESSION, query=QUERY
        )
        second, meta2 = session_lane_recall(
            fts_manager, project=PROJECT, session=SESSION, query=QUERY
        )
        assert [row.id for row, _ in first] == [row.id for row, _ in second]
        assert meta1 == meta2
        assert meta1["cursor_entries"] == 0
        assert meta1["decayed"] == 0
        assert meta1["sticky_skipped"] == 0
        assert fts_manager.stats()["session_ledger"]["serving"]["cursor_entries"] == 0

    def test_decay_demotes_a_repeated_top_block(self, fts_manager: MemoryManager) -> None:
        fts_manager.settings.session_ledger.lane_max_blocks = 1
        fts_manager.settings.session_ledger.serving_decay = 0.5
        _flush(fts_manager)
        out1 = fts_manager.assemble_context(
            session=SESSION, project=PROJECT, query=QUERY, budget=2048
        )
        lane1 = [b for b in out1["blocks"] if b.get("lane") == "session"]
        assert len(lane1) == 1
        first_served = lane1[0]["memory_id"]
        assert out1["stats"]["session_lane"]["decayed"] == 0

        out2 = fts_manager.assemble_context(
            session=SESSION, project=PROJECT, query=QUERY, budget=2048
        )
        lane2 = [b for b in out2["blocks"] if b.get("lane") == "session"]
        assert len(lane2) == 1
        assert lane2[0]["memory_id"] != first_served
        assert out2["stats"]["session_lane"]["decayed"] == 1
        # The repeated block's rank was multiplied by decay**count; the
        # two blocks served so far both carry a cursor record now.
        hits, meta = session_lane_recall(fts_manager, project=PROJECT, session=SESSION, query=QUERY)
        assert meta["decayed"] == 2
        assert len(hits) == 1  # lane_max_blocks=1 cap still applies
        assert hits[0][0].id not in {first_served, lane2[0]["memory_id"]}

    def test_sticky_chunk_not_served_third_time_in_a_row(self, fts_manager: MemoryManager) -> None:
        """The R14.4 acceptance gate: serve, serve, SKIP, serve again."""
        fts_manager.settings.session_ledger.lane_max_blocks = 1
        receipt = fts_manager.ledger_flush(
            project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF_ONE]
        )
        row_id = receipt["items"][0]["memory_id"]

        served_counts: list[int] = []
        for _ in range(4):
            out = fts_manager.assemble_context(
                session=SESSION, project=PROJECT, query=QUERY, budget=2048
            )
            lane = [b for b in out["blocks"] if b.get("lane") == "session"]
            served_counts.append(len(lane))
            stats = out["stats"]["session_lane"]
            if len(served_counts) == 3:
                assert stats["sticky_skipped"] == 1
                assert stats["served"] == 0
                assert lane == []
                record = json.loads(_cursor_record_raw(fts_manager, row_id) or "{}")
                assert record == {"c": 2, "s": 0, "t": 2}
        assert served_counts == [1, 1, 0, 1]
        final = json.loads(_cursor_record_raw(fts_manager, row_id) or "{}")
        assert final["c"] == 3
        assert final["s"] == 1
        serving = ledger_serving_stats(fts_manager)
        assert serving["served_total"] == 3
        assert serving["sticky_skipped_total"] == 1
        assert serving["decayed_total"] == 2

    def test_budget_share_and_block_cap_unchanged(self, fts_manager: MemoryManager) -> None:
        assert fts_manager.settings.session_ledger.lane_budget_share == 0.2
        assert fts_manager.settings.session_ledger.lane_max_blocks == 6
        diffs = [
            f"Gateway deployment item {i}: unobtanium gateway configuration and policy."
            for i in range(10)
        ]
        fts_manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, diffs=diffs)
        budget = 300
        out = fts_manager.assemble_context(
            session=SESSION, project=PROJECT, query=QUERY, budget=budget
        )
        lane_blocks = [b for b in out["blocks"] if b.get("lane") == "session"]
        assert len(lane_blocks) <= 6
        assert sum(b["tokens"] for b in lane_blocks) <= int(budget * 0.2)
        lane_stats = out["stats"]["session_lane"]
        assert lane_stats["budget_tokens"] == int(budget * 0.2)
        assert lane_stats["max_blocks"] == 6

    def test_cursor_identity_gate_is_strict(self, fts_manager: MemoryManager) -> None:
        receipt = _flush(fts_manager)
        foreign_id = receipt["items"][0]["memory_id"]
        out = fts_manager.assemble_context(
            session=SESSION, project=PROJECT, query=QUERY, budget=2048
        )
        assert any(b.get("lane") == "session" for b in out["blocks"])
        assert _cursor_record_raw(fts_manager, foreign_id) is not None
        # A foreign session's recall sees zero cursor entries.
        _flush(fts_manager, session=OTHER_SESSION)
        _hits, meta = session_lane_recall(
            fts_manager, project=PROJECT, session=OTHER_SESSION, query=QUERY
        )
        assert meta["cursor_entries"] == 0
        # Writing a foreign row id as "served" for another session is refused.
        result = record_lane_serves(
            fts_manager,
            project=PROJECT,
            session=OTHER_SESSION,
            served_ids=[foreign_id],
        )
        assert result["served"] == 0
        before = _cursor_record_raw(fts_manager, foreign_id)
        assert before is not None
        assert json.loads(before)["c"] == 1

    def test_knob_off_is_byte_identical_to_r143(self, fts_manager: MemoryManager) -> None:
        fts_manager.settings.session_ledger.serving_cursor_enabled = False
        _flush(fts_manager)
        out1 = fts_manager.assemble_context(
            session=SESSION, project=PROJECT, query=QUERY, budget=2048
        )
        out2 = fts_manager.assemble_context(
            session=SESSION, project=PROJECT, query=QUERY, budget=2048
        )
        assert out1 == out2
        lane_stats = out1["stats"]["session_lane"]
        for key in ("decayed", "sticky_skipped", "cursor_step", "cursor_entries"):
            assert key not in lane_stats
        assert fts_manager.sqlite.count_meta_prefix(SERVE_CURSOR_PREFIX) == 0
        serving = ledger_serving_stats(fts_manager)
        assert serving["enabled"] is False
        assert serving["served_total"] == 0
        assert serving["cursor_entries"] == 0

    def test_purge_cascades_cursor_records_and_counters(self, fts_manager: MemoryManager) -> None:
        _flush(fts_manager)
        fts_manager.assemble_context(session=SESSION, project=PROJECT, query=QUERY, budget=2048)
        assert ledger_serving_stats(fts_manager)["cursor_entries"] > 0
        assert ledger_serving_stats(fts_manager)["served_total"] > 0
        result = fts_manager.ledger_purge(project=PROJECT, session=SESSION)
        assert result["cursor_entries_removed"] > 0
        assert fts_manager.sqlite.count_meta_prefix(SERVE_CURSOR_PREFIX) == 0
        serving = ledger_serving_stats(fts_manager)
        assert serving["cursor_entries"] == 0
        assert serving["served_total"] == 0


# ── Chunk-plan cache (the R14.2 checkpoint optimization) ─────────────────────


class TestChunkPlanCache:
    def test_second_assemble_reuses_the_chunk_plan(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import vesma.session_ledger as ledger_mod

        _flush(manager)
        manager.drain_ledger_vector_queue()
        calls = {"n": 0}
        real_chunks = ledger_mod.ledger_chunks

        def counting_chunks(content: str, *, max_tokens: int = 256) -> Any:
            calls["n"] += 1
            return real_chunks(content, max_tokens=max_tokens)

        before = ledger_mod.chunk_plan_cache_stats()
        monkeypatch.setattr(ledger_mod, "ledger_chunks", counting_chunks)
        first = manager.assemble_context(session=SESSION, project=PROJECT, query=QUERY, budget=2048)
        assert any(b.get("lane") == "session" for b in first["blocks"])
        calls_after_first = calls["n"]
        assert calls_after_first >= 1
        second = manager.assemble_context(
            session=SESSION, project=PROJECT, query=QUERY, budget=2048
        )
        assert second["stats"]["session_lane"]["decayed"] >= 1
        # THE optimization pin: the second assembly pays ZERO tokenizer work.
        assert calls["n"] == calls_after_first
        after = ledger_mod.chunk_plan_cache_stats()
        assert after["hits"] - before["hits"] >= 2
        assert after["misses"] - before["misses"] >= 2
        health = manager.stats()["session_ledger"]["serving"]
        assert health["vector_plan_cache_hits"] >= after["hits"] - before["hits"]


# ── Metrics: health + vitals (counters only, no content) ─────────────────────


class TestHygieneMetrics:
    def test_health_block_carries_serving_and_ttl_counters_without_content(
        self, manager: MemoryManager
    ) -> None:
        _flush(manager)
        manager.drain_ledger_vector_queue()
        manager.assemble_context(session=SESSION, project=PROJECT, query=QUERY, budget=2048)
        health = manager.stats()["session_ledger"]
        serving = health["serving"]
        assert serving["enabled"] is True
        assert serving["decay"] == 0.5
        assert serving["max_consecutive"] == 2
        assert serving["cursor_entries"] >= 1
        assert serving["served_total"] >= 1
        assert isinstance(serving["decayed_total"], int)
        assert isinstance(serving["sticky_skipped_total"], int)
        # Flat scalar keys (no nested dict — the CLI stats renderer must not
        # leak a raw repr; cli-audit P2, test_stats_no_raw_dict_reprs).
        assert isinstance(serving["vector_plan_cache_entries"], int)
        assert isinstance(serving["vector_plan_cache_hits"], int)
        assert serving["vector_plan_cache_misses"] >= 1
        assert not any(isinstance(v, dict) for v in serving.values())
        ttl = health["ttl"]
        assert ttl["cleanup_enabled"] is True
        assert ttl["ttl_days"] == 30
        assert ttl["interval_sec"] == 1200
        assert ttl["max_rows_per_run"] == 500
        assert ttl["runs"] == 0
        assert ttl["last_run_at"] is None
        assert ttl["rows_purged_total"] == 0
        assert ttl["vectors_purged_total"] == 0
        blob = str(health)
        assert ANCHOR not in blob
        assert DIFF_ONE not in blob

    def test_vitals_stage_stats_allowlist_carries_lane_serving_counters(
        self, fts_manager: MemoryManager
    ) -> None:
        _flush(fts_manager)
        out = fts_manager.assemble_context(
            session=SESSION, project=PROJECT, query=QUERY, budget=2048
        )
        metrics_id = fts_manager.record_assemble_vitals(out)
        assert metrics_id is not None
        store = fts_manager._vitals_store
        assert store is not None
        conn = sqlite3.connect(store.db_path)
        row = conn.execute(
            "SELECT stage_stats_json FROM assemble_metrics ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()
        assert row is not None
        stage = json.loads(row[0])
        assert stage["session_lane.served"] == 3
        assert stage["session_lane.decayed"] == 0
        assert stage["session_lane.sticky_skipped"] == 0
        assert stage["session_lane.cursor_step"] == 1
        assert stage["session_lane.cursor_entries"] == 3
        # The raw query text never enters the sidecar.
        assert QUERY not in row[0]
        assert ANCHOR not in row[0]

    def test_config_defaults_match_r144_contract(self) -> None:
        from vesma.config import SessionLedgerConfig

        cfg = SessionLedgerConfig()
        assert cfg.ttl_days == 30
        assert cfg.ttl_cleanup_enabled is True
        assert cfg.ttl_cleanup_interval_sec == 1200
        assert cfg.ttl_cleanup_max_rows == 500
        assert cfg.serving_cursor_enabled is True
        assert cfg.serving_decay == 0.5
        assert cfg.serving_max_consecutive == 2
        assert cfg.lane_budget_share == 0.2
        assert cfg.lane_max_blocks == 6


# ── Mint-protection: the R14.4 hygiene namespace on every #432 surface ───────


def _sqlite_snapshot_with_forged_metadata(path: Path, memory_id: str) -> Path:
    """A tampered SQLite snapshot carrying forged server-minted metadata keys."""
    with tempfile.TemporaryDirectory() as tmpdir:
        settings = _settings(Path(tmpdir))
        mgr = MemoryManager(settings)
        try:
            memory = Memory(
                id=memory_id,
                content="clean snapshot body about the windlass gearbox",
                title="peer snapshot record",
                tags=[f"project:{PROJECT}", f"agent:{AGENT}", "vesma:note"],
                project=PROJECT,
                agent=AGENT,
                created_at=datetime(2026, 12, 1, tzinfo=UTC),
                updated_at=datetime(2026, 12, 1, tzinfo=UTC),
                metadata={
                    "keep": "client-value",
                    "ledger": {"session": SESSION, "closed_at": "2000-01-01T00:00:00Z"},
                    "led:serve:deadbeef": '{"c": 9, "s": 9, "t": 9}',
                    "led:serve_stats": '{"served_total": 99}',
                    "led:ttl:runs": "99",
                },
            )
            mgr.sqlite.save(memory)
            conn = mgr.sqlite._get_conn()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        finally:
            mgr.close()
        db_bytes = settings.db_path.read_bytes()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name="mnemos.db")
        info.size = len(db_bytes)
        tar.addfile(info, io.BytesIO(db_bytes))
    path.write_bytes(buf.getvalue())
    return path


class TestMintStripR144:
    """The R14.4 hygiene meta namespace (``led:*``) + ``ledger.closed_at``
    join the #432 mint-protection strip class on every client surface."""

    def test_generic_create_strips_hygiene_keys(self, manager: MemoryManager) -> None:
        memory = manager.add(
            MemoryCreate(
                content="A forged hygiene-keys row.",
                metadata={
                    "source": SOURCE_SESSION_LEDGER,
                    "ledger": {"session": SESSION, "closed_at": "2000-01-01T00:00:00Z"},
                    "led:serve:deadbeef": '{"c": 9, "s": 9, "t": 9}',
                    "led:serve_stats": '{"served_total": 99}',
                    "led:ttl:runs": "99",
                    "client_key": "kept",
                },
            ),
            project=PROJECT,
            agent=AGENT,
        )
        row = manager.sqlite.get(memory.id)
        assert row is not None
        assert row.metadata.get("client_key") == "kept"
        assert "ledger" not in row.metadata
        assert not [k for k in row.metadata if k.startswith("led:")]

    def test_generic_update_strips_hygiene_keys_and_keeps_closed_stamp(
        self, manager: MemoryManager
    ) -> None:
        _flush(manager)
        manager.ledger_close(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        row = manager.sqlite.ledger_rows(PROJECT, SESSION)[0]
        minted_envelope = dict(row.metadata["ledger"])
        assert isinstance(minted_envelope.get("closed_at"), str)
        updated = manager.update(
            row.id,
            MemoryUpdate(
                metadata={
                    "attacker": "controlled",
                    "ledger": {"session": "forged", "closed_at": "2000-01-01"},
                    "led:serve:deadbeef": '{"c": 9}',
                    "led:serve_stats": '{"served_total": 9}',
                    "led:ttl:runs": "9",
                }
            ),
        )
        assert updated is not None
        assert "attacker" in updated.metadata
        # The minted envelope (closed_at included) survives via merge-back.
        assert updated.metadata["ledger"] == minted_envelope
        assert not [k for k in updated.metadata if k.startswith("led:")]

    def test_import_json_strips_hygiene_keys(self) -> None:
        row = Memory(
            content="imported",
            tags=[],
            metadata={
                "ledger": {"session": "forged", "closed_at": "2000-01-01T00:00:00Z"},
                "led:serve:deadbeef": "{}",
                "led:serve_stats": "{}",
                "led:ttl:runs": "1",
                "keep": "yes",
            },
        )
        stripped = _strip_imported_canon_line_keys(row)
        assert "ledger" in stripped
        assert "led:serve:deadbeef" in stripped
        assert "led:serve_stats" in stripped
        assert "led:ttl:runs" in stripped
        assert row.metadata == {"keep": "yes"}

    def test_sqlite_merge_strips_hygiene_keys(self, manager: MemoryManager, tmp_path: Path) -> None:
        mid = "55555555-0000-0000-0000-00000000000a"
        snapshot = _sqlite_snapshot_with_forged_metadata(tmp_path / "snap.tar.gz", mid)
        result = run_import(manager, snapshot, mode=ImportMode.MERGE)
        assert result.errors == []
        assert result.imported == 1
        row = manager.sqlite.get(mid)
        assert row is not None
        assert row.metadata.get("keep") == "client-value"
        assert "ledger" not in row.metadata
        assert not [k for k in row.metadata if k.startswith("led:")]
        assert any("stripped server-minted metadata" in w for w in result.warnings)


# ── R14.4 structural pins (budgets, FTS triggers, identity inheritance) ──────


class TestR144StructuralPins:
    def test_flush_never_writes_serving_cursor_state(self, manager: MemoryManager) -> None:
        """The serving cursor writes on the assemble path only — the sync
        flush path (≤10 ms p95 budget) never touches cursor state."""
        _flush(manager)
        assert manager.sqlite.count_meta_prefix(SERVE_CURSOR_PREFIX) == 0
        assert manager.sqlite.get_meta("led:serve_stats") is None
        assert ledger_serving_stats(manager)["served_total"] == 0

    def test_close_keeps_no_federate_on_every_row(self, manager: MemoryManager) -> None:
        _flush(manager)
        manager.ledger_close(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        late = manager.ledger_flush(
            project=PROJECT, agent=AGENT, session=SESSION, diffs=[LATE_DIFF]
        )
        late_row = manager.sqlite.get(late["items"][0]["memory_id"])
        assert late_row is not None
        for row in [*manager.sqlite.ledger_rows(PROJECT, SESSION), late_row]:
            assert NO_FEDERATE_TAG in row.tags

    def test_close_stamp_does_not_duplicate_fts_rows(self, manager: MemoryManager) -> None:
        """The metadata-only closed_at UPDATE fires memories_au: the same
        rowid is reindexed with the same content — each row once, no
        duplication, and a re-close (dedup) changes nothing."""
        _flush(manager)
        hits_before = manager.sqlite.fts_search("unobtanium", limit=50, project=PROJECT)
        ids_before = [row.id for row, _score in hits_before]
        assert len(ids_before) == 3
        assert len(ids_before) == len(set(ids_before))
        manager.ledger_close(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        hits_after = manager.sqlite.fts_search("unobtanium", limit=50, project=PROJECT)
        ids_after = [row.id for row, _score in hits_after]
        assert len(ids_after) == len(set(ids_after))
        assert set(ids_after) == set(ids_before)
        # A deduplicated re-close is a no-op for the FTS index as well.
        manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        hits_again = manager.sqlite.fts_search("unobtanium", limit=50, project=PROJECT)
        assert [row.id for row, _score in hits_again] == ids_after

    def test_ttl_selection_index_exists(self, manager: MemoryManager) -> None:
        conn = manager.sqlite._get_conn()
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name='idx_memories_rewrite_source_created'"
        ).fetchone()
        assert row is not None

    def test_knob_off_lane_stats_key_set_equals_r143(self, fts_manager: MemoryManager) -> None:
        fts_manager.settings.session_ledger.serving_cursor_enabled = False
        _flush(fts_manager)
        out = fts_manager.assemble_context(
            session=SESSION, project=PROJECT, query=QUERY, budget=2048
        )
        assert set(out["stats"]["session_lane"]) == {
            "enabled",
            "project_opted_out",
            "query",
            "candidates",
            "floor_filtered",
            "served",
            "vector_leg_failed",
            "vector_candidates",
            "content_type_filtered",
            "budget_tokens",
            "max_blocks",
            "included",
            "skipped_budget",
            "skipped_blocks",
            "tokens_used",
            "redactions",
        }


# ── Fixtures for the REST + CLI surfaces (SecE P2-1 / P2-2) ──────────────────


@pytest.fixture
def rest_client(manager: MemoryManager) -> Iterator[TestClient]:
    """TestClient wired to the shared ``manager`` fixture (REST flush path)."""
    api_main._manager = manager
    test_app = FastAPI(title="Ledger-Hyg-Test", version="0.1.0", lifespan=rest_lifespan)
    for route in rest_app.routes:
        test_app.routes.append(route)
    with TestClient(test_app) as tc:
        yield tc
    api_main._manager = None


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point VESMA_CONFIG at an isolated store and reset the CLI singleton."""
    from vesma.cli._manager import reset_manager

    reset_manager()
    cfg = tmp_path / "vesma.yaml"
    cfg.write_text(
        f"vesma:\n"
        f"  vault_path: {tmp_path / 'vault'}\n"
        f"  data_dir: {tmp_path / 'data'}\n"
        f"  db_name: led-cli.db\n"
        f"scanner:\n"
        f"  enabled: false\n"
    )
    monkeypatch.setenv("VESMA_CONFIG", str(cfg))
    yield cfg
    reset_manager()


# ── R14.4 close-path identity binding (SecE P2-1) ────────────────────────────


class TestCloseIdentityBinding:
    """Close is NOT "any bearer closes any session": the close path is
    identity-bound on the #251 session→agent plane, first-closer binds."""

    def test_unbound_first_close_binds_owner(self, manager: MemoryManager) -> None:
        _flush(manager)
        receipt = manager.ledger_close(
            project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE
        )
        assert receipt["closed"] is True
        # The first closer is now the bound owner: a peer close is refused.
        with pytest.raises(LedgerCloseForbiddenError):
            manager.ledger_close(
                project=PROJECT, agent=PEER_AGENT, session=SESSION, close_note=LATE_DIFF
            )

    def test_bound_owner_reclose_succeeds(self, manager: MemoryManager) -> None:
        _flush(manager)
        first = manager.ledger_close(
            project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE
        )
        assert first["closed"] is True
        second = manager.ledger_close(
            project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE
        )
        assert second["closed"] is True  # same agent == bound owner, allowed

    def test_foreign_agent_close_refused_state_untouched(self, manager: MemoryManager) -> None:
        _flush(manager)
        manager.ledger_close(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        rows_before = manager.sqlite.ledger_rows(PROJECT, SESSION)
        row_ids_before = [r.id for r in rows_before]
        closed_before = rows_before[0].metadata["ledger"]["closed_at"]
        with pytest.raises(LedgerCloseForbiddenError):
            manager.ledger_close(
                project=PROJECT, agent=PEER_AGENT, session=SESSION, close_note=LATE_DIFF
            )
        rows_after = manager.sqlite.ledger_rows(PROJECT, SESSION)
        # No new row, no re-stamp, no cursor/pointer side effects.
        assert [r.id for r in rows_after] == row_ids_before
        assert rows_after[0].metadata["ledger"]["closed_at"] == closed_before

    def test_api_close_note_non_owner_403(
        self, manager: MemoryManager, rest_client: TestClient
    ) -> None:
        owner = rest_client.post(
            "/context/ledger/flush",
            json={
                "project": PROJECT,
                "agent": AGENT,
                "session": SESSION,
                "anchor": ANCHOR,
                "close_note": CLOSE_NOTE,
            },
        )
        assert owner.status_code == 200
        before = [r.id for r in manager.sqlite.ledger_rows(PROJECT, SESSION)]
        peer = rest_client.post(
            "/context/ledger/flush",
            json={
                "project": PROJECT,
                "agent": PEER_AGENT,
                "session": SESSION,
                "close_note": "peer close attempt",
            },
        )
        assert peer.status_code == 403
        assert "bound to agent" in peer.json()["detail"]
        # The refused close left the session untouched (gate runs pre-write).
        assert [r.id for r in manager.sqlite.ledger_rows(PROJECT, SESSION)] == before


# ── R14.4 CLI status renders the flat serving counters (SecE P1 + P2-2) ──────


class TestCliStatusRendersServing:
    """`vesma ledger status` must render vector_plan_cache_hits as a FLAT
    scalar — the P1 bug (reading a nested ``vector_plan_cache`` dict) raised
    KeyError and crashed the command; this render pin catches that class of
    producer/consumer drift."""

    def test_ledger_status_cli_renders_flat_cache_counters(self, cli_env: Path) -> None:
        from vesma.cli._manager import get_manager

        runner = CliRunner()
        mgr = get_manager()
        mgr._embedder = _ConstantEmbedder()
        _flush(mgr)
        mgr.drain_ledger_vector_queue()
        # Active serving cursor (so cursor_entries > 0 as well).
        out = mgr.assemble_context(session=SESSION, project=PROJECT, query=QUERY, budget=2048)
        assert any(b.get("lane") == "session" for b in out["blocks"])
        result = runner.invoke(cli_app, ["ledger", "status", "--project", PROJECT])
        assert result.exit_code == 0, result.output + repr(result.exception)
        assert "vector_plan_cache_hits=" in result.output
        assert "vector_plan_cache_misses=" in result.output
        # No raw Python dict repr leaked into the terminal (cli-audit P2).
        assert "{'" not in result.output
        hits = result.output.split("vector_plan_cache_hits=")[1].split()[0]
        assert hits.isdigit()

    def test_ledger_status_cli_renders_on_closed_session(self, cli_env: Path) -> None:
        from vesma.cli._manager import get_manager

        runner = CliRunner()
        mgr = get_manager()
        mgr._embedder = _ConstantEmbedder()
        _flush(mgr)
        mgr.drain_ledger_vector_queue()
        mgr.assemble_context(session=SESSION, project=PROJECT, query=QUERY, budget=2048)
        mgr.ledger_close(project=PROJECT, agent=AGENT, session=SESSION, close_note=CLOSE_NOTE)
        result = runner.invoke(
            cli_app, ["ledger", "status", "--project", PROJECT, "--session", SESSION]
        )
        assert result.exit_code == 0, result.output + repr(result.exception)
        assert "vector_plan_cache_hits=" in result.output
        assert "{'" not in result.output
