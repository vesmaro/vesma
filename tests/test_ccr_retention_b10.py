"""B1.0 (ADR-0053 wave B1) — CCR retention + retrieve-journaling pins.

Pins the retention contract of the CCR store after the owner-ratified
TTL change (2026-12-04): the default ``ttl_days`` is 30; an entry at 29
days survives a cleanup pass while a 31-day-old entry is swept by the
background cleanup tick; the byte-stable ``[compressed: ...]`` marker
format is never touched by TTL cleanup (markers are a persisted data
format — cleanup deletes rows, it never rewrites bytes); and every MCP
``vesma_retrieve`` call is journaled into ``verb_metrics``
(``surface='mcp'``) — including a refuse-on-secret issuance, which
additionally logs the explicit refusal line.
"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from vesma.ccr import build_marker, cleanup, compress, content_hash
from vesma.config import CCRConfig, Settings
from vesma.manager import MemoryManager
from vesma.storage.sqlite_store import SQLiteStore

# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def store(tmp_path: Path) -> SQLiteStore:
    s = SQLiteStore(tmp_path / "test.db")
    yield s
    s.close()


@pytest.fixture
def ttl30() -> CCRConfig:
    """Store-level CCR config carrying the ratified default TTL."""
    return CCRConfig(min_size_chars=100, max_entries=100, ttl_days=30)


@pytest.fixture
def manager(tmp_path: Path) -> MemoryManager:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        settings = Settings(
            vesma={
                "vault_path": str(tmp / "vault"),
                "data_dir": str(tmp / "data"),
                "db_name": "test.db",
            },
            ccr={"min_size_chars": 100, "max_entries": 100, "ttl_days": 30},
        )
        settings.resolve_paths()
        mgr = MemoryManager(settings)
        yield mgr
        mgr.close()


@pytest.fixture
def refuse_manager(tmp_path: Path) -> MemoryManager:
    """Manager with the ADR-0018 P0 refuse-on-secret issuance gate ON."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        settings = Settings(
            vesma={
                "vault_path": str(tmp / "vault"),
                "data_dir": str(tmp / "data"),
                "db_name": "test.db",
            },
            ccr={
                "min_size_chars": 100,
                "max_entries": 100,
                "ttl_days": 30,
                "retrieve_refuse_on_secret": True,
            },
        )
        settings.resolve_paths()
        mgr = MemoryManager(settings)
        yield mgr
        mgr.close()


# ── Helpers ───────────────────────────────────────────────────────────────────


def _large_log(n_lines: int = 200) -> str:
    """Cacheable log-like content (>min_size_chars)."""
    lines = [
        f"2026-12-01T10:00:{i % 60:02d}Z INFO worker-{i % 8} processing item {i}"
        for i in range(n_lines)
    ]
    return "\n".join(lines)


# github-token pattern: ghp_ + 36 chars of [A-Za-z0-9] (all-same-char →
# zero entropy, so the high-entropy leg never fires on it).
FAKE_GITHUB_TOKEN = "ghp_" + "f" * 36


def _secret_log() -> str:
    """Log-like content carrying one secret line (>100 chars, cacheable)."""
    lines = [f"2026-12-01T11:00:{i % 60:02d}Z INFO worker processing item {i}" for i in range(20)]
    lines.append(
        "2026-12-01T11:01:00Z CONFIG the unobtanium service authenticates "
        f"with api key {FAKE_GITHUB_TOKEN}"
    )
    lines.append("2026-12-01T11:01:01Z INFO shutdown complete")
    return "\n".join(lines)


def _backdate(store: SQLiteStore, h: str, days: int) -> None:
    """Rewrite a cache row's created_at to ``days`` ago (test clock)."""
    conn = store._get_conn()
    old = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    conn.execute("UPDATE ccr_cache SET created_at=? WHERE hash=?", (old, h))
    conn.commit()


def _verb_rows(mgr: MemoryManager) -> list[tuple[str, str, str]]:
    """All (surface, verb, status) rows of the manager's verb ledger."""
    store = mgr._vitals_store
    assert store is not None
    conn = sqlite3.connect(store.db_path)
    try:
        rows = conn.execute("SELECT surface, verb, status FROM verb_metrics ORDER BY id").fetchall()
    finally:
        conn.close()
    return rows


# ── B1.0 pin: the ratified default ────────────────────────────────────────────


class TestDefaultTTLPin:
    def test_default_ttl_days_is_30(self) -> None:
        """Owner-ratified 2026-12-04: the CCR store default TTL is 30 days."""
        assert CCRConfig().ttl_days == 30

    def test_manager_stats_report_ttl_days(self, manager: MemoryManager) -> None:
        """The manager surfaces the TTL via ccr_stats — wiring reads config."""
        assert manager.ccr_stats()["ttl_days"] == 30


# ── TTL boundary tests ────────────────────────────────────────────────────────


class TestTTLCleanupBoundaries:
    def test_entry_at_29_days_survives(self, store: SQLiteStore, ttl30: CCRConfig) -> None:
        """A record aged 29 days is still inside the 30-day window."""
        text = _large_log()
        compress(text, store=store, config=ttl30, profile="log")
        h = content_hash(text)
        _backdate(store, h, days=29)
        counts = cleanup(store=store, config=ttl30)
        assert counts == {"ttl_deleted": 0, "lru_evicted": 0}
        assert store.ccr_get(h) is not None

    def test_entry_at_31_days_swept_by_background_tick(self, tmp_path: Path) -> None:
        """A record aged 31 days is deleted by the cleanup TICK itself
        (_maybe_run_ccr_cleanup → ccr_cleanup → store TTL sweep), and the
        tick journals the ccr.cleanup verb row."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            settings = Settings(
                vesma={
                    "vault_path": str(tmp / "vault"),
                    "data_dir": str(tmp / "data"),
                    "db_name": "test.db",
                },
                ccr={"min_size_chars": 100, "max_entries": 100, "ttl_days": 30},
            )
            settings.resolve_paths()
            mgr = MemoryManager(settings)
            try:
                result = mgr.compress_content(_large_log(), profile="log", project="t")
                assert result["cached"] is True
                h = result["hash"]
                _backdate(mgr.sqlite, h, days=31)
                # First tick call runs immediately (_ccr_cleanup_last_ts == 0).
                mgr._maybe_run_ccr_cleanup()
                assert mgr.sqlite.ccr_get(h) is None
                assert mgr.sqlite.ccr_count() == 0
                # The tick's own journal row (vitals boundary #4).
                assert ("background", "ccr.cleanup", "ok") in _verb_rows(mgr)
            finally:
                mgr.close()


# ── Marker byte-stability pins ────────────────────────────────────────────────


class TestMarkerByteStability:
    def test_marker_bytes_independent_of_ttl(self, store: SQLiteStore) -> None:
        """The [compressed: ...] marker is a byte-stable persisted data
        format: changing ttl_days never changes the minted marker bytes."""
        text = _large_log()
        cfg7 = CCRConfig(min_size_chars=100, max_entries=100, ttl_days=7)
        cfg30 = CCRConfig(min_size_chars=100, max_entries=100, ttl_days=30)
        r7 = compress(text, store=store, config=cfg7, profile="log")
        r30 = compress(text, store=store, config=cfg30, profile="log")
        assert r7["marker"] == r30["marker"]
        # The embedded marker is the head line of the compressed output and
        # round-trips through the canonical builder.
        assert r30["compressed_text"].split("\n", 1)[0] == r30["marker"]
        assert (
            build_marker(content_hash(text), r30["original_size"], r30["compressed_size"])
            == r30["marker"]
        )

    def test_ttl_cleanup_deletes_rows_never_rewrites_marker_bytes(
        self, store: SQLiteStore, ttl30: CCRConfig
    ) -> None:
        """TTL cleanup removes expired ROWS; a surviving entry's stored
        original (and the marker minted for it) is byte-identical after
        the sweep — cleanup never mutates the marker format."""
        live_text = _large_log()
        expired_text = _large_log(210) + "\nexpired tail line"
        live = compress(live_text, store=store, config=ttl30, profile="log")
        expired = compress(expired_text, store=store, config=ttl30, profile="log")
        _backdate(store, expired["hash"], days=31)
        before = store.ccr_get(live["hash"])
        assert before is not None
        counts = cleanup(store=store, config=ttl30)
        assert counts["ttl_deleted"] == 1
        assert store.ccr_get(expired["hash"]) is None
        after = store.ccr_get(live["hash"])
        assert after is not None
        assert after["original"] == before["original"] == live_text
        assert live["marker"] == build_marker(
            content_hash(live_text), live["original_size"], live["compressed_size"]
        )


# ── Retrieve journaling pins (already-live behavior, pinned by B1.0) ─────────


class TestRetrieveJournaling:
    def test_mcp_retrieve_row_in_verb_metrics(self, manager: MemoryManager) -> None:
        """Every MCP vesma_retrieve call lands in verb_metrics as
        (surface='mcp', verb='vesma_retrieve')."""
        import vesma.mcp_server as mcp_mod
        from vesma.mcp_server import call_tool

        result = manager.compress_content(_large_log(), profile="log", project="t")
        h = result["hash"]
        mcp_mod._manager = manager
        try:
            asyncio.run(call_tool("vesma_retrieve", {"hash": h}))
        finally:
            mcp_mod._manager = None
        assert ("mcp", "vesma_retrieve", "ok") in _verb_rows(manager)

    def test_refused_by_secret_logged_and_journaled(
        self,
        refuse_manager: MemoryManager,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A refuse-on-secret issuance: refused=True, no content, the
        explicit refusal log line, and the MCP retrieve still journaled."""
        import vesma.mcp_server as mcp_mod
        from vesma.mcp_server import call_tool

        result = refuse_manager.compress_content(_secret_log(), profile="log", project="t")
        h = result["hash"]

        mcp_mod._manager = refuse_manager
        try:
            with caplog.at_level("WARNING", logger="vesma.manager"):
                asyncio.run(call_tool("vesma_retrieve", {"hash": h}))
        finally:
            mcp_mod._manager = None
        # The MCP shell journals the call even when the issuance is refused
        # (the refusal is a typed result, not an exception). ADR-0053 B1.2
        # (the B1.0 finding fix): a REFUSED issuance is withheld content —
        # the verb row carries status='error', never a clean 'ok' (the
        # born-final verb CHECK admits no 'refused' status).
        assert ("mcp", "vesma_retrieve", "error") in _verb_rows(refuse_manager)
        # The refusal line is logged (ADR-0018 P0 issuance gate).
        assert any("CCR issuance refused" in r.message for r in caplog.records)
        # Direct issuance contract: refused, no content.
        direct = refuse_manager.retrieve_content(h)
        assert direct["refused"] is True
        assert "original" not in direct
