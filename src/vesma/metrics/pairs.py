"""VESMA-R17.1 — the pair accumulator corpus reader (internal, read-only).

Design note: ``docs/project/design-vesma-r17-1-pair-accumulator.md``;
contract ``2026-12-27-vector-graph-operator-contract.md`` §3/§4 (plan
``VESMA-R17.1``, proposal VESMA/P15). The accumulator's corpus is the
CLOSED triple — query identity (keyed digests minted by
``MetricsStore.record_assemble``) x assembled blocks (``injection_blocks``)
x touched ordinals (``usage_reports.block_ids_touched_json``) — joined at
read time over the existing assemble family. NO new table, NO new write
path, NO new surface: this module is a library function for OFFLINE
consumers only (the P0 retro-labelling executor, the vitals analysis
harness). It is deliberately NOT wired into any MCP tool, REST route or
CLI verb — there is no agent-facing pair surface before the P2 gate.

Privacy: every value is a keyed digest, an opaque id, a slug or a
counter — no raw text exists in the sidecar to echo (the same posture as
``assemble.py`` keeping ``recall.query`` out of every persisted shape).
Row-level retention rides the parent: ``RETENTION_DAYS["assemble_metrics"]``
and ``run_retention``'s children-first cascade (pinned here as DATA:
``retention_days`` / ``expires_at`` on every pair).

Honesty of classes (NO-DATA is not zero, the UsageAnalyzer posture):
a block whose assembly never received a usage report is ``unclosed`` —
never a negative; a touched id with no matching injected ordinal is
counted as ``phantom_touched`` and never becomes a pair. ``pair_class``
is a completeness FACT, not an operator verdict (contract §3: vesma
never computes predicates — the score ledger is the P1 leg).

Non-fatal by contract: any read failure degrades to a loud NO-DATA dict
with ``reasons`` — never an exception into the caller, never a silent
empty.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any, cast

from vesma.metrics.schema import RETENTION_DAYS

logger = logging.getLogger("vesma.metrics.pairs")

#: Pairs per call (the corpus is an offline read — the cap is
#: backpressure for careless loops, never a data claim; truncation is
#: observable via ``truncated`` and ``counts.rows_before_cap``).
PAIR_ROWS_DEFAULT_LIMIT = 2000
PAIR_ROWS_MAX_LIMIT = 10_000

#: Pair classes (frozen vocabulary; additive changes need a wave).
PAIR_TOUCHED = "touched"
PAIR_ASSEMBLED_NOT_TOUCHED = "assembled-not-touched"
PAIR_UNCLOSED = "unclosed"
PAIR_CLASSES: tuple[str, ...] = (PAIR_TOUCHED, PAIR_ASSEMBLED_NOT_TOUCHED, PAIR_UNCLOSED)

#: pair_class → counts key (the counts dict is the flat health shape).
_CLASS_COUNT_KEYS: dict[str, str] = {
    PAIR_TOUCHED: "touched",
    PAIR_ASSEMBLED_NOT_TOUCHED: "assembled_not_touched",
    PAIR_UNCLOSED: "unclosed",
}

#: The minted digest shape (mirrors the sink's keyed-digest gate —
#: untrusted at-rest values are validated on READ, never passed through).
_DIGEST_RE = re.compile(r"^[0-9a-f]{16}$")


def _empty_counts() -> dict[str, int]:
    return {
        "assembles": 0,
        "assembles_read": 0,
        "pairs": 0,
        "touched": 0,
        "assembled_not_touched": 0,
        "unclosed": 0,
        "phantom_touched": 0,
        "reports": 0,
        "wrong_tool_reports": 0,
        "rows_before_cap": 0,
    }


def _degraded(exc: Exception) -> dict[str, Any]:
    """A fully-keyed NO-DATA dict for a failed read (key-set contract)."""
    return {
        "status": "NO-DATA",
        "reasons": [f"corpus reader degraded: {type(exc).__name__}"],
        "rows": [],
        "counts": _empty_counts(),
        "retention_days": RETENTION_DAYS["assemble_metrics"],
        "truncated": False,
    }


def _digest_or_none(value: Any) -> str | None:
    """One validated keyed digest, else None (junk never passes)."""
    return value if isinstance(value, str) and _DIGEST_RE.fullmatch(value) else None


def _digest_list(value: Any) -> list[str]:
    """Validated digest list — stray/unshaped entries are dropped."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and _DIGEST_RE.fullmatch(v)]


def _count_or_none(value: Any) -> int | None:
    """A non-negative int counter from the projection, else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _assembly_fields(a: sqlite3.Row, stats: dict[str, Any]) -> dict[str, Any]:
    """The per-assembly fields every pair row shares (query side + anchor)."""
    horizon = RETENTION_DAYS["assemble_metrics"]
    ts = float(a["ts"])
    return {
        "metrics_id": int(a["id"]),
        "assemble_ts": ts,
        "session": a["session"],
        "project": a["project"],
        "agent": a["agent"],
        "mode": a["mode"],
        "query_source": a["query_source"],
        "file_stem": a["file_stem"],
        "query_fingerprint": _digest_or_none(stats.get("recall.query_fingerprint")),
        "query_term_fingerprints": _digest_list(stats.get("recall.query_term_fingerprints")),
        "query_terms": _count_or_none(stats.get("recall.query_terms")),
        "retention_days": horizon,
        "expires_at": datetime.fromtimestamp(ts + horizon * 86_400, tz=UTC).isoformat(),
    }


def _touched_union(conn: sqlite3.Connection, metrics_id: int) -> tuple[set[str], int, int]:
    """Read one assembly's usage reports: (claimed ids, reports, wrong-tool).

    Garbage ``block_ids_touched_json`` (unreadable or non-list) contributes
    nothing and is not a phantom — it is skipped exactly like the
    analyzer's ``skipped_unreadable`` (a garbage shape is not a claim).
    """
    claimed: set[str] = set()
    reports = 0
    wrong_tool = 0
    for r in conn.execute(
        "SELECT block_ids_touched_json, wrong_tool_flag FROM usage_reports WHERE metrics_id = ?",
        (metrics_id,),
    ):
        reports += 1
        wrong_tool += 1 if r["wrong_tool_flag"] else 0
        try:
            payload = json.loads(r["block_ids_touched_json"] or "[]")
        except (ValueError, TypeError):
            continue
        if isinstance(payload, list):
            claimed |= {x for x in payload if isinstance(x, str)}
    return claimed, reports, wrong_tool


def _pair_rows(
    store: Any,
    *,
    project: str | None,
    session: str | None,
    limit: int,
) -> dict[str, Any]:
    conn = cast("sqlite3.Connection | None", store._conn())
    if conn is None:
        raise RuntimeError("sidecar unavailable")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("limit must be a positive int")
    if project is not None and not isinstance(project, str):
        raise ValueError("project must be a string when provided")
    if session is not None and not isinstance(session, str):
        raise ValueError("session must be a string when provided")
    capped = min(limit, PAIR_ROWS_MAX_LIMIT)

    clauses: list[str] = []
    args: list[Any] = []
    if project is not None:
        clauses.append("a.project = ?")
        args.append(project)
    if session is not None:
        clauses.append("a.session = ?")
        args.append(session)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""

    rows: list[dict[str, Any]] = []
    counts = _empty_counts()
    truncated = False
    cur = conn.execute(
        # id order = ts order (rowids allocate at write time); the
        # retention cascade removes old parents, so the stream is
        # naturally bounded by the assemble-family horizon. The table
        # name is fixed and the filter values bind as parameters.
        "SELECT a.id, a.ts, a.session, a.project, a.agent, a.mode,"  # nosec B608 - static column list; {where} is fixed clause templates, every value binds as a parameter
        " a.query_source, a.file_stem, a.stage_stats_json"
        f" FROM assemble_metrics a{where} ORDER BY a.id",
        args,
    )
    for a in cur:
        counts["assembles_read"] += 1
        metrics_id = int(a["id"])
        raw_stats = a["stage_stats_json"]
        try:
            stats = json.loads(raw_stats) if raw_stats else {}
        except (ValueError, TypeError):
            stats = {}
        if not isinstance(stats, dict):
            stats = {}
        blocks = conn.execute(
            "SELECT block_id, memory_id, source, score, tokens FROM injection_blocks"
            " WHERE metrics_id = ? ORDER BY id",
            (metrics_id,),
        ).fetchall()
        if not blocks:
            continue  # an assembly that injected nothing yields no pairs
        counts["assembles"] += 1
        claimed, reports, wrong_tool_reports = _touched_union(conn, metrics_id)
        counts["reports"] += reports
        counts["wrong_tool_reports"] += wrong_tool_reports
        injected = {str(b["block_id"]) for b in blocks}
        hits = claimed & injected
        # claimed-but-not-injected ids are hygiene data, never pairs
        counts["phantom_touched"] += len(claimed) - len(hits)
        base = _assembly_fields(a, stats)
        for b in blocks:
            block_id = str(b["block_id"])
            touched = block_id in hits
            if not reports:
                pair_class = PAIR_UNCLOSED
            elif touched:
                pair_class = PAIR_TOUCHED
            else:
                pair_class = PAIR_ASSEMBLED_NOT_TOUCHED
            counts["rows_before_cap"] += 1
            if len(rows) >= capped:
                truncated = True
                break
            counts[_CLASS_COUNT_KEYS[pair_class]] += 1
            rows.append(
                {
                    **base,
                    "block_id": block_id,
                    "memory_id": str(b["memory_id"]),
                    "block_source": str(b["source"]),
                    "score": float(b["score"]),
                    "tokens": int(b["tokens"]),
                    "has_report": bool(reports),
                    "reports": reports,
                    "wrong_tool_reports": wrong_tool_reports,
                    "touched": touched,
                    "pair_class": pair_class,
                }
            )
        if truncated:
            break
    counts["pairs"] = len(rows)
    out: dict[str, Any] = {
        "status": "OK",
        "reasons": [],
        "rows": rows,
        "counts": counts,
        "retention_days": RETENTION_DAYS["assemble_metrics"],
        "truncated": truncated,
    }
    if not rows:
        out["status"] = "NO-DATA"
        out["reasons"].append(
            "no recorded assemblies matched the filter"
            if not counts["assembles"]
            else "no pairs (empty assemblies or all children pruned)"
        )
    return out


def pair_rows(
    store: Any,
    *,
    project: str | None = None,
    session: str | None = None,
    limit: int = PAIR_ROWS_DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Read the closed triple corpus (query x block x touched) — never raises.

    ``store`` is a ``MetricsStore`` (typed Any per the UsageAnalyzer
    import-light precedent; reads ride the sink's own per-thread
    connection plane). Returns
    ``{status: OK|NO-DATA, reasons, rows, counts, retention_days,
    truncated}`` — row shape and class semantics in the module
    docstring. Filters narrow by caller-declared slugs (exact match on
    the stored project/session columns); ``limit`` caps emitted pairs.
    """
    try:
        return _pair_rows(store, project=project, session=session, limit=limit)
    except (sqlite3.Error, RuntimeError, ValueError, TypeError, KeyError, OverflowError) as exc:
        logger.warning("vitals: pair_rows degraded to NO-DATA: %s", exc)
        return _degraded(exc)


__all__ = [
    "PAIR_ASSEMBLED_NOT_TOUCHED",
    "PAIR_CLASSES",
    "PAIR_ROWS_DEFAULT_LIMIT",
    "PAIR_ROWS_MAX_LIMIT",
    "PAIR_TOUCHED",
    "PAIR_UNCLOSED",
    "pair_rows",
]
