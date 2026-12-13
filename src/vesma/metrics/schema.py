"""Born-final sidecar schema — the allowlist is the whole contract.

Phase A/A2 (docs/architecture.md §2; ADR-0026 vesma C1-C5). The metrics
sqlite sidecar is created with this FINAL schema on first open — no
migrations exist, by decision D-0002 (a sidecar with migrations would
re-create the very operational risk (migration trains) that the
sidecar exists to avoid).

Privacy is by structure, not by filter (ADR-0026):
  - no column anywhere may hold raw text: the recall ``query`` is never
    persisted, ``file`` is stored as a stem only, memory ``content`` never
    leaves the assemble pipeline;
  - the verb ledger has no session/principal columns — forever (C3);
  - content fingerprints are keyed HMAC under a per-install random key
    that is never stored in the sidecar (plain hashes of governance-class
    content are banned, CWE-759);
  - ``meta_json`` values pass an allowlist fail-closed (C5): unknown key
    → the write is refused, never silently dropped.
"""

# ── PROVENANCE ────────────────────────────────────────────────────────
# Vendored from mnemos-vitals main (phase A2, 2026-09-22). Master copy
# + methodology: /var/home/abyss/LABs/Projects/Project-Vesma/vesma-vitals. Sync rule:
# changes land there first, then are ported in the same wave
# (drift-guard tests on both sides must stay green).

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

SIDECAR_FILENAME = "metrics.sqlite"

#: Retention policy (days). Raw verb rows are cheap to lose; the hourly
#: rollup outlives them; the assemble family is the analysis corpus.
#: The awareness shadow events ride the assemble-family horizon (the
#: wave 0/1 funnel reads them over weeks, not months).
RETENTION_DAYS: dict[str, int] = {
    "verb_metrics": 30,
    "verb_metrics_hourly": 400,
    "assemble_metrics": 90,
    "injection_blocks": 90,
    "usage_reports": 90,
    "awareness_events": 90,
    #: nhi-15 (money baseline, 2026-10-08): the money baseline window is
    #: longitudinal by definition (the 2026-10-09 tick) — rides the same
    #: 400-day horizon as the hourly rollup.
    "turn_usage": 400,
    #: CodeMode wave 0 (spec 2026-12-01 §4.3): the run/alarm ledger and the
    #: shadow coverage corpus ride the assemble-family horizon (90 days) —
    #: the classification baseline (M2) reads weeks, not months.
    "codemode_events": 90,
    "codemode_coverage": 90,
    #: CodeMode B1.3 (ADR-0053 §Контролы B п.3): the channel-completeness
    #: ledger (client n-signals + the reconcile verdicts) rides the same
    #: assemble-family horizon — drift triage reads weeks, not months.
    "codemode_channel": 90,
    #: Health-check wave (card 5a3651de): the per-probe run history rides
    #: the assemble-family horizon — trend rendering reads weeks, not
    #: months, and every probe row is re-derivable by re-running the check.
    "health_check_runs": 90,
}


@dataclass(frozen=True)
class Column:
    name: str
    decl: str

    @property
    def is_integer_pk(self) -> bool:
        return "INTEGER PRIMARY KEY" in self.decl


@dataclass(frozen=True)
class TableSchema:
    name: str
    columns: tuple[Column, ...]

    @property
    def column_names(self) -> frozenset[str]:
        return frozenset(c.name for c in self.columns)

    @property
    def create_sql(self) -> str:
        body = ",\n    ".join(f"{c.name} {c.decl}" for c in self.columns)
        return f"CREATE TABLE IF NOT EXISTS {self.name} (\n    {body}\n)"


def _table(name: str, *cols: tuple[str, str]) -> TableSchema:
    return TableSchema(name=name, columns=tuple(Column(n, d) for n, d in cols))


# ── The five born-final tables ────────────────────────────────────────────────

#: Universal verb backbone — one row per call on any surface. C3: no
#: session/principal columns, ever; ``project``/``agent`` are slugs that
#: surface owners themselves declare, not principals.
VERB_METRICS = _table(
    "verb_metrics",
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("ts", "REAL NOT NULL"),
    ("surface", "TEXT NOT NULL CHECK (surface IN ('mcp','rest','background','cli'))"),
    ("verb", "TEXT NOT NULL"),
    ("status", "TEXT NOT NULL CHECK (status IN ('ok','error'))"),
    ("status_code", "INTEGER"),
    ("latency_ms", "REAL NOT NULL"),
    ("project", "TEXT"),
    ("agent", "TEXT"),
    ("meta_json", "TEXT"),
)

#: Hourly rollup — the only table the Prometheus exposer may read (survives
#: restarts; no per-event exposition). Percentiles are computed at rollup
#: time; ``avg`` is deliberately absent — means hide tails (§4).
VERB_HOURLY = _table(
    "verb_metrics_hourly",
    ("hour", "INTEGER NOT NULL"),  # unix epoch hours
    ("surface", "TEXT NOT NULL"),
    ("verb", "TEXT NOT NULL"),
    ("status", "TEXT NOT NULL"),
    ("project", "TEXT"),
    ("count", "INTEGER NOT NULL"),
    ("p50_ms", "REAL"),
    ("p95_ms", "REAL"),
    ("p99_ms", "REAL"),
    ("max_ms", "REAL"),
)

#: Specialized domain table of assemble calls (NOT a view over the ledger —
#: carries tokens, stage counts and keyed fingerprints). Linked to its verb
#: row when the call crossed a metered surface; the hook path may have no
#: verb row (hook-only writes are legit and the link stays NULL).
ASSEMBLE_METRICS = _table(
    "assemble_metrics",
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("verb_row_id", "INTEGER REFERENCES verb_metrics(id)"),
    ("session", "TEXT"),
    ("project", "TEXT NOT NULL"),
    ("agent", "TEXT"),
    ("ts", "REAL NOT NULL"),
    ("mode", "TEXT NOT NULL"),
    ("budget", "INTEGER NOT NULL"),
    ("tokens_estimated", "INTEGER NOT NULL"),
    ("blocks_count", "INTEGER NOT NULL"),
    ("blocks_refused", "INTEGER NOT NULL"),
    ("redactions", "INTEGER NOT NULL"),
    ("ccr_expanded", "INTEGER NOT NULL DEFAULT 0"),
    ("query_source", "TEXT NOT NULL CHECK (query_source IN ('explicit','derived'))"),
    ("file_stem", "TEXT"),
    ("stage_stats_json", "TEXT"),
    ("fingerprint", "TEXT"),  # keyed-HMAC of the assembled block text
)

#: One row per injected block — the composition plane (what the window was
#: made of). ``ccr_origin`` holds origin hashes of expanded markers; they
#: are already digests produced by the host, not sidecar secrets.
INJECTION_BLOCKS = _table(
    "injection_blocks",
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("metrics_id", "INTEGER NOT NULL REFERENCES assemble_metrics(id)"),
    ("block_id", "TEXT NOT NULL"),
    ("memory_id", "TEXT NOT NULL"),
    ("source", "TEXT NOT NULL"),
    ("score", "REAL NOT NULL"),
    ("tokens", "INTEGER NOT NULL"),
    ("ccr_origin", "TEXT"),
)

#: Phase C loop — one row per harness response. ``block_ids_touched_json``
#: is an allowlisted JSON array of opaque block ids, never text.
USAGE_REPORTS = _table(
    "usage_reports",
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("metrics_id", "INTEGER NOT NULL REFERENCES assemble_metrics(id)"),
    ("block_ids_touched_json", "TEXT"),
    ("tokens_out", "INTEGER"),
    ("wrong_tool_flag", "INTEGER"),
)

#: W2a (ADR-0035): native-heartbeat shadow events — one row per observed
#: contour fact (peer_write / delta_available / heartbeat_delivery /
#: heartbeat_suppressed / tool_call / conflict_hint_emitted). Vesma-wave
#: addition (not part of the mnemos-vitals vendored surface): additive
#: table in the born-final sidecar — ``CREATE TABLE IF NOT EXISTS`` in
#: the connect script, so existing sidecars gain it on their next open,
#: no migration machinery. ZERO PEER CONTENT (CWE-359):
#: ``project``/``agent``/``session`` carry the CALLER's identity slugs
#: (surface-declared, not principals), and ``meta_json`` passes the
#: awareness allowlist below — tool ids, int counters, state/reason
#: enums and server-side cursor timestamps. Peer agent ids, goals and
#: record text never land here (the verb-ledger C3 posture: awareness
#: events add the session the ADR-0035 funnel needs, nothing else).
AWARENESS_EVENTS = _table(
    "awareness_events",
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("ts", "REAL NOT NULL"),
    (
        "kind",
        "TEXT NOT NULL CHECK (kind IN ('peer_write','delta_available',"
        "'heartbeat_delivery','heartbeat_suppressed','tool_call',"
        "'conflict_hint_emitted'))",
    ),
    ("project", "TEXT"),
    ("agent", "TEXT"),
    ("session", "TEXT"),
    ("meta_json", "TEXT"),
)

#: Legal ``kind`` values (mirrored from the born-final CHECK for cheap
#: refusal before the write — the ``SURFACES`` precedent).
AWARENESS_EVENT_KINDS: tuple[str, ...] = (
    "peer_write",
    "delta_available",
    "heartbeat_delivery",
    "heartbeat_suppressed",
    "tool_call",
    "conflict_hint_emitted",
)

# ── nhi-15 (2026-10-08): the money plane — additive born-final tables ─────────
#
# Vesma-wave additions (the ``AWARENESS_EVENTS`` precedent: additive
# ``CREATE TABLE IF NOT EXISTS`` in the connect script, so EXISTING
# sidecars gain them on their next open — no migration machinery, the
# D-0002 rule). Two tables:

#: One row per HARNESS TURN (one user request → one model answer, the
#: billing unit of record). The harness-side ``turn_usage`` (ZCode
#: db.sqlite, 6.0.0 era) already proves the shape: input_tokens is the
#: CUMULATIVE billed input of the turn (history is re-read every
#: request) — that is what providers bill, so it is what the money
#: baseline counts. ``cached_read_tokens`` is carried FROM BIRTH (the
#: nhi-15 v1 requirement: providers report cached input; when a write
#: path lands, the cached share is already ledgerable — no ALTER TABLE
#: train). ``model`` is the turn's DOMINANT model by input tokens when
#: the harness splits a turn across models (nullable — multi-model
#: attribution stays with the harness's model-level ledger).
#: ``cached_write_tokens`` is stored for the future cache-write rate
#: (Z.AI storage is limited-time free) but NOT billed in v1.
#: PRIVACY: ids and integer counters only — no prompt, no output text
#: (the C3 posture of the whole sidecar).
TURN_USAGE = _table(
    "turn_usage",
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("session", "TEXT"),
    ("turn_id", "TEXT"),
    # nhi-15 wave 1 (2026-10-08): harness attribution — WHICH harness
    # produced the turn (owner directive: the store must stay independent
    # of any one harness's ledger, and money baselines must be comparable
    # ACROSS harnesses). 'unknown' keeps legacy rows meaningful without a
    # backfill; wave-0 sidecars gain the columns via the idempotent
    # ALTER migration below (``migrate_turn_usage_harness``).
    ("harness_id", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("project", "TEXT"),  # caller-declared slug (the verb-ledger convention)
    ("agent", "TEXT"),
    ("ts", "REAL NOT NULL"),  # unix epoch SECONDS (sidecar convention)
    (
        "status",
        "TEXT NOT NULL DEFAULT 'completed'"
        " CHECK (status IN ('completed','error','cancelled','other'))",
    ),
    ("model", "TEXT"),
    ("input_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("cached_read_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("cached_write_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("output_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("reasoning_tokens", "INTEGER NOT NULL DEFAULT 0"),
    # CodeMode wave 0 (M2/M3): the HARNESS-reported number of model requests
    # in the turn. Optional (NULL = the harness did not report it — legal
    # forever); the dedupe index is untouched. One metric = one surface: the
    # count lives HERE (billing-adjacent, harness-supplied), never derived
    # server-side.
    ("requests", "INTEGER"),
)

#: Legal ``turn_usage.status`` values (mirrored from the CHECK — the
#: ``SESSION_TYPES`` precedent: cheap refusal before the write).
TURN_STATUSES: tuple[str, ...] = ("completed", "error", "cancelled", "other")

#: Deduplication — one row per (harness, session, turn). Created by
#: :func:`migrate_turn_usage_harness` (NOT in ``INDEXES_SQL``: the flat
#: SCHEMA_SQL pass runs before the column migration, and a wave-0 table
#: without ``harness_id`` would fail the index create and take the whole
#: connect down). NULL session/turn_id never collide (SQLite NULL
#: semantics), but the write path requires both, so replayed signals
#: dedup exactly.
TURN_USAGE_DEDUPE_INDEX_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_turn_dedupe ON turn_usage(harness_id, session, turn_id)"
)

#: Wave-0 sidecars carry ``turn_usage`` WITHOUT the harness columns; the
#: additive ALTER set below brings them onto the born-final shape
#: (idempotent: each column is added only when ``PRAGMA table_info``
#: lacks it).
TURN_USAGE_HARNESS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("harness_id", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("project", "TEXT"),
    ("agent", "TEXT"),
)

#: CodeMode wave 0: sidecars opened before the ``requests`` column existed
#: gain it through the SAME idempotent additive-ALTER pass (nullable —
#: legacy rows stay NULL, which is a legal state forever).
TURN_USAGE_REQUESTS_COLUMN: tuple[str, str] = ("requests", "INTEGER")

#: Operator-assigned session labels — the ``session_type`` axis of the
#: money baseline (task / chat / background). Rows are written ONLY by
#: the explicit ``vesma metrics session-type`` CLI (and tests); nothing
#: in the server writes here, so the table is NOT in ``RETENTION_DAYS``
#: (operator curation is not telemetry — TTL must never eat a label
#: the owner set by hand).
SESSION_LABELS = _table(
    "session_labels",
    ("session", "TEXT PRIMARY KEY"),
    (
        "session_type",
        "TEXT NOT NULL DEFAULT 'unclassified'"
        " CHECK (session_type IN ('task','chat','background','unclassified'))",
    ),
    ("updated_ts", "REAL NOT NULL"),
    ("updated_by", "TEXT"),  # e.g. 'cli', 'harness:zcode' — provenance slug
)

#: Legal ``session_type`` values (mirrored from the CHECK — cheap
#: refusal before the write).
SESSION_TYPES: tuple[str, ...] = ("task", "chat", "background", "unclassified")

#: Harness-agnostic default for unlabeled sessions.
SESSION_TYPE_DEFAULT = "unclassified"


# ── CodeMode wave 0 (spec 2026-12-01 §4.3/§5): the run/alarm ledger + the ──────
# ── shadow coverage corpus — additive born-final tables, the AWARENESS_EVENTS ──
# ── precedent (``CREATE TABLE IF NOT EXISTS`` in the connect script, so        ──
# ── EXISTING sidecars gain them on their next open — no migration machinery).  ──
#
# ``codemode_events`` is the RATIFIED hocitelь shape (spec §4.3): kind, run_id,
# verb, latency_ms, output_chars_post_cap, scan_redactions, meta_json — NO
# session/principal columns, ever (the verb-ledger C3 posture; run_id is the
# only correlation handle). The ``kind`` enum carries the nine RATIFIED kinds
# (run/tool_call/fallback/cap_violation/scan_refuse/native_crash/egress_attempt/
# kill_switch/run_reaped) plus ONE minimal diagnostic extension the ratified
# wave-0 dictionary itself demands: ``assemble_candidates`` — the M10a
# (raw_context_tokens, assemble half) carrier. No ratified kind fits a
# per-assemble diagnostic, and M10 collection is ratified for wave 0; the committee
# itself set the minimal-extension precedent when it widened the enum for the
# security alarms. ``tool_call`` doubles as the M10b carrier (harness-side
# pre-CCR output sizes): those rows carry ``run_id = NULL`` (no sandbox run),
# wave-1 sandbox calls carry the run's run_id — the two M10b-era semantics
# never mix inside one denominator.
CODEMODE_EVENTS = _table(
    "codemode_events",
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("ts", "REAL NOT NULL"),
    (
        "kind",
        "TEXT NOT NULL CHECK (kind IN ('run','tool_call','fallback','cap_violation',"
        "'scan_refuse','native_crash','egress_attempt','kill_switch','run_reaped',"
        "'assemble_candidates'))",
    ),
    ("run_id", "TEXT"),
    ("verb", "TEXT"),
    ("latency_ms", "REAL"),
    ("output_chars_post_cap", "INTEGER"),
    ("scan_redactions", "INTEGER"),
    ("meta_json", "TEXT"),
)

#: Legal ``codemode_events.kind`` values (mirrored from the born-final CHECK —
#: the ``AWARENESS_EVENT_KINDS`` precedent: cheap refusal before the write).
CODEMODE_EVENT_KINDS: tuple[str, ...] = (
    "run",
    "tool_call",
    "fallback",
    "cap_violation",
    "scan_refuse",
    "native_crash",
    "egress_attempt",
    "kill_switch",
    "run_reaped",
    "assemble_candidates",
)

#: C5 twin for ``codemode_events.meta_json`` — fail-closed allowlist. Wave-0
#: writers: the M10 diagnostics (``tokens_est``, int, the render tokenizer's
#: estimate — the "honest ledger" precedent) and the fallback reason enum
#: (the §4.1 seam classes, checked against :data:`CODEMODE_RUN_REASONS`).
#: Wave-1 writers extend THIS set with their own wave — never silently.
#: Wave-2 additions: ``cached``/``late`` (bools — the idempotency-cache hit
#: marker and the post-abort late-completion mutation marker of the
#: partiality taxonomy) and ``stop_reason`` (the GRANULAR stop slug
#: alongside the coarse envelope-class ``reason``: which mechanism exactly
#: stopped the run — the wave-2 security-review minor (b)).
#: B1.2 addition (ADR-0053 §Контролы B): ``skip_reason`` (the typed B1
#: transport skip enum — :data:`CODEMODE_SKIP_REASONS`; the skip journal
#: the channel reconciliation job counts) and ``seq`` (a process-local
#: monotonic int ordering the skip rows within one ledger — the
#: ``tokens_est`` int-only precedent).
CODEMODE_META_ALLOWLIST: frozenset[str] = frozenset(
    {
        "tokens_est",  # int, same tokenizer as the render (honest ledger)
        "reason",  # fallback reason enum (the §4.1 error classes)
        "cached",  # bool — the answer came from the idempotency cache
        "late",  # bool — a mutation whose dispatch outlived its run
        "stop_reason",  # granular stop slug (CODEMODE_STOP_REASONS)
        "skip_reason",  # B1 transport skip enum (CODEMODE_SKIP_REASONS)
        "seq",  # int — process-local monotonic skip sequence
    }
)

#: The A-4 / §4.1 run-result error classes — born-final enum domain for the
#: ``reason`` meta key. Owned HERE (the C5 gate lives in this module) and
#: re-exported by :mod:`vesma.codemode` (the seam's type surface).
CODEMODE_RUN_REASONS: tuple[str, ...] = (
    "sandbox_missing",
    "protocol_error",
    "cap_violation",
    "scan_refuse",
    "kill_switch",
    "internal",
)

#: The GRANULAR stop slugs — the wave-2 ``stop_reason`` meta domain (the
#: security-review minor (b): the latch row keeps the envelope class in
#: ``reason`` and gains WHY exactly it tripped). Closed set: the two
#: security trips (allowlist egress, secret scan), the native-crash alarm,
#: the M5 journal-missing incident (a mutation without its ledger line) and
#: the M6 POLICY autostop (the corridor stop — deliberately NOT a
#: kill-switch trip, it is a policy corridor, not a security alarm).
CODEMODE_STOP_REASONS: tuple[str, ...] = (
    "egress_attempt",
    "scan_refuse",
    "native_crash",
    "journal_missing",
    "m6_stage_stop",
)

#: The B1 transport skip reasons (ADR-0053 §Контролы B п.1, slice B1.2) —
#: the born-final ``skip_reason`` meta domain on ``kind='fallback'`` rows
#: written at the output-interception boundary. WHY each exists: the ADR
#: buys the B1 channel with a window of RAW passthrough, and every entry
#: into that window must be a TYPED, countable event («молчаливый
#: fail-open не акцептируем»). ``transport_error`` is RESERVED here for
#: the channel reconciliation job (wave B1.3) — the hooks/manager
#: writers of this wave never emit it themselves.
#: B1.5 addition (defect 1611406c): ``no_gain`` — the compression gain
#: does not justify the window duplicate: the output is below
#: ``hooks.min_output_chars`` (compression never attempted — the cheap
#: pre-check) or the achieved ``reduction_pct`` is below
#: ``hooks.min_reduction_pct`` (the compress ran, its compressed_text is
#: withheld). Same ledger discipline as every B1.2 slug: the fallback
#: row counts in the B1.3 reconcile's m-side and lands in its reasons
#: triage map (drift semantics unchanged).
CODEMODE_SKIP_REASONS: tuple[str, ...] = (
    "transport_error",
    "timeout",
    "over_cap",
    "scan_masked",
    "compress_off",
    "no_gain",
)

#: ``tokens_est`` / ``seq`` are integer-by-definition keys (strings
#: refused); ``seq`` is the B1.2 process-local monotonic skip sequence.
_CODEMODE_INT_ONLY_KEYS = frozenset({"tokens_est", "seq"})

#: Boolean-by-definition meta keys (the wave-2 markers) — a truthy int or
#: string is refused (the same strictness as ``tokens_est``).
_CODEMODE_BOOL_ONLY_KEYS = frozenset({"cached", "late"})


def validate_codemode_meta(meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """C5 gate for ``codemode_events.meta_json`` — the awareness twin.

    Returns the sanitised dict, or ``None`` when the meta must be REFUSED:
    unknown key, non-scalar value, non-finite float, an integer-by-definition
    key carrying a string, or a ``reason`` outside the born-final §4.1 enum.
    The caller logs the refusal — loud, never a silent drop, never fatal.
    """
    if meta is None:
        return {}
    if not isinstance(meta, dict):
        return None
    clean: dict[str, Any] = {}
    for key, value in meta.items():
        if key not in CODEMODE_META_ALLOWLIST:
            return None
        if key in _CODEMODE_INT_ONLY_KEYS:
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 10**9:
                return None
            clean[key] = value
        elif key == "reason":
            if value not in CODEMODE_RUN_REASONS:
                return None
            clean[key] = value
        elif key == "stop_reason":
            if value not in CODEMODE_STOP_REASONS:
                return None
            clean[key] = value
        elif key == "skip_reason":
            if value not in CODEMODE_SKIP_REASONS:
                return None
            clean[key] = value
        elif key in _CODEMODE_BOOL_ONLY_KEYS:
            if not isinstance(value, bool):
                return None
            clean[key] = value
        elif value is None or isinstance(value, (bool, int)):
            clean[key] = value
        elif isinstance(value, float):
            if not math.isfinite(value):
                return None
            clean[key] = value
        else:
            return None
    return clean


#: Shadow coverage corpus (M11, A-6) — one row per CLASSIFIED TURN. This is
#: the assemble-family analysis corpus class, NOT a verb ledger: it carries
#: session/turn_id because M2's median ``requests_per_turn`` line must join
#: coverage verdicts to ``turn_usage`` rows (one metric = one surface: the
#: verdict lives HERE, the requests count lives in turn_usage). ``rules_json``
#: is a JSON array over the CLOSED :data:`CODEMODE_RULE_NAMES` set — never
#: free text. No money values anywhere (A-6: shadow prints coverage, not
#: currency).
CODEMODE_COVERAGE = _table(
    "codemode_coverage",
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("ts", "REAL NOT NULL"),
    ("session", "TEXT"),
    ("turn_id", "TEXT"),
    ("project", "TEXT"),
    ("agent", "TEXT"),
    (
        "verdict",
        "TEXT NOT NULL CHECK (verdict IN ('modeable','non_modeable'))",
    ),
    ("classifier_version", "TEXT NOT NULL"),
    ("rules_json", "TEXT"),
    ("tool_calls", "INTEGER NOT NULL DEFAULT 0"),
    ("stubbable_calls", "INTEGER NOT NULL DEFAULT 0"),
    ("requests", "INTEGER"),
)

#: Legal ``codemode_coverage.verdict`` values (the CHECK mirror).
CODEMODE_COVERAGE_VERDICTS: tuple[str, ...] = ("modeable", "non_modeable")


# ── CodeMode B1.3 (ADR-0053 §Контролы B п.3): the n↔m channel ledger ──────────
# ── additive born-final table, the AWARENESS_EVENTS precedent (``CREATE       ──
# ── TABLE IF NOT EXISTS`` in the connect script, so EXISTING sidecars gain    ──
# ── it on their next open — no migration machinery, the D-0002 discipline).   ──
#
# One table, two row kinds:
#   * ``signal`` — one row per HARNESS client signal (the B1.1 wrapper's
#     per-session call counter chunk POSTed to ``POST /signals/tool-calls``):
#     ``ts`` (server receive time), ``seq`` (the client's process-local
#     monotonic signal number), ``count`` (n = client-attempted channel
#     entries in the client window), ``transport_errors`` (how many of them
#     never reached the core — POST failed/timed out/non-2xx), and
#     ``reasons_json`` (the client transport-failure class counts).
#     C3: NO identity columns — ``harness_id``/``session`` exist in the REST
#     body for the rate gate only and are never persisted (the verb-ledger
#     C3 posture).
#   * ``reconcile`` — one row per reconciliation pass of the B1.3 manager
#     job: the window ``(since_ts, ts]`` (``ts`` is the window END),
#     ``seq`` = the highest client signal number consumed in the window
#     (diagnostic watermark), ``n`` (sum of signal counts), ``m``
#     (server-processed ``tool_call``+``fallback`` rows), ``drift = n - m``,
#     ``reasons_json`` (the server-side ``skip_reason`` counts of the
#     window — the drift triage data), and ``verdict`` ('ok' | 'drift';
#     NULL on signal rows).
CODEMODE_CHANNEL = _table(
    "codemode_channel",
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("ts", "REAL NOT NULL"),
    (
        "kind",
        "TEXT NOT NULL CHECK (kind IN ('signal','reconcile'))",
    ),
    ("seq", "INTEGER"),
    ("count", "INTEGER"),
    ("transport_errors", "INTEGER"),
    ("since_ts", "REAL"),
    ("n", "INTEGER"),
    ("m", "INTEGER"),
    ("drift", "INTEGER"),
    ("reasons_json", "TEXT"),
    (
        "verdict",
        "TEXT CHECK (verdict IS NULL OR verdict IN ('ok','drift'))",
    ),
)

#: Legal ``codemode_channel.kind`` values (mirrored from the born-final
#: CHECK — the ``AWARENESS_EVENT_KINDS`` precedent: cheap refusal before
#: the write).
CODEMODE_CHANNEL_KINDS: tuple[str, ...] = ("signal", "reconcile")

#: Legal ``codemode_channel.verdict`` values (the CHECK mirror).
CODEMODE_CHANNEL_VERDICTS: tuple[str, ...] = ("ok", "drift")


# ── Health-check wave (card 5a3651de, Leg B): the run history table ───────────
# ── additive born-final table, the AWARENESS_EVENTS precedent (``CREATE       ──
# ── TABLE IF NOT EXISTS`` in the connect script, so EXISTING sidecars gain    ──
# ── it on their next open — no migration machinery, the D-0002 discipline).   ──
#
# One row per PROBE per health-check run; ``run_id`` groups the rows of one
# run (the correlation handle — the ``codemode_events`` posture). ``status``
# mirrors the probe contract's born-final four-state enum
# (``vesma.health.protocol.ProbeStatus``); ``metrics_json`` passes the
# structural fail-closed gate :func:`validate_health_metrics` (probe metric
# KEYS are open-ended by contract — the gate enforces SHAPE, not a fixed
# key set). C3: no session/principal columns — a probe result carries
# probe_id/surface, nothing that could identify a principal. ``detail`` is
# the probe's one human-readable line (secret-free by probe contract,
# shape-checked by the sink).

HEALTH_CHECK_RUNS = _table(
    "health_check_runs",
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("ts", "REAL NOT NULL"),
    ("run_id", "TEXT NOT NULL"),
    ("probe_id", "TEXT NOT NULL"),
    ("surface", "TEXT NOT NULL"),
    (
        "status",
        "TEXT NOT NULL CHECK (status IN ('ok','warn','fail','skip'))",
    ),
    ("latency_ms", "REAL NOT NULL"),
    ("metrics_json", "TEXT"),
    ("detail", "TEXT"),
)

#: Legal ``health_check_runs.status`` values (mirrored from the born-final
#: CHECK — the ``TURN_STATUSES`` precedent: cheap refusal before the write;
#: the same four states the probe contract pins).
HEALTH_CHECK_STATUSES: tuple[str, ...] = ("ok", "warn", "fail", "skip")

#: C5 twin for ``codemode_channel.reasons_json`` — the CLOSED key domain of
#: a reasons counter map. Two families share the set: the server-side skip
#: enum (:data:`CODEMODE_SKIP_REASONS` — the reconcile row's triage counts)
#: and the CLIENT transport-failure classes the B1.1 wrapper may report
#: (``timeout`` / ``connection_error`` / ``http_4xx`` / ``http_5xx``; the
#: catch-all ``transport_error`` is shared with the skip enum, where B1.2
#: reserves it for exactly this wave). Unknown key → the write is refused
#: (fail-closed, never silently dropped) — the same discipline as
#: :func:`validate_codemode_meta`.
CODEMODE_CHANNEL_REASON_KEYS: frozenset[str] = frozenset(
    {*CODEMODE_SKIP_REASONS, "connection_error", "http_4xx", "http_5xx"}
)


def validate_codemode_channel_reasons(reasons: dict[str, Any] | None) -> dict[str, int] | None:
    """C5 gate for ``codemode_channel.reasons_json`` — counter-map form.

    Returns the sanitised ``{slug: int}`` dict, or ``None`` when the map
    must be REFUSED: not a dict, more than 32 entries, a key outside
    :data:`CODEMODE_CHANNEL_REASON_KEYS`, or a value that is not an int in
    ``[0, 10**9]`` (bools refused — the ``tokens_est`` strictness). An
    empty/absent map is legal (``{}``).
    """
    if reasons is None:
        return {}
    if not isinstance(reasons, dict) or len(reasons) > 32:
        return None
    clean: dict[str, int] = {}
    for key, value in reasons.items():
        if not isinstance(key, str) or key not in CODEMODE_CHANNEL_REASON_KEYS:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10**9:
            return None
        if value:
            clean[key] = value
    return clean


#: Closed rule-name set for ``rules_json`` — the classifier v1 rules
#: (mirrored in :mod:`vesma.codemode`; the sink refuses anything outside).
CODEMODE_RULE_NAMES: tuple[str, ...] = (
    "excluded_class",
    "batch_calls",
    "repeat_calls",
    "default",
)


def sidecar_path(data_dir: Any) -> Any:
    """Resolve the sidecar's path under ``data_dir`` — the ONLY way code
    outside the vendored metrics package may reach for the file. The C1
    tripwire (``test_sidecar_referenced_only_by_metrics_package``)
    keeps the sidecar's NAME itself vendored: bug-report / backup /
    export / federation paths stay blind to the sidecar, and operator
    surfaces (the ``vesma metrics`` CLI) go through this helper.
    """
    from pathlib import Path

    return Path(data_dir) / SIDECAR_FILENAME


TABLE_SCHEMAS: dict[str, TableSchema] = {
    t.name: t
    for t in (
        VERB_METRICS,
        VERB_HOURLY,
        ASSEMBLE_METRICS,
        INJECTION_BLOCKS,
        USAGE_REPORTS,
        AWARENESS_EVENTS,
        TURN_USAGE,
        SESSION_LABELS,
        CODEMODE_EVENTS,
        CODEMODE_COVERAGE,
        CODEMODE_CHANNEL,
        HEALTH_CHECK_RUNS,
    )
}
TABLE_NAMES: tuple[str, ...] = tuple(TABLE_SCHEMAS)

INDEXES_SQL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_verb_ts ON verb_metrics(ts)",
    "CREATE INDEX IF NOT EXISTS idx_verb_surface_verb_ts ON verb_metrics(surface, verb, ts)",
    "CREATE INDEX IF NOT EXISTS idx_hourly_key"
    " ON verb_metrics_hourly(hour, surface, verb, status, project)",
    "CREATE INDEX IF NOT EXISTS idx_assemble_session_ts ON assemble_metrics(session, ts)",
    "CREATE INDEX IF NOT EXISTS idx_assemble_project_ts ON assemble_metrics(project, ts)",
    "CREATE INDEX IF NOT EXISTS idx_injection_metrics ON injection_blocks(metrics_id)",
    "CREATE INDEX IF NOT EXISTS idx_usage_metrics ON usage_reports(metrics_id)",
    "CREATE INDEX IF NOT EXISTS idx_awareness_kind_ts ON awareness_events(kind, ts)",
    "CREATE INDEX IF NOT EXISTS idx_awareness_project_ts ON awareness_events(project, ts)",
    "CREATE INDEX IF NOT EXISTS idx_turn_ts ON turn_usage(ts)",
    "CREATE INDEX IF NOT EXISTS idx_turn_session_ts ON turn_usage(session, ts)",
    "CREATE INDEX IF NOT EXISTS idx_codemode_kind_ts ON codemode_events(kind, ts)",
    "CREATE INDEX IF NOT EXISTS idx_codemode_coverage_ts ON codemode_coverage(ts)",
    "CREATE INDEX IF NOT EXISTS idx_codemode_channel_kind_ts ON codemode_channel(kind, ts)",
    "CREATE INDEX IF NOT EXISTS idx_health_runs_ts ON health_check_runs(ts)",
    "CREATE INDEX IF NOT EXISTS idx_health_runs_probe_ts ON health_check_runs(probe_id, ts)",
)

#: C5 — ``meta_json`` allowlist, fail-closed. Unknown key → the write is
#: refused with a warning, never silently dropped. Values are validated to
#: be scalar/JSON-safe by the sink before they ever reach SQLite.
META_ALLOWLIST: frozenset[str] = frozenset(
    {
        "error_type",  # exception CLASS name only — text never
        "budget",  # mcp-only: the requested budget
        "retry",  # int, background surfaces
        "exit_code",  # int, CLI surface
        "queue_depth",  # int, processor/federation points
        "items",  # int count, background points
        "rule_id",  # scanner/watcher rule identifier (id, not text)
        "detector",  # scanner detector NAME (id, not matched text)
        "peer_id",  # federation peer slug
        "trigger_code",  # federation pull code
        "counters",  # dict of small ints (e.g. ccr cleanup tallies)
    }
)

SCHEMA_SQL: tuple[str, ...] = tuple([*(t.create_sql for t in TABLE_SCHEMAS.values()), *INDEXES_SQL])


# ── SEC-4 (ADR-0035 cascade 2026-10-01): the awareness kind-CHECK migration ────

#: Marker substring that identifies the CURRENT awareness_events CHECK.
#: A sidecar whose ``sqlite_master.sql`` for the table lacks it carries
#: the wave-0 five-kind CHECK and is rebuilt onto the born-final shape.
_AWARENESS_KINDS_MARKER: str = "conflict_hint_emitted"

#: Rebuild-table name (the ``memory_edges_a0_rebuild`` pattern — a crash
#: before COMMIT can only leave this orphan, converged on the next open).
_AWARENESS_KINDS_REBUILD_TABLE: str = "awareness_events_sec4_rebuild"


def migrate_awareness_events_kinds(conn: Any) -> None:
    """Extend ``awareness_events`` onto the six-kind CHECK — sidecar twin
    of the main store's ``_migrate_a0_edges_kinds`` (ADR-0030 A0).

    SQLite CHECK constraints cannot be ALTERed, and the metrics sidecar
    gains ``CREATE TABLE IF NOT EXISTS`` updates only on FRESH files —
    an existing wave-0 sidecar would keep refusing the
    ``conflict_hint_emitted`` kind forever (SEC-4: the funnel event the
    ADR-0035 delivery notes list gets silently dropped by the sink's own
    fail-closed write). Detection is by the stored DDL text: fresh
    sidecars (created in the final shape by ``SCHEMA_SQL``) and
    already-migrated sidecars skip; a missing table is left to
    ``SCHEMA_SQL``.

    The rebuild is the create+copy+drop+rename sequence inside ONE
    explicit transaction (SQLite DDL is transactional): a crash before
    COMMIT rolls back to the intact legacy table and converges a
    possible orphan rebuild table first; a re-check inside the
    transaction keeps two racing thread-local connects from double
    rebuilding. ALL rows copy (every legacy kind is legal in the new
    enum — the 90-day awareness funnel must not lose its denominator).

    Raises whatever sqlite raises — the caller (``MetricsStore._conn``)
    degrades to "sidecar unavailable" the same way it does for any other
    bootstrap fault; telemetry never stops the host.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='awareness_events'"
    ).fetchone()
    if row is None or row[0] is None or _AWARENESS_KINDS_MARKER in str(row[0]):
        # Fresh/migrated/absent — converge a possible orphan and no-op.
        conn.execute(f"DROP TABLE IF EXISTS {_AWARENESS_KINDS_REBUILD_TABLE}")  # nosec B608
        conn.commit()
        return
    new_ddl = AWARENESS_EVENTS.create_sql.replace(
        f"CREATE TABLE IF NOT EXISTS {AWARENESS_EVENTS.name} (",
        f"CREATE TABLE {_AWARENESS_KINDS_REBUILD_TABLE} (",
    )
    try:
        conn.executescript(
            "BEGIN IMMEDIATE;\n"  # nosec B608 - static literal
            f"DROP TABLE IF EXISTS {_AWARENESS_KINDS_REBUILD_TABLE};\n"  # nosec B608
            + new_ddl.rstrip().rstrip(";")
            + ";\n"  # nosec B608 - derived from the static table schema
            + "INSERT INTO "
            + _AWARENESS_KINDS_REBUILD_TABLE  # nosec B608 - static copy stmt
            + " (id, ts, kind, project, agent, session, meta_json) "  # nosec B608 - static copy stmt
            "SELECT id, ts, kind, project, agent, session, meta_json "
            "FROM awareness_events;\n"
            "DROP TABLE awareness_events;\n"
            f"ALTER TABLE {_AWARENESS_KINDS_REBUILD_TABLE} RENAME TO awareness_events;\n"
            "COMMIT;"
        )
    except Exception:
        if getattr(conn, "in_transaction", False):
            conn.execute("ROLLBACK")
        raise
    # The rename orphans the rebuilt table from its indexes (they died
    # with the dropped legacy table) — re-assert the full index set
    # (idempotent IF NOT EXISTS, the post-rename re-exec of the A0
    # pattern).
    for stmt in INDEXES_SQL:
        conn.execute(stmt)
    conn.commit()


# ── nhi-15 wave 1: the turn_usage harness-attribution migration ───────────────


def migrate_turn_usage_harness(conn: Any) -> None:
    """Bring wave-0 ``turn_usage`` tables onto the harness-attribution
    shape — idempotent, additive, runs on EVERY sidecar open.

    Fresh sidecars are created in the final shape by ``SCHEMA_SQL``, so
    the PRAGMA check finds every column and the function costs one
    pragma + one ``CREATE UNIQUE INDEX IF NOT EXISTS`` no-op. Wave-0
    tables (born between the money-plane schema and this write path)
    gain ``harness_id``/``project``/``agent`` — and, since CodeMode
    wave 0, the nullable ``requests`` column (:data:`TURN_USAGE_REQUESTS_COLUMN`)
    — via ``ALTER TABLE ADD COLUMN`` — additive, row-preserving, and
    convergent under crashes (an interrupted ALTER rolls back whole; the
    next open re-checks).

    The dedup index is created HERE, not in ``INDEXES_SQL``: the flat
    SCHEMA_SQL pass runs before this migration, and a wave-0 table
    without ``harness_id`` would fail the index create and take the
    whole connect down.

    Raises whatever sqlite raises — the caller (``MetricsStore._conn``)
    degrades to "sidecar unavailable", same as every bootstrap fault.
    """
    cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(turn_usage)").fetchall()}
    if not cols:
        return  # absent — SCHEMA_SQL owns creation
    for name, decl in (*TURN_USAGE_HARNESS_COLUMNS, TURN_USAGE_REQUESTS_COLUMN):
        if name not in cols:
            # Static schema literals from the born-final table definition
            # (no user input can reach here).
            conn.execute(f"ALTER TABLE turn_usage ADD COLUMN {name} {decl}")  # nosec B608
    conn.execute(TURN_USAGE_DEDUPE_INDEX_SQL)


#: Security invariant inputs — the exposer computes these from gates and
#: canaries, never from non-fatal telemetry (RL-S4).
__all__ = [
    "AWARENESS_EVENT_KINDS",
    "AWARENESS_META_ALLOWLIST",
    "CODEMODE_COVERAGE",
    "CODEMODE_COVERAGE_VERDICTS",
    "CODEMODE_EVENTS",
    "CODEMODE_EVENT_KINDS",
    "CODEMODE_META_ALLOWLIST",
    "CODEMODE_RULE_NAMES",
    "CODEMODE_RUN_REASONS",
    "CODEMODE_SKIP_REASONS",
    "CODEMODE_STOP_REASONS",
    "HEALTH_CHECK_RUNS",
    "HEALTH_CHECK_STATUSES",
    "META_ALLOWLIST",
    "RETENTION_DAYS",
    "SCHEMA_SQL",
    "SESSION_LABELS",
    "SESSION_TYPES",
    "SESSION_TYPE_DEFAULT",
    "SIDECAR_FILENAME",
    "TABLE_NAMES",
    "TABLE_SCHEMAS",
    "TURN_STATUSES",
    "TURN_USAGE",
    "TURN_USAGE_DEDUPE_INDEX_SQL",
    "TURN_USAGE_HARNESS_COLUMNS",
    "TURN_USAGE_REQUESTS_COLUMN",
    "sidecar_path",
]


# ── C5 meta gate (pure, enforced before any verb write) ──────────────────────

#: ``error_type`` must look like an exception CLASS name — exception text
#: never enters the sidecar.
_ERROR_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,63}$")
#: ``counters`` keys are identifier-capped (N4 — same drift-leak class the
#: stats projection closed).
_COUNTER_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")

_META_STR_LIMIT = 64
#: Keys whose values are integers by definition — strings refused.
_INT_ONLY_KEYS = frozenset({"exit_code", "retry", "queue_depth", "items", "budget"})


def validate_meta(meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """C5 gate for verb ``meta_json`` — fail-closed, enforced.

    Returns the sanitised dict, or ``None`` when the meta must be
    REFUSED: unknown key (not in ``META_ALLOWLIST``), non-scalar value,
    non-finite float, over-long string, ``error_type`` that is not a
    class name, or a ``counters`` dict with bad keys/sizes. The caller
    logs the refusal — loud, never a silent drop, never fatal to the
    host.
    """
    if meta is None:
        return {}
    if not isinstance(meta, dict):
        return None
    clean: dict[str, Any] = {}
    for key, value in meta.items():
        if key not in META_ALLOWLIST:
            return None
        if key == "counters":
            # check BEFORE the scalar branch: bool/int would otherwise slip
            # past the dict validation (m6)
            if (
                not isinstance(value, dict)
                or len(value) > 16
                or not all(isinstance(k, str) and _COUNTER_KEY_RE.match(k) for k in value)
                or not all(
                    isinstance(v, int) and not isinstance(v, bool) and abs(v) <= 10**12
                    for v in value.values()
                )
            ):
                return None
            clean[key] = dict(value)
        elif value is None or isinstance(value, (bool, int)):
            clean[key] = value
        elif isinstance(value, float):
            if not math.isfinite(value):  # NaN/inf: json would emit garbage
                return None
            clean[key] = value
        elif isinstance(value, str) and len(value) <= _META_STR_LIMIT:
            if key == "error_type" and not _ERROR_TYPE_RE.match(value):
                return None
            if key in _INT_ONLY_KEYS:
                return None  # integer-by-definition key carrying a string
            clean[key] = value
        else:
            return None
    return clean


# ── W2a (ADR-0035): the awareness-event meta gate ─────────────────────────────


#: C5 twin for ``awareness_events.meta_json`` — fail-closed allowlist.
#: Values are the heartbeat contour's observable facts only: the
#: canonical tool id, integer line/token counters, the calm|delta state
#: enum, the born-final suppression reason enum, and the server-side
#: cursor timestamps (high-water marks of the caller's own consumption —
#: never peer content). Keys outside this set refuse the WHOLE write.
AWARENESS_META_ALLOWLIST: frozenset[str] = frozenset(
    {
        "tool",  # canonical tool id (id, not text)
        "lines",  # int, rendered line count
        "tokens_est",  # int, same tokenizer as the render (honest ledger)
        "state",  # "calm" | "delta" (heartbeat_delivery)
        "cursor_before",  # server-side ISO cursor timestamp
        "cursor_after",
        "reason",  # suppression reason enum (heartbeat_suppressed)
    }
)

#: Enum domains enforced inside the awareness meta gate.
AWARENESS_STATES: frozenset[str] = frozenset({"calm", "delta"})
AWARENESS_SUPPRESS_REASONS: frozenset[str] = frozenset(
    {
        "no_delta",
        "rate_cap",
        "budget",
        "presence_stale",
        "probe_error",
    }
)

#: Integer-by-definition keys (strings refused) and enum-by-definition
#: keys (values checked against their domain).
_AWARENESS_INT_ONLY_KEYS = frozenset({"lines", "tokens_est"})
_AWARENESS_ENUM_KEYS: dict[str, frozenset[str]] = {
    "state": AWARENESS_STATES,
    "reason": AWARENESS_SUPPRESS_REASONS,
}

#: Cursor stamps are ISO-8601 with offset — bounded shape, bounded length.
_AWARENESS_CURSOR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.+]+Z?$")


def validate_awareness_meta(meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """Awareness-event meta gate — same fail-closed contract as
    :func:`validate_meta` over the awareness allowlist.

    Returns the sanitised dict, or ``None`` when the meta must be
    REFUSED: unknown key, non-scalar value, non-finite float, over-long
    string, an integer-by-definition key carrying a string, an enum key
    outside its born-final domain, or a cursor stamp that is not an
    ISO-shaped server timestamp. The caller logs the refusal — loud,
    never silently dropped, never fatal to the host.
    """
    if meta is None:
        return {}
    if not isinstance(meta, dict):
        return None
    clean: dict[str, Any] = {}
    for key, value in meta.items():
        if key not in AWARENESS_META_ALLOWLIST:
            return None
        if key in _AWARENESS_INT_ONLY_KEYS:
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 10**9:
                return None
            clean[key] = value
        elif key in _AWARENESS_ENUM_KEYS:
            if value not in _AWARENESS_ENUM_KEYS[key]:
                return None
            clean[key] = value
        elif key in ("cursor_before", "cursor_after"):
            if value is not None and (
                not isinstance(value, str)
                or len(value) > _META_STR_LIMIT
                or not _AWARENESS_CURSOR_RE.match(value)
            ):
                return None
            clean[key] = value
        elif value is None or isinstance(value, (bool, int)):
            clean[key] = value
        elif isinstance(value, float):
            if not math.isfinite(value):
                return None
            clean[key] = value
        elif isinstance(value, str) and len(value) <= _META_STR_LIMIT:
            clean[key] = value
        else:
            return None
    return clean


# ── Health-check wave (card 5a3651de): the probe-metrics gate ─────────────────


#: Probe metric keys are identifier-capped (the ``counters``-key posture,
#: N4): the probe contract defines metrics as a small JSON-safe scalar map,
#: so a key that is not a snake-ish identifier is a drifted shape, not a
#: metric name.
_HEALTH_METRIC_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")

#: Structural bounds of one probe result's metrics map.
_HEALTH_METRIC_MAX_KEYS = 32
_HEALTH_METRIC_STR_LIMIT = 64  # short strings by contract; longer = drifted
_HEALTH_METRIC_NUM_CAP = 10**12  # same sane-report cap as the counters gate


def validate_health_metrics(metrics: dict[str, Any] | None) -> dict[str, Any] | None:
    """C5 twin for ``health_check_runs.metrics_json`` — the structural gate.

    Unlike the allowlist gates above, the KEY SET is open-ended by the
    probe contract (every probe defines its own metric names), so the gate
    enforces SHAPE, fail-closed: keys must be short identifiers, the map
    bounded (<= 32 entries), and every value an int (bools refused), a
    finite float, or a short string (<= 64 chars). Returns the sanitised
    dict, or ``None`` when the WHOLE write must be refused — the caller
    logs the refusal, never silently drops, never fatal to the host.
    An empty/absent map is legal (``{}``).
    """
    if metrics is None:
        return {}
    if not isinstance(metrics, dict) or len(metrics) > _HEALTH_METRIC_MAX_KEYS:
        return None
    clean: dict[str, Any] = {}
    for key, value in metrics.items():
        if not isinstance(key, str) or not _HEALTH_METRIC_KEY_RE.match(key):
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        if isinstance(value, (int, float)):
            if not math.isfinite(value) or abs(value) > _HEALTH_METRIC_NUM_CAP:
                return None
            clean[key] = value
        else:
            if len(value) > _HEALTH_METRIC_STR_LIMIT:
                return None
            clean[key] = value
    return clean
