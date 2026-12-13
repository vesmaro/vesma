"""Health-check history plane (card 5a3651de Leg B) — sink additions + store façade.

Contract under test:

* the additive ``health_check_runs`` sidecar table is born-final and
  registered (TABLE_SCHEMAS/INDEXES/retention) — the AWARENESS_EVENTS
  precedent, existing sidecars gain it on next open;
* ``MetricsStore.record_health_check_run``: the fail-closed write
  discipline (born-final status enum, single-line slugs, finite
  latency, structural metrics gate — a refusal is loud and writes
  NOTHING), non-fatal to the caller;
* ``MetricsStore.health_check_history``: newest-first reader, probe
  filter, limit clamping, corrupt ``metrics_json`` degrades that row's
  map to ``{}`` without losing the row;
* retention piggybacks the existing ``run_retention`` TTL pass (no
  second DB, no bespoke retention code);
* ``vesma.health.store``: run-id minting, one-row-per-probe persistence
  of a ``HealthReport`` with ``run_id`` grouping, and STANDALONE
  importability (the module must not hard-fail without Leg A's
  protocol module on the runtime path — TYPE_CHECKING-only import).

Self-isolated (tmp dirs, no live sidecar) per the sequential-suite
discipline.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from vesma.health.protocol import HealthReport, ProbeResult, ProbeStatus
from vesma.health.store import load_history, new_run_id, persist_health_report
from vesma.metrics.schema import (
    HEALTH_CHECK_RUNS,
    HEALTH_CHECK_STATUSES,
    RETENTION_DAYS,
    TABLE_NAMES,
    TABLE_SCHEMAS,
)
from vesma.metrics.sink import MetricsStore


def _result(
    probe_id: str = "store_roundtrip",
    surface: str = "memory",
    status: ProbeStatus = ProbeStatus.OK,
    latency_ms: float = 12.5,
    metrics: dict[str, int | float | str] | None = None,
    detail: str = "probe finished cleanly",
) -> ProbeResult:
    return ProbeResult(
        probe_id=probe_id,
        surface=surface,
        status=status,
        latency_ms=latency_ms,
        metrics=metrics if metrics is not None else {"hits": 1, "ratio": 0.5},
        detail=detail,
    )


def _report(*results: ProbeResult) -> HealthReport:
    return HealthReport(
        started_at="2026-12-11T12:00:00+00:00",
        duration_ms=42.0,
        results=tuple(results),
    )


# ── schema pins ───────────────────────────────────────────────────────────────


def test_health_check_runs_table_is_registered_born_final() -> None:
    assert "health_check_runs" in TABLE_NAMES
    assert TABLE_SCHEMAS["health_check_runs"] is HEALTH_CHECK_RUNS
    sql = HEALTH_CHECK_RUNS.create_sql
    assert "CREATE TABLE IF NOT EXISTS health_check_runs" in sql
    # the born-final status enum rides a CHECK, not client discipline
    assert "CHECK (status IN ('ok','warn','fail','skip'))" in sql
    # the brief's column set, exactly
    assert HEALTH_CHECK_RUNS.column_names == frozenset(
        {
            "id",
            "ts",
            "run_id",
            "probe_id",
            "surface",
            "status",
            "latency_ms",
            "metrics_json",
            "detail",
        }
    )


def test_status_enum_mirror_matches_protocol() -> None:
    assert tuple(s.value for s in ProbeStatus) == HEALTH_CHECK_STATUSES


def test_retention_knob_registered() -> None:
    assert RETENTION_DAYS["health_check_runs"] == 90


# ── the write path ────────────────────────────────────────────────────────────


def test_record_and_history_roundtrip(tmp_path: Path) -> None:
    store = MetricsStore(tmp_path / "metrics.sqlite")
    first = store.record_health_check_run(
        run_id="hc-r1",
        probe_id="compress_retrieve",
        surface="ccr",
        status="ok",
        latency_ms=3.25,
        detail="roundtrip ok",
        metrics={"original_chars": 600, "ratio": 0.21},
    )
    second = store.record_health_check_run(
        run_id="hc-r2",
        probe_id="compress_retrieve",
        surface="ccr",
        status="warn",
        latency_ms=40.0,
        detail="slow roundtrip",
        metrics={},
    )
    assert first is not None and second is not None and second > first
    rows = store.health_check_history()
    assert len(rows) == 2
    # newest first — the reader's ordering contract
    assert rows[0]["run_id"] == "hc-r2"
    assert rows[0]["status"] == "warn"
    assert rows[1]["metrics"] == {"original_chars": 600, "ratio": 0.21}
    assert rows[0]["detail"] == "slow roundtrip"
    assert isinstance(rows[0]["ts"], float)


def test_history_probe_filter_and_limit(tmp_path: Path) -> None:
    store = MetricsStore(tmp_path / "metrics.sqlite")
    for probe in ("a_probe", "b_probe", "a_probe"):
        store.record_health_check_run(
            run_id="hc-r1",
            probe_id=probe,
            surface="memory",
            status="ok",
            latency_ms=1.0,
            detail="d",
        )
    rows = store.health_check_history(probe_id="a_probe")
    assert len(rows) == 2
    assert {r["probe_id"] for r in rows} == {"a_probe"}
    assert len(store.health_check_history(limit=2)) == 2
    # clamped, never crashed: 0 → 1 row, huge → everything (3 rows)
    assert len(store.health_check_history(limit=0)) == 1
    assert len(store.health_check_history(limit=10**6)) == 3


def test_refuses_unknown_status(tmp_path: Path) -> None:
    store = MetricsStore(tmp_path / "metrics.sqlite")
    assert (
        store.record_health_check_run(
            run_id="hc-r1",
            probe_id="p",
            surface="memory",
            status="critical",  # outside the born-final enum
            latency_ms=1.0,
            detail="d",
        )
        is None
    )
    assert store.health_check_history() == []


def test_refuses_drifted_metric_shapes(tmp_path: Path) -> None:
    store = MetricsStore(tmp_path / "metrics.sqlite")
    bad_maps: list[dict[Any, Any]] = [
        {"has space": 1},  # key not an identifier
        {"ok_key": ["list"]},  # non-scalar value
        {"ok_key": {"nested": 1}},  # non-scalar value
        {"ok_key": "x" * 65},  # over-long string value
        {"ok_key": True},  # bool refused (int-by-shape strictness)
        {("tuple",): 1},  # non-str key
        {f"k{i}": i for i in range(33)},  # over the 32-entry bound
        {"k": float("inf")},  # non-finite number
        {"k": float("nan")},  # non-finite number
        {"k": 10**13},  # over the sane-report number cap
    ]
    for metrics in bad_maps:
        assert (
            store.record_health_check_run(
                run_id="hc-r1",
                probe_id="p",
                surface="memory",
                status="ok",
                latency_ms=1.0,
                detail="d",
                metrics=metrics,
            )
            is None
        ), f"drifted metrics accepted: {metrics!r}"
    assert store.health_check_history() == []


def test_refuses_bad_scalars_and_slugs(tmp_path: Path) -> None:
    store = MetricsStore(tmp_path / "metrics.sqlite")
    refusals: list[dict[str, Any]] = [
        {"run_id": ""},
        {"run_id": "two\nlines"},
        {"run_id": "two\rlines"},  # CR: terminal line-washer, not just \n
        {"run_id": "esc\x1b[31m"},  # ESC: ANSI escape head into terminal output
        {"run_id": "x" * 257},
        {"probe_id": ""},
        {"surface": "two\nlines"},
        {"detail": ""},
        {"detail": "two\nlines"},
        {"detail": "x" * 257},
        {"latency_ms": -1.0},
        {"latency_ms": float("nan")},
        {"latency_ms": float("inf")},
        {"latency_ms": True},
        {"latency_ms": "12.5"},
    ]
    for over in refusals:
        kwargs: dict[str, Any] = {
            "run_id": "hc-r1",
            "probe_id": "p",
            "surface": "memory",
            "status": "ok",
            "latency_ms": 1.0,
            "detail": "d",
        }
        kwargs.update(over)
        assert store.record_health_check_run(**kwargs) is None, f"drifted scalar accepted: {over!r}"
    assert store.health_check_history() == []


def test_corrupt_metrics_json_degrades_row_map_only(tmp_path: Path) -> None:
    store = MetricsStore(tmp_path / "metrics.sqlite")
    store.record_health_check_run(
        run_id="hc-r1",
        probe_id="p",
        surface="memory",
        status="ok",
        latency_ms=1.0,
        detail="d",
    )
    # hand-corrupt the payload behind the sink's back: the ROW must
    # survive, only its metrics map degrades to {}
    conn = sqlite3.connect(str(tmp_path / "metrics.sqlite"))
    conn.execute("UPDATE health_check_runs SET metrics_json = '{not json'")
    conn.commit()
    conn.close()
    rows = store.health_check_history()
    assert len(rows) == 1
    assert rows[0]["metrics"] == {}


# ── retention piggyback ───────────────────────────────────────────────────────


def test_retention_ttl_piggybacks_run_retention(tmp_path: Path) -> None:
    db = tmp_path / "metrics.sqlite"
    store = MetricsStore(db)
    store.record_health_check_run(
        run_id="hc-fresh",
        probe_id="p",
        surface="memory",
        status="ok",
        latency_ms=1.0,
        detail="fresh",
    )
    old_ts = (datetime.now(UTC) - timedelta(days=91)).timestamp()
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO health_check_runs (ts, run_id, probe_id, surface, status,"
        " latency_ms, metrics_json, detail) VALUES (?,?,?,?,?,?,?,?)",
        (old_ts, "hc-old", "p", "memory", "ok", 1.0, None, "stale"),
    )
    conn.commit()
    conn.close()

    deleted = store.run_retention()
    assert deleted["health_check_runs"] == 1
    rows = store.health_check_history()
    assert [r["run_id"] for r in rows] == ["hc-fresh"]


# ── the store façade ──────────────────────────────────────────────────────────


def test_new_run_id_shape() -> None:
    rid = new_run_id()
    assert rid.startswith("hc-")
    stamp, suffix = rid[3:].split("-", 1)[0], rid.rsplit("-", 1)[1]
    datetime.strptime(stamp, "%Y%m%dT%H%M%SZ")  # parses as UTC stamp
    assert len(suffix) == 8
    assert int(suffix, 16) >= 0
    assert "\n" not in rid and len(rid) <= 64


def test_persist_health_report_groups_rows_by_run(tmp_path: Path) -> None:
    store = MetricsStore(tmp_path / "metrics.sqlite")
    report = _report(
        _result(probe_id="store_roundtrip", surface="memory"),
        _result(
            probe_id="compress_retrieve",
            surface="ccr",
            status=ProbeStatus.WARN,
            metrics={"ratio": 0.9},
            detail="weak ratio",
        ),
        _result(probe_id="graph_status", surface="code-graph", status=ProbeStatus.SKIP),
    )
    rid = persist_health_report(store, report)
    rows = store.health_check_history()
    assert len(rows) == 3
    assert {r["run_id"] for r in rows} == {rid}
    by_probe = {r["probe_id"]: r for r in rows}
    assert by_probe["compress_retrieve"]["status"] == "warn"
    assert by_probe["compress_retrieve"]["metrics"] == {"ratio": 0.9}
    assert by_probe["graph_status"]["status"] == "skip"


def test_persist_health_report_explicit_run_id(tmp_path: Path) -> None:
    store = MetricsStore(tmp_path / "metrics.sqlite")
    rid = persist_health_report(store, _report(_result()), run_id="hc-custom")
    assert rid == "hc-custom"
    assert store.health_check_history()[0]["run_id"] == "hc-custom"


def test_store_module_imports_standalone() -> None:
    """The Leg B modules must import without Leg A's protocol at runtime.

    The design contract (parallel legs): store.py compiles against
    protocol.py under TYPE_CHECKING only — the runtime path must not
    hard-fail if the health package's other files are in flight.
    """
    code = "import vesma.health.store, vesma.health.trends; print('standalone-ok')"
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "standalone-ok" in proc.stdout


def test_load_history_passthrough(tmp_path: Path) -> None:
    store = MetricsStore(tmp_path / "metrics.sqlite")
    store.record_health_check_run(
        run_id="hc-r1",
        probe_id="p",
        surface="memory",
        status="fail",
        latency_ms=2.0,
        detail="broken",
    )
    rows = load_history(store, limit=10)
    assert len(rows) == 1
    assert rows[0]["status"] == "fail"
    assert load_history(store, probe_id="missing") == []
