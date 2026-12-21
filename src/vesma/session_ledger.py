"""VESMA-R14.1 — Session Context Ledger (archcom 2026-12-21, verdicts
edea66ac + 7343829e, owner-ratified; design doc
``handoff/vesma-session-context-ledger-design-20261221.md``).

The internal memory of a session as a ROLE over the existing ``memories``
pipeline (substrate (a)) — NOT a new engine. Every ledger row is an
ordinary ``memories`` row with:

* the ``vesma:session`` tag (the subtype ``context_rewrite.py`` already
  uses) plus ``mnemos:no-federate`` UNCONDITIONALLY — session material
  never federates (design §1.2 wave invariant);
* the server-minted ``metadata.ledger`` envelope
  ``{schema, session, seq, role, content_hash, ...}``
  (``LEDGER_STAMP_KEYS`` strip class — one writer: this module's flush,
  SecE condition 2);
* ``metadata.source = "session-ledger"`` + ``metadata.rewrite_session``
  — under the trusted provenance gate these derive the denormalised
  ``rewrite_source`` / ``rewrite_session`` columns, so every lookup
  (rate-limit counts, dedup, purge, verify) is index-backed, zero DDL;
* pipeline status ``raw`` for the whole session life — the ADR-0018
  rewrite-archive precedent (an archive payload is not agent-authored
  knowledge). The refine pipeline NEVER runs over ledger rows.

"Full session context" is VIRTUAL: ``anchor`` (seq 0, opening snapshot)
+ ordered ``diff`` chain, deterministically reconstructible by seq —
no materialization per turn (the "no duplication" requirement). The
content-hash dedup makes re-delivered blocks single rows.

Routing isolation is ROUTE-level, not physical (contract §2, REQUIRED
invariant, five pins): ledger rows are excluded from (1) the processor
queue, (2) the vector leg, (3) the knowledge legs INCLUDING the
``include_raw`` widening, (4) queue stats/``queue_depth`` — and (5)
promotion to any context-admissible state is refused (the only door out
of raw is consolidation, R14.4). Access to ledger content is BY ID, the
identity-gated session-lane (strict ``(project, session)`` match), and
the ``vesma ledger`` CLI — nothing else.

The flush (the only write surface, W4 in the design): one call = one
batch = one transaction span = one rate-limit check; content-hash dedup
before any quota consumption; scan-hit persists the REDACTED form
(at-rest redaction, SecE condition 1) and byte-verifies over the
redacted bytes (the receipt hashes are computed over exactly the stored
bytes). The rate limiter has TWO classes — normal and PRIORITY
(compact-flush): the priority class owns separate, higher buckets and is
never checked against the normal ones, so a compact-boundary flush
cannot deadlock on the ledger's own anti-spam (the SSE lesson).

This slice is R14.1 ONLY: no vectorization (R14.2), no compact-hook
bridge (R14.3), no TTL cleanup worker (R14.4 — only the config plane),
no peer-lane (R14.6), no sector layout (R14.7). ``ttl_days`` is config
documentation until the R14.4 worker lands.

Audit discipline: flush / serve / purge / verify events are journalled
(counters only — never content) via :mod:`vesma.audit`; per-session
scan-hit / redaction counters surface in ``stats()["session_ledger"]``
health data without content.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from vesma.models import (
    MemoryCreate,
    MemorySource,
    MemoryStatus,
    validate_tag_contract,
)

if TYPE_CHECKING:
    from vesma.manager import MemoryManager
    from vesma.models import Memory

logger = logging.getLogger(__name__)

#: Provenance discriminator for ledger rows (metadata key ``source``).
#: Also the value the denormalised ``rewrite_source`` column carries for
#: every ledger row — the anchor of all index-backed store helpers.
SOURCE_SESSION_LEDGER: Final[str] = "session-ledger"

#: The tag subtype selecting session material (shared with the
#: ADR-0018 rewrite archives — no new vocabulary, design §1.2).
LEDGER_TAG: Final[str] = "vesma:session"

#: Unconditional federation exclusion on every ledger row (design §1.2:
#: the marker's canonical spelling stays ``mnemos:no-federate``).
NO_FEDERATE_TAG: Final[str] = "mnemos:no-federate"

#: Ledger envelope schema version (metadata ``ledger.schema``).
LEDGER_SCHEMA: Final[str] = "v1"

#: Legal envelope roles (contract §1: anchor | diff | compact-summary |
#: close).
LEDGER_ROLES: Final[frozenset[str]] = frozenset({"anchor", "diff", "compact-summary", "close"})

#: Rate-limit classes (contract §2.2 + the priority-class requirement):
#: ``normal`` is the absence of the key in the minted envelope.
PRIORITY_NORMAL: Final[str] = "normal"
PRIORITY_COMPACT: Final[str] = "compact"

#: Meta-table keys (the awareness-cursor config-free plane): the global
#: backpressure advisory counter and the per-project opt-out keys.
BYTES_TOTAL_META_KEY: Final[str] = "ledger:bytes_total"
PROJECT_DISABLED_PREFIX: Final[str] = "led:disabled:"

#: Session id shape — the checkpoint channel's hygiene rule (manager.py:
#: bounded printable-ASCII token, no whitespace/control chars).
_SESSION_RE: Final[re.Pattern[str]] = re.compile(r"^[\x21-\x7E]{1,128}$")
_AGENT_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9_-]{1,64}$")

#: One flush critical section process-wide (seq allocation + dedup +
#: quota + counters must observe one store state; SQLite serializes the
#: writes, the lock serializes the DECISIONS). MVP single-process.
_FLUSH_LOCK = threading.Lock()


# ── Errors (backpressure vs validation, the ADR-0018 split) ──────────────────


class LedgerRateLimitError(RuntimeError):
    """Flush write quota exceeded — backpressure, NOT a validation failure.

    REST maps to 429 (retry later), never 422 (fix the payload). Carries
    the class name in the message so a compact-flush 429 is
    distinguishable from a normal-flush one in harness logs.
    """


class LedgerBackpressureError(RuntimeError):
    """Global ``max_total_bytes`` ceiling reached — 429-class, loud.

    SecE blocking condition (P0): the ledger must have a hard global
    volume ceiling with explicit refusal, never a silent disk-growth
    posture. The message names the knob and both byte counts (no
    content).
    """


class LedgerDisabledError(RuntimeError):
    """The ledger kill switch is OFF (globally or for the project).

    NOT a rate-limit: REST maps to 409 (configuration conflict — flip
    ``vesma.session_ledger.enabled`` or clear the per-project opt-out);
    the assembled output is unaffected (the session-lane stays silent —
    knob-off is byte-identical, pinned).
    """


# ── Identity of a ledger row ─────────────────────────────────────────────────


def is_session_ledger_row(memory: Memory) -> bool:
    """True when the row is a ledger row (the routing-exclusion predicate).

    The predicate the four exclusion points consult (knowledge legs,
    processor queue, vector leg, queue stats). It requires the
    SERVER-MINTED ``metadata.ledger`` envelope — the sole trust marker:
    a planted client ``metadata.source`` copy alone (strip class blocks
    the envelope itself) at most routes a row OUT of the knowledge legs
    (a self-restriction, never an elevation), and can never admit it
    into the session-lane, the index-backed store helpers or the quota
    counters (those derive from the trusted-provenance columns, which
    generic creates never get).
    """
    return isinstance(memory.metadata.get("ledger"), dict)


def ledger_session_of(memory: Memory) -> str | None:
    """The row's ledger session id, or ``None`` for non-ledger rows."""
    envelope = memory.metadata.get("ledger")
    if not isinstance(envelope, dict):
        return None
    session = envelope.get("session")
    return session if isinstance(session, str) and session else None


def project_has_opt_out(mgr: MemoryManager, project: str) -> bool:
    """Per-project kill switch (meta-table plane, ``vesma ledger disable``)."""
    return mgr.sqlite.get_meta(f"{PROJECT_DISABLED_PREFIX}{project}") == "1"


def content_hash(content: str) -> str:
    """SHA-256 over the (redacted) content bytes — the dedup + verify key.

    At-rest redaction happens BEFORE hashing: the hash — and therefore
    the byte-verify receipt — is over exactly the bytes at rest (SecE
    condition 1), so a later ``ledger verify`` recomputation over the
    stored (redacted) bytes proves zero-loss BY CONSTRUCTION of the
    redacted form, not of the caller's original.
    """
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


# ── At-rest redaction (SecE condition 1) ─────────────────────────────────────


def _redact_at_rest(content: str, *, context: str) -> tuple[str, int, dict[str, int]]:
    """Persist-safe form of one flush item: the REDACTED bytes on a hit.

    Layer-1 detection (``detect_secrets``) over the raw item; on a hit the
    returned content is the masked form (``<REDACTED:<pattern>>`` spans)
    — the raw values never reach storage. Counters ride the receipt and
    the envelope; raw values are never logged. A scanner ERROR is
    fail-closed: the item is refused (``ValueError``) rather than
    persisted unscanned — at-rest redaction must be provable, so an
    unprovable write is no write (the flush is retryable end-to-end).
    """
    from vesma.secrets_detector import detect_secrets, findings_by_pattern, redact_content

    try:
        findings = detect_secrets(content)
    except Exception as exc:
        raise ValueError(
            f"secret scan unavailable; flush item refused (fail-closed at-rest "
            f"redaction cannot be proven): {exc}"
        ) from exc
    if not findings:
        return content, 0, {}
    counts = findings_by_pattern(findings)
    logger.warning(
        "session_ledger: at-rest redaction (%s): redactions=%d patterns=%s — raw values not logged",
        context,
        len(findings),
        counts,
    )
    return redact_content(content, findings), len(findings), counts


# ── Provenance note (the session-lane envelope) ──────────────────────────────
#
# The session-lane provenance line (``origin=session-ledger seq= role=``)
# is formatted in ``assemble.build_session_ledger_provenance`` — the
# bracket provenance marker has a SINGLE construction site
# (``assemble.py``, pinned by tests/test_pipeline_state.py
# ``test_single_construction_site``), so the ledger module deliberately
# formats nothing: this module only mints the DATA (the envelope fields)
# the assemble builder renders.


# ── Validation ───────────────────────────────────────────────────────────────


def _validate_flush_identity(project: str, agent: str, session: str) -> None:
    """Boundary identity validation (the checkpoint channel's hygiene)."""
    if not project or not project.strip():
        raise ValueError("project is required (non-empty string)")
    if not isinstance(agent, str) or not _AGENT_RE.match(agent):
        raise ValueError("agent must match [a-z0-9_-]{1,64} (the agent:<slug> tag alphabet)")
    if not isinstance(session, str) or not _SESSION_RE.match(session):
        raise ValueError(
            "session must be a bounded printable-ASCII token "
            "(1-128 chars, no whitespace/control chars)"
        )


# ── The flush (W4 — the single write surface) ────────────────────────────────


def ledger_flush(
    mgr: MemoryManager,
    *,
    project: str,
    agent: str,
    session: str,
    anchor: str | None = None,
    diffs: list[str] | None = None,
    summary: str | None = None,
    close_note: str | None = None,
    priority: str = PRIORITY_NORMAL,
) -> dict[str, Any]:
    """Store one flush batch into the ledger (idempotent, batch-atomic).

    Args:
        project: Project slug (tag ``project:<slug>``; scope of every row).
        agent: Agent slug (tag ``agent:<slug>``).
        session: Session id — the strict identity-gate half (the other
            half is ``project``); every row's envelope carries it.
        anchor: Optional opening snapshot (role ``anchor``, written once
            per session — a second, content-DIFFERENT anchor is refused).
        diffs: Optional ordered list of new material (role ``diff``) —
            each becomes its own row, next monotonic ``seq``.
        summary: Optional folded material (role ``compact-summary``) —
            the R14.3 compact bridge's output form.
        close_note: Optional closing note (role ``close``) — its envelope
            carries ``closed_at`` (the R14.4 closure plane stamps the
            remaining rows).
        priority: ``normal`` (default) or ``compact`` — the compact
            class is checked against the SEPARATE priority buckets only
            (never against the normal ones: a compact-boundary flush
            must not deadlock on the ledger's own anti-spam).

    Returns:
        Receipt: per-item ``items=[{role, seq, memory_id, content_hash,
        deduplicated, redactions, redacted_patterns}]`` (``content_hash``
        is over the at-rest REDACTED bytes — the byte-verify handle for
        the compact flow), plus ``stored``/``deduplicated`` counts,
        ``bytes_stored`` and ``verified=True`` (every written row was
        read back byte-identical; a mismatch raises BEFORE the receipt).

    Raises:
        ValueError: Boundary validation (identity, size caps, batch cap,
            anchor conflict, scanner-unavailable refusal).
        LedgerDisabledError: Kill switch on (global knob or per-project).
        LedgerRateLimitError: The class bucket for this flush is
            exhausted (batch-atomic: a partially-fitting batch is
            refused whole; deduplicated items consume no quota).
        LedgerBackpressureError: Global ``max_total_bytes`` ceiling.
    """
    cfg = mgr.settings.session_ledger
    _validate_flush_identity(project, agent, session)
    if priority not in (PRIORITY_NORMAL, PRIORITY_COMPACT):
        raise ValueError(f"priority must be {PRIORITY_NORMAL!r} or {PRIORITY_COMPACT!r}")

    items: list[tuple[str, str]] = []
    if anchor is not None:
        items.append(("anchor", anchor))
    for diff in diffs or []:
        items.append(("diff", diff))
    if summary is not None:
        items.append(("compact-summary", summary))
    if close_note is not None:
        items.append(("close", close_note))
    if not items:
        raise ValueError("flush is empty: provide anchor, diffs, summary or close_note")
    if len(items) > cfg.max_items_per_flush:
        raise ValueError(
            f"flush batch exceeds the cap: {len(items)} items > {cfg.max_items_per_flush} "
            f"(vesma.session_ledger.max_items_per_flush)"
        )
    for role, content in items:
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"{role} content must be a non-empty string")
        if len(content) > cfg.max_content_chars:
            raise ValueError(
                f"{role} content exceeds the flush size cap: {len(content)} chars > "
                f"{cfg.max_content_chars} (vesma.session_ledger.max_content_chars)"
            )

    # ── Kill switch (SecE P0): OFF refuses the write, loudly ────────────
    if not cfg.enabled:
        raise LedgerDisabledError(
            "session ledger is disabled (vesma.session_ledger.enabled=false); "
            "flush refused — the assembled output is unaffected"
        )
    if project_has_opt_out(mgr, project):
        raise LedgerDisabledError(
            f"session ledger is disabled for project {project!r} "
            f"(per-project opt-out; `vesma ledger enable --project {project}` clears it)"
        )

    # ── At-rest redaction BEFORE lock/hash/quota: the hash — and every ──
    # ── later byte-verify — is over the bytes that will be at rest.    ──
    redacted: list[tuple[str, str, int, dict[str, int]]] = []
    for role, content in items:
        safe, redactions, patterns = _redact_at_rest(content, context=f"ledger-flush:{role}")
        redacted.append((role, safe, redactions, patterns))

    with _FLUSH_LOCK:
        # ── Content-hash dedup (contract §1.2): a repeated block never ──
        # ── writes a second row and never consumes quota.               ──
        pending: list[tuple[str, str, int, dict[str, int], str]] = []
        dedup_hits: list[dict[str, Any]] = []
        for role, safe, redactions, patterns in redacted:
            item_hash = content_hash(safe)
            existing_id = mgr.sqlite.ledger_row_id_by_content_hash(project, session, item_hash)
            if existing_id is not None:
                dedup_hits.append(
                    {
                        "role": role,
                        "memory_id": existing_id,
                        "content_hash": item_hash,
                        "deduplicated": True,
                        "redactions": redactions,
                        "redacted_patterns": patterns,
                    }
                )
                continue
            pending.append((role, safe, redactions, patterns, item_hash))

        # ── Rate limits (contract §2.2), class-split; batch-atomic. ──────
        minute_ago = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        if pending:
            compact = priority == PRIORITY_COMPACT
            per_session_limit = (
                cfg.priority_writes_per_minute_per_session
                if compact
                else cfg.writes_per_minute_per_session
            )
            per_project_limit = (
                cfg.priority_writes_per_minute_per_project
                if compact
                else cfg.writes_per_minute_per_project
            )
            class_label = priority
            session_knob = (
                "vesma.session_ledger.priority_writes_per_minute_per_session"
                if compact
                else "vesma.session_ledger.writes_per_minute_per_session"
            )
            project_knob = (
                "vesma.session_ledger.priority_writes_per_minute_per_project"
                if compact
                else "vesma.session_ledger.writes_per_minute_per_project"
            )
            if per_session_limit > 0:
                recent = mgr.sqlite.count_recent_ledger_rows(
                    project, session, minute_ago, priority=class_label
                )
                if recent + len(pending) > per_session_limit:
                    logger.warning(
                        "session_ledger: RATE LIMITED (%s) project=%s agent=%s "
                        "session=%s recent=%d incoming=%d limit=%d/min — content never logged",
                        class_label,
                        project,
                        agent,
                        session,
                        recent,
                        len(pending),
                        per_session_limit,
                    )
                    raise LedgerRateLimitError(
                        f"session ledger flush rate limit exceeded ({class_label} class): "
                        f"{recent}+{len(pending)} rows for project={project!r} "
                        f"session={session!r} in the last minute "
                        f"(limit: {per_session_limit}/min). Wait, raise {session_knob}, "
                        f"or use the compact priority class."
                    )
            if per_project_limit > 0:
                proj_rows, proj_sessions = mgr.sqlite.count_recent_ledger_rows_by_project(
                    project, minute_ago, priority=class_label
                )
                if proj_rows + len(pending) > per_project_limit:
                    raise LedgerRateLimitError(
                        f"session ledger project flush rate limit exceeded ({class_label} "
                        f"class): {proj_rows}+{len(pending)} rows across "
                        f"{proj_sessions} session(s) for project={project!r} in the last "
                        f"minute (limit: {per_project_limit}/min). Wait or raise "
                        f"{project_knob}."
                    )

        # ── Global backpressure (SecE P0): the advisory meta counter ─────
        # (flush-lock serialized; recomputed exactly on purge/verify).
        incoming_bytes = sum(len(safe.encode("utf-8")) for _, safe, _, _, _ in pending)
        total_bytes = int(mgr.sqlite.get_meta(BYTES_TOTAL_META_KEY) or 0)
        if cfg.max_total_bytes > 0 and total_bytes + incoming_bytes > cfg.max_total_bytes:
            raise LedgerBackpressureError(
                f"session ledger global byte ceiling reached: {total_bytes}+{incoming_bytes} "
                f"> {cfg.max_total_bytes} (vesma.session_ledger.max_total_bytes). "
                f"Raise the knob or purge sessions (`vesma ledger purge <session>`)."
            )

        # ── Seq allocation: monotonic per (project, session), under the ──
        # ── flush lock. The anchor claims seq 0 (once per session).     ──
        existing_rows = mgr.sqlite.ledger_rows(project, session)
        existing_seqs: set[int] = set()
        existing_anchors: set[str] = set()
        for row in existing_rows:
            row_envelope = row.metadata.get("ledger")
            if isinstance(row_envelope, dict):
                seq_val = row_envelope.get("seq")
                if isinstance(seq_val, int):
                    existing_seqs.add(seq_val)
                if row_envelope.get("role") == "anchor":
                    row_hash = row_envelope.get("content_hash")
                    if isinstance(row_hash, str):
                        existing_anchors.add(row_hash)
        next_seq = (max(existing_seqs) + 1) if existing_seqs else 0

        written: list[dict[str, Any]] = []
        envelope: dict[str, Any]
        for role, safe, redactions, patterns, item_hash in pending:
            if role == "anchor":
                if existing_anchors and item_hash not in existing_anchors:
                    raise ValueError(
                        "anchor already exists for this session with different content; "
                        "session material after the opening snapshot must be flushed as diffs"
                    )
                if 0 in existing_seqs:
                    raise ValueError(
                        "anchor must be flushed before diffs (seq 0 is already taken); "
                        "the opening snapshot opens the chain"
                    )
                seq = 0
                # Register the anchor's seq so the DIFF allocation below
                # (and any later diff in this same batch) starts at 1 —
                # the smoke check caught exactly this: without the
                # registration the first diff claimed seq 0 too.
                existing_seqs.add(seq)
                next_seq = max(next_seq, seq + 1)
            else:
                while next_seq in existing_seqs:
                    next_seq += 1
                seq = next_seq
                existing_seqs.add(seq)
                next_seq += 1
            envelope = {
                "schema": LEDGER_SCHEMA,
                "session": session,
                "seq": seq,
                "role": role,
                "content_hash": item_hash,
            }
            if redactions:
                envelope["redactions"] = redactions
                envelope["redacted_patterns"] = patterns
            if priority == PRIORITY_COMPACT:
                envelope["priority"] = PRIORITY_COMPACT
            if role == "close":
                envelope["closed_at"] = datetime.now(UTC).isoformat()
            tags = validate_tag_contract(
                [f"project:{project}", f"agent:{agent}", LEDGER_TAG, NO_FEDERATE_TAG],
                strict=mgr.settings.vesma.strict_tag_contract,
            )
            memory = mgr.add(
                MemoryCreate(
                    content=safe,
                    tags=tags,
                    source=MemorySource.MCP,
                    metadata={
                        "source": SOURCE_SESSION_LEDGER,
                        "rewrite_session": session,
                        "ledger": envelope,
                    },
                    # The ADR-0018 rewrite-archive precedent: ledger rows
                    # ENTER as raw and stay raw (status gate bypassed ONLY
                    # by the identity-gated session-lane — the named
                    # archcom exception). Explicit status keeps the
                    # visibility policy out of the ledger's lifecycle.
                    status=MemoryStatus.RAW,
                ),
                project=project,
                agent=agent,
                trusted_rewrite_provenance=True,
                trusted_ledger_stamps=True,
                mint_relates_to=False,
            )
            # ── Byte-verify AT REST: the row that came back must be the ──
            # ── exact redacted bytes the hash was computed over.        ──
            if memory.content != safe:
                raise RuntimeError(
                    f"session ledger byte-verify FAILED at rest: persisted bytes diverge "
                    f"from the hashed redacted form for seq={seq} role={role} "
                    f"(memory={memory.id[:8]}) — integrity incident, batch aborted"
                )
            written.append(
                {
                    "role": role,
                    "seq": seq,
                    "memory_id": memory.id,
                    "content_hash": item_hash,
                    "deduplicated": False,
                    "redactions": redactions,
                    "redacted_patterns": patterns,
                }
            )

        if incoming_bytes:
            mgr.sqlite.set_meta(BYTES_TOTAL_META_KEY, str(total_bytes + incoming_bytes))

    stored_items = [*written, *dedup_hits]
    stored_count = len(written)
    dedup_count = len(dedup_hits)
    redactions_total = sum(item["redactions"] for item in written)
    logger.info(
        "session_ledger: flush project=%s agent=%s session=%s stored=%d deduplicated=%d "
        "bytes=%d redactions=%d class=%s — content never logged",
        project,
        agent,
        session,
        stored_count,
        dedup_count,
        incoming_bytes,
        redactions_total,
        priority,
    )
    _journal(
        mgr,
        event="flush",
        project=project,
        session=session,
        rows=stored_count,
        deduplicated=dedup_count,
        bytes=incoming_bytes,
        redactions=redactions_total,
        priority=priority,
    )
    return {
        "status": "stored" if stored_count else "deduplicated",
        "project": project,
        "agent": agent,
        "session": session,
        "items": stored_items,
        "stored": stored_count,
        "deduplicated": dedup_count,
        "bytes_stored": incoming_bytes,
        "redactions": redactions_total,
        "verified": True,
    }


# ── Verify (byte-verify over the rows at rest) ───────────────────────────────


def ledger_verify(mgr: MemoryManager, *, project: str, session: str) -> dict[str, Any]:
    """Recompute every session row's hash over its stored bytes (zero-loss check).

    The R14.1 acceptance surface (``vesma ledger verify <session>``): for
    each ledger row, SHA-256 over the stored content must equal the
    minted ``ledger.content_hash`` (which — since at-rest redaction
    hashes before write — proves the row is exactly its verified redacted
    form). Also checks seq uniqueness and re-computes the global
    backpressure counter exactly (drift repair for the advisory meta
    counter).
    """
    _validate_flush_identity(project, "a", session)  # session shape only; agent unused here
    rows = mgr.sqlite.ledger_rows(project, session)
    mismatches: list[dict[str, str]] = []
    seqs: list[int] = []
    has_anchor = False
    total_bytes = 0
    redactions_total = 0
    for row in rows:
        envelope = row.metadata.get("ledger")
        if not isinstance(envelope, dict):
            mismatches.append({"memory_id": row.id, "reason": "missing ledger envelope"})
            continue
        total_bytes += len(row.content.encode("utf-8"))
        redactions_total += int(envelope.get("redactions", 0) or 0)
        seq_val = envelope.get("seq")
        if isinstance(seq_val, int):
            seqs.append(seq_val)
        if envelope.get("role") == "anchor":
            has_anchor = True
        stored_hash = content_hash(row.content)
        expected = envelope.get("content_hash")
        if stored_hash != expected:
            mismatches.append(
                {
                    "memory_id": row.id,
                    "reason": f"content hash mismatch (stored {stored_hash[:12]}… vs "
                    f"envelope {str(expected)[:12]}…)",
                }
            )
    seqs_sorted = sorted(seqs)
    seqs_unique = len(seqs_sorted) == len(set(seqs_sorted))
    if seqs and not has_anchor:
        # The anchor opens the chain; diffs without one are legal ONLY if
        # the session opened before the anchor rule — flag, not failure.
        anchor_warning = "no anchor row present (session opened without an opening snapshot)"
    else:
        anchor_warning = None
    exact_rows, exact_bytes = mgr.sqlite.ledger_totals()
    mgr.sqlite.set_meta(BYTES_TOTAL_META_KEY, str(exact_bytes))
    ok = not mismatches and seqs_unique
    result: dict[str, Any] = {
        "ok": ok,
        "project": project,
        "session": session,
        "rows": len(rows),
        "bytes": exact_bytes,
        "store_ledger_rows": exact_rows,
        "seqs_unique": seqs_unique,
        "has_anchor": has_anchor,
        "anchor_warning": anchor_warning,
        "redactions_total": redactions_total,
        "mismatches": mismatches,
    }
    logger.info(
        "session_ledger: verify project=%s session=%s rows=%d ok=%s mismatches=%d",
        project,
        session,
        len(rows),
        ok,
        len(mismatches),
    )
    _journal(
        mgr,
        event="verify",
        project=project,
        session=session,
        rows=len(rows),
        mismatches=len(mismatches),
    )
    return result


# ── Purge cascade (SecE P0) ──────────────────────────────────────────────────


def ledger_purge(mgr: MemoryManager, *, project: str, session: str) -> dict[str, Any]:
    """Cascade-purge one session's ledger (``vesma ledger purge <session>``).

    Order (contract §3: memories + векторы + FTS + производные + cursors,
    journal без содержимого): ids pre-flighted (the receipt names them),
    vector rows deleted per id (defensive — R14.1 rows stay raw and are
    never embedded; a heal backstop must never orphan a vector), the
    memory rows deleted (the FTS5 external-content triggers fire per row;
    ``memory_edges`` rows cascade by FK), then the global byte counter is
    recomputed EXACTLY and any future serving cursor for the session is
    dead by row-loss (the R14.4 cursor lives per-row-id, never separate).
    Idempotent: purging an absent session is a zero-row success.
    """
    _validate_flush_identity(project, "a", session)
    ids = mgr.sqlite.ledger_row_ids(project, session)
    vectors_deleted = 0
    for memory_id in ids:
        try:
            # Count only rows that HAD a vector — R14.1 ledger rows stay
            # raw and are never embedded in normal operation, so the
            # honest receipt names the actual derivates removed.
            if mgr.vectors.has(memory_id):
                mgr.vectors.delete(memory_id)
                vectors_deleted += 1
        except Exception as exc:  # pragma: no cover — vector store absence
            logger.warning(
                "session_ledger purge: vector delete failed for %s: %s", memory_id[:8], exc
            )
    rows_deleted = mgr.sqlite.delete_ledger_rows(project, session)
    _, exact_bytes = mgr.sqlite.ledger_totals()
    mgr.sqlite.set_meta(BYTES_TOTAL_META_KEY, str(exact_bytes))
    logger.info(
        "session_ledger: purge project=%s session=%s rows=%d vectors=%d bytes_left=%d",
        project,
        session,
        rows_deleted,
        vectors_deleted,
        exact_bytes,
    )
    _journal(
        mgr,
        event="purge",
        project=project,
        session=session,
        rows=rows_deleted,
        vectors=vectors_deleted,
        bytes_left=exact_bytes,
    )
    return {
        "status": "ok",
        "project": project,
        "session": session,
        "rows_deleted": rows_deleted,
        "vectors_deleted": vectors_deleted,
        "ledger_bytes_total": exact_bytes,
        "purged_ids": ids,
    }


# ── Session-lane recall (the identity-gated read) ────────────────────────────


def session_lane_recall(
    mgr: MemoryManager,
    *,
    project: str,
    session: str,
    query: str | None,
) -> tuple[list[tuple[Memory, float]], dict[str, Any]]:
    """Recall THIS session's ledger rows for the assemble session-lane.

    Identity gate, STRICT (SecE condition 4): rows are fetched by the
    index-backed ``(project, rewrite_source, rewrite_session)`` equality —
    a different session or a different project structurally cannot
    contribute (the belt: every row is re-checked with
    :func:`is_session_ledger_row` + envelope equality after
    materialization).

    Ranking R14.1 = FTS ONLY (design §4.1: the vector leg is R14.2):
    the effective assemble query runs ``fts_search`` over the project;
    hits are filtered to the session's ledger rows. Anti-stickiness
    floor (contract §4.3 item 1): below ``lane_min_score`` the lane is
    SILENT — silence beats noise. Score ties (e.g. the derived
    project-slug query, which matches every project row through the
    indexed tag text) break by ``seq`` DESCENDING — the freshest
    material first, equally deterministic; a real context-hint query
    outranks ties through bm25 anyway.

    Returns ``(hits, meta)`` where each hit is ``(memory, fts_score)``
    in serving order; ``meta`` carries the lane counters (no content).
    Knob-off / opted-out / query-less / zero-hit paths all return
    ``([], meta)`` — the assemble output stays byte-identical to the
    ledger-absent pipeline (pinned).
    """
    cfg = mgr.settings.session_ledger
    meta: dict[str, Any] = {
        "enabled": cfg.enabled,
        "project_opted_out": False,
        "query": None,
        "candidates": 0,
        "floor_filtered": 0,
        "served": 0,
    }
    if not cfg.enabled or project_has_opt_out(mgr, project):
        meta["project_opted_out"] = project_has_opt_out(mgr, project)
        return [], meta
    effective = query.strip() if query else ""
    meta["query"] = effective or None
    if not effective:
        return [], meta
    try:
        hits = mgr.sqlite.fts_search(
            effective, limit=max(cfg.lane_max_blocks * 4, 16), project=project
        )
    except Exception as exc:
        logger.warning("session_lane: FTS leg failed (lane silent): %s", exc)
        return [], meta
    candidates: list[tuple[Memory, float, int]] = []
    for memory, score in hits:
        if not is_session_ledger_row(memory):
            continue
        if ledger_session_of(memory) != session:
            continue
        meta["candidates"] += 1
        if score < cfg.lane_min_score:
            meta["floor_filtered"] += 1
            continue
        envelope = memory.metadata.get("ledger")
        seq = envelope.get("seq") if isinstance(envelope, dict) else 0
        candidates.append((memory, score, seq if isinstance(seq, int) else 0))
    candidates.sort(key=lambda c: (-c[1], -c[2]))
    served = candidates[: cfg.lane_max_blocks]
    meta["served"] = len(served)
    return [(memory, score) for memory, score, _ in served], meta


def log_lane_serve(
    mgr: MemoryManager,
    *,
    project: str,
    session: str,
    blocks: int,
    tokens: int,
    redactions: int = 0,
) -> None:
    """Journal one serving event (SecE condition 5 — counters, no content).

    Best-effort: a journal failure must never break an assembly.
    """
    _journal(
        mgr,
        event="serve",
        project=project,
        session=session,
        blocks=blocks,
        tokens=tokens,
        redactions=redactions,
    )


# ── Audit journal (counters only, never content) ─────────────────────────────


def _journal(mgr: MemoryManager, event: str, **counters: Any) -> None:
    """Append one ledger audit line (SecE condition 5: no content ever).

    Best-effort by the audit module's contract — a journalling failure
    must never fail a flush. Non-`config-flag` failures are swallowed
    with a warning; the counters only carry row/byte/redaction numbers
    and identity slugs already present in logs.
    """
    try:
        from vesma.audit import log_ledger_audit

        log_ledger_audit({"action": f"ledger.{event}", **counters})
    except Exception as exc:  # pragma: no cover — audit is best-effort
        logger.warning("session_ledger: audit journal write failed (non-fatal): %s", exc)
