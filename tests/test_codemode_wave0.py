"""CodeMode wave 0 — metrics + shadow + the validation infrastructure.

Spec: handoff/vesma-codemode-spec-v02-20261201.md §4.3 (M1-M11), §5
(wave 0), §7 (A-4/A-6/A-8). Contract under test:

* schema additivity: a FRESH sidecar carries ``codemode_events`` +
  ``codemode_coverage`` with no migration machinery; a legacy sidecar
  missing them gains them on the next open (``CREATE TABLE IF NOT
  EXISTS``); ``turn_usage`` gains the nullable ``requests`` column on
  legacy sidecars through the idempotent additive ALTER;
* the A-4 run-result envelope: {status, reason, run_id, detail} with the
  six ratified error classes — serializable, bounded, no raw text;
* the shadow classifier v1: DETERMINISTIC (same input → same verdict +
  same pinned version/fingerprint), the rule ladder (excluded class →
  batch → repeat → default);
* C5: the codemode meta allowlist refuses unknown keys fail-closed
  (refusal, not exception, not a silent drop);
* M10 diagnostics: (a) the pre-cut assemble candidate sum lands as an
  ``assemble_candidates`` event recorded at the vitals boundary;
  (b) pre-CCR tool-output sizes land as ``tool_call`` events recorded at
  the post_tool_call hook boundary;
* M11/A-6 coverage: the turn-usage signal classifies turns into
  ``codemode_coverage`` WITHOUT changing the endpoint's response body;
  the flag OFF writes nothing;
* the C1 posture: the codemode rows live in the sidecar only.

Sequential-suite discipline (CR-016): self-isolated (tmp dirs, no live
~/.vesma, no live sidecar).
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vesma import codemode
from vesma.api import main as api_main
from vesma.api.main import app, lifespan
from vesma.codemode import (
    CLASSIFIER_HASH,
    CLASSIFIER_VERSION,
    RUN_ERROR_REASONS,
    classifier_rules_fingerprint,
    classify_turn,
    error_run,
    ok_run,
)
from vesma.config import Settings
from vesma.hooks import post_tool_call
from vesma.manager import MemoryManager
from vesma.metrics.schema import RETENTION_DAYS, SIDECAR_FILENAME, TABLE_NAMES
from vesma.metrics.sink import MetricsStore
from vesma.models import MemoryCreate, MemorySource

HARNESS = "zcode"
SESSION = "sess_cm_1"


def _settings(tmp: Path, **overrides: object) -> Settings:
    payload: dict[str, object] = {
        "vesma": {
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        "scanner": {"enabled": False},
    }
    payload.update(overrides)
    settings = Settings(**payload)
    settings.resolve_paths()
    return settings


def _manager(tmp: Path, *, codemode_enabled: bool = True) -> MemoryManager:
    overrides: dict[str, object] = {}
    if not codemode_enabled:
        overrides["codemode"] = {"enabled": False}
    settings = _settings(tmp, **overrides)
    mgr = MemoryManager(settings)
    mock_embedder = MagicMock()
    mock_embedder.embed.return_value = [0.1] * 384
    mgr._embedder = mock_embedder
    return mgr


def _db(tmp: Path) -> Path:
    return tmp / "data" / SIDECAR_FILENAME


def _tables(db: Path) -> set[str]:
    conn = sqlite3.connect(db)
    try:
        return {
            str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()


def _column_names(db: Path, table: str) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        return [str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")]  # nosec B608
    finally:
        conn.close()


def _fetch_all(db: Path, sql: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql).fetchall()  # nosec B608 - test-local literals
    finally:
        conn.close()


def _rows_or_empty(db: Path, sql: str) -> list[tuple[Any, ...]]:
    """Read rows, [] when the table does not exist (flag-off sidecars never
    touch the codemode tables, so the lazy schema may not have fired)."""
    if not db.exists():
        return []
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql).fetchall()  # nosec B608 - test-local literals
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


# ── schema additivity (born-final, no migrations) ───────────────────────────


class TestSchemaAdditivity:
    def test_fresh_sidecar_has_both_codemode_tables(self, tmp_path: Path) -> None:
        db = tmp_path / "m.sqlite"
        st = MetricsStore(db)
        try:
            assert st.tables == TABLE_NAMES
            assert "codemode_events" in TABLE_NAMES
            assert "codemode_coverage" in TABLE_NAMES
            # the schema is created on the first connection: one write
            assert st.record_codemode_event(kind="run", run_id="r-seed") is not None
        finally:
            st.close()
        tables = _tables(db)
        assert {"codemode_events", "codemode_coverage"} <= tables

    def test_legacy_sidecar_gains_tables_on_next_open(self, tmp_path: Path) -> None:
        db = tmp_path / "m.sqlite"
        st = MetricsStore(db)
        try:
            assert st.record_codemode_event(kind="run", run_id="r-seed") is not None
        finally:
            st.close()
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE codemode_events")
        conn.execute("DROP TABLE codemode_coverage")
        conn.commit()
        conn.close()
        # a pre-wave-0 sidecar reopened by the new build: the connect
        # script's CREATE IF NOT EXISTS restores the pair — no ALTERs, no
        # migration train
        st = MetricsStore(db)
        try:
            rid = st.record_codemode_event(kind="run", run_id="r-1")
            assert rid is not None
        finally:
            st.close()
        assert {"codemode_events", "codemode_coverage"} <= _tables(db)

    def test_kind_check_enforced(self, tmp_path: Path) -> None:
        st = MetricsStore(tmp_path / "m.sqlite")
        try:
            assert st.record_codemode_event(kind="bogus_kind") is None
        finally:
            st.close()

    def test_retention_ttl_covers_both_tables(self, tmp_path: Path) -> None:
        assert RETENTION_DAYS["codemode_events"] == 90
        assert RETENTION_DAYS["codemode_coverage"] == 90
        st = MetricsStore(tmp_path / "m.sqlite")
        try:
            assert st.record_codemode_event(kind="run", run_id="r-old") is not None
        finally:
            st.close()
        db = tmp_path / "m.sqlite"
        conn = sqlite3.connect(db)
        conn.execute("UPDATE codemode_events SET ts=?", (time.time() - 400 * 86400,))
        conn.commit()
        conn.close()
        st = MetricsStore(db)
        try:
            deleted = st.run_retention()
            assert deleted["codemode_events"] == 1
        finally:
            st.close()
        assert _fetch_all(db, "SELECT * FROM codemode_events") == []


# ── turn_usage.requests (M2/M3 carrier) ─────────────────────────────────────


class TestTurnUsageRequestsColumn:
    def test_fresh_sidecar_has_requests_column(self, tmp_path: Path) -> None:
        db = tmp_path / "m.sqlite"
        st = MetricsStore(db)
        try:
            assert st.record_turn_usage_batch(
                harness_id=HARNESS,
                session=SESSION,
                turns=[{"turn_id": "t-seed", "ts": 100.0}],
            ) == (1, 0)
        finally:
            st.close()
        assert "requests" in _column_names(db, "turn_usage")

    def test_legacy_sidecar_gains_requests_column(self, tmp_path: Path) -> None:
        db = tmp_path / "m.sqlite"
        st = MetricsStore(db)
        try:
            assert st.record_turn_usage_batch(
                harness_id=HARNESS,
                session=SESSION,
                turns=[{"turn_id": "t-seed", "ts": 100.0}],
            ) == (1, 0)
        finally:
            st.close()
        # simulate a sidecar born before wave 0: rebuild turn_usage without it
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE turn_usage")
        conn.execute(
            "CREATE TABLE turn_usage ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " session TEXT, turn_id TEXT, ts REAL NOT NULL,"
            " status TEXT NOT NULL DEFAULT 'completed'"
            " CHECK (status IN ('completed','error','cancelled','other')),"
            " model TEXT,"
            " input_tokens INTEGER NOT NULL DEFAULT 0,"
            " cached_read_tokens INTEGER NOT NULL DEFAULT 0,"
            " cached_write_tokens INTEGER NOT NULL DEFAULT 0,"
            " output_tokens INTEGER NOT NULL DEFAULT 0,"
            " reasoning_tokens INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "INSERT INTO turn_usage (session, turn_id, ts, input_tokens)"
            " VALUES ('legacy', 'legacy-turn', 1759000000.0, 500)"
        )
        conn.commit()
        conn.close()
        st = MetricsStore(db)
        try:
            # the same idempotent pass that brought the harness columns now
            # also brings requests — and legacy rows stay NULL (legal forever)
            assert st.record_turn_usage_batch(
                harness_id=HARNESS,
                session=SESSION,
                turns=[{"turn_id": "t-new", "ts": 1759000100.0, "requests": 7}],
            ) == (1, 0)
        finally:
            st.close()
        cols = _column_names(db, "turn_usage")
        assert cols.count("requests") == 1
        rows = _fetch_all(db, "SELECT turn_id, requests FROM turn_usage ORDER BY id")
        assert rows == [("legacy-turn", None), ("t-new", 7)]

    def test_requests_validation_refuses_batch(self, tmp_path: Path) -> None:
        st = MetricsStore(tmp_path / "m.sqlite")
        try:
            with pytest.raises(ValueError):
                st.record_turn_usage_batch(
                    harness_id=HARNESS,
                    session=SESSION,
                    turns=[{"turn_id": "t1", "ts": 100.0, "requests": -1}],
                )
            with pytest.raises(ValueError):
                st.record_turn_usage_batch(
                    harness_id=HARNESS,
                    session=SESSION,
                    turns=[{"turn_id": "t1", "ts": 100.0, "requests": True}],
                )
        finally:
            st.close()


# ── A-4: the run-result envelope (types/constants, no executor) ─────────────


class TestRunResultEnvelope:
    @pytest.mark.parametrize("reason", list(RUN_ERROR_REASONS))
    def test_six_ratified_reasons_serialize(self, reason: str) -> None:
        env = error_run("run-123", reason, detail="capped at 30s")
        assert env.to_dict() == {
            "status": "error",
            "reason": reason,
            "run_id": "run-123",
            "detail": "capped at 30s",
        }
        # wire shape: json round-trip, fixed four keys
        assert json.loads(json.dumps(env.to_dict())) == env.to_dict()
        assert set(env.to_dict()) == {"status", "reason", "run_id", "detail"}

    def test_ok_envelope_carries_no_reason(self) -> None:
        env = ok_run("run-9", detail="done")
        assert env.to_dict()["status"] == "ok"
        assert env.to_dict()["reason"] is None

    def test_envelope_validation_is_fail_loud(self) -> None:
        with pytest.raises(ValueError):
            error_run("r", "not_a_class")  # outside the born-final enum
        with pytest.raises(ValueError):
            codemode.CodeRunResult(status="weird", run_id="r")
        with pytest.raises(ValueError):
            ok_run("")  # run_id is the A-4 partiality handle — required
        with pytest.raises(ValueError):
            ok_run("r", detail="x" * 257)  # bounded machine slug
        with pytest.raises(ValueError):
            ok_run("r", detail="line1\nline2")  # no control chars, no raw text

    def test_reason_classes_exactly_the_ratified_set(self) -> None:
        assert set(RUN_ERROR_REASONS) == {
            "sandbox_missing",
            "protocol_error",
            "cap_violation",
            "scan_refuse",
            "kill_switch",
            "internal",
        }


# ── classifier v1: determinism + the rule ladder ────────────────────────────


class TestClassifierV1:
    def test_deterministic_same_input_same_verdict(self) -> None:
        verbs = ["vesma_search", "vesma_search", "vesma_get_code_snippet"]
        a = classify_turn(verbs, requests=4)
        b = classify_turn(list(verbs), requests=4)
        assert a == b
        # the pin: version + fingerprint are stable constants, recomputable
        assert classifier_rules_fingerprint() == CLASSIFIER_HASH
        assert CLASSIFIER_VERSION
        assert len(CLASSIFIER_HASH) == 64

    def test_excluded_class_beats_everything(self) -> None:
        v = classify_turn(["vesma_search"] * 5 + ["vesma_delete_graph_project"])
        assert v.verdict == "non_modeable"
        assert v.rules == ("excluded_class",)

    @pytest.mark.parametrize(
        "verb",
        [
            "vesma_watch_start",
            "vesma_reprocess",
            "vesma_ingest_url",
            "vesma_export",
            "vesma_import",
            "vesma_hooks",
            "vesma_assemble_context",
            "vesma_context_rewrite",
        ],
    )
    def test_known_non_modeable_classes(self, verb: str) -> None:
        assert classify_turn([verb]).verdict == "non_modeable"
        assert classify_turn([verb]).rules == ("excluded_class",)

    def test_batch_pattern_is_modeable(self) -> None:
        v = classify_turn(["vesma_search", "vesma_list_recent", "vesma_stats"])
        assert v.verdict == "modeable"
        assert v.rules == ("batch_calls",)
        assert v.stubbable_calls == 3 and v.tool_calls == 3

    def test_repeat_pattern_is_modeable(self) -> None:
        v = classify_turn(["vesma_search", "vesma_search"])
        assert v.verdict == "modeable"
        assert v.rules == ("repeat_calls",)

    def test_default_is_conservative(self) -> None:
        v = classify_turn([])
        assert v.verdict == "non_modeable"
        assert v.rules == ("default",)
        single = classify_turn(["vesma_search"])
        assert single.verdict == "non_modeable"
        assert single.rules == ("default",)


# ── C5: the codemode meta allowlist ─────────────────────────────────────────


class TestCodemodeMetaAllowlist:
    def test_unknown_key_refuses_write_not_raises(self, tmp_path: Path) -> None:
        st = MetricsStore(tmp_path / "m.sqlite")
        try:
            assert st.record_codemode_event(kind="run", run_id="r-seed") is not None
            rid = st.record_codemode_event(
                kind="assemble_candidates", meta={"candidates_tokens": 42}
            )
            assert rid is None  # loud refusal — not an exception, not a drop
        finally:
            st.close()
        rows = _fetch_all(tmp_path / "m.sqlite", "SELECT * FROM codemode_events")
        assert len(rows) == 1 and rows[0][3] == "r-seed"

    def test_reason_outside_enum_refused(self, tmp_path: Path) -> None:
        st = MetricsStore(tmp_path / "m.sqlite")
        try:
            assert (
                st.record_codemode_event(kind="fallback", meta={"reason": "made_up_reason"}) is None
            )
            assert (
                st.record_codemode_event(kind="fallback", meta={"reason": "sandbox_missing"})
                is not None
            )
        finally:
            st.close()

    def test_tokens_est_int_only(self, tmp_path: Path) -> None:
        st = MetricsStore(tmp_path / "m.sqlite")
        try:
            assert st.record_codemode_event(kind="tool_call", meta={"tokens_est": "many"}) is None
            assert st.record_codemode_event(kind="tool_call", meta={"tokens_est": -1}) is None
            assert st.record_codemode_event(kind="tool_call", meta={"tokens_est": 120}) is not None
        finally:
            st.close()

    def test_unknown_coverage_rule_refused(self, tmp_path: Path) -> None:
        st = MetricsStore(tmp_path / "m.sqlite")
        try:
            assert (
                st.record_codemode_coverage(
                    verdict="modeable",
                    classifier_version=CLASSIFIER_VERSION,
                    rules=["invented_rule"],
                )
                is None
            )
            assert (
                st.record_codemode_coverage(
                    verdict="half_modeable",  # outside the born-final enum
                    classifier_version=CLASSIFIER_VERSION,
                    rules=["batch_calls"],
                )
                is None
            )
        finally:
            st.close()


# ── M10: raw_context_tokens — the two halves, recorded at the boundaries ────


class TestM10RawContextDiagnostics:
    def test_m10a_assemble_candidates_event(self, tmp_path: Path) -> None:
        mgr = _manager(tmp_path)
        try:
            for text in ("memory one for the recall corpus", "memory two for the recall corpus"):
                mgr.add(
                    MemoryCreate(
                        content=text,
                        tags=["project:demo", "agent:a", "vesma:learning"],
                        source=MemorySource.MCP,
                    ),
                    project="demo",
                )
            result = mgr.assemble_context(session="s1", project="demo")
            mgr.record_assemble_vitals(result)
            pre_cut = result["stats"]["budget"]["candidates_tokens"]
            assert pre_cut >= result["tokens"]["estimated"] > 0
            rows = _fetch_all(
                _db(tmp_path),
                "SELECT kind, verb, meta_json FROM codemode_events",
            )
            assert len(rows) == 1
            kind, verb, meta_json = rows[0]
            assert kind == "assemble_candidates" and verb == "assemble"
            assert json.loads(meta_json)["tokens_est"] == pre_cut
        finally:
            mgr.close()

    def test_m10a_silent_when_flag_off_but_vitals_flow(self, tmp_path: Path) -> None:
        mgr = _manager(tmp_path, codemode_enabled=False)
        try:
            result = mgr.assemble_context(session="s1", project="demo")
            mgr.record_assemble_vitals(result)
            assert _rows_or_empty(_db(tmp_path), "SELECT * FROM codemode_events") == []
            assert _fetch_all(_db(tmp_path), "SELECT * FROM assemble_metrics") != []
        finally:
            mgr.close()

    def test_m10b_pre_ccr_tool_output_event(self, tmp_path: Path) -> None:
        mgr = _manager(tmp_path)
        try:
            out = "x" * 500
            resp = post_tool_call(
                mgr,
                session="s",
                project="p",
                agent="a",
                tool_name="vesma_search",
                output_text=out,
            )
            assert resp["compressed"] is False
            # ADR-0053 B1.2: the same ledger now also carries the skip
            # journal (kind='fallback') — filter THIS plane's rows.
            rows = _fetch_all(
                _db(tmp_path),
                "SELECT kind, verb, output_chars_post_cap, meta_json, run_id"
                " FROM codemode_events WHERE kind='tool_call'",
            )
            assert len(rows) == 1
            kind, verb, chars, meta_json, run_id = rows[0]
            assert kind == "tool_call" and verb == "vesma_search"
            assert chars == 500
            assert json.loads(meta_json)["tokens_est"] > 0
            assert run_id is None  # wave 0: harness-side rows carry no run
        finally:
            mgr.close()

    def test_m10b_fires_before_compression_and_on_off_paths(self, tmp_path: Path) -> None:
        mgr = _manager(tmp_path)
        try:
            for auto in (False, True):
                post_tool_call(
                    mgr,
                    session="s",
                    project="p",
                    agent="a",
                    tool_name="vesma_stats",
                    output_text="payload",
                    auto_compress=auto,
                )
            rows = _fetch_all(
                _db(tmp_path),
                # ADR-0053 B1.2: the off leg now also writes a fallback
                # skip row — filter to the M10b plane.
                "SELECT verb, output_chars_post_cap FROM codemode_events WHERE kind='tool_call'",
            )
            assert rows == [("vesma_stats", 7), ("vesma_stats", 7)]
        finally:
            mgr.close()

    def test_m10b_silent_when_flag_off(self, tmp_path: Path) -> None:
        mgr = _manager(tmp_path, codemode_enabled=False)
        try:
            post_tool_call(
                mgr,
                session="s",
                project="p",
                agent="a",
                tool_name="vesma_search",
                output_text="abc",
            )
            # A-8: the M10b SHADOW plane is silent when the flag is off —
            # no tool_call diagnostics row. ADR-0053 B1.2: the skip
            # journal is a DIFFERENT plane and deliberately NOT
            # flag-gated (the mcp_server fallback-row precedent: an
            # interception boundary's skip ledger must stay provable
            # regardless of the sandbox master switch), so the
            # compress_off skip still lands.
            assert (
                _rows_or_empty(
                    _db(tmp_path), "SELECT * FROM codemode_events WHERE kind='tool_call'"
                )
                == []
            )
            fallback = _rows_or_empty(
                _db(tmp_path), "SELECT kind, meta_json FROM codemode_events WHERE kind='fallback'"
            )
            assert len(fallback) == 1
            assert json.loads(fallback[0][1])["skip_reason"] == "compress_off"
        finally:
            mgr.close()


# ── A-6: shadow never changes the answers ───────────────────────────────────


class TestShadowNoBehaviorChange:
    def test_post_tool_call_response_identical_on_off(self, tmp_path: Path) -> None:
        mgr_on = _manager(tmp_path / "on")
        mgr_off = _manager(tmp_path / "off", codemode_enabled=False)
        try:
            kwargs: dict[str, Any] = {
                "session": "s",
                "project": "p",
                "agent": "a",
                "tool_name": "vesma_search",
                "output_text": "deterministic output",
            }
            assert post_tool_call(mgr_on, **kwargs) == post_tool_call(mgr_off, **kwargs)
        finally:
            mgr_on.close()
            mgr_off.close()

    def test_assemble_blocks_and_tokens_identical_on_off(self, tmp_path: Path) -> None:
        for flag in (True, False):
            mgr = _manager(tmp_path / f"m{flag}", codemode_enabled=flag)
            try:
                mgr.add(
                    MemoryCreate(
                        content="the shared corpus row for the a6 leg",
                        tags=["project:demo", "agent:a", "vesma:learning"],
                        source=MemorySource.MCP,
                    ),
                    project="demo",
                )
            finally:
                mgr.close()
        bodies = []
        for flag in (True, False):
            mgr = _manager(tmp_path / f"m{flag}", codemode_enabled=flag)
            try:
                result = mgr.assemble_context(session="s", project="demo")
                # content-identifying projection (provenance carries a wall
                # clock — the diagnostics key `candidates_tokens` is
                # UNCONDITIONAL pipeline stats, present in both states)
                bodies.append(
                    {
                        # content projection — per-store memory ids are
                        # independent UUIDs, the CONTENT must match
                        "blocks": [(b["content"], b["tokens"]) for b in result["blocks"]],
                        "tokens": result["tokens"],
                        "has_m10a": "candidates_tokens" in result["stats"]["budget"],
                    }
                )
            finally:
                mgr.close()
        assert bodies[0] == bodies[1]
        assert bodies[0]["has_m10a"] is True


# ── M11 coverage: REST turn-usage → classified turns ────────────────────────


@contextmanager
def _rest(
    tmp_path: Path, *, codemode_enabled: bool = True
) -> Iterator[tuple[TestClient, MemoryManager, Path]]:
    mgr = _manager(tmp_path, codemode_enabled=codemode_enabled)
    api_main._manager = mgr
    api_main._turn_signal_rate.clear()
    test_app = FastAPI(title="Vesma-Codemode-Test", version="0.1.0", lifespan=lifespan)
    for route in app.routes:
        test_app.routes.append(route)
    try:
        with TestClient(test_app) as client:
            yield client, mgr, _db(tmp_path)
    finally:
        api_main._manager = None
        api_main._turn_signal_rate.clear()
        mgr.close()


def _signal(turns: list[dict[str, Any]], **over: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "harness_id": HARNESS,
        "session": SESSION,
        "project": "proj-cm",
        "agent": "agent-cm",
        "turns": turns,
    }
    payload.update(over)
    return payload


class TestShadowCoverageRest:
    def test_requests_roundtrip_absent_and_dedup(self, tmp_path: Path) -> None:
        with _rest(tmp_path) as (client, _mgr, db):
            now = time.time()
            resp = client.post(
                "/signals/turn-usage",
                json=_signal(
                    [
                        {"turn_id": "t1", "ts": now - 30, "requests": 6},
                        {"turn_id": "t2", "ts": now - 10},  # requests absent → NULL
                    ]
                ),
            )
            assert resp.status_code == 202, resp.text
            assert resp.json() == {"accepted": 2, "deduped": 0}
            rows = dict(_fetch_all(db, "SELECT turn_id, requests FROM turn_usage"))
            assert rows == {"t1": 6, "t2": None}
            # replay: dedup unchanged, requests never double-written
            replay = client.post(
                "/signals/turn-usage",
                json=_signal(
                    [
                        {"turn_id": "t1", "ts": now - 30, "requests": 6},
                        {"turn_id": "t2", "ts": now - 10},
                    ]
                ),
            )
            assert replay.json() == {"accepted": 0, "deduped": 2}
            assert dict(_fetch_all(db, "SELECT turn_id, requests FROM turn_usage")) == {
                "t1": 6,
                "t2": None,
            }

    def test_coverage_rows_classified_from_verb_window(self, tmp_path: Path) -> None:
        with _rest(tmp_path) as (client, mgr, db):
            now = time.time()
            # turn 1: no verbs observed yet → conservative default
            resp = client.post(
                "/signals/turn-usage",
                json=_signal([{"turn_id": "t1", "ts": now - 20, "requests": 3}]),
            )
            assert resp.status_code == 202
            # real tool calls happen between the turns (verb ledger rows,
            # stamped with the wall clock — inside (t1.ts, t2.ts])
            for verb in ("vesma_search", "vesma_get_code_snippet", "vesma_stats"):
                mgr.record_verb_vitals(
                    surface="mcp",
                    verb=verb,
                    status="ok",
                    latency_ms=1.0,
                    project="proj-cm",
                    agent="agent-cm",
                )
            # turn 2: batch pattern → modeable
            resp = client.post(
                "/signals/turn-usage",
                json=_signal([{"turn_id": "t2", "ts": now + 5, "requests": 5}]),
            )
            assert resp.status_code == 202
            rows = _fetch_all(
                db,
                "SELECT session, turn_id, verdict, classifier_version, rules_json,"
                " tool_calls, stubbable_calls, requests FROM codemode_coverage"
                " ORDER BY id",
            )
            assert len(rows) == 2
            t1, t2 = rows
            assert t1[0] == SESSION and t1[1] == "t1"
            assert t1[2] == "non_modeable" and t1[3] == CLASSIFIER_VERSION
            assert json.loads(t1[4]) == ["default"] and t1[5] == 0
            assert t2[1] == "t2" and t2[2] == "modeable"
            assert json.loads(t2[4]) == ["batch_calls"]
            assert t2[5] == 3 and t2[6] == 3 and t2[7] == 5

    def test_excluded_class_turn_classified_non_modeable(self, tmp_path: Path) -> None:
        with _rest(tmp_path) as (client, mgr, db):
            now = time.time()
            client.post(
                "/signals/turn-usage",
                json=_signal([{"turn_id": "t1", "ts": now - 20, "requests": 2}]),
            )
            mgr.record_verb_vitals(
                surface="mcp",
                verb="vesma_delete_graph_project",
                status="ok",
                latency_ms=1.0,
                project="proj-cm",
                agent="agent-cm",
            )
            client.post(
                "/signals/turn-usage",
                json=_signal([{"turn_id": "t2", "ts": now + 5, "requests": 2}]),
            )
            rows = _fetch_all(db, "SELECT turn_id, verdict, rules_json FROM codemode_coverage")
            assert rows[-1][1] == "non_modeable"
            assert json.loads(rows[-1][2]) == ["excluded_class"]

    def test_flag_off_writes_no_coverage_and_body_identical(self, tmp_path: Path) -> None:
        now = time.time()
        turns = [{"turn_id": "t1", "ts": now - 20, "requests": 3}]
        bodies = []
        for flag in (True, False):
            with _rest(tmp_path / f"f{flag}", codemode_enabled=flag) as (
                client,
                _mgr,
                db,
            ):
                resp = client.post("/signals/turn-usage", json=_signal(turns))
                assert resp.status_code == 202
                bodies.append(resp.json())
                coverage = _fetch_all(db, "SELECT COUNT(*) FROM codemode_coverage")
                assert coverage[0][0] == (1 if flag else 0)
        assert bodies[0] == bodies[1] == {"accepted": 1, "deduped": 0}


# ── C1 posture: codemode rows live in the sidecar only ──────────────────────


class TestCodemodeIsolation:
    def test_coverage_rows_never_touch_the_main_db(self, tmp_path: Path) -> None:
        with _rest(tmp_path) as (client, _mgr, db):
            resp = client.post(
                "/signals/turn-usage",
                json=_signal([{"turn_id": "t1", "ts": time.time(), "requests": 1}]),
            )
            assert resp.status_code == 202
            main_db = tmp_path / "data" / "test.db"
            assert main_db.exists()
            main_bytes = main_db.read_bytes()
            assert b"codemode_events" not in main_bytes
            assert b"codemode_coverage" not in main_bytes
            assert _fetch_all(db, "SELECT COUNT(*) FROM codemode_coverage")[0][0] == 1
