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

This slice is R14.1 + R14.2: R14.2 adds LIVE VECTORIZATION (archcom
contract §2 async line + phases table R14.2 + ADR-0059 §3 exclusion
point 2 + §4 hybrid ranking):

* **Token-gated chunking** — a row is split into ≤ ``chunk_max_tokens``
  (default = the nano input cap 256) chunks; the split is TOKEN-ACCURATE
  through the bundled vesma-embed tokenizer (truncation/padding disabled
  — the artifact ships with training-time truncation config) with a
  conservative char fallback (512 chars ≈ 256 tokens at the worst
  measured RU ratio 2.13 chars/token; measured golden: prose 4.76,
  tech-dense 2.13 — blocking condition 4). A chunk is never silently
  truncated by the embedder.
* **Async vectorization** — a flush ENQUEUES the written rows; the
  catch-up processor loop drains the queue each cycle (never on the
  ≤10 ms sync-write path, never a separate worker — C1). The heal
  backstop re-embeds rows whose chunk vectors are stale/missing (same
  pattern as the refined-set sweeper; the ledger heals ≤ 50 % of the
  heal batch — the exclusion-point-3 quota).
* **Vector-leg in the session-lane** — recall fuses the FTS leg and the
  vector leg with RRF (k=60, ``search.hybrid_alpha``); tie-break by
  ``seq`` DESC; per-leg relevance floor. The vector leg scores ONLY the
  vectors keyed by THIS session's row chunk keys (identity gate by
  construction — no foreign vector is ever loaded).
* Chunk vectors are keyed ``{memory_id}#{index}`` and carry
  ``surface: session-ledger`` in the vector metadata (exclusion point
  2), ``parent_id``/``chunk_index``/``content_hash``/``model_fingerprint``
  freshness keys. Purge deletes bare + chunk vectors.

Still out of scope: compact-hook bridge (R14.3), TTL cleanup worker
(R14.4 — only the config plane), peer-lane (R14.6), sector layout
(R14.7). ``ttl_days`` is config documentation until the R14.4 worker
lands.

Audit discipline: flush / serve / purge / verify events are journalled
(counters only — never content) via :mod:`vesma.audit`; per-session
scan-hit / redaction counters surface in ``stats()["session_ledger"]``
health data without content.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

import numpy as np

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

# ── R14.2 vectorization constants (contract §2 async line + phases R14.2) ────

#: Chunk token ceiling = the nano embedder's static input cap
#: (``embeddings.MNEMA_MAX_SEQ``); a chunk NEVER reaches the embedder
#: longer than this, so the embedder-side truncation can never silently
#: cut a tail (the token-gate's whole point). Keep the numeric literal
#: here with a test pinning equality to the embedder constant.
LEDGER_CHUNK_MAX_TOKENS: Final[int] = 256

#: Conservative chars-per-token ratio for the CHAR-FALLBACK chunker
#: (no bundled tokenizer): the worst measured RU ratio on the golden
#: probe is 2.13 chars/token (tech-dense RU/EN with identifiers), prose
#: measures 4.76 — 2.0 keeps every fallback chunk ≤ 256 real tokens for
#: any text at or above the worst measured density (blocking condition
#: 4 measurement, 2026-12-21).
LEDGER_CHUNK_FALLBACK_CHARS_PER_TOKEN: Final[float] = 2.0

#: Process-local pending-queue cap for the flush-enqueued row ids (the
#: async queue). Overflow drops the OLDEST id with a counter — dropped
#: ids are healed by the backstop sweep (same cycle cadence), so the
#: cap is backpressure, never data loss.
LEDGER_VECTOR_QUEUE_CAP: Final[int] = 1024

#: Exclusion point 3 (heal quota): ledger chunk-embed attempts take at
#: most this share of the heal batch, so a backlog of session material
#: can never starve the refined-set sweeper. Contract pin: "доля в
#: батче ≤ 50 %".
LEDGER_HEAL_SHARE: Final[float] = 0.5

#: RRF fusion constant for the session-lane legs (the same k the
#: knowledge-leg hybrid uses).
LANE_RRF_K: Final[int] = 60

#: Chunk-key separator. Memory ids are UUIDs (no ``#``), so
#: ``parent_id.rsplit("#", 1)`` is unambiguous.
CHUNK_KEY_SEP: Final[str] = "#"


def ledger_chunk_key(memory_id: str, index: int) -> str:
    """The vector-store key of one chunk vector of a ledger row."""
    return f"{memory_id}{CHUNK_KEY_SEP}{index}"


def ledger_chunk_parent(chunk_key: str) -> str:
    """The parent ledger-row id of a chunk vector key (reverse mapping)."""
    return chunk_key.rsplit(CHUNK_KEY_SEP, 1)[0]


def _embed_input_hash(text: str) -> str:
    """The vector-metadata freshness hash (sha256[:16] over the embed input).

    The SAME convention as ``MemoryManager._embed_content_hash`` (which
    stamps every knowledge-leg upsert) — a test pins the equality, so a
    convention drift on either side fails the suite instead of silently
    breaking staleness detection.
    """
    return hashlib.sha256(text.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class LedgerChunk:
    """One embedding chunk of a ledger row (derived, never stored)."""

    index: int
    text: str
    #: Freshness hash of the embed INPUT (this chunk's text) — stamped
    #: into the chunk vector's metadata on upsert.
    content_hash: str


# ── Token-gated chunking (contract blocking condition 4) ─────────────────────


#: The bundled tokenizer, loaded once process-wide (``None`` until the
#: first attempt, the ``_TOKENIZER_FAILED`` sentinel after a failure —
#: the chunker then falls back to the conservative char budget).
_TOKENIZER_LOCK = threading.Lock()
_tokenizer_cache: Any | None = None
_TOKENIZER_FAILED: Final[object] = object()


def _bundled_tokenizer() -> Any | None:
    """The bundled vesma-embed tokenizer WITHOUT truncation/padding, or ``None``.

    The artifact's ``tokenizer.json`` ships with TRAINING-TIME truncation
    config (encode() would clamp to 256 tokens and lie about the count) —
    both settings are disabled explicitly. Loading is lazy and cached;
    any failure (missing artifact, missing ``tokenizers`` package) is a
    LOUD one-time warning and a permanent fallback to the char budget —
    the chunker must never take the sync flush path hostage on an
    embedding-stack problem.
    """
    global _tokenizer_cache
    if _tokenizer_cache is _TOKENIZER_FAILED:
        return None
    if _tokenizer_cache is not None:
        return _tokenizer_cache
    with _TOKENIZER_LOCK:
        if _tokenizer_cache is None:
            try:
                from importlib.resources import files as resource_files

                from tokenizers import Tokenizer

                from vesma.embeddings import MNEMA_EMBED_MODEL

                artifact = resource_files("vesma") / "models" / MNEMA_EMBED_MODEL
                tok = Tokenizer.from_file(str(artifact / "tokenizer.json"))
                tok.no_truncation()
                tok.no_padding()
                _tokenizer_cache = tok
            except Exception as exc:
                logger.warning(
                    "session_ledger: bundled tokenizer unavailable (%s); the chunker "
                    "falls back to the conservative char budget (%g chars/token)",
                    exc,
                    LEDGER_CHUNK_FALLBACK_CHARS_PER_TOKEN,
                )
                _tokenizer_cache = _TOKENIZER_FAILED
        return None if _tokenizer_cache is _TOKENIZER_FAILED else _tokenizer_cache


def _token_count(tokenizer: Any | None, text: str) -> int:
    """Token count of ``text`` — exact with the tokenizer, estimated without.

    The fallback estimate OVERESTIMATES tokens for everything denser than
    2 chars/token (the measured worst case is 2.13), so a char-fallback
    chunk can only be SMALLER than the token budget, never over it — the
    fail-open direction is "unnecessarily small chunks", never truncation.
    """
    if tokenizer is not None:
        return len(tokenizer.encode(text).ids)
    return math.ceil(len(text) / LEDGER_CHUNK_FALLBACK_CHARS_PER_TOKEN)


_PARAGRAPH_RE = re.compile(r"(\n{2,})")
#: Sentence-ish pieces: non-terminator runs + their terminators + trailing
#: whitespace stay together (reassembly is byte-faithful; the two
#: alternatives partition the input, so a split never drops bytes).
_SENTENCE_RE = re.compile(r"[^.!?\n]+[.!?]*\s*|[.!?\n]+\s*")


def _split_paragraphs(content: str) -> list[str]:
    """Paragraph pieces with their LEADING blank-line separator attached.

    Every emitted piece is a verbatim substring of ``content`` and the
    pieces partition it (chunk texts stay honest substrings of the row —
    the packing below never invents separator bytes).
    """
    parts = _PARAGRAPH_RE.split(content)
    out: list[str] = []
    sep = ""
    for i, part in enumerate(parts):
        if i % 2 == 1:  # the capturing separator group
            sep = part
            continue
        if part:
            out.append(sep + part)
        sep = ""
    return out


def _split_sentences(paragraph: str) -> list[str]:
    pieces = [m.group(0) for m in _SENTENCE_RE.finditer(paragraph)]
    return [p for p in pieces if p]


def _hard_cut(text: str, measure: Any, max_tokens: int) -> list[str]:
    """Largest-fit prefix cut for a piece that alone exceeds the budget.

    Binary search over char prefixes bounded at twice the fallback char
    window (probes stay small — no encode of a 1 MiB prefix). The cut
    snaps back to the last whitespace inside the prefix when that keeps
    at least half the window (no mid-word cuts when avoidable). Every
    emitted prefix measures ≤ max_tokens BY CONSTRUCTION of the search —
    including the char-fallback estimator (conservative) — so the hard
    cut is the last-resort guarantee of the token gate.
    """
    hi_cap = int(max_tokens * LEDGER_CHUNK_FALLBACK_CHARS_PER_TOKEN * 2)
    pieces: list[str] = []
    rest = text
    while measure(rest) > max_tokens:
        lo, hi = 1, min(len(rest) - 1, hi_cap)
        best = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if measure(rest[:mid]) <= max_tokens:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        cut = best
        ws = max(rest.rfind(" ", 0, best), rest.rfind("\n", 0, best))
        if ws >= best // 2:
            cut = ws + 1
        pieces.append(rest[:cut].strip())
        rest = rest[cut:].lstrip()
    if rest.strip():
        pieces.append(rest.strip())
    return [p for p in pieces if p]


def ledger_chunks(content: str, *, max_tokens: int = LEDGER_CHUNK_MAX_TOKENS) -> list[LedgerChunk]:
    """Deterministic token-gated split of one ledger row into embed chunks.

    Greedy packing: paragraphs first (blank-line boundaries), then
    sentences inside an oversized paragraph, then the whitespace-aware
    hard cut for an oversized sentence. Chunks carry no overlap and NEVER
    exceed ``max_tokens`` (exact with the bundled tokenizer, conservative
    estimate without) — the embedder's 256-token input cap can therefore
    never silently truncate a tail. Byte coverage: the split is
    loss-free on the SOURCE side by construction (paragraph/sentence
    pieces keep their terminators; the hard cut is prefix-complete) —
    a test pins coverage on the golden text.
    """
    if not content or not content.strip():
        return []
    tokenizer = _bundled_tokenizer()

    def measure(text: str) -> int:
        return _token_count(tokenizer, text)

    texts: list[str] = []
    buf = ""
    buf_tokens = 0
    for para in _split_paragraphs(content):
        p_tokens = measure(para)
        if p_tokens <= max_tokens and buf_tokens + p_tokens <= max_tokens:
            buf += para
            buf_tokens += p_tokens
            continue
        if buf:
            texts.append(buf)
            buf = ""
            buf_tokens = 0
        if p_tokens <= max_tokens:
            texts.append(para)
            continue
        for sent in _split_sentences(para):
            s_tokens = measure(sent)
            if s_tokens <= max_tokens and buf_tokens + s_tokens <= max_tokens:
                buf += sent
                buf_tokens += s_tokens
                continue
            if buf:
                texts.append(buf)
                buf = ""
                buf_tokens = 0
            if s_tokens <= max_tokens:
                texts.append(sent)
                continue
            texts.extend(_hard_cut(sent, measure, max_tokens))
    if buf:
        texts.append(buf)
    texts = [t for t in texts if t.strip()]
    return [
        LedgerChunk(index=index, text=text, content_hash=_embed_input_hash(text))
        for index, text in enumerate(texts)
    ]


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
    vector rows deleted per id INCLUDING the R14.2 chunk vectors (the
    ``{id}#{i}`` family — the purge cascade must never orphan a vector
    behind a deleted row), the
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
            # R14.2: a row can carry a bare vector AND n chunk vectors
            # (keys ``{id}#{i}``). delete_with_chunks removes the whole
            # family in one statement and returns the honest derivate
            # count for the receipt (a purge receipt names what it
            # removed, never content).
            vectors_deleted += mgr.vectors.delete_with_chunks(memory_id)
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


# ── R14.2 vectorization (async catch-up + heal backstop + vector leg) ────────


#: Consecutive chunk-embed failures that stop a vectorization pass early
#: (the dying-embedder guard — the same shape and value as the manager's
#: ``HEAL_CONSECUTIVE_FAILURE_CUTOFF`` for the refined-set sweeper; a
#: local constant because importing ``manager`` here would be circular).
LEDGER_EMBED_CONSECUTIVE_FAILURE_CUTOFF: Final[int] = 10


def _chunk_vector_metadata(
    mgr: MemoryManager, row: Memory, chunk: LedgerChunk, fingerprint: str
) -> dict[str, Any]:
    """Metadata for one chunk-vector upsert.

    Carries the routing-exclusion point 2 marker (``surface=session-ledger``,
    the same value ``MemoryManager._vector_metadata`` stamps for ledger
    rows) so ``VectorStore.search(exclude_surfaces=...)`` drops every
    chunk PRE-top-k, plus the parent linkage and the two freshness keys
    (``content_hash`` over the chunk embed input, ``model_fingerprint``).
    """
    return {
        "project": row.project,
        "agent": row.agent,
        "surface": SOURCE_SESSION_LEDGER,
        "parent_id": row.id,
        "chunk_index": chunk.index,
        "content_hash": chunk.content_hash,
        "model_fingerprint": fingerprint,
    }


def vectorize_ledger_rows(
    mgr: MemoryManager,
    rows: list[Memory],
    *,
    chunk_budget: int,
) -> dict[str, Any]:
    """Embed the chunk vectors of the given ledger rows (idempotent, budgeted).

    The shared primitive of BOTH R14.2 surfaces — the async queue drain
    (fresh flushes) and the heal backstop (stale/missing vectors): per
    row the chunks are recomputed deterministically and the freshness
    check runs PER CHUNK — a chunk whose stored vector already matches
    its current embed input AND the current embedder fingerprint is
    SKIPPED WITHOUT consuming budget (the content-hash dedup), and the
    embed pass resumes from the FIRST STALE chunk. This is the
    convergence guarantee (SecE P2 fix, PR #556 review): a row with more
    chunks than the per-cycle budget accumulates progress across cycles
    instead of restarting from chunk 0 every pass — a row of N chunks
    completes in ceil(N / budget) cycles, never livelocks, and already
    embedded chunks are never re-purchased.

    Budget semantics mirror ``heal_stale_embeddings``: ``chunk_budget``
    is an ATTEMPT budget — every embed call consumes one unit (success
    or failure), so a dead embedder cannot walk the queue inside one
    pass; ``LEDGER_EMBED_CONSECUTIVE_FAILURE_CUTOFF`` consecutive
    failures stop the pass early with one warning. A row left with stale
    chunks by budget exhaustion is reported via ``rows_partial`` (the
    queue drain re-queues it); a row whose embed FAILED is not (the heal
    backstop retries it) — idempotent by construction either way.

    Returns counters only (never content).
    """
    cfg = mgr.settings.session_ledger
    fingerprint = mgr._embedder_fingerprint()
    checked = 0
    fresh_rows = 0
    embedded_rows = 0
    partial_rows = 0
    embedded_chunks = 0
    failed_chunks = 0
    consecutive_failures = 0
    budget_left = max(0, int(chunk_budget))
    for row in rows:
        if budget_left <= 0:
            break
        envelope = row.metadata.get("ledger")
        if not isinstance(envelope, dict):
            continue  # defensive: callers pass ledger_rows output only
        chunks = ledger_chunks(row.content, max_tokens=cfg.chunk_max_tokens)
        if not chunks:
            continue
        checked += 1
        keys = [ledger_chunk_key(row.id, chunk.index) for chunk in chunks]
        metas = mgr.vectors.get_metadata(keys)
        # Per-chunk freshness (SecE P2): only the STALE chunks consume
        # budget — a chunk already vectorized from the exact same embed
        # input and embedder vintage is skipped for free. The row-level
        # all-or-nothing shortcut is gone: with it, a row whose chunk
        # count exceeded the per-cycle budget could never converge (each
        # pass re-embedded chunk 0 first and starved the tail).
        stale: list[tuple[LedgerChunk, str]] = []
        for chunk, key in zip(chunks, keys, strict=True):
            meta = metas.get(key) or {}
            if (
                meta.get("content_hash") == chunk.content_hash
                and meta.get("model_fingerprint") == fingerprint
            ):
                continue
            stale.append((chunk, key))
        if not stale:
            fresh_rows += 1
            continue
        row_ok = True
        budget_exhausted_midrow = False
        for chunk, key in stale:
            if budget_left <= 0:
                row_ok = False  # unfinished row: stale chunks remain
                budget_exhausted_midrow = True
                break
            budget_left -= 1  # every ATTEMPT consumes budget (heal semantics)
            try:
                emb = mgr.embedder.embed(chunk.text)
                mgr.vectors.upsert(key, emb, _chunk_vector_metadata(mgr, row, chunk, fingerprint))
                embedded_chunks += 1
                consecutive_failures = 0
            except Exception as exc:
                row_ok = False
                failed_chunks += 1
                consecutive_failures += 1
                logger.debug(
                    "session_ledger: chunk embed failed for %s#%d: %s",
                    row.id[:8],
                    chunk.index,
                    exc,
                )
                break  # the row is retried by the next pass (per-chunk resume)
        if row_ok:
            embedded_rows += 1
        elif budget_exhausted_midrow:
            # Budget exhausted with stale chunks left — the row is
            # PARTIAL, not failed: the queue drain re-queues it and the
            # next pass resumes from the first stale chunk (the
            # convergence guarantee).
            partial_rows += 1
        if consecutive_failures >= LEDGER_EMBED_CONSECUTIVE_FAILURE_CUTOFF:
            logger.warning(
                "session_ledger: %d consecutive chunk-embed failures — embedder %r "
                "looks dead, stopping the pass early (checked=%d embedded_rows=%d "
                "chunks=%d failed=%d)",
                consecutive_failures,
                fingerprint,
                checked,
                embedded_rows,
                embedded_chunks,
                failed_chunks,
            )
            break
    return {
        "rows_checked": checked,
        "rows_fresh": fresh_rows,
        "rows_embedded": embedded_rows,
        "rows_partial": partial_rows,
        "chunks_embedded": embedded_chunks,
        "chunks_failed": failed_chunks,
        "budget_left": budget_left,
    }


def ledger_vector_scores(
    mgr: MemoryManager,
    *,
    rows: list[Memory],
    query_embedding: list[float],
) -> dict[str, float]:
    """Best-chunk cosine per ledger row against a query embedding.

    The session-lane vector leg's scorer. IDENTITY GATE BY CONSTRUCTION:
    only the chunk vectors keyed by THIS session's rows are ever loaded
    (``get_embeddings`` over the deterministic chunk keys of ``rows``) —
    no foreign vector participates, no store-wide top-k is consulted.
    A row scores as its BEST chunk (standard passage-level max). Rows
    with no stored chunk vector simply do not appear (the async queue
    may not have reached them — the FTS leg still serves them).
    """
    cfg = mgr.settings.session_ledger
    per_row: dict[str, list[str]] = {}
    for row in rows:
        envelope = row.metadata.get("ledger")
        if not isinstance(envelope, dict):
            continue
        chunks = ledger_chunks(row.content, max_tokens=cfg.chunk_max_tokens)
        per_row[row.id] = [ledger_chunk_key(row.id, chunk.index) for chunk in chunks]
    keys = [key for row_keys in per_row.values() for key in row_keys]
    if not keys:
        return {}
    stored = mgr.vectors.get_embeddings(keys)
    if not stored:
        return {}
    q: np.ndarray = np.asarray(query_embedding, dtype=np.float32)
    q_norm = float(np.linalg.norm(q))
    if q_norm == 0:
        return {}
    q = q / q_norm
    scores: dict[str, float] = {}
    for row_id, row_keys in per_row.items():
        best: float | None = None
        for key in row_keys:
            emb = stored.get(key)
            if emb is None:
                continue
            v: np.ndarray = np.asarray(emb, dtype=np.float32)
            v_norm = float(np.linalg.norm(v))
            if v_norm == 0:
                continue
            cosine = float(np.dot(v / v_norm, q))
            best = cosine if best is None else max(best, cosine)
        if best is not None and best > 0.0:
            scores[row_id] = best
    return scores


# ── Session-lane recall (the identity-gated read) ────────────────────────────


def session_lane_recall(
    mgr: MemoryManager,
    *,
    project: str,
    session: str,
    query: str | None,
) -> tuple[list[tuple[Memory, float]], dict[str, Any]]:
    """Recall THIS session's ledger rows for the assemble session-lane.

    Identity gate, STRICT (SecE condition 4): the session's rows are
    fetched by the index-backed ``(project, rewrite_source,
    rewrite_session)`` equality — a different session or a different
    project structurally cannot contribute (the belt: every row is
    re-checked with :func:`is_session_ledger_row` + envelope equality
    after materialization).

    Ranking R14.2 = hybrid: FTS leg + VECTOR leg, RRF fusion (contract
    §4: "with R14.2 — vector-leg + FTS-leg, RRF merge, freshness
    tie-break (seq desc)"). The vector leg embeds the query and scores
    ONLY the chunk vectors keyed by this session's rows
    (:func:`ledger_vector_scores` — identity gate by construction); the
    fusion weight rides ``search.hybrid_alpha`` (the knowledge legs'
    knob), k = :data:`LANE_RRF_K`. Anti-stickiness floor (contract
    §4.3 item 1): the relevance floor applies PER LEG — FTS below
    ``lane_min_score`` and vector cosine below ``lane_min_score`` are
    dropped before the fusion, so a garbage query leaves BOTH legs
    silent and the lane says nothing (silence beats noise). Fused-score
    ties break by ``seq`` DESCENDING — the freshest material first,
    equally deterministic. A failing leg degrades to the other one
    (vector failure = the ≤120 s FTS-only degradation state, counter in
    ``meta``); the assemble stage-4 scan stays fail-closed regardless.

    Returns ``(hits, meta)`` where each hit is ``(memory, fused_score)``
    in serving order; ``meta`` carries the lane counters (no content,
    deterministic across calls). Knob-off / opted-out / query-less /
    zero-hit paths all return ``([], meta)`` — the assemble output stays
    byte-identical to the ledger-absent pipeline (pinned).
    """
    cfg = mgr.settings.session_ledger
    meta: dict[str, Any] = {
        "enabled": cfg.enabled,
        "project_opted_out": False,
        "query": None,
        "candidates": 0,
        "floor_filtered": 0,
        "served": 0,
        "vector_leg_failed": False,
        "vector_candidates": 0,
    }
    if not cfg.enabled or project_has_opt_out(mgr, project):
        meta["project_opted_out"] = project_has_opt_out(mgr, project)
        return [], meta
    effective = query.strip() if query else ""
    meta["query"] = effective or None
    if not effective:
        return [], meta

    # The identity-gated row set: ONE fetch backs both legs (the FTS join
    # and the vector scoring are restricted to these ids).
    rows = mgr.sqlite.ledger_rows(project, session)
    row_by_id = {row.id: row for row in rows}

    def _seq_of(row_id: str) -> int:
        envelope = row_by_id[row_id].metadata.get("ledger") if row_id in row_by_id else None
        seq = envelope.get("seq") if isinstance(envelope, dict) else 0
        return seq if isinstance(seq, int) else 0

    # ── FTS leg (R14.1 semantics preserved) ──────────────────────────────
    fts_scores: dict[str, float] = {}
    fts_ids: set[str] = set()
    fts_floor_filtered = 0
    try:
        hits = mgr.sqlite.fts_search(
            effective, limit=max(cfg.lane_max_blocks * 4, 16), project=project
        )
    except Exception as exc:
        logger.warning("session_lane: FTS leg failed (vector leg continues): %s", exc)
        hits = []
    for memory, score in hits:
        if not is_session_ledger_row(memory):
            continue
        if ledger_session_of(memory) != session:
            continue
        fts_ids.add(memory.id)
        if score < cfg.lane_min_score:
            fts_floor_filtered += 1
            continue
        fts_scores[memory.id] = score

    # ── Vector leg (R14.2): embed query, score THIS session's chunks ─────
    vec_scores: dict[str, float] = {}
    if cfg.vectors_enabled:
        try:
            query_embedding = mgr.embedder.embed(effective)
            vec_scores = ledger_vector_scores(mgr, rows=rows, query_embedding=query_embedding)
        except Exception as exc:
            # Degradation contract: a vector-leg failure costs nothing —
            # the lane degrades to FTS-only for this assembly (and the
            # async queue keeps catching up in the background).
            logger.warning("session_lane: vector leg failed (FTS-only): %s", exc)
            meta["vector_leg_failed"] = True
    vec_floor_filtered = 0
    strong_vec: dict[str, float] = {}
    for row_id, score in vec_scores.items():
        if score < cfg.lane_min_score:
            vec_floor_filtered += 1
        else:
            strong_vec[row_id] = score

    meta["candidates"] = len(fts_ids | set(vec_scores))
    meta["vector_candidates"] = len(vec_scores)
    meta["floor_filtered"] = fts_floor_filtered + vec_floor_filtered
    if not fts_scores and not strong_vec:
        return [], meta

    # ── RRF fusion (same k as the knowledge legs; seq-desc tie-break) ────
    fts_leg = sorted(fts_scores.items(), key=lambda kv: (-kv[1], -_seq_of(kv[0])))
    vec_leg = sorted(strong_vec.items(), key=lambda kv: (-kv[1], -_seq_of(kv[0])))
    alpha = mgr.settings.search.hybrid_alpha
    fused: dict[str, float] = {}
    for rank, (row_id, _score) in enumerate(fts_leg, start=1):
        fused[row_id] = fused.get(row_id, 0.0) + (1 - alpha) / (LANE_RRF_K + rank)
    for rank, (row_id, _score) in enumerate(vec_leg, start=1):
        fused[row_id] = fused.get(row_id, 0.0) + alpha / (LANE_RRF_K + rank)

    ranked = sorted(fused.items(), key=lambda kv: (-kv[1], -_seq_of(kv[0])))
    served: list[tuple[Memory, float]] = []
    for row_id, score in ranked[: cfg.lane_max_blocks]:
        row = row_by_id.get(row_id)
        if row is None:  # pragma: no cover — both legs come from `rows`
            continue
        served.append((row, score))
    meta["served"] = len(served)
    return served, meta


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
