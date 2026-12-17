"""ADR-0053 B1.3 — the n↔m channel-completeness reconciliation.

Pinned here (the ADR's §Контролы B п.3 — the BLOCKING acceptance
criterion of direction B: the channel the output interception rides must
be MEASURED end-to-end, «молчаливый fail-open не акцептируем»):

* the born-final ``codemode_channel`` ledger — signal rows (the client's
  n / transport_errors / reason counts) + reconcile rows (the window's
  n, m, drift, verdict); additive CREATE IF NOT EXISTS — an existing
  sidecar gains the table on its next open; retention 90;
* the C5 twin for ``reasons_json`` — the closed slug domain (the B1.2
  skip enum + the client transport classes), a bool/negative/oversized
  count is refused (fail-closed, the whole write with it);
* the store failure split — contract refusals RAISE ``ValueError``
  (the REST caller answers 4xx), infrastructure failures return None
  (the ``record_turn_usage_batch`` discipline);
* the drift threshold — ``max(3, 5% of n)``; a drift STRICTLY above it
  is a 'drift' verdict (WARNING + ledger row), at-or-below is 'ok';
  the kill switch stays MANUAL (the M5 discipline — the job never
  stops the hooks);
* the manager job integration — n=5/m=5 → ok, n=5/m=4 → ok (the floor
  swallows drift=1: tiny windows must not flap), n=100/m=94 → drift +
  WARNING, the first pass = the full-history baseline,
  ``codemode.enabled=false`` gates the tick, the tick survives a store
  failure;
* the REST surface ``POST /signals/tool-calls`` — 202, 413 (RAW body),
  422, 429 (per-harness), 503; C3 — the identity slugs exist for the
  rate gate ONLY and are persisted NOWHERE.

Sequential-suite discipline (owner directive 2026-10-06): this file is
self-isolated (tmp dirs, no live ~/.config, no live sidecar, no live
tmpfs ledger).
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vesma.api import main as api_main
from vesma.api.main import app, lifespan
from vesma.config import Settings
from vesma.manager import MemoryManager, codemode_channel_drift_threshold
from vesma.metrics.schema import (
    CODEMODE_CHANNEL_REASON_KEYS,
    CODEMODE_SKIP_REASONS,
    RETENTION_DAYS,
    TABLE_NAMES,
    validate_codemode_channel_reasons,
)
from vesma.metrics.sink import MetricsStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[MetricsStore]:
    st = MetricsStore(tmp_path / "metrics.sqlite")
    yield st
    st.close()


def _channel_rows(db: Path) -> list[dict[str, Any]]:
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM codemode_channel ORDER BY id").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _columns(db: Path) -> list[str]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return [str(r[1]) for r in conn.execute("PRAGMA table_info(codemode_channel)")]
    finally:
        conn.close()


# ── the born-final plane ──────────────────────────────────────────────────────


class TestSchemaPlane:
    def test_table_registered_and_retained_90(self) -> None:
        assert "codemode_channel" in TABLE_NAMES
        assert RETENTION_DAYS["codemode_channel"] == 90

    def test_born_final_check_domains(self, store: MetricsStore, tmp_path: Path) -> None:
        store.record_codemode_channel_signal(seq=1, count=1)
        assert "verdict" in _columns(tmp_path / "metrics.sqlite")
        # the born-final verdict CHECK admits only ok/drift (or NULL on
        # signal rows) — a foreign verdict is refused at the SQL layer too
        conn = store._conn()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO codemode_channel (ts, kind, verdict) VALUES (?, 'reconcile', 'bogus')",
                (time.time(),),
            )
            conn.commit()

    def test_reason_domain_closes_over_skip_enum_and_client_classes(self) -> None:
        for slug in CODEMODE_SKIP_REASONS:
            assert slug in CODEMODE_CHANNEL_REASON_KEYS
        for slug in ("timeout", "connection_error", "http_4xx", "http_5xx"):
            assert slug in CODEMODE_CHANNEL_REASON_KEYS

    def test_legacy_sidecar_gains_the_table_on_next_open(self, tmp_path: Path) -> None:
        db = tmp_path / "metrics.sqlite"
        # simulate a pre-B1.3 sidecar: the full current schema MINUS the
        # new table (drop it after a normal open — the honest shape)
        first = MetricsStore(db)
        try:
            first.record_verb(surface="cli", verb="bootstrap", status="ok", latency_ms=0.0)
        finally:
            first.close()
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE codemode_channel")
        conn.execute("DROP INDEX IF EXISTS idx_codemode_channel_kind_ts")
        conn.commit()
        conn.close()
        st = MetricsStore(db)
        try:
            assert st.record_codemode_channel_signal(seq=0, count=3) is not None
        finally:
            st.close()
        kinds = {r["kind"] for r in _channel_rows(db)}
        assert kinds == {"signal"}


# ── the C5 gate: the reasons counter map ──────────────────────────────────────


class TestC5ReasonsGate:
    def test_accepts_the_closed_domain_and_drops_zero_counts(self) -> None:
        clean = validate_codemode_channel_reasons(
            {"timeout": 2, "transport_error": 1, "over_cap": 0}
        )
        assert clean == {"timeout": 2, "transport_error": 1}
        assert validate_codemode_channel_reasons(None) == {}
        assert validate_codemode_channel_reasons({}) == {}

    @pytest.mark.parametrize(
        "reasons",
        [
            {"bogus_slug": 1},
            {"timeout": True},
            {"timeout": -1},
            {"timeout": 10**9 + 1},
            {"timeout": "2"},  # type: ignore[dict-item]
            {str(i): 1 for i in range(33)},  # over the 32-entry cap
            "not-a-map",  # type: ignore[arg-type]
        ],
    )
    def test_refusals_fail_closed(self, reasons: Any) -> None:
        assert validate_codemode_channel_reasons(reasons) is None


# ── the store write path ──────────────────────────────────────────────────────


class TestStoreSignalPath:
    def test_signal_row_readback(self, store: MetricsStore, tmp_path: Path) -> None:
        rid = store.record_codemode_channel_signal(
            seq=7, count=5, transport_errors=2, reasons={"timeout": 2}
        )
        assert rid == 1
        rows = _channel_rows(tmp_path / "metrics.sqlite")
        assert len(rows) == 1
        row = rows[0]
        assert row["kind"] == "signal"
        assert row["seq"] == 7 and row["count"] == 5 and row["transport_errors"] == 2
        assert json.loads(row["reasons_json"] or "{}") == {"timeout": 2}
        assert row["verdict"] is None and row["n"] is None and row["m"] is None

    def test_empty_reasons_store_null_json(self, store: MetricsStore) -> None:
        assert store.record_codemode_channel_signal(seq=1, count=1) is not None
        conn = store._conn()
        row = conn.execute("SELECT reasons_json FROM codemode_channel").fetchone()
        assert row[0] is None

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"seq": True},
            {"seq": -1},
            {"seq": "1"},  # type: ignore[dict-item]
            {"count": -5},
            {"transport_errors": True},
            {"reasons": {"bogus": 1}},
            {"reasons": {"timeout": -2}},
        ],
    )
    def test_contract_refusals_raise_valueerror(
        self, store: MetricsStore, tmp_path: Path, kwargs: dict[str, Any]
    ) -> None:
        base: dict[str, Any] = {"seq": 1, "count": 1, "transport_errors": 0}
        base.update(kwargs)
        with pytest.raises(ValueError):
            store.record_codemode_channel_signal(**base)
        db = tmp_path / "metrics.sqlite"
        assert not db.exists() or _channel_rows(db) == []

    def test_infrastructure_failure_degrades_to_none(self, tmp_path: Path) -> None:
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("file, not a directory")
        st = MetricsStore(blocker / "metrics.sqlite")
        try:
            assert st.record_codemode_channel_signal(seq=1, count=1) is None
        finally:
            st.close()


class TestStoreReconcilePath:
    def test_reconcile_row_readback(self, store: MetricsStore, tmp_path: Path) -> None:
        assert (
            store.record_codemode_channel_reconcile(
                since_ts=1.0,
                since_seq=3,
                n=5,
                m=4,
                drift=1,
                reasons={"timeout": 1},
                verdict="drift",
            )
            is not None
        )
        row = _channel_rows(tmp_path / "metrics.sqlite")[0]
        assert row["kind"] == "reconcile"
        assert row["seq"] == 3  # the client-signal watermark
        assert row["since_ts"] == 1.0
        assert (row["n"], row["m"], row["drift"]) == (5, 4, 1)
        assert row["verdict"] == "drift"
        assert json.loads(row["reasons_json"] or "{}") == {"timeout": 1}
        assert row["count"] is None  # a signal-only column

    def test_verdict_and_shape_refusals(self, store: MetricsStore) -> None:
        for kwargs in (
            {"verdict": "bogus"},
            {"n": -1},
            {"m": True},
            {"drift": 10**12 + 1},
            {"since_seq": -1},
            {"since_ts": "x"},  # type: ignore[dict-item]
            {"reasons": {"nope": 1}},
        ):
            base: dict[str, Any] = {
                "since_ts": 0.0,
                "since_seq": None,
                "n": 0,
                "m": 0,
                "drift": 0,
                "verdict": "ok",
            }
            base.update(kwargs)
            with pytest.raises(ValueError):
                store.record_codemode_channel_reconcile(**base)

    def test_last_reconcile_ts_none_then_value(self, store: MetricsStore) -> None:
        assert store.channel_last_reconcile_ts() is None
        store.record_codemode_channel_reconcile(
            since_ts=0.0, since_seq=None, n=0, m=0, drift=0, verdict="ok"
        )
        ts = store.channel_last_reconcile_ts()
        assert ts is not None and ts > 0

    def test_window_aggregates_both_streams(self, store: MetricsStore) -> None:
        store.record_codemode_channel_signal(seq=1, count=3, transport_errors=1)
        store.record_codemode_channel_signal(
            seq=2, count=2, transport_errors=0, reasons={"connection_error": 0}
        )
        old = time.time() - 10_000
        conn = store._conn()
        # pre-window events (excluded by ts > since) and in-window ones
        conn.execute(
            "INSERT INTO codemode_events (ts, kind, verb) VALUES (?, 'tool_call', 'Old')",
            (old,),
        )
        conn.execute(
            "INSERT INTO codemode_events (ts, kind, verb, meta_json) VALUES"
            " (?, 'fallback', 'Bash', ?)",
            (time.time(), json.dumps({"skip_reason": "timeout", "seq": 0})),
        )
        conn.execute(
            "INSERT INTO codemode_events (ts, kind, verb, meta_json) VALUES"
            " (?, 'fallback', 'Bash', ?)",
            (time.time(), json.dumps({"skip_reason": "timeout", "seq": 1})),
        )
        conn.execute(
            "INSERT INTO codemode_events (ts, kind, verb, meta_json) VALUES"
            " (?, 'fallback', 'Bash', ?)",
            (time.time(), json.dumps({"skip_reason": "over_cap", "seq": 2})),
        )
        conn.execute(
            "INSERT INTO codemode_events (ts, kind, verb, meta_json) VALUES"
            " (?, 'fallback', 'Bash', ?)",
            (time.time(), json.dumps({"skip_reason": "NOT-A-SLUG", "seq": 3})),
        )
        conn.commit()
        # the full-history window (since 0.0) sees everything
        full = store.channel_reconcile_window(since_ts=0.0)
        assert full["m"] == 5
        # a window opened after the old event excludes it
        window = store.channel_reconcile_window(since_ts=old + 1_000)
        assert window["n"] == 5
        assert window["transport_errors"] == 1
        assert window["m"] == 4  # tool_call + fallback of THIS window only
        assert window["max_seq"] == 2
        assert window["reasons"] == {"timeout": 2, "over_cap": 1}
        # an empty window degrades to zeros
        empty = store.channel_reconcile_window(since_ts=time.time() + 5)
        assert empty == {"n": 0, "transport_errors": 0, "m": 0, "max_seq": None, "reasons": {}}


# ── the drift threshold ───────────────────────────────────────────────────────


class TestDriftThreshold:
    def test_floor_and_share(self) -> None:
        assert codemode_channel_drift_threshold(0) == 3
        assert codemode_channel_drift_threshold(40) == 3  # 5% of 40 = 2 → floor
        assert codemode_channel_drift_threshold(60) == 3
        assert codemode_channel_drift_threshold(80) == 4  # 5% of 80 = 4
        assert codemode_channel_drift_threshold(100) == 5
        assert codemode_channel_drift_threshold(200) == 10

    def test_strictly_above_is_drift(self) -> None:
        for n, drift in ((0, 4), (100, 6)):
            assert drift > codemode_channel_drift_threshold(n)
        for n, drift in ((0, 2), (0, 3), (100, 4), (100, 5)):
            assert not drift > codemode_channel_drift_threshold(n)


# ── the manager job ───────────────────────────────────────────────────────────


def _settings(tmp: Path, *, codemode: dict[str, Any] | None = None) -> Settings:
    kwargs: dict[str, Any] = {
        "vesma": {
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        "hooks": {"auto_compress": False},
        "code_graph": {"enabled": True, "auto_index": False},
    }
    if codemode is not None:
        kwargs["codemode"] = codemode
    settings = Settings(**kwargs)
    settings.resolve_paths()
    return settings


@pytest.fixture
def manager() -> Iterator[MemoryManager]:
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        mgr = MemoryManager(_settings(Path(tmpdir)))
        yield mgr
        mgr.close()


def _seed_window(store: MetricsStore, *, n: int, m: int) -> None:
    """n client signals + m server-processed rows, one window."""
    if n:
        store.record_codemode_channel_signal(seq=1, count=n)
    conn = store._conn()
    for i in range(m):
        kind = "tool_call" if i % 2 == 0 else "fallback"
        meta = json.dumps({"skip_reason": "timeout", "seq": i}) if kind == "fallback" else None
        conn.execute(
            "INSERT INTO codemode_events (ts, kind, verb, meta_json) VALUES (?, ?, 'Bash', ?)",
            (time.time(), kind, meta),
        )
    conn.commit()


class TestManagerReconcileJob:
    def test_n5_m5_ok_verdict(self, manager: MemoryManager) -> None:
        store = manager._vitals_store
        assert store is not None
        _seed_window(store, n=5, m=5)
        summary = manager.run_channel_reconciliation()
        assert summary is not None and summary["verdict"] == "ok"
        assert (summary["n"], summary["m"], summary["drift"]) == (5, 5, 0)
        rows = _channel_rows(store.db_path)
        assert rows[-1]["kind"] == "reconcile" and rows[-1]["verdict"] == "ok"
        # the first pass ran over the full history: since_ts = 0.0 baseline
        assert rows[-1]["since_ts"] == 0.0

    def test_small_window_drift_below_floor_is_ok(
        self, manager: MemoryManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = manager._vitals_store
        assert store is not None
        # n=5, m=4 → drift=1; threshold = max(3, 5%·5)=3 → the FLOOR swallows
        # it: a tiny window must not flap on single-row jitter (the ADR's
        # floor semantics — an alarm needs drift STRICTLY above the floor).
        _seed_window(store, n=5, m=4)
        with caplog.at_level("WARNING", logger="vesma.manager"):
            summary = manager.run_channel_reconciliation()
        assert summary is not None and summary["verdict"] == "ok"
        assert summary["drift"] == 1
        assert not any("channel drift" in r.message for r in caplog.records)
        rows = _channel_rows(store.db_path)
        assert rows[-1]["verdict"] == "ok"

    def test_real_drift_row_with_warning(
        self, manager: MemoryManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = manager._vitals_store
        assert store is not None
        # n=100, m=96 → drift=4 > max(3, 5)=5? no → ok; n=100, m=94 → drift=6 > 5 → drift
        store.record_codemode_channel_signal(seq=1, count=100)
        conn = store._conn()
        for _i in range(94):
            conn.execute(
                "INSERT INTO codemode_events (ts, kind, verb) VALUES (?, 'tool_call', 'Bash')",
                (time.time(),),
            )
        conn.commit()
        with caplog.at_level("WARNING", logger="vesma.manager"):
            summary = manager.run_channel_reconciliation()
        assert summary is not None and summary["verdict"] == "drift"
        assert summary["drift"] == 6
        assert any("channel drift" in r.message for r in caplog.records)
        rows = _channel_rows(store.db_path)
        assert rows[-1]["verdict"] == "drift"

    def test_threshold_boundary_ok_not_drift(
        self, manager: MemoryManager, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = manager._vitals_store
        assert store is not None
        # drift == threshold (5 for n=100) → 'ok', no WARNING
        store.record_codemode_channel_signal(seq=1, count=100)
        conn = store._conn()
        for _i in range(95):
            conn.execute(
                "INSERT INTO codemode_events (ts, kind, verb) VALUES (?, 'tool_call', 'Bash')",
                (time.time(),),
            )
        conn.commit()
        with caplog.at_level("WARNING", logger="vesma.manager"):
            summary = manager.run_channel_reconciliation()
        assert summary is not None and summary["verdict"] == "ok"
        assert not any("channel drift" in r.message for r in caplog.records)

    def test_second_pass_window_starts_at_last_reconcile(self, manager: MemoryManager) -> None:
        store = manager._vitals_store
        assert store is not None
        _seed_window(store, n=5, m=5)
        assert manager.run_channel_reconciliation() is not None
        second = manager.run_channel_reconciliation()
        assert second is not None
        assert (second["n"], second["m"], second["drift"]) == (0, 0, 0)
        assert second["verdict"] == "ok"
        rows = _channel_rows(store.db_path)
        assert [r["kind"] for r in rows][-2:] == ["reconcile", "reconcile"]

    def test_negative_drift_is_not_an_alarm(self, manager: MemoryManager) -> None:
        store = manager._vitals_store
        assert store is not None
        # n=1, m=5 → drift=-4: outside the ADR's alarm predicate (drift is
        # an UNDER-delivery measure); pinned here as documented semantics.
        _seed_window(store, n=1, m=5)
        summary = manager.run_channel_reconciliation()
        assert summary is not None and summary["verdict"] == "ok"
        assert summary["drift"] == -4

    def test_disabled_codemode_gates_the_tick(self, tmp_path: Path) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = MemoryManager(_settings(Path(tmpdir), codemode={"enabled": False}))
            try:
                assert mgr._vitals_store is not None
                mgr._maybe_run_channel_reconcile()
                assert _channel_rows(mgr._vitals_store.db_path) == []
            finally:
                mgr.close()

    def test_tick_cadence_own_interval(self, manager: MemoryManager) -> None:
        store = manager._vitals_store
        assert store is not None
        manager._maybe_run_channel_reconcile()  # fires (first ever)
        assert _channel_rows(store.db_path)
        manager._maybe_run_channel_reconcile()  # interval not elapsed → no-op
        assert len(_channel_rows(store.db_path)) == 1
        # simulate the elapsed interval
        manager._channel_reconcile_last_ts = 0.0
        manager._maybe_run_channel_reconcile()
        assert len(_channel_rows(store.db_path)) == 2

    def test_tick_survives_store_failure(
        self, manager: MemoryManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom() -> None:
            raise RuntimeError("store exploded")

        monkeypatch.setattr(manager, "run_channel_reconciliation", boom)
        manager._maybe_run_channel_reconcile()  # swallowed, non-fatal

    def test_no_store_is_a_noop(self, tmp_path: Path) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = MemoryManager(_settings(Path(tmpdir), codemode={"enabled": False}))
            try:
                mgr._vitals_store = None
                assert mgr.run_channel_reconciliation() is None
            finally:
                mgr.close()


# ── the REST surface: POST /signals/tool-calls ────────────────────────────────


def _rest_settings(tmp: Path, *, vitals_enabled: bool = True) -> Settings:
    settings = Settings(
        vesma={
            "vault_path": str(tmp / "vault"),
            "data_dir": str(tmp / "data"),
            "db_name": "test.db",
        },
        vitals={"enabled": vitals_enabled},
        code_graph={"enabled": True, "auto_index": False},
    )
    settings.resolve_paths()
    return settings


@contextmanager
def _rest(
    tmp_path: Path, *, vitals_enabled: bool = True
) -> Iterator[tuple[TestClient, MemoryManager]]:
    """The test_metrics_turn_usage REST pattern: patch the singleton,
    copy the routes, run the lifespan."""
    mgr = MemoryManager(_rest_settings(tmp_path, vitals_enabled=vitals_enabled))
    api_main._manager = mgr
    api_main._turn_signal_rate.clear()
    api_main._channel_signal_rate.clear()
    test_app = FastAPI(title="Vesma-B13-Test", version="0.1.0", lifespan=lifespan)
    for route in app.routes:
        test_app.routes.append(route)
    try:
        with TestClient(test_app) as client:
            yield client, mgr
    finally:
        api_main._manager = None
        api_main._turn_signal_rate.clear()
        api_main._channel_signal_rate.clear()
        mgr.close()


@pytest.fixture
def rest_client(tmp_path: Path) -> Iterator[TestClient]:
    with _rest(tmp_path) as (client, _mgr):
        yield client


@pytest.fixture
def rest_client_no_vitals(tmp_path: Path) -> Iterator[TestClient]:
    with _rest(tmp_path, vitals_enabled=False) as (client, _mgr):
        yield client


def _signal_body(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "harness_id": "zcode",
        "session": "sess_b13",
        "seq": 1,
        "since_ts": 1_760_000_000.0,
        "n": 5,
        "transport_errors": 1,
        "reason_counts": {"timeout": 1},
    }
    body.update(over)
    return body


class TestRestToolCallsSignal:
    def test_202_accepted_and_row_lands(self, rest_client: TestClient, tmp_path: Path) -> None:
        resp = rest_client.post("/signals/tool-calls", json=_signal_body())
        assert resp.status_code == 202, resp.text
        assert resp.json() == {"accepted": 1}
        mgr = api_main._manager
        assert mgr is not None and mgr._vitals_store is not None
        # Scope to the signal rows this test pins: the manager's B1.3
        # reconcile tick fires on the first processor pass (its guard is
        # falsy-last-ts) and lands a kind='reconcile' row concurrently —
        # by design, not part of the 202-accepted signal contract.
        rows = [r for r in _channel_rows(mgr._vitals_store.db_path) if r["kind"] == "signal"]
        assert len(rows) == 1
        assert (rows[0]["kind"], rows[0]["seq"], rows[0]["count"]) == ("signal", 1, 5)
        assert rows[0]["transport_errors"] == 1

    def test_c3_identity_is_persisted_nowhere(
        self, rest_client: TestClient, tmp_path: Path
    ) -> None:
        resp = rest_client.post("/signals/tool-calls", json=_signal_body())
        assert resp.status_code == 202
        mgr = api_main._manager
        assert mgr is not None and mgr._vitals_store is not None
        db = mgr._vitals_store.db_path
        cols = _columns(db)
        assert "harness_id" not in cols and "session" not in cols
        # no cell anywhere in the new row carries the identity strings
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            for row in conn.execute("SELECT * FROM codemode_channel").fetchall():
                for value in row:
                    assert value is None or "sess_b13" not in str(value)
                    assert value is None or str(value) != "zcode"
        finally:
            conn.close()

    def test_422_missing_required_fields(self, rest_client: TestClient) -> None:
        payload = _signal_body()
        del payload["harness_id"]
        assert rest_client.post("/signals/tool-calls", json=payload).status_code == 422

    def test_422_negative_seq(self, rest_client: TestClient) -> None:
        resp = rest_client.post("/signals/tool-calls", json=_signal_body(seq=-1))
        assert resp.status_code == 422

    def test_422_store_contract_refusal_unknown_reason_slug(self, rest_client: TestClient) -> None:
        # pydantic accepts the map; the store's closed-slug gate refuses
        resp = rest_client.post(
            "/signals/tool-calls", json=_signal_body(reason_counts={"bogus": 1})
        )
        assert resp.status_code == 422

    def test_413_oversized_raw_body(self, rest_client: TestClient) -> None:
        big = (
            b'{"harness_id":"zcode","session":"s","seq":1,"n":1,"pad":"'
            + (b"a" * 1_100_000)
            + b'"}'
        )
        resp = rest_client.post(
            "/signals/tool-calls", content=big, headers={"content-type": "application/json"}
        )
        assert resp.status_code == 413

    def test_429_per_harness_rate_cap_then_other_harness_ok(
        self, rest_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(api_main, "_CHANNEL_SIGNAL_RATE_LIMIT", 2)
        assert rest_client.post("/signals/tool-calls", json=_signal_body()).status_code == 202
        assert rest_client.post("/signals/tool-calls", json=_signal_body()).status_code == 202
        flooded = rest_client.post("/signals/tool-calls", json=_signal_body())
        assert flooded.status_code == 429
        assert "zcode" in flooded.json()["detail"]
        other = rest_client.post("/signals/tool-calls", json=_signal_body(harness_id="other"))
        assert other.status_code == 202

    def test_503_metrics_plane_disabled(self, rest_client_no_vitals: TestClient) -> None:
        resp = rest_client_no_vitals.post("/signals/tool-calls", json=_signal_body())
        assert resp.status_code == 503
        assert "metrics plane" in resp.json()["detail"]
