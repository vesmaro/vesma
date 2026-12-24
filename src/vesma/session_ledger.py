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

R14.4 (hygiene phase — archcom contract §4 row R14.4 + ADR-0059 §9):

* **Closure rotation** — flushing the ``close`` role runs the closure
  plane: every row of the session is stamped ``ledger.closed_at`` (the
  chain is sealed; content untouched, byte-verify stays valid), the
  session's serving cursor is retired (per-row cursor records removed —
  data rows and vectors are NEVER deleted here, purge is separate), and
  the manager's active session pointers are rotated (the in-memory
  ``retrieval_iso`` stamp and any pending async assemble handles bound
  to the session are dropped). A closed session is no longer a LIVE
  serving target: :func:`session_lane_recall` returns zero hits (its
  meta flags ``closed=True``). Late writes into a closed session are
  still accepted and carry the session closure stamp (no data loss —
  the rollout ingester never stalls); the consolidated entity in
  external memory is the caller's G3 checkpoint, the ledger's raw rows
  never promote.
* **TTL cleanup** — :func:`ledger_ttl_cleanup` purges rows older than
  ``ttl_days`` (default 30, anchored at row creation) through the SAME
  cascade as purge (memories + FTS triggers + vectors incl. chunks +
  serving-cursor records + the byte counter), bounded per run by
  ``ttl_cleanup_max_rows`` and idempotent. The processor loop calls it
  on the ``ttl_cleanup_interval_sec`` cadence (the ccr-cleanup pattern,
  never a new worker); the global kill switch or
  ``ttl_cleanup_enabled=false`` turns it into a no-op.
* **Serving cursor / decay** — per-row-id state (``led:serve:<id>`` —
  the cursor lives per-row-id, never separate; a row deletion kills it
  by row-loss and the cascade removes the keys too) tracks how often a
  session-lane block was served and its consecutive streak. A repeated
  block's fused rank is multiplied by ``serving_decay ** served_count``
  and a block already served ``serving_max_consecutive`` times in a row
  is SKIPPED (contract gate: sticky chunks are not served a 3rd time in
  a row; the skip resets the streak). Recording happens on the assemble
  path only (the blocks the budget stage actually included) —
  :func:`session_lane_recall` stays a pure read. Knob-off pins the R14.3
  output byte-for-byte. A process-local chunk-plan LRU cache removes
  the R14.2 cost of re-tokenizing the session's rows on every assemble
  (the vector leg only needs the chunk KEYS, not the split texts).

Still out of scope: peer-lane (R14.6), sector layout (R14.7).

Audit discipline: flush / serve / purge / verify / close / ttl events
are journalled (counters only — never content) via :mod:`vesma.audit`;
per-session scan-hit / redaction / serving / TTL counters surface in
``stats()["session_ledger"]`` health data without content.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
from collections import OrderedDict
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

# ── R14.4 hygiene-plane constants (contract §4 row R14.4 + ADR-0059 §9) ──────

#: Per-row-id serving-cursor record prefix (meta table; value JSON
#: ``{"c": served_count, "s": consecutive_streak, "t": last_step}``).
#: The cursor lives PER ROW ID, never as a separate per-session object:
#: a purged row kills its record by row-loss (and the cascade removes
#: the key explicitly). Counters only — never content.
SERVE_CURSOR_PREFIX: Final[str] = "led:serve:"

#: Global serving-cursor counters (meta table, JSON): ``served_total``,
#: ``decayed_total``, ``sticky_skipped_total`` — counters only, the
#: health surface reads them; served_total is decremented when rows
#: (and their cursor records) are cascaded away.
SERVE_STATS_META_KEY: Final[str] = "led:serve_stats"

#: Process-local chunk-plan LRU cap (keys only — derived from row ids +
#: content hashes; no content). The R14.2 vector leg needs the chunk
#: KEYS per row, and re-tokenizing the session's rows on every assemble
#: cost tens of milliseconds; the cache removes that after the first
#: assembly of a row (content_hash-keyed: ledger rows are immutable).
#: Entry cap 1024 keeps the worst-case key-only footprint modest (a
#: 1 MiB row's chunk-key tuple is ~tens of KiB; a live session's rows
#: are far below the cap and cold entries evict LRU).
CHUNK_PLAN_CACHE_CAP: Final[int] = 1024

#: TTL cleanup persisted counters (meta table; counters only):
TTL_LAST_RUN_META_KEY: Final[str] = "led:ttl:last_run_at"
TTL_RUNS_META_KEY: Final[str] = "led:ttl:runs"
TTL_ROWS_PURGED_META_KEY: Final[str] = "led:ttl:rows_purged_total"
TTL_VECTORS_PURGED_META_KEY: Final[str] = "led:ttl:vectors_purged_total"
TTL_SESSIONS_META_KEY: Final[str] = "led:ttl:sessions_total"
TTL_LAST_ROWS_META_KEY: Final[str] = "led:ttl:last_rows"
TTL_LAST_VECTORS_META_KEY: Final[str] = "led:ttl:last_vectors"

#: Serialises serving-cursor read-modify-write + cursor cascades
#: process-wide (MVP single-process, like _FLUSH_LOCK).
_CURSOR_LOCK = threading.Lock()

#: Process-local chunk-plan cache state (guarded by its own lock; lock
#: order is always _CURSOR_LOCK → _chunk_plan_lock, never reversed).
_chunk_plan_cache: OrderedDict[tuple[str, str, int], tuple[str, ...]] = OrderedDict()
_chunk_plan_lock = threading.Lock()
_chunk_plan_hits = 0
_chunk_plan_misses = 0


def _row_chunk_keys(row: Memory, max_tokens: int) -> tuple[str, ...]:
    """Chunk-vector keys of one ledger row — cached by (id, hash, cap).

    The vector-leg scorer only needs the KEYS (not the chunk texts), so
    the expensive tokenizer pass is paid ONCE per row and reused across
    assemblies (the R14.2 checkpoint's per-assemble tokenization cost).
    Ledger rows are content-immutable (hash-pinned), so the envelope's
    ``content_hash`` is the safe cache-key half; a token-cap change or a
    hash mismatch misses naturally. Bounded LRU (``CHUNK_PLAN_CACHE_CAP``).
    """
    global _chunk_plan_hits, _chunk_plan_misses
    envelope = row.metadata.get("ledger")
    row_hash = ""
    if isinstance(envelope, dict):
        value = envelope.get("content_hash")
        if isinstance(value, str):
            row_hash = value
    if not row_hash:
        row_hash = content_hash(row.content)
    cache_key = (row.id, row_hash, int(max_tokens))
    with _chunk_plan_lock:
        hit = _chunk_plan_cache.get(cache_key)
        if hit is not None:
            _chunk_plan_cache.move_to_end(cache_key)
            _chunk_plan_hits += 1
            return hit
    chunks = ledger_chunks(row.content, max_tokens=max_tokens)
    keys = tuple(ledger_chunk_key(row.id, chunk.index) for chunk in chunks)
    with _chunk_plan_lock:
        _chunk_plan_cache[cache_key] = keys
        _chunk_plan_misses += 1
        while len(_chunk_plan_cache) > CHUNK_PLAN_CACHE_CAP:
            _chunk_plan_cache.popitem(last=False)
    return keys


def chunk_plan_cache_stats() -> dict[str, int]:
    """Counters of the process-local chunk-plan cache (health metrics)."""
    with _chunk_plan_lock:
        return {
            "entries": len(_chunk_plan_cache),
            "hits": _chunk_plan_hits,
            "misses": _chunk_plan_misses,
        }


def _drop_chunk_plan_entries(memory_ids: list[str]) -> None:
    """Drop cached chunk plans of the given row ids (purge / TTL / close)."""
    if not memory_ids:
        return
    drop = set(memory_ids)
    with _chunk_plan_lock:
        stale = [key for key in _chunk_plan_cache if key[0] in drop]
        for key in stale:
            del _chunk_plan_cache[key]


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


class LedgerCloseForbiddenError(RuntimeError):
    """Close refused: the caller agent is not the session's bound owner.

    SecE R14.4 P2-1 — the close path is identity-bound on the #251
    session→agent plane (first-closer binds via ``bind_session_agent``);
    a foreign agent closing a session already bound to another is
    refused. NOT a validation error (422) and NOT backpressure (429):
    REST maps to 403 (Forbidden). The refusal happens BEFORE any ledger
    write, so the session's rows/cursor/byte-counter are untouched.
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


# ── R14.4 closure rotation (the contract §4 row: «рокировка при закрытии») ────


def _session_closed_at(rows: list[Memory]) -> str | None:
    """The earliest ``ledger.closed_at`` stamp among the session's rows.

    Closure is derived from the rows themselves (no separate per-session
    closure key): the closure plane stamps every row, so the presence of
    a stamp IS the closed state; the earliest stamp is the canonical
    closure timestamp (a re-close or late write never moves it).
    """
    stamps: list[str] = []
    for row in rows:
        envelope = row.metadata.get("ledger")
        if isinstance(envelope, dict):
            value = envelope.get("closed_at")
            if isinstance(value, str) and value:
                stamps.append(value)
    return min(stamps) if stamps else None


def _delete_cursor_records_locked(mgr: MemoryManager, memory_ids: list[str]) -> tuple[int, int]:
    """Delete the per-row serving-cursor records of ``memory_ids`` (lock held).

    Returns ``(entries_removed, served_removed)``. The global
    ``served_total`` counter is decremented by the served counts of the
    removed records (cumulative ``decayed``/``sticky_skipped`` counters
    stay as lifetime totals). Also drops the process-local chunk plans
    of the ids. Caller holds :data:`_CURSOR_LOCK`.
    """
    if not memory_ids:
        return 0, 0
    keys = [f"{SERVE_CURSOR_PREFIX}{memory_id}" for memory_id in memory_ids]
    existing = mgr.sqlite.get_meta_many(keys)
    served_removed = 0
    for raw in existing.values():
        record = _parse_cursor_record(raw)
        if record is not None:
            served_removed += record["c"]
    removed = mgr.sqlite.delete_meta_many(list(existing.keys())) if existing else 0
    _drop_chunk_plan_entries(memory_ids)
    if served_removed:
        _adjust_serve_stats_locked(mgr, served=-served_removed)
    return removed, served_removed


def _apply_session_closure(
    mgr: MemoryManager,
    *,
    project: str,
    session: str,
    closed_at: str,
) -> dict[str, int]:
    """Run the closure rotation for one session (R14.4).

    Three rotations, ZERO data loss (rows, content, vectors stay; purge
    and TTL are separate surfaces):

    1. **Ledger chain sealed** — ``ledger.closed_at`` stamped on every
       row of the session that lacks it (content untouched; verify
       stays valid).
    2. **Serving cursor retired** — the session's per-row cursor records
       are removed (the closed session's serving state is rotated out);
       the global served_total folds out their counts.
    3. **Active pointers rotated** — the manager drops the session's
       in-memory ``retrieval_iso`` stamp and any pending async assemble
       handles bound to the session (a closed session must not hand out
       a redeemable raw context handle).
    """
    rows_stamped = mgr.sqlite.stamp_ledger_closed_at(project, session, closed_at)
    ids = mgr.sqlite.ledger_row_ids(project, session)
    with _CURSOR_LOCK:
        cursor_removed, _served_removed = _delete_cursor_records_locked(mgr, ids)
    pointers = mgr.rotate_session_serving_pointers(session)
    return {
        "rows_stamped": rows_stamped,
        "cursor_entries_removed": cursor_removed,
        **pointers,
    }


# ── R14.4 serving cursor / decay (the contract §4 «анти-липкость») ───────────


def _parse_cursor_record(raw: str | None) -> dict[str, int] | None:
    """Parse one per-row cursor record ``{"c", "s", "t"}`` — invalid → None.

    Corrupt/foreign meta values are treated as absent (fail-safe: the
    cursor simply forgets the row; no boost, no skip, no crash).
    """
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    out: dict[str, int] = {}
    for key in ("c", "s", "t"):
        value = data.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return None
        out[key] = value
    return out


def _read_session_cursors(mgr: MemoryManager, row_ids: list[str]) -> dict[str, dict[str, int]]:
    """Read the serving-cursor records of the given session rows (one batch)."""
    if not row_ids:
        return {}
    keys = [f"{SERVE_CURSOR_PREFIX}{row_id}" for row_id in row_ids]
    raws = mgr.sqlite.get_meta_many(keys)
    out: dict[str, dict[str, int]] = {}
    for row_id in row_ids:
        record = _parse_cursor_record(raws.get(f"{SERVE_CURSOR_PREFIX}{row_id}"))
        if record is not None:
            out[row_id] = record
    return out


def _read_serve_stats(mgr: MemoryManager) -> dict[str, int]:
    """Read the global serving counters (meta JSON; counters only)."""
    stats = {"served_total": 0, "decayed_total": 0, "sticky_skipped_total": 0}
    raw = mgr.sqlite.get_meta(SERVE_STATS_META_KEY)
    if not raw:
        return stats
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return stats
    if not isinstance(data, dict):
        return stats
    for key in stats:
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            stats[key] = value
    return stats


def _adjust_serve_stats_locked(
    mgr: MemoryManager, *, served: int = 0, decayed: int = 0, sticky_skipped: int = 0
) -> None:
    """Adjust the global serving counters (caller holds :data:`_CURSOR_LOCK`)."""
    stats = _read_serve_stats(mgr)
    stats["served_total"] = max(0, stats["served_total"] + served)
    stats["decayed_total"] = max(0, stats["decayed_total"] + decayed)
    stats["sticky_skipped_total"] = max(0, stats["sticky_skipped_total"] + sticky_skipped)
    mgr.sqlite.set_meta(SERVE_STATS_META_KEY, json.dumps(stats, separators=(",", ":")))


def record_lane_serves(
    mgr: MemoryManager,
    *,
    project: str,
    session: str,
    served_ids: list[str],
    decayed: int = 0,
    sticky_skipped: int = 0,
) -> dict[str, int]:
    """Record one serving event into the R14.4 serving cursor (counters only).

    The WRITE half of the anti-stickiness cursor: called by the assemble
    session-lane AFTER the budget stage decided which blocks are actually
    included. Per-row-id state (``led:serve:<memory_id>``, JSON
    ``{c: served_count, s: consecutive_streak, t: last_step}``):

    * a serving event advances the session's step (max recorded step + 1);
    * a served row increments ``c`` and extends the streak when its
      previous step was the immediately preceding one (else resets to 1);
    * every OTHER previously-served row of the session has its streak
      reset to 0 — it was NOT served in this event, the streak broke.
      This is what makes the recall-side hard cap actually break the
      streak: a sticky-skipped row gets its streak reset here, so it can
      be served again on a later assembly (serve, serve, skip, serve…).

    Identity gate: only ids present in the session's OWN row set are
    ever written (a foreign id is ignored, counter ``served`` reflects
    the admitted set). Knob-off / kill-switch returns zeros and writes
    NOTHING. Returns counters only (never content): ``step``, ``served``,
    ``decayed``, ``sticky_skipped``, ``entries``.
    """
    cfg = mgr.settings.session_ledger
    result = {
        "step": 0,
        "served": 0,
        "decayed": int(decayed),
        "sticky_skipped": int(sticky_skipped),
        "entries": 0,
    }
    if not cfg.enabled or not cfg.serving_cursor_enabled:
        return result
    with _CURSOR_LOCK:
        row_ids = mgr.sqlite.ledger_row_ids(project, session)
        if not row_ids:
            return result
        row_id_set = set(row_ids)
        records = _read_session_cursors(mgr, row_ids)
        max_step = max((record["t"] for record in records.values()), default=0)
        step = max_step + 1
        served_set = {memory_id for memory_id in served_ids if memory_id in row_id_set}
        updates: list[tuple[str, dict[str, int]]] = []
        for row_id in row_ids:
            record = records.get(row_id)
            if row_id in served_set:
                if record is None:
                    new_record = {"c": 1, "s": 1, "t": step}
                else:
                    streak = record["s"] + 1 if record["t"] == step - 1 else 1
                    new_record = {"c": record["c"] + 1, "s": streak, "t": step}
                updates.append((row_id, new_record))
            elif record is not None and record["s"] != 0:
                updates.append((row_id, {"c": record["c"], "s": 0, "t": record["t"]}))
        for row_id, new_record in updates:
            mgr.sqlite.set_meta(
                f"{SERVE_CURSOR_PREFIX}{row_id}",
                json.dumps(new_record, separators=(",", ":")),
            )
        _adjust_serve_stats_locked(
            mgr, served=len(served_set), decayed=decayed, sticky_skipped=sticky_skipped
        )
        result["step"] = step if served_set else max_step
        result["served"] = len(served_set)
        result["entries"] = len(records) + len(served_set - set(records))
    return result


def ledger_serving_stats(mgr: MemoryManager) -> dict[str, Any]:
    """Health view of the R14.4 serving-cursor plane (counters only).

    ``cursor_entries`` is the live count of per-row cursor records
    (index-backed meta key range); ``served_total``/``decayed_total``/
    ``sticky_skipped_total`` are the cumulative counters; the chunk-plan
    cache stats close the R14.2 tokenization-cost loop.
    """
    cfg = mgr.settings.session_ledger
    stats = _read_serve_stats(mgr)
    cache = chunk_plan_cache_stats()
    # Flat scalar keys (no nested dict): the CLI stats renderer flattens one
    # level only, and a nested dict here would leak a raw Python repr into
    # the terminal (cli-audit 2026-10-08 P2, pinned by
    # test_stats_no_raw_dict_reprs).
    return {
        # CONSUMERS (vesma ledger status, health dashboards) must read the
        # FLAT ``vector_plan_cache_*`` keys — there is no nested
        # ``vector_plan_cache`` dict by design (SecE P1).
        "enabled": cfg.serving_cursor_enabled,
        "decay": cfg.serving_decay,
        "max_consecutive": cfg.serving_max_consecutive,
        "cursor_entries": mgr.sqlite.count_meta_prefix(SERVE_CURSOR_PREFIX),
        "served_total": stats["served_total"],
        "decayed_total": stats["decayed_total"],
        "sticky_skipped_total": stats["sticky_skipped_total"],
        "vector_plan_cache_entries": cache["entries"],
        "vector_plan_cache_hits": cache["hits"],
        "vector_plan_cache_misses": cache["misses"],
    }


def _meta_int(mgr: MemoryManager, key: str) -> int:
    """Parse one int-valued meta key (absent/corrupt → 0)."""
    raw = mgr.sqlite.get_meta(key)
    if raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def ledger_ttl_stats(mgr: MemoryManager) -> dict[str, Any]:
    """Health view of the R14.4 TTL cleanup plane (counters only)."""
    cfg = mgr.settings.session_ledger
    return {
        "cleanup_enabled": cfg.ttl_cleanup_enabled,
        "ttl_days": cfg.ttl_days,
        "interval_sec": cfg.ttl_cleanup_interval_sec,
        "max_rows_per_run": cfg.ttl_cleanup_max_rows,
        "runs": _meta_int(mgr, TTL_RUNS_META_KEY),
        "last_run_at": mgr.sqlite.get_meta(TTL_LAST_RUN_META_KEY),
        "rows_purged_total": _meta_int(mgr, TTL_ROWS_PURGED_META_KEY),
        "vectors_purged_total": _meta_int(mgr, TTL_VECTORS_PURGED_META_KEY),
        "sessions_total": _meta_int(mgr, TTL_SESSIONS_META_KEY),
        "last_rows_purged": _meta_int(mgr, TTL_LAST_ROWS_META_KEY),
        "last_vectors_deleted": _meta_int(mgr, TTL_LAST_VECTORS_META_KEY),
    }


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
            remaining rows). Supplying it marks this as a CLOSE and runs
            the identity gate (SecE P2-1): the caller ``agent`` must match
            the session's #251 binding, and the first closer of an unbound
            session becomes its binder.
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
        LedgerCloseForbiddenError: A ``close_note`` was given by an agent
            that is not the session's bound owner (first-closer binding,
            SecE P2-1; REST maps to 403).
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

    # ── R14.4 / SecE P2-1: close-path identity binding. A close is NOT ──
    # ── "any bearer closes any session": the caller agent must match   ──
    # ── the session's binding on the #251 session→agent plane. The     ──
    # ── FIRST closer of an unbound session becomes its binder          ──
    # ── (``bind_session_agent`` is first-writer-wins, atomic); a close  ──
    # ── by a different agent than the bound owner is refused with      ──
    # ── ZERO ledger side effects (no write, no cursor/closure change)   ──
    # ── — checked BEFORE redaction + the flush lock. Covers BOTH the    ──
    # ── CLI (``ledger close``) and the REST flush path: they share this  ──
    # ── single write surface. The CLI stays trusted at the OS boundary  ──
    # ── (its ``--agent`` is taken at face value, same as REST's body).  ──
    if close_note is not None:
        bound_agent = mgr.sqlite.bind_session_agent(session, agent)
        if bound_agent != agent:
            logger.warning(
                "session_ledger: close REFUSED project=%s session=%s claimed_agent=%s "
                "bound_agent=%s — first-closer identity binding mismatch (SecE P2-1)",
                project,
                session,
                agent,
                bound_agent,
            )
            raise LedgerCloseForbiddenError(
                f"session {session!r} is bound to agent {bound_agent!r}; refusing "
                f"close by agent {agent!r} (first-closer identity binding, #251 plane)"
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
        existing_closed_at: str | None = None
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
                # R14.4: a closed session stays closed — late writes are
                # accepted (no loss) and carry the session closure stamp.
                closed_val = row_envelope.get("closed_at")
                if (
                    isinstance(closed_val, str)
                    and closed_val
                    and (existing_closed_at is None or closed_val < existing_closed_at)
                ):
                    existing_closed_at = closed_val
        next_seq = (max(existing_seqs) + 1) if existing_seqs else 0

        written: list[dict[str, Any]] = []
        envelope: dict[str, Any]
        close_written_ts: str | None = None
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
                close_written_ts = datetime.now(UTC).isoformat()
                envelope["closed_at"] = close_written_ts
            elif existing_closed_at is not None:
                envelope["closed_at"] = existing_closed_at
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

        # ── R14.4 closure rotation: a close-role item (written or a ──────
        # ── deduplicated re-delivery, so an upgraded store heals too) ────
        # ── runs the closure plane under the flush lock: chain sealed, ───
        # ── serving cursor retired, active pointers rotated. Data is ─────
        # ── NEVER deleted here (purge/TTL are separate surfaces). ────────
        closure: dict[str, int] | None = None
        if any(role == "close" for role, *_ in redacted):
            closure_ts = close_written_ts or existing_closed_at or datetime.now(UTC).isoformat()
            closure = _apply_session_closure(
                mgr, project=project, session=session, closed_at=closure_ts
            )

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
    if closure is not None:
        logger.info(
            "session_ledger: closed project=%s session=%s rows_stamped=%d "
            "cursor_removed=%d pointers_rotated=%d async_dropped=%d",
            project,
            session,
            closure["rows_stamped"],
            closure["cursor_entries_removed"],
            closure["pointers_rotated"],
            closure["async_handles_dropped"],
        )
        _journal(
            mgr,
            event="close",
            project=project,
            session=session,
            rows_stamped=closure["rows_stamped"],
            cursor_entries_removed=closure["cursor_entries_removed"],
            pointers_rotated=closure["pointers_rotated"],
            async_handles_dropped=closure["async_handles_dropped"],
        )
    receipt: dict[str, Any] = {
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
    if closure is not None:
        # R14.4 — additive ONLY on the close-role path (the non-close
        # receipt shape stays byte-identical to R14.1).
        receipt["closed"] = True
        receipt["closure"] = closure
    return receipt


def ledger_flush_headroom(
    mgr: MemoryManager,
    project: str,
    session: str,
    *,
    priority: str = PRIORITY_NORMAL,
) -> int:
    """How many NEW rows the flush quota can still accept right now.

    Advisory snapshot of the same class-split buckets
    :func:`ledger_flush` enforces (contract §2.2): the smaller of the
    per-session and the per-project room in the current minute window
    for ``priority``. ``-1`` = unbounded (both knobs of the class are 0
    — the limit is OFF, mirroring the flush's ``limit > 0`` gate).

    This is a READ, not a reservation: a racing writer can still make
    the next flush refuse — the enforcement stays batch-atomic inside
    :func:`ledger_flush` (the flush surface's contract is untouched).
    Backs the R14.3 rollout ingester's partial-safe grouping (default
    deadlock map ae7564d5: a group built to ``max_items_per_flush``
    ABOVE the limiter refused WHOLE forever — ``recent + incoming >
    limit`` holds at ``recent=0`` — so the offset could never move).
    """
    cfg = mgr.settings.session_ledger
    minute_ago = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    compact = priority == PRIORITY_COMPACT
    room: int | None = None
    per_session_limit = (
        cfg.priority_writes_per_minute_per_session if compact else cfg.writes_per_minute_per_session
    )
    if per_session_limit > 0:
        recent = mgr.sqlite.count_recent_ledger_rows(
            project, session, minute_ago, priority=priority
        )
        room = max(0, per_session_limit - recent)
    per_project_limit = (
        cfg.priority_writes_per_minute_per_project if compact else cfg.writes_per_minute_per_project
    )
    if per_project_limit > 0:
        proj_rows, _ = mgr.sqlite.count_recent_ledger_rows_by_project(
            project, minute_ago, priority=priority
        )
        proj_room = max(0, per_project_limit - proj_rows)
        room = proj_room if room is None else min(room, proj_room)
    return -1 if room is None else room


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


# ── Purge cascade (SecE P0) + R14.4 TTL cleanup ──────────────────────────────


def _purge_derivatives(mgr: MemoryManager, ids: list[str]) -> tuple[int, int]:
    """Delete every derivative behind the given ledger row ids (R14.1/R14.4).

    Shared by the full-session purge and the TTL cleanup cascade:

    * vector rows per id INCLUDING the R14.2 chunk vectors (the
      ``{id}#{i}`` family — ``delete_with_chunks`` removes the whole
      family in one statement and never orphans a chunk behind a deleted
      row); a vector-store failure is a warning (the row delete still
      runs — idempotent recovery on the next pass);
    * the per-row serving-cursor records (``led:serve:<id>``) under the
      cursor lock, folding their served counts out of the global
      ``served_total`` counter;
    * the process-local chunk-plan cache entries of the ids.
    """
    vectors_deleted = 0
    for memory_id in ids:
        try:
            vectors_deleted += mgr.vectors.delete_with_chunks(memory_id)
        except Exception as exc:  # pragma: no cover — vector store absence
            logger.warning(
                "session_ledger purge: vector delete failed for %s: %s", memory_id[:8], exc
            )
    with _CURSOR_LOCK:
        cursor_removed, _served_removed = _delete_cursor_records_locked(mgr, ids)
    return vectors_deleted, cursor_removed


def ledger_purge(mgr: MemoryManager, *, project: str, session: str) -> dict[str, Any]:
    """Cascade-purge one session's ledger (``vesma ledger purge <session>``).

    Order (contract §3: memories + векторы + FTS + производные + cursors,
    journal без содержимого): ids pre-flighted (the receipt names them),
    vector rows deleted per id INCLUDING the R14.2 chunk vectors (the
    ``{id}#{i}`` family — the purge cascade must never orphan a vector
    behind a deleted row), serving-cursor records removed (R14.4: the
    cursor lives per-row-id — we delete the keys explicitly AND the
    row-loss would kill them anyway), the memory rows deleted (the FTS5
    external-content triggers fire per row; ``memory_edges`` rows
    cascade by FK), then the global byte counter is recomputed EXACTLY.
    Idempotent: purging an absent session is a zero-row success.
    """
    _validate_flush_identity(project, "a", session)
    # Serialize with flush / TTL (the _FLUSH_LOCK protocol: the byte
    # counter and the dedup/quota reads must observe one store state).
    with _FLUSH_LOCK:
        ids = mgr.sqlite.ledger_row_ids(project, session)
        vectors_deleted, cursor_removed = _purge_derivatives(mgr, ids)
        rows_deleted = mgr.sqlite.delete_ledger_rows(project, session)
        _, exact_bytes = mgr.sqlite.ledger_totals()
        mgr.sqlite.set_meta(BYTES_TOTAL_META_KEY, str(exact_bytes))
    logger.info(
        "session_ledger: purge project=%s session=%s rows=%d vectors=%d cursor=%d bytes_left=%d",
        project,
        session,
        rows_deleted,
        vectors_deleted,
        cursor_removed,
        exact_bytes,
    )
    _journal(
        mgr,
        event="purge",
        project=project,
        session=session,
        rows=rows_deleted,
        vectors=vectors_deleted,
        cursor_entries=cursor_removed,
        bytes_left=exact_bytes,
    )
    return {
        "status": "ok",
        "project": project,
        "session": session,
        "rows_deleted": rows_deleted,
        "vectors_deleted": vectors_deleted,
        "cursor_entries_removed": cursor_removed,
        "ledger_bytes_total": exact_bytes,
        "purged_ids": ids,
    }


def ledger_ttl_cleanup(mgr: MemoryManager, *, now: datetime | None = None) -> dict[str, Any]:
    """Purge expired ledger rows through the cascade (R14.4; contract §3 TTL).

    Expiry is anchored at row creation: ``created_at < now - ttl_days``
    (strictly older — a row exactly at the cutoff is retained). The
    selection materializes identity columns only (id/project/session —
    never content), bounded by ``ttl_cleanup_max_rows`` per run; the
    cascade is the SAME one purge uses (vectors incl. chunks + FTS
    triggers + serving-cursor records + byte-counter recompute), so a
    run is idempotent and a backlog drains over ticks.

    Gates: the global kill switch (``enabled=false``) and the cleanup
    knob (``ttl_cleanup_enabled=false``) both make this a NO-OP that
    writes nothing (byte-identical pin). Per-project opt-out does NOT
    block TTL cleanup — retention/data-minimization applies uniformly.

    Persists ``led:ttl:*`` counters for the health surface and journals
    a ``ledger.ttl`` audit line (counters only, never content) when rows
    were actually purged. Returns counters only.
    """
    cfg = mgr.settings.session_ledger
    counters: dict[str, Any] = {
        "enabled": bool(cfg.enabled and cfg.ttl_cleanup_enabled),
        "ttl_days": cfg.ttl_days,
        "rows_purged": 0,
        "vectors_deleted": 0,
        "sessions_touched": 0,
        "cursor_entries_removed": 0,
        "bytes_left": 0,
        "budget_exhausted": False,
    }
    if not cfg.enabled or not cfg.ttl_cleanup_enabled:
        return counters
    now = now or datetime.now(UTC)
    cutoff = (now - timedelta(days=cfg.ttl_days)).isoformat()
    # Serialize the expiry sweep with the flush critical section (the
    # _FLUSH_LOCK protocol: seq allocation, quota and the byte counter
    # must observe ONE store state — a flush racing the sweep could read
    # a stale counter or dedup against a row being deleted). Bounded by
    # ttl_cleanup_max_rows per run; the vector/cursor side-effects run
    # under the cursor lock inside _purge_derivatives (lock order
    # _FLUSH_LOCK -> _CURSOR_LOCK, the same order closure uses).
    with _FLUSH_LOCK:
        expired = mgr.sqlite.ledger_expired_rows(cutoff, limit=cfg.ttl_cleanup_max_rows)
        ids = [row_id for row_id, _project, _session in expired]
        sessions = {(project, session) for _row_id, project, session in expired}
        vectors_deleted = 0
        cursor_removed = 0
        rows_purged = 0
        if ids:
            vectors_deleted, cursor_removed = _purge_derivatives(mgr, ids)
            rows_purged = mgr.sqlite.delete_ledger_rows_by_ids(ids)
        _, exact_bytes = mgr.sqlite.ledger_totals()
        mgr.sqlite.set_meta(BYTES_TOTAL_META_KEY, str(exact_bytes))
    budget_exhausted = bool(expired) and len(expired) >= cfg.ttl_cleanup_max_rows
    counters.update(
        {
            "rows_purged": rows_purged,
            "vectors_deleted": vectors_deleted,
            "sessions_touched": len(sessions),
            "cursor_entries_removed": cursor_removed,
            "bytes_left": exact_bytes,
            "budget_exhausted": budget_exhausted,
        }
    )
    # Persisted health counters (counters only — never content).
    mgr.sqlite.set_meta(TTL_LAST_RUN_META_KEY, now.isoformat())
    mgr.sqlite.set_meta(TTL_RUNS_META_KEY, str(_meta_int(mgr, TTL_RUNS_META_KEY) + 1))
    mgr.sqlite.set_meta(TTL_LAST_ROWS_META_KEY, str(rows_purged))
    mgr.sqlite.set_meta(TTL_LAST_VECTORS_META_KEY, str(vectors_deleted))
    if rows_purged:
        mgr.sqlite.set_meta(
            TTL_ROWS_PURGED_META_KEY,
            str(_meta_int(mgr, TTL_ROWS_PURGED_META_KEY) + rows_purged),
        )
        mgr.sqlite.set_meta(
            TTL_VECTORS_PURGED_META_KEY,
            str(_meta_int(mgr, TTL_VECTORS_PURGED_META_KEY) + vectors_deleted),
        )
        mgr.sqlite.set_meta(
            TTL_SESSIONS_META_KEY,
            str(_meta_int(mgr, TTL_SESSIONS_META_KEY) + len(sessions)),
        )
        logger.info(
            "session_ledger: ttl cleanup ttl_days=%d rows=%d vectors=%d sessions=%d "
            "cursor=%d bytes_left=%d exhausted=%s",
            cfg.ttl_days,
            rows_purged,
            vectors_deleted,
            len(sessions),
            cursor_removed,
            exact_bytes,
            budget_exhausted,
        )
        _journal(
            mgr,
            event="ttl",
            ttl_days=cfg.ttl_days,
            rows=rows_purged,
            vectors=vectors_deleted,
            sessions=len(sessions),
            cursor_entries=cursor_removed,
            bytes_left=exact_bytes,
            budget_exhausted=int(budget_exhausted),
        )
    return counters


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
    per_row: dict[str, tuple[str, ...]] = {}
    for row in rows:
        envelope = row.metadata.get("ledger")
        if not isinstance(envelope, dict):
            continue
        # R14.4 — chunk-key plan comes from the process-local LRU cache:
        # the first assembly of a row tokenizes it once, every later
        # assembly pays zero tokenizer work (the R14.2 checkpoint cost).
        per_row[row.id] = _row_chunk_keys(row, cfg.chunk_max_tokens)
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

    R14.4 closure gate: a session whose rows carry ``ledger.closed_at``
    is CLOSED — it is no longer a live serving target, so recall returns
    zero hits (``meta["closed"] = True``; the assemble output stays
    byte-identical to the ledger-absent pipeline) while the data stays
    on disk for CLI/verify/by-id access and TTL. R14.4 serving cursor:
    when ``serving_cursor_enabled`` the fused score of a previously
    served row is multiplied by ``serving_decay ** served_count`` and a
    row whose consecutive streak reached ``serving_max_consecutive`` is
    skipped (counted in ``meta["decayed"]`` / ``meta["sticky_skipped"]``).
    This function stays a PURE READ — the cursor state is written by the
    assemble path (:func:`record_lane_serves`) for the blocks actually
    included, so repeated direct recalls remain deterministic.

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

    # ── R14.4 closure gate: a closed session is not a live serving target ─
    if _session_closed_at(rows) is not None:
        meta["closed"] = True
        return [], meta

    # ── R14.4 serving cursor read (pure read; recording is assemble's job) ─
    cursor_records: dict[str, dict[str, int]] = {}
    if cfg.serving_cursor_enabled:
        cursor_records = _read_session_cursors(mgr, list(row_by_id))
        meta["decayed"] = 0
        meta["sticky_skipped"] = 0
        meta["cursor_entries"] = len(cursor_records)
        meta["cursor_step"] = max((record["t"] for record in cursor_records.values()), default=0)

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

    # ── R14.4 serving-cursor decay (anti-stickiness, contract §4) ────────
    if cfg.serving_cursor_enabled and cursor_records and fused:
        decayed = 0
        sticky_skipped = 0
        adjusted: dict[str, float] = {}
        for row_id, score in fused.items():
            record = cursor_records.get(row_id)
            if record is None:
                adjusted[row_id] = score
                continue
            if record["s"] >= cfg.serving_max_consecutive:
                # Served this many times IN A ROW already: the third
                # consecutive assembly skips it. The assemble-path
                # record resets the streak, so the skip breaks the run.
                sticky_skipped += 1
                continue
            if record["c"] > 0 and cfg.serving_decay < 1.0:
                adjusted[row_id] = score * (cfg.serving_decay ** record["c"])
                decayed += 1
            else:
                adjusted[row_id] = score
        fused = adjusted
        meta["decayed"] = decayed
        meta["sticky_skipped"] = sticky_skipped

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
