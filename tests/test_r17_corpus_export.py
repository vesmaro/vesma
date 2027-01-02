"""Tests for the offline VESMA-R17.0/R17.1 pair-corpus JSONL exporter.

All tests run against isolated fixture sidecar databases in ``tmp_path`` — the
live Vesma store is never touched. Pins:
  - exact 23-key row shape matching ``vesma.metrics.pairs.pair_rows``;
  - privacy by structure (raw query text never enters JSONL or summaries;
    malformed digests fail closed to NO-DATA without echoing the value);
  - strict read-only behavior (``mode=ro`` + ``PRAGMA query_only = ON``,
    DB bytes untouched, missing DB / ``.hkey`` never created);
  - loud NO-DATA degradation (exit code 2, stderr banner, output file untouched).
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from vesma.metrics.schema import RETENTION_DAYS, SIDECAR_FILENAME
from vesma.metrics.sink import MetricsStore

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "r17_corpus_export.py"

_SPEC = importlib.util.spec_from_file_location("r17_corpus_export", SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
r17_export: Any = importlib.util.module_from_spec(_SPEC)
sys.modules["r17_corpus_export"] = r17_export
_SPEC.loader.exec_module(r17_export)

KEY = b"k" * 32
RAW_QUERY = "sentinel_secret_query_token_alpha beta gamma"


def _assemble_payload(
    *,
    session: str = "sess-r17-export",
    project: str = "demo",
    query: str | None = RAW_QUERY,
    n_blocks: int = 2,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "recall": {"query_source": "explicit" if query else "derived", "candidates": 4},
        "scan": {"blocks_refused": 0},
    }
    if query is not None:
        stats["recall"]["query"] = query
    blocks = [
        {
            "memory_id": f"mem-{i}",
            "content_type": "note",
            "score": 0.5 + i * 0.1,
            "tokens": 32 + i,
            "redactions": 0,
            "ccr_expanded": False,
            "ccr_hashes": [],
        }
        for i in range(n_blocks)
    ]
    return {
        "session": session,
        "project": project,
        "agent": "zcode",
        "mode": "sync",
        "text": "assembled context body",
        "tokens": {"budget": 2048, "estimated": 80},
        "blocks": blocks,
        "stats": stats,
    }


def _seed_mixed_store(base_dir: Path) -> tuple[Path, int, int, int]:
    """Create a sidecar with keyed-closed, keyed-unclosed, and legacy-closed rows."""
    base_dir.mkdir(parents=True, exist_ok=True)
    db_path = base_dir / SIDECAR_FILENAME

    legacy = MetricsStore(db_path, hmac_key=b"")
    try:
        legacy_id = legacy.record_assemble(
            _assemble_payload(session="sess-legacy", project="legacy-proj", n_blocks=1)
        )
        assert legacy_id is not None
    finally:
        legacy.close()

    keyed = MetricsStore(db_path, hmac_key=KEY)
    try:
        assert keyed.record_usage(legacy_id, block_ids_touched=[f"{legacy_id}:0"]) is not None
        closed_id = keyed.record_assemble(
            _assemble_payload(session="sess-keyed", project="demo", n_blocks=2)
        )
        assert closed_id is not None
        assert (
            keyed.record_usage(closed_id, block_ids_touched=[f"{closed_id}:0", "999:7"]) is not None
        )
        unclosed_id = keyed.record_assemble(
            _assemble_payload(
                session="sess-unclosed",
                project="demo",
                query="unclosed_sentinel_query",
                n_blocks=1,
            )
        )
        assert unclosed_id is not None
    finally:
        keyed.close()

    return db_path, legacy_id, closed_id, unclosed_id


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    rc = r17_export.main(argv, stdout=stdout, stderr=stderr)
    return int(rc), stdout.getvalue(), stderr.getvalue()


class TestRowShapeAndJsonlExport:
    def test_exact_row_shape_and_privacy_by_structure(self, tmp_path: Path) -> None:
        db_path, _legacy_id, _closed_id, _unclosed_id = _seed_mixed_store(tmp_path / "store")
        out_path = tmp_path / "out" / "corpus.jsonl"

        rc, stdout, stderr = _run_cli(["--db", str(db_path), "-o", str(out_path)])
        assert rc == r17_export.EXIT_OK
        assert stderr == ""

        summary = json.loads(stdout)
        assert summary["status"] == "OK"
        assert summary["exported_rows"] == 4
        assert summary["with_query_identity"] == 3
        assert summary["without_query_identity"] == 1
        assert summary["filtered_out_rows"] == 0
        assert summary["retention_days"] == RETENTION_DAYS["assemble_metrics"]
        assert summary["truncated"] is False
        assert summary["by_pair_class"] == {
            "touched": 2,
            "assembled-not-touched": 1,
            "unclosed": 1,
        }
        assert summary["counts"]["phantom_touched"] == 1
        assert summary["counts"]["pairs"] == 4

        raw_text = out_path.read_text(encoding="utf-8")
        lines = raw_text.splitlines()
        assert len(lines) == 4

        rows = [json.loads(line) for line in lines]
        for row in rows:
            assert set(row.keys()) == r17_export.EXPECTED_ROW_KEYS
            assert "query" not in row
            assert row["retention_days"] == RETENTION_DAYS["assemble_metrics"]

        keyed_rows = [r for r in rows if r["query_fingerprint"] is not None]
        assert len(keyed_rows) == 3
        for row in keyed_rows:
            assert r17_export._DIGEST_RE.fullmatch(row["query_fingerprint"])
            assert isinstance(row["query_term_fingerprints"], list)
            assert all(r17_export._DIGEST_RE.fullmatch(d) for d in row["query_term_fingerprints"])
            assert isinstance(row["query_terms"], int) and row["query_terms"] >= 1

        legacy_rows = [r for r in rows if r["query_fingerprint"] is None]
        assert len(legacy_rows) == 1
        assert legacy_rows[0]["project"] == "legacy-proj"
        assert legacy_rows[0]["query_term_fingerprints"] == []
        assert legacy_rows[0]["query_terms"] is None

        # Raw query tokens never appear in JSONL or summary output.
        forbidden_tokens = (
            "sentinel_secret_query_token_alpha",
            "beta",
            "gamma",
            "unclosed_sentinel",
        )
        for forbidden in forbidden_tokens:
            assert forbidden not in raw_text
            assert forbidden not in stdout
            assert forbidden not in stderr

    def test_deterministic_jsonl_bytes(self, tmp_path: Path) -> None:
        db_path, *_ = _seed_mixed_store(tmp_path / "store")
        out_a = tmp_path / "a.jsonl"
        out_b = tmp_path / "b.jsonl"

        rc_a, _, _ = _run_cli(["--db", str(db_path), "-o", str(out_a)])
        rc_b, _, _ = _run_cli(["--db", str(db_path), "-o", str(out_b)])
        assert rc_a == r17_export.EXIT_OK
        assert rc_b == r17_export.EXIT_OK
        assert out_a.read_bytes() == out_b.read_bytes()


class TestFiltersAndIdentityGate:
    def test_project_session_closed_only_and_pair_class_filters(self, tmp_path: Path) -> None:
        db_path, *_ = _seed_mixed_store(tmp_path / "store")

        out_proj = tmp_path / "proj.jsonl"
        rc, stdout, _ = _run_cli(["--db", str(db_path), "-o", str(out_proj), "--project", "demo"])
        assert rc == r17_export.EXIT_OK
        assert json.loads(stdout)["exported_rows"] == 3
        assert all(
            json.loads(line)["project"] == "demo"
            for line in out_proj.read_text(encoding="utf-8").splitlines()
        )

        out_sess = tmp_path / "sess.jsonl"
        rc, stdout, _ = _run_cli(
            ["--db", str(db_path), "-o", str(out_sess), "--session", "sess-keyed"]
        )
        assert rc == r17_export.EXIT_OK
        assert json.loads(stdout)["exported_rows"] == 2

        out_closed = tmp_path / "closed.jsonl"
        rc, stdout, _ = _run_cli(["--db", str(db_path), "-o", str(out_closed), "--closed-only"])
        assert rc == r17_export.EXIT_OK
        summary_closed = json.loads(stdout)
        assert summary_closed["exported_rows"] == 3
        assert summary_closed["filtered_out_rows"] == 1
        assert summary_closed["by_pair_class"]["unclosed"] == 0

        out_touched = tmp_path / "touched.jsonl"
        rc, stdout, _ = _run_cli(
            [
                "--db",
                str(db_path),
                "-o",
                str(out_touched),
                "--pair-class",
                "touched",
            ]
        )
        assert rc == r17_export.EXIT_OK
        assert json.loads(stdout)["exported_rows"] == 2
        assert all(
            json.loads(line)["pair_class"] == "touched"
            for line in out_touched.read_text(encoding="utf-8").splitlines()
        )

    def test_require_identity_degrades_loudly_on_legacy_only_store(self, tmp_path: Path) -> None:
        db_path = tmp_path / "legacy" / SIDECAR_FILENAME
        db_path.parent.mkdir(parents=True, exist_ok=True)
        legacy = MetricsStore(db_path, hmac_key=b"")
        try:
            mid = legacy.record_assemble(_assemble_payload(n_blocks=1))
            assert mid is not None
            assert legacy.record_usage(mid, block_ids_touched=[f"{mid}:0"]) is not None
        finally:
            legacy.close()

        out_path = tmp_path / "identity.jsonl"
        rc, stdout, stderr = _run_cli(
            ["--db", str(db_path), "-o", str(out_path), "--require-identity"]
        )
        assert rc == r17_export.EXIT_NO_DATA
        assert stderr.startswith("NO-DATA:")
        summary = json.loads(stdout)
        assert summary["status"] == "NO-DATA"
        assert summary["exported_rows"] == 0
        assert summary["filtered_out_rows"] == 1
        assert any("query_fingerprint" in r for r in summary["reasons"])
        assert not out_path.exists()


class TestNoDataAndReadOnlyContracts:
    def test_empty_store_loud_no_data(self, tmp_path: Path) -> None:
        db_path = tmp_path / SIDECAR_FILENAME
        store = MetricsStore(db_path, hmac_key=KEY)
        store.close()

        out_path = tmp_path / "empty.jsonl"
        rc, stdout, stderr = _run_cli(["--db", str(db_path), "-o", str(out_path)])
        assert rc == r17_export.EXIT_NO_DATA
        assert stderr.startswith("NO-DATA:")
        assert json.loads(stdout)["status"] == "NO-DATA"
        assert not out_path.exists()

    def test_missing_db_does_not_create_db_hkey_or_output(self, tmp_path: Path) -> None:
        missing_dir = tmp_path / "does_not_exist"
        missing_db = missing_dir / SIDECAR_FILENAME
        out_path = tmp_path / "out.jsonl"

        rc, stdout, stderr = _run_cli(["--db", str(missing_db), "-o", str(out_path)])
        assert rc == r17_export.EXIT_NO_DATA
        assert stderr.startswith("NO-DATA:")
        assert json.loads(stdout)["status"] == "NO-DATA"
        assert not missing_dir.exists()
        assert not missing_db.exists()
        assert not (missing_dir / f"{SIDECAR_FILENAME}.hkey").exists()
        assert not out_path.exists()

    def test_corrupt_db_degrades_loudly_without_writing_output(self, tmp_path: Path) -> None:
        corrupt_db = tmp_path / SIDECAR_FILENAME
        corrupt_db.write_bytes(b"definitely not a sqlite database file")
        out_path = tmp_path / "out.jsonl"

        rc, stdout, stderr = _run_cli(["--db", str(corrupt_db), "-o", str(out_path)])
        assert rc == r17_export.EXIT_NO_DATA
        assert stderr.startswith("NO-DATA:")
        assert json.loads(stdout)["status"] == "NO-DATA"
        assert not out_path.exists()

    def test_filter_zero_match_does_not_clobber_existing_output(self, tmp_path: Path) -> None:
        db_path, *_ = _seed_mixed_store(tmp_path / "store")
        out_path = tmp_path / "existing.jsonl"
        sentinel_content = '{"keep":"intact"}\n'
        out_path.write_text(sentinel_content, encoding="utf-8")

        rc, stdout, stderr = _run_cli(
            ["--db", str(db_path), "-o", str(out_path), "--project", "nonexistent-project"]
        )
        assert rc == r17_export.EXIT_NO_DATA
        assert stderr.startswith("NO-DATA:")
        assert json.loads(stdout)["status"] == "NO-DATA"
        assert out_path.read_text(encoding="utf-8") == sentinel_content

    def test_invalid_limit_returns_exit_error(self, tmp_path: Path) -> None:
        db_path, *_ = _seed_mixed_store(tmp_path / "store")
        out_path = tmp_path / "out.jsonl"

        for bad_limit in ("0", "-5", "10001"):
            rc, stdout, stderr = _run_cli(
                ["--db", str(db_path), "-o", str(out_path), "--limit", bad_limit]
            )
            assert rc == r17_export.EXIT_ERROR
            assert stderr.startswith("ERROR:")
            assert json.loads(stdout)["status"] == "ERROR"
            assert not out_path.exists()

    def test_read_only_never_mutates_db_or_creates_hkey(self, tmp_path: Path) -> None:
        db_path, *_ = _seed_mixed_store(tmp_path / "store")
        hkey_path = db_path.parent / f"{db_path.name}.hkey"
        if hkey_path.exists():
            hkey_path.unlink()
        assert not hkey_path.exists()

        before_bytes = hashlib.sha256(db_path.read_bytes()).hexdigest()
        before_mtime_ns = db_path.stat().st_mtime_ns

        out_path = tmp_path / "export" / "corpus.jsonl"
        rc, stdout, stderr = _run_cli(["--db", str(db_path), "-o", str(out_path)])
        assert rc == r17_export.EXIT_OK
        assert stderr == ""
        assert json.loads(stdout)["exported_rows"] == 4

        # Sidecar bytes, mtime, and absence of .hkey are strictly preserved.
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_bytes
        assert db_path.stat().st_mtime_ns == before_mtime_ns
        assert not hkey_path.exists()

        # Row counts across all pair-corpus tables are strictly unchanged.
        check_conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            assert check_conn.execute("SELECT COUNT(*) FROM assemble_metrics").fetchone()[0] == 3
            assert check_conn.execute("SELECT COUNT(*) FROM injection_blocks").fetchone()[0] == 4
            assert check_conn.execute("SELECT COUNT(*) FROM usage_reports").fetchone()[0] == 2
        finally:
            check_conn.close()

        # Adapter enforces SQLite URI mode=ro + PRAGMA query_only=ON.
        with r17_export._ReadOnlySidecar(db_path) as sidecar:
            conn = sidecar._conn()
            assert conn is not None
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
            with pytest.raises(sqlite3.OperationalError):
                conn.execute(
                    "INSERT INTO usage_reports (metrics_id, block_ids_touched_json) "
                    "VALUES (1, '[]')"
                )

        # Active-WAL store (production posture): directory entries stay byte-for-byte identical.
        live_dir = tmp_path / "live_wal"
        live_dir.mkdir(parents=True, exist_ok=True)
        live_db = live_dir / SIDECAR_FILENAME
        live_store = MetricsStore(live_db, hmac_key=KEY)
        try:
            mid = live_store.record_assemble(_assemble_payload(n_blocks=1))
            assert mid is not None
            assert live_store.record_usage(mid, block_ids_touched=[f"{mid}:0"]) is not None
            wal_before_bytes = hashlib.sha256(live_db.read_bytes()).hexdigest()
            wal_before_mtime = live_db.stat().st_mtime_ns
            wal_before_entries = sorted(p.name for p in live_dir.iterdir())

            live_out = tmp_path / "live_out.jsonl"
            rc_live, out_live, err_live = _run_cli(["--db", str(live_db), "-o", str(live_out)])
            assert rc_live == r17_export.EXIT_OK
            assert err_live == ""
            assert json.loads(out_live)["exported_rows"] == 1
            assert hashlib.sha256(live_db.read_bytes()).hexdigest() == wal_before_bytes
            assert live_db.stat().st_mtime_ns == wal_before_mtime
            assert sorted(p.name for p in live_dir.iterdir()) == wal_before_entries
        finally:
            live_store.close()


class TestPrivacyDefenseInDepth:
    def test_unexpected_raw_query_key_stripped_structurally(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path, *_ = _seed_mixed_store(tmp_path / "store")
        real_pair_rows = r17_export.pair_rows

        def _poisoned_extra_key(*args: Any, **kwargs: Any) -> dict[str, Any]:
            res = real_pair_rows(*args, **kwargs)
            res["rows"][0]["query"] = "LEAK_ME_NOT_RAW_QUERY"
            res["rows"][0]["recall.query"] = "LEAK_ME_NOT_RECALL_QUERY"
            return res

        monkeypatch.setattr(r17_export, "pair_rows", _poisoned_extra_key)
        out_path = tmp_path / "sanitized.jsonl"
        rc, stdout, _stderr = _run_cli(["--db", str(db_path), "-o", str(out_path)])
        assert rc == r17_export.EXIT_OK
        raw_jsonl = out_path.read_text(encoding="utf-8")
        assert "LEAK_ME_NOT_RAW_QUERY" not in raw_jsonl
        assert "LEAK_ME_NOT_RECALL_QUERY" not in raw_jsonl
        assert "LEAK_ME_NOT_RAW_QUERY" not in stdout
        assert "LEAK_ME_NOT_RAW_QUERY" not in _stderr
        for line in raw_jsonl.splitlines():
            assert set(json.loads(line).keys()) == r17_export.EXPECTED_ROW_KEYS

    def test_malformed_digest_fails_closed_without_echoing_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path, *_ = _seed_mixed_store(tmp_path / "store")
        real_pair_rows = r17_export.pair_rows

        def _poisoned_digest(*args: Any, **kwargs: Any) -> dict[str, Any]:
            res = real_pair_rows(*args, **kwargs)
            res["rows"][0]["query_fingerprint"] = "RAW_SECRET_LEAK_VALUE_NOT_HEX"
            return res

        monkeypatch.setattr(r17_export, "pair_rows", _poisoned_digest)
        out_path = tmp_path / "should_not_exist.jsonl"
        rc, stdout, stderr = _run_cli(["--db", str(db_path), "-o", str(out_path)])
        assert rc == r17_export.EXIT_NO_DATA
        assert stderr.startswith("NO-DATA:")
        assert json.loads(stdout)["status"] == "NO-DATA"
        assert not out_path.exists()
        assert "RAW_SECRET_LEAK_VALUE_NOT_HEX" not in stdout
        assert "RAW_SECRET_LEAK_VALUE_NOT_HEX" not in stderr
