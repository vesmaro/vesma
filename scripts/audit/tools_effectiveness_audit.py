#!/usr/bin/env python3
"""Tools-effectiveness audit for vesma (ArchCom 149def1f, slice W5; ADR-0056).

Read-only audit over four data sources, per the ratified methodology:

  1. metrics   - server telemetry (metrics.sqlite: verb_metrics, assemble_metrics,
                 usage_reports, awareness/codemode/turn_usage signals).
  2. journal   - journald units vesma.service + vesma-mcp-injector.service.
  3. store     - vesma.db snapshot: record counts/statuses, checkpoint-tag
                 intervals, filter-stats reduction median, CCR cache counters,
                 tag histogram (task:/board:), workflow transitions.
  4. graph     - code_graph.db snapshot: audit log actions, index freshness,
                 poisoned-file count (from graph_meta keys only).
  5. harness   - zcode harness db (tool_usage + part): per-call outcomes ->
                 tech-success per tool, gate adoption per session, blind zone.

Three hard contracts (ADR-0056 §"three tool contracts"):

  (i)   Snapshots ONLY via sqlite3 ``Connection.backup()`` into temp files.
        A filesystem copy (shutil/cp) of a live sqlite file is forbidden and
        pinned by tests. The sudo fallback (when the canonical /var/lib/vesma
        is not readable by this uid) runs a backup-API snippet on the host via
        ``distrobox-host-exec sudo -n -u vesma`` - it never writes to the
        canonical store, only produces a readable temp snapshot.

  (ii)  CR-055 secrets: the report/JSON carry aggregates, counters and id
        forms only. The store adapter reads ONLY metadata columns (id, status,
        workflow_status, pipeline_state, created_at, tags, agent, project,
        filter_stats) - never content/title/raw_content/clean_content; this is
        pinned by tests on a fixture db with a sentinel in the content column.
        Every string that leaves the process passes mask_text() (bearer /
        uuid / long-hex / token=key masking, the jagg.py mask class). The
        harness adapter classifies call outputs transiently in memory (that is
        the audit methodology) and emits only counters; error_message is never
        selected, error signatures are digit-collapsed and masked.

  (iii) Honest zero: every source reports ok / empty / unavailable. An empty
        source is ok-with-zero and marked "empty"; an unavailable source makes
        --verdict exit 2. Blind zone (harness recorded later than the window
        start) over 25% of the window also exits 2 (ADR-0056 §3).

Exit codes: 0 clean, 1 threshold violated, 2 a source unavailable / blind zone
/ baseline format broken. Threshold constants below are duplicated in
ADR-0056 §4; a divergence between the two is a defect.

Env overrides (for tests and for running from a context without canon access;
defaults are the canonical paths):
  VESMA_AUDIT_DATA_DIR      canon data dir (default /var/lib/vesma)
  VESMA_AUDIT_HARNESS_DB    zcode harness db path
  VESMA_AUDIT_JOURNALCTL    journalctl binary (default "journalctl")
  VESMA_AUDIT_SUDO_DISABLE  "1" disables the sudo snapshot fallback
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any, NamedTuple

# ── Contract constants (duplicated in ADR-0056 §4 - keep in sync) ────────────
TECH_SUCCESS_MIN_PCT = 85.0
TECH_SUCCESS_MIN_N = 20
GATE_ADOPTION_MIN_PCT = 80.0
CCR_RETRIEVAL_MIN_PCT = 2.0
FILTER_REDUCTION_MIN_PCT = 5.0
BLIND_ZONE_MAX_PCT = 25.0
BASELINE_TOLERANCE_PCT_ABS = 5.0
BASELINE_TOLERANCE_COUNT_FACTOR = 1.5

EXIT_CLEAN = 0
EXIT_THRESHOLD = 1
EXIT_SOURCE = 2

DEFAULT_WINDOW_DAYS = 21
METRICS_SCHEMA = "vesma-audit-metrics/1"

SUDO_SNAPSHOT_TIMEOUT_S = 240
JOURNAL_TIMEOUT_S = 120
TOP_VERBS_CAP = 30
TOP_SIGNATURES_CAP = 10
TOP_TAGS_CAP = 10
CHECKPOINT_TAG = "vesma:checkpoint"
CHECKPOINT_DUP_WINDOW_S = 120.0

ENV_DATA_DIR = "VESMA_AUDIT_DATA_DIR"
ENV_HARNESS_DB = "VESMA_AUDIT_HARNESS_DB"
ENV_JOURNALCTL = "VESMA_AUDIT_JOURNALCTL"
ENV_SUDO_DISABLE = "VESMA_AUDIT_SUDO_DISABLE"
CANON_DATA_DIR = "/var/lib/vesma"
HARNESS_DB_DEFAULT = "/var/home/abyss/.distrobox/ubuntu/home/.zcode/cli/db/db.sqlite"
JOURNAL_UNITS = ("vesma.service", "vesma-mcp-injector.service")

GATES: dict[str, str] = {
    "G0a_assemble": "vesma_assemble_context",
    "G1_recall": "vesma_recall_context",
    "G0b_usage_report": "vesma_usage_report",
    "G2_search": "vesma_search",
    "G3_save_context": "vesma_save_context",
    "awareness_pre_flight": "vesma_awareness",
}

BASELINE_REQUIRED_TOP = ("schema", "generated_at_utc", "window", "tools", "window_metrics")
BASELINE_REQUIRED_WINDOW = ("days", "start_utc", "end_utc")
BASELINE_REQUIRED_TOOL = ("calls", "tech_success_pct", "useful_pct")
BASELINE_REQUIRED_WM = (
    "tools_total",
    "tools_called",
    "tools_never_called",
    "calls_total",
    "calls_errors",
    "gate_adoption_min_pct",
    "ccr_ratio_pct",
    "filter_median_reduction_pct",
)

# Store adapter reads ONLY these metadata columns of `memories` (contract ii).
# content / title / raw_content / clean_content are never selected - pinned by
# tests/test_w5_audit_tool.py (sentinel in the content column of a fixture db).
STORE_MEMORY_COLUMNS = (
    "id",
    "status",
    "workflow_status",
    "pipeline_state",
    "created_at",
    "tags",
    "agent",
    "project",
    "filter_stats",
)

_SUDO_SNIPPET = (
    "import sqlite3, sys\n"
    "src, dst = sys.argv[1], sys.argv[2]\n"
    "s = sqlite3.connect('file:' + src + '?mode=ro', uri=True, timeout=30)\n"
    "d = sqlite3.connect(dst)\n"
    "try:\n"
    "    s.backup(d)\n"
    "finally:\n"
    "    s.close()\n"
    "    d.close()\n"
)

# ── Masking (the jagg.py mask class - CR-055 belt over every string out) ─────
_RE_BEARER = re.compile(r"(?i)bearer\s+\S+")
_RE_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_RE_HEX24 = re.compile(r"\b[0-9a-f]{24,}\b")
_RE_TOKENKV = re.compile(r"(token|key|secret|password|authorization)[=:]\s*\S+", re.IGNORECASE)

_JOURNAL_ACCESS = re.compile(r'^(\S+) \S+ (\S+)\[\d+\]: (\w+):\s+(\S+) - "(\w+) (\S+)[^"]*" (\d+)')
_JOURNAL_GENERIC = re.compile(r"^(\S+) \S+ (\S+)\[\d+\]: (\w+):\s+(.*)$")

_PLUGIN_RE = re.compile(r"^mcp__plugin_vesma_vesma__(vesma_\w+)$")
_SERVER_RE = re.compile(r"^mcp__vesma__(vesma_\w+)$")
_MNEMOS_RE = re.compile(r"^mcp__mnemos__(mnemos_\w+)$")

_EMPTY_MARKS = ("no results", "nothing found", "не найдено", "no matching", "0 memories")


def mask_text(text: str) -> str:
    """Mask bearer tokens, uuids, long hex blobs and token=key pairs."""
    text = _RE_BEARER.sub("Bearer <masked>", text)
    text = _RE_UUID.sub("<uuid>", text)
    text = _RE_HEX24.sub("<hex>", text)
    text = _RE_TOKENKV.sub(r"\1=<masked>", text)
    return text


def _collapse_digits(text: str) -> str:
    """Digit-collapse + mask - error signatures stay class-shaped, not literal."""
    return mask_text(re.sub(r"\d+", "N", re.sub(r"\s+", " ", text)))[:150]


def sanitize_strings(obj: Any) -> Any:
    """Recursively mask every string in a JSON-ready structure (CR-055 belt)."""
    if isinstance(obj, str):
        return mask_text(obj)
    if isinstance(obj, dict):
        return {k: sanitize_strings(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_strings(v) for v in obj]
    return obj


class Window(NamedTuple):
    """UTC audit window."""

    start: datetime
    end: datetime

    @property
    def start_s(self) -> float:
        return self.start.timestamp()

    @property
    def end_s(self) -> float:
        return self.end.timestamp()

    @property
    def start_ms(self) -> int:
        return int(self.start.timestamp() * 1000)

    @property
    def end_ms(self) -> int:
        return int(self.end.timestamp() * 1000)

    @property
    def start_iso(self) -> str:
        return self.start.strftime("%Y-%m-%dT%H:%M:%SZ")

    @property
    def end_iso(self) -> str:
        return self.end.strftime("%Y-%m-%dT%H:%M:%SZ")

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


def parse_iso_utc(value: str) -> datetime:
    """Parse 'YYYY-MM-DD[THH:MM:SS][Z]' as UTC."""
    v = value.strip().removesuffix("Z").replace("T", " ")
    parts = v.split(" ")
    try:
        d = datetime.strptime(parts[0], "%Y-%m-%d").replace(tzinfo=UTC)
        if len(parts) > 1:
            t = datetime.strptime(parts[1], "%H:%M:%S").replace(tzinfo=UTC)
            d = d.replace(hour=t.hour, minute=t.minute, second=t.second)
    except ValueError as exc:
        raise SystemExit(
            f"--window-end: expected ISO date/datetime UTC, got {value!r}: {exc}"
        ) from exc
    return d


def resolve_window(days: int, end_str: str | None) -> Window:
    end = parse_iso_utc(end_str) if end_str else datetime.now(UTC)
    return Window(start=end - timedelta(days=days), end=end)


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    vs = sorted(values)
    k = max(0, min(len(vs) - 1, round(p / 100 * (len(vs) - 1))))
    return round(vs[k], 1)


def median(values: list[float]) -> float | None:
    return percentile(values, 50)


def _reduction_pct(final_over_original: list[float]) -> float | None:
    """Median char reduction in percent; None when no filter stats exist.

    Median at index n//2, full precision until the final round - the zfix.py
    prototype convention the 2026-12-14 baseline was computed with."""
    if not final_over_original:
        return None
    med = sorted(final_over_original)[len(final_over_original) // 2]
    return round((1.0 - med) * 100.0, 1)


def ratio_pct(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round(100.0 * num / den, 2)


# ── sqlite plumbing ──────────────────────────────────────────────────────────


def open_ro(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)


def snapshot_sqlite(src_path: str, dst_path: Path) -> None:
    """WAL-consistent snapshot via the backup API ONLY (contract i)."""
    src = open_ro(src_path)
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()


def sudo_snapshot(src_path: str, dst_path: str, data_dir: str) -> tuple[bool, str]:
    """Readable snapshot via host sudo - runs the backup-API snippet as the
    service user. Never writes to the canon; dst is our temp file."""
    cmd = [
        "distrobox-host-exec",
        "sudo",
        "-n",
        "-u",
        "vesma",
        "-H",
        "env",
        f"VESMA_DATA_DIR={data_dir}",
        "python3",
        "-c",
        _SUDO_SNIPPET,
        src_path,
        dst_path,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=SUDO_SNAPSHOT_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"sudo snapshot attempt failed: {type(exc).__name__}"
    if proc.returncode != 0:
        tail = mask_text(proc.stderr.decode(errors="replace")).strip()[:200]
        return False, f"sudo snapshot failed rc={proc.returncode}: {tail}"
    return True, ""


def acquire_snapshot(
    src: Path, tmpdir: Path, allow_sudo: bool, data_dir: str
) -> tuple[Path | None, str]:
    """Direct read-only backup first; on access denial, the sudo fallback.

    Returns (snapshot path or None, masked detail)."""
    dst = tmpdir / f"snap-{src.name}"
    try:
        os.stat(src)
    except FileNotFoundError:
        return None, "missing"
    except PermissionError:
        pass  # exists but unreadable (EACCES) - the sudo fallback exists for this
    try:
        snapshot_sqlite(str(src), dst)
        return dst, "direct backup"
    except (sqlite3.OperationalError, PermissionError, OSError) as exc:
        first_err = f"{type(exc).__name__}: {mask_text(str(exc))}"[:200]
        if dst.exists():
            dst.unlink()
    if allow_sudo:
        dst.parent.chmod(0o777)
        ok, err = sudo_snapshot(str(src), str(dst), data_dir)
        if ok:
            return dst, "sudo backup-api snapshot"
        return None, f"{first_err}; sudo: {err}" if err else first_err
    return None, first_err


def safe_count(con: sqlite3.Connection, sql: str, *args: Any) -> int | None:
    """COUNT that degrades to None when the table is missing (fresh install)."""
    try:
        row = con.execute(sql, args).fetchone()
    except sqlite3.OperationalError:
        return None
    return int(row[0]) if row is not None else None


# ── Adapter: server metrics (metrics.sqlite) ────────────────────────────────


def adapter_metrics(win: Window, tmpdir: Path, data_dir: str, allow_sudo: bool) -> dict[str, Any]:
    src = Path(data_dir) / "metrics.sqlite"
    snap, detail = acquire_snapshot(src, tmpdir, allow_sudo, data_dir)
    if snap is None:
        return {"status": "unavailable", "detail": detail}
    con = open_ro(str(snap))
    try:
        out: dict[str, Any] = {}
        verbs: Counter[tuple[str, str]] = Counter()
        vstat: dict[tuple[str, str], Counter[str]] = {}
        lat: dict[tuple[str, str], list[float]] = {}
        for surf, verb, status, _code, lms in con.execute(
            "SELECT surface, verb, status, status_code, latency_ms FROM verb_metrics "
            "WHERE ts BETWEEN ? AND ?",
            (win.start_s, win.end_s),
        ):
            key = (str(surf), str(verb))
            verbs[key] += 1
            vstat.setdefault(key, Counter())[str(status)] += 1
            lat.setdefault(key, []).append(float(lms or 0))
        top = sorted(verbs.items(), key=lambda kv: -kv[1])[:TOP_VERBS_CAP]
        out["verb_rows"] = sum(verbs.values())
        out["verbs_top"] = [
            {
                "surface": s,
                "verb": v,
                "n": n,
                "status": dict(vstat[(s, v)]),
                "p50_ms": percentile(lat[(s, v)], 50),
                "p95_ms": percentile(lat[(s, v)], 95),
            }
            for (s, v), n in top
        ]
        err_rows = con.execute(
            "SELECT verb, status_code, COUNT(*) FROM verb_metrics "
            "WHERE status='error' AND ts BETWEEN ? AND ? GROUP BY 1, 2 ORDER BY 3 DESC",
            (win.start_s, win.end_s),
        ).fetchall()
        out["verb_errors_top"] = [
            {"verb": str(r[0]), "code": str(r[1]), "n": int(r[2])} for r in err_rows[:15]
        ]
        assembles: dict[int, int] = {}
        for aid, blocks in con.execute(
            "SELECT id, blocks_count FROM assemble_metrics WHERE ts BETWEEN ? AND ?",
            (win.start_s, win.end_s),
        ):
            assembles[int(aid)] = int(blocks or 0)
        reported = zero_touched = wrong = 0
        for mid, touched_json, wrong_flag in con.execute(
            "SELECT metrics_id, block_ids_touched_json, wrong_tool_flag FROM usage_reports"
        ):
            if int(mid) not in assembles:
                continue
            reported += 1
            try:
                touched = json.loads(touched_json or "[]")
            except (TypeError, ValueError):
                touched = []
            if not touched:
                zero_touched += 1
            if wrong_flag:
                wrong += 1
        out["assemble_window"] = len(assembles)
        out["assemble_usage_reported"] = reported
        out["assemble_usage_zero_touched"] = zero_touched
        out["assemble_usage_wrong_tool"] = wrong
        out["awareness_by_kind"] = {
            str(r[0]): int(r[1])
            for r in con.execute(
                "SELECT kind, COUNT(*) FROM awareness_events WHERE ts BETWEEN ? AND ? GROUP BY 1",
                (win.start_s, win.end_s),
            )
        }
        out["codemode_by_kind"] = {
            str(r[0]): int(r[1])
            for r in con.execute(
                "SELECT kind, COUNT(*) FROM codemode_events WHERE ts BETWEEN ? AND ? GROUP BY 1",
                (win.start_s, win.end_s),
            )
        }
        out["turn_usage_by_status"] = {
            str(r[0]): int(r[1])
            for r in con.execute(
                "SELECT status, COUNT(*) FROM turn_usage WHERE ts BETWEEN ? AND ? GROUP BY 1",
                (win.start_s, win.end_s),
            )
        }
        hc = safe_count(con, "SELECT COUNT(*) FROM health_check_runs")
        out["health_check_runs_total"] = hc
        r0 = con.execute("SELECT MIN(ts), MAX(ts), COUNT(*) FROM verb_metrics").fetchone()
        if r0 is not None and r0[0] is not None and r0[1] is not None:
            out["verb_metrics_retention_days"] = round((float(r0[1]) - float(r0[0])) / 86400.0, 1)
        has_data = (
            out["verb_rows"] > 0
            or out["assemble_window"] > 0
            or bool(out["awareness_by_kind"])
            or bool(out["codemode_by_kind"])
        )
        out["status"] = "ok" if has_data else "empty"
        out["detail"] = detail
        return out
    except sqlite3.DatabaseError as exc:
        return {
            "status": "unavailable",
            "detail": f"{type(exc).__name__}: {mask_text(str(exc))}"[:200],
        }
    finally:
        con.close()


# ── Adapter: journald ────────────────────────────────────────────────────────


def default_journal_runner(
    bin_path: str, since: str, until: str, out_path: Path
) -> tuple[int, str]:
    cmd = [bin_path]
    for unit in JOURNAL_UNITS:
        cmd += ["-u", unit]
    # short-iso: one ts token + hostname, the shape the jagg-class regexes parse
    cmd += ["--since", since, "--until", until, "--no-pager", "--output", "short-iso"]
    with out_path.open("wb") as fh:
        proc = subprocess.run(
            cmd, stdout=fh, stderr=subprocess.PIPE, timeout=JOURNAL_TIMEOUT_S, check=False
        )
    return proc.returncode, proc.stderr.decode(errors="replace")


def _norm_journal_path(p: str) -> str:
    p = p.split("?")[0]
    p = _RE_UUID.sub("{uuid}", p)
    p = re.sub(r"/[0-9a-f]{24,}(?=/|$)", "/<hex>", p)
    p = re.sub(r"/sess[_\-][^/]+", "/{session}", p)
    p = re.sub(r"[0-9a-f]{16,}", "<hex>", p)
    return p[:90]


def adapter_journal(win: Window, tmpdir: Path, runner: Any = None) -> dict[str, Any]:
    bin_path = os.environ.get(ENV_JOURNALCTL, "journalctl")
    dump = tmpdir / "journal-dump.txt"
    if runner is None:
        runner = default_journal_runner
    try:
        rc, err = runner(bin_path, win.start_iso, win.end_iso, dump)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "unavailable", "detail": f"journalctl failed: {type(exc).__name__}"}
    if rc != 0:
        return {
            "status": "unavailable",
            "detail": mask_text(err).strip()[:200] or f"journalctl rc={rc}",
        }
    lines = dump.read_text(errors="replace").splitlines()
    access: Counter[tuple[str, str]] = Counter()
    access_status: dict[tuple[str, str], Counter[str]] = {}
    levels: Counter[tuple[str, str]] = Counter()
    sigs: Counter[str] = Counter()
    n = 0
    for line in lines:
        if not line.strip() or line.startswith("--"):
            continue
        n += 1
        m = _JOURNAL_ACCESS.match(line)
        if m:
            _ts, _proc, _lvl, _ip, meth, path, st = m.groups()
            key = (meth, _norm_journal_path(path))
            access[key] += 1
            access_status.setdefault(key, Counter())[st] += 1
            continue
        g = _JOURNAL_GENERIC.match(line)
        if g:
            _ts, proc, lvl, msg = g.group(1), g.group(2), g.group(3), g.group(4) or ""
            levels[(proc, lvl)] += 1
            if lvl in ("ERROR", "WARNING", "CRITICAL"):
                sigs[_collapse_digits(msg)] += 1
    out: dict[str, Any] = {
        "lines": n,
        "access_rows": sum(access.values()),
        "access_top": [
            {"method": k[0], "path": k[1], "n": c, "status": dict(access_status[k])}
            for k, c in sorted(access.items(), key=lambda kv: -kv[1])[:20]
        ],
        "levels": {f"{k[0]}:{k[1]}": v for k, v in levels.most_common(12)},
        "error_signatures_top": [
            {"signature": s, "n": c} for s, c in sigs.most_common(TOP_SIGNATURES_CAP)
        ],
    }
    out["status"] = "ok" if n > 0 else "empty"
    return out


# ── Adapter: store (vesma.db) + graph (code_graph.db) snapshots ─────────────


def _parse_tags(raw: str | None) -> list[str]:
    if not raw:
        return []
    raw = raw.strip()
    try:
        if raw.startswith("["):
            loaded = json.loads(raw)
            if isinstance(loaded, list):
                return [str(t) for t in loaded]
    except (TypeError, ValueError):
        pass
    return [t.strip() for t in raw.split(",") if t.strip()]


def adapter_store(win: Window, tmpdir: Path, data_dir: str, allow_sudo: bool) -> dict[str, Any]:
    snap, detail = acquire_snapshot(Path(data_dir) / "vesma.db", tmpdir, allow_sudo, data_dir)
    if snap is None:
        return {"status": "unavailable", "detail": detail}
    con = open_ro(str(snap))
    try:
        cols = ", ".join(STORE_MEMORY_COLUMNS)
        sql = f"SELECT {cols} FROM memories WHERE created_at >= ? AND created_at <= ?"
        total = safe_count(con, "SELECT COUNT(*) FROM memories")
        rows = con.execute(sql, (win.start_iso, win.end_iso)).fetchall()
        by_status: Counter[str] = Counter()
        by_pipeline: Counter[str] = Counter()
        tag_hist: Counter[str] = Counter()
        cp_times: dict[str, list[float]] = {}
        ratios: list[float] = []
        for _mid, status, _wf_status, pipe, created, tags, agent, project, fstats in rows:
            by_status[str(status)] += 1
            by_pipeline[str(pipe)] += 1
            tag_list = _parse_tags(tags)
            for t in tag_list:
                if t.startswith(("task:", "board:", CHECKPOINT_TAG)):
                    tag_hist[t] += 1
            if any(t == CHECKPOINT_TAG or t.startswith(CHECKPOINT_TAG + ":") for t in tag_list):
                key = f"{agent or '-'}/{project or '-'}"
                try:
                    ts = datetime.fromisoformat(str(created)).timestamp()
                    cp_times.setdefault(key, []).append(ts)
                except ValueError:
                    pass
            if fstats:
                try:
                    red = json.loads(str(fstats)).get("reduction") or {}
                    orig = red.get("original_chars")
                    if orig:
                        ratios.append(float(red.get("final_chars", 0)) / float(orig))
                except (TypeError, ValueError):
                    pass
        dup_intervals = 0
        all_intervals: list[float] = []
        for times in cp_times.values():
            times.sort()
            for a, b in pairwise(times):
                d = b - a
                if d > 0:
                    all_intervals.append(d / 60.0)
                    if d < CHECKPOINT_DUP_WINDOW_S:
                        dup_intervals += 1
        ccr_row = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0),"
            " COALESCE(SUM(retrieval_count > 0), 0) FROM ccr_cache"
        ).fetchone()
        wf = con.execute(
            "SELECT actor, from_status, to_status, COUNT(*) FROM memory_workflow_history "
            "WHERE created_at >= ? GROUP BY 1, 2, 3 ORDER BY 4 DESC",
            (win.start_iso,),
        ).fetchall()
        out: dict[str, Any] = {
            "status": "ok" if (total or 0) > 0 or rows else "empty",
            "detail": detail,
            "snapshots": ["vesma.db"],
            "memories_total": total,
            "memories_created_in_window": len(rows),
            "memories_by_status": dict(by_status),
            "memories_by_pipeline_state": dict(by_pipeline),
            "checkpoint_tagged_in_window": sum(len(v) for v in cp_times.values()),
            "checkpoint_intervals_min_p50": percentile(all_intervals, 50),
            "checkpoint_dup_intervals_under_2min": dup_intervals,
            "checkpoint_dup_intervals_total": len(all_intervals),
            "filter_stats_n": len(ratios),
            "filter_median_reduction_pct": _reduction_pct(ratios),
            "ccr_total": int(ccr_row[0]) if ccr_row else None,
            "ccr_size_bytes": int(ccr_row[1]) if ccr_row else None,
            "ccr_retrieved": int(ccr_row[2]) if ccr_row else None,
            "ccr_ratio_pct": ratio_pct(int(ccr_row[2]), int(ccr_row[0])) if ccr_row else None,
            "tag_histogram_top": [
                {"tag": t, "n": c} for t, c in tag_hist.most_common(TOP_TAGS_CAP)
            ],
            "workflow_transitions_top": [
                {"actor": str(r[0]), "from": str(r[1]), "to": str(r[2]), "n": int(r[3])}
                for r in wf[:12]
            ],
        }
        return out
    except sqlite3.DatabaseError as exc:
        return {
            "status": "unavailable",
            "detail": f"{type(exc).__name__}: {mask_text(str(exc))}"[:200],
        }
    finally:
        con.close()


def adapter_graph(win: Window, tmpdir: Path, data_dir: str, allow_sudo: bool) -> dict[str, Any]:
    snap, detail = acquire_snapshot(Path(data_dir) / "code_graph.db", tmpdir, allow_sudo, data_dir)
    if snap is None:
        return {"status": "unavailable", "detail": detail}
    con = open_ro(str(snap))
    try:
        actions = {
            str(r[0]): int(r[1])
            for r in con.execute(
                "SELECT action, COUNT(*) FROM graph_audit WHERE ts >= ? GROUP BY 1",
                (win.start_iso,),
            )
        }
        refused = con.execute(
            "SELECT reason, COUNT(*) FROM graph_audit WHERE ts >= ? AND action LIKE '%refused%' "
            "GROUP BY 1 ORDER BY 2 DESC",
            (win.start_iso,),
        ).fetchall()
        freshness = []
        for proj, nf, li in con.execute(
            "SELECT project, COUNT(*), MAX(indexed_at) FROM graph_files GROUP BY 1"
        ):
            age_days = None
            if li:
                try:
                    age_days = round(
                        (win.end - datetime.fromisoformat(str(li))).total_seconds() / 86400.0, 1
                    )
                except ValueError:
                    age_days = None
            freshness.append(
                {
                    "project": str(proj),
                    "files": int(nf),
                    "last_indexed": str(li)[:10] if li else None,
                    "age_days": age_days,
                }
            )
        poisoned = safe_count(con, "SELECT COUNT(*) FROM graph_meta WHERE key LIKE 'poisoned:%'")
        out: dict[str, Any] = {
            "status": "ok" if actions or freshness else "empty",
            "detail": detail,
            "snapshots": ["code_graph.db"],
            "audit_actions_window": actions,
            "refused_reasons_top": [{"reason": str(r[0]), "n": int(r[1])} for r in refused[:8]],
            "index_freshness": freshness,
            "poisoned_project_keys": poisoned,
            "nodes_total": safe_count(con, "SELECT COUNT(*) FROM project_nodes"),
            "edges_total": safe_count(con, "SELECT COUNT(*) FROM project_edges"),
        }
        return out
    except sqlite3.DatabaseError as exc:
        return {
            "status": "unavailable",
            "detail": f"{type(exc).__name__}: {mask_text(str(exc))}"[:200],
        }
    finally:
        con.close()


# ── Adapter: harness db (zcode) ──────────────────────────────────────────────


def norm_tool(name: str) -> str | None:
    """mnemos_* -> vesma_* -> plugin naming generations collapse to the base."""
    m = _PLUGIN_RE.match(name)
    if m:
        return m.group(1)
    m = _SERVER_RE.match(name)
    if m:
        return m.group(1)
    m = _MNEMOS_RE.match(name)
    if m:
        return "vesma_" + m.group(1)[7:]
    return None


def classify_call(
    tool: str, hstatus: str | None, pstatus: str | None, is_err: bool, out: str
) -> str:
    """Outcome class per call (the audit taxonomy; structural usefulness only).

    Classes: ok / empty / error / harness_error / quiet / refused / rate_limited.
    tech-success = (n - error - harness_error) / n; useful = (ok + quiet) / n."""
    s = out.strip()
    low = s.lower()
    if hstatus == "error" or (pstatus in ("error", "failed")):
        return "harness_error"
    if is_err or s.startswith("MCP tool returned an error"):
        return "error"
    if not s:
        return "empty"
    if s[0] in "[{":
        try:
            j = json.loads(s)
        except (TypeError, ValueError):
            j = None
        if isinstance(j, list):
            return "empty" if len(j) == 0 else "ok"
        if isinstance(j, dict):
            if j.get("status") == "error" or "error" in j:
                return "error"
            for k in ("results", "memories", "projects", "entries", "items", "runs"):
                v = j.get(k)
                if isinstance(v, list) and not v:
                    return "empty"
            if tool == "vesma_assemble_context":
                return "empty" if len(j.get("blocks") or []) == 0 else "ok"
            if tool == "vesma_search_graph" and j.get("results") is not None and not j["results"]:
                return "empty"
            if tool == "vesma_trace_path" and (
                j.get("candidates") or j.get("not_found") or j.get("status") == "not_found"
            ):
                return "empty"
            if tool == "vesma_awareness" and j.get("conflict_hints") == []:
                return "quiet"
            return "ok"
    if any(mark in low for mark in _EMPTY_MARKS):
        return "empty"
    if "rate-limited" in low or "rate limit" in low:
        return "rate_limited"
    if "not registered" in low or "refused" in low or "poisoned" in s[:400].lower():
        return "refused"
    if tool == "vesma_recall_context":
        return "ok" if ("## Goals" in s or "Session checkpoint" in s) else "empty"
    if tool == "vesma_ambient_brief":
        return "quiet" if ("quiet" in low or "no new peer" in low) else "ok"
    if tool == "vesma_awareness":
        return "quiet" if '"conflict_hints": []' in s else "ok"
    return "ok"


def adapter_harness(win: Window, db_path: str) -> dict[str, Any]:
    path = Path(db_path)
    if not path.exists():
        return {"status": "unavailable", "detail": "missing"}
    try:
        con = open_ro(db_path)
    except (sqlite3.OperationalError, PermissionError, OSError) as exc:
        return {
            "status": "unavailable",
            "detail": f"{type(exc).__name__}: {mask_text(str(exc))}"[:200],
        }
    try:
        # tool_usage-level rows for the matched generations only (window cut)
        hrows: dict[str, tuple[str, str]] = {}
        for tcid, tname, status, etype in con.execute(
            "SELECT tool_call_id, tool_name, status, error_type FROM tool_usage "
            "WHERE started_at BETWEEN ? AND ? AND (tool_name LIKE 'mcp__plugin_vesma_vesma__%' "
            "OR tool_name LIKE 'mcp__vesma__%' OR tool_name LIKE 'mcp__mnemos__%')",
            (win.start_ms, win.end_ms),
        ):
            base = norm_tool(str(tname))
            if base:
                hrows[str(tcid)] = (str(status), str(etype or ""))
        calls_all = safe_count(
            con,
            "SELECT COUNT(*) FROM tool_usage WHERE started_at BETWEEN ? AND ?",
            win.start_ms,
            win.end_ms,
        )
        min_started = con.execute("SELECT MIN(started_at) FROM tool_usage").fetchone()
        outcomes: dict[str, Counter[str]] = {}
        sessions_by_tool: dict[str, set[str]] = {}
        sess_calls: Counter[str] = Counter()
        # No JSON1 dependency: the LIKE filters bound the scan, parsing is in Python.
        for sid, data in con.execute(
            "SELECT session_id, data FROM part "
            'WHERE data LIKE \'{"type":"tool","callID":"%\' '
            'AND (data LIKE \'%"tool":"mcp__%vesma%\' '
            'OR data LIKE \'%"tool":"mcp__%mnemos%\')'
        ):
            try:
                j = json.loads(data)
            except (TypeError, ValueError):
                continue
            if not isinstance(j, dict) or j.get("type") != "tool":
                continue
            base = norm_tool(str(j.get("tool") or ""))
            if not base:
                continue
            state = j.get("state") or {}
            md = state.get("metadata") or {}
            call_id = str(state.get("callID") or j.get("callID") or "")
            t_start = (state.get("time") or {}).get("start")
            ts_ms = int(t_start) if isinstance(t_start, (int, float)) else 0
            if ts_ms and not (win.start_ms <= ts_ms <= win.end_ms):
                continue
            out_text = state.get("output")
            out_str = (
                out_text
                if isinstance(out_text, str)
                else json.dumps(out_text, ensure_ascii=False)
                if out_text is not None
                else ""
            )
            cls = classify_call(
                base,
                hrows.get(call_id, (None, ""))[0],
                str(state.get("status") or "") or None,
                bool(md.get("providerIsError")),
                out_str,
            )
            outcomes.setdefault(base, Counter())[cls] += 1
            sessions_by_tool.setdefault(base, set()).add(str(sid))
            sess_calls[str(sid)] += 1
        tools_out: dict[str, dict[str, Any]] = {}
        for tool, oc in outcomes.items():
            n = sum(oc.values())
            bad = oc.get("error", 0) + oc.get("harness_error", 0)
            tools_out[tool] = {
                "calls": n,
                "sessions": len(sessions_by_tool.get(tool, set())),
                "outcomes": dict(oc),
                "tech_success_pct": round(100.0 * (n - bad) / n, 1) if n else None,
                # ADR-0056 section 2: useful = carried data / write landed - the
                # "quiet" awareness/brief answers are useful-zero, counted apart.
                "useful_pct": round(100.0 * oc.get("ok", 0) / n, 1) if n else None,
                "quiet_pct": round(100.0 * oc.get("quiet", 0) / n, 1) if n else None,
            }
        # gate adoption over main sessions with >=5 model requests in window
        parents: dict[str, bool] = {}
        for sid, parent in con.execute("SELECT id, parent_id FROM session"):
            parents[str(sid)] = parent is not None
        active: dict[str, int] = {}
        for sid, n in con.execute(
            "SELECT session_id, COUNT(*) FROM model_usage "
            "WHERE started_at BETWEEN ? AND ? GROUP BY 1",
            (win.start_ms, win.end_ms),
        ):
            active[str(sid)] = int(n)
        main_sessions = {s for s, n in active.items() if n >= 5 and not parents.get(s, False)}
        sub_sessions = {s for s, n in active.items() if n >= 5 and parents.get(s, False)}
        gate_adoption: dict[str, float | None] = {}
        gate_used: dict[str, int] = {}
        for gname, gtool in GATES.items():
            used = sum(1 for s in main_sessions if s in sessions_by_tool.get(gtool, set()))
            gate_used[gname] = used
            gate_adoption[gname] = (
                round(100.0 * used / len(main_sessions), 1) if main_sessions else None
            )
        adopt_vals = [v for v in gate_adoption.values() if v is not None]
        compress = tools_out.get("vesma_compress", {}).get("calls", 0)
        retrieve = tools_out.get("vesma_retrieve", {}).get("calls", 0)
        blind_pct: float | None = None
        if min_started and min_started[0] is not None:
            h0 = int(min_started[0])
            blind_pct = round(
                min(100.0, max(0.0, 100.0 * (h0 - win.start_ms) / win.seconds / 1000.0)), 1
            )
        any_data = bool(tools_out) or calls_all
        return {
            "status": "ok" if any_data else "empty",
            "detail": "",
            "calls_all_tools_window": calls_all,
            "calls_vesma_window": sum(sum(oc.values()) for oc in outcomes.values()),
            "tools": tools_out,
            "main_sessions_ge5_requests": len(main_sessions),
            "sub_sessions_ge5_requests": len(sub_sessions),
            "main_sessions_any_vesma": len({s for s in main_sessions if s in sess_calls}),
            "gate_adoption_pct": gate_adoption,
            "gate_sessions_used": gate_used,
            "gate_adoption_min_pct": min(adopt_vals) if adopt_vals else None,
            "harness_compress_calls": compress,
            "harness_retrieve_calls": retrieve,
            "harness_ccr_ratio_pct": ratio_pct(retrieve, compress),
            "blind_zone_pct": blind_pct,
        }
    except sqlite3.DatabaseError as exc:
        return {
            "status": "unavailable",
            "detail": f"{type(exc).__name__}: {mask_text(str(exc))}"[:200],
        }
    finally:
        con.close()


# ── Assembly, verdict, baseline ──────────────────────────────────────────────


def run_audit(win: Window, tmpdir: Path, env: dict[str, str]) -> dict[str, Any]:
    data_dir = env.get(ENV_DATA_DIR, CANON_DATA_DIR)
    allow_sudo = env.get(ENV_SUDO_DISABLE, "") != "1"
    harness_db = env.get(ENV_HARNESS_DB, HARNESS_DB_DEFAULT)
    metrics = adapter_metrics(win, tmpdir, data_dir, allow_sudo)
    journal = adapter_journal(win, tmpdir)
    store = adapter_store(win, tmpdir, data_dir, allow_sudo)
    graph = adapter_graph(win, tmpdir, data_dir, allow_sudo)
    harness = adapter_harness(win, harness_db)
    # The CCR threshold means the store inventory ratio (ADR-0056: retrievals /
    # compressions of ccr_cache); the harness call ratio is a different quantity
    # and is reported alongside, never substituted.
    ccr_ratio = store.get("ccr_ratio_pct") if store.get("status") == "ok" else None
    ccr_source = "store(ccr_cache)" if ccr_ratio is not None else None
    filter_med = store.get("filter_median_reduction_pct") if store.get("status") == "ok" else None
    return {
        "schema": METRICS_SCHEMA,
        "generated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window": {
            "days": round(win.seconds / 86400.0, 1),
            "start_utc": win.start_iso,
            "end_utc": win.end_iso,
        },
        "sources": {
            "metrics": {"status": metrics["status"], "detail": metrics.get("detail", "")},
            "journal": {"status": journal["status"], "detail": journal.get("detail", "")},
            "store": {"status": store["status"], "detail": store.get("detail", "")},
            "graph": {"status": graph["status"], "detail": graph.get("detail", "")},
            "harness": {"status": harness["status"], "detail": harness.get("detail", "")},
        },
        "blind_zone_pct": harness.get("blind_zone_pct"),
        "tools": harness.get("tools", {}),
        "gates": {
            "main_sessions": harness.get("main_sessions_ge5_requests", 0),
            "sub_sessions": harness.get("sub_sessions_ge5_requests", 0),
            "per_gate_pct": harness.get("gate_adoption_pct", {}),
            "adoption_min_pct": harness.get("gate_adoption_min_pct"),
        },
        "ccr": {
            "store_total": store.get("ccr_total"),
            "store_retrieved": store.get("ccr_retrieved"),
            "harness_compress_calls": harness.get("harness_compress_calls"),
            "harness_retrieve_calls": harness.get("harness_retrieve_calls"),
            "ratio_pct": ccr_ratio,
            "ratio_source": ccr_source,
        },
        "filter": {
            "n": store.get("filter_stats_n"),
            "median_reduction_pct": filter_med,
        },
        "server_metrics": {k: v for k, v in metrics.items() if k != "status"},
        "journal_summary": {k: v for k, v in journal.items() if k not in ("status",)},
        "store_summary": {k: v for k, v in store.items() if k not in ("status", "detail")},
        "graph_summary": {k: v for k, v in graph.items() if k not in ("status", "detail")},
    }


def evaluate_verdict(metrics: dict[str, Any]) -> tuple[int, list[str]]:
    """Exit code + violation list per the ADR-0056 §4 thresholds."""
    unavailable = sorted(
        name for name, src in metrics["sources"].items() if src["status"] == "unavailable"
    )
    if unavailable:
        return EXIT_SOURCE, [f"source unavailable: {', '.join(unavailable)}"]
    blind = metrics.get("blind_zone_pct")
    if blind is not None and blind > BLIND_ZONE_MAX_PCT:
        return EXIT_SOURCE, [f"blind zone {blind}% of the window > {BLIND_ZONE_MAX_PCT}%"]
    violations: list[str] = []
    for tool, row in sorted(metrics["tools"].items()):
        ts, n = row.get("tech_success_pct"), row.get("calls", 0)
        if ts is not None and n >= TECH_SUCCESS_MIN_N and ts < TECH_SUCCESS_MIN_PCT:
            violations.append(f"tech-success {tool}: {ts}% < {TECH_SUCCESS_MIN_PCT}% (n={n})")
    gate_min = metrics.get("gates", {}).get("adoption_min_pct")
    if gate_min is not None and gate_min < GATE_ADOPTION_MIN_PCT:
        violations.append(f"main-session gate adoption min {gate_min}% < {GATE_ADOPTION_MIN_PCT}%")
    ccr = metrics.get("ccr", {}).get("ratio_pct")
    if ccr is not None and ccr < CCR_RETRIEVAL_MIN_PCT:
        violations.append(f"CCR retrieval/compression {ccr}% < {CCR_RETRIEVAL_MIN_PCT}%")
    filt = metrics.get("filter", {}).get("median_reduction_pct")
    if filt is not None and filt < FILTER_REDUCTION_MIN_PCT:
        violations.append(f"filter median reduction {filt}% < {FILTER_REDUCTION_MIN_PCT}%")
    if violations:
        return EXIT_THRESHOLD, violations
    return EXIT_CLEAN, []


def _count_in_tolerance(base: int, fresh: int) -> bool:
    if base == 0:
        return fresh == 0
    return base / BASELINE_TOLERANCE_COUNT_FACTOR <= fresh <= base * BASELINE_TOLERANCE_COUNT_FACTOR


def _pct_in_tolerance(base: float | None, fresh: float | None) -> bool:
    if base is None or fresh is None:
        return True
    return abs(fresh - base) <= BASELINE_TOLERANCE_PCT_ABS


def load_baseline(path: Path) -> dict[str, Any]:
    """Read a baseline metrics file; loud-fail with a key diff on format drift."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(
            f"baseline {path}: unreadable ({type(exc).__name__}: {mask_text(str(exc))[:120]})",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_SOURCE) from exc
    if not isinstance(raw, dict):
        print(f"baseline {path}: top level must be a JSON object", file=sys.stderr)
        raise SystemExit(EXIT_SOURCE)
    missing = [k for k in BASELINE_REQUIRED_TOP if k not in raw]
    if missing:
        # Extra keys are tolerated (a fresh --json dump is itself a valid
        # baseline superset); a MISSING required key is the format drift.
        print(
            f"baseline {path}: format drift - missing keys {missing}",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_SOURCE)
    if raw["schema"] != METRICS_SCHEMA:
        print(f"baseline {path}: schema {raw['schema']!r} != {METRICS_SCHEMA!r}", file=sys.stderr)
        raise SystemExit(EXIT_SOURCE)
    win = raw["window"]
    if not isinstance(win, dict) or any(k not in win for k in BASELINE_REQUIRED_WINDOW):
        print(
            f"baseline {path}: window keys must include {list(BASELINE_REQUIRED_WINDOW)}",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_SOURCE)
    tools = raw["tools"]
    if not isinstance(tools, dict):
        print(f"baseline {path}: 'tools' must be an object", file=sys.stderr)
        raise SystemExit(EXIT_SOURCE)
    for tool, row in tools.items():
        if not isinstance(row, dict) or any(k not in row for k in BASELINE_REQUIRED_TOOL):
            print(
                f"baseline {path}: tool {tool!r} must include {list(BASELINE_REQUIRED_TOOL)}",
                file=sys.stderr,
            )
            raise SystemExit(EXIT_SOURCE)
    wm = raw["window_metrics"]
    if not isinstance(wm, dict):
        print(f"baseline {path}: 'window_metrics' must be an object", file=sys.stderr)
        raise SystemExit(EXIT_SOURCE)
    wm_missing = [k for k in BASELINE_REQUIRED_WM if k not in wm]
    if wm_missing:
        print(f"baseline {path}: window_metrics missing keys {wm_missing}", file=sys.stderr)
        raise SystemExit(EXIT_SOURCE)
    return raw


def compare_baseline(
    base: dict[str, Any], fresh: dict[str, Any]
) -> tuple[int, list[dict[str, Any]]]:
    """Fresh numbers vs stale baseline within instrumentation tolerance.

    Percentages: +/-5.0 absolute points; counts: x1.5 factor; a 0-call baseline
    tool must stay at 0. Returns (exit code, comparison rows)."""
    rows: list[dict[str, Any]] = []
    bad = False
    base_tools: dict[str, Any] = base["tools"]
    fresh_tools: dict[str, Any] = fresh.get("tools", {})
    for tool in sorted(set(base_tools) | set(fresh_tools)):
        brow = base_tools.get(tool)
        frow = fresh_tools.get(tool)
        if brow is None:
            rows.append({"tool": tool, "note": "not in baseline (new tool) - informational"})
            continue
        if frow is None:
            frow = {"calls": 0, "tech_success_pct": None, "useful_pct": None}
        for metric, kind in (
            ("calls", "count"),
            ("tech_success_pct", "pct"),
            ("useful_pct", "pct"),
        ):
            bv, fv = brow.get(metric), frow.get(metric)
            if bv is None and fv is None:
                continue
            ok = (
                _count_in_tolerance(int(bv or 0), int(fv or 0))
                if kind == "count"
                else _pct_in_tolerance(bv, fv)
            )
            if not ok:
                bad = True
            rows.append(
                {
                    "tool": tool,
                    "metric": metric,
                    "baseline": bv,
                    "fresh": fv,
                    "in_tolerance": ok,
                }
            )
    base_wm: dict[str, Any] = base["window_metrics"]
    fresh_wm: dict[str, Any] = fresh.get("window_metrics", {})
    count_wm = {"tools_total", "tools_called", "calls_total", "calls_errors"}
    for metric in BASELINE_REQUIRED_WM:
        bv, fv = base_wm.get(metric), fresh_wm.get(metric)
        if bv is None or fv is None:
            continue  # keys a fresh run cannot measure are compared nowhere
        if metric == "tools_total":
            ok = int(bv) == int(fv)  # tool inventory drift is not noise
        elif metric in count_wm:
            ok = _count_in_tolerance(int(bv), int(fv))
        else:
            ok = _pct_in_tolerance(float(bv), float(fv))
        if not ok:
            bad = True
        rows.append(
            {"tool": "(window)", "metric": metric, "baseline": bv, "fresh": fv, "in_tolerance": ok}
        )
    return (EXIT_THRESHOLD if bad else EXIT_CLEAN), rows


def build_window_metrics(fresh: dict[str, Any]) -> dict[str, Any]:
    """Top-level window metrics of a fresh run (baseline-comparable shape)."""
    tools: dict[str, Any] = fresh.get("tools", {})
    calls = sum(int(row.get("calls", 0)) for row in tools.values())
    errors = sum(
        int(row.get("outcomes", {}).get("error", 0))
        + int(row.get("outcomes", {}).get("harness_error", 0))
        for row in tools.values()
    )
    return {
        # tools_total / tools_never_called are inventory counts a telemetry-only
        # run cannot measure; present as None so a fresh --json dump carries the
        # full baseline key set (the loader compares only non-None pairs).
        "tools_total": None,
        "tools_never_called": None,
        "tools_called": len(tools),
        "calls_total": calls,
        "calls_errors": errors,
        "gate_adoption_min_pct": fresh.get("gates", {}).get("adoption_min_pct"),
        "ccr_ratio_pct": fresh.get("ccr", {}).get("ratio_pct"),
        "filter_median_reduction_pct": fresh.get("filter", {}).get("median_reduction_pct"),
    }


# ── CLI ──────────────────────────────────────────────────────────────────────


def print_summary(metrics: dict[str, Any], violations: list[str], exit_code: int) -> None:
    w = metrics["window"]
    print(f"vesma tools-effectiveness audit | window {w['start_utc']} .. {w['end_utc']}")
    for name, src in metrics["sources"].items():
        detail = f" ({src['detail']})" if src.get("detail") else ""
        print(f"  source {name:8s} {src['status']}{detail}")
    blind = metrics.get("blind_zone_pct")
    print(f"  blind zone: {blind if blind is not None else 'n/a'}% of window")
    tools = metrics.get("tools", {})
    worst = sorted(
        ((t, r) for t, r in tools.items() if r.get("tech_success_pct") is not None),
        key=lambda kv: kv[1]["tech_success_pct"],
    )[:5]
    for t, r in worst:
        print(
            f"  tool {t:32s} n={r['calls']:5d}"
            f" tech={r['tech_success_pct']}% useful={r['useful_pct']}%"
        )
    print(
        f"  calls (harness window): {metrics.get('window_metrics', {}).get('calls_total', 'n/a')}"
    )
    gates = metrics.get("gates", {})
    print(
        f"  gate adoption min: {gates.get('adoption_min_pct')}%"
        f" over {gates.get('main_sessions', 0)} main sessions"
    )
    ccr = metrics.get("ccr", {})
    print(f"  CCR ratio: {ccr.get('ratio_pct')}% (source: {ccr.get('ratio_source')})")
    filt = metrics.get("filter", {})
    print(f"  filter median reduction: {filt.get('median_reduction_pct')}% (n={filt.get('n')})")
    if violations:
        print(f"  VERDICT: exit {exit_code}")
        for v in violations:
            print(f"    - {v}")
    else:
        print(f"  VERDICT: clean (exit {exit_code})")


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Tools-effectiveness audit (ADR-0056; archcom 149def1f W5). Read-only."
    )
    ap.add_argument(
        "--window", type=int, default=DEFAULT_WINDOW_DAYS, help="window in days, UTC (default 21)"
    )
    ap.add_argument(
        "--window-end",
        default=None,
        help="UTC end of the window (default now); reproduces a stored baseline",
    )
    ap.add_argument(
        "--json", metavar="OUT", default=None, help="write the full metrics JSON to OUT"
    )
    ap.add_argument(
        "--baseline",
        metavar="FILE",
        default=None,
        help="compare fresh numbers against a stored baseline",
    )
    ap.add_argument(
        "--verdict", action="store_true", help="gate mode: exit 0/1/2 per ADR-0056 sections 3-4"
    )
    return ap.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    win = resolve_window(args.window, args.window_end)
    env = dict(os.environ)
    with tempfile.TemporaryDirectory(prefix="vesma-audit-") as tmp:
        metrics = run_audit(win, Path(tmp), env)
        metrics["window_metrics"] = build_window_metrics(metrics)
        exit_code, violations = evaluate_verdict(metrics)
        metrics["violations"] = violations
        metrics["thresholds"] = {
            "tech_success_min_pct": TECH_SUCCESS_MIN_PCT,
            "tech_success_min_n": TECH_SUCCESS_MIN_N,
            "gate_adoption_min_pct": GATE_ADOPTION_MIN_PCT,
            "ccr_retrieval_min_pct": CCR_RETRIEVAL_MIN_PCT,
            "filter_reduction_min_pct": FILTER_REDUCTION_MIN_PCT,
            "blind_zone_max_pct": BLIND_ZONE_MAX_PCT,
        }
        if args.json:
            out_path = Path(args.json)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(sanitize_strings(metrics), ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8",
            )
            print(f"metrics written: {out_path}")
        print_summary(metrics, violations, exit_code)
        baseline_code: int | None = None
        if args.baseline:
            if metrics["sources"]["harness"]["status"] == "unavailable":
                print(
                    "baseline comparison needs the harness source; it is unavailable",
                    file=sys.stderr,
                )
                baseline_code = EXIT_SOURCE
            else:
                base = load_baseline(Path(args.baseline))
                rows = compare_baseline(base, metrics)[1]
                bad_rows = [r for r in rows if r.get("in_tolerance") is False]
                for r in rows:
                    if "note" in r:
                        print(f"  baseline: {r['tool']}: {r['note']}")
                    else:
                        mark = "ok" if r["in_tolerance"] else "OUT"
                        print(
                            f"  baseline {r['tool']}.{r['metric']}: "
                            f"base={r['baseline']} fresh={r['fresh']} [{mark}]"
                        )
                baseline_code = EXIT_THRESHOLD if bad_rows else EXIT_CLEAN
                print(f"baseline comparison: {len(bad_rows)} out-of-tolerance metric(s)")
                if bad_rows:
                    print("baseline reproduction FAILED the tolerance band", file=sys.stderr)
        if args.verdict:
            return exit_code
        if args.baseline:
            return baseline_code if baseline_code is not None else EXIT_CLEAN
        unavailable = [n for n, s in metrics["sources"].items() if s["status"] == "unavailable"]
        if len(unavailable) == len(metrics["sources"]):
            print(f"all sources unavailable: {', '.join(unavailable)}", file=sys.stderr)
            return EXIT_SOURCE
        return EXIT_CLEAN


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
