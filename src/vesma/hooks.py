"""ADR-0017 D1 / ADR-0018 — server-side lifecycle hooks (vesma #125, Wave 3).

Three integration points the harness / automation calls at the moments
of its own lifecycle. Each is a THIN wrapper over an existing manager
path — no hook owns retrieval, filtering, scanning, or compression
logic of its own:

* ``pre_llm_call``      → ``MemoryManager.assemble_context`` (W1 D1
  pipeline: recall → optional CCR → filter → MANDATORY scan → align →
  budget). Returns the assembled block; the harness injects ``text``
  into its prompt before the model call. Delivery is pinned to SYNC —
  the hook call must return something injectable now; async handles are
  manual orchestration via ``vesma_assemble_context`` and are
  deliberately not exposed here.
* ``on_session_start``  → ``MemoryManager.recall_context`` (recent
  checkpoints). Returns session bootstrap state.
* ``session_start``     → ``MemoryManager.ledger_flush`` (R14.3 compact
  bridge): ingests the harness SessionStart event as the session's
  identity event in the Session Context Ledger — the WRITE twin of
  ``on_session_start`` (details in the surfaces section below).
* ``post_tool_call``    → ``MemoryManager.compress_content`` (CCR) when
  autocompression is enabled — THE autocompression entry point
  (ADR-0018 Phase 1). Returns the CCR envelope; the harness substitutes
  ``compressed_text`` (marker-headed) for the raw tool output in its
  window.

Identity is REQUIRED on every hook call (``session`` + ``project`` +
``agent``). For ``post_tool_call`` this is not ergonomics — it is the
A2 register N2 MANDATE (ADR-0018 residual register, ArchCom
2026-08-27): an identity-less compress call mints a NULL-issuer cache
row, and NULL-issuer rows are UNVERIFIABLE under strict marker
validation — identity-less automation compression would silently brick
its own future rehydrations. Every ``compress_content`` call from this
module carries the caller's ``(agent, session)``; the hook boundary
refuses calls without them.

Entry invariant (ADR-0018): every LTM → context path passes secret
scan, provenance wrapper, and status gate — VERIFIED per hook, not
re-implemented:

* ``pre_llm_call`` — the scan/provenance/status stages live INSIDE
  ``assemble_context`` (``_scan_stage``, ``build_provenance``,
  ``CONTEXT_ADMISSIBLE_STATUSES`` recall gate); the hook adds nothing
  and removes nothing.
* ``on_session_start`` — ``recall_context`` returns raw stored rows
  (the recall path itself has no issuance scan), so THIS channel owns
  the boundary scan — mirroring ``vesma_recall_context`` / POST
  ``/context/recall``: each checkpoint's content is
  ``scan_issuance``-scanned before it enters the response; refuse mode
  drops the checkpoint (logged with the memory id).
* ``post_tool_call`` — the compressed output is the CALLER'S content,
  not an LTM read (no entry-invariant path); the LTM write inside
  ``compress_content`` runs the Layer-1 store-time scan
  (``ccr_store`` verdict) and records the A2 issuer ledger from the
  threaded identity.

Configuration (``hooks.`` section, :class:`vesma.config.HooksConfig`):
minimal by design — three knobs: ``hooks.auto_compress`` (default False;
the per-call ``auto_compress`` argument overrides it per invocation),
``hooks.max_output_chars`` (default 1,048,576 chars — the post_tool_call
COMPRESSION cap, W3 review F3 as re-ratified by ADR-0053: over-cap skips
the compression, never the scan) and ``hooks.post_tool_call_deadline_ms``
(default 300 — the ADR-0053 synchronous compression budget; 0 disables;
the per-call ``deadline_ms`` argument overrides it per invocation). The
read-only hooks need no enablement: they add no capability the server
surfaces do not already expose.

ADR-0053 B1.2 — the typed skip journal + the unscanned mark. Every
``post_tool_call`` skip of the output-interception channel is a TYPED
ledger event (``codemode_events``, ``kind='fallback'``,
``meta.skip_reason`` from the born-final ``CODEMODE_SKIP_REASONS`` —
``over_cap`` / ``compress_off`` / ``timeout`` / ``no_gain`` here;
``scan_masked`` is
written by the CCR issuance path in the manager; ``transport_error`` is
reserved for the B1.3 reconciliation job) AND, when the raw output
reaches the caller unscanned, the response carries ``unscanned: true``
(§Контролы B п.1: «молчаливый fail-open не акцептируем» — a raw
passthrough with neither the mark nor the event is forbidden).

Surfaces: one grouped MCP tool ``vesma_hooks`` with
``action: enum [pre_llm_call, on_session_start, session_start, post_tool_call]``
(the vesma #97 action:enum pattern — NOT oneOf), and REST
``POST /hooks/{action}`` (one parametric route — the actions share the
session/project/agent spine; three literal routes would triplicate the
same body model). Both call :func:`dispatch_hook`.

R14.3 (VESMA-R14.3, archcom 2026-12-21 session-context-ledger contract)
adds the FOURTH action ``session_start`` — the INGEST twin of
``on_session_start``: where ``on_session_start`` READS (recall for the
bootstrap), ``session_start`` WRITES the harness's SessionStart event
into the Session Context Ledger as the session's identity event. The
payload is the harness's own hook envelope (``hook_event_name``,
``source: startup|compact|resume``, ``session_id``/``sessionId``,
``cwd``, ``agent``, ``model``, ``timestamp`` — snake and camel
spellings accepted). ONLY the enumerated identity fields are persisted,
in a canonical deterministic rendering; ``transcript_path`` is
deliberately NEVER persisted (the writer-probe verdict 854cb469: the
field is empty/ephemeral — persisting it would store a dangling path).
Validation is FAIL-CLOSED at this boundary: unknown ``source``,
a non-ISO ``timestamp``, a payload ``session_id`` that disagrees with
the route identity — all refuse the whole event (422). The ledger
write reuses the ONE flush surface (rate limits, at-rest redaction,
content-hash dedup, byte-verify); role mapping: ``startup`` opens the
session's virtual context chain as the ``anchor`` (seq 0; a re-fired
identical startup DEDUPS, a conflicting one refuses — the ledger's
opening-snapshot invariant), ``resume``/``compact`` append ``diff``
rows; ``compact``-sourced events flush under the PRIORITY rate-limit
class (they fire at a compaction boundary — the anti-deadlock class,
contract §2).

Awareness composition (vesma #254, R3): ``pre_llm_call`` and
``on_session_start`` take ``include_awareness`` — the awareness
presence/delta section composes HERE, at the hook, never as a seventh
assemble stage. See :mod:`vesma.awareness` for the R3 security
contour. Default (ADR-0035 W1): the argument is mode-linked — when
``awareness.native_heartbeat_mode`` is canary/on the hooks compose
awareness by default (the native channel must not depend on a harness
cooperation that never comes); ``off``/``shadow`` default to False and
every output is byte-identical to the pre-#254 shape. An explicit
boolean always wins over the default.

Modes: ADR-0017 D1 names sync/async hook modes. This wave implements
SYNC only (the automation deployments W3 targets are synchronous
request/response); async hook delivery waits for a consumer that needs
it — flagged for ratification in the #125 report.
"""

from __future__ import annotations

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as CompressTimeout
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from vesma.manager import MemoryManager

logger = logging.getLogger(__name__)

#: Valid ``vesma_hooks`` actions (the #97 action:enum surface).
HOOK_ACTIONS: Final[tuple[str, ...]] = (
    "pre_llm_call",
    "on_session_start",
    "session_start",
    "post_tool_call",
)

#: Default checkpoint count for ``on_session_start``.
SESSION_START_LIMIT: int = 5

#: Legal SessionStart ``source`` values (the harness's hook envelope;
#: R14.3 compact bridge — the probe verdict 854cb469 payload shape).
SESSION_SOURCES: Final[frozenset[str]] = frozenset({"startup", "compact", "resume"})


def _include_awareness_default(mgr: MemoryManager) -> bool:
    """The ADR-0035 W1 mode-linked default for ``include_awareness``.

    ``None`` (argument absent) resolves to TRUE only when
    ``awareness.native_heartbeat_mode`` is a rendering mode (canary/on):
    the hooks channel then mirrors the native tail by default instead of
    waiting for a harness that never passes the flag. ``off``/``shadow``
    resolve to False — output byte-identical to the pre-ADR-0035 shape.
    An explicit ``True``/``False`` always wins over the default.
    """
    from vesma.heartbeat import HEARTBEAT_RENDERING_MODES  # local: single source of the ladder

    mode = getattr(getattr(mgr, "settings", None), "awareness", None)
    return getattr(mode, "native_heartbeat_mode", "off") in HEARTBEAT_RENDERING_MODES


def _require_identity(session: str, project: str, agent: str) -> None:
    """Boundary validation shared by every hook (identity is mandatory)."""
    for label, value in (("session", session), ("project", project), ("agent", agent)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{label} is required and must be a non-empty string")


# ── pre_llm_call ──────────────────────────────────────────────────────────────


def pre_llm_call(
    mgr: MemoryManager,
    *,
    session: str,
    project: str,
    agent: str,
    context_hint: str | None = None,
    file: str | None = None,
    budget: int = 2048,
    task: str | None = None,
    include_awareness: bool | None = None,
) -> dict[str, Any]:
    """Assemble the context block to inject before the model call (sync).

    Thin wrapper over ``MemoryManager.assemble_context`` with the
    caller's identity threaded (``agent`` + ``session`` run the A2
    strict-mode CCR expansion gate under ``ccr.validate_markers``) and
    ``context_hint`` as the explicit recall query — what the upcoming
    model call is about, so recall finds semantically relevant entries
    instead of deriving a query from the project slug. Delivery is
    pinned to sync (see the module docstring).

    ``task`` (ADR-0027 Phase 0, epic #308) is the harness-passed task
    identifier — the bare task slug. It narrows recall to rows carrying
    ``task:<slug>`` (intersection doctrine; tail-only — every pinned
    prefix and the provenance format are untouched). ``None`` (default)
    keeps the pre-Phase-0 output byte-identical: no ``task`` key.

    The returned ``text`` is the injection suggestion: provenance-
    wrapped, filter-cleaned, secret-scanned, budget-bounded. The
    harness decides whether and where to inject it.

    ``include_awareness`` (vesma #254, R3) composes the awareness delta
    section AFTER the assembled output: per-agent delta blocks are
    appended to ``blocks`` and the rendered section to ``text`` —
    awareness renders LAST, never inside the pinned lane prefix (the E1
    guard is re-asserted over the composed list), and the awareness
    cursor advances to the consumed high-water mark. Default ``None``
    (ADR-0035 W1): the mode-linked default — composes when
    ``awareness.native_heartbeat_mode`` is canary/on, off (byte-identical
    to the pre-#254 shape: no ``awareness`` key, no extra blocks, pinned
    by tests) otherwise; an explicit boolean always wins.
    """
    _require_identity(session, project, agent)
    if include_awareness is None:
        include_awareness = _include_awareness_default(mgr)
    if context_hint is not None and not context_hint.strip():
        raise ValueError("context_hint must be a non-empty string when provided")

    # PG-0.5 (owner directive 2026-09-29): native auto-index hint — the
    # hook mirror of the MCP dispatcher cut-in. Non-blocking, never
    # raises: a hint must never break the model-call assembly.
    try:
        mgr.codegraph_activity_hint(project, cwd=os.getcwd(), agent=agent, session=session)
    except Exception:
        logger.debug("hooks.pre_llm_call: codegraph hint skipped", exc_info=True)

    result = mgr.assemble_context(
        session=session,
        project=project,
        file=file,
        budget=budget,
        mode="sync",
        agent=agent,
        query=context_hint,
        task=task,
    )
    # Vitals collection boundary (ADR-0026 phase A): record after the
    # result exists — non-fatal, no-op when the plane is disabled.
    mgr.record_assemble_vitals(result)
    result["hook"] = "pre_llm_call"
    result["injection"] = "prepend result['text'] to the model call prompt"
    if include_awareness:
        # Hooks composition (R3): awareness is NOT an assemble stage —
        # it composes at this hook, after the fixed six-stage pipeline.
        from vesma.awareness import assert_awareness_tail, compose_pre_llm_awareness

        awr = compose_pre_llm_awareness(mgr, session=session, project=project, agent=agent)
        blocks: list[dict[str, Any]] = [*result.get("blocks", []), *awr["blocks"]]
        assert_awareness_tail(blocks)
        result["blocks"] = blocks
        if awr["text"]:
            result["text"] = f"{result['text']}\n\n{awr['text']}" if result["text"] else awr["text"]
        result["awareness"] = awr["meta"]
    logger.info(
        "hooks.pre_llm_call: session=%s project=%s agent=%s hint=%s blocks=%d tokens=%d "
        "awareness=%s",
        session,
        project,
        agent,
        "yes" if context_hint else "no",
        len(result.get("blocks", [])),
        result.get("tokens", {}).get("estimated", 0),
        "on" if include_awareness else "off",
    )
    return result


# ── on_session_start ──────────────────────────────────────────────────────────


def on_session_start(
    mgr: MemoryManager,
    *,
    session: str,
    project: str,
    agent: str,
    limit: int = SESSION_START_LIMIT,
    include_awareness: bool | None = None,
) -> dict[str, Any]:
    """Recall the session bootstrap state — recent checkpoints/context.

    Thin wrapper over ``MemoryManager.recall_context``. The recall path
    returns raw stored rows, so THIS channel owns the entry-invariant
    boundary scan (mirroring ``vesma_recall_context``): each
    checkpoint's content is ``scan_issuance``-scanned before it enters
    the response; refuse mode drops the checkpoint (logged with the
    memory id), redactions are counted per checkpoint.

    ``include_awareness`` (vesma #254, R3) adds a ``presence`` section:
    server-observed neighbor activity in the presence window plus
    deterministic conflict-hints against my last checkpoint goal. Pure
    read — the awareness cursor is NOT touched here (consumption is the
    ``pre_llm_call`` composition's job). Default ``None`` (ADR-0035 W1):
    the mode-linked default (composes under canary/on, off otherwise);
    an explicit boolean always wins.
    """
    _require_identity(session, project, agent)
    if include_awareness is None:
        include_awareness = _include_awareness_default(mgr)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError(f"limit must be an integer >= 1, got {limit!r}")

    memories = mgr.recall_context(project=project, limit=limit)
    checkpoints: list[dict[str, Any]] = []
    total_redactions = 0
    total_patterns: dict[str, int] = {}
    for m in memories:
        scan = mgr.scan_issuance(m.effective_content(), context=f"hooks:on_session_start:{m.id}")
        if scan.refused:
            continue
        item: dict[str, Any] = {
            "id": m.id,
            "content": scan.text,
            "created_at": m.created_at.isoformat(),
            "redactions": scan.redactions,
        }
        if scan.redactions:
            item["redacted_patterns"] = scan.redacted_patterns
            for name, count in scan.redacted_patterns.items():
                total_patterns[name] = total_patterns.get(name, 0) + count
        checkpoints.append(item)
        total_redactions += scan.redactions

    logger.info(
        "hooks.on_session_start: session=%s project=%s agent=%s recalled=%d "
        "issued=%d redactions=%d",
        session,
        project,
        agent,
        len(memories),
        len(checkpoints),
        total_redactions,
    )
    result: dict[str, Any] = {
        "hook": "on_session_start",
        "session": session,
        "project": project,
        "agent": agent,
        "checkpoints": checkpoints,
        "redactions": total_redactions,
    }
    if total_redactions:
        # #456: the top-level count carries the merged pattern NAMES
        # (log-safe per-pattern counts) — never values, never spans.
        result["redacted_patterns"] = total_patterns
    if include_awareness:
        # C9 (swarm v0a review P2-1, issue #414): on_session_start is a
        # POLLABLE surface — the REST twin lets a harness re-request
        # this hook freely, so the picture cap must gate THIS path too
        # (the v0a claim that the calling surface already gated it held
        # for pre_llm_call, not for this hook). Refusal degrades to the
        # rate-limited line, never a hard error — the hook's response
        # contract stays shape-stable (module-level ``datetime`` keeps
        # the gate freezable the same way ``vesma.manager.datetime``
        # is in tests).
        from vesma.awareness import (
            AWARENESS_DISCLAIMER,
            PICTURE_RATE_LIMITED_LINE,
            _picture_rate_refused,
            compose_session_presence,
        )

        now_dt = datetime.now(UTC)
        if _picture_rate_refused(mgr, project=project, agent=agent, now_dt=now_dt):
            result["presence"] = {
                "hook": "on_session_start",
                "rate_limited": True,
                "text": PICTURE_RATE_LIMITED_LINE,
                "disclaimer": AWARENESS_DISCLAIMER,
            }
        else:
            result["presence"] = compose_session_presence(
                mgr, project=project, agent=agent, session=session
            )
    return result


# ── session_start (R14.3 compact bridge — the SessionStart INGEST twin) ──────


def session_start(
    mgr: MemoryManager,
    *,
    session: str,
    project: str,
    agent: str,
    event: dict[str, Any] | None,
) -> dict[str, Any]:
    """Ingest the harness's SessionStart event into the ledger (R14.3).

    The INGEST twin of ``on_session_start``: the event's identity fields
    become the session's opening snapshot in the Session Context Ledger
    through the ONE flush surface (rate limits, at-rest redaction,
    content-hash dedup — all the ledger's own). Validation is
    FAIL-CLOSED: unknown ``source``, a non-ISO ``timestamp``, a payload
    ``session_id`` disagreeing with the route identity — all refuse the
    whole event.

    Role mapping: ``source='startup'`` flushes the canonical identity
    snapshot as the session ``anchor`` (seq 0 — a re-fired identical
    startup DEDUPS to the same row; a conflicting one is refused by the
    ledger's opening-snapshot invariant); ``resume``/``compact`` append
    ``diff`` rows. ``compact``-sourced events flush under the PRIORITY
    rate-limit class (they fire at a compaction boundary — the
    anti-deadlock class, archcom contract §2).

    ``transcript_path`` is deliberately NEVER read or persisted (the
    writer-probe verdict 854cb469: the field is empty/ephemeral — a
    pinned test keeps it out of the stored bytes). The canonical
    rendering persists ONLY the enumerated identity fields
    (``source``/``session``/``agent``/``cwd``/``model``/``timestamp``);
    every other payload key is dropped (no raw passthrough).

    ``event`` is the NORMALIZED payload dict built by the calling
    surface (REST body fields or MCP args — both accept snake and camel
    spellings); the validation here is the single authority.
    """
    from vesma.session_ledger import PRIORITY_COMPACT, PRIORITY_NORMAL

    _require_identity(session, project, agent)
    if not isinstance(event, dict) or not event:
        raise ValueError("event payload is required for the 'session_start' action")

    # ── fail-closed validation of the harness envelope ──────────────────
    event_name = event.get("hook_event_name")
    if event_name is not None:
        if not isinstance(event_name, str) or not event_name.strip():
            raise ValueError("hook_event_name must be a non-empty string when provided")
        if event_name.strip().replace("_", "").lower() != "sessionstart":
            raise ValueError(f"hook_event_name must be 'SessionStart', got {event_name!r}")
    source = event.get("source")
    if not isinstance(source, str) or source not in SESSION_SOURCES:
        valid = ", ".join(sorted(SESSION_SOURCES))
        raise ValueError(f"source must be one of: {valid} (got {source!r})")
    event_session = event.get("session_id")
    if event_session is not None:
        if not isinstance(event_session, str) or not event_session.strip():
            raise ValueError("session_id must be a non-empty string when provided")
        if event_session != session:
            raise ValueError(
                f"payload session_id {event_session!r} disagrees with the route session "
                f"{session!r} — refusing the cross-identity event"
            )
    cwd = event.get("cwd")
    if cwd is not None and (not isinstance(cwd, str) or not cwd.strip()):
        raise ValueError("cwd must be a non-empty string when provided")
    model = event.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError("model must be a non-empty string when provided")
    timestamp = event.get("timestamp")
    if timestamp is not None:
        if not isinstance(timestamp, str) or not timestamp.strip():
            raise ValueError("timestamp must be a non-empty string when provided")
        try:
            datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"timestamp must be an ISO-8601 string, got {timestamp!r}") from exc

    # ── canonical identity rendering: ONLY the enumerated fields ────────
    lines = [f"SessionStart: source={source}", f"session: {session}", f"agent: {agent}"]
    if cwd:
        lines.append(f"cwd: {cwd}")
    if model:
        lines.append(f"model: {model}")
    if timestamp:
        lines.append(f"timestamp: {timestamp}")
    content = "\n".join(lines)

    role = "anchor" if source == "startup" else "diff"
    priority = PRIORITY_COMPACT if source == "compact" else PRIORITY_NORMAL
    receipt = mgr.ledger_flush(
        project=project,
        agent=agent,
        session=session,
        anchor=content if role == "anchor" else None,
        diffs=[content] if role == "diff" else None,
        priority=priority,
    )
    logger.info(
        "hooks.session_start: session=%s project=%s agent=%s source=%s role=%s "
        "stored=%d deduplicated=%d (identity event only — no payload content logged)",
        session,
        project,
        agent,
        source,
        role,
        int(receipt.get("stored", 0)),
        int(receipt.get("deduplicated", 0)),
    )
    return {
        "hook": "session_start",
        "session": session,
        "project": project,
        "agent": agent,
        "source": source,
        "role": role,
        "priority": priority,
        "ledger": receipt,
    }


# ── post_tool_call ────────────────────────────────────────────────────────────


def post_tool_call(
    mgr: MemoryManager,
    *,
    session: str,
    project: str,
    agent: str,
    tool_name: str,
    output_text: str,
    auto_compress: bool | None = None,
    profile: str | None = None,
    deadline_ms: float | None = None,
) -> dict[str, Any]:
    """The ADR-0018 autocompression entry point.

    When ``auto_compress`` resolves true (per-call argument, else the
    ``hooks.auto_compress`` config knob, default False), the tool output
    is compressed via ``MemoryManager.compress_content`` and the CCR
    envelope is returned — the harness substitutes ``compressed_text``
    (marker-headed) for the raw output in its window; the marker is the
    on-demand rehydrate handle (``vesma_retrieve``).

    ⚠ N2 MANDATE (ADR-0018 residual register): the compress call ALWAYS
    carries the caller's ``(agent, session)`` — identity-less
    compression mints NULL-issuer cache rows that strict marker
    validation (``ccr.validate_markers``) refuses to redeem. The hook
    boundary REQUIRES both; there is no identity-less mode.

    Memory capture (ADR-0017 D1 "capture results as memories, opt-in")
    is deliberately NOT wired to a knob in this wave: an explicit
    ``VesmaSDK.remember`` call is strictly more controllable than an
    implicit write on every tool result. Flagged for ratification.

    Size cap (W3 review F3, as re-ratified by ADR-0053 §Контролы B п.2 —
    the challenge SE↔Sec round): ``hooks.max_output_chars`` (default
    1,048,576 chars — the context_rewrite caps convention) is a
    COMPRESSION cap: an oversized ``output_text`` SKIPS the compression
    (nothing reaches ``ccr_store`` / FTS) but STILL takes the secret
    scan — the scanned (masked on a hit) text returns in ``output_text``
    with ``skip_reason: 'over_cap'`` and the typed ledger events; a scan
    refusal (refuse mode / scanner error) returns the refused shape with
    NO content (fail-closed). The hook never rejects an oversized
    payload; the cap is consulted only on the compression path (the
    off-hook raw passthrough is unchanged). 0 disables.

    Synchronous budget + typed skips (ADR-0053 B1.2): the compress call
    runs under ``deadline_ms`` (per-call argument, else the
    ``hooks.post_tool_call_deadline_ms`` knob, default 300 ms; 0
    disables the timebox) on a worker thread — an over-budget compress
    NEVER stalls the caller and never fails the call: the hook returns
    the RAW output with ``unscanned: true`` (the §Контролы B mark — the
    output passed un-intercepted and NOT secret-scanned) and the typed
    ``{skip_reason: 'timeout'}`` ledger event; the abandoned compress
    may still land in the background. Every other skip of the channel
    is equally typed and loud: ``over_cap`` (compression skipped by the
    size cap — the scan still runs, a masked issuance also writes
    ``scan_masked``, a scan refusal issues no content) and
    ``compress_off`` (raw unscanned passthrough carries ``unscanned:
    true`` too). A raw passthrough with neither the mark nor the event
    is forbidden — the fail-closed ledger semantics of the ADR's
    «молчаливый fail-open не акцептируем».

    No-gain guard (B1.5, defect 1611406c): a compression that does not
    EARN its window duplicate is skipped — the harness keeps its raw
    output instead of appending a near-verbatim "compressed" copy (the
    measured token-negative branch: ≈0% reduction on real MCP JSON /
    file-read / bash outputs, ≈70K duplicate chars over 20 emissions).
    Two legs, both typed ``skip_reason: 'no_gain'`` +
    ``unscanned: true`` + the fallback event (the B1.2 discipline; the
    row counts in the B1.3 reconcile's m-side and its reasons map, so
    the drift semantics are unchanged):

    * the LOWER BOUND — ``hooks.min_output_chars`` (default 2,048
      chars, 0 disables): an output below the bound skips BEFORE any
      compression attempt (no worker thread, no compress call — the
      cheap pre-check); raw unscanned passthrough, compress_off
      semantics.
    * the GAIN THRESHOLD — ``hooks.min_reduction_pct`` (default 10%,
      the ``reduction_pct`` field is already in the CCR envelope): the
      compress runs (its cache row lands — the timeout path's accepted
      background-landing pattern; a later identical output hits the
      cache) but a below-threshold result has its
      ``compressed_text``/``marker`` WITHHELD from the response — the
      response carries no content at all. A NEGATIVE reduction (the
      compressed body bigger than the input) skips under ANY
      non-negative threshold; 0 keeps only that expansion guard.
    """
    _require_identity(session, project, agent)
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise ValueError("tool_name is required and must be a non-empty string")
    if not isinstance(output_text, str):
        raise ValueError("output_text is required and must be a string")
    if deadline_ms is not None and (
        isinstance(deadline_ms, bool)
        or not isinstance(deadline_ms, (int, float))
        or deadline_ms < 0
    ):
        raise ValueError("deadline_ms must be a non-negative number of milliseconds")
    # CodeMode wave 0 (M10b, A-6): pre-CCR output-size diagnostic — from
    # THIS hooks boundary (the spec's пocadoчhoe mecto), BEFORE any
    # compression decision. ADR-0053 B1.2-fix (challenge SE↔Sec): the
    # cap no longer rejects — over-cap skips compression, never the
    # scan — so EVERY payload crossing the boundary gets its size
    # diagnostic. Shadow-only: guarded by codemode.enabled inside the
    # manager, fully non-fatal, and the returned envelope below is
    # untouched (A-6: shadow never modifies answers).
    mgr.record_post_tool_output_shadow(tool_name=tool_name, output_text=output_text)

    enabled = mgr.settings.hooks.auto_compress if auto_compress is None else auto_compress
    if not enabled:
        logger.info(
            "hooks.post_tool_call: session=%s project=%s agent=%s tool=%s "
            "auto_compress=off — output returned as-is",
            session,
            project,
            agent,
            tool_name,
        )
        # ADR-0053 B1.2: the raw passthrough is LOUD — typed skip event
        # + the unscanned mark on the response (the B1.1 harness wiring
        # reads compressed_text only; the extra keys are additive).
        mgr.record_codemode_skip_event(skip_reason="compress_off", verb=tool_name)
        return {
            "hook": "post_tool_call",
            "session": session,
            "project": project,
            "agent": agent,
            "tool_name": tool_name,
            "auto_compress": False,
            "compressed": False,
            "unscanned": True,
            "skip_reason": "compress_off",
            "note": (
                "autocompression off (pass auto_compress=true or set "
                "hooks.auto_compress); output_text unchanged — passed raw, "
                "NOT scanned (ADR-0053 unscanned mark)"
            ),
        }

    # ADR-0053 (challenge SE↔Sec round 2, §Контролы B п.2, ratified):
    # over-cap skips ONLY the compression, NEVER the scan. The cap is a
    # COMPRESSION cap from here on: an oversized payload takes the secret
    # scan and returns scanned text instead of being rejected (W3 F3's
    # store protection survives — nothing reaches ccr_store/FTS; the
    # ValueError rejection is gone). The off-hook path above never
    # consults the cap: with compression off there is nothing for the
    # cap to gate, and that path's ratified raw passthrough keeps its
    # unscanned mark.
    max_chars = mgr.settings.hooks.max_output_chars
    if max_chars and len(output_text) > max_chars:
        logger.warning(
            "hooks.post_tool_call: output_text over cap (%d > %d) — compression "
            "skipped, scan follows; session=%s project=%s agent=%s tool=%s",
            len(output_text),
            max_chars,
            session,
            project,
            agent,
            tool_name,
        )
        # The typed skip: compression was skipped because of the size —
        # the ledger proves WHY (the forbidden thing is the SILENT skip).
        mgr.record_codemode_skip_event(skip_reason="over_cap", verb=tool_name)
        # The scan the ADR forbids skipping — the SAME issuance machinery
        # every content-echoing channel uses: mask-and-continue on a hit,
        # the refused shape (no content) on refuse mode / scanner error —
        # fail-closed by construction (P1-b m5 lives inside scan_issuance).
        scan = mgr.scan_issuance(output_text, context="hooks:post-tool-call-over-cap")
        if scan.refused:
            logger.warning(
                "hooks.post_tool_call: over-cap output REFUSED by the secret scan "
                "(%s) — no content issued; session=%s project=%s agent=%s tool=%s",
                scan.reason,
                session,
                project,
                agent,
                tool_name,
            )
            return {
                "hook": "post_tool_call",
                "session": session,
                "project": project,
                "agent": agent,
                "tool_name": tool_name,
                "auto_compress": True,
                "compressed": False,
                "skip_reason": "over_cap",
                "refused": True,
                "reason": (
                    "secret detected in tool output"
                    if scan.reason == "secret detected"
                    else scan.reason
                ),
                "redactions": scan.redactions,
                "redacted_patterns": scan.redacted_patterns,
                "note": (
                    f"output_text over hooks.max_output_chars ({len(output_text)} > {max_chars})"
                    " — compression skipped (ADR-0053: over-cap skips compression, never "
                    "the scan); the secret scan REFUSED the output — no content issued "
                    "(fail-closed)"
                ),
            }
        if scan.redactions:
            # mask-and-continue: the masked issuance journaled like every
            # other masked issuance (the B1 reconciliation denominator).
            mgr.record_codemode_skip_event(
                skip_reason="scan_masked", verb=tool_name, scan_redactions=scan.redactions
            )
        scanned: dict[str, Any] = {
            "hook": "post_tool_call",
            "session": session,
            "project": project,
            "agent": agent,
            "tool_name": tool_name,
            "auto_compress": True,
            "compressed": False,
            "skip_reason": "over_cap",
            # The SCANNED text is what may enter the window (masked on a
            # hit). `unscanned` is deliberately NOT set — the output WAS
            # scanned; the compression skip is carried by skip_reason.
            "output_text": scan.text,
            "note": (
                f"output_text over hooks.max_output_chars ({len(output_text)} > {max_chars})"
                " — compression skipped, NOT the scan (ADR-0053); scanned text returned "
                "in output_text; no CCR row written"
            ),
        }
        if scan.redactions:
            scanned["redactions"] = scan.redactions
            scanned["redacted_patterns"] = scan.redacted_patterns
        return scanned

    # B1.5 no-gain guard, LOWER BOUND leg (defect 1611406c): below the
    # minimum output size the compression is not even attempted — a tiny
    # output has nothing to squeeze, and the marker-headed envelope would
    # only duplicate the window. The check is deliberately CHEAP and
    # EARLY: no worker thread, no compress call, no scan (the
    # compress_off semantics — the raw passthrough stays in the harness
    # window with its unscanned mark, and the typed event keeps the skip
    # loud and countable in the B1.3 reconcile).
    min_chars = mgr.settings.hooks.min_output_chars
    if min_chars and len(output_text) < min_chars:
        logger.info(
            "hooks.post_tool_call: output_text below the compression floor "
            "(%d < %d chars) — no_gain skip, no compress attempt; session=%s "
            "project=%s agent=%s tool=%s",
            len(output_text),
            min_chars,
            session,
            project,
            agent,
            tool_name,
        )
        mgr.record_codemode_skip_event(skip_reason="no_gain", verb=tool_name)
        return {
            "hook": "post_tool_call",
            "session": session,
            "project": project,
            "agent": agent,
            "tool_name": tool_name,
            "auto_compress": True,
            "compressed": False,
            "unscanned": True,
            "skip_reason": "no_gain",
            "note": (
                f"output_text below hooks.min_output_chars ({len(output_text)} < "
                f"{min_chars}) — compression not attempted (B1.5 no-gain guard); "
                "output stays raw in the window, NOT scanned (ADR-0053 unscanned mark)"
            ),
        }

    # ADR-0053 B1.2: the synchronous budget. The compress runs on a
    # worker thread so an over-budget compress cannot stall the agent
    # turn (the decision_jev privacy-scan timebox pattern; CPython
    # cannot kill the abandoned worker — it is joined at interpreter
    # exit, and a late CCR row landing in the background is the ADR's
    # accepted fail-open window, documented by the timeout event).
    resolved_deadline_ms = (
        mgr.settings.hooks.post_tool_call_deadline_ms if deadline_ms is None else deadline_ms
    )
    if resolved_deadline_ms and resolved_deadline_ms > 0:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hooks-posttool-compress")
        try:
            future = executor.submit(
                mgr.compress_content,
                output_text,
                profile=profile,
                project=project,
                agent=agent,
                session=session,
            )
            ccr = future.result(timeout=resolved_deadline_ms / 1000.0)
        except CompressTimeout:
            logger.warning(
                "hooks.post_tool_call: compress over budget (%gms) — raw unscanned "
                "passthrough; session=%s project=%s agent=%s tool=%s",
                resolved_deadline_ms,
                session,
                project,
                agent,
                tool_name,
            )
            mgr.record_codemode_skip_event(skip_reason="timeout", verb=tool_name)
            return {
                "hook": "post_tool_call",
                "session": session,
                "project": project,
                "agent": agent,
                "tool_name": tool_name,
                "auto_compress": True,
                "compressed": False,
                "unscanned": True,
                "skip_reason": "timeout",
                "note": (
                    f"compression did not complete within {resolved_deadline_ms:g}ms "
                    "(hooks.post_tool_call_deadline_ms / deadline_ms); output returned "
                    "raw, NOT scanned (ADR-0053 unscanned mark); the compress may "
                    "still complete in the background"
                ),
            }
        finally:
            executor.shutdown(wait=False)
    else:
        ccr = mgr.compress_content(
            output_text,
            profile=profile,
            project=project,
            agent=agent,
            session=session,
        )
    # B1.5 no-gain guard, GAIN THRESHOLD leg (defect 1611406c): the
    # compress has RUN — below the gain threshold its result is withheld:
    # the response carries NO compressed_text/marker/ccr at all, so the
    # harness window keeps the raw output instead of appending a
    # near-verbatim duplicate. The compress's own side effects stay (the
    # timeout path's accepted background-landing pattern: the cache row
    # is content-addressed and idempotent — a later identical output hits
    # the cache and pays nothing). A NEGATIVE reduction (the compressed
    # body larger than the input) skips under ANY non-negative threshold;
    # min_reduction_pct=0 keeps only that expansion guard.
    raw_reduction = ccr.get("reduction_pct")
    reduction = (
        float(raw_reduction)
        if isinstance(raw_reduction, (int, float)) and not isinstance(raw_reduction, bool)
        else 0.0
    )
    min_reduction_pct = mgr.settings.hooks.min_reduction_pct
    if reduction < min_reduction_pct:
        logger.info(
            "hooks.post_tool_call: compression gain %g%% below hooks.min_reduction_pct "
            "(%g%%) — no_gain skip, compressed_text withheld; session=%s project=%s "
            "agent=%s tool=%s",
            reduction,
            min_reduction_pct,
            session,
            project,
            agent,
            tool_name,
        )
        mgr.record_codemode_skip_event(skip_reason="no_gain", verb=tool_name)
        return {
            "hook": "post_tool_call",
            "session": session,
            "project": project,
            "agent": agent,
            "tool_name": tool_name,
            "auto_compress": True,
            "compressed": False,
            "unscanned": True,
            "skip_reason": "no_gain",
            "note": (
                f"compression gain {reduction:g}% below hooks.min_reduction_pct "
                f"({min_reduction_pct:g}%) — compressed_text withheld (B1.5 no-gain "
                "guard); output stays raw in the window, NOT scanned (ADR-0053 "
                "unscanned mark); the CCR row landed — future identical outputs "
                "hit the cache"
            ),
        }
    logger.info(
        "hooks.post_tool_call: session=%s project=%s agent=%s tool=%s "
        "auto_compress=on cached=%s reduction_pct=%s dropped_items=%d",
        session,
        project,
        agent,
        tool_name,
        ccr.get("cached"),
        ccr.get("reduction_pct"),
        int(ccr.get("dropped_items", 0)),
    )
    return {
        "hook": "post_tool_call",
        "session": session,
        "project": project,
        "agent": agent,
        "tool_name": tool_name,
        "auto_compress": True,
        "compressed": bool(ccr.get("cached")),
        # Substitute instruction for the harness: the marker-headed
        # compressed body replaces the raw tool output in the window.
        "action": "substitute output_text with compressed_text in the window",
        "ccr": ccr,
        "compressed_text": ccr["compressed_text"],
        "marker": ccr["marker"],
    }


# ── Grouped dispatch (vesma_hooks action:enum — the #97 pattern) ─────────────


def dispatch_hook(
    mgr: MemoryManager,
    *,
    action: str,
    session: str,
    project: str,
    agent: str,
    context_hint: str | None = None,
    file: str | None = None,
    budget: int = 2048,
    task: str | None = None,
    limit: int = SESSION_START_LIMIT,
    tool_name: str | None = None,
    output_text: str | None = None,
    auto_compress: bool | None = None,
    profile: str | None = None,
    include_awareness: bool | None = None,
    deadline_ms: float | None = None,
    event: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Route one ``vesma_hooks`` action to its hook function.

    Single authority for the action surface shared by the MCP tool and
    the REST route; per-action arguments are validated inside each hook
    (``ValueError`` → MCP ``{"error": …}`` / REST 422 at the callers).
    ``task`` (ADR-0027 Phase 0) is a ``pre_llm_call``-only argument —
    irrelevant fields for the requested action are simply ignored.
    ``deadline_ms`` (ADR-0053 B1.2) is a ``post_tool_call``-only
    argument, same discipline. ``include_awareness=None`` (absent)
    resolves to the ADR-0035 W1 mode-linked default inside each
    awareness-capable hook. ``event`` (R14.3) is a ``session_start``-only
    argument: the normalized harness SessionStart payload.
    """
    if action == "pre_llm_call":
        return pre_llm_call(
            mgr,
            session=session,
            project=project,
            agent=agent,
            context_hint=context_hint,
            file=file,
            budget=budget,
            task=task,
            include_awareness=include_awareness,
        )
    if action == "on_session_start":
        return on_session_start(
            mgr,
            session=session,
            project=project,
            agent=agent,
            limit=limit,
            include_awareness=include_awareness,
        )
    if action == "session_start":
        return session_start(
            mgr,
            session=session,
            project=project,
            agent=agent,
            event=event,
        )
    if action == "post_tool_call":
        if tool_name is None or output_text is None:
            raise ValueError("action 'post_tool_call' requires 'tool_name' and 'output_text'")
        return post_tool_call(
            mgr,
            session=session,
            project=project,
            agent=agent,
            tool_name=tool_name,
            output_text=output_text,
            auto_compress=auto_compress,
            profile=profile,
            deadline_ms=deadline_ms,
        )
    valid = ", ".join(HOOK_ACTIONS)
    raise ValueError(f"unknown hook action {action!r}; valid actions: {valid}")
