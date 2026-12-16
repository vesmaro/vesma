"""W5 tools-effectiveness audit tool tests (archcom 149def1f, ADR-0056).

All adapters run against FIXTURE sqlite databases in tmp_path - the live
canon (/var/lib/vesma) and the harness db are never touched. The pins here
enforce the three ADR-0056 tool contracts:

(i)   snapshots only via Connection.backup() (source-scan + behavior);
(ii)  CR-055: the store adapter reads only metadata columns - a sentinel in
      the content column must never surface; all strings pass mask_text;
(iii) honest zero: ok / empty / unavailable per source, --verdict exits.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "audit" / "tools_effectiveness_audit.py"

spec = importlib.util.spec_from_file_location("tools_effectiveness_audit", SCRIPT)
tea: Any = importlib.util.module_from_spec(spec)
sys.modules["tools_effectiveness_audit"] = tea
assert spec.loader is not None
spec.loader.exec_module(tea)


# ── helpers ──────────────────────────────────────────────────────────────────


def compact(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


@pytest.fixture
def win() -> Any:
    return tea.resolve_window(7, "2026-12-08T00:00:00Z")


@pytest.fixture(autouse=True)
def no_sudo(monkeypatch: pytest.MonkeyPatch) -> None:
    # tests never attempt the distrobox-host-exec fallback
    monkeypatch.setenv(tea.ENV_SUDO_DISABLE, "1")


def env_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: Path, harness: Path) -> None:
    """Point every source env at fixtures; journalctl is a stub (2 lines, rc 0)."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "journalctl-stub"
    stub.write_text(
        "#!/bin/sh\n"
        "printf '2026-12-05T10:00:00+0000 h vesma.service[1]: INFO: served request 1\\n'\n"
        "printf '2026-12-05T10:00:01+0000 h vesma.service[1]: WARNING: retry 2\\n'\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv(tea.ENV_DATA_DIR, str(data))
    monkeypatch.setenv(tea.ENV_HARNESS_DB, str(harness))
    monkeypatch.setenv(tea.ENV_JOURNALCTL, str(stub))


def cli_exit(*argv: str) -> int:
    """Run main() the way the console entry does and capture the exit code."""
    with pytest.raises(SystemExit) as exc:
        sys.exit(tea.main(list(argv)))
    code = exc.value.code
    assert isinstance(code, int)
    return code


# ── masking (the jagg.py mask class) ─────────────────────────────────────────


class TestMasking:
    def test_bearer(self) -> None:
        assert "Bearer <masked>" in tea.mask_text("auth: Bearer ey-abcd-efg")

    def test_uuid(self) -> None:
        out = tea.mask_text("id aabbccdd-1122-3344-5566-7788aabbccdd end")
        assert "<uuid>" in out and "aabbccdd-1122" not in out

    def test_long_hex(self) -> None:
        out = tea.mask_text("sha 0123456789abcdef0123456789 tail")
        assert "<hex>" in out and "0123456789abcdef01234567" not in out

    def test_token_kv(self) -> None:
        out = tea.mask_text("token=supersecret; apikey: foo; password=p")
        assert "supersecret" not in out and "foo" not in out and "=<masked>" in out

    def test_sanitize_strings_recursive(self) -> None:
        out = tea.sanitize_strings({"a": ["key=x", {"b": "Bearer zz"}], "n": 5})
        assert out == {"a": ["key=<masked>", {"b": "Bearer <masked>"}], "n": 5}  # type: ignore[comparison-overlap]

    def test_clean_words_pass_through(self) -> None:
        # RU verdict words are content, not secrets - masking must not touch them
        assert tea.mask_text("основной, с браком") == "основной, с браком"


# ── taxonomy: norm_tool + classify_call ──────────────────────────────────────


class TestToolNaming:
    def test_plugin_generation(self) -> None:
        assert tea.norm_tool("mcp__plugin_vesma_vesma__vesma_add") == "vesma_add"

    def test_server_generation(self) -> None:
        assert tea.norm_tool("mcp__vesma__vesma_search") == "vesma_search"

    def test_legacy_mnemos_generation(self) -> None:
        assert tea.norm_tool("mcp__mnemos__mnemos_recall_context") == "vesma_recall_context"

    def test_foreign_tool_ignored(self) -> None:
        assert tea.norm_tool("mcp__other__thing") is None
        assert tea.norm_tool("Bash") is None


class TestClassify:
    def test_ok_json_payload(self) -> None:
        assert tea.classify_call("vesma_add", "completed", None, False, '{"status": "ok"}') == "ok"

    def test_error_json_status(self) -> None:
        assert (
            tea.classify_call("vesma_add", "completed", None, False, '{"status": "error"}')
            == "error"
        )

    def test_provider_error_flag(self) -> None:
        assert tea.classify_call("vesma_add", "completed", None, True, '{"ok": 1}') == "error"

    def test_harness_error_status(self) -> None:
        assert tea.classify_call("vesma_add", "error", None, False, "") == "harness_error"

    def test_part_status_failed(self) -> None:
        assert (
            tea.classify_call("vesma_add", "completed", "failed", False, "fine") == "harness_error"
        )

    def test_empty_output(self) -> None:
        assert tea.classify_call("vesma_add", "completed", None, False, "  ") == "empty"

    def test_empty_list_result(self) -> None:
        assert tea.classify_call("vesma_search", "completed", None, False, "[]") == "empty"

    def test_empty_results_key(self) -> None:
        assert (
            tea.classify_call("vesma_search", "completed", None, False, '{"results": []}')
            == "empty"
        )

    def test_assemble_no_blocks_is_empty(self) -> None:
        assert (
            tea.classify_call("vesma_assemble_context", "completed", None, False, '{"blocks": []}')
            == "empty"
        )

    def test_assemble_with_blocks_is_ok(self) -> None:
        assert (
            tea.classify_call(
                "vesma_assemble_context", "completed", None, False, '{"blocks": [1, 2]}'
            )
            == "ok"
        )

    def test_refused_poisoned(self) -> None:
        assert (
            tea.classify_call("vesma_add", "completed", None, False, "poisoned file refused")
            == "refused"
        )

    def test_rate_limited(self) -> None:
        assert (
            tea.classify_call("vesma_add", "completed", None, False, "rate-limited by provider")
            == "rate_limited"
        )

    def test_recall_empty_without_goals(self) -> None:
        assert (
            tea.classify_call("vesma_recall_context", "completed", None, False, "nothing useful")
            == "empty"
        )

    def test_recall_ok_with_goals(self) -> None:
        assert (
            tea.classify_call("vesma_recall_context", "completed", None, False, "## Goals\n- x")
            == "ok"
        )

    def test_awareness_quiet(self) -> None:
        assert (
            tea.classify_call("vesma_awareness", "completed", None, False, '{"conflict_hints": []}')
            == "quiet"
        )


class TestWindowParsing:
    def test_parse_date_only(self) -> None:
        d = tea.parse_iso_utc("2026-12-14")
        assert d.year == 2026 and d.month == 12 and d.day == 14

    def test_parse_datetime_z(self) -> None:
        d = tea.parse_iso_utc("2026-12-14T00:08:52Z")
        assert d.hour == 0 and d.minute == 8 and d.second == 52

    def test_window_days(self) -> None:
        w = tea.resolve_window(21, "2026-12-14")
        assert (w.end - w.start).days == 21
        assert w.start_iso.endswith("Z")

    def test_bad_window_end_loud(self) -> None:
        with pytest.raises(SystemExit):
            tea.parse_iso_utc("not-a-date")


# ── metrics adapter ──────────────────────────────────────────────────────────


def build_metrics_db(path: Path, rows: bool = True) -> None:
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE verb_metrics (id INTEGER PRIMARY KEY, ts REAL, surface TEXT, verb TEXT,
            status TEXT, status_code INTEGER, latency_ms REAL, project TEXT, agent TEXT,
            meta_json TEXT);
        CREATE TABLE assemble_metrics (id INTEGER PRIMARY KEY, ts REAL, project TEXT,
            agent TEXT, blocks_count INTEGER);
        CREATE TABLE usage_reports (id INTEGER PRIMARY KEY, metrics_id INTEGER,
            block_ids_touched_json TEXT, tokens_out INTEGER, wrong_tool_flag INTEGER);
        CREATE TABLE awareness_events (id INTEGER PRIMARY KEY, ts REAL, kind TEXT);
        CREATE TABLE codemode_events (id INTEGER PRIMARY KEY, ts REAL, kind TEXT);
        CREATE TABLE turn_usage (id INTEGER PRIMARY KEY, ts REAL, status TEXT);
        """
    )
    if rows:
        t0 = tea.parse_iso_utc("2026-12-02").timestamp()
        for i in range(3):
            con.execute(
                "INSERT INTO verb_metrics (ts, surface, verb, status, status_code, latency_ms)"
                " VALUES (?, 'mcp', 'vesma_add', ?, NULL, ?)",
                (t0 + i, "ok" if i < 2 else "error", 10.0 + i),
            )
        con.execute(
            "INSERT INTO assemble_metrics (ts, project, agent, blocks_count)"
            " VALUES (?, 'p', 'a', 4)",
            (t0,),
        )
        con.execute(
            "INSERT INTO usage_reports (metrics_id, block_ids_touched_json, wrong_tool_flag)"
            " VALUES (1, '[\"1:0\"]', 0)"
        )
        con.execute(
            "INSERT INTO usage_reports (metrics_id, block_ids_touched_json, wrong_tool_flag)"
            " VALUES (99, '[]', 0)"  # metrics_id outside the window assemble set - ignored
        )
        con.execute("INSERT INTO awareness_events (ts, kind) VALUES (?, 'pre_flight')", (t0,))
        con.execute("INSERT INTO turn_usage (ts, status) VALUES (?, 'ok')", (t0,))
    con.commit()
    con.close()


class TestMetricsAdapter:
    def test_ok_with_aggregates(self, win: Any, tmp_path: Path) -> None:
        db = tmp_path / "metrics.sqlite"
        build_metrics_db(db)
        out = tea.adapter_metrics(win, tmp_path, str(tmp_path), allow_sudo=False)
        assert out["status"] == "ok"
        assert out["verb_rows"] == 3
        assert out["verbs_top"][0]["verb"] == "vesma_add"
        assert out["verbs_top"][0]["status"] == {"ok": 2, "error": 1}
        assert out["assemble_window"] == 1
        assert out["assemble_usage_reported"] == 1
        assert out["assemble_usage_zero_touched"] == 0
        assert out["awareness_by_kind"] == {"pre_flight": 1}
        # health_check_runs table absent -> honest None (missing telemetry)
        assert out["health_check_runs_total"] is None

    def test_empty_window_is_honest_zero(self, win: Any, tmp_path: Path) -> None:
        db = tmp_path / "metrics.sqlite"
        build_metrics_db(db, rows=False)
        out = tea.adapter_metrics(win, tmp_path, str(tmp_path), allow_sudo=False)
        assert out["status"] == "empty"
        assert out["verb_rows"] == 0

    def test_missing_file_unavailable(self, win: Any, tmp_path: Path) -> None:
        out = tea.adapter_metrics(win, tmp_path, str(tmp_path / "nope"), allow_sudo=False)
        assert out["status"] == "unavailable"
        assert out["detail"] == "missing"

    def test_unreadable_file_unavailable(self, win: Any, tmp_path: Path) -> None:
        db = tmp_path / "metrics.sqlite"
        build_metrics_db(db)
        db.chmod(0o000)
        try:
            out = tea.adapter_metrics(win, tmp_path, str(tmp_path), allow_sudo=False)
        finally:
            db.chmod(0o644)
        assert out["status"] == "unavailable"


# ── journal adapter ──────────────────────────────────────────────────────────

JOURNAL_FIXTURE = [
    '2026-12-05T10:00:00+0000 host vesma.service[123]: INFO: 127.0.0.1 - "POST'
    ' /hooks/aabbccdd-1122-3344-5566-7788aabbccdd?token=secret123 HTTP/1.1" 200',
    "2026-12-05T10:00:01+0000 host vesma.service[123]: WARNING: connect retry 3",
    "2026-12-05T10:00:02+0000 host vesma.service[123]: ERROR: assemble refused for sess_abc12345",
    "2026-12-05T10:00:03+0000 host vesma-mcp-injector.service[9]: INFO: injector tick",
    "-- Reboot --",
]


class TestJournalAdapter:
    def _runner(self, lines: list[str], rc: int = 0) -> Any:
        def runner(bin_path: str, since: str, until: str, out_path: Path) -> tuple[int, str]:
            out_path.write_text("\n".join(lines), encoding="utf-8")
            return rc, "" if rc == 0 else "journalctl exploded"

        return runner

    def test_ok_with_masked_aggregates(self, win: Any, tmp_path: Path) -> None:
        out = tea.adapter_journal(win, tmp_path, runner=self._runner(JOURNAL_FIXTURE))
        assert out["status"] == "ok"
        assert out["lines"] == 4
        assert out["access_rows"] == 1
        flat = json.dumps(out, ensure_ascii=False)
        assert "aabbccdd-1122" not in flat  # uuid masked in the path
        assert "{uuid}" in flat
        assert "secret123" not in flat  # query part dropped, token never surfaces
        assert any(
            v["signature"].startswith("assemble refused for sess_")
            for v in out["error_signatures_top"]
        )

    def test_rc_nonzero_unavailable(self, win: Any, tmp_path: Path) -> None:
        out = tea.adapter_journal(win, tmp_path, runner=self._runner([], rc=1))
        assert out["status"] == "unavailable"
        assert "exploded" in out["detail"]

    def test_no_lines_empty(self, win: Any, tmp_path: Path) -> None:
        out = tea.adapter_journal(win, tmp_path, runner=self._runner(["-- Reboot --"]))
        assert out["status"] == "empty"

    def test_default_runner_missing_binary(
        self, win: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(tea.ENV_JOURNALCTL, "journalctl-not-installed")
        out = tea.adapter_journal(win, tmp_path)
        assert out["status"] == "unavailable"


# ── store adapter: backup pin + CR-055 metadata-only pin ────────────────────

CONTENT_SENTINEL = "TOPSECRET-CONTENT-Sentinel-42"
TITLE_SENTINEL = "TOPSECRET-TITLE-Sentinel-42"


def build_store_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, title TEXT, tags TEXT,
            status TEXT, workflow_status TEXT, pipeline_state TEXT, created_at TEXT,
            agent TEXT, project TEXT, filter_stats TEXT);
        CREATE TABLE ccr_cache (hash TEXT PRIMARY KEY, size_bytes INTEGER,
            retrieval_count INTEGER DEFAULT 0);
        CREATE TABLE memory_workflow_history (id INTEGER PRIMARY KEY, actor TEXT,
            from_status TEXT, to_status TEXT, created_at TEXT);
        """
    )
    fstats_half = '{"reduction": {"original_chars": 1000, "final_chars": 500}}'
    fstats_quarter = '{"reduction": {"original_chars": 1000, "final_chars": 750}}'
    fstats_full = '{"reduction": {"original_chars": 1000, "final_chars": 1000}}'
    rows = [
        (
            "m1",
            CONTENT_SENTINEL,
            TITLE_SENTINEL,
            '["project:vesma","agent:gcw","vesma:checkpoint"]',
            "active",
            None,
            "processed",
            "2026-12-03T10:00:00+00:00",
            "gcw",
            "vesma",
            fstats_half,
        ),
        (
            "m2",
            "x",
            "t2",
            '["project:vesma","agent:gcw","vesma:checkpoint"]',
            "active",
            None,
            "processed",
            "2026-12-03T10:01:00+00:00",
            "gcw",
            "vesma",
            fstats_quarter,
        ),
        (
            "m2b",
            "x2",
            "t2b",
            '["project:vesma","agent:gcw"]',
            "active",
            None,
            "processed",
            "2026-12-03T10:02:00+00:00",
            "gcw",
            "vesma",
            fstats_full,
        ),
        (
            "m3",
            "y",
            "t3",
            '["project:vesma","task:queue"]',
            "archived",
            None,
            "processed",
            "2026-12-04T10:06:00+00:00",
            "gcw",
            "vesma",
            None,
        ),
        (
            "old",
            "z",
            "t0",
            '["project:vesma"]',
            "active",
            None,
            "processed",
            "2026-11-01T00:00:00+00:00",
            "gcw",
            "vesma",
            None,
        ),
    ]
    con.executemany(
        "INSERT INTO memories (id, content, title, tags, status, workflow_status, pipeline_state,"
        " created_at, agent, project, filter_stats) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    con.execute("INSERT INTO ccr_cache (hash, size_bytes, retrieval_count) VALUES ('h1', 10, 0)")
    con.execute("INSERT INTO ccr_cache (hash, size_bytes, retrieval_count) VALUES ('h2', 20, 0)")
    con.execute("INSERT INTO ccr_cache (hash, size_bytes, retrieval_count) VALUES ('h3', 30, 2)")
    con.execute(
        "INSERT INTO memory_workflow_history (actor, from_status, to_status, created_at)"
        " VALUES ('owner', 'active', 'archived', '2026-12-05T00:00:00+00:00')"
    )
    con.commit()
    con.close()


class TestStoreAdapter:
    def test_ok_aggregates_and_backup_snapshot(self, win: Any, tmp_path: Path) -> None:
        db = tmp_path / "vesma.db"
        build_store_db(db)
        work = tmp_path / "work"
        work.mkdir()
        out = tea.adapter_store(win, work, str(tmp_path), allow_sudo=False)
        assert out["status"] == "ok"
        assert out["memories_total"] == 5
        assert out["memories_created_in_window"] == 4
        assert out["ccr_total"] == 3
        assert out["ccr_retrieved"] == 1
        assert out["ccr_ratio_pct"] == round(100.0 / 3, 2)
        # checkpoints of agent gcw: m1 at 10:00, m2 at 10:01 -> one 60s interval
        assert out["checkpoint_tagged_in_window"] == 2
        assert out["checkpoint_dup_intervals_under_2min"] == 1
        assert out["checkpoint_dup_intervals_total"] == 1
        # filter ratios 0.5 / 0.75 / 1.0 -> median 0.75 -> 25% median reduction
        assert out["filter_stats_n"] == 3
        assert out["filter_median_reduction_pct"] == 25.0
        tags = {row["tag"]: row["n"] for row in out["tag_histogram_top"]}
        assert tags["vesma:checkpoint"] == 2
        assert tags["task:queue"] == 1
        # backup-API behavior pin: a readable snapshot landed in the tmpdir
        snap = work / "snap-vesma.db"
        assert snap.exists()
        snap_con = sqlite3.connect(str(snap))
        try:
            assert snap_con.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 5
        finally:
            snap_con.close()

    def test_content_never_leaves_the_db(self, win: Any, tmp_path: Path) -> None:
        db = tmp_path / "vesma.db"
        build_store_db(db)
        out = tea.adapter_store(win, tmp_path, str(tmp_path), allow_sudo=False)
        flat = json.dumps(out, ensure_ascii=False)
        assert CONTENT_SENTINEL not in flat
        assert TITLE_SENTINEL not in flat

    def test_metadata_only_column_contract(self) -> None:
        banned = ("content", "title", "raw_content", "clean_content")
        cols = tea.STORE_MEMORY_COLUMNS
        assert not any(c in banned for c in cols)
        assert "filter_stats" in cols and "created_at" in cols and "tags" in cols

    def test_backup_api_pin_and_no_fs_copy(self) -> None:
        # contract (i): snapshots ride Connection.backup, never a filesystem copy
        source = SCRIPT.read_text(encoding="utf-8")
        assert ".backup(" in source
        assert not re.search(r"shutil\.(copy|copyfile|copy2)", source)
        assert "copyfile(" not in source

    def test_missing_store_unavailable(self, win: Any, tmp_path: Path) -> None:
        out = tea.adapter_store(win, tmp_path, str(tmp_path / "nope"), allow_sudo=False)
        assert out["status"] == "unavailable"


def build_graph_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE graph_audit (id INTEGER PRIMARY KEY, project TEXT, action TEXT,
            actor TEXT, session TEXT, reason TEXT, details TEXT, ts TEXT);
        CREATE TABLE graph_files (project TEXT, path TEXT, mtime REAL, size INTEGER,
            hash TEXT, parse_ok INTEGER, parse_error TEXT, indexed_at TEXT);
        CREATE TABLE graph_meta (key TEXT, value TEXT);
        CREATE TABLE project_nodes (id TEXT, project TEXT);
        CREATE TABLE project_edges (from_id TEXT, to_id TEXT, kind TEXT);
        """
    )
    con.execute(
        "INSERT INTO graph_audit (project, action, reason, ts) VALUES"
        " ('vesma', 'graph-read', NULL, '2026-12-03T00:00:00+00:00')"
    )
    con.execute(
        "INSERT INTO graph_audit (project, action, reason, ts) VALUES"
        " ('vesma', 'manual-register-refused', 'poisoned', '2026-12-03T01:00:00+00:00')"
    )
    con.execute(
        "INSERT INTO graph_files (project, path, indexed_at) VALUES"
        " ('vesma', 'src/a.py', '2026-12-06T00:00:00+00:00')"
    )
    con.execute("INSERT INTO graph_meta (key, value) VALUES ('poisoned:vesma', '[\"x\"]')")
    con.execute("INSERT INTO project_nodes (id, project) VALUES ('n1', 'vesma')")
    con.commit()
    con.close()


def build_empty_graph_db(path: Path) -> None:
    build_graph_db(path)
    con = sqlite3.connect(path)
    for table in ("graph_audit", "graph_files", "graph_meta", "project_nodes", "project_edges"):
        con.execute(f"DELETE FROM {table}")
    con.commit()
    con.close()


class TestGraphAdapter:
    def test_ok(self, win: Any, tmp_path: Path) -> None:
        db = tmp_path / "code_graph.db"
        build_graph_db(db)
        out = tea.adapter_graph(win, tmp_path, str(tmp_path), allow_sudo=False)
        assert out["status"] == "ok"
        assert out["audit_actions_window"] == {"graph-read": 1, "manual-register-refused": 1}
        assert out["refused_reasons_top"][0]["reason"] == "poisoned"
        assert out["poisoned_project_keys"] == 1
        assert out["nodes_total"] == 1
        fresh = {r["project"]: r for r in out["index_freshness"]}
        assert fresh["vesma"]["files"] == 1

    def test_empty(self, win: Any, tmp_path: Path) -> None:
        db = tmp_path / "code_graph.db"
        build_empty_graph_db(db)
        out = tea.adapter_graph(win, tmp_path, str(tmp_path), allow_sudo=False)
        assert out["status"] == "empty"

    def test_missing_unavailable(self, win: Any, tmp_path: Path) -> None:
        out = tea.adapter_graph(win, tmp_path, str(tmp_path / "nope"), allow_sudo=False)
        assert out["status"] == "unavailable"


# ── harness adapter ──────────────────────────────────────────────────────────

T0_MS = int(tea.parse_iso_utc("2026-12-02T00:00:00Z").timestamp() * 1000)


def part_json(
    call_id: str, tool: str, output: Any, start_ms: int, pstatus: str = "completed"
) -> str:
    return compact(
        {
            "type": "tool",
            "callID": call_id,
            "tool": f"mcp__plugin_vesma_vesma__{tool}",
            "state": {
                "callID": call_id,
                "status": pstatus,
                "output": output,
                "metadata": {"providerIsError": False},
                "time": {"start": start_ms, "end": start_ms + 100},
            },
        }
    )


def build_harness_db(path: Path, healthy: bool = False) -> None:
    """healthy=True gives every main session every gate call -> clean verdict."""
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT);
        CREATE TABLE model_usage (id TEXT PRIMARY KEY, session_id TEXT, started_at INTEGER);
        CREATE TABLE tool_usage (id TEXT PRIMARY KEY, session_id TEXT, tool_call_id TEXT,
            tool_name TEXT, status TEXT, started_at INTEGER, error_type TEXT);
        CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, data TEXT,
            time_created INTEGER);
        """
    )
    con.executemany(
        "INSERT INTO session (id, parent_id) VALUES (?, ?)",
        [("S1", None), ("S2", "S1"), ("S3", None)],
    )
    for sid in ("S1", "S2", "S3"):
        for i in range(5):  # >=5 model requests -> active sessions
            con.execute(
                "INSERT INTO model_usage (id, session_id, started_at) VALUES (?,?,?)",
                (f"mu-{sid}-{i}", sid, T0_MS + i),
            )
    calls = [
        # (call_id, session, tool, output, hstatus, error_type, start_offset_s)
        ("c1", "S1", "vesma_recall_context", "## Goals\n- keep going", "completed", None, 10),
        ("c2", "S1", "vesma_assemble_context", '{"blocks": [1, 2, 3]}', "completed", None, 20),
        (
            "c3",
            "S1",
            "vesma_assemble_context",
            '{"status": "error", "reason": "namespace mismatch"}',
            "completed",
            None,
            30,
        ),
        ("c4", "S1", "vesma_save_context", '{"status": "ok"}', "completed", None, 40),
        ("c5", "S3", "vesma_search", "[]", "completed", None, 50),
        ("c6", "S3", "vesma_search", '{"results": [1]}', "completed", None, 60),
        ("c7", "S1", "vesma_workflow", "refused by policy", "completed", None, 70),
        ("c8", "S1", "vesma_usage_report", "", "error", "timeout", 80),
        ("c9", "S2", "vesma_add", '{"status": "ok"}', "completed", None, 90),
        ("c10", "S1", "vesma_compress", '{"status": "ok"}', "completed", None, 100),
        ("c11", "S1", "vesma_retrieve", '{"status": "ok"}', "completed", None, 110),
        ("c12", "S1", "vesma_awareness", '{"conflict_hints": []}', "completed", None, 120),
    ]
    if healthy:
        calls += [
            ("h1", "S3", "vesma_recall_context", "## Goals\n- s3", "completed", None, 130),
            ("h2", "S3", "vesma_assemble_context", '{"blocks": [1]}', "completed", None, 140),
            ("h3", "S3", "vesma_save_context", '{"status": "ok"}', "completed", None, 150),
            ("h4", "S3", "vesma_usage_report", '{"status": "ok"}', "completed", None, 160),
            ("h5", "S3", "vesma_awareness", '{"conflict_hints": [1]}', "completed", None, 170),
            ("h6", "S1", "vesma_search", '{"results": [1]}', "completed", None, 180),
        ]
    for cid, sid, tool, outp, hst, etype, off in calls:
        name = f"mcp__plugin_vesma_vesma__{tool}"
        con.execute(
            "INSERT INTO tool_usage (id, session_id, tool_call_id, tool_name, status, started_at,"
            " error_type) VALUES (?,?,?,?,?,?,?)",
            (f"tu-{cid}", sid, cid, name, hst, T0_MS + off * 1000, etype),
        )
        con.execute(
            "INSERT INTO part (id, session_id, data, time_created) VALUES (?,?,?,?)",
            (f"p-{cid}", sid, part_json(cid, tool, outp, T0_MS + off * 1000), T0_MS + off * 1000),
        )
    # one call outside the window (older harness rows feed the blind-zone math)
    con.execute(
        "INSERT INTO tool_usage (id, session_id, tool_call_id, tool_name, status, started_at,"
        " error_type) VALUES ('tu-old', 'S1', 'cold', 'mcp__plugin_vesma_vesma__vesma_add',"
        " 'completed', ?, NULL)",
        (T0_MS - 36 * 3600 * 1000,),
    )
    con.commit()
    con.close()


class TestHarnessAdapter:
    def test_outcomes_tech_success_gates(self, win: Any, tmp_path: Path) -> None:
        db = tmp_path / "db.sqlite"
        build_harness_db(db)
        out = tea.adapter_harness(win, str(db))
        assert out["status"] == "ok"
        tools = out["tools"]
        # assemble: 2 calls, one error -> tech-success 50%
        assert tools["vesma_assemble_context"]["calls"] == 2
        assert tools["vesma_assemble_context"]["tech_success_pct"] == 50.0
        # usage_report: harness error -> tech-success 0
        assert tools["vesma_usage_report"]["outcomes"] == {"harness_error": 1}
        # awareness quiet is useful-ZERO (ADR-0056 s2) but not a failure
        assert tools["vesma_awareness"]["outcomes"] == {"quiet": 1}
        assert tools["vesma_awareness"]["tech_success_pct"] == 100.0
        assert tools["vesma_awareness"]["useful_pct"] == 0.0
        assert tools["vesma_awareness"]["quiet_pct"] == 100.0
        # search: 1 empty + 1 ok
        assert tools["vesma_search"]["outcomes"] == {"empty": 1, "ok": 1}
        assert out["calls_vesma_window"] == 12
        # gate adoption: main sessions S1 and S3 (S2 is a subagent)
        assert out["main_sessions_ge5_requests"] == 2
        gates = out["gate_adoption_pct"]
        assert gates["G1_recall"] == 50.0  # S1 only
        assert gates["G2_search"] == 50.0  # S3 only
        assert gates["G0b_usage_report"] == 50.0  # S1 called it (even as an error)
        assert out["gate_adoption_min_pct"] == 50.0
        # CCR from harness calls: 1 retrieve / 1 compress
        assert out["harness_compress_calls"] == 1
        assert out["harness_retrieve_calls"] == 1
        assert out["harness_ccr_ratio_pct"] == 100.0
        # blind zone: the oldest harness row predates the window start -> 0
        assert out["blind_zone_pct"] == 0.0

    def test_healthy_world_every_gate_called(self, win: Any, tmp_path: Path) -> None:
        db = tmp_path / "db.sqlite"
        build_harness_db(db, healthy=True)
        out = tea.adapter_harness(win, str(db))
        assert out["gate_adoption_min_pct"] == 100.0
        assert out["calls_vesma_window"] == 18

    def test_missing_db_unavailable(self, win: Any, tmp_path: Path) -> None:
        out = tea.adapter_harness(win, str(tmp_path / "nope.sqlite"))
        assert out["status"] == "unavailable"

    def _empty_schema(self, path: Path) -> None:
        con = sqlite3.connect(path)
        con.executescript(
            """
            CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT);
            CREATE TABLE model_usage (id TEXT PRIMARY KEY, session_id TEXT, started_at INTEGER);
            CREATE TABLE tool_usage (id TEXT PRIMARY KEY, session_id TEXT, tool_call_id TEXT,
                tool_name TEXT, status TEXT, started_at INTEGER, error_type TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, data TEXT,
                time_created INTEGER);
            """
        )
        con.commit()
        con.close()

    def test_empty_db_honest_zero(self, win: Any, tmp_path: Path) -> None:
        db = tmp_path / "db.sqlite"
        self._empty_schema(db)
        out = tea.adapter_harness(win, str(db))
        assert out["status"] == "empty"
        assert out["tools"] == {}
        assert out["blind_zone_pct"] is None

    def test_blind_zone_counts_late_recording(self, win: Any, tmp_path: Path) -> None:
        db = tmp_path / "db.sqlite"
        self._empty_schema(db)
        con = sqlite3.connect(db)
        # the only row is 3 days after the window start (window is 7 days)
        late = win.start_ms + 3 * 86400 * 1000
        con.execute(
            "INSERT INTO tool_usage (id, session_id, tool_call_id, tool_name, status, started_at,"
            " error_type) VALUES ('t', 'S', 'c', 'mcp__vesma__vesma_add', 'completed', ?, NULL)",
            (late,),
        )
        con.commit()
        con.close()
        out = tea.adapter_harness(win, str(db))
        assert out["blind_zone_pct"] == pytest.approx(100.0 * 3 / 7, abs=0.2)


# ── verdict thresholds ───────────────────────────────────────────────────────


def metrics_shell(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "sources": {
            "metrics": {"status": "ok", "detail": ""},
            "journal": {"status": "ok", "detail": ""},
            "store": {"status": "ok", "detail": ""},
            "graph": {"status": "ok", "detail": ""},
            "harness": {"status": "ok", "detail": ""},
        },
        "blind_zone_pct": 0.0,
        "tools": {},
        "gates": {"adoption_min_pct": 90.0},
        "ccr": {"ratio_pct": 5.0},
        "filter": {"median_reduction_pct": 10.0},
    }
    base.update(over)
    return base


class TestVerdict:
    def test_clean_is_zero(self) -> None:
        code, violations = tea.evaluate_verdict(metrics_shell())
        assert (code, violations) == (tea.EXIT_CLEAN, [])

    def test_unavailable_source_is_two(self) -> None:
        m = metrics_shell(sources={"harness": {"status": "unavailable", "detail": "missing"}})
        code, violations = tea.evaluate_verdict(m)
        assert code == tea.EXIT_SOURCE
        assert "harness" in violations[0]

    def test_blind_zone_over_quarter_is_two(self) -> None:
        code, _ = tea.evaluate_verdict(metrics_shell(blind_zone_pct=30.0))
        assert code == tea.EXIT_SOURCE

    def test_low_tech_success_with_volume_is_one(self) -> None:
        m = metrics_shell(
            tools={"vesma_assemble_context": {"calls": 193, "tech_success_pct": 56.5}}
        )
        code, violations = tea.evaluate_verdict(m)
        assert code == tea.EXIT_THRESHOLD
        assert "vesma_assemble_context" in violations[0]

    def test_low_tech_success_small_n_ignored(self) -> None:
        m_big = metrics_shell(tools={"vesma_code": {"calls": 26, "tech_success_pct": 65.4}})
        assert tea.evaluate_verdict(m_big)[0] == tea.EXIT_THRESHOLD
        m_small = metrics_shell(tools={"vesma_code": {"calls": 9, "tech_success_pct": 10.0}})
        assert tea.evaluate_verdict(m_small) == (tea.EXIT_CLEAN, [])

    def test_gate_adoption_threshold(self) -> None:
        m = metrics_shell(gates={"adoption_min_pct": 45.5})
        code, violations = tea.evaluate_verdict(m)
        assert code == tea.EXIT_THRESHOLD
        assert "gate adoption" in violations[0]

    def test_ccr_threshold(self) -> None:
        m = metrics_shell(ccr={"ratio_pct": 0.04})
        code, violations = tea.evaluate_verdict(m)
        assert code == tea.EXIT_THRESHOLD
        assert "CCR" in violations[0]

    def test_filter_threshold(self) -> None:
        m = metrics_shell(filter={"median_reduction_pct": 0.0})
        code, violations = tea.evaluate_verdict(m)
        assert code == tea.EXIT_THRESHOLD
        assert "filter" in violations[0]


# ── baseline: format, tolerance, loud drift ──────────────────────────────────


def baseline_doc(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": tea.METRICS_SCHEMA,
        "generated_at_utc": "2026-12-14T00:08:52Z",
        "window": {
            "days": 21,
            "start_utc": "2026-11-23T00:08:52Z",
            "end_utc": "2026-12-14T00:08:52Z",
        },
        "tools": {
            "vesma_add": {"calls": 100, "tech_success_pct": 90.0, "useful_pct": 90.0},
            "vesma_align_prefix": {"calls": 0, "tech_success_pct": None, "useful_pct": None},
        },
        "window_metrics": {
            "tools_total": 42,
            "tools_called": 26,
            "tools_never_called": 16,
            "calls_total": 2822,
            "calls_errors": 355,
            "gate_adoption_min_pct": 82.0,
            "ccr_ratio_pct": 0.04,
            "filter_median_reduction_pct": 0.0,
        },
    }
    doc.update(over)
    return doc


class TestBaseline:
    def _fresh(
        self, tools: dict[str, Any], wm_extra: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        fresh: dict[str, Any] = {
            "tools": tools,
            "window_metrics": {
                "tools_total": None,
                "tools_never_called": None,
                "tools_called": 26,
                "calls_total": 2800,
                "calls_errors": 350,
                "gate_adoption_min_pct": 83.0,
                "ccr_ratio_pct": 0.5,
                "filter_median_reduction_pct": 1.0,
            },
        }
        if wm_extra:
            fresh["window_metrics"].update(wm_extra)
        return fresh

    def test_in_tolerance_is_clean(self) -> None:
        base = baseline_doc()
        fresh = self._fresh(
            {
                "vesma_add": {"calls": 120, "tech_success_pct": 92.0, "useful_pct": 88.0},
                "vesma_align_prefix": {"calls": 0, "tech_success_pct": None, "useful_pct": None},
            }
        )
        code, rows = tea.compare_baseline(base, fresh)
        assert code == tea.EXIT_CLEAN
        assert all(r.get("in_tolerance", True) for r in rows)

    def test_out_of_tolerance_is_one(self) -> None:
        base = baseline_doc()
        fresh = self._fresh(
            {
                "vesma_add": {"calls": 400, "tech_success_pct": 60.0, "useful_pct": 60.0},
                "vesma_align_prefix": {"calls": 0, "tech_success_pct": None, "useful_pct": None},
            }
        )
        code, rows = tea.compare_baseline(base, fresh)
        assert code == tea.EXIT_THRESHOLD
        bad = [r for r in rows if r.get("in_tolerance") is False]
        assert {r["metric"] for r in bad} == {"calls", "tech_success_pct", "useful_pct"}

    def test_never_called_must_stay_zero(self) -> None:
        base = baseline_doc()
        fresh = self._fresh(
            {
                "vesma_add": {"calls": 100, "tech_success_pct": 90.0, "useful_pct": 90.0},
                "vesma_align_prefix": {"calls": 5, "tech_success_pct": 100.0, "useful_pct": 100.0},
            }
        )
        code, rows = tea.compare_baseline(base, fresh)
        assert code == tea.EXIT_THRESHOLD
        assert any(r["tool"] == "vesma_align_prefix" and r["metric"] == "calls" for r in rows)

    def test_new_tool_is_informational(self) -> None:
        base = baseline_doc()
        fresh = self._fresh(
            {
                "vesma_add": {"calls": 100, "tech_success_pct": 90.0, "useful_pct": 90.0},
                "vesma_align_prefix": {"calls": 0, "tech_success_pct": None, "useful_pct": None},
                "vesma_brand_new": {"calls": 7, "tech_success_pct": 100.0, "useful_pct": 100.0},
            }
        )
        code, rows = tea.compare_baseline(base, fresh)
        assert code == tea.EXIT_CLEAN
        assert any(r.get("note") and "vesma_brand_new" in r["tool"] for r in rows)

    def test_pct_band_is_five_points(self) -> None:
        base = baseline_doc()
        fresh = self._fresh(
            {"vesma_add": {"calls": 100, "tech_success_pct": 84.6, "useful_pct": 90.0}}
        )
        # 84.6 vs 90.0 = 5.4 points -> out
        assert tea.compare_baseline(base, fresh)[0] == tea.EXIT_THRESHOLD
        fresh2 = self._fresh(
            {"vesma_add": {"calls": 100, "tech_success_pct": 85.1, "useful_pct": 90.0}}
        )
        # 4.9 points -> in
        assert tea.compare_baseline(base, fresh2)[0] == tea.EXIT_CLEAN

    def test_tools_total_drift_is_exact_fail(self) -> None:
        wm = dict(baseline_doc()["window_metrics"], tools_total=43)
        base = baseline_doc(window_metrics=wm)
        fresh = self._fresh({}, wm_extra={"tools_total": 42})
        code, rows = tea.compare_baseline(base, fresh)
        assert code == tea.EXIT_THRESHOLD
        assert any(r["metric"] == "tools_total" for r in rows)

    def test_unmeasurable_inventory_keys_are_skipped(self) -> None:
        # a fresh telemetry-only run has tools_total=None -> no false alarm
        base = baseline_doc()
        fresh = self._fresh(
            {"vesma_add": {"calls": 100, "tech_success_pct": 90.0, "useful_pct": 90.0}}
        )
        assert fresh["window_metrics"]["tools_total"] is None
        code, _ = tea.compare_baseline(base, fresh)
        assert code == tea.EXIT_CLEAN

    def _write(self, tmp_path: Path, doc: dict[str, Any]) -> Path:
        p = tmp_path / "baseline.json"
        p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return p

    def test_format_drift_loud(self, tmp_path: Path) -> None:
        doc = baseline_doc()
        del doc["window_metrics"]["calls_errors"]
        doc["tools"]["vesma_add"] = {"calls": 100}  # missing pct keys
        p = self._write(tmp_path, doc)
        with pytest.raises(SystemExit) as exc:
            tea.load_baseline(p)
        assert exc.value.code == tea.EXIT_SOURCE

    def test_schema_drift_loud(self, tmp_path: Path) -> None:
        p = self._write(tmp_path, baseline_doc(schema="some-other/3"))
        with pytest.raises(SystemExit) as exc:
            tea.load_baseline(p)
        assert exc.value.code == tea.EXIT_SOURCE

    def test_unreadable_loud(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit) as exc:
            tea.load_baseline(tmp_path / "absent.json")
        assert exc.value.code == tea.EXIT_SOURCE

    def test_repo_archive_is_baseline_readable(self) -> None:
        # the committed 2026-12-14 baseline must stay loadable forever
        archive = REPO / "docs" / "project" / "audit" / "tools-audit-2026-12-14" / "metrics.json"
        if not archive.exists():  # archive lands in the same commit; guard the pin anyway
            pytest.fail("committed baseline archive metrics.json is missing")
        doc = tea.load_baseline(archive)
        assert doc["window"]["days"] == 21
        assert len(doc["tools"]) == 42


# ── CLI end-to-end on fixtures ───────────────────────────────────────────────


def make_world(tmp_path: Path, healthy: bool) -> dict[str, Path]:
    data = tmp_path / "data"
    data.mkdir(parents=True)
    build_metrics_db(data / "metrics.sqlite")
    build_store_db(data / "vesma.db")
    build_graph_db(data / "code_graph.db")
    harness = tmp_path / "harness.sqlite"
    build_harness_db(harness, healthy=healthy)
    return {"data": data, "harness": harness, "tmp": tmp_path}


@pytest.fixture
def fixture_world(tmp_path: Path) -> dict[str, Path]:
    return make_world(tmp_path / "w", healthy=False)


@pytest.fixture
def healthy_world(tmp_path: Path) -> dict[str, Path]:
    return make_world(tmp_path / "wh", healthy=True)


class TestCli:
    def test_json_and_clean_verdict(
        self, healthy_world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_for(healthy_world["tmp"], monkeypatch, healthy_world["data"], healthy_world["harness"])
        out = healthy_world["tmp"] / "m.json"
        code = cli_exit(
            "--window", "7", "--window-end", "2026-12-08", "--json", str(out), "--verdict"
        )
        assert code == tea.EXIT_CLEAN
        doc = json.loads(out.read_text(encoding="utf-8"))
        assert doc["schema"] == tea.METRICS_SCHEMA
        assert doc["window"]["days"] == 7.0
        assert doc["sources"]["harness"]["status"] == "ok"
        assert doc["sources"]["journal"]["status"] == "ok"
        assert doc["tools"]["vesma_assemble_context"]["calls"] == 3
        assert doc["window_metrics"]["calls_total"] == 18
        assert doc["gates"]["adoption_min_pct"] == 100.0

    def test_verdict_exit_one_on_ccr_breach(
        self, healthy_world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # a store with a one-sided CCR must trip the CCR threshold
        data = healthy_world["data"]
        con = sqlite3.connect(data / "vesma.db")
        con.execute("DELETE FROM ccr_cache WHERE retrieval_count > 0")
        con.commit()
        con.close()
        env_for(healthy_world["tmp"], monkeypatch, data, healthy_world["harness"])
        assert (
            cli_exit("--window", "7", "--window-end", "2026-12-08", "--verdict")
            == tea.EXIT_THRESHOLD
        )

    def test_baseline_match_exit_zero(
        self, healthy_world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_for(healthy_world["tmp"], monkeypatch, healthy_world["data"], healthy_world["harness"])
        fresh_json = healthy_world["tmp"] / "fresh.json"
        cli_exit("--window", "7", "--window-end", "2026-12-08", "--json", str(fresh_json))
        # the fresh dump IS a valid baseline input (single-schema contract)
        code = cli_exit(
            "--window", "7", "--window-end", "2026-12-08", "--baseline", str(fresh_json)
        )
        assert code == tea.EXIT_CLEAN

    def test_baseline_drift_exit_one(
        self, healthy_world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_for(healthy_world["tmp"], monkeypatch, healthy_world["data"], healthy_world["harness"])
        stale = healthy_world["tmp"] / "stale.json"
        stale.write_text(json.dumps(baseline_doc(), ensure_ascii=False), encoding="utf-8")
        code = cli_exit("--window", "7", "--window-end", "2026-12-08", "--baseline", str(stale))
        assert code == tea.EXIT_THRESHOLD

    def test_unavailable_sources_verdict_exit_two(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_for(tmp_path, monkeypatch, tmp_path / "void", tmp_path / "void.sqlite")
        code = cli_exit("--window", "7", "--window-end", "2026-12-08", "--verdict")
        assert code == tea.EXIT_SOURCE

    def test_baseline_with_dead_harness_exit_two(
        self, fixture_world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_for(
            fixture_world["tmp"], monkeypatch, fixture_world["data"], Path("/nonexistent/db.sqlite")
        )
        code = cli_exit(
            "--window", "7", "--window-end", "2026-12-08", "--baseline", "whatever.json"
        )
        assert code == tea.EXIT_SOURCE

    def test_metrics_only_mode_is_zero_with_partial_sources(
        self, fixture_world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_for(fixture_world["tmp"], monkeypatch, fixture_world["data"], fixture_world["harness"])
        assert cli_exit("--window", "7", "--window-end", "2026-12-08") == tea.EXIT_CLEAN
