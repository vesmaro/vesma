"""Incident 85832c2f — embedder init backoff + degraded state.

QA wave 2026-12-25, leg H. tokenizers 1.0.0 removed
``Tokenizer.enable_truncation``, so ``NanoProvider.__init__`` raised
AttributeError on every attempt; the lazy ``MemoryManager.embedder``
property re-attempted init on EVERY access and the background processor
loop re-logged a full traceback every ~2 min cycle (844 journal
records/day). The pins here:

* repeated init failures schedule EXPONENTIAL backoff (30s → x2 → cap
  10 min) — three consecutive failures grow the intervals, the cap holds;
* an access inside the backoff window raises the typed
  ``EmbedderDegradedError`` WITHOUT re-attempting init and WITHOUT
  logging — journal discipline: one line per STATE TRANSITION
  (ok→degraded with traceback, degraded→ok on recovery) plus one SHORT
  reminder per real backoff-tick retry, never per access;
* a successful init resets the flag, the counter and the interval;
* the vector-leg consumers degrade instead of crashing the cycle:
  ``heal_stale_embeddings`` returns a counters-only degraded result, the
  ledger queue drain keeps the row and reports ``degraded``, and
  ``stats()["embedding_status"]`` carries the init state.

The embeddings factory itself (``vesma.embeddings``) is NOT this leg's
zone — every test injects a failing/stub factory through monkeypatching.
"""

from __future__ import annotations

import logging
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import vesma.manager
from vesma.config import Settings
from vesma.manager import (
    EMBEDDER_INIT_BACKOFF_BASE_SEC,
    EMBEDDER_INIT_BACKOFF_FACTOR,
    EMBEDDER_INIT_BACKOFF_MAX_SEC,
    EmbedderDegradedError,
    MemoryManager,
)

PROJECT = "backoff-proj"
AGENT = "backoff-agent"
SESSION = "sess-backoff-1"

DIFF = (
    "Diff: deployed the unobtanium gateway deployment manifest to staging "
    "and rotated the access policy for the gateway deployment."
)


class _FakeClock:
    """Deterministic ``time.monotonic`` for the backoff schedule pins."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class _StubProvider:
    """A stand-in provider a successful init can return."""

    fingerprint = "stub:backoff-provider"

    def embed(self, text: str) -> list[float]:
        return [0.0]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]

    @property
    def dimension(self) -> int:
        return 1


def _failing_factory(calls: list[int], error: str = "boom") -> Any:
    """A ``create_embedding_provider`` stand-in that always raises."""

    def factory(cfg: Any) -> Any:
        calls.append(1)
        raise RuntimeError(error)

    return factory


@pytest.fixture
def manager() -> Iterator[MemoryManager]:
    """A manager WITHOUT a pre-injected embedder — the lazy init path runs."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        settings = Settings(
            vesma={
                "vault_path": str(tmp / "vault"),
                "data_dir": str(tmp / "data"),
                "db_name": "test.db",
            },
            scanner={"enabled": False},
            embedding={"provider": "nano"},
        )
        settings.resolve_paths()
        mgr = MemoryManager(settings)
        yield mgr
        mgr.close()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    """Replace the ``time`` reference INSIDE vesma.manager only."""
    clk = _FakeClock()
    monkeypatch.setattr(vesma.manager, "time", clk, raising=True)
    return clk


class TestBackoffSchedule:
    def test_constants_map_to_the_incident(self) -> None:
        """The constants are the crash-loop map: 30s base, x2 factor, 10 min cap."""
        assert EMBEDDER_INIT_BACKOFF_BASE_SEC == 30.0
        assert EMBEDDER_INIT_BACKOFF_FACTOR == 2.0
        assert EMBEDDER_INIT_BACKOFF_MAX_SEC == 600.0

    def test_three_consecutive_failures_grow_exponentially(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
        clock: _FakeClock,
    ) -> None:
        """The pin: 3+ consecutive init fails — intervals grow by the
        factor, the 10-min cap holds, and every access initiated at most
        ONE init attempt (no per-cycle hammering)."""
        calls: list[int] = []
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", _failing_factory(calls))
        expected_delays = [30.0, 60.0, 120.0, 240.0, 480.0, 600.0, 600.0]
        consumed = 0.0
        for attempt, expected in enumerate(expected_delays, start=1):
            clock.now += consumed  # land exactly at the scheduled retry deadline
            with pytest.raises(EmbedderDegradedError):
                _ = manager.embedder
            assert manager._embedder_init_failures == attempt
            assert manager._embedder_retry_at is not None
            assert manager._embedder_retry_at - clock.now == expected
            consumed = expected
        assert len(calls) == len(expected_delays)

    def test_in_window_access_raises_typed_without_attempt_or_log(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
        clock: _FakeClock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Inside the window: the typed error, NO init attempt, NO log line —
        the manager must not re-attempt (that was the crash-loop) and must
        not re-log (that was the journal storm)."""
        calls: list[int] = []
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", _failing_factory(calls))
        with pytest.raises(EmbedderDegradedError):
            _ = manager.embedder
        assert manager._embedder_retry_at == clock.now + 30.0
        calls.clear()
        clock.now += 20  # inside the 30s window
        caplog.clear()
        with pytest.raises(EmbedderDegradedError) as excinfo:
            _ = manager.embedder
        assert calls == []
        assert caplog.records == []
        assert "next retry in 10s" in str(excinfo.value)
        # The in-window raise is cheap by design — the ORIGINAL failure is
        # chained only on the first attempt (pinned in
        # TestBackoffSchedule::test_first_failure_raises_typed_and_chains_the_original).

    def test_first_failure_raises_typed_and_chains_the_original(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The raw init exception never leaks — consumers degrade on the
        typed error alone; the original rides as ``__cause__``."""
        monkeypatch.setattr(
            vesma.manager,
            "create_embedding_provider",
            _failing_factory([], "tokenizers 1.0 removed enable_truncation"),
        )
        with pytest.raises(EmbedderDegradedError) as excinfo:
            _ = manager.embedder
        assert isinstance(excinfo.value.__cause__, RuntimeError)
        assert "enable_truncation" in str(excinfo.value.__cause__)


class TestJournalDiscipline:
    def test_one_line_per_transition_and_one_per_tick(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
        clock: _FakeClock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """ok→degraded: exactly ONE error line (with traceback). Each real
        backoff-tick retry that fails: exactly ONE short warning. In-window
        accesses: nothing. degraded→ok: exactly one recovery line."""
        caplog.set_level(logging.DEBUG)
        calls: list[int] = []
        factory = _failing_factory(calls)
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", factory)

        # Transition ok→degraded: one ERROR line.
        with pytest.raises(EmbedderDegradedError):
            _ = manager.embedder
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert "DEGRADED" in errors[0].getMessage()

        # Several in-window accesses: no new records at all.
        for _ in range(3):
            with pytest.raises(EmbedderDegradedError):
                _ = manager.embedder
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == errors

        # Backoff tick: the window elapses, the retry fails — one short
        # WARNING reminder, still exactly one ERROR line overall.
        clock.now += 30.0
        caplog.clear()
        with pytest.raises(EmbedderDegradedError):
            _ = manager.embedder
        tick_warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(tick_warnings) == 1
        assert "still degraded" in tick_warnings[0].getMessage()
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    def test_recovery_logs_one_transition_line(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
        clock: _FakeClock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        calls: list[int] = []
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", _failing_factory(calls))
        with pytest.raises(EmbedderDegradedError):
            _ = manager.embedder
        caplog.clear()
        clock.now += 30.0  # past the window
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", lambda cfg: _StubProvider())
        provider = manager.embedder
        assert isinstance(provider, _StubProvider)
        recoveries = [r for r in caplog.records if "back to ok" in r.getMessage()]
        assert len(recoveries) == 1


class TestRecovery:
    def test_successful_init_resets_flag_interval_and_counter(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
        clock: _FakeClock,
    ) -> None:
        calls: list[int] = []
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", _failing_factory(calls))
        with pytest.raises(EmbedderDegradedError):
            _ = manager.embedder
        assert manager._embedder_degraded is True
        clock.now += 30.0  # past the window
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", lambda cfg: _StubProvider())
        provider = manager.embedder
        assert isinstance(provider, _StubProvider)
        assert manager._embedder_degraded is False
        assert manager._embedder_init_failures == 0
        assert manager._embedder_retry_at is None
        assert manager._embedder_init_error is None
        # The reset holds: a later failure schedules the BASE delay again,
        # not an accumulated one.
        calls.clear()
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", _failing_factory(calls))
        manager._embedder = None
        clock.now += 100.0
        with pytest.raises(EmbedderDegradedError):
            _ = manager.embedder
        assert manager._embedder_retry_at - clock.now == EMBEDDER_INIT_BACKOFF_BASE_SEC


class TestDegradedVisibility:
    def test_stats_reports_healthy_init_before_any_failure(self, manager: MemoryManager) -> None:
        emb = manager.stats()["embedding_status"]
        assert emb["init_failed"] is False
        assert emb["init_error"] is None
        assert emb["init_retry_in_sec"] is None
        assert emb["init_failures"] == 0

    def test_stats_reports_degraded_state_after_failure(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
        clock: _FakeClock,
    ) -> None:
        monkeypatch.setattr(
            vesma.manager,
            "create_embedding_provider",
            _failing_factory([], "AttributeError: enable_truncation"),
        )
        with pytest.raises(EmbedderDegradedError):
            _ = manager.embedder
        emb = manager.stats()["embedding_status"]
        assert emb["init_failed"] is True
        assert emb["init_error"] is not None
        assert "enable_truncation" in emb["init_error"]
        assert emb["init_retry_in_sec"] is not None
        assert 0.0 <= emb["init_retry_in_sec"] <= 30.0
        assert emb["init_failures"] == 1
        # The pre-existing "degraded" flag keeps its own documented meaning
        # (index emptiness) — the init state rides alongside it, no dup.
        assert isinstance(emb["degraded"], bool)

    def test_stats_snapshot_never_attempts_init(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Reading stats() must not touch the init path at all."""
        calls: list[int] = []
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", _failing_factory(calls))
        manager.stats()
        assert calls == []


class TestConsumerDegradation:
    def test_heal_stale_embeddings_skips_quietly_when_degraded(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
        clock: _FakeClock,
    ) -> None:
        """The incident's own trace (heal → _embedder_fingerprint → init):
        the sweeper returns a counters-only degraded result instead of
        raising into the processor cycle."""
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", _failing_factory([]))
        with pytest.raises(EmbedderDegradedError):
            _ = manager.embedder  # engage the backoff
        result = manager.heal_stale_embeddings()
        assert result["degraded"] is True
        assert result["checked"] == 0
        assert result["healed"] == 0
        assert result["failed"] == 0

    def test_heal_session_ledger_embeddings_reports_degraded(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
        clock: _FakeClock,
    ) -> None:
        """With ledger rows to heal, the fingerprint probe inside
        ``vectorize_ledger_rows`` raises — the heal backstop stops with a
        counters-only ``degraded`` result, no raise into the cycle."""
        receipt = manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF])
        assert [i for i in receipt["items"] if not i["deduplicated"]]
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", _failing_factory([]))
        with pytest.raises(EmbedderDegradedError):
            _ = manager.embedder
        result = manager.heal_session_ledger_embeddings()
        assert result["degraded"] is True
        assert result["chunks_embedded"] == 0

    def test_ledger_drain_degrades_and_keeps_the_row(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
        clock: _FakeClock,
    ) -> None:
        """The drain is skipped; the popped row id returns to the HEAD of
        the queue and is served once init recovers."""
        receipt = manager.ledger_flush(project=PROJECT, agent=AGENT, session=SESSION, diffs=[DIFF])
        written = [i["memory_id"] for i in receipt["items"] if not i["deduplicated"]]
        assert written  # the flush enqueued real ledger rows
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", _failing_factory([]))
        with pytest.raises(EmbedderDegradedError):
            _ = manager.embedder
        counters = manager.drain_ledger_vector_queue()
        assert counters["degraded"] is True
        assert counters["chunks_embedded"] == 0
        assert manager._ledger_vector_queue  # the row survived the degraded drain

    def test_healthy_init_after_recovery_serves_the_vector_leg(
        self,
        manager: MemoryManager,
        monkeypatch: pytest.MonkeyPatch,
        clock: _FakeClock,
    ) -> None:
        """Full loop: degraded → recover → the same consumer path works."""
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", _failing_factory([]))
        with pytest.raises(EmbedderDegradedError):
            _ = manager.embedder
        degraded = manager.heal_stale_embeddings()
        assert degraded["degraded"] is True
        clock.now += 30.0
        monkeypatch.setattr(vesma.manager, "create_embedding_provider", lambda cfg: _StubProvider())
        healthy = manager.heal_stale_embeddings()
        assert "degraded" not in healthy
