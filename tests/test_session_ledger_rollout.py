"""VESMA-R14.3 — rollout watch-and-copy ingester pins (the compact bridge).

The bridge's contract (archcom 2026-12-21 session-context-ledger
contract, phases R14.3; writer-probe verdicts 854cb469 +
f85ccb54/a2c3e734):

* append-delta ingest — complete-line deltas flush through the ONE
  ledger flush surface (role ``diff``, the ledger envelope + tags
  minted by the flush, at-rest redaction reused);
* LRU/rm-rf DISAPPEARANCE — the per-file state drops quietly, the
  persisted meta row is deleted;
* same-name RECREATION (new inode) / in-place TRUNCATION — state
  RESETS to byte 0; re-delivered content DEDUPS (no quota, no
  duplicate rows);
* per-cycle BYTE budget — a bounded drain, big deltas catch up over
  cycles; a newline-less full budget window with more data behind it
  is consumed in slices (an oversize line must not wedge the offset);
* PARTIAL trailing lines wait for the writer (offsets advance over
  complete lines only);
* PERSISTED state (meta plane) — a fresh ingester instance resumes
  instead of re-reading (restart safety);
* FAIL-CLOSED config — empty path / missing identity inputs leave the
  component OFF; a rate-limited flush STALLS the cycle with the offset
  kept at the last successful group (nothing lost, only late);
* session ids derive from the FILENAME (including the subagent
  spelling); undecodable names are skipped with a counter;
* the drain NEVER raises and returns counters only.

All secrets below are obviously fake EXAMPLE-style values; real
credentials never appear in this file.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from vesma.config import SessionLedgerConfig, Settings
from vesma.manager import MemoryManager
from vesma.session_ledger import (
    LEDGER_TAG,
    NO_FEDERATE_TAG,
    SOURCE_SESSION_LEDGER,
    LedgerRateLimitError,
    ledger_flush_headroom,
)
from vesma.session_ledger_rollout import (
    ROLLOUT_STATE_PREFIX,
    RolloutWatchIngester,
)

PROJECT = "roll-proj"
AGENT = "roll-agent"
SESSION = "sess_aaa"


def _settings(tmp: Path) -> Settings:
    settings = Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        scanner={"enabled": False},
        session_ledger={},
    )
    settings.resolve_paths()
    return settings


def _manager(tmp_or_settings: Path | Settings) -> MemoryManager:
    settings = (
        tmp_or_settings if isinstance(tmp_or_settings, Settings) else _settings(tmp_or_settings)
    )
    mgr = MemoryManager(settings)
    mock_embedder = MagicMock()
    mock_embedder.embed.return_value = [0.1] * 384
    mgr._embedder = mock_embedder
    return mgr


@pytest.fixture
def env() -> Iterator[tuple[MemoryManager, Path]]:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        mgr = _manager(tmp)
        yield mgr, tmp / "rollout"
        mgr.close()


def _ingester(watch_dir: Path, *, budget: int = 65_536, max_files: int = 8) -> RolloutWatchIngester:
    return RolloutWatchIngester(
        watch_dir=str(watch_dir),
        project=PROJECT,
        agent=AGENT,
        max_bytes_per_cycle=budget,
        max_files=max_files,
    )


def _ledger_content(mgr: MemoryManager, session: str = SESSION) -> list[str]:
    return [row.content for row in mgr.sqlite.ledger_rows(PROJECT, session)]


# ── append-delta ingest ───────────────────────────────────────────────────────


class TestAppendDelta:
    def test_first_sight_starts_at_current_size(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("pre-watch line one\npre-watch line two\n", encoding="utf-8")
        ing = _ingester(watch)
        result = ing.drain(mgr)
        # Forward-only: the pre-watch backlog is NOT flooded in.
        assert result["items_flushed"] == 0
        assert _ledger_content(mgr) == []

    def test_append_after_discovery_ingests_the_delta(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("", encoding="utf-8")
        ing = _ingester(watch)
        ing.drain(mgr)  # discovery at offset 0
        line = (
            '{"type":"model-io","requestId":"r1","response":{"text":"gateway staging '
            'deployed and the canary stage is green"}}\n'
        )
        path.write_text(line, encoding="utf-8")
        result = ing.drain(mgr)
        assert result["items_flushed"] >= 1
        assert result["flushes"] == 1
        content = "\n".join(_ledger_content(mgr))
        assert "gateway staging" in content
        # The ledger envelope is the flush's own (one writer).
        rows = mgr.sqlite.ledger_rows(PROJECT, SESSION)
        assert rows[0].metadata["source"] == SOURCE_SESSION_LEDGER
        assert LEDGER_TAG in rows[0].tags
        assert NO_FEDERATE_TAG in rows[0].tags
        envelope = rows[0].metadata["ledger"]
        assert envelope["role"] == "diff"
        assert envelope["session"] == SESSION

    def test_offset_advances_no_double_ingest(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("", encoding="utf-8")
        ing = _ingester(watch)
        ing.drain(mgr)
        path.write_text("first unique turn about the gateway manifest\n", encoding="utf-8")
        ing.drain(mgr)
        first_rows = len(mgr.sqlite.ledger_rows(PROJECT, SESSION))
        # No new bytes → a no-op drain.
        result = ing.drain(mgr)
        assert result["items_flushed"] == 0
        assert len(mgr.sqlite.ledger_rows(PROJECT, SESSION)) == first_rows

    def test_partial_trailing_line_waits(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("", encoding="utf-8")
        ing = _ingester(watch)
        ing.drain(mgr)
        with path.open("a", encoding="utf-8") as fh:
            fh.write('{"partial line without newline')
        result = ing.drain(mgr)
        assert result["items_flushed"] == 0
        assert _ledger_content(mgr) == []
        state = json.loads(mgr.sqlite.get_meta(ROLLOUT_STATE_PREFIX + _state_suffix(path)) or "{}")
        assert state["offset"] == 0
        # Completing the line releases it.
        with path.open("a", encoding="utf-8") as fh:
            fh.write('"}}\n')
        result = ing.drain(mgr)
        assert result["items_flushed"] >= 1


def _state_suffix(path: Path) -> str:
    import hashlib

    return hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]


# ── lifecycle tolerance: LRU disappearance, recreation, truncation ───────────


class TestLifecycleTolerance:
    def test_disappeared_file_drops_state_quietly(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("turn material about the gateway\n", encoding="utf-8")
        ing = _ingester(watch)
        ing.drain(mgr)
        assert ing.counters["files_tracked"] == 1
        path.unlink()
        result = ing.drain(mgr)
        assert result["scanned_files"] == 0
        assert ing.counters["files_dropped_total"] == 1
        assert ing.counters["files_tracked"] == 0
        assert mgr.sqlite.get_meta(ROLLOUT_STATE_PREFIX + _state_suffix(path)) is None

    def test_recreation_forced_new_inode_resets_and_dedups(self, env: Any) -> None:
        """Same-name recreation RESET + dedup — FS-INDEPENDENT pin.

        The inode signal is FORCED: a recreated file may legitimately
        REUSE its inode on overlayfs (CI runners and the product target),
        so the test never relies on the FS handing out a new number; the
        reused-inode case has its own fingerprint pin below.
        """
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("", encoding="utf-8")
        ing = _ingester(watch)
        ing.drain(mgr)
        path.write_text("turn one about the gateway manifest\n", encoding="utf-8")
        ing.drain(mgr)
        assert len(mgr.sqlite.ledger_rows(PROJECT, SESSION)) >= 1
        # Recreate the file under the SAME name (the rm + rewrite wave):
        # the first line is identical, a second line is new. State must
        # RESET to byte 0 and the re-delivery must DEDUP (no duplicate
        # rows, no quota).
        path.unlink()
        path.write_text(
            "turn one about the gateway manifest\nturn two about the canary stage\n",
            encoding="utf-8",
        )
        # FORCE the new-inode signal (what a FS that does NOT reuse
        # inodes would report).
        ing._states[path].inode = 987_654_321
        result = ing.drain(mgr)
        assert ing.counters["files_reset_total"] == 1
        contents = _ledger_content(mgr)
        # The re-delivered first line DEDUPS; the second is stored once.
        assert sum(1 for c in contents if "turn two about the canary" in c) == 1
        assert sum(1 for c in contents if "turn one about the gateway" in c) == 1
        assert result["flushes"] >= 1

    def test_recreation_reused_inode_head_mismatch_resets(self, env: Any) -> None:
        """The overlayfs product case: the recreated file REUSES its
        inode number (a (st_dev, st_ino) pair alone cannot see the
        recreation) — the HEAD-FINGERPRINT mismatch must fire the reset.
        FS-independent: the reused inode is simulated by injecting the
        ACTUAL inode of the new file into the stale state."""
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("", encoding="utf-8")
        ing = _ingester(watch)
        ing.drain(mgr)
        path.write_text("turn one about the gateway manifest\n", encoding="utf-8")
        ing.drain(mgr)
        assert ing._states[path].head_len > 0  # the head is tracked
        # Recreate with DIFFERENT content (a fresh rollout wave).
        path.unlink()
        path.write_text(
            "a different first line about the recovery flow\nturn two about the canary\n",
            encoding="utf-8",
        )
        # Simulate the overlayfs inode REUSE: the state keeps the inode
        # the recreated file actually has, so only the head fingerprint
        # can detect the recreation.
        ing._states[path].inode = path.stat().st_ino
        result = ing.drain(mgr)
        assert ing.counters["files_reset_total"] == 1
        assert result["items_flushed"] >= 1
        contents = _ledger_content(mgr)
        assert any("recovery flow" in c for c in contents)
        assert any("turn two about the canary" in c for c in contents)

    def test_truncated_in_place_resets(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text(
            "long first line about the gateway deployment\n"
            "long second line about the load profile\n",
            encoding="utf-8",
        )
        ing = _ingester(watch)
        ing.drain(mgr)
        rows_before = len(mgr.sqlite.ledger_rows(PROJECT, SESSION))
        # Truncate in place (same inode) to a shorter body.
        path.write_text("short line\n", encoding="utf-8")
        ing.drain(mgr)
        assert ing.counters["files_reset_total"] == 1
        # The ledger KEEPS what it already ingested (append-only chain).
        assert len(mgr.sqlite.ledger_rows(PROJECT, SESSION)) >= rows_before

    def test_subagent_session_name_is_ingested(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        sub = watch / "model-io-sess_subagent_agent_abc123.jsonl"
        sub.write_text("", encoding="utf-8")
        ing = _ingester(watch)
        ing.drain(mgr)
        with sub.open("a", encoding="utf-8") as fh:
            fh.write("subagent turn about the reviewer pass\n")
        ing.drain(mgr)
        contents = _ledger_content(mgr, "sess_subagent_agent_abc123")
        assert any("reviewer pass" in c for c in contents)

    def test_undecodable_name_is_skipped(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        bad = watch / "model-io-sess_bad name.jsonl"
        bad.write_text("orphan content that must never be ingested\n", encoding="utf-8")
        ing = _ingester(watch)
        result = ing.drain(mgr)
        assert result["items_flushed"] == 0
        assert ing.counters["files_skipped_name_total"] == 1
        assert _ledger_content(mgr, "") == []


# ── budget + oversize discipline ─────────────────────────────────────────────


class TestBudget:
    def test_byte_budget_bounds_each_cycle(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("", encoding="utf-8")
        ing = _ingester(watch, budget=40)
        ing.drain(mgr)
        lines = [
            "first line about the gateway deployment\n",
            "second line about the load profile\n",
            "third line about the rollout gate\n",
        ]
        path.write_text("".join(lines), encoding="utf-8")
        total_bytes = sum(len(line.encode()) for line in lines)
        ingested = 0
        cycles = 0
        while ingested < total_bytes and cycles < 20:
            result = ing.drain(mgr)
            ingested += result["bytes_ingested"]
            cycles += 1
        assert ingested == total_bytes  # exact, byte for byte
        assert cycles > 1  # the budget actually bounded the drain
        contents = _ledger_content(mgr)
        assert any("third line about the rollout gate" in c for c in contents)

    def test_oversize_line_is_consumed_in_slices(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("", encoding="utf-8")
        ing = _ingester(watch, budget=64)
        ing.drain(mgr)
        giant = '{"giant":"' + "x" * 200 + '"}'
        path.write_text(giant + "\n" + "tail line after the giant record\n", encoding="utf-8")
        # Cycle 1: no newline inside the 64-byte window, more data
        # behind → the oversize policy consumes the window in slices.
        result = ing.drain(mgr)
        assert result["stalled"] == 0
        assert ing.counters["oversize_slices_total"] == 1
        assert result["bytes_ingested"] == 64
        # The giant line's remaining slices (and then the tail) catch up
        # over the following cycles — nothing wedges.
        for _ in range(5):
            ing.drain(mgr)
        contents = _ledger_content(mgr)
        assert any("tail line after the giant record" in c for c in contents)

    def test_blank_line_tail_never_wedges(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("", encoding="utf-8")
        ing = _ingester(watch)
        ing.drain(mgr)
        path.write_text("real turn content about the gateway\n\n\n", encoding="utf-8")
        result = ing.drain(mgr)
        assert result["bytes_ingested"] > 0
        state = json.loads(mgr.sqlite.get_meta(ROLLOUT_STATE_PREFIX + _state_suffix(path)) or "{}")
        assert state["offset"] == path.stat().st_size

    def test_persisted_state_resumes_after_restart(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("", encoding="utf-8")
        first = _ingester(watch)
        first.drain(mgr)
        path.write_text("turn material about the gateway staging\n", encoding="utf-8")
        first.drain(mgr)
        rows_after_first = len(mgr.sqlite.ledger_rows(PROJECT, SESSION))
        # A FRESH ingester instance (the restart stand): the persisted
        # meta state resumes — no re-read, no re-flush.
        second = _ingester(watch)
        result = second.drain(mgr)
        assert result["items_flushed"] == 0
        assert len(mgr.sqlite.ledger_rows(PROJECT, SESSION)) == rows_after_first
        # Append AFTER the restart boundary (the live-session shape).
        with path.open("a", encoding="utf-8") as fh:
            fh.write("turn material after the restart boundary\n")
        result = second.drain(mgr)
        assert result["items_flushed"] >= 1


# ── failure posture: rate-limit stall, broken flush, never raises ────────────


class TestFailurePosture:
    def test_rate_limit_stalls_with_offset_kept(self, tmp_path: Path) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            settings = Settings(
                vesma={
                    "vault_path": str(tmp / "vault"),
                    "data_dir": str(tmp / "data"),
                    "db_name": "test.db",
                },
                scanner={"enabled": False},
                session_ledger={"writes_per_minute_per_session": 1},
            )
            settings.resolve_paths()
            mgr = _manager(settings)
            try:
                watch = tmp / "rollout"
                watch.mkdir()
                path = watch / f"model-io-{SESSION}.jsonl"
                path.write_text("", encoding="utf-8")
                ing = _ingester(watch)
                ing.drain(mgr)
                path.write_text("first unique turn about the gateway\n", encoding="utf-8")
                result = ing.drain(mgr)
                assert result["stalled"] == 0  # one row fits the 1/min budget
                with path.open("a", encoding="utf-8") as fh:
                    fh.write("second unique turn about the canary\n")
                result = ing.drain(mgr)
                assert result["stalled"] == 1
                assert ing.counters["stalls_total"] == 1
                # The offset sits at the FIRST line's boundary — the
                # second line's bytes are NOT consumed (nothing lost).
                state = json.loads(
                    mgr.sqlite.get_meta(ROLLOUT_STATE_PREFIX + _state_suffix(path)) or "{}"
                )
                assert 0 < state["offset"] < path.stat().st_size
            finally:
                mgr.close()

    def test_broken_flush_never_raises_and_counts(self, env: Any) -> None:
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("", encoding="utf-8")
        ing = _ingester(watch)
        ing.drain(mgr)
        path.write_text("turn content about the gateway\n", encoding="utf-8")

        def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("disk on fire")

        mgr.ledger_flush = _boom  # type: ignore[method-assign]
        result = ing.drain(mgr)  # must not raise
        assert result["stalled"] == 1
        assert ing.counters["flush_failures_total"] == 1
        # The offset stayed at the discovery boundary.
        state = json.loads(mgr.sqlite.get_meta(ROLLOUT_STATE_PREFIX + _state_suffix(path)) or "{}")
        assert state["offset"] == 0


# ── default-deadlock fix (map ae7564d5): partial-safe headroom grouping ───────


def _settings_with(tmp: Path, session_ledger: dict[str, int]) -> Settings:
    settings = Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        scanner={"enabled": False},
        session_ledger=session_ledger,
    )
    settings.resolve_paths()
    return settings


def _age_ledger_rows(mgr: MemoryManager, minutes: int = 2) -> None:
    """Slide the rate-limit window: age every row past the 60 s bucket.

    The test-ring stand for "the next minute" — the limiter counts by
    ``created_at``, so re-stamping is exactly what waiting would do.
    """
    conn = mgr.sqlite._get_conn()
    stamp = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
    conn.execute("UPDATE memories SET created_at = ?", (stamp,))
    conn.commit()


class TestHeadroomPartialSafety:
    def test_default_numbers_are_consistent(self) -> None:
        """Pin (c): the shipped defaults are self-consistent — a full
        group (``max_items_per_flush``) fits under the per-session
        limiter with a margin (post-train map ae7564d5: 64 over 60
        meant a FULL group could never pass the batch-atomic check
        even at recent=0)."""
        cfg = SessionLedgerConfig()
        assert cfg.max_items_per_flush == 48
        assert cfg.writes_per_minute_per_session == 60
        assert cfg.max_items_per_flush < cfg.writes_per_minute_per_session
        assert cfg.priority_writes_per_minute_per_session > cfg.max_items_per_flush

    def test_default_full_group_never_deadlocks(self, env: Any) -> None:
        """Pin (a) at the shipped defaults: recent=0, a full-cap group
        arrives → rows ARE accepted and the offset GROWS (the live
        2026-12-24 shape: RATE LIMITED every cycle, offset frozen).

        Honest framing: this pin does NOT catch the pre-fix code by
        itself — under the old defaults (cap 64, limiter 60) 60 lines
        also pass (60 <= 60); the REAL deadlock catcher is the
        cap-above-limiter test below (250 over 10/min). This pin earns
        its keep as the boundary + consistency check: at the shipped
        numbers the whole file drains in one cycle with no stall, the
        offset lands at EOF, and the ledger holds exactly the file's
        rows."""
        mgr, watch = env
        watch.mkdir()
        path = watch / f"model-io-{SESSION}.jsonl"
        path.write_text("", encoding="utf-8")
        ing = _ingester(watch)
        ing.drain(mgr)  # discovery (first sight = EOF, forward-only)
        lines = [f"unique line {i:03d} about the gateway manifest\n" for i in range(60)]
        path.write_text("".join(lines), encoding="utf-8")
        result = ing.drain(mgr)
        assert result["stalled"] == 0
        assert result["items_flushed"] == 60
        assert len(mgr.sqlite.ledger_rows(PROJECT, SESSION)) == 60
        state = json.loads(mgr.sqlite.get_meta(ROLLOUT_STATE_PREFIX + _state_suffix(path)) or "{}")
        assert state["offset"] == path.stat().st_size

    def test_cap_above_limiter_still_advances_and_keeps_order(self, tmp_path: Path) -> None:
        """Pins (a)+(b) regardless of the numbers: cap 250 over a
        10/min limiter. The cycle ACCEPTS the headroom (60→10 rows),
        stops cleanly at the exhausted window (a STALL, not a flush
        failure — nothing was attempted), the offset sits at the exact
        source-byte boundary, and after the window slides the
        remainder arrives IN ORDER — nothing lost, nothing duplicated
        (the pre-fix shape here was permanent RATE LIMITED at
        recent=0 with a frozen offset)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {
                        "max_items_per_flush": 250,
                        "writes_per_minute_per_session": 10,
                    },
                )
            )
            try:
                watch = tmp / "rollout"
                watch.mkdir()
                path = watch / f"model-io-{SESSION}.jsonl"
                path.write_text("", encoding="utf-8")
                ing = _ingester(watch)
                ing.drain(mgr)
                lines = [f"unique line {i:03d} about the gateway manifest\n" for i in range(15)]
                path.write_text("".join(lines), encoding="utf-8")
                result = ing.drain(mgr)
                assert result["items_flushed"] == 10
                assert result["stalled"] == 1
                assert ing.counters["stalls_total"] == 1
                # Counters honesty: the stop was PREDICTED from the
                # headroom snapshot — no doomed flush was attempted.
                assert ing.counters["flush_failures_total"] == 0
                state = json.loads(
                    mgr.sqlite.get_meta(ROLLOUT_STATE_PREFIX + _state_suffix(path)) or "{}"
                )
                assert state["offset"] == sum(len(line.encode("utf-8")) for line in lines[:10])
                # The next window takes the remainder, in file order.
                _age_ledger_rows(mgr)
                result = ing.drain(mgr)
                assert result["stalled"] == 0
                assert result["items_flushed"] == 5
                rows = mgr.sqlite.ledger_rows(PROJECT, SESSION)
                assert len(rows) == 15
                seqs = [row.metadata["ledger"]["seq"] for row in rows]
                assert seqs == sorted(seqs)
                order = [
                    next(i for i, line in enumerate(lines) if line.strip() in row.content)
                    for row in rows
                ]
                assert order == list(range(15))
            finally:
                mgr.close()

    def test_limiter_off_headroom_is_unbounded(self, tmp_path: Path) -> None:
        """Both knobs 0 = the limit is OFF (mirrors the flush's own
        ``limit > 0`` gate): the helper reports -1 and the drain runs
        the whole file uncapped by headroom."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {
                        "writes_per_minute_per_session": 0,
                        "writes_per_minute_per_project": 0,
                    },
                )
            )
            try:
                assert ledger_flush_headroom(mgr, PROJECT, SESSION) == -1
                watch = tmp / "rollout"
                watch.mkdir()
                path = watch / f"model-io-{SESSION}.jsonl"
                path.write_text("", encoding="utf-8")
                ing = _ingester(watch)
                ing.drain(mgr)
                lines = [f"unique line {i:03d} about the gateway manifest\n" for i in range(100)]
                path.write_text("".join(lines), encoding="utf-8")
                result = ing.drain(mgr)
                assert result["stalled"] == 0
                assert result["items_flushed"] == 100
            finally:
                mgr.close()

    def test_headroom_helper_min_of_buckets_and_class_split(self, tmp_path: Path) -> None:
        """The helper mirrors the flush's class-split check: min of the
        session and project room; the compact class owns separate
        buckets (a priority flush never deadlocks on the normal
        anti-spam — the same invariant, read side)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {
                        "writes_per_minute_per_session": 5,
                        "writes_per_minute_per_project": 3,
                    },
                )
            )
            try:
                assert ledger_flush_headroom(mgr, PROJECT, SESSION) == 3  # project binds
                mgr.ledger_flush(
                    project=PROJECT,
                    agent=AGENT,
                    session=SESSION,
                    diffs=["turn one about the gateway", "turn two about the canary"],
                )
                assert ledger_flush_headroom(mgr, PROJECT, SESSION) == 1
                mgr.ledger_flush(
                    project=PROJECT, agent=AGENT, session=SESSION, diffs=["turn three"]
                )
                assert ledger_flush_headroom(mgr, PROJECT, SESSION) == 0
                # Normal buckets exhausted — the compact class is
                # untouched (defaults 240/1200).
                assert ledger_flush_headroom(mgr, PROJECT, SESSION, priority="compact") == 240
            finally:
                mgr.close()


# ── predicted-stall continuation (P2 design leg): per-file stop, cycle goes on ─


class TestPredictedStallContinuesCycle:
    """A PREDICTED per-session quota stall is a PER-FILE stop: the cycle
    continues with the sibling files (each session owns its own limiter
    window; each per-file drain re-snapshots its own headroom), so a hot
    producer must not starve them. A real flush refusal/error still ends
    the whole cycle (the plane is refusing)."""

    def test_predicted_stall_does_not_starve_sibling_sessions(self, tmp_path: Path) -> None:
        """Two sessions, one cycle: alpha (the hot producer) spends its
        own 60-row window mid-file → PREDICTED stall → the cycle
        CONTINUES → beta's 10 rows flush in the SAME cycle. Pre-fix the
        break stopped the whole drain and the newest-first tracked order
        kept alpha first forever — beta never drained (bytes re-read
        every cycle, no progress ever)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {
                        # Generous — the project knob must not bind; the
                        # session knob is the one under test.
                        "writes_per_minute_per_project": 10_000,
                        # Alpha: 30+30 accepted, then its own window is spent.
                        "max_items_per_flush": 30,
                        "writes_per_minute_per_session": 60,
                    },
                )
            )
            try:
                watch = tmp / "rollout"
                watch.mkdir()
                alpha = watch / "model-io-sess_alpha.jsonl"
                beta = watch / "model-io-sess_beta.jsonl"
                alpha.write_text("", encoding="utf-8")
                beta.write_text("", encoding="utf-8")
                ing = _ingester(watch)
                ing.drain(mgr)  # discovery of both (first sight = EOF)
                alpha_lines = [
                    f"alpha line {i:03d} about the gateway manifest\n" for i in range(100)
                ]
                beta_lines = [f"beta line {i:03d} about the canary stage\n" for i in range(10)]
                alpha.write_text("".join(alpha_lines), encoding="utf-8")
                beta.write_text("".join(beta_lines), encoding="utf-8")
                # Deterministic tracked order (newest mtime first): alpha hot.
                os.utime(beta, (0, 0))
                os.utime(alpha, (1, 1))
                result = ing.drain(mgr)
                # Alpha: 60 accepted (2 x 30), its OWN window spent (0 < 30)
                # → predicted stall; the cycle continued → beta drained too.
                assert result["stalled"] == 1
                assert result["items_flushed"] == 70
                assert result["files_ingested"] == 2
                assert ing.counters["stalls_total"] == 1
                assert ing.counters["flush_failures_total"] == 0
                beta_rows = mgr.sqlite.ledger_rows(PROJECT, "sess_beta")
                assert len(beta_rows) == 10
                beta_state = json.loads(
                    mgr.sqlite.get_meta(ROLLOUT_STATE_PREFIX + _state_suffix(beta)) or "{}"
                )
                assert beta_state["offset"] == beta.stat().st_size  # beta fully drained
                alpha_state = json.loads(
                    mgr.sqlite.get_meta(ROLLOUT_STATE_PREFIX + _state_suffix(alpha)) or "{}"
                )
                alpha_60_bytes = sum(len(line.encode("utf-8")) for line in alpha_lines[:60])
                assert alpha_state["offset"] == alpha_60_bytes  # the boundary after group 2
            finally:
                mgr.close()

    def test_headroom_zero_at_entry_is_a_clean_predicted_stall(self, tmp_path: Path) -> None:
        """The window spent BEFORE the drain starts (a racing REST writer
        took the whole bucket): the file-drain is a CLEAN predicted
        stall — zero flushes attempted, the offset untouched, no flush
        failure counted (the refusal was foreseen, not observed)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {
                        "writes_per_minute_per_session": 60,
                        "writes_per_minute_per_project": 0,
                    },
                )
            )
            try:
                watch = tmp / "rollout"
                watch.mkdir()
                alpha = watch / "model-io-sess_alpha.jsonl"
                alpha.write_text("", encoding="utf-8")
                ing = _ingester(watch)
                ing.drain(mgr)  # discovery
                # The window spent before the drain: direct flushes take
                # the whole 60-row bucket (48 + 12 — one call at the cap).
                mgr.ledger_flush(
                    project=PROJECT,
                    agent=AGENT,
                    session="sess_alpha",
                    diffs=[f"pre-drain row {i:03d} about the gateway" for i in range(48)],
                )
                mgr.ledger_flush(
                    project=PROJECT,
                    agent=AGENT,
                    session="sess_alpha",
                    diffs=[f"pre-drain row {i:03d} about the canary" for i in range(12)],
                )
                assert ledger_flush_headroom(mgr, PROJECT, "sess_alpha") == 0
                lines = [f"unreachable line {i:02d} about the rollout gate\n" for i in range(15)]
                alpha.write_text("".join(lines), encoding="utf-8")
                result = ing.drain(mgr)
                assert result["stalled"] == 1
                assert result["flushes"] == 0
                assert result["items_flushed"] == 0
                assert ing.counters["stalls_total"] == 1
                assert ing.counters["flush_failures_total"] == 0
                state = json.loads(
                    mgr.sqlite.get_meta(ROLLOUT_STATE_PREFIX + _state_suffix(alpha)) or "{}"
                )
                assert state["offset"] == 0  # untouched — nothing was consumed
            finally:
                mgr.close()

    def test_asymmetric_knobs_headroom_reads_each_side(self, tmp_path: Path) -> None:
        """Helper honesty: an OFF knob never binds — session 10 with the
        project OFF reports 10; session OFF with project 7 reports 7."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {"writes_per_minute_per_session": 10, "writes_per_minute_per_project": 0},
                )
            )
            try:
                assert ledger_flush_headroom(mgr, PROJECT, SESSION) == 10
            finally:
                mgr.close()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {"writes_per_minute_per_session": 0, "writes_per_minute_per_project": 7},
                )
            )
            try:
                assert ledger_flush_headroom(mgr, PROJECT, SESSION) == 7
            finally:
                mgr.close()

    def test_compact_class_headroom_explicit_knobs(self, tmp_path: Path) -> None:
        """The compact class reads its OWN knobs: priority session 3 with
        the priority project OFF → 3; both priority knobs OFF → -1
        (unbounded) — the normal class's numbers never leak in."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {
                        "priority_writes_per_minute_per_session": 3,
                        "priority_writes_per_minute_per_project": 0,
                    },
                )
            )
            try:
                assert ledger_flush_headroom(mgr, PROJECT, SESSION, priority="compact") == 3
            finally:
                mgr.close()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {
                        "priority_writes_per_minute_per_session": 0,
                        "priority_writes_per_minute_per_project": 0,
                    },
                )
            )
            try:
                assert ledger_flush_headroom(mgr, PROJECT, SESSION, priority="compact") == -1
            finally:
                mgr.close()

    def test_real_flush_refusal_ends_the_cycle_race_pin(self, tmp_path: Path) -> None:
        """A racing writer makes the REAL flush refuse after one accepted
        group: flush_failures_total AND stalls_total both grow, the
        offset sits at the last accepted group boundary, the drain never
        raises — and the cycle ENDS (the plane is refusing, siblings
        wait for the next cycle)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {
                        "writes_per_minute_per_session": 2,
                        "writes_per_minute_per_project": 0,
                        "max_items_per_flush": 1,
                    },
                )
            )
            try:
                watch = tmp / "rollout"
                watch.mkdir()
                path = watch / f"model-io-{SESSION}.jsonl"
                path.write_text("", encoding="utf-8")
                ing = _ingester(watch)
                ing.drain(mgr)
                lines = [f"race line {i:02d} about the gateway\n" for i in range(3)]
                path.write_text("".join(lines), encoding="utf-8")
                calls: list[int] = []

                def _race(*args: Any, **kwargs: Any) -> dict[str, Any]:
                    # The first group passes, then the racing writer takes
                    # the window and the flush surface refuses.
                    if calls:
                        raise LedgerRateLimitError("racing writer took the window")
                    calls.append(1)
                    return {"stored": 1, "deduplicated": 0}

                mgr.ledger_flush = _race  # type: ignore[method-assign]
                result = ing.drain(mgr)
                assert ing.counters["flush_failures_total"] == 1
                assert ing.counters["stalls_total"] == 1
                assert result["stalled"] == 1
                assert result["items_flushed"] == 1
                assert result["flushes"] == 1
                state = json.loads(
                    mgr.sqlite.get_meta(ROLLOUT_STATE_PREFIX + _state_suffix(path)) or "{}"
                )
                assert state["offset"] == len(lines[0].encode("utf-8"))  # group boundary
            finally:
                mgr.close()

    def test_headroom_agrees_with_accepted_rows_normal_class(self, tmp_path: Path) -> None:
        """Design P3 — the snapshot AGREES with what the drain actually
        accepts (normal class): n == headroom rows → all accepted, no
        stall; n == headroom + 1 → a stall with EXACTLY headroom rows in
        the ledger. The cap equals the headroom so flush-group
        boundaries align with the window (a group straddling the window
        is refused WHOLE — the batch-atomic prediction — which would
        make the accepted count group-granular, not row-exact)."""
        for n, expect_stall, expect_rows in ((5, False, 5), (6, True, 5)):
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                mgr = _manager(
                    _settings_with(
                        tmp,
                        {
                            "writes_per_minute_per_session": 5,
                            "writes_per_minute_per_project": 0,
                            "max_items_per_flush": 5,
                        },
                    )
                )
                try:
                    watch = tmp / "rollout"
                    watch.mkdir()
                    path = watch / f"model-io-{SESSION}.jsonl"
                    path.write_text("", encoding="utf-8")
                    ing = _ingester(watch)
                    ing.drain(mgr)
                    lines = [f"agree line {i:02d} about the gateway\n" for i in range(n)]
                    path.write_text("".join(lines), encoding="utf-8")
                    result = ing.drain(mgr)
                    assert result["stalled"] == (1 if expect_stall else 0)
                    assert result["items_flushed"] == expect_rows
                    assert len(mgr.sqlite.ledger_rows(PROJECT, SESSION)) == expect_rows
                    assert ing.counters["flush_failures_total"] == 0
                finally:
                    mgr.close()

    def test_headroom_agrees_with_flush_acceptance_compact_class(self, tmp_path: Path) -> None:
        """Design P3 — compact class: the snapshot agrees with what the
        flush surface actually accepts. n == headroom → the priority
        flush stores all n; n == headroom + 1 → the batch-atomic flush
        refuses WHOLE (LedgerRateLimitError). The rollout drain itself
        always flushes the NORMAL class, so the compact agreement is
        pinned at the flush boundary the snapshot mirrors."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {
                        "writes_per_minute_per_session": 0,
                        "writes_per_minute_per_project": 0,
                        "priority_writes_per_minute_per_session": 3,
                        "priority_writes_per_minute_per_project": 0,
                    },
                )
            )
            try:
                assert ledger_flush_headroom(mgr, PROJECT, SESSION, priority="compact") == 3
                receipt = mgr.ledger_flush(
                    project=PROJECT,
                    agent=AGENT,
                    session=SESSION,
                    diffs=[f"compact agree row {i}" for i in range(3)],
                    priority="compact",
                )
                assert receipt["stored"] == 3
            finally:
                mgr.close()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mgr = _manager(
                _settings_with(
                    tmp,
                    {
                        "writes_per_minute_per_session": 0,
                        "writes_per_minute_per_project": 0,
                        "priority_writes_per_minute_per_session": 3,
                        "priority_writes_per_minute_per_project": 0,
                    },
                )
            )
            try:
                with pytest.raises(LedgerRateLimitError):
                    mgr.ledger_flush(
                        project=PROJECT,
                        agent=AGENT,
                        session=SESSION,
                        diffs=[f"compact refuse row {i}" for i in range(4)],
                        priority="compact",
                    )
            finally:
                mgr.close()


# ── manager plane: fail-closed gates + stats posture ─────────────────────────


class TestManagerGates:
    def test_disabled_by_default(self, tmp_path: Path) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = _manager(Path(tmpdir))
            try:
                # The contract is silent on a default-on: the code ships
                # OFF (fail-safe) — pin it.
                assert mgr.settings.session_ledger.rollout_watch_enabled is False
                assert mgr.settings.session_ledger.rollout_watch_path == ""
                result = mgr.drain_rollout_ingest()
                assert result == {"enabled": False}
            finally:
                mgr.close()

    def test_config_incomplete_is_inactive(self, tmp_path: Path) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            settings = _settings(tmp)
            settings.session_ledger.rollout_watch_enabled = True
            settings.session_ledger.rollout_watch_path = str(tmp / "rollout")
            settings.session_ledger.rollout_project = PROJECT
            # agent missing → OFF
            mgr = _manager(settings)
            try:
                result = mgr.drain_rollout_ingest()
                assert result.get("inactive") is True
                assert "config_incomplete" in result.get("reason", "")
            finally:
                mgr.close()

    def test_end_to_end_ingest_and_stats(self, tmp_path: Path) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            watch = tmp / "rollout"
            watch.mkdir()
            settings = _settings(tmp)
            settings.session_ledger.rollout_watch_enabled = True
            settings.session_ledger.rollout_watch_path = str(watch)
            settings.session_ledger.rollout_project = PROJECT
            settings.session_ledger.rollout_agent = AGENT
            mgr = _manager(settings)
            try:
                path = watch / f"model-io-{SESSION}.jsonl"
                path.write_text("", encoding="utf-8")
                assert mgr.drain_rollout_ingest()["enabled"] is True
                path.write_text("turn content about the gateway manifest\n", encoding="utf-8")
                result = mgr.drain_rollout_ingest()
                assert result["items_flushed"] >= 1
                assert any("gateway manifest" in c for c in _ledger_content(mgr))
                stats = mgr.stats()["session_ledger"]["rollout"]
                assert stats["enabled"] is True
                assert stats["watching"] is True
                assert stats["flushes_total"] >= 1
            finally:
                mgr.close()

    def test_ledger_kill_switch_gates_the_drain(self, tmp_path: Path) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            watch = tmp / "rollout"
            watch.mkdir()
            settings = _settings(tmp)
            settings.session_ledger.enabled = False
            settings.session_ledger.rollout_watch_enabled = True
            settings.session_ledger.rollout_watch_path = str(watch)
            settings.session_ledger.rollout_project = PROJECT
            settings.session_ledger.rollout_agent = AGENT
            mgr = _manager(settings)
            try:
                assert mgr.drain_rollout_ingest() == {"enabled": False}
                assert mgr._rollout_ingester is None
            finally:
                mgr.close()
