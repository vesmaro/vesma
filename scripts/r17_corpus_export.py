#!/usr/bin/env python3
"""Offline, strictly read-only JSONL exporter for the VESMA-R17.1 pair corpus.

Reads the closed-triple pair corpus (query identity x assembled blocks x touched
ordinals + retention) through :func:`vesma.metrics.pairs.pair_rows` without
mutating the sidecar store or instantiating ``MetricsStore`` (which would open
SQLite read-write, run DDL, or touch ``metrics.sqlite.hkey``).

Contracts:
  - Read-only: opens SQLite via ``file:<path>?mode=ro`` URI plus
    ``PRAGMA query_only = ON``; missing or unreadable DBs never get created.
  - Privacy by structure: emits ONLY the exact 23-key row shape produced by
    ``pair_rows`` (keyed 16-hex digests, opaque ids, slugs, counters). Any
    unexpected key is dropped; any malformed digest fails closed to NO-DATA
    without echoing the offending value.
  - Loud NO-DATA: empty store/filter, missing/corrupt DB, degraded reader,
    privacy violation, or 0 rows after filters exit ``2`` (``EXIT_NO_DATA``),
    emit a loud ``NO-DATA:`` diagnostic to stderr plus a JSON summary to stdout,
    and never create or overwrite the output JSONL file.

Exit codes:
  0  OK — JSONL written atomically to ``--output`` and summary printed to stdout.
  1  ERROR — invalid arguments or output I/O failure.
  2  NO-DATA — no exportable rows or degraded read; output file untouched.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, TextIO

from vesma.config import load_settings
from vesma.metrics.pairs import (
    PAIR_CLASSES,
    PAIR_ROWS_DEFAULT_LIMIT,
    PAIR_ROWS_MAX_LIMIT,
    pair_rows,
)
from vesma.metrics.schema import SIDECAR_FILENAME

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NO_DATA = 2

_DIGEST_RE = re.compile(r"^[0-9a-f]{16}$")

#: Exact row key set emitted by ``vesma.metrics.pairs.pair_rows``.
EXPECTED_ROW_KEYS: frozenset[str] = frozenset(
    {
        "metrics_id",
        "assemble_ts",
        "session",
        "project",
        "agent",
        "mode",
        "query_source",
        "file_stem",
        "query_fingerprint",
        "query_term_fingerprints",
        "query_terms",
        "retention_days",
        "expires_at",
        "block_id",
        "memory_id",
        "block_source",
        "score",
        "tokens",
        "has_report",
        "reports",
        "wrong_tool_reports",
        "touched",
        "pair_class",
    }
)


class _PrivacyContractError(Exception):
    """Raised when an upstream row violates the digest/key-set contract.

    Messages MUST stay value-free so offending raw text is never echoed.
    """


class _ReadOnlySidecar:
    """Minimal read-only SQLite adapter accepted by ``pair_rows(store)``.

    ``pair_rows`` reads solely through ``store._conn()``. Using a dedicated
    ``mode=ro`` + ``PRAGMA query_only = ON`` adapter guarantees that offline
    exports never create missing DB files, never write ``.hkey``, never run
    DDL, and never mutate the live WAL/DB files.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._conn_obj: sqlite3.Connection | None = None
        self._opened = False
        self._closed = False

    def _conn(self) -> sqlite3.Connection | None:
        if self._closed:
            return None
        if self._opened:
            return self._conn_obj
        self._opened = True
        if not self.db_path.exists() or not self.db_path.is_file():
            return None
        conn: sqlite3.Connection | None = None
        try:
            uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
        except (sqlite3.Error, OSError):
            if conn is not None:
                with suppress(sqlite3.Error):
                    conn.close()
            return None
        self._conn_obj = conn
        return conn

    def close(self) -> None:
        self._closed = True
        if self._conn_obj is not None:
            with suppress(sqlite3.Error):
                self._conn_obj.close()
            self._conn_obj = None

    def __enter__(self) -> _ReadOnlySidecar:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def resolve_default_sidecar_path() -> Path:
    """Resolve the canonical ``metrics.sqlite`` path without side effects."""
    env_data_dir = os.environ.get("VESMA_DATA_DIR", "").strip()
    if env_data_dir:
        base_dir = Path(env_data_dir).expanduser().resolve()
        return Path(base_dir, SIDECAR_FILENAME)
    settings = load_settings()
    settings.resolve_paths()
    data_dir = Path(str(settings.vesma.data_dir))
    return Path(data_dir, SIDECAR_FILENAME)


def _empty_pair_counts() -> dict[str, int]:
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


def _empty_by_class() -> dict[str, int]:
    return {cls: 0 for cls in PAIR_CLASSES}


def _is_valid_digest(value: Any) -> bool:
    return isinstance(value, str) and _DIGEST_RE.fullmatch(value) is not None


def _sanitize_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Project and validate one ``pair_rows`` record (fail-closed on drift)."""
    qfp = row.get("query_fingerprint")
    if qfp is not None and not _is_valid_digest(qfp):
        raise _PrivacyContractError("invalid query_fingerprint shape")

    qtfp = row.get("query_term_fingerprints")
    if not isinstance(qtfp, list) or not all(_is_valid_digest(item) for item in qtfp):
        raise _PrivacyContractError("invalid query_term_fingerprints shape")

    qterms = row.get("query_terms")
    if qterms is not None and (
        not isinstance(qterms, int) or isinstance(qterms, bool) or qterms < 0
    ):
        raise _PrivacyContractError("invalid query_terms shape")

    pair_class = row.get("pair_class")
    if not isinstance(pair_class, str) or pair_class not in PAIR_CLASSES:
        raise _PrivacyContractError("invalid pair_class value")

    missing = EXPECTED_ROW_KEYS - row.keys()
    if missing:
        raise _PrivacyContractError("incomplete pair row")

    # Project strictly onto the allowlisted key set — any unexpected key
    # (such as a raw query field) is structurally dropped.
    return {key: row[key] for key in EXPECTED_ROW_KEYS}


def _write_jsonl_atomic(output_path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    """Write homogeneous JSONL atomically via a same-directory temp file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=".r17_export_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            for row in rows:
                handle.write(json.dumps(row, sort_keys=True, ensure_ascii=False))
                handle.write("\n")
            handle.flush()
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink()
        raise


def _build_summary(
    *,
    status: str,
    reasons: list[str],
    db_path: Path,
    output_path: Path,
    retention_days: int,
    truncated: bool,
    counts: Mapping[str, int],
    exported_rows: int,
    filtered_out_rows: int,
    with_query_identity: int,
    without_query_identity: int,
    by_pair_class: Mapping[str, int],
) -> dict[str, Any]:
    return {
        "status": status,
        "reasons": reasons,
        "db": str(db_path),
        "output": str(output_path),
        "retention_days": retention_days,
        "truncated": truncated,
        "counts": dict(counts),
        "exported_rows": exported_rows,
        "filtered_out_rows": filtered_out_rows,
        "with_query_identity": with_query_identity,
        "without_query_identity": without_query_identity,
        "by_pair_class": dict(by_pair_class),
    }


def _normalize_pair_classes(pair_classes: Iterable[str] | None) -> frozenset[str] | None:
    if pair_classes is None:
        return None
    normalized = frozenset(pair_classes)
    unknown = sorted(normalized - set(PAIR_CLASSES))
    if unknown:
        raise ValueError(f"unknown pair_class filter: {', '.join(unknown)}")
    return normalized


def export_corpus(
    db_path: Path,
    output_path: Path,
    *,
    project: str | None = None,
    session: str | None = None,
    limit: int = PAIR_ROWS_DEFAULT_LIMIT,
    pair_classes: Iterable[str] | None = None,
    closed_only: bool = False,
    require_identity: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Export the R17.1 pair corpus from ``db_path`` to ``output_path`` (JSONL).

    Returns ``(exit_code, summary_dict)`` and never raises on store degradation.
    """
    db_path = Path(db_path)
    output_path = Path(output_path)

    if (
        not isinstance(limit, int)
        or isinstance(limit, bool)
        or not (1 <= limit <= PAIR_ROWS_MAX_LIMIT)
    ):
        return (
            EXIT_ERROR,
            _build_summary(
                status="ERROR",
                reasons=[f"limit must be an integer between 1 and {PAIR_ROWS_MAX_LIMIT}"],
                db_path=db_path,
                output_path=output_path,
                retention_days=0,
                truncated=False,
                counts=_empty_pair_counts(),
                exported_rows=0,
                filtered_out_rows=0,
                with_query_identity=0,
                without_query_identity=0,
                by_pair_class=_empty_by_class(),
            ),
        )

    try:
        class_filter = _normalize_pair_classes(pair_classes)
    except ValueError as exc:
        return (
            EXIT_ERROR,
            _build_summary(
                status="ERROR",
                reasons=[str(exc)],
                db_path=db_path,
                output_path=output_path,
                retention_days=0,
                truncated=False,
                counts=_empty_pair_counts(),
                exported_rows=0,
                filtered_out_rows=0,
                with_query_identity=0,
                without_query_identity=0,
                by_pair_class=_empty_by_class(),
            ),
        )

    with _ReadOnlySidecar(db_path) as sidecar:
        result = pair_rows(sidecar, project=project, session=session, limit=limit)

    raw_counts = result.get("counts")
    counts: dict[str, int] = (
        {k: int(v) for k, v in raw_counts.items() if isinstance(k, str) and isinstance(v, int)}
        if isinstance(raw_counts, Mapping)
        else _empty_pair_counts()
    )
    retention_days = int(result.get("retention_days") or 0)
    truncated = bool(result.get("truncated", False))
    raw_reasons = result.get("reasons")
    reasons: list[str] = [str(r) for r in raw_reasons] if isinstance(raw_reasons, list) else []

    if result.get("status") != "OK" or not isinstance(result.get("rows"), list):
        if not reasons:
            reasons = ["pair corpus reader returned NO-DATA"]
        return (
            EXIT_NO_DATA,
            _build_summary(
                status="NO-DATA",
                reasons=reasons,
                db_path=db_path,
                output_path=output_path,
                retention_days=retention_days,
                truncated=truncated,
                counts=counts,
                exported_rows=0,
                filtered_out_rows=0,
                with_query_identity=0,
                without_query_identity=0,
                by_pair_class=_empty_by_class(),
            ),
        )

    exported_rows: list[dict[str, Any]] = []
    filtered_out = 0
    with_identity = 0
    without_identity = 0
    by_class = _empty_by_class()

    try:
        for raw_row in result["rows"]:
            if not isinstance(raw_row, Mapping):
                raise _PrivacyContractError("non-mapping pair row")
            clean = _sanitize_row(raw_row)
            if class_filter is not None and clean["pair_class"] not in class_filter:
                filtered_out += 1
                continue
            if closed_only and not clean["has_report"]:
                filtered_out += 1
                continue
            has_identity = clean["query_fingerprint"] is not None
            if require_identity and not has_identity:
                filtered_out += 1
                continue
            exported_rows.append(clean)
            by_class[str(clean["pair_class"])] += 1
            if has_identity:
                with_identity += 1
            else:
                without_identity += 1
    except _PrivacyContractError as exc:
        return (
            EXIT_NO_DATA,
            _build_summary(
                status="NO-DATA",
                reasons=[f"privacy/digest contract violation: {exc}"],
                db_path=db_path,
                output_path=output_path,
                retention_days=retention_days,
                truncated=truncated,
                counts=counts,
                exported_rows=0,
                filtered_out_rows=0,
                with_query_identity=0,
                without_query_identity=0,
                by_pair_class=_empty_by_class(),
            ),
        )

    if not exported_rows:
        if require_identity and result["rows"]:
            filter_reasons = ["no rows carried keyed query identity (recall.query_fingerprint)"]
        else:
            filter_reasons = ["no rows remained after export filters"]
        return (
            EXIT_NO_DATA,
            _build_summary(
                status="NO-DATA",
                reasons=filter_reasons,
                db_path=db_path,
                output_path=output_path,
                retention_days=retention_days,
                truncated=truncated,
                counts=counts,
                exported_rows=0,
                filtered_out_rows=filtered_out,
                with_query_identity=0,
                without_query_identity=0,
                by_pair_class=_empty_by_class(),
            ),
        )

    try:
        _write_jsonl_atomic(output_path, exported_rows)
    except OSError as exc:
        return (
            EXIT_ERROR,
            _build_summary(
                status="ERROR",
                reasons=[f"output write failed: {type(exc).__name__}"],
                db_path=db_path,
                output_path=output_path,
                retention_days=retention_days,
                truncated=truncated,
                counts=counts,
                exported_rows=0,
                filtered_out_rows=filtered_out,
                with_query_identity=0,
                without_query_identity=0,
                by_pair_class=_empty_by_class(),
            ),
        )

    return (
        EXIT_OK,
        _build_summary(
            status="OK",
            reasons=[],
            db_path=db_path,
            output_path=output_path,
            retention_days=retention_days,
            truncated=truncated,
            counts=counts,
            exported_rows=len(exported_rows),
            filtered_out_rows=filtered_out,
            with_query_identity=with_identity,
            without_query_identity=without_identity,
            by_pair_class=by_class,
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="r17_corpus_export",
        description=(
            "Offline read-only JSONL export of the VESMA-R17.1 pair corpus "
            "(keyed digests, opaque ids, slugs, counters only)."
        ),
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to metrics.sqlite sidecar (default: resolved Vesma data_dir/metrics.sqlite).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True,
        help="Destination JSONL path (written atomically only on status=OK).",
    )
    parser.add_argument(
        "--project",
        type=str,
        default=None,
        help="Optional exact project slug filter.",
    )
    parser.add_argument(
        "--session",
        type=str,
        default=None,
        help="Optional exact session id filter.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=PAIR_ROWS_DEFAULT_LIMIT,
        help=(
            f"Maximum pair rows fetched from pair_rows "
            f"(1..{PAIR_ROWS_MAX_LIMIT}, default: {PAIR_ROWS_DEFAULT_LIMIT})."
        ),
    )
    parser.add_argument(
        "--pair-class",
        dest="pair_classes",
        action="append",
        choices=list(PAIR_CLASSES),
        default=None,
        help="Filter exported rows by pair_class (repeatable).",
    )
    parser.add_argument(
        "--closed-only",
        action="store_true",
        help="Export only closed-loop rows (has_report=true; excludes unclosed).",
    )
    parser.add_argument(
        "--require-identity",
        action="store_true",
        help="Export only rows carrying keyed query identity (query_fingerprint != null).",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    db_path = args.db if args.db is not None else resolve_default_sidecar_path()
    code, summary = export_corpus(
        db_path,
        args.output,
        project=args.project,
        session=args.session,
        limit=args.limit,
        pair_classes=args.pair_classes,
        closed_only=args.closed_only,
        require_identity=args.require_identity,
    )

    out_stream.write(json.dumps(summary, sort_keys=True, ensure_ascii=False))
    out_stream.write("\n")
    out_stream.flush()

    if code == EXIT_NO_DATA:
        reasons_text = "; ".join(summary.get("reasons") or ["no data"])
        err_stream.write(f"NO-DATA: {reasons_text} (db={db_path})\n")
        err_stream.flush()
    elif code == EXIT_ERROR:
        reasons_text = "; ".join(summary.get("reasons") or ["export error"])
        err_stream.write(f"ERROR: {reasons_text}\n")
        err_stream.flush()

    return code


if __name__ == "__main__":
    raise SystemExit(main())
