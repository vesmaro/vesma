"""Card 95ce32bd (owner directive 2026-12-11, «первым делом»): the raw
RRF merge was date-blind — months-old rows outranked fresh checkpoints
at equal lexical strength (field fact: a «registry» query surfaced
2026-08 rows while fresh ones existed). The fused score now carries an
exponential recency decay over ``created_at`` (half-life in settings;
``0`` disables). Test strategy follows the determinism suite: the real
``MemoryManager.search`` fusion/sort code runs over controlled leg
pairs, only the store-level reads are stubbed."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from vesma.config import Settings
from vesma.manager import MemoryManager
from vesma.models import Memory, MemorySource, MemoryStatus

PROJECT = "recency-proj"
AGENT = "recency-agent"

PAYLOAD = "registry checkpoint sync payload about quartz shards"


def _settings(tmp: Path, *, half_life: float = 30.0) -> Settings:
    return Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        scanner={"enabled": False},
        search={"recency_half_life_days": half_life},
    )


@pytest.fixture
def manager() -> Iterator[MemoryManager]:
    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = MemoryManager(_settings(Path(tmpdir)))
        mock_embedder = MagicMock()
        mock_embedder.embed.return_value = [0.0] * 384
        mgr._embedder = mock_embedder
        yield mgr
        mgr.close()


def _mem(memory_id: str, created_at: datetime) -> Memory:
    return Memory(
        id=memory_id,
        content=PAYLOAD,
        tags=[f"project:{PROJECT}", f"agent:{AGENT}"],
        source=MemorySource.MCP,
        status=MemoryStatus.PUBLISHED,
        created_at=created_at,
    )


def _fts_only(monkeypatch: pytest.MonkeyPatch, mgr: MemoryManager, memories: list[Memory]) -> None:
    monkeypatch.setattr(
        mgr.sqlite, "fts_search", lambda *args, **kwargs: [(m, 0.9) for m in memories]
    )
    monkeypatch.setattr(mgr.vectors, "search", lambda *args, **kwargs: [])


class TestRecencyDecay:
    def test_fresh_beats_stale_at_equal_lexical(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The field fact, pinned: equal lexical strength, the stale
        rank-1 row loses to the fresh rank-2 row (120 days at a 30-day
        half-life keeps ~6.25% of the score)."""
        now = datetime.now(UTC)
        stale = _mem("zz-stale-row", now - timedelta(days=120))
        fresh = _mem("aa-fresh-row", now)
        _fts_only(monkeypatch, manager, [stale, fresh])  # stale = rank 1
        results = manager.search("registry", project=PROJECT, agent=AGENT, limit=5)
        ids = [r.memory.id for r in results]
        assert ids == ["aa-fresh-row", "zz-stale-row"]
        assert results[0].score > results[1].score

    def test_half_life_zero_restores_raw_ranking(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``recency_half_life_days: 0`` disables the decay — the raw
        RRF rank order survives untouched (the pre-card behavior)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = MemoryManager(_settings(Path(tmpdir), half_life=0.0))
            try:
                mock_embedder = MagicMock()
                mock_embedder.embed.return_value = [0.0] * 384
                mgr._embedder = mock_embedder
                now = datetime.now(UTC)
                stale = _mem("zz-stale-row", now - timedelta(days=120))
                fresh = _mem("aa-fresh-row", now)
                _fts_only(monkeypatch, mgr, [stale, fresh])
                results = mgr.search("registry", project=PROJECT, agent=AGENT, limit=5)
                assert [r.memory.id for r in results] == ["zz-stale-row", "aa-fresh-row"]
            finally:
                mgr.close()

    def test_old_rows_still_returned_when_no_fresh_exist(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Decay reorders, it never filters: the recall SET keeps old
        rows when nothing fresh matches (an old canonical decision still
        comes back when it is the only match)."""
        now = datetime.now(UTC)
        old_a = _mem("old-a", now - timedelta(days=90))
        old_b = _mem("old-b", now - timedelta(days=400))
        _fts_only(monkeypatch, manager, [old_a, old_b])
        results = manager.search("registry", project=PROJECT, agent=AGENT, limit=5)
        assert [r.memory.id for r in results] == ["old-a", "old-b"]
        assert len(results) == 2

    def test_future_created_at_is_clamped(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A clock-skewed row (created_at in the future) is clamped to
        age 0 — the decay never amplifies a score above its raw RRF
        value, and the rank order survives."""
        now = datetime.now(UTC)
        future = _mem("future-row", now + timedelta(days=1))
        fresh = _mem("aa-fresh-row", now)
        _fts_only(monkeypatch, manager, [future, fresh])
        results = manager.search("registry", project=PROJECT, agent=AGENT, limit=5)
        assert [r.memory.id for r in results] == ["future-row", "aa-fresh-row"]
        assert results[0].score == pytest.approx((1 - 0.5) / (60 + 1))
